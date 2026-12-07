"""AutoList HTTP routes for system health, settings, config, and static shell."""

from __future__ import annotations

import asyncio
import json
import time
from pathlib import Path
from typing import Any, Literal

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import FileResponse, Response

from .. import state
from ..candidate_policy import normalized_policy, release_group_catalog
from ..clients import EmbyClient, FanartClient, MoviePilotClient, TMDBClient, TransmissionClient
from ..config import APP_VERSION, access_token_required, access_token_strength, access_token_strength_enforced, public_endpoint_url, save_runtime_settings, settings
from ..database import config_values, json_value, save_config
from ..logs import event_logger
from ..outbound import validated_base_url
from ..responses import CandidateAnalysis, ConnectionStatus, CookieCloudStatus, ProviderCheck, PublicSettings, ReleaseGroupCatalog
from ..schemas import ConfigPayload, RuntimeSettingsPayload, ScorePreviewPayload
from ..security import safe_error
from ..services.cookiecloud import cookiecloud_configured, cookiecloud_key_valid, failure_count, fetch_cookiecloud, pull_interval_minutes, reset_pull_clock, retry_in_minutes
from ..services.recognition import analyze_candidate
from ..state import scheduler_health

router = APIRouter()
_connection_cache: tuple[float, dict[str, Any]] | None = None
CONNECTION_CACHE_TTL_SECONDS = 30
_CLEARABLE = (
    "mp_base_url", "mp_api_key", "emby_base_url", "emby_api_key", "tmdb_api_key", "fanart_api_key", "mdblist_api_key",
    "cookiecloud_url", "cookiecloud_key", "cookiecloud_password", "outbound_proxy_url", "ai_base_url", "ai_api_key",
    "ai_model", "tr_base_url", "tr_username", "tr_password",
)
RUNTIME_SETTING_CLEAR_FIELDS = {f: f"clear_{f}" for f in _CLEARABLE}
SECRET_SETTING_FIELDS = ("mp_api_key", "emby_api_key", "tmdb_api_key", "fanart_api_key", "mdblist_api_key", "cookiecloud_key", "cookiecloud_password", "ai_api_key", "tr_password")
_STATIC_DIR = Path(__file__).resolve().parent.parent / "static"
UI_INDEX = _STATIC_DIR / "ui" / "index.html"


@router.get("/api/health")
async def health() -> dict[str, Any]:
    scheduler = scheduler_health()
    return {
        "ok": True, "version": APP_VERSION, "access_token_required": access_token_required(),
        "access_token_strength": access_token_strength(), "access_token_strength_enforced": access_token_strength_enforced(),
        "scheduler": scheduler, "scheduler_ok": scheduler["ok"],
    }


@router.get("/api/cookiecloud/status", response_model=CookieCloudStatus)
async def cookiecloud_status() -> dict[str, Any]:
    return {
        "configured": cookiecloud_configured(), "key_valid": cookiecloud_key_valid(), "url_configured": bool(settings.cookiecloud_url),
        "url": public_endpoint_url(settings.cookiecloud_url), "pull_interval_minutes": pull_interval_minutes(),
        "last_sync": dict(state.last_cookie_sync) or None, "failing_count": failure_count(), "retry_in_minutes": retry_in_minutes(),
    }


def _runtime_setting_clear_values(raw_payload: dict[str, Any]) -> dict[str, str]:
    nested = raw_payload.get("clear") or {}
    if not isinstance(nested, dict):
        raise HTTPException(422, "settings.clear 必须是对象")
    cleared: dict[str, str] = {}
    for field, marker in RUNTIME_SETTING_CLEAR_FIELDS.items():
        vals = [src[k] for src, k in ((raw_payload, marker), (nested, field), (nested, marker)) if k in src]
        if not vals:
            continue
        if any(v is not True for v in vals):
            raise HTTPException(422, f"{marker} 必须是 true 或省略")
        cleared[field] = ""
    if unknown := set(nested) - set(RUNTIME_SETTING_CLEAR_FIELDS) - set(RUNTIME_SETTING_CLEAR_FIELDS.values()):
        raise HTTPException(422, f"不支持清除设置：{', '.join(sorted(str(i) for i in unknown))}")
    return cleared


async def _check_provider(client: Any, timeout: float = 6) -> dict[str, Any]:
    try:
        return await asyncio.wait_for(client.check(), timeout=timeout)
    except TimeoutError:
        return {"ok": False, "configured": True, "message": "连接检测超时"}
    except Exception as exc:
        return {"ok": False, "configured": True, "message": safe_error(exc)}


@router.get("/api/connection", response_model=ConnectionStatus, response_model_exclude_unset=True)
async def connection(force_refresh: bool = False) -> dict[str, Any]:
    global _connection_cache
    if not force_refresh and _connection_cache is not None and time.monotonic() - _connection_cache[0] < CONNECTION_CACHE_TTL_SECONDS:
        return _connection_cache[1]
    providers = (("tmdb", TMDBClient(), 6), ("emby", EmbyClient(), 6), ("transmission", TransmissionClient(), 15), ("moviepilot", MoviePilotClient(), 6))
    results = dict(zip((n for n, _, _ in providers), await asyncio.gather(*(_check_provider(c, t) for _, c, t in providers))))
    ok = all(results[k].get("ok") for k in ("tmdb", "moviepilot"))
    payload = {"ok": ok, "providers": results, "message": "核心服务正常" if ok else "核心服务需要配置", "version": APP_VERSION}
    _connection_cache = (time.monotonic(), payload)
    return payload


@router.get("/api/config", response_model=dict[str, str])
async def get_config() -> dict[str, str]:
    return config_values()


@router.get("/api/settings", response_model=PublicSettings)
async def get_runtime_settings() -> dict[str, Any]:
    return settings.public_values()


@router.put("/api/settings", response_model=PublicSettings)
async def put_runtime_settings(payload: RuntimeSettingsPayload, request: Request) -> dict[str, Any]:
    global _connection_cache
    values = payload.model_dump(exclude_unset=True)
    try:
        raw_payload = await request.json()
    except Exception as exc:
        raise HTTPException(422, "设置请求体无效") from exc
    if not isinstance(raw_payload, dict):
        raise HTTPException(422, "设置请求体必须是对象")
    cleared = _runtime_setting_clear_values(raw_payload)
    for key in SECRET_SETTING_FIELDS:
        if key not in cleared and not str(values.get(key) or "").strip():
            values.pop(key, None)
    values.update(cleared)
    for key, label in (("mp_base_url", "MoviePilot 地址"), ("emby_base_url", "Emby 地址"), ("ai_base_url", "AI 地址"), ("tr_base_url", "Transmission 地址"), ("cookiecloud_url", "CookieCloud 服务器地址")):
        if key in values and values[key] is not None:
            values[key] = validated_base_url(values[key], label, False, allow_private=True)
    if values.get("outbound_proxy_url"):
        values["outbound_proxy_url"] = validated_base_url(str(values["outbound_proxy_url"]), "代理地址", True, allow_private=True)
    for key in (*SECRET_SETTING_FIELDS, "cookiecloud_url", "tr_username"):
        if values.get(key) is None:
            values.pop(key, None)
        elif str(values[key]).strip() == "":
            values[key] = ""
    save_runtime_settings(values)
    if any(k.startswith("cookiecloud_") for k in values):
        reset_pull_clock()
    event_logger().info("settings_saved", extra={"detail": "系统配置已保存"})
    _connection_cache = None
    return settings.public_values()


@router.post("/api/settings/test", response_model=dict[str, ProviderCheck], response_model_exclude_unset=True)
async def test_runtime_settings(provider: Literal["tmdb", "fanart", "emby", "transmission", "moviepilot", "cookiecloud"] | None = None) -> dict[str, Any]:
    if provider == "cookiecloud":
        if not cookiecloud_configured():
            return {"cookiecloud": {"ok": False, "configured": False, "message": "未配置 CookieCloud 服务器地址、用户 KEY 或端对端密码"}}
        try:
            await asyncio.wait_for(fetch_cookiecloud(), timeout=10)
            return {"cookiecloud": {"ok": True, "configured": True, "message": "CookieCloud 连接并解密成功"}}
        except Exception as exc:
            detail = getattr(exc, "detail", None)
            return {"cookiecloud": {"ok": False, "configured": True, "message": detail if isinstance(detail, str) else safe_error(exc)}}
    if provider is not None:
        cls = {"tmdb": TMDBClient, "fanart": FanartClient, "emby": EmbyClient, "transmission": TransmissionClient, "moviepilot": MoviePilotClient}[provider]
        return {provider: await _check_provider(cls())}
    connected, fanart = await asyncio.gather(connection(force_refresh=True), _check_provider(FanartClient()))
    return {**connected["providers"], "fanart": fanart}


@router.put("/api/config")
async def put_config(payload: ConfigPayload) -> dict[str, str]:
    raw = payload.model_dump(exclude_none=True)
    if "candidate_policy" in raw:
        try:
            raw["candidate_policy"] = normalized_policy(raw["candidate_policy"])
        except (TypeError, ValueError) as exc:
            raise HTTPException(422, safe_error(exc)) from exc
        raw["candidate_limit"] = raw["candidate_policy"]["candidate_limit"]
    save_config({k: json_value(v) if k in {"scoring_policy", "candidate_policy"} else str(v) for k, v in raw.items()})
    return config_values()


@router.post("/api/config/score-preview", response_model=CandidateAnalysis)
async def score_preview(payload: ScorePreviewPayload) -> dict[str, Any]:
    config = config_values()
    if payload.candidate_policy is not None:
        try:
            config["candidate_policy"] = json_value(normalized_policy(payload.candidate_policy))
        except (TypeError, ValueError) as exc:
            raise HTTPException(422, safe_error(exc)) from exc
    return analyze_candidate(payload.title, 0, config, {"seeders": payload.seeders, "volume_factor": payload.volume_factor})


@router.get("/api/config/release-groups", response_model=ReleaseGroupCatalog)
async def release_groups() -> dict[str, Any]:
    try:
        policy = normalized_policy(json.loads(config_values().get("candidate_policy") or "{}"))
    except (TypeError, json.JSONDecodeError):
        policy = normalized_policy({})
    return release_group_catalog(policy)


@router.get("/")
async def index() -> Response:
    if not UI_INDEX.is_file():
        return Response("界面尚未构建：请在 frontend/ 目录执行 npm ci && npm run build，或使用包含前端构建阶段的镜像。", status_code=503, media_type="text/plain; charset=utf-8", headers={"Cache-Control": "no-store"})
    return FileResponse(UI_INDEX, headers={"Cache-Control": "no-cache, must-revalidate"})


@router.get("/manifest.webmanifest", include_in_schema=False)
async def manifest() -> FileResponse:
    return FileResponse(_STATIC_DIR / "manifest.webmanifest", media_type="application/manifest+json", headers={"Cache-Control": "no-cache, must-revalidate"})


@router.get("/favicon.ico", include_in_schema=False)
async def favicon() -> FileResponse:
    return FileResponse(_STATIC_DIR / "favicon.svg", media_type="image/svg+xml", headers={"Cache-Control": "no-cache, must-revalidate"})

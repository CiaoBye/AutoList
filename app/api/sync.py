"""统一同步与三方事件推送。"""
from __future__ import annotations
import asyncio
from typing import Any
from fastapi import APIRouter, HTTPException, Request
from starlette.requests import ClientDisconnect
from ..clients import TransmissionClient
from ..logs import event_logger
from ..responses import SyncEventAccepted, SyncResult, SyncStatus, SyncWebhooks
from ..security import safe_error
from ..services import sync, sync_events
router = APIRouter()
@router.post("/api/sync/refresh", response_model=SyncResult)
async def refresh() -> dict[str, Any]:
    return await sync.reconcile()
@router.get("/api/sync/status", response_model=SyncStatus)
async def sync_status() -> dict[str, Any]:
    if sync.status()["last"] is None:
        sync.kick()
    return {**sync.status(), **sync_events.stats()}
async def _webhooks(token: str) -> dict[str, Any]:
    try:
        hooks: dict[str, str] | None = await asyncio.wait_for(TransmissionClient().script_hooks(), timeout=5)
    except Exception:
        hooks = None
    return {"paths": {s: f"/api/sync/events/{s}?token={token}" for s in sync_events.SOURCES}, "transmission_hooks": hooks}
@router.get("/api/sync/webhooks", response_model=SyncWebhooks)
async def sync_webhooks() -> dict[str, Any]:
    """三方推送事件的地址（相对路径，含密钥）与 Transmission 脚本钩子的启用情况，供馆务里的“联动”页展示。"""
    return await _webhooks(sync_events.sync_token())
@router.post("/api/sync/token/reset", response_model=SyncWebhooks)
async def reset_sync_token() -> dict[str, Any]:
    """重置事件密钥：旧地址立即失效。"""
    return await _webhooks(sync_events.reset_token())
@router.post("/api/sync/events/{source}", response_model=SyncEventAccepted)
async def sync_event(source: str, request: Request) -> dict[str, Any]:
    """MoviePilot（Webhook 插件）、Transmission（添加 / 完成脚本）、Emby（Webhooks）推送的事件。

    这条路径不走访问令牌，改用地址里的事件密钥校验；事件只作为提示触发同步。"""
    if source not in sync_events.SOURCES:
        raise HTTPException(404, "未知的事件来源")
    if not sync_events.authorized(request.query_params.get("token"), request.client.host if request.client else "unknown"):
        raise HTTPException(401, "事件密钥无效")
    query = {k: v for k, v in request.query_params.items() if k != "token"}
    try:
        body = await request.body()
        if (hint := sync_events.parse(source, body, query)) is None:
            return {"accepted": False}
        sync_events.handle(hint)
    except ClientDisconnect:
        return {"accepted": False}
    except Exception as exc:
        event_logger().warning("sync_event_failed", extra={"source": source, "error": safe_error(exc)})
        return {"accepted": False}
    return {"accepted": True}

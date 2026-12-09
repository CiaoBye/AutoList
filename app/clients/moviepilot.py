"""MoviePilot：提交下载、下载与整理历史、按种子名识别。"""
from __future__ import annotations
import re
from typing import Any
import httpx
from ..config import settings
from ..outbound import safe_request
from ..util import to_float, to_int
from .tmdb import TMDBClient
_tmdb_tv_collisions: dict[int, bool] = {}
class MoviePilotClient:
    def __init__(self) -> None:
        self.base_url = settings.mp_base_url
        self.headers = {"X-API-KEY": settings.mp_api_key} if settings.mp_api_key else {}
    def _client(self) -> httpx.AsyncClient:
        return httpx.AsyncClient(base_url=self.base_url, timeout=settings.mp_timeout_seconds, follow_redirects=False)
    async def _request_json(self, method: str, path: str, **kw: Any) -> Any:
        async with self._client() as client:
            resp = await safe_request(client, method, path, headers=self.headers, label="MoviePilot 地址", allow_private=True, **kw)
            resp.raise_for_status()
            return resp.json()
    async def check(self) -> dict[str, Any]:
        if not self.base_url or not settings.mp_api_key:
            return {"ok": False, "configured": False, "message": "未配置 MoviePilot"}
        return {"ok": True, "configured": True, "downloaders": await self._request_json("GET", "/api/v1/download/clients")}
    async def _get(self, path: str, params: dict[str, Any]) -> Any:
        body = await self._request_json("GET", path, params=params)
        return body.get("data") if isinstance(body, dict) and "data" in body else body
    async def download_history(self, page: int, count: int) -> list[dict[str, Any]]:
        data = await self._get("/api/v1/history/download", {"page": page, "count": count})
        return [i for i in data if isinstance(i, dict)] if isinstance(data, list) else []
    async def transfer_history(self, page: int, count: int) -> list[dict[str, Any]]:
        data = await self._get("/api/v1/history/transfer", {"page": page, "count": count})
        data = data.get("list") or [] if isinstance(data, dict) else data
        return [i for i in data if isinstance(i, dict)] if isinstance(data, list) else []
    async def recognize(self, title: str) -> dict[str, Any] | None:
        data = await self._get("/api/v1/media/recognize", {"title": title})
        media = data.get("media_info") if isinstance(data, dict) else None
        return media if isinstance(media, dict) and media.get("title") else None
    async def transmission_downloader(self) -> str:
        status = await self.check()
        if not status.get("ok"):
            raise RuntimeError(str(status.get("message") or "无法连接 MoviePilot"))
        clients = status.get("downloaders")
        if isinstance(clients, dict):
            clients = clients.get("data") if isinstance(clients.get("data"), list) else []
        options = [i for i in (clients or []) if isinstance(i, dict) and str(i.get("type") or "").lower() == "transmission" and i.get("name") and i.get("enabled", True) is not False]
        if not options:
            raise RuntimeError("MoviePilot 里没有启用的 Transmission 下载器")
        return str(next((i for i in options if i.get("default")), options[0])["name"])
    async def download(self, media_in: dict[str, Any], torrent_in: dict[str, Any], downloader: str | None = None) -> Any:
        if (tmdb_id := to_int(media_in.get("tmdb_id"))) <= 0:
            raise RuntimeError("缺少 TMDB 编号，MoviePilot 无法识别分类")
        tp = dict(torrent_in)
        if (factor := tp.pop("volume_factor", None)) is not None and tp.get("downloadvolumefactor") is None:
            tp["downloadvolumefactor"] = to_float(factor)
        if (pub := tp.pop("publish_time", None)) and not tp.get("pubdate"):
            tp["pubdate"] = str(pub)
        tp.pop("detail_url", None)
        is_hr = bool(tp.get("hit_and_run"))
        tp["hit_and_run"] = is_hr
        if is_hr:
            labels = [str(lb).strip() for lb in (tp.get("labels") or []) if str(lb).strip()]
            if not any(lb.casefold() == "hr" for lb in labels):
                labels.append("HR")
            tp["labels"] = labels
        async def add(by_id: bool) -> Any:
            body: dict[str, Any] = {"torrent_in": tp, "downloader": downloader, **({"media_source": "themoviedb", "media_id": str(tmdb_id)} if by_id else {})}
            return await self._request_json("POST", "/api/v1/download/add", json=body)
        title = str(tp.get("title") or "")
        if await _tmdb_has_tv(tmdb_id):
            for cand in _recognition_titles(title, media_in):
                media = await self.recognize(cand)
                if media and to_int(media.get("tmdb_id")) == tmdb_id and str(media.get("type")) in {"电影", "movie"}:
                    tp["title"] = cand
                    return await add(False)
            raise RuntimeError(f"TMDB 编号 {tmdb_id} 同时是电影和电视剧，MoviePilot 按编号会当成电视剧，按种子名也没能识别成这部电影，已暂停提交，请在 MoviePilot 里手动添加")
        result = await add(True)
        if isinstance(result, dict) and result.get("success") is False and "无法识别媒体信息" in str(result.get("message") or ""):
            media = await self.recognize(title)
            if media and to_int(media.get("tmdb_id")) == tmdb_id and str(media.get("type")) in {"电影", "movie"}:
                return await add(False)
        return result
    async def tag_torrent(self, torrent_hash: str, tags: list[str], downloader: str | None = None) -> bool:
        clean_hash = str(torrent_hash or "").strip()
        clean_tags = list(dict.fromkeys(str(t).strip() for t in tags if str(t).strip()))
        if not clean_hash or not clean_tags or not self.base_url or not settings.mp_api_key:
            return False
        body: dict[str, Any] = {"tags": clean_tags, **({"downloader": downloader} if downloader else {})}
        result = await self._request_json("PATCH", f"/api/v1/download/{clean_hash}", json=body)
        return isinstance(result, dict) and result.get("success") is True
def _recognition_titles(title: str, media_in: dict[str, Any]) -> list[str]:
    candidates, year = [title], re.search(r"(?<!\d)(?:19|20)\d{2}(?!\d)", title)
    tail = title[year.end():].strip() if year else title
    ry = str(media_in.get("tmdb_year") or media_in.get("year") or (year.group(0) if year else "")).strip()
    zh, orig = str(media_in.get("tmdb_title") or "").strip(), str(media_in.get("tmdb_original_title") or "").strip()
    for names in ((zh, orig), (orig,), (zh,)):
        if (name := " ".join(p for p in names if p)) and ry and (cand := f"{name} {ry} {tail}".strip()) not in candidates:
            candidates.append(cand)
    return candidates
async def _tmdb_has_tv(tmdb_id: int) -> bool:
    if tmdb_id in _tmdb_tv_collisions:
        return _tmdb_tv_collisions[tmdb_id]
    if not settings.tmdb_api_key:
        return False
    client = TMDBClient()
    try:
        await client._get(f"/tv/{int(tmdb_id)}", client._auth()[1])
        found = True
    except httpx.HTTPStatusError as exc:
        if exc.response.status_code != 404:
            return False
        found = False
    except Exception:
        return False
    _tmdb_tv_collisions[tmdb_id] = found
    return found

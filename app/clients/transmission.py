"""Transmission：下载状态读取与（同步时）删除被取代的停滞任务。"""

from __future__ import annotations

import asyncio
from typing import Any

import httpx

from ..config import settings
from ..outbound import safe_request

_global_transmission_session_id = ""
_BASE_FIELDS = [
    "id", "name", "hashString", "status", "percentDone", "totalSize", "labels", "rateDownload",
    "eta", "error", "errorString", "peersSendingToUs", "isStalled", "activityDate", "addedDate",
]


class TransmissionClient:
    def __init__(self) -> None:
        self.base_url = settings.tr_base_url.rstrip("/")
        if self.base_url and not self.base_url.endswith("/transmission/rpc"):
            self.base_url += "/transmission/rpc"
        self.auth = httpx.BasicAuth(settings.tr_username, settings.tr_password or "") if (settings.tr_username or settings.tr_password) else None
        self.session_id = _global_transmission_session_id

    async def _rpc(self, method: str, arguments: dict[str, Any] | None = None) -> dict[str, Any]:
        global _global_transmission_session_id
        if not self.base_url:
            raise RuntimeError("未配置 Transmission 地址")
        sid = _global_transmission_session_id or self.session_id
        body = {"method": method, "arguments": arguments or {}}
        async with httpx.AsyncClient(timeout=settings.mp_timeout_seconds, follow_redirects=False) as client:
            resp = await safe_request(client, "POST", self.base_url, headers={"X-Transmission-Session-Id": sid} if sid else {}, json=body, auth=self.auth, label="Transmission 地址", allow_private=True)
            if resp.status_code == 409:
                _global_transmission_session_id = self.session_id = resp.headers.get("X-Transmission-Session-Id", "")
                resp = await safe_request(client, "POST", self.base_url, headers={"X-Transmission-Session-Id": _global_transmission_session_id}, json=body, auth=self.auth, label="Transmission 地址", allow_private=True)
            resp.raise_for_status()
            data = resp.json()
        if data.get("result") != "success":
            raise RuntimeError(data.get("result") or "Transmission RPC 失败")
        return data.get("arguments", {})

    async def check(self) -> dict[str, Any]:
        if not self.base_url:
            return {"ok": False, "configured": False, "message": "未配置 Transmission 地址"}
        data = await self._rpc("session-get")
        return {"ok": True, "configured": True, "version": data.get("version"), "rpc_version": data.get("rpc-version")}

    async def remove_torrents(self, hashes: list[str], delete_data: bool) -> None:
        if hashes:
            await self._rpc("torrent-remove", {"ids": hashes, "delete-local-data": delete_data})

    async def script_hooks(self) -> dict[str, str]:
        data = await self._rpc("session-get", {"fields": [
            "script-torrent-added-enabled", "script-torrent-added-filename",
            "script-torrent-done-enabled", "script-torrent-done-filename",
        ]})
        return {e: str(data.get(f"script-torrent-{e}-filename") or "") if data.get(f"script-torrent-{e}-enabled") else "" for e in ("added", "done")}

    async def current_downloads(self) -> list[dict[str, Any]]:
        if not self.base_url:
            return []
        return (await self._rpc("torrent-get", {"fields": [*_BASE_FIELDS, "downloadDir", "peersConnected"]})).get("torrents", [])

    async def overview(self) -> dict[str, Any]:
        fields = [*_BASE_FIELDS, "sizeWhenDone", "leftUntilDone", "rateUpload", "peersGettingFromUs", "uploadRatio", "doneDate", "queuePosition"]

        async def free_space() -> Any:
            try:
                d = (await self._rpc("session-get", {"fields": ["download-dir"]})).get("download-dir")
                return (await self._rpc("free-space", {"path": d})).get("size-bytes") if d else None
            except Exception:
                return None

        listing, stats, free_bytes = await asyncio.gather(self._rpc("torrent-get", {"fields": fields}), self._rpc("session-stats"), free_space())
        return {"torrents": listing.get("torrents", []), "download_bps": stats.get("downloadSpeed") or 0, "upload_bps": stats.get("uploadSpeed") or 0, "free_bytes": free_bytes}

    def web_url(self) -> str | None:
        return (self.base_url.removesuffix("/rpc") + "/web/") if self.base_url else None

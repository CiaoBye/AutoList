"""Emby：媒体库、入库状态与海报。"""

from __future__ import annotations

import re
from typing import Any

import httpx

from ..config import settings
from ..outbound import safe_request

EMBY_TIMEOUT_SECONDS = 20.0
_NORM_RE = re.compile(r"[^a-z0-9\u4e00-\u9fff]+")


def quality_tier(width: Any, height: Any) -> int | None:
    try:
        w, h = int(width or 0), int(height or 0)
    except (TypeError, ValueError):
        return None
    if not w and not h:
        return None
    if w >= 3000 or h >= 2000:
        return 2160
    if w >= 1800 or h >= 1000:
        return 1080
    return 720 if (w >= 1200 or h >= 700) else 480


class EmbyClient:
    def _params(self) -> dict[str, str]:
        return {"api_key": settings.emby_api_key}

    def _client(self) -> httpx.AsyncClient:
        return httpx.AsyncClient(base_url=settings.emby_base_url, timeout=EMBY_TIMEOUT_SECONDS, follow_redirects=False)

    async def _get(self, client: httpx.AsyncClient, path: str, params: dict[str, Any]) -> Any:
        resp = await safe_request(client, "GET", path, params=params, label="Emby 地址", allow_private=True)
        resp.raise_for_status()
        return resp.json()

    async def _items_by_provider(
        self, client: httpx.AsyncClient, base_params: dict[str, Any], tmdb_id: int | None, imdb_id: str | None,
    ) -> list[dict[str, Any]]:
        for provider, pid in (("tmdb", tmdb_id), ("imdb", imdb_id)):
            if pid:
                found = (await self._get(client, "/emby/Items", {**base_params, "AnyProviderIdEquals": f"{provider}.{pid}"})).get("Items", [])
                if found:
                    return found
        return []

    async def check(self) -> dict[str, Any]:
        if not settings.emby_base_url or not settings.emby_api_key:
            return {"ok": False, "configured": False, "message": "未配置 Emby"}
        async with self._client() as client:
            data = await self._get(client, "/emby/System/Info", self._params())
        return {"ok": True, "configured": True, "server_name": data.get("ServerName"), "version": data.get("Version")}

    async def find_movie(
        self, title: str, year: int | None, tmdb_id: int | None = None, imdb_id: str | None = None,
    ) -> dict[str, Any] | None:
        if not settings.emby_base_url or not settings.emby_api_key:
            return None
        base_params: dict[str, Any] = {
            **self._params(), "IncludeItemTypes": "Movie", "Recursive": "true",
            "Fields": "Path,ProviderIds,ProductionYear,OriginalTitle,ImageTags", "Limit": 50,
        }
        async with self._client() as client:
            exact = await self._items_by_provider(client, base_params, tmdb_id, imdb_id)
            if exact:
                return next((i for i in exact if i.get("Path") and not str(i["Path"]).lower().endswith(".strm")), exact[0])
            items = (await self._get(client, "/emby/Items", {**base_params, "SearchTerm": title})).get("Items", [])
        norm = _NORM_RE.sub("", title.lower())
        matches = [
            i for i in items
            if norm in {_NORM_RE.sub("", str(n).lower()) for n in (i.get("Name"), i.get("OriginalTitle")) if n}
            and (not year or str(i.get("ProductionYear")) == str(year))
        ]
        return next((i for i in matches if i.get("Path") and not str(i["Path"]).lower().endswith(".strm")), matches[0] if matches else None)

    async def library_match(
        self, title: str, year: int | None, tmdb_id: int | None = None, imdb_id: str | None = None,
    ) -> tuple[str, dict[str, Any] | None]:
        item = await self.find_movie(title, year, tmdb_id, imdb_id)
        if not item:
            return "not_found", None
        path = str(item.get("Path") or "")
        return ("not_found", item) if not path else ("strm" if path.lower().endswith(".strm") else "in_library", item)

    async def versions(self, tmdb_id: int | None, imdb_id: str | None = None) -> list[dict[str, Any]]:
        if not settings.emby_base_url or not settings.emby_api_key:
            return []
        params: dict[str, Any] = {**self._params(), "IncludeItemTypes": "Movie", "Recursive": "true", "Fields": "Path,MediaSources", "Limit": 20}
        async with self._client() as client:
            items = await self._items_by_provider(client, params, tmdb_id, imdb_id)
        by_path: dict[str, dict[str, Any]] = {}
        for item in items:
            for src in item.get("MediaSources") or [{"Path": item.get("Path"), "Name": item.get("Name")}]:
                path = str(src.get("Path") or item.get("Path") or "")
                if not path or path.lower().endswith(".strm"):
                    continue
                video = next((s for s in src.get("MediaStreams") or [] if s.get("Type") == "Video"), {})
                ver = {
                    "name": path.rsplit("/", 1)[-1], "size": src.get("Size") or None,
                    "resolution": f"{video['Width']}×{video['Height']}" if video.get("Width") and video.get("Height") else None,
                    "tier": quality_tier(video.get("Width"), video.get("Height")),
                }
                known = by_path.get(path)
                if known is None or (known["tier"] is None and ver["tier"] is not None):
                    by_path[path] = ver
        return list(by_path.values())

    async def played_movies(self) -> tuple[set[int], set[str]]:
        if not settings.emby_base_url or not settings.emby_api_key:
            return set(), set()
        tmdb_ids, imdb_ids = set(), set()
        async with self._client() as client:
            users = await self._get(client, "/emby/Users", self._params())
            for uid in [str(u["Id"]) for u in users if u.get("Id")][:10]:
                start = 0
                while True:
                    body = await self._get(client, f"/emby/Users/{uid}/Items", {
                        **self._params(), "IncludeItemTypes": "Movie", "Recursive": "true", "Filters": "IsPlayed",
                        "Fields": "ProviderIds", "StartIndex": start, "Limit": 500,
                    })
                    items = body.get("Items", [])
                    for item in items:
                        prov = {str(k).lower(): str(v) for k, v in (item.get("ProviderIds") or {}).items()}
                        if prov.get("tmdb", "").isdigit():
                            tmdb_ids.add(int(prov["tmdb"]))
                        if prov.get("imdb"):
                            imdb_ids.add(prov["imdb"].lower())
                    start += len(items)
                    if not items or start >= int(body.get("TotalRecordCount") or 0):
                        break
        return tmdb_ids, imdb_ids

    async def poster(self, item_id: str) -> tuple[bytes, str]:
        if not settings.emby_base_url or not settings.emby_api_key:
            raise RuntimeError("未配置 Emby")
        async with self._client() as client:
            resp = await safe_request(
                client, "GET", f"/emby/Items/{item_id}/Images/Primary",
                params={**self._params(), "maxHeight": 720, "quality": 90}, label="Emby 地址", allow_private=True,
            )
            resp.raise_for_status()
        return resp.content, resp.headers.get("content-type", "image/jpeg").split(";", 1)[0]

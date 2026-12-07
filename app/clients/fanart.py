"""fanart.tv：海报与剧照。"""

from __future__ import annotations

import re
from typing import Any, Callable

import httpx

from ..config import settings
from ..outbound import safe_request
from ..util import to_int
from ._pool import fetch_image, tmdb_proxy

FANART_POSTER_MAX_BYTES = 8 * 1024 * 1024
FANART_POSTER_URL = re.compile(
    r"https://assets\.fanart\.tv/fanart/(?:movies/\d+/(?:movieposter|moviebackground)/)?[A-Za-z0-9._-]+\.(?:jpg|jpeg|png)"
)


def fanart_poster_rank(poster: dict[str, Any], original_language: str | None) -> tuple[int, int]:
    lang = str(poster.get("lang") or "").lower()
    order = {"00": 1, "": 1, "en": 2}
    if original_language:
        order[original_language.lower()] = 0
    return order.get(lang, 3), -to_int(poster.get("likes"))


class FanartClient:
    base_url = "https://webservice.fanart.tv/v3"

    async def _movie(self, movie_id: int | str) -> httpx.Response:
        proxy = tmdb_proxy()
        async with httpx.AsyncClient(timeout=settings.mp_timeout_seconds, follow_redirects=False, proxy=proxy) as client:
            return await safe_request(
                client, "GET", f"{self.base_url}/movies/{movie_id}",
                headers={"api-key": settings.fanart_api_key.strip()}, label="Fanart 地址", proxy_mode=bool(proxy),
            )

    async def check(self) -> dict[str, Any]:
        if not settings.fanart_api_key:
            return {"ok": False, "configured": False, "message": "未配置 Fanart API Key"}
        resp = await self._movie(550)
        if resp.status_code in {401, 403}:
            return {"ok": False, "configured": True, "message": "Fanart API Key 无效"}
        resp.raise_for_status()
        return {"ok": True, "configured": True}

    async def _best_media_url(self, tmdb_id: int, field: str, rank_fn: Callable[[dict[str, Any]], Any]) -> str:
        if not settings.fanart_api_key:
            raise RuntimeError("请先在馆务中填写 Fanart API Key")
        resp = await self._movie(int(tmdb_id))
        if resp.status_code == 404:
            return ""
        resp.raise_for_status()
        items = []
        for entry in resp.json().get(field) or []:
            if isinstance(entry, dict):
                url = re.sub(r"^http://", "https://", str(entry.get("url") or "").strip())
                if FANART_POSTER_URL.fullmatch(url):
                    items.append({**entry, "url": url})
        return str(min(items, key=rank_fn)["url"]) if items else ""

    async def movie_poster_url(self, tmdb_id: int, original_language: str | None = None) -> str:
        return await self._best_media_url(tmdb_id, "movieposter", lambda p: fanart_poster_rank(p, original_language))

    async def movie_background_url(self, tmdb_id: int) -> str:
        return await self._best_media_url(tmdb_id, "moviebackground", lambda p: (str(p.get("lang") or "").lower() not in {"", "00"}, -to_int(p.get("likes"))))

    async def background_image(self, url: str) -> tuple[bytes, str]:
        return await fetch_image(url, label="Fanart 剧照", proxy=tmdb_proxy(), max_bytes=FANART_POSTER_MAX_BYTES)

    async def poster_image(self, poster_url: str) -> tuple[bytes, str]:
        proxy = tmdb_proxy()
        async with httpx.AsyncClient(timeout=settings.mp_timeout_seconds, follow_redirects=False, proxy=proxy) as client:
            resp = None
            for url in (poster_url.replace("/fanart/", "/bigpreview/", 1), poster_url):
                resp = await safe_request(client, "GET", url, label="Fanart 海报", proxy_mode=bool(proxy), max_response_bytes=FANART_POSTER_MAX_BYTES)
                if resp.status_code != 404:
                    break
            assert resp is not None
            resp.raise_for_status()
        return resp.content, resp.headers.get("content-type", "image/jpeg").split(";", 1)[0]

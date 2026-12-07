"""TMDB：识别、片名译名、海报与详情。"""

from __future__ import annotations

import asyncio
from typing import Any

import httpx

from ..config import public_endpoint_url, settings
from ..outbound import safe_request
from ._pool import fetch_image, tmdb_proxy

TMDB_POSTER_MAX_BYTES = 4 * 1024 * 1024


class TMDBClient:
    base_url = "https://api.themoviedb.org/3"

    def _auth(self) -> tuple[dict[str, str], dict[str, str]]:
        key = settings.tmdb_api_key.strip()
        if not key:
            return {}, {}
        return ({"Authorization": f"Bearer {key}"}, {}) if key.startswith("eyJ") else ({}, {"api_key": key})

    async def _get(self, path: str, params: dict[str, Any]) -> httpx.Response:
        headers, _ = self._auth()
        req_path = str(path or "").lstrip("/")
        if not req_path:
            raise ValueError("TMDB 请求路径不能为空")
        base_url = f"{self.base_url.rstrip('/')}/"
        last_error: Exception | None = None
        for attempt in range(3):
            try:
                proxy = tmdb_proxy()
                async with httpx.AsyncClient(base_url=base_url, headers=headers, timeout=settings.mp_timeout_seconds, proxy=proxy) as client:
                    resp = await safe_request(client, "GET", req_path, params=params, label="TMDB 地址", proxy_mode=bool(proxy))
                    resp.raise_for_status()
                    return resp
            except (httpx.TimeoutException, httpx.NetworkError) as exc:
                last_error = exc
                if attempt < 2:
                    await asyncio.sleep(0.5 * (attempt + 1))
            except httpx.HTTPStatusError as exc:
                if exc.response.status_code in {429, 500, 502, 503, 504} and attempt < 2:
                    last_error = exc
                    await asyncio.sleep(1.0 * (attempt + 1))
                    continue
                raise
        endpoint = (public_endpoint_url(settings.outbound_proxy_url) or "已配置代理") if tmdb_proxy() else "直连"
        raise RuntimeError(f"TMDB 网络连接失败（{endpoint}）：{type(last_error).__name__}") from last_error

    async def _json(self, path: str, *, require_key: bool = False, with_lang: bool = False, **extra: Any) -> Any:
        if require_key and not settings.tmdb_api_key:
            raise RuntimeError("请先在馆务中填写 TMDB API Key")
        _, auth_params = self._auth()
        params: dict[str, Any] = {**auth_params, **extra}
        if with_lang:
            params.setdefault("language", settings.tmdb_language)
        return (await self._get(path, params)).json()

    async def check(self) -> dict[str, Any]:
        if not settings.tmdb_api_key:
            return {"ok": False, "configured": False, "message": "未配置 TMDB API Key"}
        _, params = self._auth()
        await self._get("/configuration", params)
        return {"ok": True, "configured": True}

    async def search_movie(self, title: str, year: int | None = None, language: str | None = None) -> list[dict[str, Any]]:
        extra: dict[str, Any] = {"query": title, "language": language or settings.tmdb_language}
        if year:
            extra["year"] = year
        return (await self._json("/search/movie", require_key=True, **extra)).get("results", [])

    async def find_by_imdb(self, imdb_id: str) -> list[dict[str, Any]]:
        if not settings.tmdb_api_key or not imdb_id:
            return []
        return (await self._json(f"/find/{imdb_id}", with_lang=True, external_source="imdb_id")).get("movie_results", [])

    async def movie_external_ids(self, tmdb_id: int) -> dict[str, Any]:
        return await self._json(f"/movie/{tmdb_id}/external_ids")

    async def movie_translations(self, tmdb_id: int) -> list[dict[str, Any]]:
        data = await self._json(f"/movie/{int(tmdb_id)}/translations")
        return data.get("translations", []) if isinstance(data, dict) else []

    async def movie_alternative_titles(self, tmdb_id: int) -> list[str]:
        data = await self._json(f"/movie/{int(tmdb_id)}/alternative_titles")
        return [str(i.get("title") or "").strip() for i in data.get("titles", []) if str(i.get("title") or "").strip()]

    async def movie_details(self, tmdb_id: int) -> dict[str, Any]:
        return await self._json(f"/movie/{int(tmdb_id)}", require_key=True, with_lang=True)

    async def collection_details(self, collection_id: int) -> dict[str, Any]:
        return await self._json(f"/collection/{int(collection_id)}", with_lang=True)

    async def search_person(self, query: str) -> list[dict[str, Any]]:
        return list((await self._json("/search/person", with_lang=True, query=query, include_adult="false")).get("results", []))

    async def person_details(self, person_id: int) -> dict[str, Any]:
        return await self._json(f"/person/{int(person_id)}", with_lang=True)

    async def person_movie_credits(self, person_id: int) -> dict[str, Any]:
        return await self._json(f"/person/{int(person_id)}/movie_credits", with_lang=True)

    async def tv_details(self, tmdb_id: int) -> dict[str, Any]:
        return await self._json(f"/tv/{int(tmdb_id)}", require_key=True, with_lang=True)

    async def poster_image(self, poster_path: str, size: str = "w342") -> tuple[bytes, str]:
        return await fetch_image(
            f"https://image.tmdb.org/t/p/{size}{poster_path}", label="TMDB 海报",
            proxy=tmdb_proxy(), max_bytes=TMDB_POSTER_MAX_BYTES,
        )

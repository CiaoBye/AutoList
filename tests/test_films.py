"""影片：以影片为中心的状态计算、海报与剧照、藏馆 / 挑选 / 动态接口与身份修正。"""

from __future__ import annotations

import json
import os
import tempfile
import unittest
import time
from pathlib import Path
from unittest.mock import AsyncMock, patch

import httpx
from fastapi import HTTPException

from app.api import films as film_routes
from app.api import home as home_routes
from app.api import images as image_routes
from app.api import picks as pick_routes
from app.api import system as system_routes
from app.api import timeline as timeline_routes
from app.api.playlists import playlist_item_poster
from app.clients import EmbyClient, TMDBClient
from app.config import settings
from app.database import SCHEMA_VERSION, connect
from app.security import is_signed_media_path
from app.services import films as film_service
from app.services.recognition import persist_tmdb_item
from app.util import to_int, utc_now
from app import state
from tests.support import FilmFixture, IsolatedAppTestCase, SeededPlaylistTestCase

PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 32


class FilmStatusTests(FilmFixture):
    async def test_every_status_is_resolved_in_priority_order(self) -> None:
        result = await self._films()
        by_id = {film["id"]: film for film in result["items"]}
        expected = {
            "in_library": "in_library", "missing": "missing", "unchecked": "unchecked",
            "unrecognized": "unrecognized", "candidates": "candidates", "selected": "selected",
            "downloading": "downloading", "no_eligible": "missing", "submit_failed": "missing", "strm": "missing",
        }
        for key, status in expected.items():
            with self.subTest(item=key):
                self.assertEqual(by_id[self.items[key]]["status"], status)
        self.assertEqual(by_id[self.items["no_eligible"]]["issues"], ["no_eligible"])
        self.assertEqual(by_id[self.items["submit_failed"]]["issues"], ["submit_failed"])
        # 购物车中的候选没有进程内下载上下文：提示需要重新寻片。
        self.assertEqual(by_id[self.items["selected"]]["issues"], ["context_expired"])
        self.assertEqual(by_id[self.items["candidates"]]["issues"], [])
        self.assertEqual(by_id[self.items["downloading"]]["transfer"], "waiting_library")
        self.assertEqual(result["counts"]["all"], 10)
        self.assertEqual(result["counts"]["missing"], 4)
        self.assertEqual(result["counts"]["issue:no_eligible"], 1)

    async def test_a_film_already_in_the_library_carries_no_leftover_submit_failure(self) -> None:
        # 提交时 MoviePilot 超时记成了失败，种子其实已加入、下完并入馆：这部影片不该再带“提交失败”。
        with connect() as conn:
            conn.execute("UPDATE playlist_items SET library_state='in_library' WHERE id=?", (self.items["submit_failed"],))
        result = await self._films()
        film = next(item for item in result["items"] if item["id"] == self.items["submit_failed"])
        self.assertEqual((film["status"], film["issues"]), ("in_library", []))
        self.assertEqual(result["counts"].get("issue:submit_failed", 0), 0)

    async def test_unknown_library_state_is_never_reported_as_missing(self) -> None:
        result = await self._films(status="unchecked")
        self.assertEqual([film["id"] for film in result["items"]], [self.items["unchecked"]])
        self.assertEqual(result["items"][0]["status_label"], "待核对")

    async def test_active_transmission_download_is_detected(self) -> None:
        torrents = [{"hashString": "hash7", "name": "Movie.downloading.2007.1080p.x265-CHD", "status": 4, "percentDone": 0.4}]
        with patch("app.services.films._current_downloads_cached", new=AsyncMock(return_value=(torrents, "known_present"))):
            result = await film_routes.films(playlist_id=self.playlist_id, status="downloading", q="", page=1, page_size=60)
        self.assertEqual(result["items"][0]["transfer"], "active")

    async def test_active_search_takes_precedence_over_missing(self) -> None:
        with connect() as conn:
            conn.execute(
                """INSERT INTO search_tasks(playlist_id,range_start,range_end,status,total,item_ids_json,created_at,updated_at)
                   VALUES(?,?,?,?,?,?,?,?)""",
                (self.playlist_id, 2, 2, "running", 1, json.dumps([self.items["missing"]]), utc_now(), utc_now()),
            )
        result = await self._films(status="searching")
        self.assertEqual([film["id"] for film in result["items"]], [self.items["missing"]])

    async def test_filters_query_and_paging(self) -> None:
        issue = await self._films(status="issue:submit_failed")
        self.assertEqual([film["id"] for film in issue["items"]], [self.items["submit_failed"]])
        searched = await self._films(q="电影candidates")
        self.assertEqual([film["id"] for film in searched["items"]], [self.items["candidates"]])
        self.assertEqual(searched["counts"]["all"], 1)
        paged = await self._films(page=99, page_size=3)
        self.assertEqual((paged["page"], paged["pages"], len(paged["items"])), (4, 4, 1))
        with self.assertRaises(HTTPException) as invalid:
            await self._films(status="bogus")
        self.assertEqual(invalid.exception.status_code, 422)
        with self.assertRaises(HTTPException) as missing:
            await self._films(playlist_id=999)
        self.assertEqual(missing.exception.status_code, 404)

    async def test_film_detail_splits_candidates_and_sanitizes_history(self) -> None:
        with self._no_transmission():
            detail = await film_routes.film_detail(self.items["no_eligible"])
            failed = await film_routes.film_detail(self.items["submit_failed"])
            selected = await film_routes.film_detail(self.items["selected"])
        self.assertEqual(detail["candidates"], [])
        self.assertEqual(detail["excluded_summary"], [{"reason": "WEB-DL 已排除", "count": 1}])
        self.assertEqual(detail["search"]["sites"], 1)
        self.assertNotIn("SECRET_PASSKEY", json.dumps(failed["history"], ensure_ascii=False))
        self.assertEqual(selected["candidates"][0]["in_selection"], 1)
        self.assertFalse(selected["candidates"][0]["context_available"])
        with self.assertRaises(HTTPException) as missing:
            await film_routes.film_detail(99999)
        self.assertEqual(missing.exception.status_code, 404)

    async def test_home_summarises_todos_and_recent(self) -> None:
        with self._no_transmission(), patch("app.api.home.hydrate_recent_emby_posters", new=AsyncMock()):
            home = await home_routes.home(playlist_id=None)
        todos = {todo["key"]: todo["count"] for todo in home["todos"]}
        self.assertEqual(home["playlist_id"], self.playlist_id)
        # 缺片 4 部中有 1 部无合格资源，不再重复提示寻片。
        self.assertEqual(todos["search_missing"], 3)
        self.assertEqual(todos["pick"], 1)
        self.assertEqual(todos["submit"], 1)
        self.assertEqual(todos["unrecognized"], 1)
        self.assertEqual(todos["unchecked"], 1)
        self.assertEqual([film["id"] for film in home["recent"]], [self.items["in_library"]])
        # “接下来寻片”与寻片按钮同一范围：可寻片的缺片，按片单顺序。
        self.assertEqual(len(home["up_next"]), todos["search_missing"])
        self.assertTrue(all(film["status"] == "missing" and "no_eligible" not in film["issues"] for film in home["up_next"]))
        ranks = [film["rank_no"] for film in home["up_next"]]
        self.assertEqual(ranks, sorted(ranks))



class FilmSearchTests(FilmFixture):
    async def test_single_film_search_creates_snapshot_task(self) -> None:
        with patch("app.api.films.run_search", new=AsyncMock()):
            created = await film_routes.search_film(self.items["missing"])
        with connect() as conn:
            task = conn.execute("SELECT * FROM search_tasks WHERE id=?", (created["id"],)).fetchone()
        self.assertEqual(json.loads(task["item_ids_json"]), [self.items["missing"]])
        self.assertEqual((task["trigger"], task["total"], task["status"]), ("film", 1, "queued"))
        self.assertEqual(json.loads(task["site_ids_json"]), [self.site_id])
        with self.assertRaises(HTTPException) as duplicate:
            await film_routes.search_film(self.items["missing"])
        self.assertEqual(duplicate.exception.status_code, 409)

    async def test_single_film_search_rejects_library_items_and_missing_sites(self) -> None:
        with self.assertRaises(HTTPException) as in_library:
            await film_routes.search_film(self.items["in_library"])
        self.assertEqual(in_library.exception.status_code, 409)
        with connect() as conn:
            conn.execute("UPDATE pt_sites SET search_enabled=0")
        with self.assertRaises(HTTPException) as no_sites:
            await film_routes.search_film(self.items["missing"])
        self.assertEqual(no_sites.exception.status_code, 422)


class TmdbPosterTests(FilmFixture):
    async def test_poster_url_requires_tmdb_configuration(self) -> None:
        settings.tmdb_api_key = ""
        result = await self._films(status="missing")
        self.assertTrue(all(film["poster_url"] is None for film in result["items"]))
        settings.tmdb_api_key = "tmdb-test"
        result = await self._films(status="missing")
        self.assertTrue(all(film["poster_url"].startswith("/api/playlist-items/") for film in result["items"]))
        self.assertTrue(is_signed_media_path(f"/api/playlist-items/{self.items['missing']}/tmdb-poster"))

    async def test_poster_path_is_backfilled_validated_and_cached(self) -> None:
        settings.tmdb_api_key = "tmdb-test"
        item_id = self.items["missing"]
        details = AsyncMock(return_value={"poster_path": "/abc123.jpg"})
        image = AsyncMock(return_value=(PNG, "image/png"))
        with patch("app.api.images.TMDBClient.movie_details", new=details), \
             patch("app.api.images.TMDBClient.poster_image", new=image):
            first = await image_routes.playlist_item_tmdb_poster(item_id)
            second = await image_routes.playlist_item_tmdb_poster(item_id)
        self.assertEqual((first.status_code, first.media_type), (200, "image/png"))
        self.assertEqual(second.body, PNG)
        details.assert_awaited_once()
        image.assert_awaited_once_with("/abc123.jpg")
        with connect() as conn:
            stored = conn.execute("SELECT tmdb_poster_path FROM playlist_items WHERE id=?", (item_id,)).fetchone()[0]
        self.assertEqual(stored, "/abc123.jpg")

    async def test_unsafe_or_missing_poster_paths_are_rejected(self) -> None:
        settings.tmdb_api_key = "tmdb-test"
        item_id = self.items["candidates"]
        with patch("app.api.images.TMDBClient.movie_details", new=AsyncMock(return_value={"poster_path": "https://evil.example/x.jpg"})):
            with self.assertRaises(HTTPException) as rejected:
                await image_routes.playlist_item_tmdb_poster(item_id)
        self.assertEqual(rejected.exception.status_code, 404)
        with connect() as conn:
            stored = conn.execute("SELECT tmdb_poster_path FROM playlist_items WHERE id=?", (item_id,)).fetchone()[0]
        # 记住“没有海报”，之后不再重复请求 TMDB，列表也不再生成海报地址。
        self.assertEqual(stored, "")
        result = await self._films(status="candidates")
        self.assertIsNone(result["items"][0]["poster_url"])
        with self.assertRaises(HTTPException) as unrecognized:
            await image_routes.playlist_item_tmdb_poster(self.items["unrecognized"])
        self.assertEqual(unrecognized.exception.status_code, 404)

    async def test_poster_endpoint_without_tmdb_key_is_not_found(self) -> None:
        settings.tmdb_api_key = ""
        with self.assertRaises(HTTPException) as raised:
            await image_routes.playlist_item_tmdb_poster(self.items["missing"])
        self.assertEqual(raised.exception.status_code, 404)

    async def test_recognition_persists_only_tmdb_shaped_paths(self) -> None:
        item_id = self.items["missing"]
        persist_tmdb_item(item_id, {"id": 5, "title": "T", "original_title": "T", "release_date": "2001-01-01", "poster_path": "/ok_1.png"})
        persist_tmdb_item(item_id, {"id": 5, "title": "T", "original_title": "T", "release_date": "2001-01-01", "poster_path": "../x"})
        with connect() as conn:
            stored = conn.execute("SELECT tmdb_poster_path FROM playlist_items WHERE id=?", (item_id,)).fetchone()[0]
        self.assertEqual(stored, "/ok_1.png")


# 当前 fanart.tv 返回的地址格式；早期的 /fanart/movies/<编号>/movieposter/ 格式同样接受。
FANART_URL = "https://assets.fanart.tv/fanart/movie-5213f9ee6ab1b.jpg"
LEGACY_FANART_URL = "https://assets.fanart.tv/fanart/movies/102/movieposter/movie-legacy.jpg"


class FanartPosterTests(FilmFixture):
    def _fanart_row(self, item_id: int) -> str | None:
        with connect() as conn:
            return conn.execute("SELECT fanart_poster_url FROM playlist_items WHERE id=?", (item_id,)).fetchone()[0]

    async def test_poster_url_prefers_fanart_only_when_configured(self) -> None:
        settings.tmdb_api_key = "tmdb-test"
        settings.fanart_api_key = ""
        result = await self._films(status="missing")
        self.assertTrue(all("/tmdb-poster" in film["poster_url"] for film in result["items"]))
        settings.fanart_api_key = "fanart-test"
        result = await self._films(status="missing")
        self.assertTrue(all("/fanart-poster?v=pending" in film["poster_url"] for film in result["items"]))
        self.assertTrue(is_signed_media_path(f"/api/playlist-items/{self.items['missing']}/fanart-poster"))
        # 已确认 fanart.tv 没有海报的影片回到 TMDB 海报；未识别的影片没有海报。
        with connect() as conn:
            conn.execute("UPDATE playlist_items SET fanart_poster_url='' WHERE id=?", (self.items["missing"],))
        with patch("app.api.films.TMDBClient.movie_details", new=AsyncMock(return_value={})):
            detail = await film_routes.film_detail(self.items["missing"])
        self.assertIn("/tmdb-poster", detail["poster_url"])
        unrecognized = await film_routes.film_detail(self.items["unrecognized"])
        self.assertIsNone(unrecognized["poster_url"])

    async def test_best_poster_is_chosen_stored_and_cached(self) -> None:
        settings.fanart_api_key = "fanart-test"
        settings.tmdb_language = "zh-CN"
        item_id = self.items["missing"]
        with connect() as conn:
            conn.execute("UPDATE playlist_items SET tmdb_original_language='ja' WHERE id=?", (item_id,))
        payload = {"movieposter": [
            {"url": "https://evil.example/x.jpg", "lang": "ja", "likes": "99"},
            {"url": FANART_URL.replace("movie-", "zh-"), "lang": "zh", "likes": "80"},
            {"url": FANART_URL.replace("movie-", "en-"), "lang": "en", "likes": "50"},
            {"url": FANART_URL.replace("movie-", "textless-"), "lang": "00", "likes": "40"},
            {"url": FANART_URL.replace("https://", "http://"), "lang": "ja", "likes": "3"},
            {"url": FANART_URL.replace("movie-", "ja-low-"), "lang": "ja", "likes": "1"},
            {"url": LEGACY_FANART_URL, "lang": "ja", "likes": "2"},
        ]}
        lookup = AsyncMock(return_value=httpx.Response(200, json=payload, request=httpx.Request("GET", "https://webservice.fanart.tv/v3/movies/102")))
        image = AsyncMock(return_value=(PNG, "image/png"))
        with patch("app.clients.FanartClient._movie", new=lookup), \
             patch("app.api.images.FanartClient.poster_image", new=image):
            first = await image_routes.playlist_item_fanart_poster(item_id)
            second = await image_routes.playlist_item_fanart_poster(item_id)
        self.assertEqual((first.status_code, first.media_type, second.body), (200, "image/png", PNG))
        # 未带版本号（待定地址）只短期缓存；带上当前海报的版本号才长期缓存。
        self.assertEqual(first.headers["Cache-Control"], image_routes.FALLBACK_POSTER_CACHE)
        versioned = await image_routes.playlist_item_fanart_poster(item_id, film_service.fanart_version(FANART_URL))
        self.assertIn("max-age=604800", versioned.headers["Cache-Control"])
        lookup.assert_awaited_once_with(102)
        # 非 fanart.tv 地址被丢弃；日语片取日文版（不看 TMDB 显示语言），同语言取点赞多的，http 统一为 https。
        image.assert_awaited_once_with(FANART_URL)
        self.assertEqual(self._fanart_row(item_id), FANART_URL)
        result = await self._films(status="missing")
        film = next(film for film in result["items"] if film["id"] == item_id)
        self.assertIn(f"v={film_service.fanart_version(FANART_URL)}", film["poster_url"])

    async def test_poster_language_order_follows_original_language(self) -> None:
        from app.clients import fanart_poster_rank

        posters = [{"lang": lang, "likes": "1"} for lang in ("fr", "en", "00", "ja")]
        order = lambda language: [p["lang"] for p in sorted(posters, key=lambda p: fanart_poster_rank(p, language))]
        self.assertEqual(order("ja"), ["ja", "00", "en", "fr"])
        self.assertEqual(order("en"), ["en", "00", "fr", "ja"])
        # 原语言未知时：无字版、英文版优先。
        self.assertEqual(order(None), ["00", "en", "fr", "ja"])

    async def test_original_language_is_backfilled_from_tmdb_once(self) -> None:
        settings.fanart_api_key = "fanart-test"
        settings.tmdb_api_key = "tmdb-test"
        item_id = self.items["missing"]
        details = AsyncMock(return_value={"original_language": "cn"})
        posters = AsyncMock(return_value="")
        tmdb = AsyncMock(return_value=image_routes.Response(content=PNG, media_type="image/png"))
        with patch("app.api.images.TMDBClient.movie_details", new=details), \
             patch("app.api.images.FanartClient.movie_poster_url", new=posters), \
             patch("app.api.images.playlist_item_tmdb_poster", new=tmdb):
            await image_routes.playlist_item_fanart_poster(item_id)
        # 粤语片（TMDB 记为 cn）按中文海报挑选。
        posters.assert_awaited_once_with(102, "zh")
        with connect() as conn:
            stored = conn.execute("SELECT tmdb_original_language FROM playlist_items WHERE id=?", (item_id,)).fetchone()[0]
        self.assertEqual(stored, "zh")

    async def test_missing_fanart_poster_falls_back_and_is_remembered(self) -> None:
        settings.fanart_api_key = "fanart-test"
        settings.tmdb_api_key = "tmdb-test"
        item_id = self.items["missing"]
        with connect() as conn:
            conn.execute("UPDATE playlist_items SET tmdb_original_language='en' WHERE id=?", (item_id,))
        tmdb = AsyncMock(return_value=image_routes.Response(content=PNG, media_type="image/png"))
        with patch("app.clients.FanartClient._movie", new=AsyncMock(return_value=httpx.Response(404, json={}))), \
             patch("app.api.images.playlist_item_tmdb_poster", new=tmdb):
            response = await image_routes.playlist_item_fanart_poster(item_id)
        self.assertEqual(response.body, PNG)
        self.assertEqual(response.headers["Cache-Control"], image_routes.FALLBACK_POSTER_CACHE)
        self.assertEqual(self._fanart_row(item_id), "")

    async def test_lookup_failure_falls_back_without_remembering(self) -> None:
        settings.fanart_api_key = "fanart-test"
        settings.tmdb_api_key = "tmdb-test"
        item_id = self.items["missing"]
        tmdb = AsyncMock(return_value=image_routes.Response(content=PNG, media_type="image/png"))
        with patch("app.clients.FanartClient._movie", new=AsyncMock(side_effect=httpx.ConnectError("down"))), \
             patch("app.api.images.playlist_item_tmdb_poster", new=tmdb):
            response = await image_routes.playlist_item_fanart_poster(item_id)
        self.assertEqual(response.body, PNG)
        self.assertIsNone(self._fanart_row(item_id))
        with self.assertRaises(HTTPException) as unrecognized:
            await image_routes.playlist_item_fanart_poster(self.items["unrecognized"])
        self.assertEqual(unrecognized.exception.status_code, 404)

    async def test_both_fanart_url_formats_are_accepted(self) -> None:
        from app.clients import FANART_POSTER_URL

        self.assertTrue(FANART_POSTER_URL.fullmatch(FANART_URL))
        self.assertTrue(FANART_POSTER_URL.fullmatch(LEGACY_FANART_URL))
        self.assertFalse(FANART_POSTER_URL.fullmatch("https://assets.fanart.tv/fanart/../x.jpg/evil"))
        self.assertFalse(FANART_POSTER_URL.fullmatch("https://evil.example/fanart/movie.jpg"))

    async def test_upgrade_rechecks_films_wrongly_marked_without_poster_once(self) -> None:
        from app.database import initialize

        with connect() as conn:
            conn.execute("UPDATE playlist_items SET fanart_poster_url='' WHERE id=?", (self.items["missing"],))
            conn.execute("PRAGMA user_version=6")
        initialize()
        self.assertIsNone(self._fanart_row(self.items["missing"]))
        # 之后确认没有海报的记录不再被清掉。
        with connect() as conn:
            conn.execute("UPDATE playlist_items SET fanart_poster_url='' WHERE id=?", (self.items["missing"],))
        initialize()
        self.assertEqual(self._fanart_row(self.items["missing"]), "")

    async def test_reidentification_resets_fanart_poster(self) -> None:
        item_id = self.items["missing"]
        with connect() as conn:
            conn.execute("UPDATE playlist_items SET fanart_poster_url=? WHERE id=?", (FANART_URL, item_id))
        media = {"id": 102, "title": "T", "original_title": "T", "release_date": "2001-01-01"}
        persist_tmdb_item(item_id, media)
        self.assertEqual(self._fanart_row(item_id), FANART_URL)
        persist_tmdb_item(item_id, {**media, "id": 999})
        self.assertIsNone(self._fanart_row(item_id))
        with connect() as conn:
            conn.execute("UPDATE playlist_items SET fanart_poster_url=? WHERE id=?", (FANART_URL, item_id))
        film_service.reidentify_item(item_id, {**media, "id": 1000})
        self.assertIsNone(self._fanart_row(item_id))

    async def test_settings_keep_fanart_key_server_side(self) -> None:
        from app.main import app

        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            saved = await client.put("/api/settings", json={"fanart_api_key": "fanart-secret-value"})
            self.assertEqual(saved.status_code, 200)
            self.assertEqual(saved.json()["fanart_api_key"], "")
            self.assertTrue(saved.json()["fanart_api_key_configured"])
            self.assertNotIn("fanart-secret-value", saved.text)
            kept = await client.put("/api/settings", json={"fanart_api_key": None})
            self.assertTrue(kept.json()["fanart_api_key_configured"])
            cleared = await client.put("/api/settings", json={"clear_fanart_api_key": True})
            self.assertFalse(cleared.json()["fanart_api_key_configured"])


class NextEntryTests(IsolatedAppTestCase):
    async def test_schema_has_poster_column(self) -> None:
        with connect() as conn:
            columns = {row["name"] for row in conn.execute("PRAGMA table_info(playlist_items)")}
            version = conn.execute("PRAGMA user_version").fetchone()[0]
        self.assertIn("tmdb_poster_path", columns)
        self.assertEqual(version, SCHEMA_VERSION)
        self.assertGreaterEqual(SCHEMA_VERSION, 5)

    async def test_root_reports_missing_build_and_serves_index(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            index = Path(directory) / "index.html"
            with patch.object(system_routes, "UI_INDEX", index):
                missing = await system_routes.index()
                index.write_text("<!doctype html><title>ui</title>", encoding="utf-8")
                served = await system_routes.index()
        self.assertEqual(missing.status_code, 503)
        self.assertIn("npm", missing.body.decode("utf-8"))
        self.assertEqual(served.status_code, 200)
        self.assertEqual(served.headers["cache-control"], "no-cache, must-revalidate")

    async def test_entry_is_public_but_film_api_requires_token(self) -> None:
        import httpx

        from app.main import app

        os.environ["AUTOLIST_ACCESS_TOKEN"] = "x" * 20 + "abcdefghijklmnop"
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            entry = await client.get("/")
            films = await client.get("/api/films")
            poster = await client.get("/api/playlist-items/1/tmdb-poster")
        self.assertNotIn(entry.status_code, {401, 403})
        self.assertEqual(films.status_code, 401)
        self.assertEqual(poster.status_code, 401)

    async def test_film_status_labels_cover_every_status(self) -> None:
        self.assertEqual(set(film_service.FILM_STATUS_LABELS), set(film_service.FILM_STATUSES))


class CandidateTaskChainTests(FilmFixture):
    def _followup(self, conn, parent_id: int, trigger: str, candidate_id: str, site: str) -> int:
        now = utc_now()
        task_id = to_int(conn.execute(
            """INSERT INTO search_tasks(playlist_id,range_start,range_end,status,total,parent_task_id,trigger,created_at,updated_at)
               VALUES(?,?,?,?,?,?,?,?,?)""",
            (self.playlist_id, 5, 5, "completed", 1, parent_id, trigger, now, now),
        ).lastrowid)
        conn.execute(
            """INSERT INTO candidates(
                 id,task_id,playlist_item_id,candidate_index,title,site_name,size,seeders,ranking,recommendation,
                 eligibility,resource_key,metadata_json,created_at
               ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (candidate_id, task_id, self.items["candidates"], 0, f"Other.{candidate_id}", site, 8_000_000_000, 5, 2,
             "preferred", "eligible", candidate_id, "{}", now),
        )
        return task_id

    async def test_retry_keeps_parent_candidates_but_restart_replaces_them(self) -> None:
        item_id = self.items["candidates"]
        with connect() as conn:
            retry_id = self._followup(conn, self.task_id, "retry", "cand-retry", "夏天")
        # “重试失败的站点”只补搜失败组合：原任务的候选仍然有效，与重试结果合并展示。
        with self._no_transmission():
            detail = await film_routes.film_detail(item_id)
        self.assertEqual({c["id"] for c in detail["candidates"]}, {self.candidate_ids["candidates"], "cand-retry"})
        self.assertEqual(detail["status"], "candidates")
        with connect() as conn:
            self._followup(conn, retry_id, "restart", "cand-restart", "秋天")
        # “重新开始”是完整范围重搜，只看它自己的结果。
        with self._no_transmission():
            detail = await film_routes.film_detail(item_id)
        self.assertEqual([c["id"] for c in detail["candidates"]], ["cand-restart"])


class PickQueueTests(FilmFixture):
    async def test_pick_queue_groups_selectable_and_blocked_films(self) -> None:
        with self._no_transmission():
            queue = await pick_routes.picks(playlist_id=self.playlist_id, status="all")
        # “全部”只放需要动手的；等待资源的影片只在它自己的分组里。
        self.assertEqual(queue["counts"], {"all": 2, "candidates": 1, "selected": 1, "upgrade": 0, "no_eligible": 1, "stalled": 0})
        self.assertNotIn(self.items["no_eligible"], [item["id"] for item in queue["items"]])
        with self._no_transmission():
            waiting = await pick_routes.picks(playlist_id=self.playlist_id, status="no_eligible")
        buckets = {item["id"]: item["bucket"] for item in queue["items"] + waiting["items"]}
        self.assertEqual(buckets[self.items["candidates"]], "candidates")
        self.assertEqual(buckets[self.items["selected"]], "selected")
        self.assertEqual(buckets[self.items["no_eligible"]], "no_eligible")
        by_id = {item["id"]: item for item in queue["items"] + waiting["items"]}
        self.assertTrue(by_id[self.items["candidates"]]["candidates"][0]["context_available"])
        self.assertEqual(by_id[self.items["selected"]]["candidates"][0]["in_selection"], 1)
        self.assertEqual(by_id[self.items["no_eligible"]]["candidates"], [])
        self.assertEqual(by_id[self.items["no_eligible"]]["excluded_count"], 1)
        with self._no_transmission():
            selected = await pick_routes.picks(playlist_id=self.playlist_id, status="selected")
        self.assertEqual([item["id"] for item in selected["items"]], [self.items["selected"]])
        with self.assertRaises(HTTPException) as invalid:
            await pick_routes.picks(playlist_id=None, status="bogus")
        self.assertEqual(invalid.exception.status_code, 422)


class TimelineTests(FilmFixture):
    async def test_timeline_merges_sources_and_filters(self) -> None:
        with patch("app.api.timeline.log_events", new=AsyncMock(return_value=[
            {"ts": "2099-01-01T00:00:00+00:00", "level": "INFO", "event": "playlist_imported", "detail": "导入片单【测试】"},
            {"ts": "2099-01-01T00:00:01+00:00", "level": "INFO", "event": "cookiecloud_sync", "detail": "不应出现"},
        ])):
            everything = await timeline_routes.timeline(type="all", film_id=None, limit=120)
            films = await timeline_routes.timeline(type="films", film_id=None, limit=120)
            system = await timeline_routes.timeline(type="system", film_id=None, limit=120)
            one = await timeline_routes.timeline(type="all", film_id=self.items["selected"], limit=120)
        kinds = {event["kind"] for event in everything["items"]}
        self.assertTrue({"submit", "search", "system"} <= kinds)
        # 日志只收录白名单事件，并按时间倒序。
        self.assertEqual(everything["items"][0]["title"], "导入片单")
        self.assertNotIn("不应出现", json.dumps(everything, ensure_ascii=False))
        self.assertNotIn("SECRET_PASSKEY", json.dumps(everything, ensure_ascii=False))
        self.assertTrue(all(event["film_id"] is not None for event in films["items"]))
        self.assertTrue(all(event["film_id"] is None for event in system["items"]))
        # 批量搜索任务包含该影片，按影片筛选时也要出现。
        self.assertEqual([event["kind"] for event in one["items"]], ["search"])
        with self.assertRaises(HTTPException) as invalid:
            await timeline_routes.timeline(type="bogus", film_id=None, limit=10)
        self.assertEqual(invalid.exception.status_code, 422)


class IdentityCorrectionTests(FilmFixture):
    async def asyncSetUp(self) -> None:
        await super().asyncSetUp()
        settings.tmdb_api_key = "tmdb-test"
        with connect() as conn:
            conn.execute(
                """UPDATE playlist_items SET tmdb_poster_path='/wrong.jpg', emby_item_id='99', emby_image_tag='tag'
                   WHERE id=?""",
                (self.items["missing"],),
            )

    def _row(self) -> dict:
        with connect() as conn:
            return dict(conn.execute("SELECT * FROM playlist_items WHERE id=?", (self.items["missing"],)).fetchone())

    async def test_recognize_replaces_identity_and_rechecks_emby(self) -> None:
        settings.emby_base_url, settings.emby_api_key = "http://emby.test", "emby-test"
        media = {"id": 4242, "title": "X圣治", "original_title": "CURE", "release_date": "1997-12-27",
                 "imdb_id": "tt0123948", "poster_path": "/cure.jpg"}
        with patch("app.api.films.recognize_item", new=AsyncMock(return_value=media)) as recognize, \
             patch("app.api.films.library_details", new=AsyncMock(return_value=("in_library", "501", "tag501"))), \
             self._no_transmission():
            detail = await film_routes.recognize_film(self.items["missing"])
        recognize.assert_awaited_once()
        self.assertEqual(recognize.await_args.args[0]["original_title"], "Movie missing")
        row = self._row()
        self.assertEqual((row["tmdb_id"], row["tmdb_title"], row["tmdb_poster_path"]), (4242, "X圣治", "/cure.jpg"))
        self.assertEqual((row["library_state"], row["emby_item_id"]), ("in_library", "501"))
        self.assertEqual(detail["status"], "in_library")

    async def test_recognize_without_match_keeps_existing_identity(self) -> None:
        with patch("app.api.films.recognize_item", new=AsyncMock(return_value=None)):
            with self.assertRaises(HTTPException) as raised:
                await film_routes.recognize_film(self.items["missing"])
        self.assertEqual(raised.exception.status_code, 422)
        self.assertEqual(self._row()["tmdb_id"], 102)

    async def test_manual_tmdb_assignment_clears_stale_media_links(self) -> None:
        settings.emby_base_url, settings.emby_api_key = "", ""
        details = {"id": 777, "title": "一一", "original_title": "一一", "release_date": "2000-05-14", "imdb_id": "tt0244316"}
        with patch("app.api.films.TMDBClient.movie_details", new=AsyncMock(return_value=details)), self._no_transmission():
            detail = await film_routes.set_film_tmdb(self.items["missing"], film_routes.FilmTmdbPayload(tmdb_id=777))
        row = self._row()
        self.assertEqual((row["tmdb_id"], row["tmdb_imdb_id"]), (777, "tt0244316"))
        # 没有海报路径时清空待补取；旧的 Emby 关联作废，未配置 Emby 时显示“待核对”。
        self.assertIsNone(row["tmdb_poster_path"])
        self.assertIsNone(row["emby_item_id"])
        self.assertEqual(detail["status"], "unchecked")

    async def test_manual_assignment_rejects_unknown_or_inconsistent_ids(self) -> None:
        import httpx

        request = httpx.Request("GET", "https://api.themoviedb.org/3/movie/5")
        not_found = httpx.HTTPStatusError("404", request=request, response=httpx.Response(404, request=request))
        with patch("app.api.films.TMDBClient.movie_details", new=AsyncMock(side_effect=not_found)):
            with self.assertRaises(HTTPException) as missing:
                await film_routes.set_film_tmdb(self.items["missing"], film_routes.FilmTmdbPayload(tmdb_id=5))
        self.assertEqual(missing.exception.status_code, 404)
        with patch("app.api.films.TMDBClient.movie_details", new=AsyncMock(return_value={"id": 6})):
            with self.assertRaises(HTTPException) as mismatch:
                await film_routes.set_film_tmdb(self.items["missing"], film_routes.FilmTmdbPayload(tmdb_id=5))
        self.assertEqual(mismatch.exception.status_code, 502)
        self.assertEqual(self._row()["tmdb_id"], 102)

    async def test_tmdb_matches_mark_current_identity(self) -> None:
        options = [
            {"id": 102, "title": "当前", "original_title": "Current", "release_date": "2002-01-01", "overview": "x" * 300},
            {"id": 9, "title": "别的", "original_title": "Other", "release_date": ""},
        ]
        with patch("app.api.films.TMDBClient.search_movie", new=AsyncMock(return_value=options)) as search:
            matches = await film_routes.tmdb_matches(self.items["missing"], q="", year=None)
        search.assert_awaited_once_with("Movie missing", 2002)
        self.assertEqual([(item["tmdb_id"], item["current"]) for item in matches], [(102, True), (9, False)])
        self.assertEqual(len(matches[0]["overview"]), 140)
        self.assertIsNone(matches[1]["year"])
        settings.tmdb_api_key = ""
        with self.assertRaises(HTTPException) as no_key:
            await film_routes.tmdb_matches(self.items["missing"], q="x", year=None)
        self.assertEqual(no_key.exception.status_code, 422)


class SourceIdentityTests(FilmFixture):
    """来源自带身份优先：Letterboxd 影片页的 TMDB 编号 → IMDb → 片名搜索兜底。"""

    async def test_source_tmdb_id_is_used_directly_without_title_search(self) -> None:
        from app.services import recognition

        tmdb = AsyncMock()
        tmdb.movie_details.return_value = {"id": 36095, "title": "X圣治", "original_title": "キュア",
                                           "release_date": "1997-12-27", "imdb_id": "tt0123948", "original_language": "ja"}
        with patch.object(recognition, "TMDBClient", return_value=tmdb):
            media = await recognition.recognize_movie("Cure", 1997, None, 36095)
        self.assertEqual((media["id"], media["imdb_id"]), (36095, "tt0123948"))
        tmdb.search_movie.assert_not_awaited()
        tmdb.find_by_imdb.assert_not_awaited()

    async def test_deleted_source_tmdb_id_falls_back_to_search(self) -> None:
        from app.services import recognition

        tmdb = AsyncMock()
        request = httpx.Request("GET", "https://api.themoviedb.org/3/movie/1")
        tmdb.movie_details.side_effect = httpx.HTTPStatusError("gone", request=request, response=httpx.Response(404, request=request))
        tmdb.search_movie.return_value = [{"id": 7, "title": "Cure", "original_title": "Cure", "release_date": "1997-01-01"}]
        tmdb.movie_external_ids.return_value = {}
        with patch.object(recognition, "TMDBClient", return_value=tmdb):
            media = await recognition.recognize_movie("Cure", 1997, None, 1)
        self.assertEqual(media["id"], 7)

    async def test_letterboxd_ids_are_fetched_once_and_stored(self) -> None:
        from app.services import recognition

        item_id = self.items["missing"]
        with connect() as conn:
            conn.execute("UPDATE playlist_items SET source_ref='letterboxd:cure',imdb_id=NULL WHERE id=?", (item_id,))
            row = dict(conn.execute("SELECT * FROM playlist_items WHERE id=?", (item_id,)).fetchone())
        lookup = AsyncMock(return_value=(36095, "tt0123948"))
        recognize = AsyncMock(return_value={"id": 36095})
        with patch("app.list_sources.PlaylistSourceFetcher.letterboxd_film_ids", new=lookup), \
             patch.object(recognition, "recognize_movie", new=recognize):
            await recognition.recognize_item(row)
        lookup.assert_awaited_once_with("cure")
        recognize.assert_awaited_once_with("Movie missing", 2002, "tt0123948", 36095)
        with connect() as conn:
            stored = conn.execute("SELECT source_tmdb_id,imdb_id FROM playlist_items WHERE id=?", (item_id,)).fetchone()
        self.assertEqual(tuple(stored), (36095, "tt0123948"))

    async def test_letterboxd_outage_falls_back_to_title_recognition(self) -> None:
        from app.services import recognition

        row = {"id": self.items["missing"], "original_title": "Cure", "year": 1997, "imdb_id": None,
               "source_tmdb_id": None, "source_ref": "letterboxd:cure"}
        recognize = AsyncMock(return_value=None)
        with patch("app.list_sources.PlaylistSourceFetcher.letterboxd_film_ids", new=AsyncMock(side_effect=httpx.ConnectError("down"))), \
             patch.object(recognition, "recognize_movie", new=recognize):
            await recognition.recognize_item(row)
        recognize.assert_awaited_once_with("Cure", 1997, None, None)

    async def test_letterboxd_film_page_parsing(self) -> None:
        from app.list_sources import PlaylistSourceFetcher

        html = ('<body data-tmdb-type="movie" data-tmdb-id="36095">'
                '<a href="http://www.imdb.com/title/tt0123948/maindetails">IMDb</a></body>')
        tv = '<body data-tmdb-type="tv" data-tmdb-id="1399"></body>'
        request = httpx.Request("GET", "https://embed.letterboxd.com/film/cure/")
        for body, expected in ((html, (36095, "tt0123948")), (tv, (None, None))):
            with patch("app.list_sources.safe_request", new=AsyncMock(return_value=httpx.Response(200, text=body, request=request))):
                self.assertEqual(await PlaylistSourceFetcher().letterboxd_film_ids("cure"), expected)
        with self.assertRaises(ValueError):
            await PlaylistSourceFetcher().letterboxd_film_ids("../etc")

    async def test_incremental_sync_backfills_source_identity_without_touching_items(self) -> None:
        from app.services import automation

        with connect() as conn:
            conn.execute("UPDATE playlists SET source_url='https://letterboxd.com/test/list/sample/' WHERE id=?", (self.playlist_id,))
            before = dict(conn.execute("SELECT * FROM playlist_items WHERE id=?", (self.items["missing"],)).fetchone())

        async def fetch_source(*_args: object, **_kwargs: object) -> dict[str, object]:
            return {"source_name": "来源", "items": [
                {"rank_no": 1, "original_title": "Movie missing", "year": 2002, "source_ref": "letterboxd:movie-missing"},
            ]}

        with patch("app.services.automation.PlaylistSourceFetcher.fetch", new=fetch_source):
            await automation.sync_playlist_incremental(self.playlist_id)
        with connect() as conn:
            after = dict(conn.execute("SELECT * FROM playlist_items WHERE id=?", (self.items["missing"],)).fetchone())
        self.assertEqual(after["source_ref"], "letterboxd:movie-missing")
        self.assertEqual({k: after[k] for k in ("rank_no", "tmdb_id", "tmdb_title")}, {k: before[k] for k in ("rank_no", "tmdb_id", "tmdb_title")})


class BackdropTests(FilmFixture):
    """影片详情横幅：fanart.tv 无字剧照优先，没有时退回 TMDB 剧照。"""

    def _row(self, item_id: int) -> tuple:
        with connect() as conn:
            return tuple(conn.execute(
                "SELECT fanart_backdrop_url,tmdb_backdrop_path FROM playlist_items WHERE id=?", (item_id,),
            ).fetchone())

    async def test_textless_fanart_background_is_preferred_and_cached(self) -> None:
        settings.fanart_api_key = "fanart-test"
        item_id = self.items["missing"]
        payload = {"moviebackground": [
            {"url": "https://assets.fanart.tv/fanart/movie-en-5213.jpg", "lang": "en", "likes": "9"},
            {"url": "https://assets.fanart.tv/fanart/movie-bg-5214.jpg", "lang": "", "likes": "2"},
            {"url": "https://evil.example/bg.jpg", "lang": "", "likes": "99"},
        ]}
        request = httpx.Request("GET", "https://webservice.fanart.tv/v3/movies/102")
        lookup = AsyncMock(return_value=httpx.Response(200, json=payload, request=request))
        image = AsyncMock(return_value=(PNG, "image/png"))
        with patch("app.clients.FanartClient._movie", new=lookup), patch("app.api.images.FanartClient.background_image", new=image):
            first = await image_routes.playlist_item_backdrop(item_id)
            await image_routes.playlist_item_backdrop(item_id)
        self.assertEqual(first.body, PNG)
        image.assert_awaited_once_with("https://assets.fanart.tv/fanart/movie-bg-5214.jpg")
        self.assertEqual(self._row(item_id)[0], "https://assets.fanart.tv/fanart/movie-bg-5214.jpg")
        detail = await film_routes.film_detail(item_id)
        self.assertIn(f"/backdrop?v={film_service.fanart_version('https://assets.fanart.tv/fanart/movie-bg-5214.jpg')}", detail["backdrop_url"])

    async def test_falls_back_to_tmdb_and_hides_when_nothing_exists(self) -> None:
        settings.fanart_api_key = "fanart-test"
        settings.tmdb_api_key = "tmdb-test"
        item_id = self.items["missing"]
        empty = httpx.Response(200, json={}, request=httpx.Request("GET", "https://webservice.fanart.tv/v3/movies/102"))
        tmdb_image = AsyncMock(return_value=(PNG, "image/png"))
        with patch("app.clients.FanartClient._movie", new=AsyncMock(return_value=empty)), \
             patch("app.api.images.TMDBClient.movie_details", new=AsyncMock(return_value={"backdrop_path": "/still.jpg"})), \
             patch("app.api.images.TMDBClient.poster_image", new=tmdb_image):
            response = await image_routes.playlist_item_backdrop(item_id)
        self.assertEqual(response.body, PNG)
        tmdb_image.assert_awaited_once_with("/still.jpg", size="w1280")
        self.assertEqual(self._row(item_id), ("", "/still.jpg"))
        with connect() as conn:
            conn.execute("UPDATE playlist_items SET tmdb_backdrop_path='' WHERE id=?", (item_id,))
        self.assertIsNone((await film_routes.film_detail(item_id))["backdrop_url"])
        with self.assertRaises(HTTPException) as missing:
            await image_routes.playlist_item_backdrop(item_id)
        self.assertEqual(missing.exception.status_code, 404)

    async def test_reidentification_clears_backdrop_choice(self) -> None:
        item_id = self.items["missing"]
        with connect() as conn:
            conn.execute("UPDATE playlist_items SET fanart_backdrop_url='x',tmdb_backdrop_path='/y.jpg' WHERE id=?", (item_id,))
        film_service.reidentify_item(item_id, {"id": 999, "title": "T", "original_title": "T", "release_date": "2001-01-01"})
        self.assertEqual(self._row(item_id), (None, None))
        self.assertTrue(is_signed_media_path(f"/api/playlist-items/{item_id}/backdrop"))


class ImdbFirstRecognitionTests(FilmFixture):
    """IMDb 编号换算 TMDB 最可靠：与来源 TMDB 编号并存时优先 IMDb；校准只采信按编号得到的结果。"""

    async def test_imdb_conversion_wins_over_source_tmdb_id(self) -> None:
        from app.services import recognition

        tmdb = AsyncMock()
        tmdb.find_by_imdb.return_value = [{"id": 36095, "title": "X圣治", "original_title": "キュア", "release_date": "1997-12-27"}]
        with patch.object(recognition, "TMDBClient", return_value=tmdb):
            media = await recognition.recognize_movie("Cure", 1997, "tt0123948", 1199410)
        self.assertEqual((media["id"], media["matched_by"]), (36095, "imdb"))
        tmdb.movie_details.assert_not_awaited()

    async def test_letterboxd_is_fetched_when_imdb_missing_even_with_source_tmdb(self) -> None:
        from app.services import recognition

        row = {"id": self.items["missing"], "original_title": "Cure", "year": 1997, "imdb_id": None,
               "source_tmdb_id": 36095, "source_ref": "letterboxd:cure"}
        lookup = AsyncMock(return_value=(36095, "tt0123948"))
        recognize = AsyncMock(return_value=None)
        with patch("app.list_sources.PlaylistSourceFetcher.letterboxd_film_ids", new=lookup), \
             patch.object(recognition, "recognize_movie", new=recognize):
            await recognition.recognize_item(row)
        recognize.assert_awaited_once_with("Cure", 1997, "tt0123948", 36095)

    async def _verify(self, media_by_title: dict[str, dict]) -> dict:
        from app.services import automation

        settings.tmdb_api_key = "tmdb-test"

        async def fake_recognize(item):
            return media_by_title.get(item["original_title"])

        with connect() as conn:
            task_id = to_int(conn.execute(
                """INSERT INTO recognition_tasks(playlist_id,status,total,created_at,updated_at,mode)
                   VALUES(?,?,?,?,?,?)""", (self.playlist_id, "queued", 10, utc_now(), utc_now(), "verify"),
            ).lastrowid)
        with patch.object(automation, "recognize_item", new=fake_recognize), \
             patch.object(automation, "_trigger_post_recognition_library_scan"):
            await automation.run_recognition(task_id)
        with connect() as conn:
            return dict(conn.execute("SELECT * FROM recognition_tasks WHERE id=?", (task_id,)).fetchone())

    async def test_verify_corrects_only_id_based_mismatches(self) -> None:
        base = {"title": "新", "original_title": "New", "release_date": "2001-01-01"}
        task = await self._verify({
            "Movie missing": {**base, "id": 9001, "matched_by": "imdb"},
            "Movie candidates": {**base, "id": 9002, "matched_by": "title"},
        })
        self.assertEqual((task["status"], task["corrected"]), ("partial", 1))
        with connect() as conn:
            fixed = conn.execute("SELECT tmdb_id,library_state FROM playlist_items WHERE id=?", (self.items["missing"],)).fetchone()
            kept = conn.execute("SELECT tmdb_id FROM playlist_items WHERE id=?", (self.items["candidates"],)).fetchone()
        # 按 IMDb 得到不同结果：改正并重新核对 Emby；片名搜索得到的不同结果不推翻已有识别。
        self.assertEqual(tuple(fixed), (9001, "unknown"))
        self.assertEqual(kept[0], 105)


class EmbyPosterTests(SeededPlaylistTestCase):
    async def test_emby_poster_is_proxied_and_validated(self) -> None:
        with connect() as conn:
            item_id = conn.execute(
                "SELECT id FROM playlist_items WHERE playlist_id=? ORDER BY rank_no LIMIT 1", (self.playlist_id,),
            ).fetchone()[0]
            conn.execute(
                "UPDATE playlist_items SET emby_item_id='abc123',emby_image_tag='tag1' WHERE id=?", (item_id,),
            )
        original = EmbyClient.poster

        async def fake_poster(_client: object, _item_id: str) -> tuple[bytes, str]:
            return b"\x89PNG\r\n\x1a\nposter", "image/png"

        EmbyClient.poster = fake_poster
        try:
            response = await playlist_item_poster(to_int(item_id), "tag1")
        finally:
            EmbyClient.poster = original
        self.assertEqual(response.media_type, "image/png")
        self.assertEqual(response.body, b"\x89PNG\r\n\x1a\nposter")

    async def test_emby_poster_falls_back_to_tmdb_when_emby_fails(self) -> None:
        # Emby 里只有 .strm 占位的影片有图片标记，取图却返回 500。
        with connect() as conn:
            item_id = to_int(conn.execute(
                "SELECT id FROM playlist_items WHERE playlist_id=? ORDER BY rank_no LIMIT 1", (self.playlist_id,),
            ).fetchone()[0])
            conn.execute(
                "UPDATE playlist_items SET emby_item_id='abc123',emby_image_tag='tag1',tmdb_id=11830,tmdb_poster_path='/p.jpg' WHERE id=?",
                (item_id,),
            )
        failed = httpx.HTTPStatusError("boom", request=httpx.Request("GET", "http://emby"), response=httpx.Response(500))
        with patch.object(settings, "tmdb_api_key", "key"), \
             patch("app.api.playlists.EmbyClient.poster", new=AsyncMock(side_effect=failed)), \
             patch("app.api.images.TMDBClient.poster_image", new=AsyncMock(return_value=(b"\x89PNG\r\n\x1a\ntmdb", "image/png"))):
            response = await playlist_item_poster(item_id, "tag1")
        self.assertEqual(response.body, b"\x89PNG\r\n\x1a\ntmdb")
        self.assertEqual(response.headers["Cache-Control"], "private, max-age=3600")


class LibraryRecheckTests(IsolatedAppTestCase):
    async def test_films_not_in_library_are_rechecked_until_they_arrive(self) -> None:
        from app.services import library

        with connect() as conn:
            playlist_id = to_int(conn.execute("INSERT INTO playlists(name,created_at) VALUES('P',?)", (utc_now(),)).lastrowid)
            ids = {}
            for rank, title in ((1, "Arrived"), (2, "Pending"), (3, "NotSubmitted"), (4, "EmbyDown")):
                ids[title] = to_int(conn.execute(
                    "INSERT INTO playlist_items(playlist_id,rank_no,original_title,year,tmdb_id,library_state) VALUES(?,?,?,2020,?,'strm')",
                    (playlist_id, rank, title, 100 + rank),
                ).lastrowid)
            for title in ("Arrived", "Pending", "EmbyDown"):
                conn.execute(
                    "INSERT INTO download_history(playlist_item_id,title,torrent_name,success,message,created_at) VALUES(?,?,?,1,'ok',?)",
                    (ids[title], title, title, utc_now()),
                )
        checked: list[str] = []

        async def details(_emby: object, title: str, *_args: object, **_kwargs: object) -> tuple:
            checked.append(title)
            return {"Arrived": ("in_library", "e1", "t1"), "Pending": ("strm", "e2", None),
                    "NotSubmitted": ("in_library", "e3", None)}.get(title, ("unknown", None, None))

        with patch.object(settings, "emby_base_url", "http://emby.example"), \
             patch.object(settings, "emby_api_key", "key"), \
             patch("app.services.library.library_details", new=details):
            arrived = await library.recheck_library_states()
        self.assertEqual(arrived, 2)
        # 在 MoviePilot 手动下载、没经 AutoList 提交的影片也查（如《热带疾病》）。
        self.assertEqual(sorted(checked), ["Arrived", "EmbyDown", "NotSubmitted", "Pending"])
        with connect() as conn:
            states = {row["original_title"]: (row["library_state"], row["emby_item_id"]) for row in conn.execute("SELECT * FROM playlist_items")}
        self.assertEqual(states["Arrived"], ("in_library", "e1"))
        self.assertEqual(states["Pending"], ("strm", "e2"))
        self.assertEqual(states["NotSubmitted"], ("in_library", "e3"))
        self.assertEqual(states["EmbyDown"], ("strm", None))  # Emby 查询失败保持原状态
        self.assertFalse(library.library_recheck_due())


class DownloadProblemTests(IsolatedAppTestCase):
    async def test_long_stalled_and_organize_failed_films_are_flagged(self) -> None:
        import time as clock

        with connect() as conn:
            playlist_id = to_int(conn.execute("INSERT INTO playlists(name,created_at) VALUES('P',?)", (utc_now(),)).lastrowid)
            stalled, failed, fresh = (to_int(conn.execute(
                "INSERT INTO playlist_items(playlist_id,rank_no,original_title,year,tmdb_id,library_state) VALUES(?,?,?,2020,?,'not_found')",
                (playlist_id, rank, title, 100 + rank),
            ).lastrowid) for rank, title in ((1, "Stalled"), (2, "Failed"), (3, "Fresh")))
            for item_id, torrent_hash in ((stalled, "h1"), (failed, "h2"), (fresh, "h3")):
                conn.execute(
                    """INSERT INTO download_history(playlist_item_id,title,torrent_name,success,message,submission_hash,created_at)
                       VALUES(?,?,?,1,'ok',?,?)""",
                    (item_id, str(item_id), f"T{item_id}", torrent_hash, utc_now()),
                )
        now = int(clock.time())
        idle = {"status": 4, "percentDone": 0, "rateDownload": 0, "peersSendingToUs": 0, "activityDate": 0}
        torrents = [
            {**idle, "hashString": "h1", "name": "T1", "addedDate": now - 30 * 3600},  # 停滞 30 小时
            {**idle, "hashString": "h3", "name": "T3", "addedDate": now - 2 * 3600},   # 刚加入 2 小时，不提示
        ]
        with patch("app.services.films._current_downloads_cached", new=AsyncMock(return_value=(torrents, "known_present"))), \
             patch("app.services.films.organize_failures", new=AsyncMock(return_value={"h2": "未识别到媒体信息"})):
            page = await film_routes.films(playlist_id=playlist_id, status="all", q="", page=1, page_size=60)
            queue = await pick_routes.picks(playlist_id=playlist_id, status="all")
        by_id = {item["id"]: item for item in page["items"]}
        self.assertEqual((by_id[stalled]["status"], by_id[stalled]["issues"]), ("downloading", ["download_stalled"]))
        self.assertEqual((by_id[failed]["transfer"], by_id[failed]["issues"]), ("waiting_library", ["organize_failed"]))
        self.assertEqual(by_id[fresh]["issues"], [])
        # 停滞超过 24 小时的回到挑选台，方便换一个资源。
        self.assertEqual({item["id"]: item["bucket"] for item in queue["items"]}, {stalled: "stalled"})


class ExternalDownloadTests(IsolatedAppTestCase):
    """在 MoviePilot 或 Transmission 里手动添加的下载，也要让对应影片显示为下载中。"""

    async def asyncSetUp(self) -> None:
        await super().asyncSetUp()
        with connect() as conn:
            self.playlist_id = to_int(conn.execute("INSERT INTO playlists(name,created_at) VALUES('P',?)", (utc_now(),)).lastrowid)
            self.hoop = to_int(conn.execute(
                """INSERT INTO playlist_items(playlist_id,rank_no,original_title,year,tmdb_id,tmdb_title,tmdb_year,library_state)
                   VALUES(?,85,'Hoop Dreams',1994,50,'篮球梦',1994,'not_found')""", (self.playlist_id,),
            ).lastrowid)
            self.other = to_int(conn.execute(
                """INSERT INTO playlist_items(playlist_id,rank_no,original_title,year,tmdb_id,tmdb_title,tmdb_year,library_state)
                   VALUES(?,86,'Another Film',2001,51,'另一部',2001,'not_found')""", (self.playlist_id,),
            ).lastrowid)
            # 之前经 AutoList 提交失败过：已有下载在进行时，这个提交失败不再算待处理。
            conn.execute(
                "INSERT INTO download_history(playlist_item_id,title,torrent_name,success,message,created_at) VALUES(?,?,?,0,'无法识别媒体信息',?)",
                (self.hoop, "t", "Old.Hoop.Dreams", utc_now()),
            )

    async def _films(self, torrents: list[dict[str, object]]) -> dict[int, dict[str, object]]:
        with patch("app.services.films._current_downloads_cached", new=AsyncMock(return_value=(torrents, "known_present"))), \
             patch("app.services.films.organize_failures", new=AsyncMock(return_value={})):
            page = await film_routes.films(playlist_id=self.playlist_id, status="all", q="", page=1, page_size=60)
        return {item["id"]: item for item in page["items"]}

    async def test_unsubmitted_torrent_matching_the_title_marks_the_film_downloading(self) -> None:
        torrent = {
            "hashString": "a" * 40, "status": 4, "percentDone": 0.3, "addedDate": int(time.time()) - 600,
            "name": "Hoop.Dreams.1994.Criterion.Collection.1080i.BluRay.x265.10bit.DTS.iNT-TLF",
        }
        films = await self._films([torrent])
        self.assertEqual((films[self.hoop]["status"], films[self.hoop]["transfer"], films[self.hoop]["issues"]), ("downloading", "active", []))
        self.assertEqual(films[self.other]["status"], "missing")

    async def test_finished_torrent_waits_for_the_library_but_old_ones_are_ignored(self) -> None:
        name = "Hoop.Dreams.1994.1080p.BluRay.x265-GRP"
        done = {"hashString": "b" * 40, "name": name, "status": 6, "percentDone": 1.0, "addedDate": int(time.time()) - 3600}
        films = await self._films([done])
        self.assertEqual((films[self.hoop]["status"], films[self.hoop]["transfer"]), ("downloading", "waiting_library"))
        films = await self._films([{**done, "addedDate": int(time.time()) - 30 * 86400}])
        self.assertEqual(films[self.hoop]["status"], "missing")

    async def test_recognised_tmdb_id_decides_even_when_the_name_says_nothing(self) -> None:
        torrent = {"hashString": "c" * 40, "name": "Criterion.Collection.1080i.BluRay", "status": 4, "percentDone": 0.1,
                   "addedDate": int(time.time())}
        with connect() as conn:
            conn.execute(
                "INSERT INTO torrent_media(hash,title,year,tmdb_id,source,checked_at,media_type) VALUES(?,?,?,?,?,?,'movie')",
                (torrent["hashString"], "篮球梦", 1994, 50, "moviepilot", utc_now()),
            )
        films = await self._films([torrent])
        self.assertEqual(films[self.hoop]["status"], "downloading")
        # 识别结果是另一部影片时，即使片名碰巧相近也不算。
        with connect() as conn:
            conn.execute("UPDATE torrent_media SET tmdb_id=999 WHERE hash=?", (torrent["hashString"],))
        films = await self._films([{**torrent, "name": "Hoop.Dreams.1994.1080p"}])
        self.assertEqual(films[self.hoop]["status"], "missing")


    async def test_a_series_never_matches_a_movie_that_shares_its_tmdb_id(self) -> None:
        # 电影与剧集的 TMDB 编号各成一套：剧集（编号 50）不能让片单里编号 50 的电影变成“下载中”。
        torrent = {"hashString": "d" * 40, "name": "Some.Series.1999.1080p.BluRay", "status": 4, "percentDone": 0.1,
                   "addedDate": int(time.time())}
        with connect() as conn:
            conn.execute(
                "INSERT INTO torrent_media(hash,title,year,tmdb_id,source,checked_at,media_type) VALUES(?,?,?,?,?,?,'tv')",
                (torrent["hashString"], "某剧", 1999, 50, "moviepilot", utc_now()),
            )
        self.assertEqual((await self._films([torrent]))[self.hoop]["status"], "missing")
        # 类型还没识别出来的编号同样不对；名字带剧集标记的种子也不按片名去对。
        with connect() as conn:
            conn.execute("UPDATE torrent_media SET media_type=NULL WHERE hash=?", (torrent["hashString"],))
        self.assertEqual((await self._films([torrent]))[self.hoop]["status"], "missing")
        series = {"hashString": "e" * 40, "name": "Hoop.Dreams.1994.S01.1080p.BluRay", "status": 4, "percentDone": 0.1,
                  "addedDate": int(time.time())}
        self.assertEqual((await self._films([series]))[self.hoop]["status"], "missing")


class MediaKindTests(unittest.TestCase):
    def test_kinds_and_series_marks(self) -> None:
        from app.util import looks_like_series, media_kind

        self.assertEqual([media_kind(value) for value in ("电影", "电视剧", "movie", "MediaType.TV", "tv", "", None, "其他")],
                         ["movie", "tv", "movie", "tv", "tv", None, None, None])
        for name in ("The.Sopranos.S01-S06.1080p", "Twin.Peaks.S03.2017", "黑道家族S01-S06", "Show.Season.2.1080p", "某剧 第二季 1080p", "X档案.全11集"):
            self.assertTrue(looks_like_series(name), name)
        for name in ("Rashomon.1950.CC.1080p", "Scenes.from.a.Marriage.1973.TV.CC.Blu-ray", "Dekalog.1989.1080p", "Stalker.1979.S.Edition"):
            self.assertFalse(looks_like_series(name), name)


class SwappedResourceTests(IsolatedAppTestCase):
    async def test_a_healthy_replacement_clears_the_stalled_flag_of_the_old_torrent(self) -> None:
        now = int(time.time())
        with connect() as conn:
            playlist_id = to_int(conn.execute("INSERT INTO playlists(name,created_at) VALUES('P',?)", (utc_now(),)).lastrowid)
            item = to_int(conn.execute(
                """INSERT INTO playlist_items(playlist_id,rank_no,original_title,year,tmdb_id,library_state)
                   VALUES(?,1,'Swap Film',2020,200,'not_found')""", (playlist_id,),
            ).lastrowid)
            conn.execute(
                """INSERT INTO download_history(playlist_item_id,title,torrent_name,success,message,submission_hash,created_at)
                   VALUES(?,?,?,1,'ok',?,?)""", (item, "t", "Swap.Film.2020.2160p.NEW", "n" * 40, utc_now()),
            )
        stalled = {"hashString": "e" * 40, "name": "Swap.Film.2020.1080p.OLD", "status": 4, "percentDone": 0.0, "rateDownload": 0,
                   "peersSendingToUs": 0, "activityDate": 0, "addedDate": now - 30 * 3600}
        healthy = {"hashString": "n" * 40, "name": "Swap.Film.2020.2160p.NEW", "status": 4, "percentDone": 0.2, "rateDownload": 900000,
                   "peersSendingToUs": 5, "activityDate": now, "addedDate": now - 600}

        async def film(torrents: list[dict[str, object]]) -> dict[str, object]:
            with patch("app.services.films._current_downloads_cached", new=AsyncMock(return_value=(torrents, "known_present"))), \
                 patch("app.services.films.organize_failures", new=AsyncMock(return_value={})):
                page = await film_routes.films(playlist_id=playlist_id, status="all", q="", page=1, page_size=60)
            return page["items"][0]

        # 只有停滞的旧种子时仍是“下载停滞”；新资源在下载后，旧种子留在 Transmission 里也不再算。
        only_old = await film([stalled])
        self.assertEqual((only_old["status"], only_old["issues"]), ("downloading", ["download_stalled"]))
        swapped = await film([stalled, healthy])
        self.assertEqual((swapped["status"], swapped["issues"], swapped["transfer"]), ("downloading", [], "active"))
        self.assertEqual((await film([healthy, stalled]))["issues"], [])

        # 新资源下载后，旧的停滞种子被找出来（发布名不同才连文件一起删）；只有停滞的旧种子时不动。
        async def replaced(torrents: list[dict[str, object]]) -> list[dict[str, object]]:
            with connect() as conn:
                items = [dict(row) for row in conn.execute("SELECT * FROM playlist_items").fetchall()]
            with patch("app.services.films._current_downloads_cached", new=AsyncMock(return_value=(torrents, "known_present"))), \
                 patch("app.services.films.organize_failures", new=AsyncMock(return_value={})):
                return await film_service.replaced_stalled_torrents(items)

        self.assertEqual(await replaced([stalled]), [])
        found = await replaced([stalled, healthy])
        self.assertEqual([(entry["hash"], entry["keep_data"]) for entry in found], [("e" * 40, False)])
        same_release = {**stalled, "name": healthy["name"]}
        found = await replaced([same_release, healthy])
        self.assertEqual([(entry["hash"], entry["keep_data"]) for entry in found], [("e" * 40, True)])
        # 比新资源更晚加入的停滞种子不算被取代。
        self.assertEqual(await replaced([{**stalled, "addedDate": now + 10}, healthy]), [])
        # 暂停、报错、排队或刚停滞的新种子都不是健康替代，绝不能触发删旧任务或删文件。
        for bad in (
            {**healthy, "status": 0, "rateDownload": 0, "peersSendingToUs": 0},
            {**healthy, "error": 3, "errorString": "No space left", "rateDownload": 0, "peersSendingToUs": 0},
            {**healthy, "status": 3, "rateDownload": 0, "peersSendingToUs": 0},
            {**healthy, "rateDownload": 0, "peersSendingToUs": 0},
        ):
            self.assertEqual(await replaced([stalled, bad]), [])
            self.assertEqual((await film([stalled, bad]))["issues"], ["download_stalled"])
        # 另有与旧停滞种子同名的未删除（如暂停）种子时，即使存在异名健康替代也必须保留本地文件。
        same_name_paused = {**stalled, "hashString": "f" * 40, "status": 0, "addedDate": now - 100}
        found = await replaced([stalled, same_name_paused, healthy])
        self.assertEqual([(entry["hash"], entry["keep_data"]) for entry in found], [("e" * 40, True)])


class ExternalDuplicateTests(IsolatedAppTestCase):
    async def test_every_external_torrent_of_a_film_counts_not_just_one(self) -> None:
        now = int(time.time())
        with connect() as conn:
            playlist_id = to_int(conn.execute("INSERT INTO playlists(name,created_at) VALUES('P',?)", (utc_now(),)).lastrowid)
            conn.execute(
                """INSERT INTO playlist_items(playlist_id,rank_no,original_title,year,tmdb_id,library_state)
                   VALUES(?,1,'Dup Film',2020,300,'not_found')""", (playlist_id,),
            )
            for torrent_hash in ("a" * 40, "b" * 40):
                conn.execute(
                    "INSERT INTO torrent_media(hash,title,year,tmdb_id,source,checked_at,media_type) VALUES(?,?,?,?,?,?,'movie')",
                    (torrent_hash, "Dup Film", 2020, 300, "moviepilot", utc_now()),
                )
        stalled = {"hashString": "a" * 40, "name": "Dup.Film.2020.OLD", "status": 4, "percentDone": 0.0, "rateDownload": 0,
                   "peersSendingToUs": 0, "activityDate": 0, "addedDate": now - 30 * 3600}
        healthy = {"hashString": "b" * 40, "name": "Dup.Film.2020.NEW", "status": 4, "percentDone": 0.2, "rateDownload": 900000,
                   "peersSendingToUs": 5, "activityDate": now, "addedDate": now - 600}

        async def issues(torrents: list[dict[str, object]]) -> list[str]:
            with patch("app.services.films._current_downloads_cached", new=AsyncMock(return_value=(torrents, "known_present"))), \
                 patch("app.services.films.organize_failures", new=AsyncMock(return_value={})):
                page = await film_routes.films(playlist_id=playlist_id, status="all", q="", page=1, page_size=60)
            return page["items"][0]["issues"]

        async def replaced(torrents: list[dict[str, object]]) -> list[str]:
            with connect() as conn:
                items = [dict(row) for row in conn.execute("SELECT * FROM playlist_items").fetchall()]
            with patch("app.services.films._current_downloads_cached", new=AsyncMock(return_value=(torrents, "known_present"))), \
                 patch("app.services.films.organize_failures", new=AsyncMock(return_value={})):
                return [entry["hash"] for entry in await film_service.replaced_stalled_torrents(items)]

        # 较旧的健康、较新的停滞：有一个没停滞，就不算“下载停滞”；较新的不算被取代。
        newer_stalled = {**stalled, "addedDate": now}
        older_healthy = {**healthy, "addedDate": now - 30 * 3600}
        self.assertEqual(await issues([older_healthy, newer_stalled]), [])
        self.assertEqual(await replaced([older_healthy, newer_stalled]), [])
        # 较旧的停滞、较新的健康：旧任务被找出来清理。
        self.assertEqual(await issues([stalled, healthy]), [])
        self.assertEqual(await replaced([stalled, healthy]), ["a" * 40])
        # 只有停滞的仍然报告。
        self.assertEqual(await issues([stalled]), ["download_stalled"])


class IdentityChangeTests(FilmFixture):
    def _media(self, tmdb_id: int) -> dict:
        return {"id": tmdb_id, "title": "另一部", "original_title": "Another", "release_date": "2001-01-01"}

    def _counts(self) -> tuple[int, int]:
        with connect() as conn:
            return (
                conn.execute("SELECT COUNT(*) FROM candidates WHERE playlist_item_id=?", (self.items["selected"],)).fetchone()[0],
                conn.execute("SELECT COUNT(*) FROM selection_items").fetchone()[0],
            )

    async def test_changing_to_another_film_discards_its_old_candidates_and_selection(self) -> None:
        candidate_id = self.candidate_ids["selected"]
        state.raw_candidates[candidate_id] = {"media": {}, "torrent": {}, "tmdb_id": 106}
        self.assertEqual(self._counts(), (1, 1))
        # 只是用同一个 TMDB 编号重新识别：候选与选定都保留。
        film_service.reidentify_item(self.items["selected"], self._media(106))
        self.assertEqual(self._counts(), (1, 1))
        self.assertIn(candidate_id, state.raw_candidates)
        # 换成另一部影片：为旧影片搜到的候选、选定与下载上下文整部作废。
        film_service.reidentify_item(self.items["selected"], self._media(999))
        self.assertEqual(self._counts(), (0, 0))
        self.assertNotIn(candidate_id, state.raw_candidates)

    async def test_a_candidate_context_from_another_identity_is_never_submitted(self) -> None:
        from app.api.selection import submit_selection

        candidate_id = self.candidate_ids["selected"]
        # 寻片时影片是 TMDB 999，之后改识别成了 106：这条候选对不上当前身份。
        state.raw_candidates[candidate_id] = {"media": {"title": "x"}, "torrent": {"title": "Old.Movie"}, "tmdb_id": 999}
        settings.tr_base_url = "http://transmission.example:9091"
        with patch("app.api.selection.downloads_for_submit", new=AsyncMock(return_value=[])), \
             patch("app.api.selection.MoviePilotClient.transmission_downloader", new=AsyncMock(return_value="TR")), \
             patch("app.api.selection.MoviePilotClient.download", new=AsyncMock()) as download:
            with self.assertRaises(HTTPException) as raised:
                await submit_selection()
        download.assert_not_awaited()
        self.assertEqual(raised.exception.status_code, 409)


class WaitingForResourcesTests(FilmFixture):
    def _row(self, key: str = "no_eligible") -> dict:
        with connect() as conn:
            return dict(conn.execute("SELECT wait_streak,next_search_at,wait_task_id FROM playlist_items WHERE id=?", (self.items[key],)).fetchone())

    async def test_no_resources_backs_off_and_resources_clear_the_wait(self) -> None:
        from datetime import datetime, timezone

        from app.services.search import record_search_outcome

        item = self.items["no_eligible"]
        record_search_outcome(11, item, 0, False)
        first = self._row()
        self.assertEqual(first["wait_streak"], 1)
        days = (datetime.fromisoformat(first["next_search_at"]) - datetime.now(timezone.utc)).total_seconds() / 86400
        self.assertTrue(2.9 < days < 3.1, days)
        # 同一个任务里补缺等多次写入只计一次；有站点没搜成时结果不可靠，不计数。
        record_search_outcome(11, item, 0, False)
        record_search_outcome(12, item, 0, True)
        self.assertEqual(self._row()["wait_streak"], 1)
        record_search_outcome(13, item, 0, False)
        second = self._row()
        self.assertEqual(second["wait_streak"], 2)
        days = (datetime.fromisoformat(second["next_search_at"]) - datetime.now(timezone.utc)).total_seconds() / 86400
        self.assertTrue(6.9 < days < 7.1, days)
        # 搜到合格资源：清掉等待。
        record_search_outcome(14, item, 2, False)
        self.assertEqual((self._row()["wait_streak"], self._row()["next_search_at"]), (0, None))

    async def test_waiting_films_stay_out_of_the_batch_queue_until_due_and_are_searched_when_due(self) -> None:
        from datetime import datetime, timedelta, timezone

        from app.services import sync
        from app.services.search import searchable_playlist_items

        item = self.items["missing"]
        future = (datetime.now(timezone.utc) + timedelta(days=3)).isoformat()
        with connect() as conn:
            conn.execute("UPDATE playlist_items SET wait_streak=1, next_search_at=? WHERE id=?", (future, item))
        with self._no_transmission():
            queue = await searchable_playlist_items(self.playlist_id)
        self.assertNotIn(item, [row["id"] for row in queue["items"]])
        past = (datetime.now(timezone.utc) - timedelta(minutes=1)).isoformat()
        with connect() as conn:
            conn.execute("UPDATE playlist_items SET next_search_at=? WHERE id=?", (past, item))
            rows = [dict(row) for row in conn.execute("SELECT * FROM playlist_items WHERE id=?", (item,)).fetchall()]
        with self._no_transmission():
            queue = await searchable_playlist_items(self.playlist_id)
        self.assertIn(item, [row["id"] for row in queue["items"]])
        started: list[str] = []

        async def fake_search(task_id: int) -> None:
            return None

        projected = [{"id": item, "status": "missing", "issues": ["no_eligible"]}]
        with patch.object(sync, "run_search", fake_search), patch.object(sync.SEARCH, "start", lambda task_id, work: (started.append(task_id), work.close())):
            self.assertEqual(await sync.research_waiting(projected, rows), 1)
            # 刚启动的搜索还在进行：不会重复启动。
            self.assertEqual(await sync.research_waiting(projected, rows), 0)
        self.assertEqual(len(started), 1)
        with connect() as conn:
            self.assertEqual(conn.execute("SELECT trigger FROM search_tasks ORDER BY id DESC LIMIT 1").fetchone()[0], "waiting")


class ManualOverrideTests(FilmFixture):
    async def test_a_candidate_excluded_only_by_the_policy_can_be_released_by_hand(self) -> None:
        from app.api.selection import toggle_selection

        candidate_id = self.candidate_ids["excluded"]
        state.raw_candidates[candidate_id] = {"media": {}, "torrent": {}, "tmdb_id": 108}
        with self.assertRaises(HTTPException) as plain:
            await toggle_selection(candidate_id)
        self.assertEqual(plain.exception.status_code, 422)
        self.assertIn("人工放行", plain.exception.detail)
        result = await toggle_selection(candidate_id, force=True)
        self.assertTrue(result["in_selection"])
        with connect() as conn:
            row = conn.execute("SELECT eligibility,recommendation,recommendation_reason,exclusion_reason FROM candidates WHERE id=?", (candidate_id,)).fetchone()
        self.assertEqual((row["eligibility"], row["recommendation"], row["exclusion_reason"]), ("eligible", "manual", None))
        self.assertIn("人工放行", row["recommendation_reason"])

    async def test_other_films_and_dead_resources_can_never_be_released(self) -> None:
        from app.api.selection import toggle_selection
        from app.candidate_policy import exclusion_overridable

        self.assertTrue(exclusion_overridable("WEB-DL / WEBDL 不在电影策略范围"))
        self.assertTrue(exclusion_overridable("x264 与 TTG 不在允许组合中"))
        for reason in ("片名不匹配：资源片名与目标影片不一致", "IMDb 编号不匹配：目标 tt1，资源为 tt2", "0 人做种，无法下载", "种子已被站点删除", "FURY 组为 x265 编码，疑似冒用组名", ""):
            self.assertFalse(exclusion_overridable(reason), reason)
        candidate_id = self.candidate_ids["excluded"]
        state.raw_candidates[candidate_id] = {"media": {}, "torrent": {}, "tmdb_id": 108}
        with connect() as conn:
            conn.execute("UPDATE candidates SET exclusion_reason=? WHERE id=?", ("IMDb 编号不匹配：目标 tt1，资源为 tt2", candidate_id))
        with self.assertRaises(HTTPException) as raised:
            await toggle_selection(candidate_id, force=True)
        self.assertEqual(raised.exception.status_code, 422)
        self.assertIn("不能放行", raised.exception.detail)

    async def test_the_detail_lists_overridable_candidates_only(self) -> None:
        from app.api.films import film_detail

        detail = await film_detail(self.items["no_eligible"])
        self.assertEqual([item["id"] for item in detail["excluded_candidates"]], [self.candidate_ids["excluded"]])
        with connect() as conn:
            conn.execute("UPDATE candidates SET exclusion_reason=? WHERE id=?", ("片名不匹配：资源片名与目标影片不一致", self.candidate_ids["excluded"]))
        detail = await film_detail(self.items["no_eligible"])
        self.assertEqual(detail["excluded_candidates"], [])


class ClearingTests(FilmFixture):
    async def _by_id(self) -> dict:
        result = await self._films()
        return {film["id"]: film for film in result["items"]}

    async def test_clearing_candidates_returns_the_film_to_missing_but_keeps_the_selection(self) -> None:
        film = self.items["candidates"]
        before = (await self._by_id())[film]
        self.assertEqual(before["status"], "candidates")
        self.assertEqual(film_service.clear_candidates(film), 1)
        after = (await self._by_id())[film]
        # 回到缺片，而且不再带“等待资源”（那次寻片不再算数）；下一批寻片会重新搜它。
        self.assertEqual((after["status"], after["issues"]), ("missing", []))
        # 已选定的候选不会被清掉。
        selected = self.items["selected"]
        film_service.clear_candidates(selected)
        with connect() as conn:
            kept = conn.execute("SELECT COUNT(*) FROM candidates WHERE playlist_item_id=?", (selected,)).fetchone()[0]
        self.assertEqual(kept, 1)
        self.assertEqual((await self._by_id())[selected]["status"], "selected")

    async def test_a_submit_failure_can_be_dismissed_and_expires_after_a_newer_search(self) -> None:
        film = self.items["submit_failed"]
        self.assertEqual((await self._by_id())[film]["issues"], ["submit_failed"])
        film_service.dismiss_submit_failure(film)
        self.assertEqual((await self._by_id())[film]["issues"], [])
        with connect() as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM download_history WHERE playlist_item_id=?", (film,)).fetchone()[0], 1)
            conn.execute("UPDATE playlist_items SET failure_dismissed_id=NULL WHERE id=?", (film,))
        self.assertEqual((await self._by_id())[film]["issues"], ["submit_failed"])
        # 之后又完成了一次新的寻片：旧的提交失败作废（重新提交本来就要新的候选）。
        with connect() as conn:
            conn.execute(
                """INSERT INTO search_attempts(task_id,playlist_item_id,site_id,site_name,status,result_count,duration_ms,created_at,finished_at)
                   VALUES(?,?,?,?,?,?,?,?,?)""",
                (self.task_id, film, self.site_id, "站点B", "success", 1, 100, "2999-01-01T00:00:00+00:00", "2999-01-01T00:00:00+00:00"),
            )
        self.assertNotIn("submit_failed", (await self._by_id())[film]["issues"])

    async def test_unselected_candidates_expire_after_seven_days_but_nothing_else_does(self) -> None:
        old = "2000-01-01T00:00:00+00:00"
        with connect() as conn:
            conn.execute("UPDATE candidates SET created_at=?", (old,))
        # 有合格候选却一直没选的影片被清除；已选定的、只有被排除候选的（等待资源）不动。
        self.assertEqual(film_service.clear_stale_candidates(), 1)
        by_id = await self._by_id()
        self.assertEqual(by_id[self.items["candidates"]]["status"], "missing")
        self.assertEqual(by_id[self.items["selected"]]["status"], "selected")
        self.assertEqual(by_id[self.items["no_eligible"]]["issues"], ["no_eligible"])

    async def test_the_detail_tells_when_the_unselected_candidates_will_be_cleared(self) -> None:
        from datetime import datetime, timezone

        from app.api.films import film_detail

        detail = await film_detail(self.items["candidates"])
        expire = datetime.fromisoformat(detail["candidates_expire_at"])
        left = (expire - datetime.now(timezone.utc)).total_seconds() / 86400
        self.assertTrue(6.9 < left < 7.1, left)
        self.assertIsNone((await film_detail(self.items["missing"]))["candidates_expire_at"])


class IdentityCheckTests(FilmFixture):
    """等待资源的影片对 TMDB 识别做二次核实：只打标记，不自动改。"""

    def _prepare(self, **values: object) -> int:
        item_id = self.items["no_eligible"]
        with connect() as conn:
            for column, value in values.items():
                conn.execute(f"UPDATE playlist_items SET {column}=? WHERE id=?", (value, item_id))  # nosec B608
        return item_id

    async def _verify(self, find_results: list[dict] | None = None, details: dict | None = None) -> int:
        from app.services import identity

        item_id = self.items["no_eligible"]
        with connect() as conn:
            row = dict(conn.execute("SELECT * FROM playlist_items WHERE id=?", (item_id,)).fetchone())
        with patch.object(identity.settings, "tmdb_api_key", "k"), \
             patch.object(TMDBClient, "find_by_imdb", new=AsyncMock(return_value=find_results or [])), \
             patch.object(TMDBClient, "movie_details", new=AsyncMock(return_value=details or {})):
            return await identity.verify_waiting_identities([row])

    async def _flag(self) -> object:
        from app.services.identity import identity_flag

        with connect() as conn:
            row = dict(conn.execute("SELECT * FROM playlist_items WHERE id=?", (self.items["no_eligible"],)).fetchone())
        return identity_flag(row)

    async def test_imdb_pointing_to_another_film_is_flagged_with_the_suggestion(self) -> None:
        self._prepare(tmdb_id=111, tmdb_title="错的片", tmdb_year=2001, imdb_id="tt0000001", tmdb_imdb_id="tt0000002")
        flagged = await self._verify(find_results=[{"id": 222, "title": "对的片", "release_date": "2002-05-01"}])
        self.assertEqual(flagged, 1)
        flag = await self._flag()
        self.assertEqual(flag["suggested"], {"tmdb_id": 222, "title": "对的片", "year": 2002})
        self.assertIn("tt0000001", flag["reason"])
        # 识别被改成别的以后，旧标记不再显示（也不会被自动改回）。
        self._prepare(tmdb_id=222)
        self.assertIsNone(await self._flag())

    async def test_matching_identity_is_not_flagged_and_is_not_rechecked_soon(self) -> None:
        self._prepare(tmdb_id=111, imdb_id="tt0000001", tmdb_imdb_id="tt0000001")
        self.assertEqual(await self._verify(), 0)
        self.assertIsNone(await self._flag())
        # 核实结果沿用一段时间：不再向 TMDB 查询。
        from app.services import identity

        with connect() as conn:
            row = dict(conn.execute("SELECT * FROM playlist_items WHERE id=?", (self.items["no_eligible"],)).fetchone())
        self.assertFalse(identity._needs_check(row, utc_now()))

    async def test_source_tmdb_id_disagreement_and_year_mismatch_are_flagged(self) -> None:
        self._prepare(tmdb_id=111, source_tmdb_id=333, imdb_id=None, tmdb_imdb_id=None)
        self.assertEqual(await self._verify(details={"id": 333, "title": "来源给的", "release_date": "1999-01-01"}), 1)
        self.assertEqual((await self._flag())["suggested"]["tmdb_id"], 333)
        self._prepare(source_tmdb_id=None, identity_check=None, year=1960, tmdb_year=2015)
        self.assertEqual(await self._verify(), 1)
        self.assertIsNone((await self._flag())["suggested"])


class DuplicateVersionTests(FilmFixture):
    """Emby 里同一部影片有多个实体文件时，详情里列出全部版本。"""

    async def _detail_with(self, versions: list[dict] | Exception) -> dict:
        settings.emby_base_url, settings.emby_api_key = "http://emby.test", "emby-test"
        with connect() as conn:
            item_id = to_int(conn.execute(
                "SELECT id FROM playlist_items WHERE playlist_id=? ORDER BY rank_no LIMIT 1", (self.playlist_id,),
            ).fetchone()[0])
            conn.execute("UPDATE playlist_items SET library_state='in_library' WHERE id=?", (item_id,))
        mock = AsyncMock(side_effect=versions) if isinstance(versions, Exception) else AsyncMock(return_value=versions)
        with patch("app.api.films.EmbyClient.versions", new=mock), \
             patch("app.api.films.hydrate_recent_emby_posters", new=AsyncMock()), self._no_transmission():
            return await film_routes.film_detail(item_id)

    async def test_lists_versions_when_more_than_one(self) -> None:
        versions = [
            {"name": "A.2160p.mkv", "size": 40_000_000_000, "resolution": "3840×2160"},
            {"name": "A.1080p.mkv", "size": 9_000_000_000, "resolution": "1920×1080"},
        ]
        detail = await self._detail_with(versions)
        self.assertEqual(detail["library_versions"], versions)

    async def test_single_version_or_emby_failure_shows_nothing(self) -> None:
        one = [{"name": "A.mkv", "size": 1, "resolution": None}]
        self.assertEqual((await self._detail_with(one))["library_versions"], [])
        self.assertEqual((await self._detail_with(RuntimeError("Emby 离线")))["library_versions"], [])


class FilmOverviewTests(FilmFixture):
    """影片简介：识别落库、详情按需拉取缓存、重识别切换与失败优雅降级。"""

    def _overview(self, item_id: int) -> str | None:
        with connect() as conn:
            return conn.execute("SELECT tmdb_overview FROM playlist_items WHERE id=?", (item_id,)).fetchone()[0]

    async def test_detail_fetches_caches_and_reuses_overview_and_backdrop(self) -> None:
        settings.tmdb_api_key = "tmdb-test"
        item_id = self.items["missing"]
        details = AsyncMock(return_value={"overview": "  一段关于电影藏馆的故事。\n第二行。  ", "backdrop_path": "/bg_ok.jpg"})
        with self._no_transmission(), patch("app.api.films.TMDBClient.movie_details", new=details):
            first = await film_routes.film_detail(item_id)
            second = await film_routes.film_detail(item_id)
        self.assertEqual(first["overview"], "一段关于电影藏馆的故事。 第二行。")
        self.assertEqual(second["overview"], first["overview"])
        details.assert_awaited_once()
        with connect() as conn:
            row = conn.execute("SELECT tmdb_overview, tmdb_backdrop_path FROM playlist_items WHERE id=?", (item_id,)).fetchone()
        self.assertEqual((row["tmdb_overview"], row["tmdb_backdrop_path"]), ("一段关于电影藏馆的故事。 第二行。", "/bg_ok.jpg"))

    async def test_empty_overview_caches_sentinel_and_error_degrades_gracefully(self) -> None:
        settings.tmdb_api_key = "tmdb-test"
        empty_id = self.items["missing"]
        fail_id = self.items["candidates"]
        empty_mock = AsyncMock(return_value={"overview": "   "})
        with self._no_transmission(), patch("app.api.films.TMDBClient.movie_details", new=empty_mock):
            self.assertIsNone((await film_routes.film_detail(empty_id))["overview"])
            self.assertIsNone((await film_routes.film_detail(empty_id))["overview"])
        empty_mock.assert_awaited_once()
        self.assertEqual(self._overview(empty_id), "")

        fail_mock = AsyncMock(side_effect=RuntimeError("TMDB 超时"))
        with self._no_transmission(), patch("app.api.films.TMDBClient.movie_details", new=fail_mock):
            detail = await film_routes.film_detail(fail_id)
        self.assertIsNone(detail["overview"])
        self.assertIsNone(self._overview(fail_id))

    async def test_persist_and_reidentify_update_or_reset_overview(self) -> None:
        item_id = self.items["missing"]
        persist_tmdb_item(item_id, {"id": 102, "title": "旧片", "original_title": "Old", "release_date": "2002-01-01", "overview": "初版简介"})
        self.assertEqual(self._overview(item_id), "初版简介")
        # 同一部片再次保存若无新简介则保留原值。
        persist_tmdb_item(item_id, {"id": 102, "title": "旧片", "original_title": "Old", "release_date": "2002-01-01"})
        self.assertEqual(self._overview(item_id), "初版简介")
        # 换成另一部片时清空旧简介，或写入新简介。
        film_service.reidentify_item(item_id, {"id": 999, "title": "新片", "original_title": "New", "release_date": "2020-01-01"})
        self.assertIsNone(self._overview(item_id))
        film_service.reidentify_item(item_id, {"id": 999, "title": "新片", "original_title": "New", "release_date": "2020-01-01", "overview": "新版简介"})
        self.assertEqual(self._overview(item_id), "新版简介")

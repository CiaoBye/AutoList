"""补全：系列与导演作品里缺的影片、忽略，以及加入自动管理的“补全”片单并开始寻片。"""

from __future__ import annotations

import json
from datetime import date, timedelta
from unittest.mock import AsyncMock, patch

import httpx
from fastapi import HTTPException

from app.api import completion as completion_routes
from app.clients import TMDBClient
from app.config import settings
from app.database import connect
from app.schemas import CompletionAddPayload
from app.services import completion
from app.tasks import SEARCH
from app.util import to_int, utc_now
from tests.support import IsolatedAppTestCase

FUTURE = (date.today() + timedelta(days=200)).isoformat()


class CompletionTests(IsolatedAppTestCase):
    async def asyncSetUp(self) -> None:
        await super().asyncSetUp()
        settings.tmdb_api_key = "tmdb-test"
        completion._failures.clear()
        self.addCleanup(completion._failures.clear)
        with connect() as conn:
            self.playlist_id = to_int(conn.execute("INSERT INTO playlists(name,position,created_at) VALUES('片单',1,?)", (utc_now(),)).lastrowid)
            for rank, (title, tmdb, state) in enumerate([("Godfather", 238, "in_library"), ("Godfather II", 240, "not_found"), ("Heat", 949, "in_library")], 1):
                conn.execute(
                    "INSERT INTO playlist_items(playlist_id,rank_no,original_title,tmdb_id,library_state) VALUES(?,?,?,?,?)",
                    (self.playlist_id, rank, title, tmdb, state),
                )

    def _cache_collection(self, collection_id: int = 230) -> None:
        parts = [
            {"id": 238, "title": "教父", "release_date": "1972-03-14"},
            {"id": 240, "title": "教父 2", "release_date": "1974-12-12"},
            {"id": 242, "title": "教父 3", "release_date": "1990-12-25"},
            {"id": 9999, "title": "教父 4", "release_date": FUTURE},
        ]
        with connect() as conn:
            conn.execute("INSERT OR REPLACE INTO tmdb_collections(id,name,parts_json,fetched_at) VALUES(?,?,?,?)",
                         (collection_id, "教父三部曲", json.dumps(parts, ensure_ascii=False), utc_now()))
            conn.execute("UPDATE playlist_items SET collection_id=? WHERE tmdb_id IN (238,240)", (collection_id,))
            conn.execute("UPDATE playlist_items SET collection_id=0 WHERE tmdb_id=949")

    async def test_scan_reads_collection_ids_then_parts_in_small_batches(self) -> None:
        details = {238: {"belongs_to_collection": {"id": 230}}, 240: {"belongs_to_collection": {"id": 230}}, 949: {"belongs_to_collection": None}}
        parts = {"name": "教父三部曲", "parts": [{"id": 238, "title": "教父", "release_date": "1972-03-14", "vote_count": 100}]}
        with patch.object(TMDBClient, "movie_details", new=AsyncMock(side_effect=lambda tmdb_id: details[tmdb_id])), \
             patch.object(TMDBClient, "collection_details", new=AsyncMock(return_value=parts)) as collection:
            first = await completion.scan_collections()
            second = await completion.scan_collections()
        self.assertEqual(first, 4)  # 3 部影片的系列编号 + 1 个系列的影片列表
        self.assertEqual(second, 0)  # 已经读完，不再请求
        collection.assert_awaited_once_with(230)
        with connect() as conn:
            ids = {row["tmdb_id"]: row["collection_id"] for row in conn.execute("SELECT tmdb_id,collection_id FROM playlist_items")}
            self.assertEqual(ids, {238: 230, 240: 230, 949: 0})
            self.assertEqual(conn.execute("SELECT name FROM tmdb_collections WHERE id=230").fetchone()["name"], "教父三部曲")

    async def test_failed_reads_are_retried_next_time(self) -> None:
        with patch.object(TMDBClient, "movie_details", new=AsyncMock(side_effect=RuntimeError("TMDB 超时"))):
            self.assertEqual(await completion.scan_collections(), 0)
        with connect() as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM playlist_items WHERE collection_id IS NULL").fetchone()[0], 3)

    async def test_not_found_is_recorded_and_not_retried(self) -> None:
        def missing(_id: int) -> None:
            request = httpx.Request("GET", "https://api.themoviedb.org/3/x")
            raise httpx.HTTPStatusError("404 Not Found", request=request, response=httpx.Response(404, request=request))

        details = {238: {"belongs_to_collection": {"id": 230}}, 240: {"belongs_to_collection": {"id": 230}}}
        with patch.object(TMDBClient, "movie_details", new=AsyncMock(side_effect=lambda tmdb_id: details[tmdb_id] if tmdb_id in details else missing(tmdb_id))), \
             patch.object(TMDBClient, "collection_details", new=AsyncMock(side_effect=missing)) as collection:
            await completion.scan_collections()
            await completion.scan_collections()
        collection.assert_awaited_once_with(230)  # 系列已被 TMDB 删除：记下后不再每次同步都去读
        with connect() as conn:
            ids = {row["tmdb_id"]: row["collection_id"] for row in conn.execute("SELECT tmdb_id,collection_id FROM playlist_items")}
        self.assertEqual(ids, {238: 0, 240: 0, 949: 0})

    async def test_other_failures_back_off_and_warn_once(self) -> None:
        reader = AsyncMock(side_effect=RuntimeError("TMDB 超时"))
        with patch.object(TMDBClient, "movie_details", new=reader), \
             patch("app.services.completion.event_logger") as logger:
            await completion.scan_collections()
            await completion.scan_collections()
        self.assertEqual(reader.await_count, 3)  # 第二次在退避期内，不再请求
        self.assertEqual(logger.return_value.warning.call_count, 3)  # 每部影片只在第一次失败时警告
        for key in list(completion._failures):
            completion._failures[key] = (1, 0.0)  # 退避到期
        with patch.object(TMDBClient, "movie_details", new=AsyncMock(return_value={"belongs_to_collection": None})), \
             patch.object(TMDBClient, "collection_details", new=AsyncMock()):
            self.assertEqual(await completion.scan_collections(), 3)
        self.assertEqual(completion._failures, {})

    async def test_collections_view_lists_missing_released_parts_and_ignore_works(self) -> None:
        self._cache_collection()
        with connect() as conn:
            view = completion.collections_view(conn)
        (collection,) = view["collections"]
        self.assertEqual((collection["name"], collection["owned"], collection["total"], collection["missing"]), ("教父三部曲", 1, 4, 1))
        states = {part["tmdb_id"]: part["state"] for part in collection["parts"]}
        self.assertEqual(states, {238: "owned", 240: "listed", 242: "missing", 9999: "unreleased"})
        self.assertEqual((view["scanned"], view["total"]), (3, 3))
        completion.set_ignored(242, True)
        with connect() as conn:
            self.assertEqual(completion.collections_view(conn)["collections"], [])  # 缺的被忽略后，这个系列没有可补全的了
        completion.set_ignored(242, False)
        with connect() as conn:
            self.assertEqual(len(completion.collections_view(conn)["collections"]), 1)

    def _site(self) -> None:
        with connect() as conn:
            conn.execute("INSERT INTO pt_sites(name,adapter,base_url,enabled,search_enabled,created_at) VALUES('S','nexusphp','https://s.example',1,1,?)", (utc_now(),))

    async def test_add_creates_the_managed_playlist_once_and_starts_a_search(self) -> None:
        self._site()
        details = {242: {"id": 242, "title": "教父3", "original_title": "The Godfather Part III", "release_date": "1990-12-25", "imdb_id": "tt0099674",
                         "belongs_to_collection": {"id": 230}}}
        with patch.object(TMDBClient, "movie_details", new=AsyncMock(side_effect=lambda tmdb_id: details[tmdb_id])), \
             patch("app.services.completion.SEARCH.start") as start, patch("app.services.search.run_search", new=lambda _id: None):
            result = await completion_routes.add(CompletionAddPayload(tmdb_ids=[242, 238]))
            with self.assertRaises(HTTPException) as repeated:  # 第二次：已经在片单里，没有新的可加
                await completion_routes.add(CompletionAddPayload(tmdb_ids=[242]))
        self.assertEqual(repeated.exception.status_code, 422)
        self.assertEqual((result["added"], [row["tmdb_id"] for row in result["skipped"]]), (1, [238]))  # 已入馆的不再加
        start.assert_called_once()
        with connect() as conn:
            playlists = conn.execute("SELECT id,name FROM playlists WHERE source_type='completion'").fetchall()
            self.assertEqual([(row["name"]) for row in playlists], ["补全"])
            item = conn.execute("SELECT * FROM playlist_items WHERE tmdb_id=242").fetchone()
            task = conn.execute("SELECT trigger,item_ids_json FROM search_tasks WHERE id=?", (result["task_id"],)).fetchone()
        self.assertEqual((item["playlist_id"], item["rank_no"], item["original_title"], item["year"], item["chinese_title"], item["collection_id"]),
                         (playlists[0]["id"], 1, "The Godfather Part III", 1990, "教父3", 230))
        self.assertEqual(item["tmdb_title"], "教父3")
        self.assertEqual((task["trigger"], json.loads(task["item_ids_json"])), ("completion", [item["id"]]))

    async def test_add_without_sites_or_new_films_is_refused(self) -> None:
        with self.assertRaises(HTTPException) as no_sites:
            await completion.add_and_search([242])
        self.assertEqual(no_sites.exception.status_code, 422)
        self._site()
        with self.assertRaises(HTTPException) as nothing:
            await completion.add_and_search([238, 240])  # 都已在片单里
        self.assertIn("没有可以加入", nothing.exception.detail)
        with patch.object(TMDBClient, "movie_details", new=AsyncMock(side_effect=RuntimeError("TMDB 超时"))), \
             self.assertRaises(HTTPException):
            await completion.add_and_search([242])

    async def test_add_leaves_nothing_behind_when_search_slots_are_full(self) -> None:
        self._site()
        details = {242: {"id": 242, "title": "教父3", "original_title": "The Godfather Part III", "release_date": "1990-12-25"}}
        # 读 TMDB 前名额还有，写入时已满（其间别的寻片任务占满了）：整体回滚。
        with patch.object(TMDBClient, "movie_details", new=AsyncMock(side_effect=lambda tmdb_id: details[tmdb_id])), \
             patch.object(SEARCH, "capacity_error", side_effect=[None, "已有 3 个寻片任务在运行"]), \
             self.assertRaises(HTTPException) as full:
            await completion.add_and_search([242])
        self.assertEqual(full.exception.status_code, 429)
        with connect() as conn:
            self.assertIsNone(conn.execute("SELECT id FROM playlist_items WHERE tmdb_id=242").fetchone())
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM search_tasks").fetchone()[0], 0)

    def test_payload_limits_batch_to_30(self) -> None:
        with self.assertRaises(ValueError):
            CompletionAddPayload(tmdb_ids=list(range(1, 32)))

    async def test_director_view_keeps_directing_credits_and_hides_obscure_unlisted_films(self) -> None:
        credits = {"crew": [
            {"id": 949, "job": "Director", "title": "Heat", "release_date": "1995-12-15", "vote_count": 9000},
            {"id": 240, "job": "Director", "title": "教父 2", "release_date": "1974-12-12", "vote_count": 7000},
            {"id": 242, "job": "Director", "title": "教父 3", "release_date": "1990-12-25", "vote_count": 5000},
            {"id": 300, "job": "Director", "title": "冷门短片", "release_date": "1999-01-01", "vote_count": 3},
            {"id": 301, "job": "Producer", "title": "只是制片", "release_date": "2000-01-01", "vote_count": 9000},
            {"id": 302, "job": "Director", "title": "未上映", "release_date": FUTURE, "vote_count": 5000},
        ]}
        with patch.object(TMDBClient, "person_details", new=AsyncMock(return_value={"name": "某导演"})), \
             patch.object(TMDBClient, "person_movie_credits", new=AsyncMock(return_value=credits)):
            view = await completion.director_view(1, min_votes=100)
        self.assertEqual(view["name"], "某导演")
        self.assertEqual([(film["tmdb_id"], film["state"]) for film in view["films"]],
                         [(240, "listed"), (242, "missing"), (949, "owned"), (302, "unreleased")])
        self.assertEqual((view["owned"], view["total"]), (1, 4))

    async def test_search_directors_keeps_only_directors(self) -> None:
        people = [{"id": 1, "name": "导演甲", "known_for_department": "Directing", "known_for": [{"title": "片A"}]},
                  {"id": 2, "name": "演员乙", "known_for_department": "Acting", "known_for": []}]
        with patch.object(TMDBClient, "search_person", new=AsyncMock(return_value=people)):
            self.assertEqual(await completion.search_directors("甲"), [{"id": 1, "name": "导演甲", "known_for": ["片A"]}])

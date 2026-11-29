"""馆藏结构：画质分布、重复版本、体积，以及书目里的“重复版本”标记与画质筛选。"""

from __future__ import annotations

from unittest.mock import AsyncMock, patch

from app.api import films as film_routes
from app.api import home as home_routes
from app.clients import EmbyClient
from app.database import connect
from app.services import library
from app.services.library import library_facts, summarize_versions
from app.util import to_int, utc_now
from tests.support import IsolatedAppTestCase

NO_DOWNLOADS = AsyncMock(return_value=([], "known_empty"))


class LibraryOverviewTests(IsolatedAppTestCase):
    def _films(self) -> int:
        with connect() as conn:
            playlist_id = to_int(conn.execute("INSERT INTO playlists(name,position,created_at) VALUES('片单',1,?)", (utc_now(),)).lastrowid)
            rows = [  # (标题, 状态, 画质, 体积 GB, 版本数)
                ("A", "in_library", 2160, 40, 1), ("B", "in_library", 1080, 10, 2), ("C", "in_library", 1080, 8, 1),
                ("D", "in_library", 720, 3, 1), ("E", "in_library", None, None, None), ("F", "not_found", None, None, None),
            ]
            for rank, (title, state, tier, size, copies) in enumerate(rows, 1):
                conn.execute(
                    """INSERT INTO playlist_items(playlist_id,rank_no,original_title,library_state,library_tier,library_size,library_copies)
                       VALUES(?,?,?,?,?,?,?)""",
                    (playlist_id, rank, title, state, tier, size * 1024**3 if size else None, copies),
                )
        return playlist_id

    def test_summarize_versions_takes_best_tier_total_size_and_count(self) -> None:
        facts = summarize_versions([
            {"name": "a", "size": 10, "tier": 1080}, {"name": "b", "size": 30, "tier": 2160}, {"name": "c", "size": None, "tier": None},
        ])
        self.assertEqual(facts, {"tier": 2160, "size": 40, "copies": 3})
        self.assertEqual(summarize_versions([]), {"tier": None, "size": None, "copies": 0})

    async def test_library_facts_returns_none_when_emby_fails(self) -> None:
        with patch.object(EmbyClient, "versions", new=AsyncMock(side_effect=RuntimeError("Emby 离线"))):
            self.assertIsNone(await library_facts(EmbyClient(), 1, None))

    async def test_scan_keeps_facts_when_versions_cannot_be_read(self) -> None:
        playlist_id = self._films()
        with connect() as conn:
            conn.execute("UPDATE playlist_items SET tmdb_id=rank_no WHERE playlist_id=?", (playlist_id,))
            task_id = to_int(conn.execute(
                "INSERT INTO library_scan_tasks(playlist_id,status,total,created_at,updated_at) VALUES(?,'queued',6,?,?)",
                (playlist_id, utc_now(), utc_now()),
            ).lastrowid)
        states = {1: "in_library", 2: "in_library", 3: "in_library", 4: "missing", 5: "in_library", 6: "missing"}

        async def details(_emby, _title, _year, tmdb_id, _imdb, raise_errors=False):  # type: ignore[no-untyped-def]
            return states[tmdb_id], f"e{tmdb_id}", None

        with patch.object(library, "library_details", new=details), \
             patch.object(EmbyClient, "versions", new=AsyncMock(side_effect=RuntimeError("Emby 忙"))), \
             patch.object(library, "sync_watch_state", new=AsyncMock(return_value=0)):
            await library.run_library_scan(task_id)
        with connect() as conn:
            rows = {row["original_title"]: (row["library_tier"], row["library_copies"]) for row in conn.execute("SELECT * FROM playlist_items")}
        self.assertEqual(rows["B"], (1080, 2))  # 读版本失败：保留原记录
        self.assertEqual(rows["D"], (None, None))  # 已不在馆里：清空

    async def test_recheck_also_revisits_owned_films_once_a_day(self) -> None:
        playlist_id = self._films()
        old = "2020-01-01T00:00:00+00:00"
        with connect() as conn:
            conn.execute("UPDATE playlist_items SET tmdb_id=rank_no,library_checked_at=? WHERE playlist_id=?", (utc_now(), playlist_id))
            conn.execute("UPDATE playlist_items SET library_checked_at=? WHERE original_title IN ('A','B')", (old,))
        seen: list[int] = []

        async def details(_emby, _title, _year, tmdb_id, _imdb, raise_errors=False):  # type: ignore[no-untyped-def]
            seen.append(tmdb_id)
            return ("missing", None, None) if tmdb_id == 1 else ("in_library", f"e{tmdb_id}", None)

        emby = (
            patch.object(library.settings, "emby_base_url", "http://emby.example"),
            patch.object(library.settings, "emby_api_key", "k"),
            patch.object(library, "library_details", new=details),
            patch.object(EmbyClient, "versions", new=AsyncMock(return_value=[{"size": 5, "tier": 2160}])),
        )
        library._owned_misses.clear()
        self.addCleanup(library._owned_misses.clear)
        with emby[0], emby[1], emby[2], emby[3]:
            arrived = await library.recheck_library_states()
            self.assertEqual(sorted(seen), [1, 2, 6])  # 未入馆的 F，加上超过一天没核对的已入馆 A、B
            self.assertEqual(arrived, 1)  # 只有 F 是新入馆；B 原本就在馆里，不重复计入
            with connect() as conn:
                rows = {row["original_title"]: row for row in conn.execute("SELECT * FROM playlist_items")}
            self.assertEqual((rows["A"]["library_state"], rows["A"]["library_tier"]), ("in_library", 2160))  # 第一次查不到：先不改
            self.assertEqual((rows["B"]["library_tier"], rows["B"]["library_copies"], rows["B"]["library_size"]), (2160, 1, 5))
            seen.clear()
            await library.recheck_library_states()
            self.assertEqual(seen, [])  # 一小时内不再查 A
            library._owned_misses[1] -= library.OWNED_MISS_CONFIRM_SECONDS
            await library.recheck_library_states()
        self.assertEqual(seen, [1])
        with connect() as conn:
            row = conn.execute("SELECT library_state,library_tier FROM playlist_items WHERE original_title='A'").fetchone()
        self.assertEqual((row["library_state"], row["library_tier"]), ("missing", None))  # 隔一小时仍查不到：确认删掉了
        self.assertEqual(library._owned_misses, {})

    async def test_owned_film_found_again_clears_the_miss(self) -> None:
        playlist_id = self._films()
        with connect() as conn:
            conn.execute("UPDATE playlist_items SET tmdb_id=rank_no,library_checked_at=? WHERE playlist_id=?", (utc_now(), playlist_id))
            conn.execute("UPDATE playlist_items SET library_checked_at='2020-01-01T00:00:00+00:00' WHERE original_title='A'")
        answers = iter(["missing", "in_library"])

        async def details(_emby, _title, _year, tmdb_id, _imdb, raise_errors=False):  # type: ignore[no-untyped-def]
            return (next(answers) if tmdb_id == 1 else "in_library"), None, None

        library._owned_misses.clear()
        self.addCleanup(library._owned_misses.clear)
        with patch.object(library.settings, "emby_base_url", "http://emby.example"), \
             patch.object(library.settings, "emby_api_key", "k"), \
             patch.object(library, "library_details", new=details), \
             patch.object(EmbyClient, "versions", new=AsyncMock(return_value=[])):
            await library.recheck_library_states()
            library._owned_misses[1] -= library.OWNED_MISS_CONFIRM_SECONDS
            await library.recheck_library_states()  # Emby 重扫完又找到了
        with connect() as conn:
            self.assertEqual(conn.execute("SELECT library_state FROM playlist_items WHERE original_title='A'").fetchone()[0], "in_library")
        self.assertEqual(library._owned_misses, {})

    async def test_all_playlists_overview_counts_each_film_once(self) -> None:
        playlist_id = self._films()
        with connect() as conn:
            conn.execute("UPDATE playlist_items SET tmdb_id=rank_no WHERE playlist_id=?", (playlist_id,))
            other = to_int(conn.execute("INSERT INTO playlists(name,position,created_at) VALUES('另一份',2,?)", (utc_now(),)).lastrowid)
            conn.execute(
                """INSERT INTO playlist_items(playlist_id,rank_no,original_title,tmdb_id,library_state,library_tier,library_size,library_copies)
                   VALUES(?,1,'B',2,'in_library',1080,?,2)""",
                (other, 10 * 1024**3),
            )
        data = await home_routes.overview(playlist_id=None)
        self.assertEqual((data["in_library"], data["duplicates"], data["total_size"]), (5, 1, 61 * 1024**3))

    async def test_overview_counts_tiers_duplicates_and_sizes(self) -> None:
        playlist_id = self._films()
        data = await home_routes.overview(playlist_id=playlist_id)
        self.assertEqual(data["in_library"], 5)
        self.assertEqual(data["tiers"], {"2160": 1, "1080": 2, "720": 1, "480": 0, "unknown": 1})
        self.assertEqual((data["duplicates"], data["upgradable"], data["sized"]), (1, 3, 4))
        self.assertEqual(data["total_size"], 61 * 1024**3)
        self.assertEqual((await home_routes.overview(playlist_id=None))["in_library"], 5)

    async def test_films_mark_duplicates_and_filter_by_tier(self) -> None:
        playlist_id = self._films()
        with patch("app.services.films._current_downloads_cached", new=NO_DOWNLOADS):
            page = await film_routes.films(playlist_id=playlist_id, status="all", q="", page=1, page_size=60)
            by_title = {film["original_title"]: film for film in page["items"]}
            self.assertEqual(by_title["B"]["issues"], ["duplicate", "upgradable"])
            self.assertEqual(by_title["A"]["issues"], [])
            self.assertEqual((page["counts"]["tier:2160"], page["counts"]["tier:1080"], page["counts"]["tier:unknown"], page["counts"]["issue:duplicate"]), (1, 2, 1, 1))
            for status, expected in (("tier:1080", {"B", "C"}), ("tier:unknown", {"E"}), ("issue:duplicate", {"B"})):
                filtered = await film_routes.films(playlist_id=playlist_id, status=status, q="", page=1, page_size=60)
                self.assertEqual({film["original_title"] for film in filtered["items"]}, expected, status)
            with self.assertRaises(Exception):
                await film_routes.films(playlist_id=playlist_id, status="tier:999", q="", page=1, page_size=60)

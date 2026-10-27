"""馆藏结构：画质分布、重复版本、体积，以及书目里的“重复版本”标记与画质筛选。"""

from __future__ import annotations

from unittest.mock import AsyncMock, patch

from app.api import films as film_routes
from app.api import home as home_routes
from app.clients import EmbyClient
from app.database import connect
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

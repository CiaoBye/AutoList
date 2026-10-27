"""观看状态：Emby 里“看过”的电影对到片单影片，书目筛选、片单进度与“今晚看什么”。"""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock, patch

from app.api import films as film_routes
from app.api import home as home_routes
from app.clients import EmbyClient
from app.config import settings
from app.database import connect
from app.queries.films import playlist_summaries
from app.services.library import sync_watch_state
from app.util import to_int, utc_now
from tests.support import IsolatedAppTestCase

NO_DOWNLOADS = AsyncMock(return_value=([], "known_empty"))


class WatchStateTests(IsolatedAppTestCase):
    def _films(self) -> dict[str, int]:
        with connect() as conn:
            playlist_id = to_int(conn.execute("INSERT INTO playlists(name,position,created_at) VALUES('片单',1,?)", (utc_now(),)).lastrowid)
            ids = {}
            for key, (rank, title, tmdb, imdb, state) in {
                "seen": (1, "Seen", 238, "tt0068646", "in_library"),
                "seen_by_imdb": (2, "SeenImdb", None, "tt0071562", "in_library"),
                "unseen": (3, "Unseen", 424, "tt0108052", "in_library"),
                "missing": (4, "Missing", 603, "tt0133093", "not_found"),
            }.items():
                ids[key] = to_int(conn.execute(
                    """INSERT INTO playlist_items(playlist_id,rank_no,original_title,tmdb_id,imdb_id,library_state)
                       VALUES(?,?,?,?,?,?)""", (playlist_id, rank, title, tmdb, imdb, state),
                ).lastrowid)
        self.playlist_id = playlist_id
        return ids

    def _watched(self) -> dict[int, int | None]:
        with connect() as conn:
            return {row["id"]: row["watched"] for row in conn.execute("SELECT id,watched FROM playlist_items").fetchall()}

    async def test_sync_matches_by_tmdb_or_imdb_and_clears_films_not_in_library(self) -> None:
        ids = self._films()
        with patch.object(EmbyClient, "played_movies", new=AsyncMock(return_value=({238}, {"tt0071562"}))):
            changed = await sync_watch_state()
        self.assertEqual(changed, 3)
        watched = self._watched()
        self.assertEqual(
            (watched[ids["seen"]], watched[ids["seen_by_imdb"]], watched[ids["unseen"]], watched[ids["missing"]]), (1, 1, 0, None),
        )
        with patch.object(EmbyClient, "played_movies", new=AsyncMock(return_value=({238}, {"tt0071562"}))):
            self.assertEqual(await sync_watch_state(), 0)  # 没有变化不写库

    async def test_films_filter_counts_and_playlist_progress(self) -> None:
        ids = self._films()
        with patch.object(EmbyClient, "played_movies", new=AsyncMock(return_value=({238}, set()))):
            await sync_watch_state()
        with patch("app.services.films._current_downloads_cached", new=NO_DOWNLOADS):
            page = await film_routes.films(playlist_id=self.playlist_id, status="watch:unwatched", q="", page=1, page_size=60)
            self.assertEqual([film["id"] for film in page["items"]], [ids["seen_by_imdb"], ids["unseen"]])
            self.assertEqual((page["counts"]["watch:watched"], page["counts"]["watch:unwatched"]), (1, 2))
            seen = await film_routes.films(playlist_id=self.playlist_id, status="watch:watched", q="", page=1, page_size=60)
            self.assertEqual([(film["id"], film["watched"]) for film in seen["items"]], [(ids["seen"], True)])
            self.assertIsNone((await film_routes.films(playlist_id=self.playlist_id, status="missing", q="", page=1, page_size=60))["items"][0]["watched"])
        with connect() as conn:
            self.assertEqual(playlist_summaries(conn)[0]["watched_count"], 1)

    async def test_tonight_picks_only_unwatched_library_films(self) -> None:
        ids = self._films()
        with patch.object(EmbyClient, "played_movies", new=AsyncMock(return_value=({238}, set()))):
            await sync_watch_state()
        with patch("app.services.films._current_downloads_cached", new=NO_DOWNLOADS):
            picked = await home_routes.tonight(playlist_id=self.playlist_id, n=10)
        self.assertEqual({film["id"] for film in picked}, {ids["seen_by_imdb"], ids["unseen"]})
        with patch("app.services.films._current_downloads_cached", new=NO_DOWNLOADS):
            self.assertEqual(len(await home_routes.tonight(playlist_id=self.playlist_id, n=1)), 1)

    async def test_played_movies_unions_users_and_pages(self) -> None:
        settings.emby_base_url, settings.emby_api_key = "http://emby.test", "k"

        def reply(payload):
            response = MagicMock()
            response.json.return_value = payload
            return response

        calls = []

        async def fake_request(_client, _method, path, params=None, **_kwargs):
            calls.append((path, (params or {}).get("StartIndex")))
            if path == "/emby/Users":
                return reply([{"Id": "u1"}, {"Id": "u2"}])
            if path.endswith("/u1/Items"):
                first = (params or {}).get("StartIndex") == 0
                return reply({"TotalRecordCount": 3, "Items": [{"ProviderIds": {"Tmdb": "1", "Imdb": "tt0000001"}}, {"ProviderIds": {"Tmdb": "2"}}] if first
                              else [{"ProviderIds": {"Tmdb": "3"}}]})
            return reply({"TotalRecordCount": 1, "Items": [{"ProviderIds": {"imdb": "TT0000009"}}]})

        with patch("app.clients.emby.safe_request", new=fake_request):
            tmdb, imdb = await EmbyClient().played_movies()
        self.assertEqual((tmdb, imdb), ({1, 2, 3}, {"tt0000001", "tt0000009"}))
        self.assertEqual([call for call in calls if call[0].endswith("/u1/Items")], [("/emby/Users/u1/Items", 0), ("/emby/Users/u1/Items", 2)])

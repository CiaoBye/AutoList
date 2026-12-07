"""Property-based tests turning AutoList's historical bugs (v0.31–v3.21) into universal invariants."""

from __future__ import annotations

import asyncio
import json
import os
import re
import time
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from app import candidate_policy, database, migrations, outbound, security
from app.domain.releases import ReleaseClusters
from app.domain.titles import (
    candidate_identity,
    fold_accents,
    is_collection_title,
    item_identity_keys,
    meaningful_title,
    normalized_title_key,
    strict_torrent_matches_item,
    year_conflict,
)
from app.queries.films import library_overview
from app.services import backups, films as films_svc, site_pause
from app.services.candidates import candidate_view, publish_date
from app.sites import nexusphp
from app.sites.errors import (
    CloudflareChallenge,
    CookieExpired,
    SearchCaptcha,
    SiteMaintenance,
    TwoFactorRequired,
)
from app.sites.profiles import profile_for
from app.state import raw_candidates
from app.util import (
    looks_like_series,
    media_kind,
    promotion_expired,
    raster_image_media_type,
    secret_free,
)
from tests import pbt
from tests.support import IsolatedAppTestCase

ROOT = Path(__file__).resolve().parents[1]


# ---------------------------------------------------------------------------
# Reusable domain strategies
# ---------------------------------------------------------------------------
S_YEAR = pbt.integers(1920, 2030)
S_RES = pbt.sampled_from(["2160p", "1080p", "720p"])
S_CODEC_265 = pbt.sampled_from(["x265", "H.265", "H265", "HEVC"])
S_CODEC_264 = pbt.sampled_from(["x264", "H.264", "H264"])
S_PRIMARY_GROUP = pbt.sampled_from(["ADE", "FRDS", "HDS", "CHD"])
S_SEEDERS = pbt.integers(1, 5000)
S_SAFE_WORD = pbt.text("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ", min_size=4, max_size=12)
S_SECRET = pbt.text("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_-", min_size=12, max_size=32)


class PolicyPropertyTests(unittest.TestCase):
    """Domain 1: candidate_policy historical bugs -> universal properties."""

    def test_p01_hard_exclusions_always_reject(self) -> None:
        markers = pbt.sampled_from(["DIY", "REMUX", "WEB-DL", "WEBDL", "WEBRip", "BDMV", "ISO", "COMPLETE BLU-RAY", "FULL BLU-RAY"])

        @pbt.forall(S_SAFE_WORD, S_YEAR, S_RES, markers, S_PRIMARY_GROUP, S_SEEDERS, name="hard_exclusions")
        def check(word: str, year: int, res: str, marker: str, grp: str, seeders: int) -> None:
            title = f"{word}.{year}.{res}.BluRay.{marker}.x265-{grp}"
            res_obj = candidate_policy.analyze(title, 0, candidate_policy.DEFAULT_POLICY, {"seeders": seeders})
            self.assertFalse(res_obj["eligible"], f"{title} should be excluded")
            self.assertEqual(res_obj["recommendation"], "excluded")
            self.assertTrue(res_obj["exclusion_reason"])

    def test_p02_bdrip_avc_not_raw_disc(self) -> None:
        @pbt.forall(S_SAFE_WORD, S_YEAR, S_RES, S_PRIMARY_GROUP, name="bdrip_avc_allowed")
        def check(word: str, year: int, res: str, grp: str) -> None:
            title = f"{word}.{year}.{res}.BDRip.AVC-{grp}"
            reason = candidate_policy.hard_exclusion_reason(title, candidate_policy.DEFAULT_POLICY)
            self.assertIsNone(reason, f"BDRip AVC misclassified as raw disc: {title} -> {reason}")
            raw_title = f"{word}.{year}.{res}.BluRay.AVC-{grp}"
            raw_reason = candidate_policy.hard_exclusion_reason(raw_title, candidate_policy.DEFAULT_POLICY)
            self.assertIsNotNone(raw_reason, f"Raw BluRay AVC should be excluded: {raw_title}")

    def test_p03_at_site_suffix_never_matches_group(self) -> None:
        site_tags = pbt.sampled_from(["HDSky", "CHDBits", "FRDS", "ADE", "CMCT", "MTeam", "OurBits"])
        unknown_grp = pbt.sampled_from(["MyUnknownGrp", "ZzzRelease", "FooBarTeam"])

        @pbt.forall(S_SAFE_WORD, S_YEAR, unknown_grp, site_tags, name="at_site_isolation")
        def check(word: str, year: int, grp: str, site: str) -> None:
            title = f"{word}.{year}.1080p.BluRay.x265-{grp}@{site}"
            matched = candidate_policy.match_release_group(title, candidate_policy.DEFAULT_POLICY)
            self.assertIsNone(matched, f"Site suffix @{site} leaked into group match: {matched}")

    def test_p04_ipad_encodes_never_match_hds_or_chd(self) -> None:
        ipad = pbt.sampled_from(["HDSPad", "CHDPAD", "HDSpad", "CHDpad"])

        @pbt.forall(S_SAFE_WORD, S_YEAR, ipad, name="ipad_not_hds_chd")
        def check(word: str, year: int, grp: str) -> None:
            title = f"{word}.{year}.1080p.BluRay.x265-{grp}"
            matched = candidate_policy.match_release_group(title, candidate_policy.DEFAULT_POLICY)
            self.assertNotIn(matched, {"HDS", "CHD"})

    def test_p05_known_group_codec_spoofing_non_overridable(self) -> None:
        spoof = pbt.sampled_from([("Fury", "x264"), ("SPM", "x265")])

        @pbt.forall(S_SAFE_WORD, S_YEAR, spoof, S_SEEDERS, name="group_codec_spoofing")
        def check(word: str, year: int, pair: tuple[str, str], seeders: int) -> None:
            grp, wrong_codec = pair
            title = f"{word}.{year}.1080p.BluRay.{wrong_codec}-{grp}"
            res = candidate_policy.analyze(title, 0, candidate_policy.DEFAULT_POLICY, {"seeders": seeders})
            self.assertFalse(res["eligible"])
            self.assertIn("冒用组名", str(res["exclusion_reason"]))
            self.assertFalse(candidate_policy.exclusion_overridable(res["exclusion_reason"]))

    def test_p06_zero_seeders_excluded_and_non_overridable(self) -> None:
        @pbt.forall(S_SAFE_WORD, S_YEAR, S_PRIMARY_GROUP, name="zero_seeders")
        def check(word: str, year: int, grp: str) -> None:
            title = f"{word}.{year}.2160p.BluRay.x265-{grp}"
            res = candidate_policy.analyze(title, 0, candidate_policy.DEFAULT_POLICY, {"seeders": 0})
            self.assertFalse(res["eligible"])
            self.assertFalse(candidate_policy.exclusion_overridable(res["exclusion_reason"]))

    def test_p07_multi_resolution_excluded_but_4k_remastered_allowed(self) -> None:
        @pbt.forall(S_SAFE_WORD, S_YEAR, S_PRIMARY_GROUP, S_SEEDERS, name="multi_res_vs_4k_remastered")
        def check(word: str, year: int, grp: str, seeders: int) -> None:
            multi = f"{word}.{year}.2160p&1080p.BluRay.x265-{grp}"
            r_multi = candidate_policy.analyze(multi, 0, candidate_policy.DEFAULT_POLICY, {"seeders": seeders})
            self.assertFalse(r_multi["eligible"])
            self.assertIn("多个分辨率", str(r_multi["exclusion_reason"]))

            remast = f"{word}.{year}.4K.REMASTERED.1080p.BluRay.x265-{grp}"
            r_rem = candidate_policy.analyze(remast, 0, candidate_policy.DEFAULT_POLICY, {"seeders": seeders})
            self.assertTrue(r_rem["eligible"], f"4K REMASTERED 1080p falsely rejected: {r_rem}")

    def test_p08_promotion_ranking_monotonicity_and_seeder_gate(self) -> None:
        @pbt.forall(pbt.integers(3, 500), pbt.integers(1, 500), name="promo_monotonic")
        def check(seeders: int, site_prio: int) -> None:
            title = "Casablanca.1942.2160p.BluRay.x265-FRDS"
            r_free = candidate_policy.analyze(title, 0, candidate_policy.DEFAULT_POLICY, {"seeders": seeders, "_site_priority": site_prio, "volume_factor": 0.0})
            r_30 = candidate_policy.analyze(title, 0, candidate_policy.DEFAULT_POLICY, {"seeders": seeders, "_site_priority": site_prio, "volume_factor": 0.3})
            r_50 = candidate_policy.analyze(title, 0, candidate_policy.DEFAULT_POLICY, {"seeders": seeders, "_site_priority": site_prio, "volume_factor": 0.5})
            r_full = candidate_policy.analyze(title, 0, candidate_policy.DEFAULT_POLICY, {"seeders": seeders, "_site_priority": site_prio, "volume_factor": 1.0})
            self.assertLess(r_free["ranking"], r_30["ranking"])
            self.assertLess(r_30["ranking"], r_50["ranking"])
            self.assertLess(r_50["ranking"], r_full["ranking"])

        # Low-seeder (<3) free torrent does NOT enjoy promotion boost
        @pbt.forall(pbt.integers(1, 2), name="low_seeder_no_promo_boost")
        def check_low(seeders: int) -> None:
            title = "Casablanca.1942.2160p.BluRay.x265-FRDS"
            r_free = candidate_policy.analyze(title, 0, candidate_policy.DEFAULT_POLICY, {"seeders": seeders, "_site_priority": 10, "volume_factor": 0.0})
            r_full = candidate_policy.analyze(title, 0, candidate_policy.DEFAULT_POLICY, {"seeders": seeders, "_site_priority": 10, "volume_factor": 1.0})
            self.assertEqual(r_free["ranking"], r_full["ranking"])

    def test_p09_exclusion_overridable_safety_boundary(self) -> None:
        blocked = pbt.sampled_from([
            "片名不匹配：资源片名与目标影片不一致",
            "IMDb 编号不匹配：目标 tt0068646，资源为 tt0000001",
            "0 人做种，无法下载",
            "已被站点删除",
            "FURY 组为 x265 编码，疑似冒用组名",
            "分辨率 1080p 不高于现有 1080p",
        ])
        allowed = pbt.sampled_from([
            "包含 REMUX",
            "WEB-DL / WEBDL 不在电影策略范围",
            "制作组未识别",
            "x264 与 ADE 不在允许组合中",
            "包含 DIY",
        ])

        @pbt.forall(blocked, name="non_overridable_reasons")
        def check_blocked(reason: str) -> None:
            self.assertFalse(candidate_policy.exclusion_overridable(reason))

        @pbt.forall(allowed, name="overridable_reasons")
        def check_allowed(reason: str) -> None:
            self.assertTrue(candidate_policy.exclusion_overridable(reason))

    def test_p10_normalized_policy_idempotent_and_bounded(self) -> None:
        @pbt.forall(pbt.integers(-50, 200), pbt.integers(-5, 30), name="normalized_policy_bounds")
        def check(limit: int, tier: int) -> None:
            raw = {
                "candidate_limit": limit,
                "profiles": [{"id": "p", "label": "P", "codecs": ["X265", "x265"], "groups": ["frds", "FRDS"], "tier": tier}],
                "resolution_order": ["1080p", "invalid", "1080p", "2160p"],
            }
            p1 = candidate_policy.normalized_policy(raw)
            p2 = candidate_policy.normalized_policy(p1)
            self.assertEqual(p1, p2)
            self.assertTrue(1 <= p1["candidate_limit"] <= 20)
            self.assertTrue(1 <= p1["profiles"][0]["tier"] <= 9)
            self.assertEqual(p1["resolution_order"], ["1080p", "2160p"])

    def test_p11_redos_nested_and_uneven_rejected(self) -> None:
        bad_rules = pbt.sampled_from(["(a+)+", "(?:A+)+", "(a|aa)+", "([a-z]+)*", "(?:ab|a)+", "a**"])

        @pbt.forall(bad_rules, name="redos_rules_rejected")
        def check(rule: str) -> None:
            with self.assertRaises(ValueError):
                candidate_policy.merge_custom_rules([rule])


class TitleAndReleasePropertyTests(unittest.TestCase):
    """Domain 2: domain/titles & ReleaseClusters historical bugs -> properties."""

    def test_p12_accent_folding_idempotent_and_preserves_words(self) -> None:
        accented = pbt.sampled_from(["Cléo", "À bout de souffle", "Amélie", "Cría cuervos", "L'Avventura", "8½", "Fanny och Alexander"])

        @pbt.forall(accented, name="accent_fold_idempotent")
        def check(s: str) -> None:
            once = fold_accents(s)
            twice = fold_accents(once)
            self.assertEqual(once, twice)
            self.assertNotIn("Cl o", once)

    def test_p13_stopwords_alone_never_match(self) -> None:
        nouns = pbt.sampled_from(["China", "Anatolia", "America", "Mexico", "West", "Hollywood"])

        @pbt.forall(nouns, nouns, name="stopwords_isolation")
        def check(a: str, b: str) -> None:
            if a == b:
                return
            item = {"original_title": f"Once Upon a Time in {a}", "year": 1995, "tmdb_title": None, "tmdb_original_title": None, "chinese_title": None, "tmdb_year": 1995}
            torrent = f"Once.Upon.a.Time.in.{b}.1995.1080p.BluRay.x265-FRDS"
            self.assertFalse(strict_torrent_matches_item(item, torrent))

    def test_p14_year_tolerance_plus_minus_one(self) -> None:
        @pbt.forall(pbt.integers(1930, 2024), pbt.integers(-10, 10), name="year_tolerance")
        def check(target: int, delta: int) -> None:
            cand_year = target + delta
            if not (1900 <= cand_year <= 2099):
                return
            conflict = year_conflict({target}, f"Some.Movie.{cand_year}.1080p.BluRay.x265-FRDS")
            if abs(delta) <= 1:
                self.assertIsNone(conflict)
            else:
                self.assertIsNotNone(conflict)

    def test_p15_collection_precision(self) -> None:
        coll = pbt.sampled_from([
            "The.Godfather.Trilogy.1972-1990.1080p.BluRay",
            "Lord.of.the.Rings.Box.Set.2160p",
            "Complete.Collection.1080p",
            "教父三部曲.2160p.x265",
            "黑泽明电影合集.1080p",
        ])
        single = pbt.sampled_from([
            "Seven.Samurai.1954.Criterion.Collection.1080p.BluRay.x265-FRDS",
            "Parasite.2019.REPACK.2160p.BluRay.x265-ADE",
            "黑泽明作品系列.罗生门.1950.1080p.BluRay.x265-CHD",
        ])

        @pbt.forall(coll, name="collections_detected")
        def check_coll(t: str) -> None:
            self.assertTrue(is_collection_title(t))

        @pbt.forall(single, name="non_collections_allowed")
        def check_single(t: str) -> None:
            self.assertFalse(is_collection_title(t))

    def test_p16_imdb_precedence_and_collection_guard(self) -> None:
        @pbt.forall(pbt.integers(1000000, 9999999), pbt.integers(1000000, 9999999), name="imdb_precedence")
        def check(id1: int, id2: int) -> None:
            item = {"imdb_id": f"tt{id1}", "tmdb_imdb_id": f"tt{id1}", "original_title": "OriginalFilm", "tmdb_original_title": "OriginalFilm", "tmdb_title": "原片", "chinese_title": None, "year": 2000, "tmdb_year": 2000}
            ok, reason = candidate_identity(item, {"imdb_id": f"tt{id1}"}, "Completely.Different.Title.1980.1080p.x265-FRDS", f"tt{id2}")
            if id1 == id2:
                self.assertTrue(ok, f"Matching IMDb should pass: {reason}")
                # But collection with same IMDb MUST still be rejected!
                ok_c, _ = candidate_identity(item, {"imdb_id": f"tt{id1}"}, "Some.Trilogy.1972-1990.1080p", f"tt{id1}")
                self.assertFalse(ok_c)
            else:
                self.assertFalse(ok)
                self.assertIn("IMDb", str(reason))

    def test_p17_numeric_only_alt_title_not_meaningful_and_plural_boundary(self) -> None:
        @pbt.forall(pbt.integers(1900, 2099), name="digits_only_not_meaningful")
        def check_num(y: int) -> None:
            self.assertFalse(meaningful_title(f"シークレット・サンシャイン：{y}"))
            self.assertFalse(meaningful_title(str(y)))

        item = {"original_title": "The Godfather", "year": 1972, "tmdb_title": None, "tmdb_original_title": None, "chinese_title": None, "tmdb_year": 1972}
        self.assertFalse(strict_torrent_matches_item(item, "The.Godfathers.1972.1080p.BluRay.x265-FRDS"))
        self.assertTrue(strict_torrent_matches_item(item, "The.Godfather.1972.1080p.BluRay.x265-FRDS"))

    def test_p18_series_detection_and_media_kind(self) -> None:
        series_tags = pbt.sampled_from(["S01", "S01E02", "S01-S05", "Season.2", "第二季", "全10集", "E01-E12"])

        @pbt.forall(S_SAFE_WORD, S_YEAR, series_tags, name="series_markers_detected")
        def check(word: str, year: int, tag: str) -> None:
            self.assertTrue(looks_like_series(f"{word}.{year}.{tag}.1080p.WEB-DL"))
            self.assertEqual(media_kind("电视剧"), "tv")
            self.assertEqual(media_kind("电影"), "movie")

    def test_p19_release_clusters_within_one_percent(self) -> None:
        @pbt.forall(pbt.integers(1_000_000_000, 50_000_000_000), pbt.floats(-0.009, 0.009), S_PRIMARY_GROUP, S_RES, name="release_cluster_folding")
        def check(base_size: int, rel_diff: float, grp: str, res: str) -> None:
            clusters = ReleaseClusters()
            s2 = max(1, int(base_size * (1.0 + rel_diff)))
            k1 = clusters.key("Title.A.1990", base_size, grp, res)
            k2 = clusters.key("完全不同的标题.1990", s2, grp, res)
            self.assertEqual(k1, k2)

            far = int(base_size * 1.05)
            k3 = clusters.key("Title.C.1990", far, grp, res)
            self.assertNotEqual(k1, k3)

    def test_p20_identity_key_normalization_idempotent(self) -> None:
        @pbt.forall(S_SAFE_WORD, S_YEAR, name="identity_key_idempotent")
        def check(word: str, year: int) -> None:
            k1 = normalized_title_key(f"  {word}!! - {year}  ")
            k2 = normalized_title_key(k1)
            self.assertEqual(k1, k2)
            keys = item_identity_keys({"original_title": word, "year": year, "imdb_id": "TT0068646", "tmdb_id": 238})
            self.assertIn(("imdb", "tt0068646"), keys)
            self.assertIn(("tmdb", "238"), keys)


class FilmStateMachinePropertyTests(unittest.TestCase):
    """Domain 3: services/films status priority & conservation invariants."""

    def test_p21_resolve_totality_priority_and_suppression(self) -> None:
        lib_states = pbt.sampled_from(["in_library", "missing", "unknown"])
        tiers = pbt.sampled_from([None, 480, 720, 1080, 2160])

        @pbt.forall(
            lib_states, pbt.booleans(), pbt.booleans(), pbt.booleans(), pbt.booleans(),
            pbt.booleans(), pbt.booleans(), pbt.booleans(), pbt.booleans(), tiers,
            trials=250, name="film_status_state_machine",
        )
        def check(
            lib_state: str, has_tmdb: bool, submitted: bool, external: bool, selected: bool,
            active_search: bool, has_eligible: bool, searched: bool, submit_failed: bool, tier: int | None,
        ) -> None:
            item = {
                "id": 1, "tmdb_id": 12345 if has_tmdb else None,
                "library_state": lib_state, "library_tier": tier, "library_copies": 2 if tier == 1080 else 1,
            }
            sig = films_svc._Signals()
            if submitted:
                sig.submitted[1] = [{"id": 10, "success": 1}]
            if external:
                sig.external.add(1)
            if selected:
                sig.selected[1] = ["c1"]
                sig.contexts.add("c1")
            if active_search:
                sig.active_search.add(1)
            if has_eligible:
                sig.eligible[1] = ["c2"]
                sig.contexts.add("c2")
            if searched:
                sig.searched.add(1)
            if submit_failed:
                sig.last_submit_failed.add(1)

            status, issues, _transfer = films_svc._resolve(item, sig)
            self.assertIn(status, films_svc.FILM_STATUSES)
            for issue in issues:
                self.assertIn(issue, films_svc.FILM_ISSUE_LABELS)

            # Exact documented priority order:
            if lib_state == "in_library":
                self.assertEqual(status, "in_library")
                self.assertNotIn("submit_failed", issues)
                self.assertNotIn("no_eligible", issues)
                self.assertNotIn("context_expired", issues)
            elif submitted or external:
                self.assertEqual(status, "downloading")
            elif selected:
                self.assertEqual(status, "selected")
            elif active_search:
                self.assertEqual(status, "searching")
            elif has_eligible:
                self.assertEqual(status, "candidates")
            elif not has_tmdb:
                self.assertEqual(status, "unrecognized")
            elif lib_state == "unknown":
                self.assertEqual(status, "unchecked")
            else:
                self.assertEqual(status, "missing")

    def test_p22_healthy_torrent_always_dominates_stalled(self) -> None:
        now = int(time.time())
        stalled_t = {"hashString": "a" * 40, "name": "Film.2000.x265-FRDS", "status": 4, "percentDone": 0.1, "addedDate": now - 200_000, "activityDate": now - 200_000, "rateDownload": 0, "peersSendingToUs": 0}
        healthy_t = {"hashString": "b" * 40, "name": "Film.2000.x265-ADE", "status": 4, "percentDone": 0.5, "addedDate": now - 100, "activityDate": now - 5, "rateDownload": 1_000_000, "peersSendingToUs": 5}

        # Regardless of registration order (stalled first vs healthy first), healthy dominates
        for order in ([stalled_t, healthy_t], [healthy_t, stalled_t]):
            sig = films_svc._Signals()
            for t in order:
                films_svc._note_active(sig, 1, t)
            self.assertIn(1, sig.healthy)
            self.assertNotIn(1, sig.stalled_long)
            self.assertIn(1, sig.downloading_active)

    def test_p23_status_counts_conservation(self) -> None:
        status_gen = pbt.sampled_from(films_svc.FILM_STATUSES)
        tier_gen = pbt.sampled_from([None, 2160, 1080, 720, 480])
        watch_gen = pbt.sampled_from([None, True, False])
        film_gen = pbt.tuples(status_gen, tier_gen, watch_gen).map(
            lambda t: {"status": t[0], "issues": [], "library_tier": t[1], "watched": t[2]}
        )

        @pbt.forall(pbt.lists(film_gen, 0, 30), name="status_counts_conservation")
        def check(film_list: list[dict]) -> None:
            c = films_svc.status_counts(film_list)
            self.assertEqual(c["all"], len(film_list))
            self.assertEqual(sum(c[s] for s in films_svc.FILM_STATUSES), len(film_list))
            tier_sum = sum(c[f"tier:{t}"] for t in films_svc.QUALITY_TIERS) + c["tier:unknown"]
            self.assertEqual(tier_sum, c["in_library"])


class SitesAndParsingPropertyTests(unittest.TestCase):
    """Domain 4: sites/nexusphp, promotion expiry, size/date parsers."""

    def test_p24_size_parser_monotonic_across_units(self) -> None:
        @pbt.forall(pbt.integers(1, 500), name="size_unit_scaling")
        def check(n: int) -> None:
            b = nexusphp._size(f"{n} B")
            kb = nexusphp._size(f"{n} KB")
            mb = nexusphp._size(f"{n} MB")
            gb = nexusphp._size(f"{n} GB")
            tb = nexusphp._size(f"{n} TB")
            self.assertEqual(b, n)
            self.assertEqual(kb, n * 1024)
            self.assertEqual(mb, n * 1024**2)
            self.assertEqual(gb, n * 1024**3)
            self.assertEqual(tb, n * 1024**4)
            self.assertEqual(nexusphp._size(f"{n} GiB"), gb)

    def test_p25_interruption_detection_soundness(self) -> None:
        cases = [
            ("/login.php", "<html></html>", CookieExpired),
            ("/2fa.php", "<html></html>", TwoFactorRequired),
            ("/maintenance.php", "<html></html>", SiteMaintenance),
            ("/torrents.php", "<title>Just a moment...</title>", CloudflareChallenge),
            ("/torrents.php", "<div>人机验证未通过</div>", SearchCaptcha),
            ("/torrents.php", "<form action='takelogin.php'><input type='password'></form>", CookieExpired),
        ]
        for path, html, exc_cls in cases:
            with self.assertRaises(exc_cls):
                nexusphp.detect_interruption(path, html)

    def test_p26_deleted_markers_never_flag_permission_denied(self) -> None:
        deleted = pbt.sampled_from([
            (404, ""), (410, ""),
            (200, "没有此 ID 的种子"), (200, "种子不存在"), (200, "种子已被删除"), (200, "No torrent with ID 123"),
        ])

        @pbt.forall(deleted, name="deleted_detected")
        def check(pair: tuple[int, str]) -> None:
            self.assertTrue(nexusphp.torrent_deleted(pair[0], pair[1]))

        self.assertFalse(nexusphp.torrent_deleted(200, "你没有该权限查看此种子"))

    def test_p27_publish_date_total_and_safe(self) -> None:
        @pbt.forall(pbt.text("abcdefghijklmnopqrstuvwxyz0123456789:-/ ,+年月日", 0, 40), name="publish_date_total")
        def check(raw: str) -> None:
            out = publish_date(raw)
            if out is not None:
                self.assertRegex(out, r"^\d{4}-\d{2}-\d{2}$")

    def test_p28_promotion_expired_boundary(self) -> None:
        tz8 = timezone(timedelta(hours=8))
        now8 = datetime.now(tz8)
        past = (now8 - timedelta(minutes=5)).strftime("%Y-%m-%d %H:%M:%S")
        future = (now8 + timedelta(hours=2)).strftime("%Y-%m-%d %H:%M:%S")
        self.assertTrue(promotion_expired(past))
        self.assertFalse(promotion_expired(future))
        self.assertFalse(promotion_expired("unparseable-text"))

    def test_p29_signed_download_extraction_exact_id(self) -> None:
        @pbt.forall(pbt.integers(100, 99999), pbt.integers(100, 99999), S_SAFE_WORD, S_SAFE_WORD, name="signed_download_id")
        def check(tid: int, other: int, tval: str, sval: str) -> None:
            html = f'<a href="download.php?id={other}&amp;t={tval}&amp;sign={sval}">dl</a>'
            got = nexusphp.fresh_signed_download(html, str(tid), "https://site.example/")
            if tid == other:
                self.assertEqual(got, f"https://site.example/download.php?id={tid}&t={tval}&sign={sval}")
            else:
                self.assertIsNone(got)

    def test_p30_all_real_fixtures_dedup_and_deterministic(self) -> None:
        fixtures_dir = ROOT / "tests" / "fixtures" / "sites"
        for html_file in sorted(fixtures_dir.glob("*.html")):
            base = f"https://{html_file.stem}/"
            html = html_file.read_text(encoding="utf-8", errors="ignore")
            prof = profile_for(base)
            now = datetime(2026, 10, 1, 12, 0, 0)
            r1 = nexusphp.parse_page(html, prof, base, now=now)
            r2 = nexusphp.parse_page(html, prof, base, now=now)
            self.assertEqual(r1, r2)
            urls = [t.download_url for t in r1]
            self.assertEqual(len(urls), len(set(urls)), f"Duplicate download_url in {html_file.name}")


class SecurityAndOutboundPropertyTests(unittest.TestCase):
    """Domain 6: security redaction, SSRF, safe_detail_url, signed_media_url."""

    def test_p31_secret_redaction_never_leaks_credentials(self) -> None:
        param_names = pbt.sampled_from(["passkey", "api_key", "apikey", "token", "access_token", "secret", "password"])

        @pbt.forall(param_names, S_SECRET, name="secret_redaction")
        def check(param: str, secret: str) -> None:
            samples = [
                f"https://tracker.example/download.php?id=1&{param}={secret}",
                f"https://tracker.example/download.php?id=1&key={secret}",
                f"https://user:{secret}@tracker.example/path",
                f"Authorization: Bearer {secret}",
                f"Cookie: uid=1; pass={secret}",
                f"https://mp.example/cookiecloud/get/{secret}",
                f'{{"{param}": "{secret}"}}',
            ]
            for s in samples:
                redacted = security.sanitize_sensitive_text(s)
                self.assertNotIn(secret, redacted, f"Secret leaked in {s!r} -> {redacted!r}")

    def test_p32_safe_detail_url_blocks_schemes_and_strips_secrets(self) -> None:
        bad_schemes = pbt.sampled_from(["javascript:alert(1)", "data:text/html,hi", "file:///etc/passwd", "ftp://a.example/x"])

        @pbt.forall(bad_schemes, name="safe_detail_url_bad_scheme")
        def check_bad(url: str) -> None:
            self.assertIsNone(outbound.safe_detail_url(url))

        @pbt.forall(S_SECRET, pbt.integers(1, 99999), name="safe_detail_url_strips_passkey")
        def check_strip(secret: str, tid: int) -> None:
            url = f"https://site.example/details.php?id={tid}&passkey={secret}&hit=1"
            clean = outbound.safe_detail_url(url)
            self.assertIsNotNone(clean)
            self.assertNotIn(secret, clean or "")
            self.assertIn(f"id={tid}", clean or "")

    def test_p33_ssrf_blocks_private_ips_allows_clash_fake_ip(self) -> None:
        private_ips = pbt.sampled_from([
            "http://127.0.0.1/x", "http://10.0.0.1/x", "http://192.168.1.1/x",
            "http://172.16.0.5/x", "http://169.254.169.254/latest", "http://[::1]/x",
        ])

        @pbt.forall(private_ips, name="ssrf_private_blocked")
        def check_priv(url: str) -> None:
            with self.assertRaises(ValueError):
                outbound.validate_outbound_url(url, allow_private=False)

        # Clash fake-ip 198.18.0.0/15 is allowed
        self.assertEqual(outbound.validate_outbound_url("https://198.18.0.12/test", allow_private=False), "https://198.18.0.12/test")

    def test_p34_signed_media_url_verify_and_tamper_reject(self) -> None:
        with patch.dict(os.environ, {"AUTOLIST_ACCESS_TOKEN": "a-very-strong-test-token-with-32-chars-012345"}):
            @pbt.forall(pbt.integers(1, 9999), name="signed_media_tamper")
            def check(item_id: int) -> None:
                path = f"/api/playlist-items/{item_id}/tmdb-poster"
                signed = security.signed_media_url(path, now=1_700_000_000)
                m = re.search(r"expires=(\d+)&signature=([0-9a-f]+)", signed)
                self.assertIsNotNone(m)
                exp, sig = m.group(1), m.group(2)
                self.assertTrue(security.media_signature_matches(path, exp, sig, now=1_700_000_010))
                # Tampered path rejected
                self.assertFalse(security.media_signature_matches(f"/api/playlist-items/{item_id + 1}/tmdb-poster", exp, sig, now=1_700_000_010))
                # Expired rejected
                self.assertFalse(security.media_signature_matches(path, exp, sig, now=1_700_001_000))
                # Tampered signature rejected
                flipped = ("0" if sig[0] != "0" else "1") + sig[1:]
                self.assertFalse(security.media_signature_matches(path, exp, flipped, now=1_700_000_010))

    def test_p35_token_matches_reflexive_and_rejects_empty(self) -> None:
        @pbt.forall(S_SECRET, S_SECRET, name="token_compare")
        def check(a: str, b: str) -> None:
            self.assertTrue(security.token_matches(a, a))
            self.assertEqual(security.token_matches(a, b), a == b)
            self.assertFalse(security.token_matches("", a))
            self.assertFalse(security.token_matches(a, ""))

    def test_p36_raster_image_magic_rejects_svg_html(self) -> None:
        self.assertEqual(raster_image_media_type(b"\x89PNG\r\n\x1a\nxxxx"), "image/png")
        self.assertEqual(raster_image_media_type(b"\xff\xd8\xffxxxx"), "image/jpeg")
        self.assertIsNone(raster_image_media_type(b"<svg xmlns='http://www.w3.org/2000/svg'></svg>"))
        self.assertIsNone(raster_image_media_type(b"<html><body>hi</body></html>"))

    def test_p37_secret_free_strips_urls_and_sensitive_keys(self) -> None:
        @pbt.forall(S_SECRET, name="secret_free_dict")
        def check(secret: str) -> None:
            cleaned = secret_free({
                "title": "Movie",
                "cookie": secret,
                "passkey": secret,
                "enclosure": f"https://site.example/dl?passkey={secret}",
                "note": f"see https://site.example/x?token={secret}",
            })
            dumped = json.dumps(cleaned)
            self.assertNotIn(secret, dumped)
            self.assertEqual(cleaned["title"], "Movie")


class DatabaseContextAndWorkflowPropertyTests(IsolatedAppTestCase):
    """Domains 5 & 7: DB migrations, contexts AES-GCM, overview dedup, backups, stagnant cleanup."""

    def test_p38_migrations_monotonic_and_initialize_idempotent(self) -> None:
        ids = [m.version for m in migrations.MIGRATIONS]
        self.assertEqual(ids, sorted(ids))
        self.assertEqual(len(ids), len(set(ids)))
        self.assertEqual(migrations.SCHEMA_VERSION, max(ids))
        # Calling initialize multiple times is idempotent
        database.initialize()
        database.initialize()
        with database.connect() as conn:
            ver = int(conn.execute("PRAGMA user_version").fetchone()[0])
            fk = int(conn.execute("PRAGMA foreign_keys").fetchone()[0])
        self.assertEqual(ver, migrations.SCHEMA_VERSION)
        self.assertEqual(fk, 1)

    def test_p39_downgrade_version_raises(self) -> None:
        with database.connect() as conn:
            conn.execute(f"PRAGMA user_version={migrations.SCHEMA_VERSION + 1}")
        with self.assertRaises(RuntimeError):
            database.initialize()
        with database.connect() as conn:
            conn.execute(f"PRAGMA user_version={migrations.SCHEMA_VERSION}")

    def test_p40_candidate_context_aes_gcm_roundtrip_strip_cookie_and_tamper(self) -> None:
        @pbt.forall(S_SECRET, S_SAFE_WORD, trials=20, name="context_aes_gcm")
        def check(secret: str, title: str) -> None:
            cid = f"ctx-{title}-{secret[:6]}"
            raw_candidates[cid] = {
                "title": title,
                "torrent": {"enclosure": f"https://site.example/dl?passkey={secret}", "site_cookie": f"c={secret}"},
            }
            got = raw_candidates[cid]
            self.assertEqual(got["title"], title)
            self.assertNotIn("site_cookie", got["torrent"])
            # Flip 1 byte in stored ciphertext -> must fail verification and raise KeyError
            with database.connect() as conn:
                payload = bytearray(conn.execute("SELECT payload FROM candidate_contexts WHERE candidate_id=?", (cid,)).fetchone()["payload"])
                payload[-1] ^= 0x01
                conn.execute("UPDATE candidate_contexts SET payload=? WHERE candidate_id=?", (bytes(payload), cid))
            with self.assertRaises(KeyError):
                _ = raw_candidates[cid]
            del raw_candidates[cid]

    def test_p41_library_overview_deduplicates_across_playlists(self) -> None:
        now = datetime.now(timezone.utc).isoformat()
        with database.connect() as conn:
            conn.execute("INSERT INTO playlists(id, name, position, created_at) VALUES (1, 'P1', 1, ?)", (now,))
            conn.execute("INSERT INTO playlists(id, name, position, created_at) VALUES (2, 'P2', 2, ?)", (now,))
            # Same TMDB movie in both playlists
            for pid in (1, 2):
                conn.execute(
                    """INSERT INTO playlist_items(playlist_id, rank_no, original_title, tmdb_id, library_state, library_tier, library_size, library_copies, library_checked_at)
                       VALUES (?, 1, 'Shared Movie', 999, 'in_library', 1080, 10000, 2, ?)""",
                    (pid, now),
                )
            ov = library_overview(conn, None)
        self.assertEqual(ov["in_library"], 1)
        self.assertEqual(ov["duplicates"], 1)
        self.assertEqual(ov["total_size"], 10000)
        self.assertEqual(sum(ov["tiers"].values()), ov["in_library"])

    def test_p42_replaced_stalled_torrents_safety_invariant(self) -> None:
        """NEVER delete healthy torrents, NEVER delete files when release name matches."""
        now = int(time.time())
        with database.connect() as conn:
            conn.execute("INSERT INTO playlists(id, name, position, created_at) VALUES (1, 'P1', 1, '2026-01-01T00:00:00+00:00')")
            conn.execute(
                "INSERT INTO playlist_items(id, playlist_id, rank_no, original_title, tmdb_id, library_state) VALUES (1, 1, 1, 'Casablanca', 289, 'missing')"
            )
            conn.execute(
                "INSERT INTO download_history(playlist_item_id, title, torrent_name, submission_hash, success, created_at) VALUES (1, 'Casablanca', 'Casablanca.1942.1080p-FRDS', ?, 1, '2026-01-01T00:00:00+00:00')",
                ("1" * 40,),
            )
            conn.execute(
                "INSERT INTO download_history(playlist_item_id, title, torrent_name, submission_hash, success, created_at) VALUES (1, 'Casablanca', 'Casablanca.1942.1080p-FRDS', ?, 1, '2026-01-02T00:00:00+00:00')",
                ("2" * 40,),
            )
            conn.execute(
                "INSERT INTO download_history(playlist_item_id, title, torrent_name, submission_hash, success, created_at) VALUES (1, 'Casablanca', 'Casablanca.1942.2160p-ADE', ?, 1, '2026-01-02T00:00:00+00:00')",
                ("3" * 40,),
            )
            item = dict(conn.execute("SELECT * FROM playlist_items WHERE id=1").fetchone())

        live = [
            # Old stalled with SAME release name as healthy -> keep_data MUST be True
            {"hashString": "1" * 40, "name": "Casablanca.1942.1080p-FRDS", "status": 4, "percentDone": 0.1, "addedDate": now - 200_000, "activityDate": now - 200_000, "rateDownload": 0, "peersSendingToUs": 0},
            # Newer healthy with same name
            {"hashString": "2" * 40, "name": "Casablanca.1942.1080p-FRDS", "status": 4, "percentDone": 0.5, "addedDate": now - 100, "activityDate": now - 10, "rateDownload": 1_000_000, "peersSendingToUs": 5},
            # Old stalled with DIFFERENT release name -> keep_data MUST be False
            {"hashString": "3" * 40, "name": "Casablanca.1942.2160p-ADE", "status": 4, "percentDone": 0.1, "addedDate": now - 200_000, "activityDate": now - 200_000, "rateDownload": 0, "peersSendingToUs": 0},
        ]
        replaced = asyncio.run(films_svc.replaced_stalled_torrents([item], live=live))
        by_hash = {r["hash"]: r for r in replaced}
        self.assertNotIn("2" * 40, by_hash)  # Healthy NEVER deleted
        self.assertTrue(by_hash["1" * 40]["keep_data"])  # Same name -> keep files
        self.assertFalse(by_hash["3" * 40]["keep_data"])  # Different name -> delete files

    def test_p43_backup_listing_excludes_wal_shm_and_rejects_corrupt(self) -> None:
        from app.config import settings

        name = backups.create_backup()
        bdir = Path(settings.data_dir) / "backups"
        (bdir / f"{name}-wal").write_bytes(b"wal")
        (bdir / f"{name}-shm").write_bytes(b"shm")
        listed = [b["name"] for b in backups.list_backups()]
        self.assertIn(name, listed)
        self.assertFalse(any(n.endswith(("-wal", "-shm")) for n in listed))
        # Corrupt backup rejected on restore
        corrupt = bdir / "autolist-20260101-000000.db"
        corrupt.write_bytes(b"not a sqlite file")
        with self.assertRaises(backups.BackupError):
            backups.restore_backup(corrupt.name)

    def test_p44_auto_pause_threshold_and_manual_disable_guard(self) -> None:
        now = datetime.now(timezone.utc)
        with database.connect() as conn:
            conn.execute("INSERT INTO playlists(id, name, position, created_at) VALUES (1, 'P1', 1, ?)", (now.isoformat(),))
            conn.execute("INSERT INTO playlist_items(id, playlist_id, rank_no, original_title) VALUES (1, 1, 1, 'Film')")
            conn.execute("INSERT INTO search_tasks(id, playlist_id, range_start, range_end, status, total, created_at, updated_at) VALUES (1, 1, 1, 1, 'completed', 1, ?, ?)", (now.isoformat(), now.isoformat()))
            conn.execute("INSERT INTO pt_sites(id, name, adapter, enabled, search_enabled, created_at) VALUES (1, 'S1', 'nexusphp', 1, 1, ?)", (now.isoformat(),))
            # 4 failures -> NOT paused
            for i in range(4):
                conn.execute(
                    "INSERT INTO search_attempts(task_id, playlist_item_id, site_id, site_name, status, created_at, finished_at) VALUES (1, 1, 1, 'S1', 'failed', ?, ?)",
                    (now.isoformat(), now.isoformat()),
                )
            self.assertFalse(site_pause.maybe_auto_pause(conn, 1, "S1"))
            # 5th failure -> paused
            conn.execute(
                "INSERT INTO search_attempts(task_id, playlist_item_id, site_id, site_name, status, created_at, finished_at) VALUES (1, 1, 1, 'S1', 'failed', ?, ?)",
                (now.isoformat(), now.isoformat()),
            )
            self.assertTrue(site_pause.maybe_auto_pause(conn, 1, "S1"))
            # Resume works for auto-paused site
            self.assertTrue(site_pause.resume_after_check(conn, 1, "S1"))
            # Manually disabled site is NEVER auto-resumed
            conn.execute("UPDATE pt_sites SET search_enabled=0, auto_paused_at=NULL WHERE id=1")
            self.assertFalse(site_pause.resume_after_check(conn, 1, "S1"))

    def test_p45_candidate_view_hides_out_of_order_res_and_caps_fallback(self) -> None:
        now = datetime.now(timezone.utc).isoformat()
        rows = [
            {"id": "c1", "playlist_item_id": 1, "rank_no": 1, "title": "M.2160p.x265-FRDS", "site_name": "S1", "size": 20_000_000_000, "seeders": 50, "resolution": "2160p", "codec": "x265", "group_name": "FRDS", "ranking": 10, "recommendation": "preferred", "eligibility": "eligible", "in_selection": 0, "metadata_json": "{}", "created_at": now},
            {"id": "c2", "playlist_item_id": 1, "rank_no": 1, "title": "M.720p.x265-FRDS", "site_name": "S1", "size": 5_000_000_000, "seeders": 80, "resolution": "720p", "codec": "x265", "group_name": "FRDS", "ranking": 20, "recommendation": "preferred", "eligibility": "eligible", "in_selection": 0, "metadata_json": "{}", "created_at": now},
            {"id": "c3", "playlist_item_id": 1, "rank_no": 1, "title": "M.1080p.x264-CMCT", "site_name": "S1", "size": 10_000_000_000, "seeders": 20, "resolution": "1080p", "codec": "x264", "group_name": "CMCT", "ranking": 30, "recommendation": "fallback", "eligibility": "eligible", "in_selection": 0, "metadata_json": "{}", "created_at": now},
            {"id": "c4", "playlist_item_id": 1, "rank_no": 1, "title": "M.1080p.x264-CMCT-v2", "site_name": "S1", "size": 12_000_000_000, "seeders": 90, "resolution": "1080p", "codec": "x264", "group_name": "CMCT", "ranking": 40, "recommendation": "fallback", "eligibility": "eligible", "in_selection": 0, "metadata_json": "{}", "created_at": now},
        ]
        view = candidate_view(rows, [{"name": "S1", "priority": 10, "icon_url": ""}])
        ids = [c["id"] for c in view["candidates"]]
        self.assertIn("c1", ids)
        self.assertNotIn("c2", ids)  # 720p hidden when 2160p exists
        fallbacks = [c for c in view["candidates"] if c["recommendation"] == "fallback"]
        self.assertEqual(len(fallbacks), 1)
        self.assertEqual(fallbacks[0]["id"], "c4")  # Highest seeder fallback kept

    def test_p46_gzip_compressible_content_type_gate(self) -> None:
        from starlette.datastructures import MutableHeaders
        from app.main import _compressible

        text_types = pbt.sampled_from(["text/html; charset=utf-8", "application/json", "application/javascript", "image/svg+xml", "text/css"])
        binary_types = pbt.sampled_from(["image/jpeg", "image/png", "image/webp", "application/octet-stream", "text/event-stream"])

        @pbt.forall(text_types, name="compressible_text")
        def check_text(ct: str) -> None:
            self.assertTrue(_compressible(MutableHeaders({"content-type": ct})))
            self.assertFalse(_compressible(MutableHeaders({"content-type": ct, "content-encoding": "gzip"})))

        @pbt.forall(binary_types, name="incompressible_binary")
        def check_bin(ct: str) -> None:
            self.assertFalse(_compressible(MutableHeaders({"content-type": ct})))

    def test_p47_completion_part_state_precedence(self) -> None:
        from app.services.completion import part_state

        @pbt.forall(pbt.integers(1, 500), pbt.booleans(), pbt.booleans(), pbt.booleans(), pbt.booleans(), name="completion_part_state")
        def check(tid: int, in_idx: bool, owned: bool, is_ignored: bool, future: bool) -> None:
            idx = {tid: owned} if in_idx else {}
            ign = {tid} if is_ignored else set()
            rdate = "2099-01-01" if future else "2000-01-01"
            st = part_state(tid, rdate, idx, ign)
            if in_idx:
                self.assertEqual(st, "owned" if owned else "listed")
            elif is_ignored:
                self.assertEqual(st, "ignored")
            elif future:
                self.assertEqual(st, "unreleased")
            else:
                self.assertEqual(st, "missing")

    def test_p48_downloads_skip_labels_and_tracker_warning_vs_error(self) -> None:
        from app.services import downloads as dl

        @pbt.forall(S_SAFE_WORD, name="download_site_label")
        def check_site(site: str) -> None:
            self.assertIsNone(dl._site(["MOVIEPILOT", "已整理", ""]))
            self.assertEqual(dl._site(["MOVIEPILOT", "已整理", site]), site)

        # Finished seeding torrent with tracker HTTP 522 error is NOT classified as 'error'
        seeding_tracker_err = {
            "hashString": "a" * 40, "status": 6, "percentDone": 1.0,
            "error": 2, "errorString": "Tracker returned HTTP 522",
        }
        info = dl.torrent_state(seeding_tracker_err)
        self.assertEqual(info["state"], "seeding")
        self.assertTrue(info.get("tracker_error"))

        # Local disk error (error=3) IS classified as 'error'
        local_err = {"hashString": "b" * 40, "status": 0, "percentDone": 0.5, "error": 3, "errorString": "No space left"}
        self.assertEqual(dl.torrent_state(local_err)["state"], "error")

    def test_p49_reidentify_and_clear_candidates_preserve_invariants(self) -> None:
        now = datetime.now(timezone.utc).isoformat()
        with database.connect() as conn:
            conn.execute("INSERT INTO playlists(id, name, position, created_at) VALUES (1, 'P', 1, ?)", (now,))
            conn.execute("INSERT INTO playlist_items(id, playlist_id, rank_no, original_title, tmdb_id, library_state, wait_streak, next_search_at) VALUES (1, 1, 1, 'Old', 100, 'in_library', 3, ?)", (now,))
            conn.execute("INSERT INTO search_tasks(id, playlist_id, range_start, range_end, status, total, created_at, updated_at) VALUES (1, 1, 1, 1, 'completed', 1, ?, ?)", (now, now))
            conn.execute("INSERT INTO candidates(id, task_id, playlist_item_id, candidate_index, title, ranking, metadata_json, created_at) VALUES ('c-sel', 1, 1, 0, 'T1', 1, '{}', ?)", (now,))
            conn.execute("INSERT INTO candidates(id, task_id, playlist_item_id, candidate_index, title, ranking, metadata_json, created_at) VALUES ('c-unsel', 1, 1, 1, 'T2', 2, '{}', ?)", (now,))
            conn.execute("INSERT INTO selection_items(candidate_id, selected_at) VALUES ('c-sel', ?)", (now,))
        # clear_candidates preserves selected, deletes unselected, resets wait_streak
        cleared = films_svc.clear_candidates(1)
        self.assertEqual(cleared, 1)
        with database.connect() as conn:
            remaining = [r["id"] for r in conn.execute("SELECT id FROM candidates WHERE playlist_item_id=1").fetchall()]
            row = conn.execute("SELECT wait_streak, next_search_at FROM playlist_items WHERE id=1").fetchone()
        self.assertEqual(remaining, ["c-sel"])
        self.assertEqual(row["wait_streak"], 0)
        self.assertIsNone(row["next_search_at"])
        # reidentify_item to a NEW tmdb_id purges ALL candidates including selected & resets library_state
        films_svc.reidentify_item(1, {"id": 200, "title": "New", "original_title": "New", "release_date": "2020-01-01"})
        with database.connect() as conn:
            remaining2 = conn.execute("SELECT COUNT(*) FROM candidates WHERE playlist_item_id=1").fetchone()[0]
            item = conn.execute("SELECT tmdb_id, library_state FROM playlist_items WHERE id=1").fetchone()
        self.assertEqual(remaining2, 0)
        self.assertEqual(item["tmdb_id"], 200)
        self.assertEqual(item["library_state"], "unknown")

    def test_p50_history_tmdb_id_v1_and_v2_formats(self) -> None:
        from app.services.downloads import _history_tmdb_id

        @pbt.forall(pbt.integers(1, 999999), name="history_tmdb_id")
        def check(tid: int) -> None:
            self.assertEqual(_history_tmdb_id({"tmdbid": tid}), tid)
            self.assertEqual(_history_tmdb_id({"media_source": "themoviedb", "media_id": str(tid)}), tid)
            self.assertIsNone(_history_tmdb_id({"media_source": "douban", "media_id": str(tid)}))


if __name__ == "__main__":
    unittest.main()

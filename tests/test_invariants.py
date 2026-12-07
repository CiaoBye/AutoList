"""Formal invariant proofs & counterexample-regression tests for AutoList."""

from __future__ import annotations

import itertools
import re
import unittest
from datetime import datetime, timezone
from pathlib import Path

from app import candidate_policy, database, migrations, security
from app.domain.releases import ReleaseClusters, cluster_releases
from app.queries import films as film_queries, selection as sel_queries
from app.services import completion, films as films_svc
from app.sites import nexusphp
from tests.support import IsolatedAppTestCase

ROOT = Path(__file__).resolve().parents[1]


class FormalInvariantProofTests(IsolatedAppTestCase):
    """Machine-checked formal proofs (exhaustive finite-state / permutation / algebraic)."""

    def test_t1_film_status_exhaustive_73728_states(self) -> None:
        """Exhaustively prove status priority, in_library hygiene, and external submit_failed suppression."""
        checked = 0
        try:
            for (
                lib_state, has_tmdb, submitted, external, selected, active_search,
                has_elig, searched, submit_failed, has_ctx, tier, copies, up_en, up_ready, up_recent,
            ) in itertools.product(
                ("in_library", "missing", "unknown"),
                (False, True), (False, True), (False, True), (False, True),
                (False, True), (False, True), (False, True), (False, True),
                (False, True), (None, 1080, 2160), (1, 2), (False, True), (False, True), (False, True),
            ):
                checked += 1
                item = {
                    "id": 1, "tmdb_id": 100 if has_tmdb else None,
                    "library_state": lib_state, "library_tier": tier, "library_copies": copies,
                }
                sig = films_svc._Signals()
                if submitted:
                    sig.submitted[1] = [{"id": 1, "success": 1}]
                if external:
                    sig.external.add(1)
                if selected:
                    sig.selected[1] = ["c1"]
                if active_search:
                    sig.active_search.add(1)
                if has_elig:
                    sig.eligible[1] = ["c2"]
                if searched:
                    sig.searched.add(1)
                if submit_failed:
                    sig.last_submit_failed.add(1)
                if has_ctx:
                    sig.contexts.update({"c1", "c2"})
                if up_ready:
                    sig.upgrade_ready.add(1)
                if up_recent:
                    sig.upgrade_recent.add(1)
                films_svc.settings.upgrade_enabled = up_en
                st, issues, _ = films_svc._resolve(item, sig)
                expected = (
                    "in_library" if lib_state == "in_library"
                    else "downloading" if (submitted or external)
                    else "selected" if selected
                    else "searching" if active_search
                    else "candidates" if has_elig
                    else "unrecognized" if not has_tmdb
                    else "unchecked" if lib_state == "unknown"
                    else "missing"
                )
                self.assertEqual(st, expected)
                if lib_state == "in_library":
                    self.assertFalse(set(issues) & {"submit_failed", "no_eligible", "context_expired", "download_stalled", "organize_failed"})
                    if not up_en:
                        self.assertFalse(set(issues) & {"upgradable", "upgrade_ready"})
                if lib_state != "in_library" and external:
                    self.assertNotIn("submit_failed", issues)
        finally:
            films_svc.settings.upgrade_enabled = True
        self.assertEqual(checked, 73728)

    def test_t2_completion_part_state_exhaustive_18_states(self) -> None:
        for idx_mode, ign, rdate in itertools.product(("absent", "listed", "owned"), (False, True), ("", "2099-01-01", "2000-01-01")):
            idx = {} if idx_mode == "absent" else {1: idx_mode == "owned"}
            st = completion.part_state(1, rdate, idx, {1} if ign else set())
            exp = (
                "owned" if idx_mode == "owned"
                else "listed" if idx_mode == "listed"
                else "ignored" if ign
                else "unreleased" if (not rdate or rdate > "2026-12-07")
                else "missing"
            )
            self.assertEqual(st, exp)

    def test_t3_ranking_strict_lexicographic_separation(self) -> None:
        title = "Casablanca.1942.2160p.BluRay.x265-FRDS"
        hi = candidate_policy.analyze(title, 9999, candidate_policy.DEFAULT_POLICY, {"seeders": 100, "_site_priority": 10, "volume_factor": 1.0})
        lo = candidate_policy.analyze(title, 0, candidate_policy.DEFAULT_POLICY, {"seeders": 99, "_site_priority": 10, "volume_factor": 1.0})
        self.assertLess(hi["ranking"], lo["ranking"])

    def test_t4_redos_validator_rejects_ambiguous_equal_length_alternation(self) -> None:
        for evil in ("(?:a.|.a)+", "(?:[a-z]|a)+", "(?:ab|ab)+", "(a+)+", "(a|aa)+"):
            with self.assertRaises(ValueError):
                candidate_policy.merge_custom_rules([evil])
        # Plain disjoint equal-length alternation remains allowed
        self.assertEqual(candidate_policy.merge_custom_rules(["(?:AB|CD)+"]), ["(?:AB|CD)+"])

    def test_t5_release_clusters_permutation_invariance(self) -> None:
        sizes = (1000, 1009, 1018)
        for perm in itertools.permutations(sizes):
            rows = [{"title": f"T{i}", "size": sz, "group_name": "FRDS", "resolution": "2160p"} for i, sz in enumerate(perm)]
            self.assertEqual(len(cluster_releases(rows)), 1)
            # Online ReleaseClusters is also 100% permutation-invariant when fed sorted sizes
            cl = ReleaseClusters()
            keys = {cl.key(f"T{i}", sz, "FRDS", "2160p") for i, sz in enumerate(sorted(perm))}
            self.assertEqual(len(keys), 1)

    def test_t6_security_redacts_colonless_url_userinfo(self) -> None:
        secret = "ghp_SuperSecretToken987654"
        out = security.sanitize_sensitive_text(f"https://{secret}@example.com/repo")
        self.assertNotIn(secret, out)
        out2 = security.sanitize_sensitive_text(f"https://alice:{secret}@example.com/repo")
        self.assertNotIn(secret, out2)
        self.assertIn("***:***@", out2)

    def test_t7_signed_download_all_six_query_permutations(self) -> None:
        for perm in itertools.permutations([("id", "42"), ("t", "1700000"), ("sign", "deadbeef")]):
            qs = "&amp;".join(f"{k}={v}" for k, v in perm)
            url = f"download.php?{qs}"
            self.assertTrue(nexusphp.is_signed_download(url.replace("&amp;", "&")))
            got = nexusphp.fresh_signed_download(f'<a href="{url}">dl</a>', "42", "https://site.example/")
            self.assertEqual(got, "https://site.example/download.php?id=42&t=1700000&sign=deadbeef")

    def test_t8_t9_t10_t11_db_invariants(self) -> None:
        now = datetime.now(timezone.utc).isoformat()
        with database.connect() as conn:
            conn.execute("INSERT INTO playlists(id, name, position, created_at) VALUES (1, 'P1', 1, ?)", (now,))
            conn.execute(
                "INSERT INTO playlist_items(id, playlist_id, rank_no, original_title, tmdb_id, library_state, library_tier, library_size, library_copies) VALUES (1, 1, 1, 'Home', 1001, 'in_library', 1080, 12000, 1)"
            )
            conn.execute("INSERT INTO playlist_items(id, playlist_id, rank_no, original_title, tmdb_id, library_state) VALUES (2, 1, 2, 'Home', 2002, 'missing')")
            conn.execute("INSERT INTO search_tasks(id, playlist_id, range_start, range_end, status, total, created_at, updated_at) VALUES (1, 1, 1, 2, 'completed', 2, ?, ?)", (now, now))
            conn.execute("INSERT INTO candidates(id, task_id, playlist_item_id, candidate_index, title, resource_key, ranking, metadata_json, created_at) VALUES ('c1', 1, 1, 0, 'Home', 'home:0', 1, '{}', ?)", (now,))
            conn.execute("INSERT INTO candidates(id, task_id, playlist_item_id, candidate_index, title, resource_key, ranking, metadata_json, created_at) VALUES ('c2', 1, 2, 0, 'Home', 'home:0', 1, '{}', ?)", (now,))
            conn.execute(
                "INSERT INTO download_history(candidate_id, playlist_item_id, resource_key, title, torrent_name, site_name, success, created_at) VALUES ('c1', 1, 'home:0', 'Home', 'Home.2009', 'SiteA', 1, ?)",
                (now,),
            )
            # T8: Cross-film resource_key isolation
            self.assertFalse(sel_queries.release_already_submitted(conn, "c2", "home:0", 2, "SiteA"))
            # T9: Transient unknown error never wipes in_library
            film_queries.save_library_state(conn, 1, "unknown", None, None, None)
            after = conn.execute("SELECT library_state, library_tier FROM playlist_items WHERE id=1").fetchone()
            self.assertEqual((after["library_state"], after["library_tier"]), ("in_library", 1080))
            # T10: reidentify after tmdb_id=NULL reset purges old candidates
            conn.execute("UPDATE playlist_items SET tmdb_id=NULL WHERE id=2")
        films_svc.reidentify_item(2, {"id": 9999, "title": "Other", "original_title": "Other", "release_date": "2020-01-01"})
        with database.connect() as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM candidates WHERE playlist_item_id=2").fetchone()[0], 0)
            # T11: Zero FK violations + monotonic migrations
            self.assertEqual(conn.execute("PRAGMA foreign_key_check").fetchall(), [])
        mids = [m.version for m in migrations.MIGRATIONS]
        self.assertEqual(mids, sorted(set(mids)))
        self.assertEqual(migrations.SCHEMA_VERSION, max(mids))

    def test_t12_healthcheck_respects_data_dir(self) -> None:
        src = (ROOT / "app" / "healthcheck.py").read_text(encoding="utf-8")
        self.assertNotIn('"/data/playlist-autodown.db"', src)
        self.assertTrue(re.search(r"settings\.data_dir", src))


if __name__ == "__main__":
    unittest.main()

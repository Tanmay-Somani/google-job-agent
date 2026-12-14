"""Offline tests for the Phase 1 cache/state layer.

No network is used: the SQLite store, seed packs, board harvesting and the
per-host delay classification are all exercised directly.
"""

import json
import sys
import tempfile
import unittest
from datetime import timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import main  # noqa: E402
from cache_db import StateStore, cache_key  # noqa: E402


class KeywordMatcherTests(unittest.TestCase):
    def test_first_match_and_dedup(self):
        matcher = main.KeywordMatcher(["AI", "ML", "AI"])
        self.assertEqual(matcher.first("ML Engineer"), "ML")
        self.assertEqual(matcher.first("AI Engineer"), "AI")
        self.assertEqual(matcher.first("Machine Learning Engineer"), "")
        self.assertEqual(matcher.first("Warehouse Supervisor"), "")
        self.assertEqual(len(matcher), 2)

    def test_prefix_mode(self):
        self.assertTrue(
            main.KeywordMatcher(["AI Engineer"], prefix=True).matches(
                "AI Engineering Manager"
            )
        )
        self.assertFalse(
            main.KeywordMatcher(["AI Engineer"]).matches("AI Engineering Manager")
        )

    def test_strict_boundaries_match_the_old_helper(self):
        matcher = main.KeywordMatcher(["Data Scientist", "India"])
        self.assertTrue(matcher.matches("Data Scientist Intern"))
        self.assertFalse(matcher.matches("DataScientist"))
        self.assertFalse(matcher.matches("Indianapolis, IN"))


class StateStoreTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / "state.db"
        self.store = StateStore(self.path, hours=24)

    def tearDown(self):
        self.store.close()
        self.tmp.cleanup()

    def test_http_cache_roundtrip_and_expiry(self):
        self.assertIsNone(self.store.get("GET", "https://x/1"))
        self.store.put("GET", "https://x/1", None, "body", etag="abc")
        self.assertEqual(self.store.get("GET", "https://x/1"), "body")
        meta = self.store.get_meta("GET", "https://x/1")
        self.assertEqual(meta["etag"], "abc")
        self.assertTrue(meta["fresh"])

        # TTL is stamped at write time, so an expired entry is produced by a
        # store that writes with a zero-hour TTL.
        expired = StateStore(self.path, hours=0)
        try:
            expired.put("GET", "https://x/2", None, "old")
            self.assertIsNone(expired.get("GET", "https://x/2"))
            meta = expired.get_meta("GET", "https://x/2")
            self.assertIsNotNone(meta)
            self.assertFalse(meta["fresh"])
        finally:
            expired.close()

    def test_cache_key_matches_file_cache(self):
        self.assertEqual(
            cache_key("POST", "https://x/jobs", {"term": "ai"}),
            main.RawCache._key("POST", "https://x/jobs", {"term": "ai"}),
        )

    def test_board_registry_and_ordering(self):
        self.store.upsert_boards({"greenhouse": ["acme", "beta"]}, source="seed")
        self.store.record_board_result("greenhouse", "acme", True, jobs=20)
        self.store.record_board_result("greenhouse", "beta", True, jobs=2)
        self.assertEqual(self.store.boards_for("greenhouse"), ["acme", "beta"])
        self.assertEqual(self.store.board_count(), 2)

    def test_boards_that_produced_kept_jobs_outrank_raw_volume(self):
        # "global" scrapes 500 rows but contributes nothing kept; "india"
        # scrapes 5 and produced a kept posting this run, so it must come
        # first despite the far lower yield_7d.
        self.store.upsert_boards({"greenhouse": ["global", "india"]}, source="seed")
        self.store.record_board_result("greenhouse", "global", True, jobs=500)
        self.store.record_board_result("greenhouse", "india", True, jobs=5)
        self.store.sync_jobs([
            {
                "fingerprint": "greenhouse:india:1",
                "site": "greenhouse",
                "board": "india",
                "job_id": "1",
                "title": "Data Engineer",
                "company": "Acme",
            }
        ])
        self.assertEqual(self.store.boards_for("greenhouse"), ["india", "global"])

    def test_failure_backoff_then_disable(self):
        self.store.upsert_board("lever", "dead", source="seed")
        self.store.record_board_result("lever", "dead", False, error="500")
        self.assertFalse(self.store.is_due("lever", "dead"))
        meta = self.store.board_meta("lever")["dead"]
        self.assertEqual(meta["fail_count"], 1)
        self.assertEqual(meta["enabled"], 1)

        for _ in range(6):
            self.store.record_board_result("lever", "dead", False, error="500")
        meta = self.store.board_meta("lever")["dead"]
        self.assertEqual(meta["enabled"], 0)
        self.assertFalse(self.store.is_due("lever", "dead"))

    def test_404_disables_immediately(self):
        self.store.upsert_board("workday", "bad/slug", source="seed")
        self.store.record_board_result("workday", "bad/slug", False, error="404 Client Error")
        meta = self.store.board_meta("workday")["bad/slug"]
        self.assertEqual(meta["enabled"], 0)

    def test_bulk_reload_does_not_resurrect_disabled_board(self):
        self.store.upsert_board("greenhouse", "dead", source="seed")
        self.store.record_board_result("greenhouse", "dead", False, error="404")
        self.assertEqual(self.store.board_meta("greenhouse")["dead"]["enabled"], 0)

        # Seed packs / CSV export reload on every run and must not undo health.
        self.store.upsert_boards(
            {"greenhouse": ["dead"]}, source="cache", reenable=False
        )
        self.assertEqual(self.store.board_meta("greenhouse")["dead"]["enabled"], 0)

        # An explicit manual add confirms the board exists again.
        self.store.upsert_boards({"greenhouse": ["dead"]}, source="manual")
        self.assertEqual(self.store.board_meta("greenhouse")["dead"]["enabled"], 1)

    def test_success_clears_backoff(self):
        self.store.upsert_board("ashby", "acme", source="seed")
        self.store.record_board_result("ashby", "acme", False, error="503")
        self.assertFalse(self.store.is_due("ashby", "acme"))
        self.store.record_board_result("ashby", "acme", True, jobs=4)
        self.assertTrue(self.store.is_due("ashby", "acme"))
        self.assertEqual(self.store.board_meta("ashby")["acme"]["fail_count"], 0)

    def test_migration_from_boards_csv_and_raw_cache(self):
        boards_csv = Path(self.tmp.name) / "boards.csv"
        boards_csv.write_text(
            "site,board\ngreenhouse,legacy\nlever,jobgether\n", encoding="utf-8"
        )
        raw_dir = Path(self.tmp.name) / "raw"
        raw_dir.mkdir()
        (raw_dir / "x.json").write_text(
            json.dumps(
                {
                    "method": "GET",
                    "url": "https://x/1",
                    "payload": None,
                    "fetched_at": main.iso_utc(main.now_utc()),
                    "body": "migrated",
                }
            ),
            encoding="utf-8",
        )
        self.store.migrate_from_files(boards_csv, raw_dir, hours=24)
        self.assertIn("legacy", self.store.boards_for("greenhouse"))
        self.assertEqual(self.store.get("GET", "https://x/1"), "migrated")

        # A second migration is a no-op.
        self.store.migrate_from_files(boards_csv, raw_dir, hours=24)
        self.assertEqual(
            len(self.store.boards_for("greenhouse")),
            1,
        )


class SeedPackTests(unittest.TestCase):
    def test_seed_packs_load_and_merge(self):
        with tempfile.TemporaryDirectory() as tmp:
            seeds = Path(tmp) / "seeds"
            seeds.mkdir()
            (seeds / "a.csv").write_text(
                "site,board\ngreenhouse,acme\nlever,jobgether\n", encoding="utf-8"
            )
            packs = main.load_seed_packs(seeds)
            self.assertEqual(packs["greenhouse"], ["acme"])
            self.assertNotIn("lever", packs)

    def test_load_boards_file_reads_seed_packs(self):
        with tempfile.TemporaryDirectory() as tmp:
            seeds = Path(tmp) / "seeds"
            seeds.mkdir()
            (seeds / "a.csv").write_text(
                "site,board\ngreenhouse,from-seed\n", encoding="utf-8"
            )
            cfg = main.Config()
            cfg.seeds_dir = seeds
            boards = main.load_boards_file(Path(tmp) / "missing.csv", cfg)
            self.assertIn("from-seed", boards["greenhouse"])

    def test_india_seed_packs_load_before_global_ones(self):
        with tempfile.TemporaryDirectory() as tmp:
            seeds = Path(tmp) / "seeds"
            seeds.mkdir()
            (seeds / "global_second.csv").write_text(
                "site,board\nashby,global-board\n", encoding="utf-8"
            )
            (seeds / "india_first.csv").write_text(
                "site,board\nashby,india-board\n", encoding="utf-8"
            )
            packs = main.load_seed_packs(seeds)
            self.assertEqual(packs["ashby"], ["india-board", "global-board"])

    def test_india_ashby_pack_is_wired_into_the_board_list(self):
        seeds = Path(__file__).resolve().parent.parent / "data" / "seeds"
        packs = main.load_seed_packs(seeds)
        for board in (
            "Meraki-Labs",
            "wisdom-ai",
            "anuvaya",
            "cerebras",
            "mistral.ai",
        ):
            self.assertIn(board, packs["ashby"])


class HarvestTests(unittest.TestCase):
    def test_harvests_greenhouse_lever_and_ashby_from_apply_urls(self):
        cfg = main.Config()
        jobs = [
            main.Job(
                site="remoteok",
                title="AI Engineer",
                apply_url="https://job-boards.greenhouse.io/acme/jobs/1",
            ),
            main.Job(
                site="remoteok",
                title="ML Engineer",
                apply_url="https://jobs.lever.co/beta/1234",
            ),
            main.Job(
                site="remoteok",
                title="Data Scientist",
                apply_url="https://jobs.ashbyhq.com/gamma/5678",
            ),
            main.Job(
                site="remoteok",
                title="AI Engineer",
                apply_url="https://www.linkedin.com/jobs/view/1",
            ),
        ]
        with tempfile.TemporaryDirectory() as tmp:
            store = StateStore(Path(tmp) / "state.db")
            try:
                found = main.harvest_boards_from_jobs(jobs, cfg, store)
                self.assertEqual(found["greenhouse"], ["acme"])
                self.assertEqual(found["lever"], ["beta"])
                self.assertEqual(found["ashby"], ["gamma"])
                self.assertIn("acme", store.boards_for("greenhouse"))
            finally:
                store.close()


class HostDelayTests(unittest.TestCase):
    def test_repost_hosts_are_sensitive(self):
        cfg = main.Config()
        temp = tempfile.TemporaryDirectory()
        cfg.state_db_file = Path(temp.name) / "state.db"
        cfg.boards_file = Path(temp.name) / "boards.csv"
        cfg.raw_cache_dir = Path(temp.name) / "raw"
        cfg.use_state_db = True
        client = main.Client(cfg)
        try:
            self.assertTrue(client.is_sensitive_host("www.linkedin.com"))
            self.assertTrue(client.is_sensitive_host("www.naukri.com"))
            self.assertTrue(client.is_sensitive_host("www.indeed.com"))
            self.assertFalse(client.is_sensitive_host("boards-api.greenhouse.io"))
            self.assertEqual(
                client._delay_for("boards-api.greenhouse.io"),
                (cfg.board_delay, cfg.board_jitter),
            )
            self.assertEqual(
                client._delay_for("www.linkedin.com"),
                (cfg.delay, cfg.delay_jitter),
            )
        finally:
            if client.store is not None:
                client.store.close()
            temp.cleanup()


if __name__ == "__main__":
    unittest.main(verbosity=2)

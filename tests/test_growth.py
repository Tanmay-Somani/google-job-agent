"""Offline tests for the self-evolving growth layer.

Everything here uses a temporary SQLite database and fake clients, so the
registry, discovery backlog, telemetry and board budgeting can be validated
without a network call or a full scrape.
"""

import csv
import json
import sqlite3
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import main  # noqa: E402
from cache_db import StateStore  # noqa: E402


class GrowthStateTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = StateStore(Path(self.tmp.name) / "state.db", hours=24)

    def tearDown(self):
        self.store.close()
        self.tmp.cleanup()

    def test_older_board_tables_gain_health_and_growth_columns(self):
        path = Path(self.tmp.name) / "legacy.db"
        conn = sqlite3.connect(str(path))
        conn.execute(
            """
            CREATE TABLE boards (
                site TEXT NOT NULL, board TEXT NOT NULL,
                source TEXT NOT NULL DEFAULT 'seed',
                first_seen TEXT NOT NULL, last_seen TEXT, last_ok TEXT,
                last_error TEXT, ok_count INTEGER NOT NULL DEFAULT 0,
                fail_count INTEGER NOT NULL DEFAULT 0,
                yield_7d INTEGER NOT NULL DEFAULT 0,
                next_fetch_at TEXT, enabled INTEGER NOT NULL DEFAULT 1,
                PRIMARY KEY (site, board)
            )
            """
        )
        conn.execute(
            "INSERT INTO boards (site, board, first_seen, enabled) "
            "VALUES ('greenhouse', 'legacy', '2026-01-01T00:00:00Z', 0)"
        )
        conn.commit()
        conn.close()

        legacy = StateStore(path)
        try:
            meta = legacy.board_meta("greenhouse")["legacy"]
            self.assertEqual(meta["status"], "disabled")
            self.assertEqual(meta["manual"], 0)
            self.assertEqual(meta["yield_30d"], 0)
        finally:
            legacy.close()

    def test_company_registry_merges_aliases_and_keeps_manual_status(self):
        key = self.store.upsert_company(
            "Acme Labs", source="company_seed", alias="ACME", confidence=0.7
        )
        self.assertEqual(key, "acme labs")
        self.store.set_company_status("Acme Labs", "disabled")
        same = self.store.upsert_company(
            "acme-labs", source="fetched", confidence=0.95, status="active"
        )
        self.assertEqual(same, key)
        row = next(row for row in self.store.companies() if row["company_key"] == key)
        self.assertEqual(row["status"], "disabled")
        self.assertEqual(row["confidence"], 0.95)
        self.assertIn("ACME", json.loads(row["aliases"]))

    def test_candidate_probe_promotes_only_live_boards(self):
        self.store.upsert_board_candidate(
            "greenhouse", "live", source="raw_cache", confidence=0.9
        )
        self.store.upsert_board_candidate(
            "greenhouse", "dead", source="company_seed", confidence=0.8
        )
        self.assertEqual(len(self.store.pending_candidates("greenhouse")), 2)

        self.store.record_candidate_probe(
            "greenhouse", "live", True, jobs=3
        )
        self.store.record_candidate_probe(
            "greenhouse", "dead", False, error="404 Client Error"
        )
        pending = self.store.pending_candidates("greenhouse")
        self.assertEqual(pending, [])
        self.assertIn("live", self.store.boards_for("greenhouse"))
        self.assertNotIn("dead", self.store.boards_for("greenhouse"))

    def test_known_active_board_is_not_queued_for_reprobing(self):
        self.store.upsert_board("greenhouse", "known", source="seed")
        self.store.upsert_board_candidate(
            "greenhouse", "known", source="state_db", confidence=0.75
        )
        self.assertEqual(self.store.pending_candidates("greenhouse"), [])

    def test_source_stats_accumulate_per_board_and_query(self):
        run_id = self.store.begin_run("2026-01-01T00:00:00Z")
        self.store.record_source_stats(
            run_id, "greenhouse", "acme", scraped=10, requests=2, duration=1.0
        )
        self.store.record_source_stats(
            run_id, "greenhouse", "acme", scraped=5, kept=3,
            unique_companies=2, apply_links=3, requests=1, duration=0.5,
        )
        self.store.record_source_stats(
            run_id, "greenhouse", "acme", query="AI", kept=2
        )
        rows = self.store.source_stats_for_run(run_id)
        board = next(row for row in rows if row["query"] == "")
        self.assertEqual(board["scraped"], 15)
        self.assertEqual(board["kept"], 3)
        self.assertEqual(board["requests"], 3)
        self.assertAlmostEqual(board["duration_seconds"], 1.5)
        query = next(row for row in rows if row["query"] == "AI")
        self.assertEqual(query["kept"], 2)

    def test_board_budget_reserves_exploration_and_ranks_real_yield(self):
        self.store.upsert_boards({
            "greenhouse": ["bulk", "proven"],
        }, source="seed")
        self.store.record_board_result(
            "greenhouse", "bulk", True, jobs=500, duration=10.0
        )
        self.store.record_board_result(
            "greenhouse", "proven", True, jobs=5, duration=0.5
        )
        self.store.sync_jobs([{
            "fingerprint": "greenhouse:proven:1",
            "site": "greenhouse",
            "board": "proven",
            "job_id": "1",
            "company": "Acme",
            "title": "Data Engineer",
            "first_seen": main.iso_utc(main.now_utc()),
        }])
        self.store.upsert_board_candidate(
            "greenhouse", "new", source="raw_cache", confidence=0.95
        )
        pending = self.store.pending_candidates("greenhouse")
        selected, used = self.store.select_boards_for_run(
            "greenhouse",
            ["bulk", "proven", "new"],
            5,
            exploration_boards=pending,
            exploration_ratio=0.2,
            recovery_ratio=0.1,
        )
        self.assertEqual(selected[0], "proven")
        self.assertIn("new", selected)
        self.assertEqual(used["exploration"], 1)
        self.assertEqual(len(selected), 3)


class GrowthHarvestTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.cfg = main.Config()
        self.cfg.data_dir = Path(self.tmp.name)
        self.store = StateStore(Path(self.tmp.name) / "state.db", hours=24)

    def tearDown(self):
        self.store.close()
        self.tmp.cleanup()

    def test_cooldown_board_can_still_use_a_recovery_slot(self):
        self.store.upsert_boards({"greenhouse": ["cooling", "healthy"]}, source="seed")
        self.store.record_board_result(
            "greenhouse", "cooling", False, error="temporary timeout"
        )
        self.assertFalse(self.store.is_due("greenhouse", "cooling"))
        selected, used = self.store.select_boards_for_run(
            "greenhouse", ["cooling", "healthy"], 10,
            exploration_ratio=0.2, recovery_ratio=0.1,
        )
        self.assertIn("cooling", selected)
        self.assertEqual(used["recovery"], 1)

    def test_harvest_jobs_registers_company_and_candidate(self):
        job = main.Job(
            site="remoteok",
            title="AI Engineer",
            company="Acme",
            apply_url="https://job-boards.greenhouse.io/newco/jobs/1",
        )
        stats = main.harvest_jobs_into_registry(
            [job], self.cfg, self.store, source="fetched"
        )
        self.assertEqual(stats, {"companies": 1, "candidates": 1})
        pending = self.store.pending_candidates("greenhouse")
        self.assertEqual([row["board"] for row in pending], ["newco"])
        self.assertEqual(self.store.companies()[0]["name"], "Acme")

    def test_harvest_stored_data_mines_jobs_cache_and_company_seeds(self):
        (self.cfg.data_dir / "companies.txt").write_text("SeedCo\n", encoding="utf-8")
        self.store.sync_jobs([{
            "fingerprint": "remoteok:1",
            "site": "remoteok",
            "board": "feed",
            "job_id": "1",
            "company": "StoredCo",
            "title": "AI Engineer",
            "apply_url": "https://jobs.lever.co/leverco/1",
        }])
        self.store.put(
            "GET", "https://boards-api.greenhouse.io/rawco/jobs", None, "{}"
        )
        client = SimpleNamespace(store=self.store, cfg=self.cfg)
        stats = main.harvest_stored_data_into_registry(client, self.cfg)
        self.assertGreaterEqual(stats["companies"], 2)
        pending = {
            (row["site"], row["board"])
            for row in self.store.pending_candidates(limit=200)
        }
        self.assertIn(("lever", "leverco"), pending)
        self.assertIn(("greenhouse", "rawco"), pending)
        self.assertIn(("greenhouse", "seedco"), pending)

    def test_probe_candidate_boards_promotes_a_live_board(self):
        class FakeClient:
            def __init__(self, store, cfg):
                self.store = store
                self.cfg = cfg
                self._ctx = threading.local()

            def begin_board(self, site, board):
                self._ctx.site = site
                self._ctx.board = board

            def get_json(self, url):
                return {"jobs": [{"id": 1}]}

        self.store.upsert_board_candidate(
            "greenhouse", "live", source="raw_cache", confidence=0.9
        )
        boards = {"greenhouse": []}
        promoted, dead = main.probe_candidate_boards(
            FakeClient(self.store, self.cfg), self.cfg, boards
        )
        self.assertEqual((promoted, dead), (1, 0))
        self.assertEqual(boards["greenhouse"], ["live"])
        self.assertIn("live", self.store.boards_for("greenhouse"))

    def test_source_yield_csv_export(self):
        rows = [{
            "site": "greenhouse", "board": "acme", "scraped": 12,
            "kept": 4, "requests": 2, "duration": 1.25,
        }]
        path = main.write_source_yield_csv(
            Path(self.tmp.name) / "source_yield.csv", rows
        )
        with path.open(encoding="utf-8-sig", newline="") as handle:
            exported = list(csv.DictReader(handle))
        self.assertEqual(exported[0]["SCRAPED"], "12")
        self.assertEqual(exported[0]["KEPT"], "4")
        self.assertEqual(exported[0]["DURATION_SECONDS"], "1.25")


class ContactWorkflowTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = StateStore(Path(self.tmp.name) / "state.db", hours=24)

    def tearDown(self):
        self.store.close()
        self.tmp.cleanup()

    def test_contact_template_has_three_personas_per_company(self):
        self.store.upsert_company("Acme", source="job")
        self.store.update_company_observations(
            [{"company": "Acme", "site": "greenhouse", "board": "acme", "kept": 2}],
            seen_at="2026-12-16T00:00:00Z",
        )
        companies = main.contact_target_companies(self.store, limit=10)
        rows = main.build_contact_template_rows(companies)
        self.assertEqual(len(rows), 3)
        self.assertEqual({row["PERSONA"] for row in rows}, {
            "recruiter", "hiring_manager", "senior_peer"
        })
        self.assertTrue(all(row["COMPANY"] == "Acme" for row in rows))
        self.assertTrue(all("Acme" in row["SUGGESTED_QUERY"] for row in rows))

    def test_import_and_select_top_contacts_prefers_persona_diversity(self):
        rows = [
            {"COMPANY": "Acme", "PERSONA": "recruiter", "CONTACT_NAME": "R1",
             "CONTACT_TITLE": "Recruiter", "PROFILE_URL": "https://example.com/r1"},
            {"COMPANY": "Acme", "PERSONA": "recruiter", "CONTACT_NAME": "R2",
             "CONTACT_TITLE": "Talent Partner", "PROFILE_URL": "https://example.com/r2"},
            {"COMPANY": "Acme", "PERSONA": "hiring_manager", "CONTACT_NAME": "H1",
             "CONTACT_TITLE": "Engineering Manager", "PROFILE_URL": "https://example.com/h1"},
            {"COMPANY": "Acme", "PERSONA": "senior_peer", "CONTACT_NAME": "S1",
             "CONTACT_TITLE": "Senior Data Scientist", "PROFILE_URL": "https://example.com/s1"},
        ]
        stats = main.import_contact_rows(self.store, rows)
        self.assertEqual(stats["imported"], 4)
        selected = main.select_top_contacts(self.store.company_contacts(), per_company=3)
        self.assertEqual(len(selected), 3)
        self.assertEqual({row["persona"] for row in selected}, {
            "recruiter", "hiring_manager", "senior_peer"
        })


if __name__ == "__main__":
    unittest.main(verbosity=2)

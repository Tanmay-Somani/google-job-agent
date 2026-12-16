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

import contacts  # noqa: E402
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


class ContactEvidenceTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = StateStore(Path(self.tmp.name) / "state.db", hours=24)

    def tearDown(self):
        self.store.close()
        self.tmp.cleanup()

    def test_extracts_only_supported_contact_clues(self):
        text = (
            "Recruiter: Jane Doe. "
            "Hiring Manager - John Smith. "
            "You will report to Priya Patel, Senior Data Scientist. "
            "Questions? hr@acme.example or https://www.linkedin.com/in/janedoe."
        )
        records = contacts.extract_contact_evidence(
            text,
            company="Acme",
            source_url="https://jobs.example/acme",
            retrieved_at="2026-12-16T00:00:00Z",
        )
        by_name = {row["contact_name"]: row for row in records if row["contact_name"]}
        self.assertEqual(by_name["Jane Doe"]["persona"], "recruiter")
        self.assertEqual(by_name["John Smith"]["persona"], "hiring_manager")
        self.assertEqual(by_name["Priya Patel"]["persona"], "senior_peer")
        public = next(row for row in records if row["email"])
        self.assertEqual(public["email"], "hr@acme.example")
        self.assertEqual(public["linkedin_url"], "https://www.linkedin.com/in/janedoe")
        self.assertTrue(all(row["company_key"] == "acme" for row in records))

    def test_boilerplate_does_not_become_a_contact(self):
        text = "Our recruiter will contact you. We are an equal opportunity employer."
        self.assertEqual(
            contacts.extract_contact_evidence(text, company="Acme"), []
        )

    def test_infer_next_role_from_target_title(self):
        self.assertEqual(
            contacts.infer_next_role("Data Scientist"),
            "Senior Data Scientist / Lead Data Scientist",
        )
        self.assertEqual(
            contacts.infer_next_role("Unknown Role"),
            "Senior / Lead in the same technical function",
        )

    def test_extract_from_stored_payload(self):
        payload = json.dumps({
            "jobs": [{"description": "Talent Acquisition Partner: Ana Ray will call."}]
        })
        records = contacts.extract_from_payload(payload, company="Acme")
        self.assertEqual(len(records), 1)
        self.assertEqual(records[0]["contact_name"], "Ana Ray")
        self.assertEqual(records[0]["persona"], "recruiter")
        self.assertEqual(records[0]["source"], "raw_payload")

    def test_evidence_upsert_does_not_touch_manual_contacts(self):
        clue = {
            "company": "Acme",
            "contact_name": "Jane Doe",
            "contact_title": "Recruiter",
            "persona": "recruiter",
            "confidence": 0.6,
            "evidence_text": "first clue",
            "retrieved_at": "2026-12-15T00:00:00Z",
        }
        key = self.store.upsert_contact_evidence(clue)
        self.store.upsert_contact_evidence({
            **clue,
            "confidence": 0.8,
            "evidence_text": "second clue",
            "retrieved_at": "2026-12-16T00:00:00Z",
        })
        evidence = self.store.contact_evidence("Acme")
        self.assertEqual(len(evidence), 1)
        self.assertEqual(evidence[0]["evidence_key"], key)
        self.assertEqual(evidence[0]["seen_count"], 2)
        self.assertEqual(evidence[0]["confidence"], 0.8)
        self.assertEqual(evidence[0]["first_seen"], "2026-12-15T00:00:00Z")
        self.assertEqual(evidence[0]["last_seen"], "2026-12-16T00:00:00Z")

        self.store.upsert_company_contact(
            company="Acme",
            contact_name="Manual Rec",
            contact_title="Recruiter",
            persona="recruiter",
            source="manual",
            confidence=0.9,
        )
        manual = self.store.company_contacts()
        self.assertEqual(len(manual), 1)
        self.assertEqual(manual[0]["contact_name"], "Manual Rec")

    def test_template_is_prefilled_and_manual_rows_win_export(self):
        clue = {
            "company": "Acme",
            "company_key": "acme",
            "contact_name": "Jane Doe",
            "contact_title": "Recruiter",
            "persona": "recruiter",
            "email": "",
            "linkedin_url": "https://linkedin.com/in/janedoe",
            "location": "India",
            "evidence_text": "Recruiter: Jane Doe",
            "source_url": "https://jobs.example/acme",
            "source": "job_description",
            "confidence": 0.8,
        }
        rows = main.build_contact_template_rows(
            [{"company_key": "acme", "name": "Acme"}],
            [clue],
            role_hint="Data Scientist",
        )
        recruiter = next(row for row in rows if row["PERSONA"] == "recruiter")
        self.assertEqual(recruiter["CONTACT_NAME"], "Jane Doe")
        self.assertEqual(recruiter["SOURCE"], "evidence")
        self.assertIn("Jane Doe", recruiter["SUGGESTED_QUERY"])
        self.assertEqual(recruiter["EVIDENCE_TEXT"], "Recruiter: Jane Doe")
        senior = next(row for row in rows if row["PERSONA"] == "senior_peer")
        self.assertEqual(
            senior["TARGET_TITLE"],
            "Senior Data Scientist / Lead Data Scientist",
        )

        self.store.upsert_contact_evidence(clue)
        self.store.upsert_company_contact(
            company="Acme",
            contact_name="Jane Doe",
            contact_title="Recruiter",
            persona="recruiter",
            source="manual",
            confidence=0.95,
        )
        selected = main.select_top_contacts(main.merged_contact_rows(self.store))
        self.assertEqual(len(selected), 1)
        self.assertEqual(selected[0]["source"], "manual")

    def test_harvest_reads_stored_job_description_offline(self):
        self.store._conn.execute(
            """
            INSERT INTO jobs (
                fingerprint, site, board, company, title, location_raw,
                country, city, first_seen, last_seen, last_changed, row_json
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                "fp-1", "greenhouse", "acme", "Acme", "Data Scientist",
                "Bengaluru", "India", "Bengaluru",
                "2026-12-15T00:00:00Z", "2026-12-16T00:00:00Z",
                "2026-12-16T00:00:00Z",
                json.dumps({"DESCRIPTION": "Recruiter: Jane Doe applies."}),
            ),
        )
        self.store._conn.commit()
        stats = main.harvest_contact_evidence(
            self.store,
            SimpleNamespace(harvest_contact_rows=10, harvest_contact_payloads=10),
        )
        self.assertGreaterEqual(stats["records"], 1)
        evidence = self.store.contact_evidence("Acme")
        self.assertTrue(any(row["contact_name"] == "Jane Doe" for row in evidence))


class CompanyContactSheetTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = StateStore(Path(self.tmp.name) / "state.db", hours=24)

    def tearDown(self):
        self.store.close()
        self.tmp.cleanup()

    def test_sheet_rows_cover_all_result_companies_and_prefer_manual(self):
        jobs = [
            main.Job(
                site="greenhouse", title="Data Scientist", company="Acme",
                description="Recruiter: Jane Doe applies.", city="Bengaluru",
                country="India", job_url="https://jobs.example/acme-1",
                retrieved_at_utc="2026-12-16T00:00:00Z",
            ),
            main.Job(
                site="lever", title="ML Engineer", company="Beta",
                description="Recruiter: Evelyn Evidence applies.", city="Pune",
                country="India", job_url="https://jobs.example/beta-1",
                retrieved_at_utc="2026-12-16T00:00:00Z",
            ),
        ]
        harvest = main.harvest_evidence_from_jobs(
            self.store, jobs, SimpleNamespace(harvest_contact_rows=10)
        )
        self.assertGreaterEqual(harvest["records"], 2)
        self.store.upsert_company_contact(
            company="Beta",
            contact_name="Manual Person",
            contact_title="Recruiter",
            persona="recruiter",
            source="manual",
            confidence=0.95,
        )

        rows, stats = main.build_company_contact_sheet_rows(self.store, jobs)
        by_company = {row["COMPANY"]: row for row in rows}
        self.assertEqual(set(by_company), {"Acme", "Beta"})
        self.assertEqual(stats["companies"], 2)
        self.assertEqual(stats["manual"], 1)

        acme = by_company["Acme"]
        self.assertEqual(acme["RECRUITER NAME"], "Jane Doe")
        self.assertEqual(acme["CONTACT STATUS"], "evidence")
        self.assertEqual(
            acme["SENIOR PEER TITLE"],
            "Senior Data Scientist / Lead Data Scientist",
        )

        beta = by_company["Beta"]
        self.assertEqual(beta["RECRUITER NAME"], "Manual Person")
        self.assertEqual(beta["CONTACT STATUS"], "manual")
        self.assertIn("Search:", beta["EVIDENCE / NOTES"])

    def test_workbook_includes_company_contact_sheet(self):
        from openpyxl import load_workbook

        jobs = [
            main.Job(site="greenhouse", title="Data Scientist", company="Acme"),
            main.Job(site="lever", title="ML Engineer", company="Beta"),
        ]
        rows, _ = main.build_company_contact_sheet_rows(None, jobs)
        path = Path(self.tmp.name) / "jobs.xlsx"
        written = main.write_workbook(
            path,
            {"greenhouse": [jobs[0]], "lever": [jobs[1]]},
            jobs,
            [("CHECK", "OK")],
            [("greenhouse", 1, "greenhouse.csv")],
            contact_rows=rows,
        )
        workbook = load_workbook(written)
        self.assertIn(main.COMPANY_CONTACT_SHEET, workbook.sheetnames)
        sheet = workbook[main.COMPANY_CONTACT_SHEET]
        self.assertEqual(
            [cell.value for cell in sheet[1]], main.COMPANY_CONTACT_COLUMNS
        )
        self.assertEqual(sheet.max_row, 3)
        self.assertEqual(sheet["A2"].value, "Acme")
        self.assertEqual(sheet["B3"].value, "beta")


if __name__ == "__main__":
    unittest.main(verbosity=2)

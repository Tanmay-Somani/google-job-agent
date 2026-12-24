"""Offline tests for Phase 6 optional surfaces and CLI flags."""
from __future__ import annotations

import json
import sys
import tempfile
import unittest
from io import StringIO
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from rich.console import Console

import main
from models import Config
from pipeline import RunResult, SearchRequest, run_search
from surfaces import RunPlan, plan_run, render_plan, run_dry_run, run_evolve, scrape_jobs


def temp_config(tmp: str) -> Config:
    root = Path(tmp)
    cfg = Config()
    cfg.boards_file = root / "boards.csv"
    cfg.out_dir = root / "out"
    cfg.state_db_file = root / "state.db"
    cfg.data_dir = root / "data"
    cfg.raw_cache_dir = root / "raw_cache"
    cfg.run_history_file = root / "run_history.csv"
    cfg.search_terms_file = root / "search_terms.csv"
    cfg.boards_file.write_text(
        "site,board\ngreenhouse,acme\nlever,beta\n", encoding="utf-8"
    )
    return cfg


def quiet_console() -> tuple[Console, StringIO]:
    buf = StringIO()
    return Console(file=buf, width=120, force_terminal=False), buf


class DryRunTests(unittest.TestCase):
    def test_plan_run_is_offline_and_complete(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg = temp_config(tmp)
            with mock.patch("surfaces.Client", side_effect=AssertionError("no HTTP client")):
                plan = plan_run(cfg)
            self.assertIsInstance(plan, RunPlan)
            self.assertIn("acme", plan.boards_by_site["greenhouse"])
            self.assertIn("beta", plan.boards_by_site["lever"])
            self.assertEqual(
                plan.total_boards, sum(len(v) for v in plan.boards_by_site.values())
            )
            self.assertIn("greenhouse", plan.board_sites)
            self.assertIn("greenhouse", plan.probe_sample)
            self.assertIn("lever", plan.probe_sample)
            self.assertIn("remotive", plan.probe_sample)
            self.assertTrue(plan.outputs["run_summary"].endswith("run_summary.json"))
            self.assertEqual(plan.budgets["state_db"], cfg.use_state_db)
            self.assertEqual(plan.budgets["raw_cache"], cfg.use_raw_cache)
            self.assertEqual(
                json.loads(json.dumps(plan.to_dict()))["total_boards"],
                plan.total_boards,
            )

    def test_render_plan_and_run_dry_run(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg = temp_config(tmp)
            console, buf = quiet_console()
            with mock.patch("surfaces.Client", side_effect=AssertionError("no HTTP client")):
                plan = run_dry_run(cfg, console)
            text = buf.getvalue()
            self.assertEqual(plan.total_boards, sum(len(v) for v in plan.boards_by_site.values()))
            for label in ("Dry run", "Run plan", "Boards by site", "Output files", "greenhouse"):
                self.assertIn(label, text)
            console2, buf2 = quiet_console()
            render_plan(plan, console2)
            self.assertIn("Run plan", buf2.getvalue())

    def test_cli_dry_run_flag(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg = temp_config(tmp)
            console, buf = quiet_console()
            with mock.patch("main.Console", return_value=console), \
                 mock.patch("surfaces.Client", side_effect=AssertionError("no HTTP client")):
                code = main.main([
                    "--dry-run", "--boards-file", str(cfg.boards_file),
                    "--out", str(cfg.out_dir),
                ])
            self.assertEqual(code, 0)
            self.assertIn("Dry run", buf.getvalue())
            self.assertIn("board(s)", buf.getvalue())


class EvolveTests(unittest.TestCase):
    def test_evolve_requires_state_db(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg = temp_config(tmp)
            cfg.use_state_db = False
            console, buf = quiet_console()
            with mock.patch("surfaces.Client", side_effect=AssertionError("no HTTP client")):
                stats = run_evolve(cfg, console, probe=False)
            self.assertEqual(stats, {"error": "state DB disabled"})
            self.assertIn("requires the state DB", buf.getvalue())

    def test_evolve_offline_harvest_and_export(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg = temp_config(tmp)
            console, buf = quiet_console()
            with mock.patch("surfaces.probe_candidate_boards", side_effect=AssertionError("no probing")):
                stats = run_evolve(cfg, console, probe=False)
            self.assertNotIn("error", stats)
            self.assertIn("pending", stats)
            self.assertIn("telemetry_rows", stats)
            self.assertTrue(Path(stats["source_yield"]).is_file())
            self.assertIn("Growth:", buf.getvalue())
            self.assertIn("Source yield:", buf.getvalue())

    def test_cli_evolve_flag(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg = temp_config(tmp)
            console, buf = quiet_console()
            with mock.patch("main.Console", return_value=console), \
                 mock.patch("surfaces.probe_candidate_boards", side_effect=AssertionError("no probing")):
                code = main.main([
                    "--evolve", "--boards-file", str(cfg.boards_file),
                    "--out", str(cfg.out_dir), "--discover-probes", "0",
                ])
            self.assertEqual(code, 0)
            self.assertIn("Growth:", buf.getvalue())
        with tempfile.TemporaryDirectory() as tmp:
            cfg = temp_config(tmp)
            console, buf = quiet_console()
            with mock.patch("main.Console", return_value=console):
                code = main.main(["--evolve", "--no-state-db", "--out", str(cfg.out_dir)])
            self.assertEqual(code, 2)
            self.assertIn("requires the state DB", buf.getvalue())


class FacadeTests(unittest.TestCase):
    def test_scrape_jobs_keyword_facade(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg = temp_config(tmp)
            console, buf = quiet_console()
            result = scrape_jobs(
                console=console,
                dry_run=True,
                out=str(cfg.out_dir),
                boards_file=str(cfg.boards_file),
            )
            self.assertIsInstance(result, RunResult)
            self.assertEqual(result.mode, "dry_run")
            self.assertEqual(result.plan["total_boards"], plan_run(cfg).total_boards)
            self.assertIn("Dry run", buf.getvalue())

    def test_scrape_jobs_rejects_unknown_fields(self):
        with self.assertRaises(TypeError) as ctx:
            scrape_jobs(not_a_real_field=True)
        self.assertIn("not_a_real_field", str(ctx.exception))

    def test_run_search_dry_run_and_evolve_dispatch(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg = temp_config(tmp)
            req = SearchRequest(
                dry_run=True, out=str(cfg.out_dir), boards_file=str(cfg.boards_file)
            )
            result = run_search(req, console=quiet_console()[0], show_banner=False)
            self.assertEqual(result.mode, "dry_run")
            self.assertEqual(result.plan["total_boards"], plan_run(cfg).total_boards)
            self.assertIn("plan", result.to_dict())
        with tempfile.TemporaryDirectory() as tmp:
            cfg = temp_config(tmp)
            cfg.use_state_db = False
            req = SearchRequest(evolve=True, out=str(cfg.out_dir), no_state_db=True)
            result = run_search(req, console=quiet_console()[0], show_banner=False, cfg=cfg)
            self.assertEqual(result.mode, "evolve")
            self.assertEqual(result.growth, {"error": "state DB disabled"})


class CliSurfaceTests(unittest.TestCase):
    def test_resolve_json_flag(self):
        console, buf = quiet_console()
        with mock.patch("main.Console", return_value=console):
            code = main.main(["--resolve", "https://jobs.lever.co/beta/abc", "--json"])
        self.assertEqual(code, 0)
        data = json.loads(buf.getvalue())
        self.assertEqual(data[0]["site"], "lever")
        self.assertTrue(data[0]["resolved"])

    def test_json_requires_resolve(self):
        with self.assertRaises(SystemExit) as ctx:
            main.main(["--json"])
        self.assertEqual(ctx.exception.code, 2)

    def test_mutually_exclusive_surfaces(self):
        for flags in (["--dry-run", "--evolve"], ["--resolve", "https://remoteok.com/api", "--dry-run"]):
            with self.subTest(flags=flags), self.assertRaises(SystemExit) as ctx:
                main.main(flags)
            self.assertEqual(ctx.exception.code, 2)

    def test_search_request_json_alias_and_config_parity(self):
        args = main.build_parser().parse_args(["--resolve", "https://remoteok.com/api", "--json"])
        req = SearchRequest.from_args(args)
        self.assertTrue(req.resolve_json)
        self.assertTrue(req.resolve)
        self.assertEqual(Config.from_env(args), req.to_config())

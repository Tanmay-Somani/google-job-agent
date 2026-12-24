"""Offline tests for the Phase 4 URL / source resolver."""
from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from io import StringIO
from rich.console import Console

import main
from models import Config
from pipeline import RunResult, SearchRequest, run_search
from resolve import (
    Resolution, canonicalize_url, is_job_posting_url, resolve_many,
    resolve_url, resolutions_as_json, run_resolve,
)


class CanonicalUrlTests(unittest.TestCase):
    def test_strips_tracking_fragment_and_default_port(self):
        url = (
            "HTTPS://Job-Boards.Greenhouse.IO:443/acme/jobs/123"
            "?gh_jid=123&utm_source=mail&ref=x#apply"
        )
        self.assertEqual(
            canonicalize_url(url),
            "https://job-boards.greenhouse.io/acme/jobs/123?gh_jid=123",
        )

    def test_sorts_query_and_keeps_custom_port(self):
        self.assertEqual(
            canonicalize_url("https://example.com:8443/jobs/?b=2&a=1&trk=ad"),
            "https://example.com:8443/jobs?a=1&b=2",
        )

    def test_invalid_url_is_returned_unchanged(self):
        self.assertEqual(canonicalize_url("not a url"), "not a url")


class ExactResolutionTests(unittest.TestCase):
    def test_greenhouse_job_with_hint(self):
        res = resolve_url("https://job-boards.greenhouse.io/acme/jobs/123?gh_jid=123")
        self.assertEqual((res.site, res.board), ("greenhouse", "acme"))
        self.assertEqual(res.kind, "board")
        self.assertEqual(res.confidence, "exact")
        self.assertTrue(res.is_job_url)
        self.assertEqual(res.as_board_key(), ("greenhouse", "acme"))
        self.assertTrue(res.probe_url.startswith("https://boards-api.greenhouse.io/"))
        self.assertIsNotNone(res.adapter())
        self.assertTrue(res.to_dict()["resolved"])

    def test_lever_and_ashby_embed(self):
        lever = resolve_url("https://jobs.lever.co/beta/ai-engineer/deadbeef")
        self.assertEqual((lever.site, lever.board), ("lever", "beta"))
        self.assertTrue(lever.is_job_url)
        ashby = resolve_url("https://jobs.ashbyhq.com/embed?for=gamma")
        self.assertEqual((ashby.site, ashby.board), ("ashby", "gamma"))
        self.assertFalse(ashby.is_job_url)

    def test_workday_locale_and_cxs(self):
        locale = resolve_url(
            "https://erm.wd3.myworkdayjobs.com/en-US/ERM_Careers/job/Pune/AI-Engineer_JR-1"
        )
        self.assertEqual((locale.site, locale.board), ("workday", "erm.wd3.myworkdayjobs.com/ERM_Careers"))
        self.assertTrue(locale.is_job_url)
        cxs = resolve_url("https://nvidia.wd5.myworkdayjobs.com/wday/cxs/nvidia/NVIDIAExternalCareerSite/jobs")
        self.assertEqual((cxs.site, cxs.board), ("workday", "nvidia.wd5.myworkdayjobs.com/NVIDIAExternalCareerSite"))

    def test_other_board_families(self):
        cases = [
            ("https://jobs.smartrecruiters.com/Acme/1234-ai-engineer", "smartrecruiters", "Acme"),
            ("https://apply.workable.com/acme/j/ABCDEF", "workable", "acme"),
            ("https://acme.recruitee.com/o/ai-engineer", "recruitee", "acme"),
            ("https://acme.teamtailor.com/jobs/123", "teamtailor", "acme"),
            ("https://acme.breezy.hr/p/abc/ai-engineer", "breezy", "acme"),
        ]
        for url, site, board in cases:
            with self.subTest(url=url):
                res = resolve_url(url)
                self.assertEqual((res.site, res.board), (site, board))
                self.assertEqual(res.kind, "board")
                self.assertEqual(res.confidence, "exact")


class DomainResolutionTests(unittest.TestCase):
    def test_all_feeds_resolve_from_domain(self):
        cases = [
            ("https://jobfound.org/feeds/jobs", "jobfound"),
            ("https://remotive.com/api/remote-jobs", "remotive"),
            ("https://remoteok.com/api", "remoteok"),
            ("https://www.arbeitnow.com/api/job-board-api", "arbeitnow"),
            ("https://weworkremotely.com/remote-jobs.rss", "weworkremotely"),
            ("https://himalayas.app/jobs/rss", "himalayas"),
            ("https://internshala.com/jobs/keywords-ai", "internshala"),
            ("https://gladiator.hirist.tech/job/search", "hirist"),
            ("https://cutshort.io/jobs/artificial-intelligence-ai-jobs", "cutshort"),
        ]
        for url, site in cases:
            with self.subTest(url=url):
                res = resolve_url(url)
                self.assertEqual((res.site, res.board), (site, "feed"))
                self.assertEqual(res.kind, "feed")
                self.assertEqual(res.confidence, "domain")
                self.assertTrue(res.probe_url)

    def test_unknown_and_invalid_urls(self):
        for url in ("https://example.com/jobs/1", "ftp://jobs.lever.co/acme", "not a url", ""):
            with self.subTest(url=url):
                res = resolve_url(url)
                self.assertFalse(res.resolved)
                self.assertEqual(res.confidence, "unknown")
                self.assertIsNone(res.as_board_key())

    def test_cached_boards_resolve_custom_domain(self):
        with tempfile.TemporaryDirectory() as tmp:
            boards = Path(tmp) / "boards.csv"
            boards.write_text("site,board\nbinary,acme\n", encoding="utf-8")
            cfg = Config()
            cfg.boards_file = boards
            res = resolve_url("https://binary.so/acme", cfg)
            self.assertEqual((res.site, res.board), ("binary", "acme"))
            self.assertEqual(res.confidence, "domain")


class CliAndFacadeTests(unittest.TestCase):
    def test_resolve_many_and_json(self):
        urls = ["https://jobs.lever.co/beta", "https://example.com/x"]
        results = resolve_many(urls)
        self.assertEqual([r.confidence for r in results], ["exact", "unknown"])
        self.assertIn('"site": "lever"', resolutions_as_json(urls))

    def test_run_resolve_exit_code(self):
        out = StringIO()
        console = Console(file=out, width=120, force_terminal=False)
        self.assertEqual(run_resolve(["https://remoteok.com/api"], console), 0)
        self.assertEqual(run_resolve(["https://example.com/nope"], console), 1)
        self.assertIn("unresolved", out.getvalue())

    def test_cli_resolve_flag_is_offline(self):
        out = StringIO()
        console = Console(file=out, width=120, force_terminal=False)
        parser = main.build_parser()
        args = parser.parse_args(["--resolve", "https://jobs.lever.co/beta"])
        self.assertEqual(args.resolve, ["https://jobs.lever.co/beta"])
        with mock.patch("main.Console", return_value=console):
            code = main.main(["--resolve", "https://jobs.lever.co/beta"])
        self.assertEqual(code, 0)
        self.assertIn("site=lever", out.getvalue())

    def test_search_request_resolve_facade(self):
        req = SearchRequest(resolve=["https://remoteok.com/api"])
        self.assertEqual(req.to_config(), Config.from_env(req.to_namespace()))
        result = run_search(req, console=Console(file=StringIO(), width=120))
        self.assertIsInstance(result, RunResult)
        self.assertEqual(result.mode, "resolve")


if __name__ == "__main__":
    unittest.main()

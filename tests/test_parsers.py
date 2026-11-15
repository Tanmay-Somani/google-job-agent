"""Offline tests for the parsing and filtering logic.

Every test here runs without a network connection - the scraper is checked
through saved payloads instead of live requests.
"""

import csv
import sys
import tempfile
import unittest
from datetime import timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import main  # noqa: E402


def make_job(**kwargs):
    base = dict(
        site="greenhouse",
        title="Machine Learning Engineer",
        company="Acme",
        location_raw="Bengaluru, India",
        apply_url="https://example.com/apply/1",
        job_url="https://example.com/job/1",
        job_id="1",
        description="You will build models for our team.",
    )
    base.update(kwargs)
    return main.Job(**base)


class HtmlToTextTests(unittest.TestCase):
    def test_none_and_empty(self):
        self.assertEqual(main.html_to_text(None), "")
        self.assertEqual(main.html_to_text(""), "")

    def test_entity_encoded_html_is_decoded(self):
        encoded = "&lt;p&gt;Build ML models.&lt;/p&gt;"
        self.assertIn("Build ML models.", main.html_to_text(encoded))

    def test_real_html_becomes_readable_text(self):
        html = "<p>Build ML models.</p><ul><li>Python</li></ul>"
        text = main.html_to_text(html)
        self.assertIn("Build ML models.", text)
        self.assertIn("Python", text)
        self.assertNotIn("<p>", text)

    def test_script_and_style_are_dropped(self):
        html = "<style>.x{color:red}</style><script>alert(1)</script><p>Keep me</p>"
        text = main.html_to_text(html)
        self.assertIn("Keep me", text)
        self.assertNotIn("alert", text)
        self.assertNotIn("color:red", text)


class RequiredYearsTests(unittest.TestCase):
    def test_none_when_no_years_stated(self):
        self.assertIsNone(main.required_years("We need a curious mind."))

    def test_plain_years(self):
        self.assertEqual(main.required_years("3+ years of experience"), 3)
        self.assertEqual(main.required_years("2 years experience"), 2)

    def test_range_uses_high_end(self):
        self.assertEqual(main.required_years("0-2 years of experience"), 2)
        self.assertEqual(main.required_years("2-5 years of experience"), 5)

    def test_range_without_the_word_years(self):
        self.assertEqual(main.required_years("Experience: 2-5"), 5)
        self.assertEqual(main.required_years("Experience- 2-5yrs"), 5)
        self.assertEqual(main.required_years("Years of Experience: 1-4"), 4)
        self.assertEqual(main.required_years("Years of Experience: 3"), 3)

    def test_dash_variants(self):
        self.assertEqual(main.required_years("Experience: 2\u20134 Years"), 4)
        self.assertEqual(main.required_years("Experience: 2\ufffd4 Years"), 4)
        self.assertEqual(main.required_years("2 to 5 years of experience"), 5)

    def test_concatenated_snippet_fields(self):
        # The Google Jobs panel glues fields together with no separators.
        text = "Deep Learning EngineerExperience- 2-3 YearsLocation - Noida"
        self.assertEqual(main.required_years(text), 3)

    def test_years_need_an_experience_context(self):
        self.assertIsNone(main.required_years("The company is 25 years old."))
        self.assertEqual(main.required_years("We are 25 years old; 3 years of experience required."), 3)
        self.assertIsNone(main.required_years("Experience with 2-3 languages."))

    def test_bare_single_number_is_not_a_requirement(self):
        self.assertIsNone(main.required_years("The company is 25 years old."))
        self.assertIsNone(main.required_years("The company has 10-20 years of history."))

    def test_decimal_years_round_up(self):
        self.assertEqual(main.required_years("2.5 years of experience"), 3)
        self.assertEqual(main.required_years("0.5 years of experience"), 1)

    def test_experience_abbreviations(self):
        self.assertEqual(main.required_years("3+ YOE"), 3)
        self.assertEqual(main.required_years("Exp: 3-5 years"), 5)
        self.assertEqual(main.required_years("3+ years of exp"), 3)

    def test_minimum_without_the_word_experience(self):
        self.assertEqual(main.required_years("Minimum 3 years"), 3)
        self.assertEqual(main.required_years("At least 2 years in a related role"), 2)

    def test_bare_range_counts_as_a_requirement(self):
        self.assertEqual(main.required_years("1-3 years"), 3)
        self.assertEqual(main.required_years("3-5 yrs"), 5)

    def test_takes_the_highest_match(self):
        text = "1+ years of experience and 7+ years of experience"
        self.assertEqual(main.required_years(text), 7)


class KeywordTests(unittest.TestCase):
    def test_strict_match_respects_word_boundaries(self):
        self.assertTrue(main.matches_keyword("Data Scientist", "Data Scientist"))
        # The phrase still matches when the title continues after it.
        self.assertTrue(main.matches_keyword("Data Scientist Intern", "Data Scientist"))
        # But it never matches as part of a longer word.
        self.assertFalse(main.matches_keyword("DataScientist", "Data Scientist"))
        self.assertFalse(main.matches_keyword("Senior DataScientist", "Data Scientist"))
        self.assertFalse(main.matches_keyword("Indiana", "India"))

    def test_prefix_match_allows_a_longer_word(self):
        self.assertTrue(main.matches_keyword("AI Engineering Manager", "AI Engineer", True))

    def test_location_does_not_match_india_inside_indianapolis(self):
        self.assertFalse(main.matches_keyword("Indianapolis, IN", "India"))


class SeniorityFilterTests(unittest.TestCase):
    def test_campus_hire_year_is_not_treated_as_a_level(self):
        self.assertIsNone(main.SENIOR_TITLE_RE.search("Data Analyst - 2026 Campus Hire"))

    def test_numbered_level_is_senior(self):
        self.assertIsNotNone(main.SENIOR_TITLE_RE.search("AI Engineer 2"))
        self.assertIsNotNone(main.SENIOR_TITLE_RE.search("Analyst Level 3"))

    def test_plain_junior_title_is_not_senior(self):
        self.assertIsNone(main.SENIOR_TITLE_RE.search("Machine Learning Engineer"))
        self.assertIsNone(main.SENIOR_TITLE_RE.search("Data Analyst I"))

    def test_excluded_titles(self):
        self.assertIsNotNone(main.EXCLUDE_TITLE_RE.search("Customer Success Manager"))
        self.assertIsNone(main.EXCLUDE_TITLE_RE.search("Machine Learning Engineer"))

    def test_freelance_gig_work_is_excluded(self):
        self.assertIsNotNone(
            main.EXCLUDE_TITLE_RE.search("Occitan Language Specialist - Freelance AI Trainer")
        )
        self.assertIsNotNone(main.EXCLUDE_TITLE_RE.search("Data Annotator"))
        self.assertIsNone(main.EXCLUDE_TITLE_RE.search("Research Engineer, AI Evaluations"))

    def test_detect_level(self):
        self.assertEqual(main.detect_level("Senior Data Scientist", ""), "Senior")
        self.assertEqual(main.detect_level("Data Science Intern", ""), "Intern")
        self.assertEqual(main.detect_level("Machine Learning Engineer", ""), main.LEVEL_NONE)


class LocationTests(unittest.TestCase):
    def test_india_and_city(self):
        country, city = main.parse_location("Bengaluru, India")
        self.assertEqual(country, "India")

    def test_split_list_handles_separators(self):
        self.assertEqual(main.split_list("a; b, c\nd"), ["a", "b", "c", "d"])


class DateTests(unittest.TestCase):
    def test_parse_iso(self):
        parsed = main.parse_iso("2026-10-20T09:30:00Z")
        self.assertIsNotNone(parsed)
        self.assertEqual(parsed.year, 2026)

    def test_parse_iso_rejects_garbage(self):
        self.assertIsNone(main.parse_iso("not a date"))
        self.assertIsNone(main.parse_iso(None))

    def test_relative_posted(self):
        now = main.now_utc()
        parsed = main.relative_posted_to_datetime("Posted 3 Days Ago", now)
        self.assertIsNotNone(parsed)
        self.assertAlmostEqual((now - parsed).days, 3, delta=1)


class FreshnessTests(unittest.TestCase):
    """Per-source freshness windows are the core rule, so they get their own tests."""

    def setUp(self):
        self.cfg = main.Config()
        self.cfg.titles = ["Machine Learning Engineer", "Data Scientist"]
        self.cfg.locations = ["India"]
        self.cfg.matrix = None
        self.cfg.max_age_days = 7
        self.cfg.max_years = 2
        self.cfg.skip_senior = True

    def job_posted_days_ago(self, days):
        posted = main.now_utc() - timedelta(days=days)
        return make_job(
            posted_at_utc=main.iso_utc(posted),
            posted_date=posted.date().isoformat(),
        )

    def test_job_within_the_week_is_kept(self):
        kept, stats = main.enrich_and_filter([self.job_posted_days_ago(2)], self.cfg)
        self.assertEqual(len(kept), 1)
        self.assertEqual(stats["too_old"], 0)

    def test_job_older_than_the_week_is_dropped(self):
        kept, stats = main.enrich_and_filter([self.job_posted_days_ago(30)], self.cfg)
        self.assertEqual(len(kept), 0)
        self.assertEqual(stats["too_old"], 1)

    def test_undated_job_is_kept(self):
        kept, _ = main.enrich_and_filter([make_job(posted_at_utc="", posted_date="")], self.cfg)
        self.assertEqual(len(kept), 1)

    def test_senior_job_is_dropped(self):
        job = self.job_posted_days_ago(1)
        job.title = "Senior Machine Learning Engineer"
        kept, stats = main.enrich_and_filter([job], self.cfg)
        self.assertEqual(len(kept), 0)
        self.assertEqual(stats["too_senior"], 1)

    def test_experience_range_above_the_cap_is_dropped(self):
        job = self.job_posted_days_ago(1)
        job.description = "Requirements: 2-5 years of experience with Python."
        kept, stats = main.enrich_and_filter([job], self.cfg)
        self.assertEqual(len(kept), 0)
        self.assertEqual(stats["too_senior"], 1)

    def test_experience_range_inside_the_cap_is_kept(self):
        job = self.job_posted_days_ago(1)
        job.description = "Requirements: 0-2 years of experience with Python."
        kept, _ = main.enrich_and_filter([job], self.cfg)
        self.assertEqual(len(kept), 1)

    def test_title_that_does_not_match_is_dropped(self):
        kept, stats = main.enrich_and_filter([make_job(title="Warehouse Supervisor")], self.cfg)
        self.assertEqual(len(kept), 0)
        self.assertEqual(stats["no_title_match"], 1)

    def test_google_jobs_use_their_own_window(self):
        self.cfg.google_jobs_max_age_days = 5
        job = self.job_posted_days_ago(6)
        job.site = "google_jobs"
        kept, stats = main.enrich_and_filter([job], self.cfg)
        self.assertEqual(len(kept), 0)
        self.assertEqual(stats["too_old"], 1)

    def test_undated_google_jobs_row_is_dropped_unless_it_is_brand_new(self):
        undated = make_job(site="google_jobs", posted_at_utc="", posted_date="")
        kept, stats = main.enrich_and_filter([undated], self.cfg)
        self.assertEqual(kept, [])
        self.assertEqual(stats["too_old"], 1)

        just_posted = make_job(
            site="google_jobs",
            posted_at_utc="",
            posted_date="",
            source_posted_text="Just posted",
        )
        kept, stats = main.enrich_and_filter([just_posted], self.cfg)
        self.assertEqual(len(kept), 1)
        self.assertEqual(stats["too_old"], 0)

    def test_boards_keep_the_wider_window(self):
        self.cfg.max_age_days = 14
        job = self.job_posted_days_ago(10)
        job.site = "greenhouse"
        kept, stats = main.enrich_and_filter([job], self.cfg)
        self.assertEqual(len(kept), 1)
        self.assertEqual(stats["too_old"], 0)


class DedupeTests(unittest.TestCase):
    def test_same_apply_url_is_collapsed(self):
        jobs = [make_job(job_id="1"), make_job(job_id="2")]
        self.assertEqual(len(main.dedupe(jobs)), 1)

    def test_blank_apply_urls_fall_back_to_job_id(self):
        jobs = [
            make_job(job_id="1", apply_url=""),
            make_job(job_id="2", apply_url=""),
            make_job(job_id="1", apply_url=""),
        ]
        self.assertEqual(len(main.dedupe(jobs)), 2)


class USLocationFilterTests(unittest.TestCase):
    def setUp(self):
        self.cfg = main.Config()
        self.cfg.titles = ["Machine Learning Engineer"]
        self.cfg.locations = ["India", "Remote"]
        self.cfg.matrix = None
        self.cfg.require_location_match = True
        self.cfg.skip_senior = False
        self.cfg.max_age_days = 0

    def filter_one(self, location):
        return main.enrich_and_filter([make_job(location_raw=location)], self.cfg)

    def test_us_remote_is_dropped(self):
        kept, stats = self.filter_one("New York City, US Remote")
        self.assertEqual(kept, [])
        self.assertEqual(stats["us_location"], 1)

    def test_us_state_and_city_are_dropped(self):
        kept, stats = self.filter_one(
            "Addison, TX (Hybrid); Bellevue, WA (Hybrid); Durham, NC (Hybrid)"
        )
        self.assertEqual(kept, [])
        self.assertEqual(stats["us_location"], 1)

    def test_non_india_remote_is_dropped(self):
        for location in ("Remote, Global", "Remote - Canada", "Remote - US"):
            with self.subTest(location=location):
                kept, stats = self.filter_one(location)
                self.assertEqual(kept, [])
                self.assertEqual(stats["us_location"] + stats["non_india"], 1)

    def test_remote_india_is_kept(self):
        for location in ("Remote - India", "Remote (India)", "Anywhere in India"):
            with self.subTest(location=location):
                kept, stats = self.filter_one(location)
                self.assertEqual(len(kept), 1)
                self.assertEqual(stats["us_location"], 0)
                self.assertEqual(stats["non_india"], 0)

    def test_india_job_is_kept(self):
        kept, stats = self.filter_one("Pune, IN")
        self.assertEqual(len(kept), 1)
        self.assertEqual(stats["us_location"], 0)


class IndiaRemoteDumpTests(unittest.TestCase):
    def test_remote_regex_markers(self):
        for text in ("Remote", "Remote - India", "Work from home", "WFH", "Anywhere"):
            self.assertIsNotNone(main.REMOTE_RE.search(text), text)

    def test_hybrid_is_not_remote(self):
        self.assertIsNone(main.REMOTE_RE.search("Hybrid, Pune"))

    def test_india_or_remote(self):
        self.assertTrue(main.is_india_or_remote("India", "Bengaluru, India"))
        self.assertTrue(main.is_india_or_remote("", "Remote - India"))
        self.assertFalse(main.is_india_or_remote("United States", "Remote - US"))
        self.assertFalse(main.is_india_or_remote("", "Remote"))
        self.assertFalse(main.is_india_or_remote("", "Hybrid, Pune"))

    def cfg(self):
        cfg = main.Config()
        cfg.titles = ["Data Scientist"]
        cfg.locations = ["India"]
        cfg.matrix = None
        cfg.max_age_days = 7
        cfg.max_years = 2
        cfg.skip_senior = True
        return cfg

    def test_dump_keeps_only_entry_level_non_matching_india_rows(self):
        cfg = self.cfg()
        recent = main.iso_utc(main.now_utc() - timedelta(days=1))
        old = main.iso_utc(main.now_utc() - timedelta(days=30))
        make = lambda title, loc, posted, url, desc="": main.Job(
            site="lever", title=title, location_raw=loc,
            posted_at_utc=posted, apply_url=url, description=desc,
        )
        jobs = [
            make("Fullstack Engineer", "Bengaluru, India", recent, "ok"),          # kept
            make("Fullstack Engineer", "Bengaluru, India", old, "old"),            # too old
            make("Fullstack Engineer", "London, United Kingdom", recent, "uk"),    # not India
            make("Fullstack Engineer", "Remote - India", recent, "remote-india"),  # kept
            make("Senior Fullstack Engineer", "Pune, India", recent, "senior"),    # senior
            make("Team Lead", "Pune, India", recent, "lead"),                      # lead
            make("Data Scientist", "Pune, India", recent, "matched"),              # already in main list
            make("Fullstack Engineer", "Pune, India", recent, "years",
                 desc="Requires 6 years of experience building services."),        # too many years
            make("Sales Executive", "Pune, India", recent, "sales"),               # excluded title
        ]
        urls = [job.apply_url for job in main.build_india_remote_dump({"lever": jobs}, cfg)]
        for expected in ("ok", "remote-india"):
            self.assertIn(expected, urls)
        for absent in ("old", "uk", "senior", "lead", "matched", "years", "sales"):
            self.assertNotIn(absent, urls)

    def test_dump_dedupes_on_apply_url(self):
        cfg = self.cfg()
        recent = main.iso_utc(main.now_utc())
        job = main.Job(site="lever", title="Fullstack Engineer",
                       location_raw="Pune, India", posted_at_utc=recent,
                       apply_url="https://dup")
        rows = main.build_india_remote_dump({"a": [job], "b": [job]}, cfg)
        self.assertEqual(len(rows), 1)


class WriterTests(unittest.TestCase):
    def test_apply_list_skips_rows_without_a_link(self):
        jobs = [make_job(), make_job(apply_url="", job_id="2")]
        with tempfile.TemporaryDirectory() as tmp:
            path = main.write_apply_list(Path(tmp) / "apply.csv", jobs)
            with path.open(encoding="utf-8-sig") as handle:
                rows = list(csv.reader(handle))
        self.assertEqual(rows[0], main.APPLY_LIST_COLUMNS)
        self.assertEqual(len(rows), 2)


class ValidationTests(unittest.TestCase):
    def setUp(self):
        self.cfg = main.Config()
        self.cfg.max_age_days = 7

    def test_duplicate_apply_urls_fail_validation(self):
        jobs = [make_job(), make_job(job_id="2")]
        report = main.validate_jobs(jobs, self.cfg)
        self.assertEqual(report.status, "FAIL")

    def test_stale_rows_fail_validation(self):
        old = main.now_utc() - timedelta(days=40)
        job = make_job(posted_at_utc=main.iso_utc(old))
        report = main.validate_jobs([job], self.cfg)
        self.assertEqual(report.status, "FAIL")

    def test_senior_rows_fail_validation(self):
        report = main.validate_jobs([make_job(title="Senior Data Scientist")], self.cfg)
        self.assertEqual(report.status, "FAIL")

    def test_clean_rows_pass(self):
        report = main.validate_jobs([make_job()], self.cfg)
        self.assertEqual(report.status, "PASS")

    def test_google_jobs_apply_url_must_not_be_a_google_panel(self):
        job = make_job(
            site="google_jobs",
            apply_url="https://www.google.com/search?ibp=htl;jobs&htidocid=abc",
        )
        report = main.validate_jobs([job], self.cfg)
        self.assertEqual(report.status, "FAIL")
        self.assertTrue(
            any(name == "Google Jobs apply links" for name, _, _ in report.checks)
        )

    def test_empty_result_is_reported(self):
        report = main.validate_jobs([], self.cfg, scraped=100)
        self.assertEqual(report.status, "FAIL")


class RawCacheTests(unittest.TestCase):
    def test_store_then_read(self):
        with tempfile.TemporaryDirectory() as tmp:
            cache = main.RawCache(Path(tmp), hours=24)
            self.assertIsNone(cache.get("GET", "https://x/1"))
            cache.put("GET", "https://x/1", None, "body")
            self.assertEqual(cache.get("GET", "https://x/1"), "body")
            self.assertEqual(cache.hits, 1)

    def test_different_payloads_do_not_collide(self):
        with tempfile.TemporaryDirectory() as tmp:
            cache = main.RawCache(Path(tmp), hours=24)
            cache.put("POST", "https://x/jobs", {"term": "ai"}, "a")
            cache.put("POST", "https://x/jobs", {"term": "ml"}, "b")
            self.assertEqual(cache.get("POST", "https://x/jobs", {"term": "ai"}), "a")
            self.assertEqual(cache.get("POST", "https://x/jobs", {"term": "ml"}), "b")

    def test_expired_entries_are_ignored(self):
        with tempfile.TemporaryDirectory() as tmp:
            cache = main.RawCache(Path(tmp), hours=0)
            cache.put("GET", "https://x/1", None, "body")
            self.assertIsNone(cache.get("GET", "https://x/1"))


class BoardUrlTests(unittest.TestCase):
    def test_greenhouse_board(self):
        self.assertEqual(
            main.board_key_from_url("https://job-boards.greenhouse.io/acme"),
            ("greenhouse", "acme"),
        )

    def test_lever_board(self):
        self.assertEqual(
            main.board_key_from_url("https://jobs.lever.co/acme"),
            ("lever", "acme"),
        )

    def test_ashby_board(self):
        self.assertEqual(
            main.board_key_from_url("https://jobs.ashbyhq.com/acme"),
            ("ashby", "acme"),
        )

    def test_workday_board(self):
        self.assertEqual(
            main.board_key_from_url(
                "https://nvidia.wd5.myworkdayjobs.com/NVIDIAExternalCareerSite"
            ),
            ("workday", "nvidia.wd5.myworkdayjobs.com/NVIDIAExternalCareerSite"),
        )

    def test_workday_apply_url_keeps_the_site(self):
        # A posting URL is /{site}/job/{slug}/apply - the site is the first
        # segment, never the trailing "apply".
        self.assertEqual(
            main.board_key_from_url(
                "https://aptiv.wd5.myworkdayjobs.com/APTIV_CAREERS/job/Pune/"
                "Software-Engineer_JR-1/apply"
            ),
            ("workday", "aptiv.wd5.myworkdayjobs.com/APTIV_CAREERS"),
        )

    def test_workday_locale_prefix_is_dropped(self):
        self.assertEqual(
            main.board_key_from_url(
                "https://aptiv.wd5.myworkdayjobs.com/en-US/APTIV_CAREERS/job/Pune/"
                "Software-Engineer_JR-1"
            ),
            ("workday", "aptiv.wd5.myworkdayjobs.com/APTIV_CAREERS"),
        )

    def test_workday_cxs_api_url_names_the_site(self):
        self.assertEqual(
            main.board_key_from_url(
                "https://nvidia.wd5.myworkdayjobs.com/wday/cxs/nvidia/"
                "NVIDIAExternalCareerSite/jobs"
            ),
            ("workday", "nvidia.wd5.myworkdayjobs.com/NVIDIAExternalCareerSite"),
        )

    def test_workday_posting_without_a_site_is_ignored(self):
        self.assertIsNone(
            main.board_key_from_url(
                "https://nvidia.wd5.myworkdayjobs.com/job/Pune/"
                "Software-Engineer_JR-1"
            )
        )

    def test_probe_urls(self):
        self.assertIn("greenhouse", main.probe_url_for("greenhouse", "acme"))
        self.assertIn("lever", main.probe_url_for("lever", "acme"))
        self.assertIn("ashby", main.probe_url_for("ashby", "acme"))
        self.assertIn("myworkdayjobs", main.probe_url_for("workday", "nvidia.wd5.myworkdayjobs.com/Ext"))


class AggregatorTests(unittest.TestCase):
    def test_aggregator_board_is_skipped_when_loading(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "boards.csv"
            path.write_text("site,board\nlever,jobgether\nlever,acme\n", encoding="utf-8")
            boards = main.load_boards_file(path, main.Config())
        self.assertNotIn("jobgether", boards["lever"])
        self.assertIn("acme", boards["lever"])

    def test_aggregator_board_url_is_not_adopted(self):
        # Discovery goes through board_key_from_url; the key it produces must
        # still be recognised, so the blocklist is applied at the call sites.
        self.assertEqual(
            main.board_key_from_url("https://jobs.lever.co/jobgether"),
            ("lever", "jobgether"),
        )
        self.assertIn(("lever", "jobgether"), main.AGGREGATOR_BOARDS)


class GoogleJobsTests(unittest.TestCase):
    def make_item(self, **kwargs):
        base = {
            "id": "abc123",
            "title": "AI Engineer",
            "company": "Acme",
            "location": "Bengaluru, Karnataka",
            "via": "via LinkedIn",
            "link": "https://www.google.com/search?htidocid=abc123",
            "posted": "3 days ago",
            "description": "Build models.",
            "highlights": ["Python", "PyTorch"],
            "apply_links": [
                {"title": "LinkedIn", "link": "https://www.linkedin.com/jobs/view/1"},
                {"title": "Acme careers", "link": "https://acme.com/careers/1"},
            ],
        }
        base.update(kwargs)
        return base

    def test_prefers_employer_link_over_aggregator(self):
        job = main.google_jobs_result_to_job(self.make_item(), "u", main.now_utc())
        self.assertEqual(job.apply_url, "https://acme.com/careers/1")

    def test_skips_unresolved_goto_links(self):
        item = self.make_item(
            apply_links=[
                {"title": "Acme", "link": "https://www.google.com/goto?url=x"},
                {"title": "Acme", "link": "https://acme.com/careers/2"},
            ]
        )
        job = main.google_jobs_result_to_job(item, "u", main.now_utc())
        self.assertEqual(job.apply_url, "https://acme.com/careers/2")

    def test_never_falls_back_to_the_google_panel(self):
        job = main.google_jobs_result_to_job(
            self.make_item(apply_links=[]), "u", main.now_utc()
        )
        self.assertEqual(job.apply_url, "")

    def test_unresolved_goto_links_never_become_the_apply_url(self):
        item = self.make_item(
            apply_links=[
                {"title": "Acme", "link": "https://www.google.com/goto?url=x"},
                {"title": "Acme", "link": "https://www.google.com/search?ibp=htl;jobs"},
            ]
        )
        job = main.google_jobs_result_to_job(item, "u", main.now_utc())
        self.assertEqual(job.apply_url, "")

    def test_google_panel_url_detection(self):
        panels = [
            "https://www.google.com/search?ibp=htl;jobs&htidocid=abc",
            "https://www.google.com/goto?url=abc",
            "https://google.co.in/url?q=https://acme.com",
        ]
        for url in panels:
            with self.subTest(url=url):
                self.assertTrue(main.is_google_jobs_panel_url(url))
        for url in ("https://acme.com/careers/1", "https://www.linkedin.com/jobs/1"):
            with self.subTest(url=url):
                self.assertFalse(main.is_google_jobs_panel_url(url))
                self.assertFalse(main.is_google_url(url))

    def test_aggregator_is_used_when_it_is_all_there_is(self):
        job = main.google_jobs_result_to_job(
            self.make_item(apply_links=[{"link": "https://www.naukri.com/job/9"}]),
            "u",
            main.now_utc(),
        )
        self.assertEqual(job.apply_url, "https://www.naukri.com/job/9")

    def test_relative_post_becomes_a_real_date(self):
        retrieved = main.now_utc()
        job = main.google_jobs_result_to_job(self.make_item(), "u", retrieved)
        self.assertEqual(job.posted_date, (retrieved - timedelta(days=3)).date().isoformat())
        self.assertEqual(job.source_posted_text, "3 days ago")

    def test_just_posted_stays_undated(self):
        job = main.google_jobs_result_to_job(
            self.make_item(posted="Just posted"), "u", main.now_utc()
        )
        self.assertEqual(job.posted_at_utc, "")
        self.assertEqual(job.posted_date, "")

    def test_country_hint(self):
        self.assertEqual(main.google_jobs_country_hint("Bengaluru, Karnataka"), "India")
        self.assertEqual(main.google_jobs_country_hint("Remote"), "India")
        self.assertEqual(main.google_jobs_country_hint("Remote - United States"), "")
        self.assertEqual(main.google_jobs_country_hint("Bengaluru", "via Acme USA"), "")

    def test_highlights_are_appended_to_the_description(self):
        job = main.google_jobs_result_to_job(self.make_item(), "u", main.now_utc())
        self.assertIn("Build models.", job.description)
        self.assertIn("- Python", job.description)
        self.assertIn("- PyTorch", job.description)

    def test_rows_without_a_title_or_link_are_rejected(self):
        self.assertIsNone(
            main.google_jobs_result_to_job(self.make_item(title=""), "u", main.now_utc())
        )
        self.assertIsNone(
            main.google_jobs_result_to_job(self.make_item(link=""), "u", main.now_utc())
        )


class GoogleJobsFetchTests(unittest.TestCase):
    class FakeResponse:
        def __init__(self, payload):
            self.payload = payload

        def json(self):
            return self.payload

    class FakeClient:
        def __init__(self, payload):
            self.payload = payload
            self.requests = []

        def get(self, url, **kwargs):
            self.requests.append((url, kwargs))
            return GoogleJobsFetchTests.FakeResponse(self.payload)

    def test_a_stopped_service_is_skipped_without_crashing(self):
        client = self.FakeClient({"jobs": []})
        cfg = main.Config()
        original = main.service_available
        main.service_available = lambda *a, **k: False
        try:
            jobs = main.fetch_google_jobs(client, cfg)
        finally:
            main.service_available = original
        self.assertEqual(jobs, [])
        self.assertEqual(client.requests, [])

    def test_overlapping_queries_are_deduped(self):
        item = GoogleJobsTests().make_item()
        client = self.FakeClient({"files": [], "jobs": [item], "count": 1})
        cfg = main.Config()
        cfg.google_jobs_queries = ["AI Engineer", "Machine Learning Engineer"]
        original = main.service_available
        main.service_available = lambda *a, **k: True
        try:
            jobs = main.fetch_google_jobs(client, cfg)
        finally:
            main.service_available = original
        self.assertEqual(len(jobs), 1)
        self.assertEqual(len(client.requests), 2)
        self.assertIn("country=IN", client.requests[0][0])
        self.assertIn("location=India", client.requests[0][0])
        self.assertEqual(client.requests[0][1]["timeout"], cfg.google_jobs_timeout)

    def test_missing_browser_helper_is_skipped(self):
        cfg = main.Config()
        cfg.google_jobs_cache = False
        cfg.google_jobs_python = str(Path(tempfile.gettempdir()) / "no-such-python.exe")
        self.assertIsNone(main.google_jobs_helper_paths(cfg))
        self.assertEqual(main.fetch_google_jobs_browser(cfg), [])

    def test_browser_cache_roundtrip(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg = main.Config()
            cfg.google_jobs_cache_dir = Path(tmp)
            self.assertIsNone(main.read_google_jobs_cache(cfg, "AI Engineer"))
            items = [{"title": "AI Engineer"}]
            main.write_google_jobs_cache(cfg, "AI Engineer", items)
            self.assertEqual(main.read_google_jobs_cache(cfg, "AI Engineer"), items)
            self.assertIsNone(main.read_google_jobs_cache(cfg, "Data Analyst"))


class GoogleFormTests(unittest.TestCase):
    def test_recognises_form_hosts(self):
        for url in (
            "https://forms.gle/abc123XYZ",
            "https://docs.google.com/forms/d/e/1FAIpQLSf/viewform",
            "https://forms.google.com/forms/d/e/abc/viewform",
        ):
            self.assertTrue(main.is_google_form_url(url), url)

    def test_rejects_other_google_urls(self):
        for url in (
            "https://www.google.com/search?q=jobs",
            "https://docs.google.com/document/d/abc/edit",
            "https://www.google.com/about/careers/applications/jobs/results/1",
            "",
        ):
            self.assertFalse(main.is_google_form_url(url), url)

    def test_extracts_form_from_html_and_plain_text(self):
        html = (
            '<p>Apply here: <a href="https://forms.gle/abc123">form</a></p>'
        )
        self.assertEqual(
            main.extract_google_form_url(html), "https://forms.gle/abc123"
        )
        self.assertEqual(
            main.extract_google_form_url(
                "Fill this: https://docs.google.com/forms/d/e/XYZ/viewform?usp=sf_link"
            ),
            "https://docs.google.com/forms/d/e/XYZ/viewform?usp=sf_link",
        )

    def test_extraction_unescapes_entities_and_trims_punctuation(self):
        html = (
            'see <a href="https://docs.google.com/forms/d/e/ABC/viewform?a=1&amp;b=2">'
            "apply</a>."
        )
        self.assertEqual(
            main.extract_google_form_url(html),
            "https://docs.google.com/forms/d/e/ABC/viewform?a=1&b=2",
        )
        self.assertEqual(
            main.extract_google_form_url("(https://forms.gle/paren)"),
            "https://forms.gle/paren",
        )

    def test_no_form_returns_empty(self):
        self.assertEqual(main.extract_google_form_url(None), "")
        self.assertEqual(main.extract_google_form_url("no links here"), "")

    def test_pick_apply_url_prefers_employer_then_form_then_aggregator(self):
        employer = {"title": "Careers", "link": "https://acme.com/careers/1"}
        form = {"title": "Form", "link": "https://forms.gle/abc"}
        repost = {"title": "LinkedIn", "link": "https://www.linkedin.com/jobs/1"}
        self.assertEqual(
            main.pick_apply_url([repost, form, employer]),
            "https://acme.com/careers/1",
        )
        self.assertEqual(main.pick_apply_url([repost, form]), "https://forms.gle/abc")
        self.assertEqual(main.pick_apply_url([repost]), "https://www.linkedin.com/jobs/1")
        # A Google panel URL is never an apply link.
        self.assertEqual(
            main.pick_apply_url([{"link": "https://www.google.com/goto?url=x"}]), ""
        )

    def test_google_jobs_row_uses_form_when_nothing_else_exists(self):
        item = {
            "id": "form1",
            "title": "AI Engineer",
            "company": "Acme",
            "location": "Bengaluru, India",
            "link": "https://www.google.com/search?htidocid=form1",
            "description": "Apply: https://forms.gle/abc123",
            "apply_links": [],
        }
        job = main.google_jobs_result_to_job(item, "u", main.now_utc())
        self.assertEqual(job.form_url, "https://forms.gle/abc123")
        self.assertEqual(job.apply_url, "https://forms.gle/abc123")

    def test_detect_form_url_fills_a_blank_apply_link(self):
        job = make_job(
            description="Apply through https://docs.google.com/forms/d/e/ABC/viewform",
            apply_url="",
        )
        main.detect_form_url(job)
        self.assertEqual(
            job.form_url, "https://docs.google.com/forms/d/e/ABC/viewform"
        )
        self.assertEqual(job.apply_url, job.form_url)

    def test_detect_form_url_never_overwrites_a_real_apply_link(self):
        job = make_job(description="https://forms.gle/abc", apply_url="https://acme.com/a")
        main.detect_form_url(job)
        self.assertEqual(job.form_url, "https://forms.gle/abc")
        self.assertEqual(job.apply_url, "https://acme.com/a")

    def test_google_form_is_a_column_and_a_row_value(self):
        self.assertIn("GOOGLE FORM", main.CSV_COLUMNS)
        self.assertIn("GOOGLE FORM", main.URL_COLUMNS)
        job = make_job(form_url="https://forms.gle/abc")
        row = job.as_row()
        self.assertEqual(row["GOOGLE FORM"], "https://forms.gle/abc")
        self.assertEqual(set(row), set(main.CSV_COLUMNS))

    def test_apply_list_writes_form_only_rows(self):
        jobs = [
            make_job(
                title="AI Engineer",
                apply_url="",
                form_url="https://forms.gle/abc",
                posted_date="2026-11-01",
            )
        ]
        with tempfile.TemporaryDirectory() as tmp:
            path = main.write_apply_list(Path(tmp) / "apply.csv", jobs)
            with path.open(encoding="utf-8-sig", newline="") as handle:
                rows = list(csv.DictReader(handle))
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["GOOGLE FORM"], "https://forms.gle/abc")


JOBFOUND_FEED = """<?xml version="1.0" encoding="UTF-8"?>
<feed xmlns="http://www.w3.org/2005/Atom">
  <title>Jobfound - Latest Job Opportunities</title>
  <entry>
    <id>urn:jobfound:job:6af056a2003dcf710c7d</id>
    <title type="text">AI Engineer</title>
    <link href="https://jobfound.org/job/acme-ai-engineer-bengaluru-india-8-november-2026" rel="alternate" type="text/html"/>
    <link href="https://careers.acme.com/job/42?feedId=1&amp;source=jobfound.org" rel="related" title="Apply"/>
    <updated>2026-11-08T11:01:54.752Z</updated>
    <published>2026-11-08T11:01:54.752Z</published>
    <author><name>Acme</name></author>
    <content type="html"><![CDATA[
      <p>Build models. Apply via <a href="https://forms.gle/form42">this form</a>.</p>
    ]]></content>
    <category term="Internship" label="Job Type: Internship"/>
    <category term="location:India" label="Location: India"/>
    <category term="experience:entry" label="Entry Level"/>
  </entry>
  <entry>
    <id>urn:jobfound:job:noapply</id>
    <title type="text">Data Analyst</title>
    <link href="https://jobfound.org/job/globex-data-analyst" rel="alternate" type="text/html"/>
    <published>2026-11-07T10:00:00Z</published>
    <author><name>Globex</name></author>
    <summary type="text">Remote role, no direct link.</summary>
    <category term="location:Global Remote" label="Location: Global Remote"/>
  </entry>
</feed>
"""


class JobfoundFeedTests(unittest.TestCase):
    def test_parses_entries_and_categories(self):
        jobs = main.parse_jobfound_feed(JOBFOUND_FEED)
        self.assertEqual(len(jobs), 2)

        first = jobs[0]
        self.assertEqual(first.site, "jobfound")
        self.assertEqual(first.title, "AI Engineer")
        self.assertEqual(first.company, "Acme")
        self.assertEqual(first.location_raw, "India")
        self.assertEqual(first.employment_type, "Internship")
        self.assertEqual(first.posted_date, "2026-11-08")
        self.assertEqual(first.job_id, "6af056a2003dcf710c7d")
        self.assertEqual(
            first.job_url, "https://jobfound.org/job/acme-ai-engineer-bengaluru-india-8-november-2026"
        )
        self.assertEqual(first.city_hint, "Bengaluru")
        # The referral tag is gone, the employer's own params are kept.
        self.assertEqual(first.apply_url, "https://careers.acme.com/job/42?feedId=1")
        self.assertEqual(first.form_url, "https://forms.gle/form42")
        self.assertIn("Build models.", first.description)

    def test_missing_apply_link_falls_back_to_the_jobfound_page(self):
        job = main.parse_jobfound_feed(JOBFOUND_FEED)[1]
        self.assertEqual(job.location_raw, "Global Remote")
        self.assertEqual(job.apply_url, "https://jobfound.org/job/globex-data-analyst")
        self.assertEqual(job.job_url, job.apply_url)
        self.assertEqual(job.form_url, "")
        self.assertEqual(job.employment_type, "")

    def test_invalid_xml_returns_no_rows(self):
        self.assertEqual(main.parse_jobfound_feed("<html>not a feed"), [])

    def test_tracking_tags_are_stripped_everywhere(self):
        self.assertEqual(
            main.strip_jobfound_tracking(
                "https://jobs.example.com/a?gh_src=jobfound.org&x=1"
            ),
            "https://jobs.example.com/a?x=1",
        )
        self.assertEqual(
            main.strip_jobfound_tracking(
                "https://jobs.example.com/a?source=jobfound.org"
            ),
            "https://jobs.example.com/a",
        )
        # Unrelated params are untouched, byte for byte.
        self.assertEqual(
            main.strip_jobfound_tracking("https://jobs.example.com/a?x=1&y=2"),
            "https://jobs.example.com/a?x=1&y=2",
        )

    def test_jobfound_is_a_registered_source(self):
        self.assertIn("jobfound", main.SEED_BOARDS)
        self.assertIn("feed", main.SEED_BOARDS["jobfound"])
        self.assertIn(
            "zendesk.wd1.myworkdayjobs.com/zendesk", main.SEED_BOARDS["workday"]
        )
        self.assertIn(
            "jobfound",
            main.Config().sites,
        )


if __name__ == "__main__":
    unittest.main(verbosity=2)

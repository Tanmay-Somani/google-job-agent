"""Offline tests for Phase 5 normalization and canonical dedupe."""
from __future__ import annotations

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import main
from cache_db import job_fingerprint
from filters import dedupe
from models import Job
from normalize import (
    canonical_dedupe_key, canonicalize_url, dedupe_jobs,
    normalize_compare_key, normalize_job_fields, normalize_text,
)
from resolve import canonicalize_url as resolved_canonicalize_url


def make_job(**kwargs) -> Job:
    base = {"site": "greenhouse", "title": "AI Engineer", "company": "Acme"}
    base.update(kwargs)
    return Job(**base)


class CanonicalUrlTests(unittest.TestCase):
    def test_tracking_params_fragment_and_host_case(self):
        a = "https://Job-Boards.Greenhouse.IO:443/acme/jobs/1?utm_source=x&gh_jid=1&ref=mail#apply"
        b = "https://job-boards.greenhouse.io/acme/jobs/1?gh_jid=1"
        self.assertEqual(canonicalize_url(a), b)
        self.assertIs(resolved_canonicalize_url, canonicalize_url)

    def test_non_http_and_custom_port(self):
        self.assertEqual(canonicalize_url("mailto:jobs@acme.com"), "mailto:jobs@acme.com")
        self.assertEqual(
            canonicalize_url("https://example.com:8443/jobs/?b=2&a=1"),
            "https://example.com:8443/jobs?a=1&b=2",
        )


class IdentityTests(unittest.TestCase):
    def test_text_helpers(self):
        self.assertEqual(normalize_text("  AI   Engineer \n"), "AI Engineer")
        self.assertEqual(normalize_compare_key("AI/ML - Engineer!"), "ai ml engineer")

    def test_canonical_url_dedupe_key_ignores_tracking(self):
        a = make_job(apply_url="https://acme.com/jobs/1?utm_source=mail&ref=x")
        b = make_job(job_id="999", apply_url="https://ACME.com/jobs/1")
        self.assertEqual(a.dedupe_key(), b.dedupe_key())
        self.assertEqual(len(dedupe_jobs([a, b])), 1)
        self.assertEqual(len(main.dedupe([a, b])), 1)

    def test_form_url_fallback_and_id_fallback(self):
        form_a = make_job(apply_url="", form_url="https://forms.gle/abc?utm_source=x")
        form_b = make_job(job_id="2", apply_url="", form_url="https://forms.gle/abc")
        self.assertEqual(form_a.dedupe_key(), form_b.dedupe_key())
        id_a = make_job(apply_url="", form_url="", site="lever", job_id="ABC")
        id_b = make_job(apply_url="", form_url="", site="LEVER", job_id="abc", title="Other")
        self.assertEqual(id_a.dedupe_key(), id_b.dedupe_key())
        other_site = make_job(apply_url="", form_url="", site="ashby", job_id="ABC")
        self.assertNotEqual(id_a.dedupe_key(), other_site.dedupe_key())

    def test_blank_identity_rows_are_all_kept(self):
        jobs = [make_job(site="", title="", job_id="", apply_url="", form_url="") for _ in range(2)]
        self.assertEqual(len(dedupe_jobs(jobs)), 2)
        self.assertEqual(canonical_dedupe_key(), "")

    def test_dedupe_does_not_mutate_input_rows(self):
        url = "https://acme.com/jobs/1?utm_source=x"
        job = make_job(apply_url=url)
        dedupe_jobs([job])
        self.assertEqual(job.apply_url, url)
        self.assertEqual(job.canonical_apply_url(), "https://acme.com/jobs/1")
        self.assertEqual(job.canonical_job_url(), "")

    def test_fingerprint_stable_under_tracking_and_case(self):
        a = job_fingerprint("greenhouse", "", "https://acme.com/jobs/1?utm_source=x")
        b = job_fingerprint("greenhouse", "", "https://ACME.com/jobs/1")
        self.assertEqual(a, b)
        self.assertNotEqual(a, job_fingerprint("greenhouse", "1"))


class NormalizeFieldsTests(unittest.TestCase):
    def test_strips_text_without_rewriting_urls(self):
        job = make_job(
            title="  AI Engineer  ",
            company=" Acme ",
            apply_url="  https://acme.com/jobs/1?utm_source=x  ",
        )
        normalize_job_fields([job])
        self.assertEqual(job.title, "AI Engineer")
        self.assertEqual(job.company, "Acme")
        self.assertEqual(job.apply_url, "https://acme.com/jobs/1?utm_source=x")
        self.assertEqual(
            job.content_key(),
            make_job(title="AI Engineer", company="Acme").content_key(),
        )


if __name__ == "__main__":
    unittest.main()

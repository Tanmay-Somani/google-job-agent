"""Offline tests for the Tier 1 sources and the Tier 3.1 delta state.

Every adapter is fed a canned payload through a fake client, so the suite
never touches the network.
"""

import contextlib
import io
import json
import sys
import tempfile
import unittest
from pathlib import Path

import requests

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import main  # noqa: E402
from cache_db import StateStore, content_key  # noqa: E402


class FakeClient:
    """The small slice of Client that the adapters actually use."""

    def __init__(self, cfg=None, json_map=None, text_map=None):
        self.cfg = cfg or main.Config()
        self.json_map = json_map or {}
        self.text_map = text_map or {}

    def get_json_cached(self, url):
        return self.json_map[url]

    def get_json(self, url):
        return self.json_map[url]

    def get_text_cached(self, url):
        return self.text_map[url]

    def get_text(self, url):
        return self.text_map[url]


def make_job(**kwargs):
    base = dict(
        site="greenhouse",
        title="AI Engineer",
        company="Acme",
        location_raw="Pune, India",
        job_id="1",
        job_url="https://example.com/1",
        apply_url="https://example.com/1/apply",
        board="acme",
    )
    base.update(kwargs)
    return main.Job(**base)


class AtsAdapterTests(unittest.TestCase):
    def test_smartrecruiters_merges_the_detail_description(self):
        cfg = main.Config()
        cfg.titles = ["AI Engineer"]
        base = "https://api.smartrecruiters.com/v1/companies/acme"
        client = FakeClient(cfg, json_map={
            base + "/postings?limit=100": {
                "content": [{
                    "id": "123",
                    "name": "AI Engineer",
                    "company": {"name": "Acme"},
                    "location": {"city": "Pune", "region": "MH", "country": "in"},
                    "releasedDate": "2026-01-02T00:00:00.000Z",
                    "typeOfEmployment": {"label": "Full-time"},
                }]
            },
            base + "/postings/123": {
                "postingUrl": "https://jobs.smartrecruiters.com/acme/123",
                "applyUrl": "https://jobs.smartrecruiters.com/acme/123/apply",
                "jobAd": {"sections": {"jobDescription": {"text": "<p>Build AI</p>"}}},
            },
        })
        jobs = main.fetch_smartrecruiters(client, "acme", cfg)
        self.assertEqual(len(jobs), 1)
        self.assertEqual(jobs[0].site, "smartrecruiters")
        self.assertEqual(jobs[0].board, "acme")
        self.assertEqual(jobs[0].location_raw, "Pune, MH, in")
        self.assertIn("Build AI", jobs[0].description)
        self.assertTrue(jobs[0].apply_url.endswith("/apply"))

    def test_workable_maps_locations_and_dates(self):
        url = "https://apply.workable.com/api/v1/widget/accounts/acme?details=true"
        client = FakeClient(json_map={url: {
            "name": "Acme",
            "jobs": [{
                "title": "ML Engineer",
                "shortcode": "X1",
                "url": "https://apply.workable.com/j/X1",
                "application_url": "https://apply.workable.com/j/X1/apply",
                "published_on": "2026-01-02",
                "locations": [{"city": "Pune", "region": "MH", "country": "India"}],
                "description": "<p>Build ML</p>",
                "telecommuting": False,
                "employment_type": "Full-time",
            }],
        }})
        jobs = main.fetch_workable(client, "acme")
        self.assertEqual(len(jobs), 1)
        self.assertEqual(jobs[0].company, "Acme")
        self.assertEqual(jobs[0].job_id, "X1")
        self.assertEqual(jobs[0].posted_date, "2026-01-02")
        self.assertIn("Build ML", jobs[0].description)

    def test_recruitee_parses_the_utc_suffix(self):
        url = "https://acme.recruitee.com/api/offers/"
        client = FakeClient(json_map={url: {"offers": [{
            "id": 7,
            "title": "Data Scientist",
            "company_name": "Acme",
            "locations": [{"name": "Pune"}],
            "published_at": "2026-01-02 10:00:00 UTC",
            "careers_url": "https://acme.recruitee.com/o/data-scientist",
            "description": "<p>Model things</p>",
        }]}})
        jobs = main.fetch_recruitee(client, "acme")
        self.assertEqual(len(jobs), 1)
        self.assertEqual(jobs[0].posted_date, "2026-01-02")
        self.assertEqual(jobs[0].location_raw, "Pune")

    def test_teamtailor_reads_the_json_feed(self):
        url = "https://acme.teamtailor.com/jobs.json"
        client = FakeClient(json_map={url: {"items": [{
            "id": "tt1",
            "title": "AI Engineer",
            "url": "https://acme.teamtailor.com/jobs/tt1",
            "date_published": "2026-01-02T00:00:00Z",
            "content_html": "<p>Build AI</p>",
            "_jobposting": {
                "hiringOrganization": {"name": "Acme"},
                "jobLocation": {"address": {
                    "addressLocality": "Pune", "addressCountry": "IN",
                }},
                "employmentType": "FULL_TIME",
            },
        }]}})
        jobs = main.fetch_teamtailor(client, "acme")
        self.assertEqual(len(jobs), 1)
        self.assertEqual(jobs[0].company, "Acme")
        self.assertEqual(jobs[0].location_raw, "Pune, IN")
        self.assertIn("Build AI", jobs[0].description)

    def test_breezy_reads_the_public_json(self):
        url = "https://acme.breezy.hr/json"
        client = FakeClient(json_map={url: [{
            "id": "b1",
            "name": "AI Engineer",
            "url": "https://acme.breezy.hr/p/b1",
            "published_date": "2026-01-02T00:00:00Z",
            "location": {
                "name": "Pune, MH",
                "city": "Pune",
                "is_remote": False,
                "country": {"name": "India"},
                "state": {"name": "MH"},
            },
            "company": {"name": "Acme"},
            "type": {"name": "Full-Time"},
        }]})
        jobs = main.fetch_breezy(client, "acme")
        self.assertEqual(len(jobs), 1)
        self.assertEqual(jobs[0].company, "Acme")
        self.assertEqual(jobs[0].location_raw, "Pune, MH")
        self.assertEqual(jobs[0].employment_type, "Full-Time")

    def test_jibe_reads_the_public_api_and_the_employer_apply_url(self):
        url = "https://jobs.acme.com/api/jobs?limit=100&page=1&country=India"
        client = FakeClient(json_map={url: {
            "totalCount": 1,
            "jobs": [{"data": {
                "slug": "42",
                "req_id": "42",
                "language": "en-us",
                "title": "AI Engineer",
                "description": "<p>Build AI</p>",
                "qualifications": "<p>Python</p>",
                "city": "Gurgaon",
                "state": "Haryana",
                "country": "India",
                "country_code": "IN",
                "full_location": "Gurgaon, India",
                "location_type": "LAT_LNG",
                "tags1": ["Regular"],
                "tags2": ["Yes"],
                "posted_date": "2026-11-10T01:48:00+0000",
                "update_date": "2026-11-13T10:48:50+0000",
                "apply_url": "https://careers.acme.icims.com/jobs/42/login",
                "hiring_organization": "Acme Technologies",
                "meta_data": {
                    "canonical_url": "https://jobs.acme.com/jobs/42?lang=en-us",
                },
            }}],
        }})
        jobs = main.fetch_jibe(client, "jobs.acme.com", main.Config())
        self.assertEqual(len(jobs), 1)
        self.assertEqual(jobs[0].site, "jibe")
        self.assertEqual(jobs[0].board, "jobs.acme.com")
        self.assertEqual(jobs[0].job_id, "42")
        self.assertEqual(jobs[0].company, "Acme Technologies")
        self.assertEqual(jobs[0].location_raw, "Gurgaon, India, Remote")
        self.assertEqual(jobs[0].posted_date, "2026-11-10")
        self.assertEqual(jobs[0].employment_type, "Regular")
        self.assertTrue(jobs[0].apply_url.endswith("/jobs/42/login"))
        self.assertEqual(
            jobs[0].job_url, "https://jobs.acme.com/jobs/42?lang=en-us"
        )
        self.assertIn("Build AI", jobs[0].description)

    def test_jibe_host_accepts_a_pasted_job_url(self):
        self.assertEqual(
            main.jibe_host(
                "https://jobs.keysight.com/external/jobs/56452?lang=en-us"
            ),
            "jobs.keysight.com",
        )
        self.assertEqual(main.jibe_host("Jobs.Keysight.com/"), "jobs.keysight.com")

    def test_jibe_falls_back_to_the_unfiltered_board(self):
        url = "https://jobs.acme.com/api/jobs?limit=100&page=1"
        client = FakeClient(json_map={url: {
            "totalCount": 1,
            "jobs": [{"data": {
                "slug": "7",
                "req_id": "7",
                "title": "AI Engineer",
                "city": "Austin",
                "country": "United States",
                "full_location": "Austin, United States",
                "apply_url": "https://careers.acme.icims.com/jobs/7/login",
                "meta_data": {"canonical_url": "https://jobs.acme.com/jobs/7"},
            }}],
        }})
        # The fake has no ?country=India entry, so the first request fails and
        # the adapter retries the plain listing.
        jobs = main.fetch_jibe(client, "jobs.acme.com", main.Config())
        self.assertEqual(len(jobs), 1)
        self.assertEqual(jobs[0].job_id, "7")

    def test_jibe_merges_us_rows_when_visa_friendly_is_on(self):
        india_url = "https://jobs.acme.com/api/jobs?limit=100&page=1&country=India"
        all_url = "https://jobs.acme.com/api/jobs?limit=100&page=1"
        india_job = {
            "slug": "1",
            "req_id": "1",
            "title": "AI Engineer",
            "full_location": "Pune, India",
        }
        us_job = {
            "slug": "2",
            "req_id": "2",
            "title": "AI Engineer",
            "full_location": "Austin, United States",
        }
        client = FakeClient(json_map={
            india_url: {"totalCount": 1, "jobs": [{"data": india_job}]},
            # The unfiltered pass repeats the India row and adds the US one.
            all_url: {"totalCount": 2, "jobs": [{"data": india_job}, {"data": us_job}]},
        })
        cfg = main.Config()
        cfg.us_visa_friendly = True

        jobs = main.fetch_jibe(client, "jobs.acme.com", cfg)
        self.assertEqual({job.job_id for job in jobs}, {"1", "2"})


def binary_page(*chunks: str) -> str:
    """Wrap RSC flight text in the ``self.__next_f.push`` scripts Binary emits."""
    return "\n".join(
        "<script>self.__next_f.push([1," + json.dumps(chunk) + "])</script>"
        for chunk in chunks
    )


class BinaryAdapterTests(unittest.TestCase):
    def _client(self, text_map):
        return FakeClient(text_map=text_map)

    def test_public_page_lists_forms_and_skips_closed_ones(self):
        page_url = "https://binary.so/acme"
        open_url = "https://binary.so/ABC123"
        closed_url = "https://binary.so/DEF456"

        initial = {
            "pageName": "Acme",
            "forms": [
                {
                    "identifier": "ABC123",
                    "title": "AI Engineer",
                    "locations": ["Bengaluru"],
                    "createdTime": "2026-01-02T00:00:00.000Z",
                },
                {
                    "identifier": "DEF456",
                    "title": "Closed Role",
                    "locations": ["Bengaluru"],
                    "createdTime": "2026-01-02T00:00:00.000Z",
                },
            ],
        }
        description = "<p>Build AI with Python</p>"
        open_detail = (
            '{"id":"ABC123","name":"AI Engineer","status":"PUBLISHED",'
            '"createdTimestamp":"2026-01-02T00:00:00.000Z",'
            '"publishedTimestamp":"2026-01-03T00:00:00.000Z",'
            '"locations":["Bengaluru"],"description":"$48"}'
            f"\n48:T{len(description):x},{description}"
        )
        closed_detail = (
            '{"id":"DEF456","name":"Closed Role","status":"CLOSED",'
            '"createdTimestamp":"2026-01-02T00:00:00.000Z",'
            '"publishedTimestamp":"2026-01-03T00:00:00.000Z",'
            '"locations":["Bengaluru"],"description":"$49"}'
            f"\n49:T{len('<p>Gone</p>'):x},<p>Gone</p>"
        )

        client = self._client({
            page_url: binary_page('{"initialData":' + json.dumps(initial) + "}"),
            open_url: binary_page(open_detail),
            closed_url: binary_page(closed_detail),
        })
        jobs = main.fetch_binary(client, "acme", main.Config())

        self.assertEqual(len(jobs), 1)
        job = jobs[0]
        self.assertEqual(job.site, "binary")
        self.assertEqual(job.board, "acme")
        self.assertEqual(job.company, "Acme")
        self.assertEqual(job.title, "AI Engineer")
        self.assertEqual(job.job_id, "ABC123")
        self.assertEqual(job.location_raw, "Bengaluru")
        self.assertEqual(job.posted_date, "2026-01-03")
        self.assertEqual(job.job_url, open_url)
        self.assertEqual(job.apply_url, open_url)
        self.assertEqual(job.source_page, page_url)
        self.assertIn("Build AI with Python", job.description)

    def test_missing_initial_data_raises_for_an_unknown_handle(self):
        client = self._client(
            {"https://binary.so/nope": binary_page('{"something":"else"}')}
        )
        with self.assertRaises(ValueError):
            main.fetch_binary(client, "nope", main.Config())

    def test_detail_failure_keeps_the_listing_row(self):
        page_url = "https://binary.so/acme"
        job_url = "https://binary.so/ABC123"
        initial = {
            "pageName": "Acme",
            "forms": [{
                "identifier": "ABC123",
                "title": "AI Engineer",
                "locations": ["Pune"],
                "createdTime": "2026-01-02T00:00:00.000Z",
            }],
        }
        client = self._client({
            page_url: binary_page('{"initialData":' + json.dumps(initial) + "}"),
        })
        jobs = main.fetch_binary(client, "acme", main.Config())
        self.assertEqual(len(jobs), 1)
        self.assertEqual(jobs[0].posted_date, "2026-01-02")
        self.assertEqual(jobs[0].description, "")

    def test_flight_row_resolves_the_description_reference(self):
        text = '{"description":"$48"}\n48:T3,<p>x</p>'
        self.assertEqual(main._binary_flight_row(text, "$48"), "<p>")
        self.assertEqual(main._binary_flight_row(text, "plain text"), "plain text")
        self.assertEqual(main._binary_flight_row(text, "$99"), "")

    def test_missing_location_reference_becomes_empty_not_characters(self):
        page_url = "https://binary.so/acme"
        job_url = "https://binary.so/ABC123"
        initial = {
            "pageName": "Acme",
            "forms": [{
                "identifier": "ABC123",
                "title": "AI Engineer",
                "locations": "$undefined",
                "createdTime": "2026-01-02T00:00:00.000Z",
            }],
        }
        detail = (
            '{"id":"ABC123","name":"AI Engineer","status":"PUBLISHED",'
            '"createdTimestamp":"2026-01-02T00:00:00.000Z",'
            '"locations":"$undefined","description":"$48"}'
            f"\n48:T3,<p>"
        )
        client = self._client({
            page_url: binary_page('{"initialData":' + json.dumps(initial) + "}"),
            job_url: binary_page(detail),
        })
        jobs = main.fetch_binary(client, "acme", main.Config())
        self.assertEqual(len(jobs), 1)
        self.assertEqual(jobs[0].location_raw, "")


class FeedAdapterTests(unittest.TestCase):
    def test_remotive(self):
        url = "https://remotive.com/api/remote-jobs?limit=200"
        client = FakeClient(json_map={url: {"jobs": [{
            "id": 1,
            "title": "AI Engineer",
            "company_name": "Acme",
            "candidate_required_location": "India",
            "publication_date": "2026-01-02T00:00:00Z",
            "url": "https://remotive.com/jobs/1",
            "description": "<p>Build AI</p>",
            "job_type": "full_time",
        }]}})
        jobs = main.fetch_remotive(client)
        self.assertEqual(len(jobs), 1)
        self.assertEqual(jobs[0].site, "remotive")
        self.assertEqual(jobs[0].board, "feed")
        self.assertIn("Build AI", jobs[0].description)

    def test_remoteok_skips_the_legal_notice(self):
        url = "https://remoteok.com/api"
        client = FakeClient(json_map={url: [
            {"legal": "Please link back"},
            {
                "id": "2", "position": "ML Engineer", "company": "Acme",
                "date": "2026-01-02T00:00:00Z", "url": "https://remoteok.com/2",
                "description": "<p>Build ML</p>", "location": "India",
            },
        ]})
        jobs = main.fetch_remoteok(client)
        self.assertEqual(len(jobs), 1)
        self.assertEqual(jobs[0].title, "ML Engineer")

    def test_arbeitnow_parses_epoch_dates(self):
        url = "https://www.arbeitnow.com/api/job-board-api"
        client = FakeClient(json_map={url: {"data": [{
            "slug": "ai-engineer-1",
            "title": "AI Engineer",
            "company_name": "Acme",
            "location": "Pune",
            "created_at": 1767312000,
            "url": "https://arbeitnow.com/view/1",
            "description": "<p>Build AI</p>",
            "job_types": ["full-time"],
            "remote": False,
        }]}})
        jobs = main.fetch_arbeitnow(client)
        self.assertEqual(len(jobs), 1)
        self.assertTrue(jobs[0].posted_date)
        self.assertEqual(jobs[0].employment_type, "full-time")

    def test_weworkremotely_splits_company_from_title(self):
        url = "https://weworkremotely.com/remote-jobs.rss"
        body = """<rss><channel><item>
          <title>Acme: AI Engineer</title>
          <region>India</region><type>Full-Time</type>
          <description><![CDATA[<p>Build AI</p>]]></description>
          <pubDate>Mon, 05 Jan 2026 10:00:00 +0000</pubDate>
          <guid>https://weworkremotely.com/x</guid>
          <link>https://weworkremotely.com/x</link>
        </item></channel></rss>"""
        client = FakeClient(text_map={url: body})
        jobs = main.fetch_weworkremotely(client)
        self.assertEqual(len(jobs), 1)
        self.assertEqual(jobs[0].company, "Acme")
        self.assertEqual(jobs[0].title, "AI Engineer")
        self.assertEqual(jobs[0].posted_date, "2026-01-05")

    def test_himalayas_uses_the_custom_namespace(self):
        url = "https://himalayas.app/jobs/rss"
        body = """<rss xmlns:himalayas="https://himalayas.app/ns/jobs"
             xmlns:content="http://purl.org/rss/1.0/modules/content/"><channel><item>
          <title>AI Engineer</title>
          <link>https://himalayas.app/jobs/1</link>
          <guid>https://himalayas.app/jobs/1</guid>
          <pubDate>Mon, 05 Jan 2026 10:00:00 +0000</pubDate>
          <himalayas:companyName>Acme</himalayas:companyName>
          <himalayas:locationRestriction>India</himalayas:locationRestriction>
          <content:encoded><![CDATA[<p>Build AI</p>]]></content:encoded>
        </item></channel></rss>"""
        client = FakeClient(text_map={url: body})
        jobs = main.fetch_himalayas(client)
        self.assertEqual(len(jobs), 1)
        self.assertEqual(jobs[0].company, "Acme")
        self.assertEqual(jobs[0].location_raw, "India")


class InternshalaTests(unittest.TestCase):
    CARD = """
    <div class="individual_internship" internshipid="42" employment_type="job"
         data-href="/job/detail/ai-engineer-at-acme42">
      <h2 class="job-internship-name"><a class="job-title-href">AI Engineer</a></h2>
      <p class="company-name">Acme</p>
      <div class="locations"><a>Bangalore</a></div>
      <span class="stipend">Rs 20,000 /month</span>
      <div class="about_job"><div class="text">Build AI</div></div>
      <div class="job_skills"><div class="job_skill">Python</div></div>
      <div class="color-labels"><span>2 days ago</span></div>
      <div class="status-li"><span>Fresher Job</span></div>
    </div>
    """

    def test_parses_cards_and_marks_them_indian(self):
        cfg = main.Config()
        cfg.titles = ["AI Engineer"]
        cfg.query_titles = list(cfg.titles)
        cfg.max_internshala_queries = 1
        url = "https://internshala.com/jobs/keywords-ai-engineer"
        client = FakeClient(cfg, text_map={url: "<html><body>" + self.CARD + "</body></html>"})
        jobs = main.fetch_internshala(client, "feed", cfg)
        self.assertEqual(len(jobs), 1)
        self.assertEqual(jobs[0].site, "internshala")
        self.assertEqual(jobs[0].job_id, "42")
        self.assertEqual(jobs[0].country_hint, "IN")
        self.assertIn("India", jobs[0].location_raw)
        self.assertIn("Build AI", jobs[0].description)
        self.assertIn("Python", jobs[0].description)


class IndiaBoardTests(unittest.TestCase):
    def test_hirist_reads_the_public_api(self):
        cfg = main.Config()
        cfg.titles = ["AI"]
        cfg.query_titles = list(cfg.titles)
        cfg.max_hirist_queries = 1
        url = "https://gladiator.hirist.tech/job/search?query=AI&page=0&size=30"
        client = FakeClient(cfg, json_map={url: {"data": [{
            "id": 1681375,
            "title": "Capgemini - AI/ML Engineer",
            "jobdesignation": "AI/ML Engineer",
            "jobDetailUrl": "https://www.hirist.tech/j/ai-ml-engineer-1681375",
            "createdTimeMs": 1793298600000,
            "min": 1,
            "max": 3,
            "minSal": 6,
            "maxSal": 12,
            "hideSal": 0,
            "workFromHome": 1,
            "locations": [{"id": 5, "name": "Kolkata"}],
            "tags": [{"name": "Python"}, {"name": "PyTorch"}],
            "companyData": {"companyName": "Capgemini"},
        }]}})
        jobs = main.fetch_hirist(client, "feed", cfg)
        self.assertEqual(len(jobs), 1)
        self.assertEqual(jobs[0].site, "hirist")
        self.assertEqual(jobs[0].title, "AI/ML Engineer")
        self.assertEqual(jobs[0].company, "Capgemini")
        self.assertEqual(jobs[0].employment_type, "Remote")
        self.assertEqual(jobs[0].country_hint, "IN")
        self.assertIn("Kolkata, India", jobs[0].location_raw)
        self.assertIn("Python", jobs[0].description)
        self.assertTrue(jobs[0].posted_date)

    def test_cutshort_reads_the_next_data_payload(self):
        cfg = main.Config()
        cfg.titles = ["AI"]
        cfg.query_titles = list(cfg.titles)
        cfg.max_cutshort_pages = 1
        job = {
            "_id": "6a2aa635dec7980d34d9548c",
            "publicUrl": "https://cutshort.io/job/AI-Engineer-P99soft-x",
            "headline": "AI Engineer",
            "locations": ["Hyderabad"],
            "companyDetails": {"name": "P99soft"},
            "allSkills": ["Python", "LangChain"],
            "roleTypes": ["full_time"],
            "remoteType": "remote_not_okay",
            "salaryRangeText": "₹10L - ₹15L / yr",
            "sanitizedComment": "<p>Build AI</p>",
            "jobFactSummary": {
                "experience": "1 - 3 years",
                "postedDate": "2026-11-02T17:26:42.688Z",
                "postedDateLabel": "Posted 2 Nov 2026",
            },
        }
        payload = {"props": {"pageProps": {"dehydratedState": {"queries": [
            {"state": {"data": {"data": {"pageData": {"jobs": [job]}}}}}
        ]}}}}
        body = (
            '<html><script id="__NEXT_DATA__" type="application/json">'
            + json.dumps(payload)
            + "</script></html>"
        )
        url = "https://cutshort.io/jobs/artificial-intelligence-ai-jobs"
        client = FakeClient(cfg, text_map={url: body})
        jobs = main.fetch_cutshort(client, "feed", cfg)
        self.assertEqual(len(jobs), 1)
        self.assertEqual(jobs[0].site, "cutshort")
        self.assertEqual(jobs[0].company, "P99soft")
        self.assertEqual(jobs[0].country_hint, "IN")
        self.assertIn("Hyderabad, India", jobs[0].location_raw)
        self.assertIn("Build AI", jobs[0].description)
        self.assertIn("Python", jobs[0].description)
        self.assertEqual(jobs[0].posted_date, "2026-11-02")
        self.assertIn("On-site", jobs[0].employment_type)

    def test_cutshort_slug_picker_maps_titles(self):
        slugs = main.cutshort_slugs(
            ["Data Engineer", "Machine Learning", "Computer Vision"], 3
        )
        self.assertEqual(slugs, [
            "data-engineering-jobs",
            "machine-learning-ml-jobs",
            "computer-vision-jobs",
        ])

    def test_cutshort_slug_picker_falls_back_to_defaults(self):
        self.assertEqual(
            main.cutshort_slugs(["Astronaut"], 2),
            ["artificial-intelligence-ai-jobs", "machine-learning-ml-jobs"],
        )


class IndiaOnlyFilterTests(unittest.TestCase):
    def setUp(self):
        self.cfg = main.Config()
        self.cfg.titles = ["AI Engineer"]
        self.cfg.locations = ["India", "Remote"]
        self.cfg.matrix = None
        self.cfg.require_location_match = True
        self.cfg.india_only = True
        self.cfg.skip_senior = False
        self.cfg.max_age_days = 0

    def filter_one(self, location, **kwargs):
        return main.enrich_and_filter(
            [make_job(location_raw=location, **kwargs)], self.cfg
        )

    def test_indian_city_without_the_word_india_is_kept(self):
        kept, stats = self.filter_one("Bengaluru, Karnataka")
        self.assertEqual(len(kept), 1)
        self.assertEqual(stats["non_india"], 0)

    def test_canada_and_global_remote_are_dropped(self):
        for location in ("Remote - Canada", "Remote, Global", "Toronto, ON"):
            with self.subTest(location=location):
                kept, stats = self.filter_one(location)
                self.assertEqual(kept, [])
                self.assertEqual(stats["non_india"], 1)

    def test_us_is_counted_separately(self):
        kept, stats = self.filter_one("New York, US Remote")
        self.assertEqual(kept, [])
        self.assertEqual(stats["us_location"], 1)

    def test_us_visa_friendly_is_opt_in(self):
        kept, stats = self.filter_one(
            "New York, NY, USA",
            description="We provide visa sponsorship and H-1B support.",
        )
        self.assertEqual(kept, [])
        self.assertEqual(stats["us_location"], 1)
        self.assertEqual(stats["visa_friendly_us"], 0)

    def test_us_role_with_sponsorship_signal_is_kept_when_opted_in(self):
        self.cfg.us_visa_friendly = True
        kept, stats = self.filter_one(
            "New York, NY, USA",
            description="Visa sponsorship available; OPT and STEM OPT welcome.",
        )
        self.assertEqual(len(kept), 1)
        self.assertEqual(kept[0].matched_location, "US (visa-friendly)")
        self.assertEqual(stats["visa_friendly_us"], 1)
        self.assertEqual(stats["us_location"], 0)

    def test_us_role_without_a_sponsorship_signal_stays_out(self):
        self.cfg.us_visa_friendly = True
        kept, stats = self.filter_one(
            "New York, NY, USA", description="Build backend services in Python."
        )
        self.assertEqual(kept, [])
        self.assertEqual(stats["us_location"], 1)

    def test_an_explicit_no_sponsorship_beats_a_positive_signal(self):
        self.cfg.us_visa_friendly = True
        kept, stats = self.filter_one(
            "New York, NY, USA",
            description=(
                "Visa sponsorship available for the right candidate. "
                "Note: we cannot sponsor applicants who need an H-1B."
            ),
        )
        self.assertEqual(kept, [])
        self.assertEqual(stats["us_location"], 1)

    def test_us_citizens_only_is_not_visa_friendly(self):
        self.cfg.us_visa_friendly = True
        kept, stats = self.filter_one(
            "New York, NY, USA",
            description="H-1B transfer supported. US citizens only.",
        )
        self.assertEqual(kept, [])
        self.assertEqual(stats["us_location"], 1)

    def test_is_us_location_recognises_us_and_rejects_other_countries(self):
        self.assertTrue(main.is_us_location("United States", ""))
        self.assertTrue(main.is_us_location("", "Austin, TX"))
        self.assertFalse(main.is_us_location("Canada", "Toronto, ON"))

    def test_is_visa_friendly_job_reads_title_description_and_location(self):
        positive = make_job(description="Open to sponsorship and OPT candidates.")
        self.assertTrue(main.is_visa_friendly_job(positive))
        negative = make_job(description="No visa sponsorship is provided.")
        self.assertFalse(main.is_visa_friendly_job(negative))
        empty = make_job(description="")
        self.assertFalse(main.is_visa_friendly_job(empty))
        # Lowercase "opt" is an ordinary verb, not the student-visa acronym.
        ordinary = make_job(description="You may opt for a hybrid schedule.")
        self.assertFalse(main.is_visa_friendly_job(ordinary))

    def test_visa_boilerplate_and_hedged_refusals_are_rejected(self):
        anthropic = make_job(description=(
            "Visa sponsorship: We do sponsor visas! However, we aren't able to "
            "successfully sponsor visas for every role and every candidate."
        ))
        self.assertFalse(main.is_visa_friendly_job(anthropic))
        not_guaranteed = make_job(description=(
            "Immigration assistance or visa sponsorship is not guaranteed."
        ))
        self.assertFalse(main.is_visa_friendly_job(not_guaranteed))
        unable = make_job(description=(
            "We are unable to sponsor or take over sponsorship of an employment visa."
        ))
        self.assertFalse(main.is_visa_friendly_job(unable))

    def test_visa_positive_inside_eeo_boilerplate_is_ignored(self):
        eeo = make_job(description=(
            "We are an equal opportunity employer. H-1B sponsorship available."
        ))
        self.assertFalse(main.is_visa_friendly_job(eeo))
        genuine = make_job(
            description="We will sponsor an H-1B transfer for this role."
        )
        self.assertTrue(main.is_visa_friendly_job(genuine))

    def test_india_only_can_be_disabled(self):
        self.cfg.india_only = False
        kept, _ = self.filter_one("Remote, Global")
        self.assertEqual(len(kept), 1)

    def test_dump_includes_us_visa_friendly_rows_only_when_opted_in(self):
        job = make_job(
            title="Backend Developer",
            location_raw="New York, NY, USA",
            description="We offer visa sponsorship and H-1B support.",
        )
        fetched = {"greenhouse": [job]}

        without = main.build_india_remote_dump(fetched, self.cfg)
        self.assertEqual(without, [])

        self.cfg.us_visa_friendly = True
        with_opt_in = main.build_india_remote_dump(fetched, self.cfg)
        self.assertEqual(len(with_opt_in), 1)
        self.assertEqual(with_opt_in[0].title, "Backend Developer")


class DeltaStateTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = StateStore(Path(self.tmp.name) / "state.db")

    def tearDown(self):
        self.store.close()
        self.tmp.cleanup()

    def test_second_run_has_no_new_rows_and_scope_closes_missing_ones(self):
        job = make_job()
        scope = [("greenhouse", "acme")]

        first = self.store.sync_jobs(
            [job.state_entry()], scope, seen_at="2026-01-01T00:00:00Z"
        )
        self.assertEqual(len(first.new), 1)
        self.assertEqual(first.seen, 1)

        second = self.store.sync_jobs(
            [job.state_entry()], scope, seen_at="2026-01-01T00:01:00Z"
        )
        self.assertEqual(second.new, [])
        self.assertEqual(second.closed, [])

        third = self.store.sync_jobs(
            [], scope, seen_at="2026-01-01T00:02:00Z"
        )
        self.assertEqual(third.closed, [first.new[0]])

    def test_a_board_outside_scope_is_never_closed(self):
        job = make_job()
        self.store.sync_jobs([job.state_entry()], [("greenhouse", "acme")])
        result = self.store.sync_jobs([], [])
        self.assertEqual(result.closed, [])
        self.assertEqual(self.store.job_count(open_only=True), 1)

    def test_content_key_ignores_case_and_punctuation(self):
        self.assertEqual(
            content_key("NayePankh  Foundation", "Data-Science"),
            content_key("nayepankh foundation", "Data Science"),
        )
        self.assertEqual(content_key("", "Data Science"), "")

    def test_repost_under_a_new_job_id_is_dropped(self):
        first = make_job(job_id="1")
        self.store.sync_jobs(
            [first.state_entry()],
            [("greenhouse", "acme")],
            seen_at="2026-01-01T00:00:00Z",
        )
        self.store.record_content(
            [first.state_entry()], seen_at="2026-01-01T00:00:00Z"
        )

        relist = make_job(
            job_id="2",
            job_url="https://example.com/2",
            apply_url="https://example.com/2/apply",
        )
        kept, dropped = main.drop_republished([relist], self.store)
        self.assertEqual(kept, [])
        self.assertEqual(dropped, [relist])

    def test_the_same_posting_is_kept_on_later_runs(self):
        first = make_job(job_id="1")
        self.store.sync_jobs(
            [first.state_entry()],
            [("greenhouse", "acme")],
            seen_at="2026-01-01T00:00:00Z",
        )
        self.store.record_content(
            [first.state_entry()], seen_at="2026-01-01T00:00:00Z"
        )

        again = make_job(job_id="1")
        kept, dropped = main.drop_republished([again], self.store)
        self.assertEqual(kept, [again])
        self.assertEqual(dropped, [])

    def test_blank_company_rows_are_never_suppressed(self):
        first = make_job(company="", job_id="1", job_url="https://example.com/1")
        self.store.sync_jobs([first.state_entry()], [])
        self.store.record_content([first.state_entry()])

        second = make_job(company="", job_id="2", job_url="https://example.com/2")
        kept, dropped = main.drop_republished([second], self.store)
        self.assertEqual(kept, [second])
        self.assertEqual(dropped, [])


class WorkdayUnavailableTests(unittest.TestCase):
    """A dead Workday board must fail once, not once per search term."""

    class FailingClient(FakeClient):
        def __init__(self, status):
            super().__init__()
            self.status = status
            self.calls = 0

        def post_json_cached(self, url, payload):
            self.calls += 1
            response = requests.Response()
            response.status_code = self.status
            raise requests.HTTPError(
                f"{self.status} Client Error", response=response
            )

    def _fetch(self, status):
        cfg = main.Config()
        cfg.workday_terms = ["AI", "Machine Learning", "Data Scientist"]
        client = self.FailingClient(status)
        with contextlib.redirect_stdout(io.StringIO()) as captured:
            jobs = main.fetch_workday(
                client, "ey.wd3.myworkdayjobs.com/EYCareers", cfg
            )
        return jobs, client.calls, captured.getvalue()

    def test_422_reports_once_and_stops(self):
        cfg = main.Config()
        cfg.workday_terms = ["AI", "Machine Learning", "Data Scientist"]
        client = self.FailingClient(422)
        with self.assertRaises(RuntimeError) as ctx:
            main.fetch_workday(client, "ey.wd3.myworkdayjobs.com/EYCareers", cfg)
        self.assertEqual(client.calls, 1)
        self.assertIn("422", str(ctx.exception))
        self.assertIn("data centre", str(ctx.exception))

    def test_404_reports_once_and_stops(self):
        cfg = main.Config()
        cfg.workday_terms = ["AI", "Machine Learning", "Data Scientist"]
        client = self.FailingClient(404)
        with self.assertRaises(RuntimeError) as ctx:
            main.fetch_workday(client, "ey.wd3.myworkdayjobs.com/EYCareers", cfg)
        self.assertEqual(client.calls, 1)
        self.assertIn("404", str(ctx.exception))
        self.assertIn("not found", str(ctx.exception))

    def test_a_transient_error_only_skips_that_term(self):
        jobs, calls, output = self._fetch(503)
        self.assertEqual(jobs, [])
        # 503 is not a dead board, so every term is still attempted.
        self.assertEqual(calls, 3)
        self.assertEqual(output.count("unavailable"), 0)



if __name__ == "__main__":
    unittest.main(verbosity=2)
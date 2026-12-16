#!/usr/bin/env python3
"""
Job Board Scraper
=================
Scrapes AI-engineering job listings from several job boards and writes them to
one CSV per site plus a combined Excel workbook.

Sources (all use public, unauthenticated endpoints)
    greenhouse   https://boards-api.greenhouse.io/v1/boards/{board}/jobs
    lever        https://api.lever.co/v0/postings/{board}
    ashby        https://api.ashbyhq.com/posting-api/job-board/{board}
    workday      https://{tenant}.wd*.myworkdayjobs.com/wday/cxs/{tenant}/{site}/jobs
    jobfound     https://jobfound.org/feeds/jobs  (Atom feed, employer apply links)
    internshala  https://internshala.com/jobs/keywords-{term}  (India only)
    hirist       https://gladiator.hirist.tech/job/search  (India only)
    cutshort     https://cutshort.io/jobs/{category}  (India only, Next.js SSR)
    jibe         https://{host}/api/jobs  (Jibe/iCIMS career sites)
    binary       https://binary.so/{handle}  (Binary/apply.so career pages)

Boards come from data/seeds/*.csv and the data/boards.csv cache.

Run
    python main.py                 # full run
    python main.py --quick         # fast smoke test (few boards)
"""

from __future__ import annotations

import argparse
import csv
import hashlib
import html as html_lib
import json
import math
import os
import re
import sys
import random
import threading
import time
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Any, Iterable
from urllib.parse import parse_qs, quote, unquote, urlparse, urlsplit, urlunsplit
from urllib import robotparser

import requests
from bs4 import BeautifulSoup
from openpyxl import Workbook
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter
from requests.adapters import HTTPAdapter
from rich import box
from rich.console import Console
from rich.panel import Panel
from rich.progress import (
    BarColumn,
    MofNCompleteColumn,
    Progress,
    ProgressColumn,
    SpinnerColumn,
    TextColumn,
    TimeElapsedColumn,
)
from rich.table import Table
from urllib3.util.retry import Retry

from cache_db import (
    JobSyncResult,
    StateStore,
    content_key,
    job_fingerprint,
    normalize_company_key,
)
from contacts import extract_contact_evidence, extract_from_payload, infer_next_role
from scoring import DEFAULT_WEIGHTS, score_job

VERSION = "1.4.0"

# --------------------------------------------------------------------------- #
# Seed board list - verified working boards.  boards.csv is created from this
# on first run and accumulates every board discovered later.
# --------------------------------------------------------------------------- #
# Job aggregators repost other companies' roles: the apply link points at the
# aggregator, not the employer, and the same job arrives under many titles.
# They are kept out of the board cache.
AGGREGATOR_BOARDS: set[tuple[str, str]] = {
    ("lever", "jobgether"),
}


SEED_BOARDS: dict[str, list[str]] = {
    # Ordered by relevance to AI roles in India, so the most useful boards
    # survive the per-site cap.
    "greenhouse": [
        "scaleai", "groww", "slice", "tcs", "togetherai", "pine", "descript",
        "assemblyai", "sumologic", "netlify", "databricks", "anthropic",
        "cloudflare", "datadog", "okta", "mongodb", "elastic", "braze",
        "samsara", "roblox", "brex", "gitlab", "fivetran", "pinterest",
        "reddit", "epicgames", "figma", "twilio", "netskope", "asana", "gusto",
        "vercel", "cresta", "newrelic", "pagerduty", "fastly", "mixpanel",
        "discord", "jamf", "dropbox", "greenhouse", "hp", "oasis",
        "cockroachlabs", "circleci", "airtable",
        "getwellnetwork", "instawork", "graphcore",
    ],
    "lever": ["meesho", "cred", "fly"],
    "ashby": [
        "perplexity", "modal", "runpod", "baseten", "deepgram", "sierra",
        "elevenlabs", "decagon", "cognition", "mercor", "cohere", "notion",
        "snowflake", "plaid", "supabase", "render", "linear", "miro",
        "webflow", "circle", "railway", "pinecone", "nylas", "olympus",
        "openai", "ashby",
    ],
    # Workday boards are "<host>/<site>" - the site segment must match the URL.
    "workday": [
        "nvidia.wd5.myworkdayjobs.com/NVIDIAExternalCareerSite",
        "salesforce.wd12.myworkdayjobs.com/External_Career_Site",
        "adobe.wd5.myworkdayjobs.com/external_experienced",
        "intel.wd1.myworkdayjobs.com/External",
        "zendesk.wd1.myworkdayjobs.com/zendesk",
    ],
    # The ATS families below use public, unauthenticated JSON/XML feeds.  A
    # board key is the tenant slug only; the adapter knows how to build the URL.
    "smartrecruiters": ["Uber", "Square", "Ubisoft", "Atlassian"],
    "workable": ["blueground", "getyourguide", "gorillas", "personio", "tier"],
    "recruitee": ["bunq", "channable"],
    "teamtailor": ["career", "storytel", "hemnet"],
    "breezy": ["breezy"],
    # jobfound.org is a single aggregated Atom feed, not a family of per-tenant
    # boards, so it gets one pseudo-board named "feed".
    "jobfound": ["feed"],
    # Public remote-job feeds.  One request each, no browser, no tenant slug.
    "remotive": ["feed"],
    "remoteok": ["feed"],
    "arbeitnow": ["feed"],
    "weworkremotely": ["feed"],
    "himalayas": ["feed"],
    # Internshala is India-only and keyword-driven; one pseudo-board fans out
    # over the configured titles.
    "internshala": ["feed"],
    # India-specific boards added in Tier 2.  Each is a single query source
    # (keyword-driven or a paginated national listing), so one pseudo-board.
    "hirist": ["feed"],
    "cutshort": ["feed"],
}

# Board families that have a board cache.  Feed sources are fetched once per
# run and have no board identity.
BOARD_SITES = {
    "greenhouse",
    "lever",
    "ashby",
    "workday",
    "smartrecruiters",
    "workable",
    "recruitee",
    "teamtailor",
    "breezy",
    "jibe",
    "binary",
}

# Sources that expose one global feed rather than per-tenant boards.
FEED_SOURCES = {
    "jobfound",
    "remotive",
    "remoteok",
    "arbeitnow",
    "weworkremotely",
    "himalayas",
    "internshala",
    "hirist",
    "cutshort",
}

# Domains that identify each board family inside a search result URL.

DEFAULT_TITLES = [
    "AI",
    "ML",
    "Machine Learning",
    "Artificial Intelligence",
    "Deep Learning",
    "Generative AI",
    "GenAI",
    "LLM",
    "NLP",
    "Natural Language",
    "Computer Vision",
    "MLOps",
    "LLMOps",
    "Prompt Engineer",
    "AI Product Manager",
    "Applied Scientist",
    "Research Scientist",
    "Research Engineer",
    "Researcher",
    "Data Scientist",
    "Data Science",
    "Data Analyst",
    "Data Analytics",
    "Data Engineer",
    "Analytics Engineer",
    "Business Intelligence",
    "Decision Scientist",
    "Business Analyst",
    "Market Research Analyst",
    "Research Analyst",
    "Venture Capital Analyst",
    "VC Analyst",
    "Forward Deployed Engineer",
    "Solutions Architect",
]

# Query order for keyword-driven India boards (Internshala, Hirist, Cutshort).
# Those sources only search the first ``max_*_queries`` terms, so software and
# data-engineering titles must come first instead of the AI/DS head of the
# search matrix, otherwise "AI" burns the whole budget and "Software Engineer"
# is never requested.
QUERY_TITLES = [
    "Software Engineer",
    "Software Developer",
    "Full Stack Developer",
    "Backend Developer",
    "Backend Engineer",
    "Frontend Developer",
    "Python Developer",
    "Data Engineer",
    "Data Analyst",
    "Data Scientist",
    "Machine Learning Engineer",
    "AI Engineer",
    "ML Engineer",
    "Analytics Engineer",
    "Business Intelligence",
    "Cloud Engineer",
    "DevOps Engineer",
    "Site Reliability Engineer",
    "QA Engineer",
    "Java Developer",
]

DEFAULT_LOCATIONS = [
    "India",
    "Bangalore",
    "Bengaluru",
    "Hyderabad",
    "Pune",
    "Chennai",
    "Indore",
    "Remote",
]

# --------------------------------------------------------------------------- #
# Search term matrix (search_terms.csv)
# --------------------------------------------------------------------------- #
TRUTHY_CELLS = {"1", "x", "yes", "y", "true", "t"}


@dataclass
class SearchMatrix:
    """Titles x locations matrix loaded from a CSV the user can edit.

    The CSV is a grid: the first column holds the title keywords and every
    other column is a location.  A cell is enabled with 1 (or x/yes/true) and
    disabled with 0 (or anything else).
    """

    titles: list[str] = field(default_factory=list)
    locations: list[str] = field(default_factory=list)
    cells: dict[str, list[str]] = field(default_factory=dict)
    path: Path | None = None

    @property
    def enabled_pairs(self) -> list[tuple[str, str]]:
        return [
            (title, location)
            for title in self.titles
            for location in self.cells.get(title, [])
        ]

    def locations_for(self, title: str) -> list[str]:
        """Enabled locations for a title (all locations when unknown)."""
        if not self.titles:
            return list(self.locations)
        if title in self.cells:
            return self.cells[title]
        return []


def load_search_matrix(path: Path) -> SearchMatrix | None:
    """Read the title x location matrix from a CSV.  Returns None if unusable."""
    if not path.is_file():
        return None
    try:
        with path.open("r", encoding="utf-8-sig", newline="") as handle:
            rows = list(csv.reader(handle))
    except OSError:
        return None
    rows = [row for row in rows if any(cell.strip() for cell in row)]
    if not rows:
        return None

    header = rows[0]
    locations = [cell.strip() for cell in header[1:] if cell.strip()]
    if not locations:
        return None

    titles: list[str] = []
    cells: dict[str, list[str]] = {}
    for row in rows[1:]:
        if not row:
            continue
        title = row[0].strip()
        if not title or title.lower() in ("title", "titles", "job title"):
            continue
        enabled: list[str] = []
        for index, location in enumerate(locations, start=1):
            value = row[index].strip().lower() if index < len(row) else ""
            if value in TRUTHY_CELLS:
                enabled.append(location)
        titles.append(title)
        cells[title] = enabled

    if not titles:
        return None
    return SearchMatrix(titles=titles, locations=locations, cells=cells, path=path)


def write_search_matrix(path: Path, titles: list[str], locations: list[str]) -> None:
    """Write the matrix CSV, enabling every cell."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.writer(handle)
        writer.writerow(["TITLE", *locations])
        for title in titles:
            writer.writerow([title, *["1"] * len(locations)])


# --------------------------------------------------------------------------- #
# Level of entry detection
# --------------------------------------------------------------------------- #
# Ordered: the first rule that matches wins.  Title rules run first because a
# description mentions "associate" and "senior" far too often to trust.
TITLE_LEVEL_RULES: list[tuple[str, str]] = [
    ("Intern", r"\b(intern|interns|internship|trainee|apprentice|co-?op|work placement)\b"),
    ("Graduate", r"\b(new grad|new grads|newly graduated|recent graduate|recently graduated|graduate)\b"),
    ("Senior", r"\b(senior|sr\.?)\b"),
    ("Lead", r"\b(staff|principal|lead|head of|director|chief|vp)\b"),
    ("Mid-Level", r"\b(mid[- ]level|intermediate)\b"),
    ("Junior", r"\b(junior|jr\.?)\b"),
    ("Associate", r"\bassociate\b"),
    ("Entry Level", r"\b(entry[- ]level|fresher|entry)\b"),
]

# Stricter set for descriptions - "graduate" / "associate" are too noisy there.
# The experience-band rules catch postings whose title carries no level word
# but whose text states the years ("0-2 years", "1-3 yrs"), which is how most
# India-board descriptions are written.
_YEAR_SEP = r"[-\u2013\u2014\u2012\u2212\ufffd]"
DESC_LEVEL_RULES: list[tuple[str, str]] = [
    ("Intern", r"\b(intern|internship|trainee|apprentice|co-?op)\b"),
    ("Graduate", r"\b(new grad|new grads|recent graduate|recently graduated)\b"),
    ("Junior", rf"\b(?:junior|jr\.?|1\s*{_YEAR_SEP}\s*3)\s*(?:years?|yrs?)?\b"),
    (
        "Entry Level",
        rf"\b(?:entry[- ]level|fresher|no prior experience|"
        rf"0\s*{_YEAR_SEP}\s*[12])\s*(?:years?|yrs?)?\b",
    ),
]

LEVEL_NONE = "Unspecified"

# --------------------------------------------------------------------------- #
# Entry-level filtering
# --------------------------------------------------------------------------- #
# Non-technical roles that would otherwise match a broad keyword such as
# "Researcher" or "Analyst".  Deliberately does NOT cover "manager",
# "marketing", "finance" or "support" - AI Product Manager and the analyst
# roles must survive.
EXCLUDE_TITLE_RE = re.compile(
    r"\b(sales|account executive|recruiter|recruiting|sourcer|talent|legal|counsel|"
    r"accountant|payroll|customer success|technician|hr|people partner)\b"
    # Gig work: AI-training / labelling projects are freelance contracts, not
    # the entry-level engineering roles this scraper is for.
    r"|\b(freelance|ai trainer\w*|language specialist|annotator|annotation|"
    r"transcriber|transcription|proofread\w*)\b"
    # Content / creative / marketing / admin roles that ride a broad "AI"
    # keyword ("AI Video Editor", "AI Content Creator", "SEO & GEO Specialist")
    # but are not the engineering or data jobs this scraper targets.
    r"|\b(content|copywriter|copywriting|writer|editor|videographer|filmmaking|"
    r"video (?:creator|production|content|editing)|"
    r"social media|seo|marketing|growth hack\w*|brand|graphic|designer|"
    r"community manager|business development|data entry|back office|"
    r"computer operator|operations executive|teacher|tutor|trainer\w*)\b",
    re.IGNORECASE,
)

# A bare "AI" or "ML" in a title is a weak signal: it also matches
# "AI Video Editor", "AI Content Creator" and "AI Trainer".  A weak keyword
# only counts when the title also carries a technical role word.
WEAK_TITLE_KEYWORDS = {"ai", "ml"}
TECH_TITLE_RE = re.compile(
    r"\b(engineer\w*|developer|scientist|analyst|intern\w*|researcher|research|"
    r"software|architect\w*|programmer|data|platform|systems?|mlops|llmops|"
    r"devops|sre|development|automation|agent\w*|programming|coding)\b"
    # "AI/ML", "AI & ML" and "ML/AI" are unambiguous even without a suffix.
    r"|\b(?:ai|ml)\s*[/&]\s*(?:ai|ml)\b",
    re.IGNORECASE,
)

# Seniority markers in a job title: explicit senior titles, roman-numeral
# grades and numbered engineer / analyst levels.
SENIOR_TITLE_RE = re.compile(
    r"\b(senior|sr\.?|staff|principal|lead|head of|director|chief|vp|mid[- ]level|"
    r"intermediate|ii|iii|iv)\b"
    r"|\b(sde|swe|engineer|scientist|analyst|developer)\s*-?\s*(?:2|3|4)\b"
    r"|\blevel\s*[2-5]\b",
    re.IGNORECASE,
)

# "3+ years of experience" / "experience in 5+ years" / "Experience: 2-5".
# A range counts by its upper bound: a 2-5 year posting is mid-level even though
# its low end is inside MAX_YEARS.  \ufffd is the replacement character that
# shows up when a source publishes an en dash in the wrong encoding.
_YEAR_DASHES = "-\u2013\u2014\u2012\u2212\ufffd"
_YEAR_WORDS = r"(?:years?|yrs?|yoe)(?!ly)"
_EXPERIENCE_WORD = r"(?:experience|exp\b\.?)"
_YEARS_NUMBER = (
    rf"(?<![\d.])(\d{{1,2}}(?:\.\d+)?)\s*\+?\s*"
    rf"(?:(?:[{_YEAR_DASHES}]|to)\s*(\d{{1,2}}(?:\.\d+)?)\s*\+?)?"
)
YEARS_BEFORE_RE = re.compile(
    _YEARS_NUMBER + rf"\s*{_YEAR_WORDS}[^.\n\d]{{0,40}}?{_EXPERIENCE_WORD}",
    re.IGNORECASE,
)
YEARS_AFTER_RE = re.compile(
    rf"{_EXPERIENCE_WORD}[^.\n\d]{{0,40}}?" + _YEARS_NUMBER
    + rf"\s*{_YEAR_WORDS}",
    re.IGNORECASE,
)
# "Minimum 3 years" / "requires 2 years" state a requirement without the word
# "experience" at all.
MIN_YEARS_RE = re.compile(
    rf"\b(?:minimum|min\.?|at least|requires?|required)\b[^\n\d]{{0,20}}?"
    + _YEARS_NUMBER + rf"\s*{_YEAR_WORDS}",
    re.IGNORECASE,
)
# A bare range ("1-3 years", "3-5 yrs") is a requirement in practice.  A bare
# single number is not: "the company is 25 years old" must not filter a job.
RANGE_YEARS_RE = re.compile(
    rf"(?<![\d.])(\d{{1,2}}(?:\.\d+)?)\s*"
    rf"(?:[{_YEAR_DASHES}]|to)\s*(\d{{1,2}}(?:\.\d+)?)\s*\+?\s*{_YEAR_WORDS}"
    r"(?!s?\s+(?:ago|old|of (?:history|business))\b)",
    re.IGNORECASE,
)
# "Years of Experience: 3" - a labelled single number, no second "years" word.
LABEL_YEARS_RE = re.compile(
    r"(?:years?|yrs?)\s*(?:of\s*)?(?:experience|exp)\s*[:\-]?\s*"
    r"(?<![\d.])(\d{1,2}(?:\.\d+)?)(?!\d)",
    re.IGNORECASE,
)
# "3+ YOE" is a years-of-experience abbreviation, so it needs no context word.
YOE_RE = re.compile(_YEARS_NUMBER + r"\s*yoe\b", re.IGNORECASE)
# "Experience: 2-5" - the number range can omit the word "years" entirely.
# Only a label ("experience required", "experience -") may sit before the range,
# so "experience with 2-3 languages" is not mistaken for an age requirement.
EXPERIENCE_RANGE_RE = re.compile(
    r"experience\s*(?:required|minimum|min\.?|level)?\s*[:\-–—]?\s*"
    rf"(\d{{1,2}})\s*(?:[{_YEAR_DASHES}]|to)\s*(\d{{1,2}})",
    re.IGNORECASE,
)
_YEARS_PATTERNS = (
    YEARS_BEFORE_RE,
    YEARS_AFTER_RE,
    MIN_YEARS_RE,
    RANGE_YEARS_RE,
    YOE_RE,
    LABEL_YEARS_RE,
    EXPERIENCE_RANGE_RE,
)


def required_years(text: str | None) -> int | None:
    """Highest number of years of experience stated in the text.

    Ranges use the upper bound ("2-5 years" -> 5) and decimals round up
    ("2.5 years" -> 3), so a posting that expects more than ``MAX_YEARS`` is
    always caught.  Returns None when no requirement is stated at all.
    """
    highest: float | None = None
    for pattern in _YEARS_PATTERNS:
        for match in pattern.finditer(text or ""):
            for group in match.groups():
                if not group:
                    continue
                value = float(group)
                highest = value if highest is None else max(highest, value)
    if highest is None:
        return None
    whole = int(highest)
    return whole + (1 if highest > whole else 0)


# --------------------------------------------------------------------------- #
# Country / city parsing
# --------------------------------------------------------------------------- #
# One source of truth for "does this posting name India", used both by the
# country parser below and by the "everything India / remote-India" dump.
INDIA_RE = re.compile(r"\b(india|indian|bharat)\b|,\s*in\b", re.IGNORECASE)

# Remote markers. "Hybrid" is deliberately absent: a hybrid role still needs a
# physical base, so it is not a remote posting.
REMOTE_RE = re.compile(
    r"\b(remote|work from home|work-from-home|wfh|anywhere|telecommute)\b",
    re.IGNORECASE,
)

COUNTRY_RULES: list[tuple[str, str]] = [
    ("India", INDIA_RE.pattern),
    ("United States", r"\b(united states|u\.?s\.?a\.?|usa|america|u\.?s\.?)\b"),
    ("United Kingdom", r"\b(united kingdom|u\.?k\.?|england|scotland|wales|great britain|britain)\b"),
    ("Canada", r"\bcanada\b|\bcanadian\b"),
    ("Germany", r"\b(germany|german)\b"),
    ("France", r"\b(france|french)\b"),
    ("Netherlands", r"\b(netherlands|dutch|holland)\b"),
    ("Ireland", r"\b(ireland|irish)\b"),
    ("Spain", r"\b(spain|spanish)\b"),
    ("Italy", r"\b(italy|italian)\b"),
    ("Switzerland", r"\b(switzerland|swiss)\b"),
    ("Sweden", r"\b(sweden|swedish)\b"),
    ("Poland", r"\b(poland|polish)\b"),
    ("Australia", r"\b(australia|australian)\b"),
    ("Singapore", r"\b(singapore|singaporean)\b"),
    ("Japan", r"\b(japan|japanese)\b"),
    ("China", r"\b(china|chinese)\b"),
    ("Israel", r"\b(israel|israeli)\b"),
    ("UAE", r"\b(u\.?a\.?e\.?|dubai|abu dhabi|emirates)\b"),
    ("Brazil", r"\b(brazil|brazilian)\b"),
    ("Mexico", r"\b(mexico|mexican)\b"),
    ("Netherlands", r"\b(netherlands|dutch)\b"),
    ("New Zealand", r"\b(new zealand|new zealander)\b"),
    ("South Africa", r"\b(south africa)\b"),
    ("Vietnam", r"\b(vietnam|vietnamese)\b"),
    ("Indonesia", r"\b(indonesia|indonesian)\b"),
    ("Philippines", r"\b(philippines|filipino)\b"),
    ("Malaysia", r"\b(malaysia|malaysian)\b"),
    ("Thailand", r"\b(thailand|thai)\b"),
]

US_STATE_CODES = [
    "AL", "AK", "AZ", "AR", "CA", "CO", "CT", "FL", "GA", "HI", "ID", "IL",
    "IA", "KS", "KY", "LA", "ME", "MD", "MA", "MI", "MN", "MS", "MO", "MT",
    "NE", "NV", "NH", "NJ", "NM", "NY", "NC", "ND", "OH", "OK", "OR", "PA",
    "RI", "SC", "SD", "TN", "TX", "UT", "VT", "VA", "WA", "WV", "WI", "WY",
]
US_CITY_NAMES = [
    "New York", "New York City", "San Francisco", "Seattle", "Austin", "Boston",
    "Chicago", "Los Angeles", "San Diego", "San Jose", "Palo Alto",
    "Mountain View", "Menlo Park", "Sunnyvale", "Cupertino", "Santa Clara",
    "Redwood City", "Addison", "Plano", "Frisco", "Irving", "Dallas", "Houston",
    "San Antonio", "Bellevue", "Redmond", "Durham", "Raleigh", "Charlotte",
    "Emeryville", "Reston", "McLean", "Herndon", "Atlanta", "Denver", "Boulder",
    "Miami", "Orlando", "Tampa", "Phoenix", "Philadelphia", "Pittsburgh",
    "Baltimore", "Richmond", "Portland", "Minneapolis", "Detroit",
    "Salt Lake City", "Irvine", "Santa Monica", "Culver City", "Pasadena",
    "Berkeley", "Oakland", "Brooklyn", "Jersey City", "Newark", "Nashville",
    "Columbus", "Cincinnati", "Cleveland", "Indianapolis", "Ann Arbor",
    "Madison", "Milwaukee", "Kansas City", "St. Louis", "New Orleans",
    "Las Vegas", "Honolulu", "Anchorage", "Washington",
]
US_LOCATION_RE = re.compile(
    r"\b(united states|u\.?s\.?a\.?|usa|america|u\.?s\.?)\b"
    rf"|,\s*(?:{'|'.join(US_STATE_CODES)})\b"
    rf"|\b(?:{'|'.join(re.escape(city) for city in US_CITY_NAMES)})\b",
    re.IGNORECASE,
)

# Visa-friendly signals are matched against title+description.  "No sponsorship"
# style phrases are treated as hard negatives so we don't surface roles that
# explicitly refuse sponsorship.
VISA_POSITIVE_RE = re.compile(
    r"\b(?:visa sponsorship|sponsor(?:ship|ed|ing)?(?:\s+\w+){0,3}\s+visa|"
    r"h[- ]?1b|h1[- ]?b|stem\s*opt|f[- ]?1\b|"
    r"work authorization sponsorship|willing to sponsor|"
    r"open to sponsorship|sponsorship available|"
    r"relocation(?:\s+and)?\s+visa|visa support)\b",
    re.IGNORECASE,
)
# OPT/CPT are student-visa terms, but lowercase "opt" is an ordinary word, so
# match the acronyms case-sensitively to avoid "opt for..." false positives.
VISA_STUDENT_RE = re.compile(r"\b(?:OPT|CPT)\b")
VISA_NEGATIVE_RE = re.compile(
    r"\b(?:no\s+(?:visa\s+)?sponsorship|not\s+(?:able|eligible)\s+to\s+sponsor|"
    r"aren'?t\s+able\s+to\s+(?:successfully\s+)?sponsor|"
    r"unable\s+to\s+(?:successfully\s+)?sponsor|"
    r"unable\s+to\s+(?:provide|offer|support)\b[^.\n]{0,40}sponsorship|"
    r"not\s+(?:provide|offer)\b[^.\n]{0,40}sponsorship|"
    r"(?:will|can)not\s+sponsor|cannot\s+sponsor|does\s+not\s+sponsor|"
    r"visas?\s+(?:will|can)\s+not\s+be\s+sponsored|"
    r"without\s+(?:the\s+need\s+for\s+)?sponsorship|"
    r"sponsorship\s+(?:is|will)\s+not|"
    r"sponsorship\s+(?:is\s+)?not\s+(?:available|provided|offered|guaranteed)|"
    r"(?:visa\s+)?sponsorship[^.\n]{0,40}not\s+guaranteed|"
    r"not\s+guaranteed[^.\n]{0,40}(?:visa\s+)?sponsorship|"
    # "we do sponsor visas, however we aren't able to ... for every role"
    r"sponsor\w*[^.\n]{0,50}for\s+(?:every\s+(?:role|candidate)|certain\s+roles)|"
    r"prioriti[sz]ing\s+applicants[^.\n]{0,160}sponsorship|"
    r"must\s+be\s+authorized\s+to\s+work\s+in\s+the\s+(?:u\.?s\.?|united states)\s+without\s+sponsorship|"
    r"us\s+citizens?\s+only|u\.?s\.?\s+citizens?\s+only|"
    r"security\s+clearance\s+required|must\s+be\s+a\s+us\s+citizen)\b",
    re.IGNORECASE,
)
# A positive that sits inside an equal-opportunity / EEO paragraph is generic
# boilerplate, not a promise of sponsorship for this role.
VISA_BOILERPLATE_RE = re.compile(
    r"equal opportunity|affirmative action|discriminat|regardless of|"
    r"all qualified applicants",
    re.IGNORECASE,
)

ISO_COUNTRY_NAMES = {
    "IN": "India", "US": "United States", "GB": "United Kingdom",
    "CA": "Canada", "DE": "Germany", "FR": "France", "NL": "Netherlands",
    "IE": "Ireland", "ES": "Spain", "IT": "Italy", "CH": "Switzerland",
    "SE": "Sweden", "PL": "Poland", "AU": "Australia", "SG": "Singapore",
    "JP": "Japan", "CN": "China", "IL": "Israel", "AE": "UAE",
    "BR": "Brazil", "MX": "Mexico", "NZ": "New Zealand",
    "ZA": "South Africa", "VN": "Vietnam", "ID": "Indonesia",
    "PH": "Philippines", "MY": "Malaysia", "TH": "Thailand",
}

CITY_NAMES = [
    # India
    "Bengaluru", "Bangalore", "Hyderabad", "Pune", "Chennai", "Mumbai",
    "Delhi", "New Delhi", "Gurugram", "Gurgaon", "Noida", "Greater Noida",
    "Kolkata", "Ahmedabad", "Coimbatore", "Jaipur", "Kanpur", "Nagpur",
    "Lucknow", "Bhopal", "Patna", "Thiruvananthapuram", "Trivandrum",
    "Visakhapatnam", "Bhubaneswar", "Mysuru", "Mysore", "Indore", "Kochi",
    "Cochin", "Goa", "Gandhinagar", "Vadodara", "Surat", "Rajkot", "Ludhiana",
    "Varanasi", "Ranchi", "Coimbatore", "Madurai", "Trichy", "Vijayawada",
    "Amritsar", "Dehradun", "Chandigarh", "Guwahati", "Bhubaneswar",
    "Thane", "Navi Mumbai", "Pune", "Mysore", "Secunderabad", "Kolkata",
    # Global majors (for non-India postings that still slip through)
    "London", "Dublin", "Amsterdam", "Berlin", "Munich", "Paris", "Madrid",
    "Barcelona", "Lisbon", "Zurich", "Geneva", "Amsterdam", "Stockholm",
    "New York", "San Francisco", "Seattle", "Austin", "Boston", "Chicago",
    "Toronto", "Vancouver", "Sydney", "Melbourne", "Singapore", "Tokyo",
    "Tel Aviv", "Dubai", "Bengaluru",
]

# Cities that prove a posting is in India even when the string never says
# "India" (e.g. "Bengaluru, Karnataka").
INDIA_CITY_NAMES = {
    "Bengaluru", "Bangalore", "Hyderabad", "Pune", "Chennai", "Mumbai",
    "Delhi", "New Delhi", "Gurugram", "Gurgaon", "Noida", "Greater Noida",
    "Kolkata", "Ahmedabad", "Coimbatore", "Jaipur", "Kanpur", "Nagpur",
    "Lucknow", "Bhopal", "Patna", "Thiruvananthapuram", "Trivandrum",
    "Visakhapatnam", "Bhubaneswar", "Mysuru", "Mysore", "Indore", "Kochi",
    "Cochin", "Goa", "Gandhinagar", "Vadodara", "Surat", "Rajkot", "Ludhiana",
    "Varanasi", "Ranchi", "Madurai", "Trichy", "Vijayawada", "Amritsar",
    "Dehradun", "Chandigarh", "Guwahati", "Thane", "Navi Mumbai",
    "Secunderabad",
}

# --------------------------------------------------------------------------- #
# Output columns
# --------------------------------------------------------------------------- #
CSV_COLUMNS = [
    "JOB POSITION",
    "COMPANY",
    "SCORE",
    "APPLY URL",
    "GOOGLE FORM",
    "LEVEL OF ENTRY",
    "CITY",
    "COUNTRY",
    "POSTED DATE",
    "SITE",
    "JOB URL",
    "LOCATION (RAW)",
    "EMPLOYMENT TYPE",
    "POSTED AT (UTC)",
    "UPDATED AT (UTC)",
    "SOURCE POSTED TEXT",
    "JOB ID",
    "SOURCE PAGE",
    "RETRIEVED AT (UTC)",
    "RETRIEVED AT (LOCAL)",
    "MATCHED TITLE KEYWORD",
    "MATCHED LOCATION KEYWORD",
    "NEW THIS RUN",
    "DESCRIPTION",
]

URL_COLUMNS = {
    "JOB URL", "APPLY URL", "GOOGLE FORM", "SOURCE PAGE",
    "RECRUITER PROFILE", "HIRING MANAGER PROFILE", "SENIOR PEER PROFILE",
}


# --------------------------------------------------------------------------- #
# Small helpers
# --------------------------------------------------------------------------- #
def load_env_file(path: Path) -> dict[str, str]:
    """Read a .env file.

    Supports normal KEY=VALUE lines.
    """
    values: dict[str, str] = {}
    if not path.is_file():
        return values
    for raw in path.read_text(encoding="utf-8", errors="replace").splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if "=" in line:
            key, _, value = line.partition("=")
            key = key.strip()
            value = value.strip().strip('"').strip("'")
            if key:
                values[key] = value
    return values


def env_get(name: str, default: str = "", env_file_values: dict[str, str] | None = None) -> str:
    if env_file_values and name in env_file_values:
        return env_file_values[name]
    return os.environ.get(name, default)


def split_list(value: str) -> list[str]:
    return [part.strip() for part in re.split(r"[,;\n]", value) if part.strip()]




def html_to_text(value: str | None) -> str:
    if not value:
        return ""
    # Greenhouse sends entity-encoded markup (&lt;p&gt;), so the entities have to
    # be decoded before the tags can be stripped.
    text = html_lib.unescape(value)
    text = re.sub(r"(?is)<(script|style).*?>.*?</\1>", " ", text)
    text = re.sub(r"(?i)<br\s*/?>|</p>|</li>|</h\d>|</div>", "\n", text)
    text = re.sub(r"<[^>]+>", " ", text)
    text = html_lib.unescape(text)
    text = re.sub(r"[ \t\r\f\v]+", " ", text)
    text = re.sub(r"\n\s*\n+", "\n", text)
    return text.strip()


def now_utc() -> datetime:
    return datetime.now(timezone.utc)


def iso_utc(moment: datetime | None) -> str:
    if moment is None:
        return ""
    return moment.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def iso_local(moment: datetime | None) -> str:
    if moment is None:
        return ""
    local = moment.astimezone()
    offset = local.strftime("%z")
    offset = f"{offset[:3]}:{offset[3:]}" if len(offset) == 5 else offset
    return f"{local.strftime('%Y-%m-%dT%H:%M:%S')}{offset} ({local.tzname()})"


def parse_iso(value: str | None) -> datetime | None:
    if not value:
        return None
    text = value.strip().replace("Z", "+00:00")
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed


def epoch_to_utc(value: Any) -> datetime | None:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if number > 1e12:  # milliseconds
        number /= 1000.0
    if number <= 0:
        return None
    try:
        return datetime.fromtimestamp(number, tz=timezone.utc)
    except (OverflowError, OSError, ValueError):
        return None


def parse_date_any(value: str | None) -> datetime | None:
    """Parse ISO-8601 or RFC-2822 dates (RSS feeds use the latter)."""
    if value is None or value == "":
        return None
    if not isinstance(value, str):
        # Some feeds (Arbeitnow) publish epoch seconds as an integer.
        return epoch_to_utc(value)
    text = value.strip()
    # Recruitee publishes "2026-01-02 10:00:00 UTC".
    if text.upper().endswith(" UTC"):
        text = text[:-4].strip()
    parsed = parse_iso(text)
    if parsed is not None:
        return parsed
    try:
        moment = parsedate_to_datetime(text)
    except (TypeError, ValueError, OverflowError):
        return None
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return moment




def relative_posted_to_datetime(text: str | None, reference: datetime | None = None) -> datetime | None:
    """Turn Workday's 'Posted 13 Days Ago' into a real date."""
    if not text:
        return None
    reference = reference or now_utc()
    lowered = text.lower()
    match = re.search(r"(\d+)\s*(minute|hour|day|week|month|year)s?", lowered)
    if not match:
        return None
    amount = int(match.group(1))
    unit = match.group(2)
    if unit.startswith("minute"):
        return reference - timedelta(minutes=amount)
    if unit.startswith("hour"):
        return reference - timedelta(hours=amount)
    if unit.startswith("day"):
        return reference - timedelta(days=amount)
    if unit.startswith("week"):
        return reference - timedelta(weeks=amount)
    if unit.startswith("month"):
        return reference - timedelta(days=30 * amount)
    return reference - timedelta(days=365 * amount)


def matches_keyword(text: str, keyword: str, prefix: bool = False) -> bool:
    """Case-insensitive keyword match on word boundaries.

    With ``prefix=True`` the keyword may continue into the next word, so
    "AI Engineer" also matches "AI Engineering Manager".  Locations keep the
    strict form so "India" never matches "Indiana".
    """
    if not text or not keyword:
        return False
    escaped = re.escape(keyword.strip())
    pattern = r"(?<!\w)" + escaped + (r"(?!\w)" if not prefix else "")
    return bool(re.search(pattern, text, re.IGNORECASE))


def title_matches(text: str, keyword: str) -> bool:
    """Title keyword match that guards the weak ``AI`` / ``ML`` keywords.

    ``matches_keyword`` is still used for locations where a bare token is the
    right thing to match.  Titles are stricter: "AI" only counts when the title
    also names a technical role, so "AI Video Editor" no longer passes.
    """
    if not matches_keyword(text, keyword):
        return False
    if keyword.strip().lower() in WEAK_TITLE_KEYWORDS:
        return bool(TECH_TITLE_RE.search(text or ""))
    return True


class KeywordMatcher:
    """Pre-compiled keyword list, used where the same terms are tested a lot.

    It keeps the exact boundaries of :func:`matches_keyword` - locations stay
    strict so "India" never matches "Indianapolis" - while compiling each
    pattern once instead of once per job.
    """

    def __init__(self, keywords: Iterable[str], prefix: bool = False) -> None:
        unique = list(dict.fromkeys(k.strip() for k in keywords if k and k.strip()))
        self.keywords = unique
        self.prefix = prefix
        self._patterns = [
            re.compile(
                r"(?<!\w)" + re.escape(keyword) + (r"(?!\w)" if not prefix else ""),
                re.IGNORECASE,
            )
            for keyword in unique
        ]

    def __len__(self) -> int:
        return len(self.keywords)

    def __bool__(self) -> bool:
        return bool(self.keywords)

    def matches(self, text: str | None) -> bool:
        if not text:
            return False
        return any(pattern.search(text) for pattern in self._patterns)

    def first(self, text: str | None) -> str:
        """The first keyword (in list order) that matches ``text``."""
        if not text:
            return ""
        for keyword, pattern in zip(self.keywords, self._patterns):
            if pattern.search(text):
                return keyword
        return ""


def detect_level(title: str, description: str) -> str:
    for label, pattern in TITLE_LEVEL_RULES:
        if re.search(pattern, title or "", re.IGNORECASE):
            return label
    snippet = (description or "")[:4000]
    for label, pattern in DESC_LEVEL_RULES:
        if re.search(pattern, snippet, re.IGNORECASE):
            return label
    return LEVEL_NONE


def parse_location(raw: str, country_hint: str = "", city_hint: str = "") -> tuple[str, str]:
    """Return (country, city) from a raw location string plus optional hints."""
    text = raw or ""
    country = ""
    city = ""

    if country_hint:
        country = ISO_COUNTRY_NAMES.get(country_hint.strip().upper(), country_hint.strip())
    if not country:
        for name, pattern in COUNTRY_RULES:
            if re.search(pattern, text, re.IGNORECASE):
                country = name
                break

    if city_hint:
        city = city_hint.strip()
    else:
        lowered = text.lower()
        best: tuple[int, str] | None = None
        for candidate in CITY_NAMES:
            position = lowered.find(candidate.lower())
            if position < 0:
                continue
            # Prefer the most specific (longest) city name.
            if best is None or len(candidate) > len(best[1]):
                best = (position, candidate)
        if best:
            city = best[1]
        else:
            # Fall back to the first comma-separated chunk, unless it is a country.
            first = re.split(r"[,|;/]", text)[0].strip()
            if first and not re.search(r"^(remote|hybrid|onsite|on[- ]site)\b", first, re.IGNORECASE):
                if not any(re.search(p, first, re.IGNORECASE) for _, p in COUNTRY_RULES):
                    city = first
    return country, city


def is_india_location(
    country: str, city: str, raw: str, *hints: str
) -> bool:
    """True when a posting can be proven to be in India.

    Used by the strict India-only gate: "Remote" / "Worldwide" on its own is
    not enough, and neither is a US or Canadian location.
    """
    if (country or "").strip().lower() == "india":
        return True
    if INDIA_RE.search(raw or ""):
        return True
    if (city or "").strip() in INDIA_CITY_NAMES:
        return True
    for hint in hints:
        text = (hint or "").strip().lower()
        if text == "in" or "india" in text:
            return True
    return False


def is_us_location(country: str, raw: str, *hints: str) -> bool:
    """True when a posting is clearly in the United States."""
    if (country or "").strip().lower() in {"united states", "usa", "us"}:
        return True
    if US_LOCATION_RE.search(raw or ""):
        return True
    for hint in hints:
        text = (hint or "").strip().lower()
        if text == "us":
            return True
    return False


def is_visa_friendly_job(job: Job) -> bool:
    """Heuristic: US roles that mention sponsorship/OPT/CPT without refusing it.

    This is text-based and intentionally conservative: a positive signal is
    required, any explicit "no sponsorship"/citizenship-only/hedged language
    ("unable to sponsor", "not guaranteed", "for every role") wins as a
    negative, and a signal that only appears inside EEO boilerplate is ignored.
    """
    haystack = f"{job.title or ''}\n{job.description or ''}\n{job.location_raw or ''}"
    if VISA_NEGATIVE_RE.search(haystack):
        return False
    for pattern in (VISA_POSITIVE_RE, VISA_STUDENT_RE):
        for match in pattern.finditer(haystack):
            window = haystack[max(0, match.start() - 300): match.end() + 300]
            if VISA_BOILERPLATE_RE.search(window):
                continue
            return True
    return False


# --------------------------------------------------------------------------- #
# Config
# --------------------------------------------------------------------------- #
@dataclass
class Config:
    titles: list[str] = field(default_factory=lambda: list(DEFAULT_TITLES))
    # Terms used to drive keyword-search sources.  Kept separate from
    # ``titles`` so the matrix stays broad for filtering while the limited
    # per-source query budget is spent on the highest-yield roles first.
    query_titles: list[str] = field(default_factory=lambda: list(QUERY_TITLES))
    locations: list[str] = field(default_factory=lambda: list(DEFAULT_LOCATIONS))
    run_history_file: Path = Path("data/run_history.json")
    search_terms_file: Path = Path("data/search_terms.csv")
    matrix: SearchMatrix | None = None
    max_boards_per_site: int = 200
    # Growth loop: harvest companies/board candidates from stored jobs, the raw
    # cache and company names, then probe a small capped batch each run.  Only
    # candidates that return live jobs are promoted to the scrape list.
    auto_discover: bool = True
    discovery_probe_limit: int = 20
    harvest_cache_urls: int = 500
    harvest_store_rows: int = 2000
    # Contact evidence is mined offline from job descriptions we already have.
    harvest_contact_rows: int = 2000
    harvest_contact_payloads: int = 500
    exploration_ratio: float = 0.2
    recovery_ratio: float = 0.1
    boards_file: Path = Path("data/boards.csv")
    # Curated seed packs (data/seeds/*.csv) are merged into the board list on
    # every run, so coverage grows without spending search credits.
    seeds_dir: Path = Path("data/seeds")
    out_dir: Path = Path("out/results")
    data_dir: Path = Path("data")
    # Persistent job-state store.  When enabled, each run diffs its rows against
    # the previous runs and can emit only the new postings.
    state_db_file: Path = Path("data/state.db")
    use_state_db: bool = True
    # Foundations relist the same role under a fresh job id to stay on the
    # board's front page.  The state store remembers the first posting per
    # company+title, so later relists are dropped from every output.
    suppress_reposts: bool = True
    delay: float = 1.0
    # Board APIs are cheap and tolerant, so they get a shorter polite delay than
    # repost hosts such as LinkedIn and Naukri.
    board_delay: float = 0.2
    board_jitter: float = 0.1
    delay_jitter: float = 0.25
    timeout: int = 40
    # Number of boards/requests fetched concurrently.  The delay is applied per
    # host, so more workers means more distinct boards in flight rather than
    # hammering one host.
    workers: int = 32
    user_agent: str = (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/125.0.0.0 Safari/537.36"
    )
    proxy: str = ""
    require_location_match: bool = True
    # Strict India-only mode: a row must prove it is in India (country, city,
    # "India" in the location, or an IN country hint).  US / Canada / global
    # remote rows are dropped even though they would otherwise pass the
    # location keyword match.
    india_only: bool = True
    # Opt-in: also keep US roles that look visa-friendly (sponsorship/OPT/CPT
    # signals in the text, and no explicit "no sponsorship" / citizenship-only
    # block).  Only meaningful when india_only is on; with --no-india-only the
    # normal location rules apply.
    us_visa_friendly: bool = False
    persist_boards: bool = True
    max_workday_details: int = 150
    # SmartRecruiters exposes descriptions only on the per-posting endpoint, so
    # details are fetched for title-matched rows only, up to this cap.
    max_smartrecruiters_details: int = 100
    # Binary's public page lists every form, but the description and posted
    # timestamp live on the per-form page.  Fetch details up to this cap.
    max_binary_details: int = 20
    # Safety cap on a single remote-job feed (all of them paginate or return a
    # few hundred entries at most).
    max_feed_jobs: int = 1000
    # Jibe career sites (jobs.company.com) return the whole board from
    # /api/jobs in 100-row pages.  Cap the rows so one large board cannot
    # dominate a run.  India-only runs narrow the request to ?country=India
    # first, so the cap rarely cuts Indian roles.
    max_jibe_jobs: int = 500
    # Internshala is fetched per title keyword (internships + jobs).  Cap the
    # number of keywords so the HTML scrape stays small and polite.
    max_internshala_queries: int = 15
    # Hirist is queried per title keyword (30 rows per query).
    max_hirist_queries: int = 15
    # Cutshort renders 50 jobs per category page (~1.2 MB each).  Cap the
    # number of category pages fetched.
    max_cutshort_pages: int = 8
    # Workday's search is fuzzy, so short tokens cover the same ground as the
    # full title list for a fraction of the requests.
    workday_terms: list[str] = field(default_factory=lambda: [
        "AI",
        "Machine Learning",
        "Data Science",
        "Data Scientist",
        "Data Engineer",
        "Analytics",
        "Artificial Intelligence",
        "Deep Learning",
        "ML",
    ])
    description_limit: int = 800
    skip_senior: bool = True
    max_years: int = 2
    # Board postings stay useful for two weeks.
    max_age_days: int = 14
    # Raw board responses are cached on disk so a re-run can re-parse without
    # re-scraping every board.
    raw_cache_dir: Path = Path("data/raw_cache")
    raw_cache_hours: int = 6
    use_raw_cache: bool = True
    # Advisory robots.txt check; findings are reported, never enforced.
    robots_check: bool = True
    sites: list[str] = field(
        default_factory=lambda: [
            "greenhouse", "lever", "ashby", "workday",
            "smartrecruiters", "workable", "recruitee", "teamtailor",
            "breezy", "jibe", "binary",
            "jobfound", "remotive", "remoteok", "arbeitnow",
            "weworkremotely", "himalayas", "internshala",
            "hirist", "cutshort",
        ]
    )

    def max_age_days_for(self, site: str) -> int:
        """Freshness window for a source (0 disables the age filter)."""
        return self.max_age_days

    @classmethod
    def from_env(cls, args: argparse.Namespace) -> "Config":
        env_values = load_env_file(Path(args.env_file))
        cfg = cls()

        titles = env_get("TITLES", env_get("TITLE_KEYWORDS", "", env_values), env_values)
        locations = env_get("LOCATIONS", env_get("LOCATION_KEYWORDS", "", env_values), env_values)
        if titles:
            cfg.titles = split_list(titles)
        if locations:
            cfg.locations = split_list(locations)

        cfg.data_dir = Path(env_get("DATA_DIR", str(cfg.data_dir), env_values))
        cfg.run_history_file = Path(
            env_get(
                "RUN_HISTORY_FILE",
                str(cfg.data_dir / "run_history.json"),
                env_values,
            )
        )
        cfg.search_terms_file = Path(
            env_get(
                "SEARCH_TERMS_FILE",
                str(cfg.data_dir / "search_terms.csv"),
                env_values,
            )
        )
        cfg.max_boards_per_site = int(
            env_get("MAX_BOARDS_PER_SITE", str(cfg.max_boards_per_site), env_values)
        )
        cfg.auto_discover = env_get(
            "AUTO_DISCOVER", "1", env_values
        ).lower() not in ("0", "false", "no")
        cfg.discovery_probe_limit = max(0, int(
            env_get("DISCOVERY_PROBE_LIMIT", str(cfg.discovery_probe_limit), env_values)
        ))
        cfg.harvest_cache_urls = max(0, int(
            env_get("HARVEST_CACHE_URLS", str(cfg.harvest_cache_urls), env_values)
        ))
        cfg.harvest_store_rows = max(0, int(
            env_get("HARVEST_STORE_ROWS", str(cfg.harvest_store_rows), env_values)
        ))
        cfg.harvest_contact_rows = max(0, int(
            env_get("HARVEST_CONTACT_ROWS", str(cfg.harvest_contact_rows), env_values)
        ))
        cfg.harvest_contact_payloads = max(0, int(
            env_get("HARVEST_CONTACT_PAYLOADS", str(cfg.harvest_contact_payloads), env_values)
        ))
        cfg.exploration_ratio = min(0.5, max(0.0, float(
            env_get("EXPLORATION_RATIO", str(cfg.exploration_ratio), env_values)
        )))
        cfg.recovery_ratio = min(0.5, max(0.0, float(
            env_get("RECOVERY_RATIO", str(cfg.recovery_ratio), env_values)
        )))
        cfg.boards_file = Path(
            env_get("BOARDS_FILE", str(cfg.data_dir / "boards.csv"), env_values)
        )
        cfg.seeds_dir = Path(
            env_get("SEEDS_DIR", str(cfg.data_dir / "seeds"), env_values)
        )
        cfg.state_db_file = Path(
            env_get("STATE_DB_FILE", str(cfg.data_dir / "state.db"), env_values)
        )
        cfg.use_state_db = env_get("USE_STATE_DB", "1", env_values).lower() not in (
            "0", "false", "no",
        )
        cfg.suppress_reposts = env_get(
            "SUPPRESS_REPOSTS", "1", env_values
        ).lower() not in ("0", "false", "no")
        cfg.out_dir = Path(env_get("OUT_DIR", str(cfg.out_dir), env_values))
        cfg.delay = float(env_get("REQUEST_DELAY", str(cfg.delay), env_values))
        cfg.board_delay = float(
            env_get("BOARD_DELAY", str(cfg.board_delay), env_values)
        )
        cfg.board_jitter = float(
            env_get("BOARD_JITTER", str(cfg.board_jitter), env_values)
        )
        cfg.delay_jitter = float(
            env_get("DELAY_JITTER", str(cfg.delay_jitter), env_values)
        )
        cfg.timeout = int(env_get("HTTP_TIMEOUT", str(cfg.timeout), env_values))
        cfg.workers = max(
            1, int(env_get("SCRAPE_WORKERS", str(cfg.workers), env_values))
        )
        cfg.proxy = env_get("PROXY_URL", "", env_values)
        cfg.user_agent = env_get("USER_AGENT", cfg.user_agent, env_values)
        cfg.require_location_match = env_get(
            "REQUIRE_LOCATION_MATCH", "1", env_values
        ).lower() not in ("0", "false", "no")
        cfg.india_only = env_get("INDIA_ONLY", "1", env_values).lower() not in (
            "0", "false", "no",
        )
        cfg.us_visa_friendly = env_get(
            "US_VISA_FRIENDLY", "0", env_values
        ).lower() in ("1", "true", "yes")
        cfg.persist_boards = env_get("PERSIST_BOARDS", "1", env_values).lower() not in (
            "0", "false", "no",
        )
        cfg.max_workday_details = int(
            env_get("MAX_WORKDAY_DETAILS", str(cfg.max_workday_details), env_values)
        )
        cfg.max_smartrecruiters_details = int(
            env_get(
                "MAX_SMARTRECRUITERS_DETAILS",
                str(cfg.max_smartrecruiters_details),
                env_values,
            )
        )
        cfg.max_binary_details = int(
            env_get("MAX_BINARY_DETAILS", str(cfg.max_binary_details), env_values)
        )
        cfg.max_feed_jobs = int(
            env_get("MAX_FEED_JOBS", str(cfg.max_feed_jobs), env_values)
        )
        cfg.max_jibe_jobs = int(
            env_get("MAX_JIBE_JOBS", str(cfg.max_jibe_jobs), env_values)
        )
        cfg.max_internshala_queries = int(
            env_get(
                "MAX_INTERNSHALA_QUERIES",
                str(cfg.max_internshala_queries),
                env_values,
            )
        )
        cfg.max_hirist_queries = int(
            env_get(
                "MAX_HIRIST_QUERIES",
                str(cfg.max_hirist_queries),
                env_values,
            )
        )
        cfg.max_cutshort_pages = int(
            env_get(
                "MAX_CUTSHORT_PAGES",
                str(cfg.max_cutshort_pages),
                env_values,
            )
        )
        workday_terms = env_get("WORKDAY_TERMS", "", env_values)
        if workday_terms:
            cfg.workday_terms = split_list(workday_terms)
        cfg.description_limit = int(
            env_get("DESCRIPTION_LIMIT", str(cfg.description_limit), env_values)
        )
        cfg.skip_senior = env_get("SKIP_SENIOR", "1", env_values).lower() not in (
            "0", "false", "no",
        )
        cfg.max_years = int(env_get("MAX_YEARS", str(cfg.max_years), env_values))
        cfg.max_age_days = int(
            env_get("MAX_AGE_DAYS", str(cfg.max_age_days), env_values)
        )
        cfg.raw_cache_hours = int(
            env_get("RAW_CACHE_HOURS", str(cfg.raw_cache_hours), env_values)
        )
        cfg.use_raw_cache = env_get("USE_RAW_CACHE", "1", env_values).lower() not in (
            "0", "false", "no",
        )
        cfg.robots_check = env_get("ROBOTS_CHECK", "1", env_values).lower() not in (
            "0", "false", "no",
        )
        sites = env_get("SITES", "", env_values)
        if sites:
            cfg.sites = [s.strip().lower() for s in split_list(sites)]

        # The search term matrix (search_terms.csv) is the source of truth for
        # which title x location combinations are searched.  It overrides the
        # env vars; CLI flags still win over everything.
        matrix = load_search_matrix(cfg.search_terms_file)
        if matrix is not None:
            active_titles = [t for t in matrix.titles if matrix.cells.get(t)]
            active_locations = [
                loc for loc in matrix.locations
                if any(loc in matrix.cells.get(t, []) for t in active_titles)
            ]
            if active_titles and active_locations:
                cfg.matrix = matrix
                cfg.titles = active_titles
                cfg.locations = active_locations
        else:
            write_search_matrix(cfg.search_terms_file, cfg.titles, cfg.locations)

        # CLI overrides
        if getattr(args, "titles", None):
            cfg.titles = split_list(args.titles)
            # An explicit --titles list should also drive the keyword-search
            # sources, otherwise the default query order would ignore it.
            cfg.query_titles = list(cfg.titles)
            cfg.matrix = None
        if getattr(args, "locations", None):
            cfg.locations = split_list(args.locations)
            cfg.matrix = None
        if getattr(args, "out", None):
            cfg.out_dir = Path(args.out)
        if getattr(args, "boards_file", None):
            cfg.boards_file = Path(args.boards_file)
        if getattr(args, "sites", None):
            cfg.sites = [s.strip().lower() for s in split_list(args.sites)]
        if getattr(args, "max_boards", None):
            cfg.max_boards_per_site = args.max_boards
        if getattr(args, "delay", None) is not None:
            cfg.delay = args.delay
        if getattr(args, "workers", None) is not None:
            cfg.workers = max(1, args.workers)
        if getattr(args, "no_raw_cache", False):
            cfg.use_raw_cache = False
        if getattr(args, "no_state_db", False):
            cfg.use_state_db = False
        if getattr(args, "keep_reposts", False):
            cfg.suppress_reposts = False
        if getattr(args, "no_india_only", False):
            cfg.india_only = False
        if getattr(args, "us_visa_friendly", False):
            cfg.us_visa_friendly = True
        if getattr(args, "no_robots_check", False):
            cfg.robots_check = False
        if getattr(args, "no_auto_discover", False):
            cfg.auto_discover = False
        if getattr(args, "discover_probes", None) is not None:
            cfg.discovery_probe_limit = max(0, int(args.discover_probes))
        if getattr(args, "quick", False):
            cfg.max_boards_per_site = 3
            cfg.max_workday_details = 10
            cfg.discovery_probe_limit = min(cfg.discovery_probe_limit, 3)
            cfg.delay = max(cfg.delay, 0.4)
        return cfg


# --------------------------------------------------------------------------- #
# HTTP client
# --------------------------------------------------------------------------- #
class Client:
    def __init__(self, cfg: Config) -> None:
        self.cfg = cfg
        self.raw_cache = RawCache(cfg.raw_cache_dir, cfg.raw_cache_hours, cfg.use_raw_cache)
        # The persistent job-state store is optional so a --no-state-db run
        # behaves exactly like the pre-delta scraper.
        self.store = (
            StateStore(cfg.state_db_file, hours=24, enabled=cfg.use_state_db)
            if cfg.use_state_db
            else None
        )
        self._local = threading.local()
        # Throttling is per host: one lock and one clock per host so workers on
        # different boards never queue behind each other.  A single global
        # clock serialised the whole run to ~2 requests/second.
        self._throttle_lock = threading.Lock()
        self._host_locks: dict[str, threading.Lock] = {}
        self._host_last: dict[str, float] = {}
        self.request_count = 0
        # Per-board HTTP outcome for the fetch that is currently running in this
        # thread.  Fetchers swallow their exceptions and return [], so this is
        # how the scrape loop tells "alive board with no matches" (ok) apart
        # from "404 / timeout / blocked" (failed) when it updates health.
        self._board_ctx = threading.local()
        self.board_outcomes: dict[tuple[str, str], list[Any]] = {}
        self.detail_failures: dict[tuple[str, str], int] = {}
        self._outcomes_lock = threading.Lock()

    # -- board health bookkeeping ----------------------------------------- #
    def begin_board(self, site: str, board: str) -> None:
        """Tag the current worker thread with the board it is fetching."""
        self._board_ctx.site = site
        self._board_ctx.board = board

    def note_board_result(self, ok: bool, error: str = "") -> None:
        """Record one HTTP result for the board tagged on this thread."""
        site = getattr(self._board_ctx, "site", None)
        board = getattr(self._board_ctx, "board", None)
        if not site or not board:
            return
        with self._outcomes_lock:
            record = self.board_outcomes.setdefault((site, board), [0, 0, ""])
            if ok:
                record[0] += 1
            else:
                record[1] += 1
                record[2] = error

    def board_outcome(self, site: str, board: str) -> tuple[bool, str]:
        """``(failed, error)`` for a board.

        A board only counts as failed when every request it made failed.  One
        good request is enough to keep it enabled, so a single flaky keyword
        inside Workday cannot disable the whole tenant.
        """
        with self._outcomes_lock:
            record = self.board_outcomes.get((site, board))
            if not record:
                return False, ""
            ok_count, fail_count, error = record
            return (ok_count == 0 and fail_count > 0), error

    def board_request_counts(self, site: str, board: str) -> int:
        """Requests made for one board, including successful cache-free probes."""
        with self._outcomes_lock:
            record = self.board_outcomes.get((site, board))
            return int(record[0] + record[1]) if record else 0

    def note_detail_failure(self, error: str = "") -> None:
        """Count a per-posting detail failure without failing the whole board."""
        site = getattr(self._board_ctx, "site", None)
        board = getattr(self._board_ctx, "board", None)
        if not site or not board:
            return
        with self._outcomes_lock:
            key = (str(site), str(board))
            self.detail_failures[key] = self.detail_failures.get(key, 0) + 1

    def detail_failure_count(self, site: str, board: str) -> int:
        with self._outcomes_lock:
            return int(self.detail_failures.get((site, board), 0))

    def _make_session(self) -> requests.Session:
        retry = Retry(
            total=3,
            backoff_factor=1.2,
            status_forcelist=(429, 500, 502, 503, 504),
            allowed_methods=frozenset({"GET", "POST"}),
            respect_retry_after_header=True,
        )
        pool = max(8, self.cfg.workers * 2)
        adapter = HTTPAdapter(max_retries=retry, pool_connections=pool, pool_maxsize=pool)
        session = requests.Session()
        session.mount("https://", adapter)
        session.mount("http://", adapter)
        session.headers.update({
            "User-Agent": self.cfg.user_agent,
            "Accept-Language": "en-US,en;q=0.9",
        })
        return session

    @property
    def session(self) -> requests.Session:
        # requests.Session is not safe to share across threads, so each worker
        # gets its own connection pool.
        session = getattr(self._local, "session", None)
        if session is None:
            session = self._make_session()
            self._local.session = session
        return session

    def _throttle(self, host: str = "") -> None:
        # Per-host clock.  Board APIs get a short delay; repost hosts
        # keep the full, polite REQUEST_DELAY.
        key = (host or "").lower()
        base, jitter = self._delay_for(key)
        target = base + (random.uniform(0.0, jitter) if jitter > 0 else 0.0)
        with self._throttle_lock:
            lock = self._host_locks.get(key)
            if lock is None:
                lock = self._host_locks[key] = threading.Lock()
        with lock:
            elapsed = time.monotonic() - self._host_last.get(key, 0.0)
            if elapsed < target:
                time.sleep(target - elapsed)
            self._host_last[key] = time.monotonic()
        with self._throttle_lock:
            self.request_count += 1

    # Hosts that punish rapid requests (search engines and repost boards).
    SENSITIVE_HOST_PARTS = (
        "linkedin.com",
        "naukri.com",
        "indeed.com",
    )

    def is_sensitive_host(self, host: str) -> bool:
        host = (host or "").lower()
        return any(part in host for part in self.SENSITIVE_HOST_PARTS)

    def _delay_for(self, host: str) -> tuple[float, float]:
        if self.is_sensitive_host(host):
            return (self.cfg.delay, self.cfg.delay_jitter)
        return (self.cfg.board_delay, self.cfg.board_jitter)

    def _proxies(self) -> dict[str, str] | None:
        if not self.cfg.proxy:
            return None
        return {"http": self.cfg.proxy, "https": self.cfg.proxy}

    def get(self, url: str, **kwargs: Any) -> requests.Response:
        self._throttle(urlparse(url).netloc)
        kwargs.setdefault("timeout", self.cfg.timeout)
        proxies = self._proxies()
        if proxies:
            kwargs.setdefault("proxies", proxies)
        try:
            response = self.session.get(url, **kwargs)
            response.raise_for_status()
        except requests.RequestException as exc:
            status = getattr(getattr(exc, "response", None), "status_code", "")
            self.note_board_result(False, f"{status} {exc}".strip())
            raise
        self.note_board_result(True)
        return response

    def get_text(self, url: str) -> str:
        return self.get(url).text

    def get_json(self, url: str) -> Any:
        return self.get(url).json()

    def post_json(self, url: str, payload: Any) -> Any:
        self._throttle(urlparse(url).netloc)
        kwargs: dict[str, Any] = {"json": payload, "timeout": self.cfg.timeout}
        proxies = self._proxies()
        if proxies:
            kwargs["proxies"] = proxies
        try:
            response = self.session.post(url, **kwargs)
            response.raise_for_status()
        except requests.RequestException as exc:
            status = getattr(getattr(exc, "response", None), "status_code", "")
            self.note_board_result(False, f"{status} {exc}".strip())
            raise
        self.note_board_result(True)
        return response.json()

    # -- cached variants -------------------------------------------------- #
    # Board listings rarely change within a day.  These wrappers store the raw
    # payload on disk and replay it on the next run.
    def get_json_cached(self, url: str) -> Any:
        cached = self.raw_cache.get("GET", url)
        if cached is not None:
            return json.loads(cached)
        response = self.get(url)
        self.raw_cache.put("GET", url, None, response.text)
        return response.json()

    def get_text_cached(self, url: str) -> str:
        cached = self.raw_cache.get("GET", url)
        if cached is not None:
            return cached
        text = self.get_text(url)
        self.raw_cache.put("GET", url, None, text)
        return text

    def post_json_cached(self, url: str, payload: Any) -> Any:
        cached = self.raw_cache.get("POST", url, payload)
        if cached is not None:
            return json.loads(cached)
        data = self.post_json(url, payload)
        self.raw_cache.put("POST", url, payload, json.dumps(data))
        return data


# --------------------------------------------------------------------------- #
# Job record
# --------------------------------------------------------------------------- #
@dataclass
class Job:
    site: str
    title: str
    company: str = ""
    location_raw: str = ""
    employment_type: str = ""
    posted_at_utc: str = ""
    posted_date: str = ""
    updated_at_utc: str = ""
    source_posted_text: str = ""
    job_id: str = ""
    job_url: str = ""
    apply_url: str = ""
    form_url: str = ""
    source_page: str = ""
    description: str = ""
    country: str = ""
    city: str = ""
    level: str = LEVEL_NONE
    matched_title: str = ""
    matched_location: str = ""
    retrieved_at_utc: str = ""
    retrieved_at_local: str = ""
    country_hint: str = ""
    city_hint: str = ""
    # The board/tenant the row came from (used by the seen-jobs store to scope
    # closures).  Feeds and query sources use a pseudo-board such as "feed".
    board: str = ""
    # True when this fingerprint was not present in the previous run's store.
    is_new: bool = False
    fingerprint: str = ""
    # 0-100 fit score computed by scoring.py.
    score: float = 0.0

    def as_row(self) -> dict[str, Any]:
        return {
            "SITE": self.site,
            "JOB POSITION": self.title,
            "LEVEL OF ENTRY": self.level,
            "COUNTRY": self.country,
            "CITY": self.city,
            "COMPANY": self.company,
            "SCORE": self.score,
            "LOCATION (RAW)": self.location_raw,
            "EMPLOYMENT TYPE": self.employment_type,
            "POSTED AT (UTC)": self.posted_at_utc,
            "POSTED DATE": self.posted_date,
            "UPDATED AT (UTC)": self.updated_at_utc,
            "SOURCE POSTED TEXT": self.source_posted_text,
            "JOB ID": self.job_id,
            "JOB URL": self.job_url,
            "APPLY URL": self.apply_url,
            "GOOGLE FORM": self.form_url,
            "SOURCE PAGE": self.source_page,
            "RETRIEVED AT (UTC)": self.retrieved_at_utc,
            "RETRIEVED AT (LOCAL)": self.retrieved_at_local,
            "MATCHED TITLE KEYWORD": self.matched_title,
            "MATCHED LOCATION KEYWORD": self.matched_location,
            "NEW THIS RUN": "1" if self.is_new else "",
            "DESCRIPTION": self.description,
        }

    def content_key(self) -> str:
        """Company+title identity, independent of the board's rotating id."""
        return content_key(self.company, self.title)

    def content_hash(self) -> str:
        """Stable hash of the fields that matter for change detection."""
        raw = "\n".join([
            self.title or "",
            self.company or "",
            self.location_raw or "",
            self.apply_url or "",
            (self.description or "")[:2000],
        ])
        return hashlib.sha1(raw.encode("utf-8")).hexdigest()

    def state_entry(self) -> dict[str, Any]:
        """The row shape the SQLite state store persists and diffs."""
        fingerprint = self.fingerprint or job_fingerprint(
            self.site, self.job_id, self.apply_url, self.job_url,
            self.title, self.company,
        )
        self.fingerprint = fingerprint
        return {
            "fingerprint": fingerprint,
            "site": self.site,
            "board": self.board or self.site,
            "job_id": self.job_id,
            "company": self.company,
            "title": self.title,
            "location_raw": self.location_raw,
            "country": self.country,
            "city": self.city,
            "apply_url": self.apply_url,
            "job_url": self.job_url,
            "content_hash": self.content_hash(),
            "row_json": json.dumps(self.as_row(), ensure_ascii=False),
        }




class RawCache:
    """Stores raw board responses on disk.

    Re-runs then re-parse the stored payloads instead of hitting every board
    again, which keeps repeated scrapes cheap and lets a parsing fix be replayed
    over the same data.  Entries expire after `hours`.
    """

    def __init__(self, directory: Path, hours: int, enabled: bool = True) -> None:
        self.directory = directory
        self.hours = hours
        self.enabled = enabled
        self.hits = 0
        self.misses = 0
        self.stores = 0
        self._lock = threading.Lock()

    @staticmethod
    def _key(method: str, url: str, payload: Any = None) -> str:
        raw = f"{method}\n{url}"
        if payload is not None:
            raw += "\n" + json.dumps(payload, sort_keys=True)
        return hashlib.sha1(raw.encode("utf-8")).hexdigest()

    def _path(self, key: str) -> Path:
        return self.directory / f"{key}.json"

    def get(self, method: str, url: str, payload: Any = None) -> str | None:
        if not self.enabled:
            return None
        path = self._path(self._key(method, url, payload))
        if not path.is_file():
            with self._lock:
                self.misses += 1
            return None
        try:
            entry = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            with self._lock:
                self.misses += 1
            return None
        fetched = parse_iso(entry.get("fetched_at"))
        if not fetched or (now_utc() - fetched).total_seconds() / 3600.0 > self.hours:
            with self._lock:
                self.misses += 1
            return None
        body = entry.get("body")
        if not isinstance(body, str):
            with self._lock:
                self.misses += 1
            return None
        with self._lock:
            self.hits += 1
        return body

    def put(self, method: str, url: str, payload: Any, body: str) -> None:
        if not self.enabled:
            return
        key = self._key(method, url, payload)
        path = self._path(key)
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(
                json.dumps({
                    "method": method,
                    "url": url,
                    "payload": payload,
                    "fetched_at": iso_utc(now_utc()),
                    "body": body,
                }),
                encoding="utf-8",
            )
        except OSError:
            return
        with self._lock:
            self.stores += 1




# Workday boards are addressed as <host>/<site>.  A single-segment Workday URL
# is usually a job posting, not a board, and the two are told apart by the
# requisition id the job slugs always carry ("..._JR10449781",
# "..._j000704043", "..._1209758-1").
WORKDAY_REQUISITION_RE = re.compile(r"(?:_j\d{4,}|_jr\d{5,}|\d{6,})", re.IGNORECASE)
# Workday job URLs may carry a locale prefix: /en-US/{site}/job/...
WORKDAY_LOCALE_RE = re.compile(r"[a-z]{2}(?:[-_][a-z]{2})?", re.IGNORECASE)
# Statuses that mean the board itself is unusable, not that one query failed.
# 422 is Workday's "this tenant is not on this data centre" answer.
WORKDAY_DEAD_STATUSES = frozenset({400, 403, 404, 410, 422})
WORKDAY_STATUS_REASONS = {
    400: "rejected the search payload",
    403: "blocked",
    404: "board not found",
    410: "board removed",
    422: "wrong data centre or retired tenant",
}


def board_key_from_url(url: str) -> tuple[str, str] | None:
    """Map a job-board URL to (site, board key)."""
    try:
        parsed = urlparse(url)
    except ValueError:
        return None
    host = (parsed.netloc or "").lower()
    path = (parsed.path or "").strip("/")
    parts = [part for part in path.split("/") if part]

    if host.endswith("greenhouse.io"):
        board = None
        if parts and parts[0] != "embed":
            board = parts[0]
        else:
            board = parse_qs(parsed.query).get("for", [None])[0]
        if board:
            return "greenhouse", board

    if host == "jobs.lever.co" or host.endswith(".jobs.lever.co"):
        if parts:
            return "lever", parts[0]

    if host == "jobs.ashbyhq.com" or host.endswith(".jobs.ashbyhq.com"):
        board = None
        if parts and parts[0] != "embed":
            board = parts[0]
        else:
            board = parse_qs(parsed.query).get("for", [None])[0]
        if board:
            return "ashby", board

    if host.endswith("myworkdayjobs.com"):
        # The cxs API path already names the site:
        #   /wday/cxs/{tenant}/{site}/jobs
        if len(parts) >= 4 and parts[0].lower() == "wday" and parts[1].lower() == "cxs":
            site = parts[3]
        else:
            rest = list(parts)
            if rest and WORKDAY_LOCALE_RE.fullmatch(rest[0]):
                rest = rest[1:]
            # The site is the first path segment.  A URL that starts at /job/
            # or /apply/ is a posting with no board slug in it.
            site = rest[0] if rest else ""
            if site.lower() in {"job", "apply"}:
                site = ""
        if site and not WORKDAY_REQUISITION_RE.search(site):
            return "workday", f"{host}/{site}"

    if host.endswith("smartrecruiters.com"):
        # https://jobs.smartrecruiters.com/{company}/{posting-id}-{slug}
        if parts and parts[0].lower() not in {"www", "api"}:
            return "smartrecruiters", parts[0]

    if host == "apply.workable.com":
        # https://apply.workable.com/{account}/j/{shortcode}
        if parts and parts[0].lower() not in {"j", "api", "www"}:
            return "workable", parts[0]
    if host.endswith(".workable.com"):
        sub = host[: -len(".workable.com")]
        if sub and sub not in {"www", "apply", "api"}:
            return "workable", sub

    if host.endswith(".recruitee.com"):
        sub = host[: -len(".recruitee.com")]
        if sub and sub not in {"www", "api"}:
            return "recruitee", sub

    if host.endswith(".teamtailor.com"):
        sub = host[: -len(".teamtailor.com")]
        if sub and sub not in {"www", "api"}:
            return "teamtailor", sub

    if host.endswith(".breezy.hr"):
        sub = host[: -len(".breezy.hr")]
        if sub and sub not in {"www", "api", "marketing"}:
            return "breezy", sub
    return None




# --------------------------------------------------------------------------- #
# Board list persistence
# --------------------------------------------------------------------------- #
def load_seed_packs(seeds_dir: Path) -> dict[str, list[str]]:
    """Read every ``data/seeds/*.csv`` pack into ``{site: [board]}``.

    A seed pack is a curated list of boards that is merged into the board list
    on every run, so coverage grows without spending search credits.  Rows for
    aggregator boards are dropped, exactly as they are in the main cache.
    """
    packs: dict[str, list[str]] = {}
    if not seeds_dir or not seeds_dir.is_dir():
        return packs
    # India packs load first so their boards sit at the front of each site list
    # and survive the per-site ``MAX_BOARDS_PER_SITE`` cutoff.  The tool is
    # India-only by default, so a curated Indian board outranks a global one.
    paths = sorted(
        seeds_dir.glob("*.csv"),
        key=lambda path: (not path.name.lower().startswith("india"), path.name),
    )
    for path in paths:
        try:
            with path.open("r", encoding="utf-8-sig", newline="") as handle:
                rows = list(csv.DictReader(handle))
        except OSError:
            continue
        for row in rows:
            site = (row.get("site") or "").strip().lower()
            board = (row.get("board") or "").strip()
            if not site or not board:
                continue
            if (site, board.lower()) in AGGREGATOR_BOARDS:
                continue
            bucket = packs.setdefault(site, [])
            if board not in bucket:
                bucket.append(board)
    return packs


def load_boards_file(path: Path, cfg: Config) -> dict[str, list[str]]:
    """Curated seeds first, then the seed packs, then the accumulated cache."""
    boards: dict[str, list[str]] = {site: [] for site in cfg.sites}

    def add(site: str, board: str) -> None:
        boards.setdefault(site, [])
        if board not in boards[site]:
            boards[site].append(board)

    # Curated seed packs load before the hardcoded defaults.  India packs are
    # already ordered first inside ``load_seed_packs``, so the boards most
    # likely to carry Indian roles sit at the front of each site list and
    # survive the per-site ``MAX_BOARDS_PER_SITE`` cutoff.
    for site, seeds in load_seed_packs(cfg.seeds_dir).items():
        for seed in seeds:
            add(site, seed)
    for site, seeds in SEED_BOARDS.items():
        for seed in seeds:
            add(site, seed)
    for site, seeds in EXTRA_SEED_BOARDS.items():
        for seed in seeds:
            add(site, seed)
    if path.is_file():
        # utf-8-sig so a BOM written by another tool does not hide the header.
        with path.open("r", encoding="utf-8-sig", newline="") as handle:
            for row in csv.DictReader(handle):
                site = (row.get("site") or "").strip().lower()
                board = (row.get("board") or "").strip()
                if site and board and (site, board.lower()) not in AGGREGATOR_BOARDS:
                    add(site, board)
    return boards


def harvest_boards_from_jobs(
    jobs: Iterable[Job], cfg: Config, store: StateStore | None = None
) -> dict[str, list[str]]:
    """Turn employer apply links on scraped jobs into new board candidates.

    A feed row often applies through the employer's own ATS
    (Greenhouse, Lever, Ashby, ...).  Those links name a board we can scrape
    directly next run, which is free coverage: no guessing.
    """
    found: dict[str, list[str]] = {}
    enabled = set(cfg.sites)
    for job in jobs:
        for url in (job.apply_url, job.job_url):
            if not url:
                continue
            mapped = board_key_from_url(url)
            if not mapped:
                continue
            site, board = mapped
            if not board or site not in BOARD_SITES or site not in enabled:
                continue
            if (site, board.lower()) in AGGREGATOR_BOARDS:
                continue
            bucket = found.setdefault(site, [])
            if board not in bucket:
                bucket.append(board)
    if store is not None and found:
        store.upsert_boards(found, source="harvest")
    return found


def save_boards_file(path: Path, boards: dict[str, list[str]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.writer(handle)
        writer.writerow(["site", "board"])
        for site in sorted(boards):
            for board in sorted(set(boards[site])):
                writer.writerow([site, board])


# --------------------------------------------------------------------------- #
# Adapters
# --------------------------------------------------------------------------- #
def fetch_greenhouse(client: Client, board: str) -> list[Job]:
    url = f"https://boards-api.greenhouse.io/v1/boards/{quote(board)}/jobs?content=true"
    try:
        data = client.get_json_cached(url)
    except Exception as exc:  # noqa: BLE001
        print(f"    [greenhouse] {board}: {exc}")
        return []
    stamp = now_utc()
    stamp_utc, stamp_local = iso_utc(stamp), iso_local(stamp)
    source_page = f"https://boards.greenhouse.io/{board}"
    jobs: list[Job] = []
    for item in data.get("jobs") or []:
        location = (item.get("location") or {}).get("name", "") or ""
        job_id = str(item.get("id", ""))
        # absolute_url points at the posting; the #app anchor opens the form.
        absolute = item.get("absolute_url") or f"{source_page}/jobs/{job_id}"
        posted = parse_iso(item.get("first_published"))
        updated = parse_iso(item.get("updated_at"))
        jobs.append(Job(
            site="greenhouse",
            title=item.get("title", "") or "",
            company=item.get("company_name") or board,
            location_raw=location,
            employment_type="",
            posted_at_utc=iso_utc(posted),
            posted_date=posted.date().isoformat() if posted else "",
            updated_at_utc=iso_utc(updated),
            source_posted_text=item.get("first_published") or "",
            job_id=job_id,
            job_url=absolute,
            apply_url=f"{absolute}#app",
            form_url=extract_google_form_url(item.get("content")),
            source_page=source_page,
            description=html_to_text(item.get("content")),
            board=board,
            retrieved_at_utc=stamp_utc,
            retrieved_at_local=stamp_local,
        ))
    return jobs


def fetch_lever(client: Client, board: str) -> list[Job]:
    url = f"https://api.lever.co/v0/postings/{quote(board)}"
    try:
        data = client.get_json_cached(url)
    except Exception as exc:  # noqa: BLE001
        print(f"    [lever] {board}: {exc}")
        return []
    if not isinstance(data, list):
        return []
    stamp = now_utc()
    stamp_utc, stamp_local = iso_utc(stamp), iso_local(stamp)
    source_page = f"https://jobs.lever.co/{board}"
    jobs: list[Job] = []
    for item in data:
        categories = item.get("categories") or {}
        locations = categories.get("allLocations") or []
        if not locations and categories.get("location"):
            locations = [categories["location"]]
        location_raw = ", ".join(str(loc) for loc in locations if loc)
        posted = epoch_to_utc(item.get("createdAt"))
        description = item.get("descriptionPlain") or item.get("descriptionBodyPlain") or ""
        jobs.append(Job(
            site="lever",
            title=item.get("text", "") or "",
            company=board,
            location_raw=location_raw,
            employment_type=categories.get("commitment", "") or "",
            posted_at_utc=iso_utc(posted),
            posted_date=posted.date().isoformat() if posted else "",
            source_posted_text=item.get("createdAt") and str(item.get("createdAt")) or "",
            job_id=str(item.get("id", "")),
            job_url=item.get("hostedUrl", "") or "",
            apply_url=item.get("applyUrl", "") or "",
            form_url=extract_google_form_url(description),
            source_page=source_page,
            description=html_to_text(description),
            board=board,
            retrieved_at_utc=stamp_utc,
            retrieved_at_local=stamp_local,
        ))
    return jobs


def fetch_ashby(client: Client, board: str) -> list[Job]:
    url = f"https://api.ashbyhq.com/posting-api/job-board/{quote(board)}"
    try:
        data = client.get_json_cached(url)
    except Exception as exc:  # noqa: BLE001
        print(f"    [ashby] {board}: {exc}")
        return []
    stamp = now_utc()
    stamp_utc, stamp_local = iso_utc(stamp), iso_local(stamp)
    source_page = f"https://jobs.ashbyhq.com/{board}"
    jobs: list[Job] = []
    for item in data.get("jobs") or []:
        if item.get("isListed") is False:
            continue
        locations = [item.get("location") or ""]
        for extra in item.get("secondaryLocations") or []:
            if isinstance(extra, dict):
                locations.append(extra.get("location", ""))
        location_raw = ", ".join(str(loc) for loc in locations if loc)
        posted = parse_iso(item.get("publishedAt"))
        job_url = item.get("jobUrl", "") or ""
        apply_url = item.get("applyUrl") or (
            job_url.rstrip("/") + "/application" if job_url else ""
        )
        jobs.append(Job(
            site="ashby",
            title=item.get("title", "") or "",
            company=board,
            location_raw=location_raw,
            employment_type=item.get("employmentType", "") or "",
            posted_at_utc=iso_utc(posted),
            posted_date=posted.date().isoformat() if posted else "",
            source_posted_text=item.get("publishedAt") or "",
            job_id=str(item.get("id", "")),
            job_url=job_url,
            apply_url=apply_url,
            form_url=extract_google_form_url(item.get("descriptionPlain")),
            source_page=source_page,
            description=html_to_text(item.get("descriptionPlain")),
            board=board,
            retrieved_at_utc=stamp_utc,
            retrieved_at_local=stamp_local,
        ))
    return jobs


def fetch_smartrecruiters(client: Client, board: str, cfg: Config) -> list[Job]:
    """Read a SmartRecruiters board (public postings API).

    The list endpoint carries the metadata; the per-posting endpoint carries the
    description.  Details are fetched only for titles that already match, so a
    board with 200 postings costs a handful of extra requests instead of 200.
    """
    base = f"https://api.smartrecruiters.com/v1/companies/{quote(board)}"
    try:
        data = client.get_json_cached(base + "/postings?limit=100")
    except Exception as exc:  # noqa: BLE001
        print(f"    [smartrecruiters] {board}: {exc}")
        return []
    postings = data.get("content") or []

    def title_related(title: str) -> bool:
        return any(title_matches(title, keyword) for keyword in cfg.titles)

    targets = [item for item in postings if title_related(item.get("name", "") or "")]
    targets = targets[: cfg.max_smartrecruiters_details]
    details: dict[str, dict[str, Any]] = {}

    def fetch_detail(item: dict[str, Any]) -> tuple[str, dict[str, Any]]:
        posting_id = str(item.get("id", ""))
        try:
            return posting_id, client.get_json_cached(f"{base}/postings/{posting_id}")
        except Exception as exc:  # noqa: BLE001
            print(f"    [smartrecruiters] {board} detail {posting_id}: {exc}")
            return posting_id, {}

    if targets:
        with ThreadPoolExecutor(max_workers=max(1, min(cfg.workers, len(targets)))) as pool:
            for posting_id, detail in pool.map(fetch_detail, targets):
                details[posting_id] = detail

    stamp = now_utc()
    stamp_utc, stamp_local = iso_utc(stamp), iso_local(stamp)
    source_page = f"https://jobs.smartrecruiters.com/{board}"
    jobs: list[Job] = []
    for item in postings:
        posting_id = str(item.get("id", ""))
        detail = details.get(posting_id, {})
        sections = ((detail.get("jobAd") or {}).get("sections") or {})
        description = "\n".join(
            str((section or {}).get("text") or "")
            for section in sections.values()
            if isinstance(section, dict)
        )
        location = item.get("location") or {}
        location_parts = [
            location.get("city"),
            location.get("region"),
            location.get("country"),
        ]
        if location.get("remote"):
            location_parts.append("Remote")
        location_raw = ", ".join(str(part) for part in location_parts if part)
        posted = parse_date_any(item.get("releasedDate"))
        employment = item.get("typeOfEmployment") or {}
        job_url = detail.get("postingUrl") or (
            f"https://jobs.smartrecruiters.com/{board}/{posting_id}"
        )
        apply_url = detail.get("applyUrl") or job_url
        jobs.append(Job(
            site="smartrecruiters",
            title=item.get("name", "") or "",
            company=(item.get("company") or {}).get("name") or board,
            location_raw=location_raw,
            employment_type=(
                employment.get("label", "") if isinstance(employment, dict) else str(employment)
            ),
            posted_at_utc=iso_utc(posted),
            posted_date=posted.date().isoformat() if posted else "",
            source_posted_text=item.get("releasedDate") or "",
            job_id=posting_id,
            job_url=job_url,
            apply_url=apply_url,
            form_url=extract_google_form_url(description),
            source_page=source_page,
            description=html_to_text(description),
            board=board,
            retrieved_at_utc=stamp_utc,
            retrieved_at_local=stamp_local,
        ))
    return jobs


def fetch_workable(client: Client, board: str) -> list[Job]:
    """Read a Workable board through its public widget JSON."""
    url = f"https://apply.workable.com/api/v1/widget/accounts/{quote(board)}?details=true"
    try:
        data = client.get_json_cached(url)
    except Exception as exc:  # noqa: BLE001
        print(f"    [workable] {board}: {exc}")
        return []
    stamp = now_utc()
    stamp_utc, stamp_local = iso_utc(stamp), iso_local(stamp)
    source_page = f"https://apply.workable.com/{board}/"
    jobs: list[Job] = []
    for item in data.get("jobs") or []:
        location_parts: list[str] = []
        for loc in item.get("locations") or []:
            if not isinstance(loc, dict):
                continue
            joined = ", ".join(
                str(part) for part in (loc.get("city"), loc.get("region"), loc.get("country")) if part
            )
            if joined and joined not in location_parts:
                location_parts.append(joined)
        if not location_parts:
            joined = ", ".join(
                str(part)
                for part in (item.get("city"), item.get("state"), item.get("country"))
                if part
            )
            if joined:
                location_parts.append(joined)
        if item.get("telecommuting"):
            location_parts.append("Remote")
        location_raw = ", ".join(location_parts)
        posted = parse_date_any(item.get("published_on") or item.get("created_at"))
        job_url = item.get("url") or item.get("shortlink") or ""
        apply_url = item.get("application_url") or job_url
        jobs.append(Job(
            site="workable",
            title=item.get("title", "") or "",
            company=(data.get("name") or board),
            location_raw=location_raw,
            employment_type=item.get("employment_type", "") or "",
            posted_at_utc=iso_utc(posted),
            posted_date=posted.date().isoformat() if posted else "",
            source_posted_text=str(item.get("published_on") or item.get("created_at") or ""),
            job_id=str(item.get("shortcode") or item.get("code") or ""),
            job_url=job_url,
            apply_url=apply_url,
            form_url=extract_google_form_url(item.get("description")),
            source_page=source_page,
            description=html_to_text(item.get("description")),
            board=board,
            retrieved_at_utc=stamp_utc,
            retrieved_at_local=stamp_local,
        ))
    return jobs


def fetch_recruitee(client: Client, board: str) -> list[Job]:
    """Read a Recruitee board (public offers API)."""
    url = f"https://{board}.recruitee.com/api/offers/"
    try:
        data = client.get_json_cached(url)
    except Exception as exc:  # noqa: BLE001
        print(f"    [recruitee] {board}: {exc}")
        return []
    stamp = now_utc()
    stamp_utc, stamp_local = iso_utc(stamp), iso_local(stamp)
    source_page = f"https://{board}.recruitee.com/"
    jobs: list[Job] = []
    for item in data.get("offers") or []:
        location_parts: list[str] = []
        for loc in item.get("locations") or []:
            if not isinstance(loc, dict):
                continue
            name = loc.get("name") or ", ".join(
                str(part) for part in (loc.get("city"), loc.get("country")) if part
            )
            if name and name not in location_parts:
                location_parts.append(name)
        if not location_parts:
            fallback = item.get("location") or item.get("city") or ""
            if fallback:
                location_parts.append(str(fallback))
        if item.get("remote"):
            location_parts.append("Remote")
        location_raw = ", ".join(location_parts)
        posted = parse_date_any(item.get("published_at") or item.get("created_at"))
        description = "\n".join(
            str(part or "")
            for part in (item.get("description"), item.get("requirements"))
            if part
        )
        job_url = item.get("careers_url") or (
            f"https://{board}.recruitee.com/o/{item.get('slug', '')}"
        )
        apply_url = item.get("careers_apply_url") or job_url
        jobs.append(Job(
            site="recruitee",
            title=item.get("title", "") or "",
            company=item.get("company_name") or board,
            location_raw=location_raw,
            employment_type=item.get("employment_type_code", "") or "",
            posted_at_utc=iso_utc(posted),
            posted_date=posted.date().isoformat() if posted else "",
            source_posted_text=str(item.get("published_at") or item.get("created_at") or ""),
            job_id=str(item.get("id") or item.get("guid") or ""),
            job_url=job_url,
            apply_url=apply_url,
            form_url=extract_google_form_url(description),
            source_page=source_page,
            description=html_to_text(description),
            board=board,
            retrieved_at_utc=stamp_utc,
            retrieved_at_local=stamp_local,
        ))
    return jobs


def fetch_teamtailor(client: Client, board: str) -> list[Job]:
    """Read a Teamtailor board (public JSON Feed with a schema.org JobPosting)."""
    url = f"https://{board}.teamtailor.com/jobs.json"
    try:
        data = client.get_json_cached(url)
    except Exception as exc:  # noqa: BLE001
        print(f"    [teamtailor] {board}: {exc}")
        return []
    stamp = now_utc()
    stamp_utc, stamp_local = iso_utc(stamp), iso_local(stamp)
    source_page = f"https://{board}.teamtailor.com/jobs"
    jobs: list[Job] = []
    for item in data.get("items") or []:
        posting = item.get("_jobposting") or {}
        if isinstance(posting, list):
            posting = posting[0] if posting else {}
        location = posting.get("jobLocation") or {}
        if isinstance(location, list):
            location = location[0] if location else {}
        address = (location.get("address") or {}) if isinstance(location, dict) else {}
        location_parts = [
            address.get("addressLocality"),
            address.get("addressRegion"),
            address.get("addressCountry"),
        ]
        if posting.get("jobLocationType") == "TELECOMMUTE":
            location_parts.append("Remote")
        location_raw = ", ".join(str(part) for part in location_parts if part)
        posted = parse_date_any(item.get("date_published"))
        employment = posting.get("employmentType") or ""
        if isinstance(employment, list):
            employment = ", ".join(str(part) for part in employment)
        description = item.get("content_html") or ""
        job_url = item.get("url") or ""
        jobs.append(Job(
            site="teamtailor",
            title=item.get("title", "") or "",
            company=(posting.get("hiringOrganization") or {}).get("name") or board,
            location_raw=location_raw,
            employment_type=str(employment),
            posted_at_utc=iso_utc(posted),
            posted_date=posted.date().isoformat() if posted else "",
            source_posted_text=item.get("date_published") or "",
            job_id=str(item.get("id") or ""),
            job_url=job_url,
            apply_url=job_url,
            form_url=extract_google_form_url(description),
            source_page=source_page,
            description=html_to_text(description),
            board=board,
            retrieved_at_utc=stamp_utc,
            retrieved_at_local=stamp_local,
        ))
    return jobs


def fetch_breezy(client: Client, board: str) -> list[Job]:
    """Read a Breezy HR board (public JSON list)."""
    url = f"https://{board}.breezy.hr/json"
    try:
        data = client.get_json_cached(url)
    except Exception as exc:  # noqa: BLE001
        print(f"    [breezy] {board}: {exc}")
        return []
    if not isinstance(data, list):
        return []
    stamp = now_utc()
    stamp_utc, stamp_local = iso_utc(stamp), iso_local(stamp)
    source_page = f"https://{board}.breezy.hr/"
    jobs: list[Job] = []
    for item in data:
        if not isinstance(item, dict):
            continue
        location = item.get("location") or {}
        country = (location.get("country") or {}).get("name") if isinstance(location.get("country"), dict) else ""
        state = (location.get("state") or {}).get("name") if isinstance(location.get("state"), dict) else ""
        location_parts = [location.get("city"), state, country]
        if location.get("is_remote"):
            location_parts.append("Remote")
        location_raw = location.get("name") or ", ".join(
            str(part) for part in location_parts if part
        )
        posted = parse_date_any(item.get("published_date"))
        employment = item.get("type") or {}
        job_url = item.get("url") or ""
        jobs.append(Job(
            site="breezy",
            title=item.get("name", "") or "",
            company=(item.get("company") or {}).get("name") or board,
            location_raw=location_raw,
            employment_type=(
                employment.get("name", "") if isinstance(employment, dict) else str(employment)
            ),
            posted_at_utc=iso_utc(posted),
            posted_date=posted.date().isoformat() if posted else "",
            source_posted_text=item.get("published_date") or "",
            job_id=str(item.get("id") or item.get("friendly_id") or ""),
            job_url=job_url,
            apply_url=job_url,
            form_url="",
            source_page=source_page,
            description="",
            board=board,
            retrieved_at_utc=stamp_utc,
            retrieved_at_local=stamp_local,
        ))
    return jobs


# --------------------------------------------------------------------------- #
# Binary (binary.so) - Next.js ATS
# --------------------------------------------------------------------------- #
_BINARY_FLIGHT_RE = re.compile(
    r'self\.__next_f\.push\(\[1,("(?:[^"\\]|\\.)*")\]\)', re.S
)


def binary_flight_text(html: str) -> str:
    """Reassemble the Next.js RSC payload embedded in a Binary page."""
    parts: list[str] = []
    for raw in _BINARY_FLIGHT_RE.findall(html or ""):
        try:
            parts.append(json.loads(raw))
        except (ValueError, TypeError):
            continue
    return "".join(parts)


def _balanced_json(text: str, start: int) -> str | None:
    """Return the JSON object starting at ``start`` (which must be ``{``)."""
    depth = 0
    in_string = False
    escaped = False
    for index in range(start, len(text)):
        char = text[index]
        if in_string:
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == '"':
                in_string = False
            continue
        if char == '"':
            in_string = True
        elif char == "{":
            depth += 1
        elif char == "}":
            depth -= 1
            if depth == 0:
                return text[start:index + 1]
    return None


def _json_object_after(text: str, key: str) -> dict[str, Any] | None:
    """The object value that follows ``"key":`` in an RSC payload."""
    marker = f'"{key}":'
    start = text.find(marker)
    if start < 0:
        return None
    brace = text.find("{", start + len(marker))
    if brace < 0:
        return None
    candidate = _balanced_json(text, brace)
    if not candidate:
        return None
    try:
        data = json.loads(candidate)
    except ValueError:
        return None
    return data if isinstance(data, dict) else None


def _json_object_containing(
    text: str, key: str, window: int = 8000
) -> dict[str, Any] | None:
    """The smallest object containing ``"key"`` (for inline RSC records)."""
    marker = f'"{key}"'
    position = text.find(marker)
    if position < 0:
        return None
    floor = max(0, position - window)
    for start in range(position, floor - 1, -1):
        if text[start] != "{":
            continue
        candidate = _balanced_json(text, start)
        if not candidate:
            continue
        try:
            data = json.loads(candidate)
        except ValueError:
            continue
        if isinstance(data, dict) and key in data:
            return data
    return None


def _binary_flight_row(text: str, reference: str) -> str:
    """Resolve an RSC text reference such as ``$48`` to its row body."""
    ref = (reference or "").strip()
    match = re.fullmatch(r"\$([0-9a-fA-F]+)", ref)
    if not match:
        return "" if ref.startswith("$") else ref
    row = re.search(
        rf"(?m)^{re.escape(match.group(1))}:T([0-9a-fA-F]+),", text
    )
    if not row:
        return ""
    length = int(row.group(1), 16)
    return text[row.end():row.end() + length]


def _binary_locations(value: Any) -> list[str]:
    """Normalise Binary's ``locations`` field to a list of real place names.

    The RSC payload sometimes serialises an absent location as the string
    ``"$undefined"`` rather than ``null``, so a bare string must not be
    iterated character by character.
    """
    if isinstance(value, str):
        text = value.strip()
        return [] if not text or text.startswith("$") else [text]
    if isinstance(value, (list, tuple)):
        cleaned: list[str] = []
        for item in value:
            text = str(item).strip()
            if text and not text.startswith("$"):
                cleaned.append(text)
        return cleaned
    return []


def fetch_binary(client: Client, board: str, cfg: Config) -> list[Job]:
    """Read a Binary (binary.so) public career page.

    Binary is a Next.js ATS: a workspace's public page lives at
    ``https://binary.so/{handle}`` and every open role is a form at
    ``https://binary.so/{identifier}``.  The page embeds its data in the RSC
    payload, so no API key or internal endpoint is needed.

    A handle that does not exist still returns HTTP 200 with a generic page,
    so a missing ``initialData`` is raised as an error: the scrape loop then
    records the board as failed instead of healthy.
    """
    handle = (board or "").strip().strip("/")
    if not handle:
        return []
    page_url = f"https://binary.so/{quote(handle)}"
    try:
        html = client.get_text_cached(page_url)
    except Exception as exc:  # noqa: BLE001
        print(f"    [binary] {handle}: {exc}")
        return []

    initial = _json_object_after(binary_flight_text(html), "initialData")
    if not initial:
        raise ValueError(
            f"binary page has no initialData (unknown handle {handle!r})"
        )

    company = str(initial.get("pageName") or handle)
    stamp = now_utc()
    stamp_utc, stamp_local = iso_utc(stamp), iso_local(stamp)
    detail_cap = max(0, cfg.max_binary_details)
    details_fetched = 0
    jobs: list[Job] = []

    for form in initial.get("forms") or []:
        if not isinstance(form, dict):
            continue
        identifier = str(form.get("identifier") or "").strip()
        title = str(form.get("title") or "").strip()
        if not identifier or not title:
            continue

        job_url = f"https://binary.so/{quote(identifier)}"
        posted = parse_date_any(str(form.get("createdTime") or ""))
        location_raw = ", ".join(_binary_locations(form.get("locations")))
        description = ""
        status = ""

        if details_fetched < detail_cap:
            details_fetched += 1
            detail_html = ""
            try:
                detail_html = client.get_text_cached(job_url)
            except Exception as exc:  # noqa: BLE001
                # The public page already has the title and created date; a
                # failed detail fetch only costs the description.
                print(f"    [binary] {handle}/{identifier}: {exc}")
            if detail_html:
                detail_flight = binary_flight_text(detail_html)
                detail = _json_object_containing(detail_flight, "createdTimestamp")
                if detail:
                    status = str(detail.get("status") or "")
                    posted = (
                        parse_date_any(str(detail.get("publishedTimestamp") or ""))
                        or posted
                    )
                    location_raw = ", ".join(
                        _binary_locations(detail.get("locations"))
                    ) or location_raw
                    description = html_to_text(
                        _binary_flight_row(
                            detail_flight, str(detail.get("description") or "")
                        )
                    )

        if status.upper() in ("CLOSED", "ARCHIVED", "DRAFT"):
            continue

        jobs.append(Job(
            site="binary",
            title=title,
            company=company,
            location_raw=location_raw,
            posted_at_utc=iso_utc(posted),
            posted_date=posted.date().isoformat() if posted else "",
            source_posted_text=str(form.get("createdTime") or ""),
            job_id=identifier,
            job_url=job_url,
            apply_url=job_url,
            source_page=page_url,
            description=description,
            board=handle,
            retrieved_at_utc=stamp_utc,
            retrieved_at_local=stamp_local,
        ))

    return jobs


def jibe_host(board: str) -> str:
    """Normalise a Jibe board key to its host.

    A Jibe career site is a custom domain such as ``jobs.keysight.com``.  The
    board key is stored as that host, so a pasted careers URL works too.
    """
    text = (board or "").strip()
    if "://" in text:
        text = urlparse(text).netloc or text
    return text.strip("/").lower()


def fetch_jibe(client: Client, board: str, cfg: Config) -> list[Job]:
    """Read a Jibe career site through its public ``/api/jobs`` endpoint.

    Jibe (now part of iCIMS) powers the custom-domain career sites used by many
    enterprises.  The front-end calls ``https://{host}/api/jobs`` for every
    listing, and that JSON includes the full description, location, posted date
    and the employer's own ``apply_url``.  Rows come back in 100-job pages.
    """
    host = jibe_host(board)
    if not host:
        return []
    page_size = 100
    max_jobs = max(0, cfg.max_jibe_jobs) or 100
    source_page = f"https://{host}/jobs"

    def collect(query: str) -> tuple[list[dict[str, Any]], str]:
        """Page the API, returning the parsed rows and a page-1 error (if any)."""
        rows: list[dict[str, Any]] = []
        seen: set[str] = set()
        error = ""
        page = 1
        total = 0
        while len(rows) < max_jobs and page <= 50:
            url = f"https://{host}/api/jobs?limit={page_size}&page={page}{query}"
            try:
                data = client.get_json_cached(url)
            except Exception as exc:  # noqa: BLE001
                if page == 1:
                    error = str(exc)
                break
            if not isinstance(data, dict):
                break
            batch = data.get("jobs") or []
            if not isinstance(batch, list) or not batch:
                break
            total = total or int(data.get("totalCount") or 0)
            for item in batch:
                body = item.get("data") if isinstance(item, dict) else None
                if not isinstance(body, dict):
                    continue
                key = str(body.get("req_id") or body.get("slug") or "")
                if key and key in seen:
                    continue
                if key:
                    seen.add(key)
                rows.append(body)
                if len(rows) >= max_jobs:
                    break
            if total and len(rows) >= total:
                break
            if len(batch) < page_size:
                break
            page += 1
        return rows, error

    # Ask the API for one country up front when the run is India-only.  The
    # per-row location filter runs later anyway, but narrowing the request
    # means the row cap cannot cut Indian roles off a large global board.
    queries = ["&country=India"] if cfg.india_only else [""]
    # US visa-friendly mode needs US rows too, so after the India pass add an
    # unfiltered pass and merge the two by req_id/slug.
    if cfg.india_only and cfg.us_visa_friendly:
        queries.append("")
    raw: list[dict[str, Any]] = []
    merged_keys: set[str] = set()
    error = ""
    for query in queries:
        batch, batch_error = collect(query)
        if batch_error and query:
            # A tenant that ignores ?country= should still be scraped normally.
            batch, batch_error = collect("")
        if batch_error and not batch:
            error = batch_error
        for body in batch:
            key = str(body.get("req_id") or body.get("slug") or "")
            if key and key in merged_keys:
                continue
            if key:
                merged_keys.add(key)
            raw.append(body)
    if error and not raw:
        print(f"    [jibe] {host}: {error}")

    stamp = now_utc()
    stamp_utc, stamp_local = iso_utc(stamp), iso_local(stamp)
    jobs: list[Job] = []
    for body in raw:
        posted_text = str(body.get("posted_date") or "")
        posted = parse_date_any(posted_text.replace("+0000", "+00:00"))
        updated = parse_date_any(
            str(body.get("update_date") or "").replace("+0000", "+00:00")
        )
        location_raw = body.get("full_location") or body.get("short_location") or ""
        if not location_raw:
            location_parts = [
                body.get("city"),
                body.get("state"),
                body.get("country"),
            ]
            location_raw = ", ".join(str(part) for part in location_parts if part)
        remote_flag = body.get("tags2") or []
        if isinstance(remote_flag, str):
            remote_flag = [remote_flag]
        if body.get("location_type") == "ANY" or any(
            str(flag).strip().lower() == "yes" for flag in remote_flag
        ):
            location_raw = f"{location_raw}, Remote".strip(", ")
        tags = body.get("tags1") or []
        if isinstance(tags, str):
            tags = [tags]
        employment = ", ".join(str(tag) for tag in tags if tag)
        job_id = str(body.get("req_id") or body.get("slug") or "")
        meta = body.get("meta_data") or {}
        job_url = (
            (meta.get("canonical_url") if isinstance(meta, dict) else "")
            or f"https://{host}/jobs/{body.get('slug') or job_id}"
            f"?lang={body.get('language') or 'en-us'}"
        )
        apply_url = body.get("apply_url") or job_url
        description = html_to_text(body.get("description"))
        if not description:
            description = html_to_text(
                " ".join(
                    str(body.get(field) or "")
                    for field in ("qualifications", "responsibilities")
                )
            )
        jobs.append(Job(
            site="jibe",
            title=body.get("title", "") or "",
            company=body.get("hiring_organization") or host,
            location_raw=location_raw,
            employment_type=employment,
            posted_at_utc=iso_utc(posted),
            posted_date=posted.date().isoformat() if posted else "",
            updated_at_utc=iso_utc(updated),
            source_posted_text=posted_text,
            job_id=job_id,
            job_url=job_url,
            apply_url=apply_url,
            form_url=extract_google_form_url(
                " ".join(
                    str(body.get(field) or "")
                    for field in ("description", "qualifications", "responsibilities")
                )
            ),
            source_page=source_page,
            description=description,
            country_hint=str(body.get("country") or ""),
            city_hint=str(body.get("city") or ""),
            board=host,
            retrieved_at_utc=stamp_utc,
            retrieved_at_local=stamp_local,
        ))
    return jobs


def fetch_workday(client: Client, board: str, cfg: Config) -> list[Job]:
    """Read a Workday board via its public cxs API.

    The ``/wday/cxs/{tenant}/{site}/jobs`` path is the only supported shape:
    dropping ``cxs`` yields a 404/422.  A 422 means the tenant is on a
    different ``wdN`` data centre (or was retired), and every term fails the
    same way, so the board is reported once instead of once per keyword.
    """
    if "/" not in board:
        return []
    host, site = board.split("/", 1)
    tenant = host.split(".")[0]
    base = f"https://{host}/wday/cxs/{tenant}/{site}"
    source_page = f"https://{host}/{site}"

    postings: dict[str, dict[str, Any]] = {}
    # Workday's searchText is a fuzzy substring match, so short tokens work
    # better than the full title list.  Searching every title keyword cost 34
    # requests per board; these cover the same ground in nine.
    terms = list(cfg.workday_terms) or list(cfg.titles)
    for term in terms:
        if len(postings) >= cfg.max_workday_details:
            break
        # Workday rejects limit > 20 with a 400.
        payload = {"appliedFacets": {}, "limit": 20, "offset": 0, "searchText": term}
        try:
            data = client.post_json_cached(base + "/jobs", payload)
        except requests.HTTPError as exc:
            status = exc.response.status_code if exc.response is not None else 0
            if status in WORKDAY_DEAD_STATUSES:
                # 404 = unknown site slug, 422 = wrong data centre or retired
                # tenant, 403 = blocked.  Raise so the board is recorded as
                # failed/disabled instead of looking like a healthy empty board.
                reason = WORKDAY_STATUS_REASONS.get(status, "rejected")
                raise RuntimeError(f"unavailable ({status} - {reason})")
            print(f"    [workday] {board} search {term!r}: {exc}")
            continue
        except Exception as exc:  # noqa: BLE001
            print(f"    [workday] {board} search {term!r}: {exc}")
            continue
        for posting in data.get("jobPostings") or []:
            path = posting.get("externalPath")
            if path:
                postings.setdefault(path, posting)

    # Only pay for a detail request when the listing title already matches a
    # target keyword - the final filter would drop the rest anyway.
    def title_related(title: str) -> bool:
        return any(title_matches(title, keyword) for keyword in cfg.titles)

    stamp = now_utc()
    stamp_utc, stamp_local = iso_utc(stamp), iso_local(stamp)
    jobs: list[Job] = []
    # The cap is on detail requests, not on postings scanned.
    related = [
        (path, posting)
        for path, posting in postings.items()
        if title_related(posting.get("title", "") or "")
    ][: cfg.max_workday_details]

    def fetch_detail(item: tuple[str, dict[str, Any]]) -> tuple[str, dict[str, Any], dict[str, Any] | None, str]:
        path, posting = item
        last_exc: Exception | None = None
        for attempt in range(2):
            try:
                detail = client.get_json_cached(base + path).get("jobPostingInfo", {}) or {}
                return path, posting, detail, ""
            except Exception as exc:  # noqa: BLE001
                last_exc = exc
                if attempt == 0:
                    time.sleep(0.4)
        error = str(last_exc or "detail fetch failed")
        note = getattr(client, "note_detail_failure", None)
        if note is not None:
            note(error)
        return path, posting, None, error

    details: list[tuple[str, dict[str, Any], dict[str, Any], str]] = []
    if related:
        # Detail pages are independent, so fetch them concurrently instead of
        # paying one round trip per posting.
        with ThreadPoolExecutor(
            max_workers=max(1, min(cfg.workers, len(related)))
        ) as pool:
            details = list(pool.map(fetch_detail, related))

    detail_errors = [err for _, _, detail, err in details if detail is None and err]
    if detail_errors:
        sample = detail_errors[0]
        extra = f" (+{len(detail_errors) - 1} more)" if len(detail_errors) > 1 else ""
        print(f"    [workday] {board}: {len(detail_errors)} detail fetch(es) failed{extra}: {sample}")

    for path, posting, detail, _err in details:
        if detail is None:
            detail = {}
        country_hint = ""
        country_block = detail.get("country") or {}
        if isinstance(country_block, dict):
            country_hint = country_block.get("alpha2Code", "") or country_block.get("descriptor", "")
        requisition = detail.get("jobRequisitionLocation") or {}
        if not country_hint and isinstance(requisition, dict):
            nested = requisition.get("country") or {}
            if isinstance(nested, dict):
                country_hint = nested.get("alpha2Code", "") or nested.get("descriptor", "")

        posted_text = detail.get("postedOn") or posting.get("postedOn") or ""
        posted = parse_iso(detail.get("startDate"))
        if posted is None:
            posted = relative_posted_to_datetime(posted_text, stamp)
        if posted is None:
            posted = relative_posted_to_datetime(posting.get("postedOn"), stamp)

        city_hint = detail.get("location") or posting.get("locationsText") or ""
        location_raw = ", ".join(
            part for part in [city_hint, country_hint] if part
        )
        if not location_raw:
            location_raw = posting.get("locationsText", "") or ""

        job_link = detail.get("externalUrl") or f"{source_page}{path}"

        jobs.append(Job(
            site="workday",
            title=detail.get("title") or posting.get("title", "") or "",
            company=(detail.get("hiringOrganization", {}) or {}).get("name", "")
            or detail.get("companyDescription", "") or board.split("/")[0],
            location_raw=location_raw,
            employment_type=detail.get("timeType") or posting.get("timeType", "") or "",
            posted_at_utc=iso_utc(posted),
            posted_date=posted.date().isoformat() if posted else "",
            source_posted_text=str(posted_text),
            job_id=str(detail.get("jobReqId") or detail.get("jobPostingId") or path),
            job_url=job_link,
            apply_url=job_link.rstrip("/") + "/apply",
            form_url=extract_google_form_url(detail.get("jobDescription")),
            source_page=source_page,
            description=html_to_text(detail.get("jobDescription")),
            country_hint=country_hint,
            city_hint=city_hint,
            board=board,
            retrieved_at_utc=stamp_utc,
            retrieved_at_local=stamp_local,
        ))
    return jobs


# --------------------------------------------------------------------------- #
# jobfound.org
# --------------------------------------------------------------------------- #
JOBFOUND_FEED_URL = "https://jobfound.org/feeds/jobs"
JOBFOUND_ATOM = "{http://www.w3.org/2005/Atom}"


def strip_jobfound_tracking(url: str) -> str:
    """Drop jobfound's referral tags from an apply URL.

    The feed appends tags like ``source=jobfound.org`` (and passes the same
    value through ATS-specific names such as ``gh_src``) to every outbound
    link.  They are not part of the employer's URL, and leaving them in place
    would stop the same posting from de-duplicating against the employer's own
    board.
    """
    if not url:
        return ""
    parts = urlsplit(url)
    if not parts.query:
        return url
    # Work on the raw query pairs so every other parameter keeps its exact
    # encoding - some ATS links carry signatures that re-encoding would break.
    pairs = parts.query.split("&")
    kept = [
        pair
        for pair in pairs
        if unquote(pair.partition("=")[2]).strip().lower() != "jobfound.org"
    ]
    if len(kept) == len(pairs):
        return url
    return urlunsplit(
        (parts.scheme, parts.netloc, parts.path, "&".join(kept), parts.fragment)
    )


def parse_jobfound_feed(body: str) -> list[Job]:
    """Turn jobfound.org's Atom feed into job records.

    Each entry carries the employer's own apply link (``rel="related"`` with
    ``title="Apply"``), the jobfound landing page, the company name, a real
    published timestamp and the full posting HTML.  Location, job type and
    experience arrive as ``<category>`` tags.
    """
    try:
        root = ET.fromstring(body)
    except ET.ParseError as exc:
        print(f"    [jobfound] feed is not valid XML: {exc}")
        return []

    stamp = now_utc()
    stamp_utc, stamp_local = iso_utc(stamp), iso_local(stamp)
    jobs: list[Job] = []
    for entry in root.findall(f"{JOBFOUND_ATOM}entry"):
        title = (entry.findtext(f"{JOBFOUND_ATOM}title") or "").strip()
        if not title:
            continue

        job_url = ""
        apply_url = ""
        for link in entry.findall(f"{JOBFOUND_ATOM}link"):
            href = (link.get("href") or "").strip()
            if not href:
                continue
            rel = (link.get("rel") or "alternate").strip().lower()
            if rel == "related" and (link.get("title") or "").strip().lower() == "apply":
                apply_url = href
            elif rel == "alternate" and not job_url:
                job_url = href
        apply_url = strip_jobfound_tracking(apply_url)
        # The jobfound page is a "go to the source" redirect, so it is still a
        # usable apply link when the employer URL is missing.
        job_url = job_url or apply_url
        apply_url = apply_url or job_url
        if not job_url:
            continue

        locations: list[str] = []
        employment_type = ""
        for category in entry.findall(f"{JOBFOUND_ATOM}category"):
            term = (category.get("term") or "").strip()
            label = (category.get("label") or "").strip()
            lowered = term.lower()
            if lowered.startswith("location:"):
                place = term.split(":", 1)[1].strip()
                if place and place not in locations:
                    locations.append(place)
            elif label.lower().startswith("job type:"):
                employment_type = label.split(":", 1)[1].strip()
        location_raw = ", ".join(locations)

        # The feed only tags the country, but jobfound's own URL slug carries
        # the city ("...-ai-engineer-bengaluru-india-8-november-2026").  Use it
        # as a hint so CITY is filled in without inventing a LOCATION (RAW).
        slug_words = unquote(urlparse(job_url).path).replace("-", " ").replace("_", " ")
        city_hint = next(
            (
                city
                for city in sorted(CITY_NAMES, key=len, reverse=True)
                if re.search(rf"\b{re.escape(city)}\b", slug_words, re.IGNORECASE)
            ),
            "",
        )

        content = (
            entry.findtext(f"{JOBFOUND_ATOM}content")
            or entry.findtext(f"{JOBFOUND_ATOM}summary")
            or ""
        )
        posted_text = (
            entry.findtext(f"{JOBFOUND_ATOM}published")
            or entry.findtext(f"{JOBFOUND_ATOM}updated")
            or ""
        )
        posted = parse_iso(posted_text)
        entry_id = (entry.findtext(f"{JOBFOUND_ATOM}id") or "").strip()
        job_id = entry_id.rsplit(":", 1)[-1] if entry_id else ""

        jobs.append(Job(
            site="jobfound",
            title=title,
            company=(entry.findtext(f"{JOBFOUND_ATOM}author/{JOBFOUND_ATOM}name") or "").strip(),
            location_raw=location_raw,
            employment_type=employment_type,
            posted_at_utc=iso_utc(posted),
            posted_date=posted.date().isoformat() if posted else "",
            source_posted_text=posted_text,
            job_id=job_id,
            job_url=job_url,
            apply_url=apply_url,
            form_url=extract_google_form_url(content),
            source_page="https://jobfound.org",
            description=html_to_text(content),
            city_hint=city_hint,
            board="feed",
            retrieved_at_utc=stamp_utc,
            retrieved_at_local=stamp_local,
        ))
    return jobs


def fetch_jobfound(client: Client, board: str = "feed") -> list[Job]:
    """Read the jobfound.org Atom feed (no raw cache - freshness is the point)."""
    del board  # one feed covers the whole source
    try:
        body = client.get_text(JOBFOUND_FEED_URL)
    except Exception as exc:  # noqa: BLE001
        print(f"    [jobfound] feed: {exc}")
        return []
    return parse_jobfound_feed(body)


# --------------------------------------------------------------------------- #
# Public remote-job feeds (one request each, no tenant slug)
# --------------------------------------------------------------------------- #
REMOTIVE_API_URL = "https://remotive.com/api/remote-jobs?limit=200"
REMOTEOK_API_URL = "https://remoteok.com/api"
ARBEITNOW_API_URL = "https://www.arbeitnow.com/api/job-board-api"
WEWORKREMOTELY_RSS_URL = "https://weworkremotely.com/remote-jobs.rss"
HIMALAYAS_RSS_URL = "https://himalayas.app/jobs/rss"
HIMALAYAS_NS = "{https://himalayas.app/ns/jobs}"
RSS_CONTENT_NS = "{http://purl.org/rss/1.0/modules/content/}"


def fetch_remotive(client: Client, board: str = "feed") -> list[Job]:
    """Read Remotive's public remote-jobs JSON API."""
    del board
    try:
        data = client.get_json(REMOTIVE_API_URL)
    except Exception as exc:  # noqa: BLE001
        print(f"    [remotive] feed: {exc}")
        return []
    stamp = now_utc()
    stamp_utc, stamp_local = iso_utc(stamp), iso_local(stamp)
    jobs: list[Job] = []
    for item in (data.get("jobs") or [])[: client.cfg.max_feed_jobs]:
        description = item.get("description") or ""
        posted = parse_date_any(item.get("publication_date"))
        jobs.append(Job(
            site="remotive",
            title=item.get("title", "") or "",
            company=item.get("company_name") or "",
            location_raw=item.get("candidate_required_location") or "Remote",
            employment_type=item.get("job_type", "") or "",
            posted_at_utc=iso_utc(posted),
            posted_date=posted.date().isoformat() if posted else "",
            source_posted_text=item.get("publication_date") or "",
            job_id=str(item.get("id") or ""),
            job_url=item.get("url", "") or "",
            apply_url=item.get("url", "") or "",
            form_url=extract_google_form_url(description),
            source_page=REMOTIVE_API_URL,
            description=html_to_text(description),
            board="feed",
            retrieved_at_utc=stamp_utc,
            retrieved_at_local=stamp_local,
        ))
    return jobs


def fetch_remoteok(client: Client, board: str = "feed") -> list[Job]:
    """Read Remote OK's public JSON API (the first element is a legal notice)."""
    del board
    try:
        data = client.get_json(REMOTEOK_API_URL)
    except Exception as exc:  # noqa: BLE001
        print(f"    [remoteok] feed: {exc}")
        return []
    if not isinstance(data, list):
        return []
    stamp = now_utc()
    stamp_utc, stamp_local = iso_utc(stamp), iso_local(stamp)
    jobs: list[Job] = []
    for item in data:
        if not isinstance(item, dict) or not item.get("position"):
            continue
        if len(jobs) >= client.cfg.max_feed_jobs:
            break
        description = item.get("description") or ""
        posted = parse_date_any(item.get("date")) or epoch_to_utc(item.get("epoch"))
        location = item.get("location") or ("Remote" if item.get("remote") else "")
        job_url = item.get("url") or ""
        apply_url = item.get("apply_url") or job_url
        jobs.append(Job(
            site="remoteok",
            title=item.get("position", "") or "",
            company=item.get("company") or "",
            location_raw=location,
            employment_type="",
            posted_at_utc=iso_utc(posted),
            posted_date=posted.date().isoformat() if posted else "",
            source_posted_text=str(item.get("date") or ""),
            job_id=str(item.get("id") or ""),
            job_url=job_url,
            apply_url=apply_url,
            form_url=extract_google_form_url(description),
            source_page=REMOTEOK_API_URL,
            description=html_to_text(description),
            board="feed",
            retrieved_at_utc=stamp_utc,
            retrieved_at_local=stamp_local,
        ))
    return jobs


def fetch_arbeitnow(client: Client, board: str = "feed") -> list[Job]:
    """Read Arbeitnow's public job-board JSON API."""
    del board
    try:
        data = client.get_json(ARBEITNOW_API_URL)
    except Exception as exc:  # noqa: BLE001
        print(f"    [arbeitnow] feed: {exc}")
        return []
    stamp = now_utc()
    stamp_utc, stamp_local = iso_utc(stamp), iso_local(stamp)
    jobs: list[Job] = []
    for item in (data.get("data") or [])[: client.cfg.max_feed_jobs]:
        description = item.get("description") or ""
        posted = parse_date_any(item.get("created_at")) or epoch_to_utc(item.get("created_at"))
        location = item.get("location") or ("Remote" if item.get("remote") else "")
        job_types = item.get("job_types") or []
        job_url = item.get("url") or ""
        jobs.append(Job(
            site="arbeitnow",
            title=item.get("title", "") or "",
            company=item.get("company_name") or "",
            location_raw=location,
            employment_type=", ".join(str(part) for part in job_types if part),
            posted_at_utc=iso_utc(posted),
            posted_date=posted.date().isoformat() if posted else "",
            source_posted_text=str(item.get("created_at") or ""),
            job_id=str(item.get("slug") or ""),
            job_url=job_url,
            apply_url=job_url,
            form_url=extract_google_form_url(description),
            source_page=ARBEITNOW_API_URL,
            description=html_to_text(description),
            board="feed",
            retrieved_at_utc=stamp_utc,
            retrieved_at_local=stamp_local,
        ))
    return jobs


def fetch_weworkremotely(client: Client, board: str = "feed") -> list[Job]:
    """Read We Work Remotely's RSS feed."""
    del board
    try:
        body = client.get_text(WEWORKREMOTELY_RSS_URL)
    except Exception as exc:  # noqa: BLE001
        print(f"    [weworkremotely] feed: {exc}")
        return []
    try:
        root = ET.fromstring(body)
    except ET.ParseError as exc:
        print(f"    [weworkremotely] feed is not valid XML: {exc}")
        return []
    stamp = now_utc()
    stamp_utc, stamp_local = iso_utc(stamp), iso_local(stamp)
    jobs: list[Job] = []
    for item in root.findall(".//item"):
        if len(jobs) >= client.cfg.max_feed_jobs:
            break
        raw_title = (item.findtext("title") or "").strip()
        company, separator, role = raw_title.partition(": ")
        if not separator:
            company, role = "We Work Remotely", raw_title
        description = item.findtext("description") or ""
        link = item.findtext("link") or item.findtext("guid") or ""
        posted = parse_date_any(item.findtext("pubDate"))
        location = item.findtext("region") or item.findtext("country") or "Remote"
        jobs.append(Job(
            site="weworkremotely",
            title=role.strip() or raw_title,
            company=company.strip(),
            location_raw=location,
            employment_type=item.findtext("type") or "",
            posted_at_utc=iso_utc(posted),
            posted_date=posted.date().isoformat() if posted else "",
            source_posted_text=item.findtext("pubDate") or "",
            job_id=item.findtext("guid") or link,
            job_url=link,
            apply_url=link,
            form_url=extract_google_form_url(description),
            source_page=WEWORKREMOTELY_RSS_URL,
            description=html_to_text(description),
            board="feed",
            retrieved_at_utc=stamp_utc,
            retrieved_at_local=stamp_local,
        ))
    return jobs


def fetch_himalayas(client: Client, board: str = "feed") -> list[Job]:
    """Read Himalayas' RSS feed (custom himalayas.app namespace)."""
    del board
    try:
        body = client.get_text(HIMALAYAS_RSS_URL)
    except Exception as exc:  # noqa: BLE001
        print(f"    [himalayas] feed: {exc}")
        return []
    try:
        root = ET.fromstring(body)
    except ET.ParseError as exc:
        print(f"    [himalayas] feed is not valid XML: {exc}")
        return []
    stamp = now_utc()
    stamp_utc, stamp_local = iso_utc(stamp), iso_local(stamp)
    jobs: list[Job] = []
    for item in root.findall(".//item"):
        if len(jobs) >= client.cfg.max_feed_jobs:
            break
        description = (
            item.findtext(RSS_CONTENT_NS + "encoded")
            or item.findtext("description")
            or ""
        )
        link = item.findtext("link") or item.findtext("guid") or ""
        posted = parse_date_any(item.findtext("pubDate"))
        location = item.findtext(HIMALAYAS_NS + "locationRestriction") or "Remote"
        jobs.append(Job(
            site="himalayas",
            title=item.findtext("title") or "",
            company=item.findtext(HIMALAYAS_NS + "companyName") or "",
            location_raw=location,
            employment_type="",
            posted_at_utc=iso_utc(posted),
            posted_date=posted.date().isoformat() if posted else "",
            source_posted_text=item.findtext("pubDate") or "",
            job_id=item.findtext("guid") or link,
            job_url=link,
            apply_url=link,
            form_url=extract_google_form_url(description),
            source_page=HIMALAYAS_RSS_URL,
            description=html_to_text(description),
            board="feed",
            retrieved_at_utc=stamp_utc,
            retrieved_at_local=stamp_local,
        ))
    return jobs


INTERNSHALA_BASE = "https://internshala.com"
# Keyword listing pages are server-rendered and allowed by robots.txt.  Query
# strings are disallowed (`/*?*`), so pagination is deliberately not followed.
INTERNSHALA_LISTING_URL = INTERNSHALA_BASE + "/jobs/keywords-{slug}"
INTERNSHALA_LISTINGS = (
    INTERNSHALA_LISTING_URL,
    INTERNSHALA_BASE + "/internships/keywords-{slug}",
)


def _internshala_slug(term: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", (term or "").lower()).strip("-")


def _node_text(node: Any) -> str:
    return node.get_text(" ", strip=True) if node else ""


def fetch_internshala(
    client: Client, board: str = "feed", cfg: Config | None = None
) -> list[Job]:
    """Scrape Internshala's public keyword listing pages.

    Internshala has no public JSON API, so this reads the server-rendered HTML
    card list.  It is India-only by nature, which is why every row carries an
    ``IN`` country hint.  Only the first page of each keyword is fetched:
    robots.txt disallows query strings, so ``?page=`` pagination is off limits.
    """
    del board
    cfg = cfg or client.cfg
    terms = list(
        dict.fromkeys(term for term in (cfg.query_titles or cfg.titles) if term)
    )[: max(1, cfg.max_internshala_queries)]
    stamp = now_utc()
    stamp_utc, stamp_local = iso_utc(stamp), iso_local(stamp)
    jobs: list[Job] = []
    seen_ids: set[str] = set()

    for term, listing in [(t, l) for t in terms for l in INTERNSHALA_LISTINGS]:
        slug = _internshala_slug(term)
        if not slug:
            continue
        url = listing.format(slug=slug)
        try:
            body = client.get_text(url)
        except Exception as exc:  # noqa: BLE001
            print(f"    [internshala] {term}: {exc}")
            continue
        try:
            soup = BeautifulSoup(body, "html.parser")
        except Exception as exc:  # noqa: BLE001
            print(f"    [internshala] {term}: cannot parse HTML: {exc}")
            continue

        for card in soup.select("div.individual_internship"):
            href = (card.get("data-href") or "").strip()
            title = _node_text(card.select_one(".job-internship-name a"))
            if not href or not title:
                continue
            job_id = (card.get("internshipid") or "").strip()
            if not job_id:
                job_id = href.rstrip("/").rsplit("-", 1)[-1]
            if job_id in seen_ids:
                continue
            seen_ids.add(job_id)

            locations = [
                _node_text(anchor)
                for anchor in card.select(".locations a")
                if _node_text(anchor)
            ]
            # Internshala only lists Indian roles; make that explicit so the
            # India-only gate never has to guess.
            location_raw = ", ".join(locations) + ", India" if locations else "India"
            employment = (card.get("employment_type") or "").strip()
            status = " ".join(
                _node_text(span) for span in card.select(".status-li span")
            ).strip()
            if not employment:
                employment = status
            salary = _node_text(card.select_one(".stipend")) or _node_text(
                card.select_one(".salary")
            )
            about = _node_text(card.select_one(".about_job .text"))
            skills = [
                _node_text(skill)
                for skill in card.select(".job_skills .job_skill")
                if _node_text(skill)
            ]
            description = about
            if skills:
                description = f"{description}\nSkills: {', '.join(skills)}".strip()
            if salary:
                description = f"{description}\nStipend/Salary: {salary}".strip()

            posted_text = _node_text(card.select_one(".color-labels span"))
            posted = relative_posted_to_datetime(posted_text, stamp)
            job_url = (
                INTERNSHALA_BASE + href if href.startswith("/") else href
            )
            jobs.append(Job(
                site="internshala",
                title=title,
                company=_node_text(card.select_one(".company-name")) or "Internshala",
                location_raw=location_raw,
                employment_type=employment,
                posted_at_utc=iso_utc(posted),
                posted_date=posted.date().isoformat() if posted else "",
                source_posted_text=posted_text,
                job_id=job_id,
                job_url=job_url,
                apply_url=job_url,
                form_url="",
                source_page=url,
                description=description,
                country_hint="IN",
                board="feed",
                retrieved_at_utc=stamp_utc,
                retrieved_at_local=stamp_local,
            ))
    return jobs


# --------------------------------------------------------------------------- #
# Tier 2: India-specific job boards
# --------------------------------------------------------------------------- #
HIRIST_API_URL = "https://gladiator.hirist.tech/job/search"
HIRIST_PAGE_SIZE = 30
HIRIST_PAGES = 4

CUTSHORT_LISTING_URL = "https://cutshort.io/jobs/{slug}"


def fetch_hirist(
    client: Client, board: str = "feed", cfg: Config | None = None
) -> list[Job]:
    """Read Hirist's public job-search JSON API (India's IT job portal).

    One request per title keyword, 30 rows each.  Every row is tagged ``IN``;
    the adapter keeps the company, city, experience band, skills and salary in
    the description so the local title/level filters have something to work
    with.
    """
    del board
    cfg = cfg or client.cfg
    terms = list(
        dict.fromkeys(term for term in (cfg.query_titles or cfg.titles) if term)
    )[: max(1, cfg.max_hirist_queries)]
    stamp = now_utc()
    stamp_utc, stamp_local = iso_utc(stamp), iso_local(stamp)
    jobs: list[Job] = []
    seen_ids: set[str] = set()

    for term, page in [(t, p) for t in terms for p in range(HIRIST_PAGES)]:
        url = (
            f"{HIRIST_API_URL}?query={quote(term)}"
            f"&page={page}&size={HIRIST_PAGE_SIZE}"
        )
        try:
            data = client.get_json(url)
        except Exception as exc:  # noqa: BLE001
            print(f"    [hirist] {term}: {exc}")
            continue
        for item in data.get("data") or []:
            job_id = str(item.get("id") or "")
            if not job_id or job_id in seen_ids:
                continue
            seen_ids.add(job_id)
            title = (
                item.get("jobdesignation") or item.get("title") or ""
            ).strip()
            if not title:
                continue
            company_data = item.get("companyData") or {}
            company = (company_data.get("companyName") or "").strip()
            if not company:
                showcase = item.get("showcase") or {}
                company = (showcase.get("showcaseName") or "").strip()

            names: list[str] = []
            for location in item.get("locations") or item.get("location") or []:
                name = (
                    str(location.get("name") or "").strip()
                    if isinstance(location, dict)
                    else str(location).strip()
                )
                if name and name not in names:
                    names.append(name)
            other = str(item.get("otherLocation") or "").strip()
            if other and other not in names:
                names.append(other)
            location_raw = f"{', '.join(names)}, India" if names else "India"

            tags: list[str] = []
            for tag in item.get("tags") or []:
                if isinstance(tag, dict):
                    name = str(tag.get("name") or "").strip()
                    if name:
                        tags.append(name)

            minimum = item.get("min")
            maximum = item.get("max")
            experience = ""
            if minimum not in (None, "") or maximum not in (None, ""):
                experience = (
                    f"Experience: {minimum if minimum not in (None, '') else '?'}"
                    f"-{maximum if maximum not in (None, '') else '?'} years"
                )
            salary = ""
            if not item.get("hideSal"):
                min_sal, max_sal = item.get("minSal"), item.get("maxSal")
                if min_sal or max_sal:
                    salary = f"Salary: {min_sal or '?'}-{max_sal or '?'} LPA"
            description = "\n".join(
                part for part in (
                    experience,
                    f"Skills: {', '.join(tags)}" if tags else "",
                    salary,
                ) if part
            )
            posted = epoch_to_utc(
                item.get("createdTimeMs") or item.get("createdTime")
            )
            job_url = item.get("jobDetailUrl") or ""
            jobs.append(Job(
                site="hirist",
                title=title,
                company=company,
                location_raw=location_raw,
                employment_type="Remote" if item.get("workFromHome") else "",
                posted_at_utc=iso_utc(posted),
                posted_date=posted.date().isoformat() if posted else "",
                source_posted_text=str(
                    item.get("createdTimeMs") or item.get("createdTime") or ""
                ),
                job_id=job_id,
                job_url=job_url,
                apply_url=job_url,
                form_url="",
                source_page=url,
                description=description,
                country_hint="IN",
                board="feed",
                retrieved_at_utc=stamp_utc,
                retrieved_at_local=stamp_local,
            ))
    return jobs


# Category slugs verified against cutshort.io/sitemap_listings.xml.  Cutshort
# server-renders each category page (Next.js __NEXT_DATA__), so no browser is
# needed.  Rules are ordered: a title can match several and the first
# MAX_CUTSHORT_PAGES unique slugs are fetched.
CUTSHORT_SLUG_RULES: list[tuple[tuple[str, ...], str]] = [
    (
        ("artificial intelligence", "generative ai", "genai", "llm", "prompt", "ai"),
        "artificial-intelligence-ai-jobs",
    ),
    (("machine learning", "mlops", "llmops", "ml"), "machine-learning-ml-jobs"),
    (("deep learning",), "deep-learning-jobs"),
    (("natural language", "nlp"), "natural-language-processing-nlp-jobs"),
    (("computer vision",), "computer-vision-jobs"),
    (
        ("data scientist", "data science", "applied scientist",
         "research scientist", "decision scientist"),
        "datascience-jobs",
    ),
    (("data engineer", "analytics engineer"), "data-engineering-jobs"),
    (
        ("data analyst", "data analytics", "analytics", "business intelligence",
         "business analyst", "research analyst", "vc analyst",
         "venture capital"),
        "data-analytics-jobs",
    ),
    (("python",), "python-jobs"),
    (("backend", "forward deployed"), "backend-developer-jobs"),
    (("full stack", "fullstack"), "fullstack-developer-jobs"),
    (
        ("software", "solutions architect", "research engineer"),
        "software-development-jobs",
    ),
]

CUTSHORT_DEFAULT_SLUGS = (
    "artificial-intelligence-ai-jobs",
    "machine-learning-ml-jobs",
    "datascience-jobs",
    "data-analytics-jobs",
    "deep-learning-jobs",
)


def _title_has(title: str, keyword: str) -> bool:
    """Whole-word/phrase match so "AI" does not fire on "Data Engineer"."""
    return re.search(
        rf"(?<![a-z0-9]){re.escape(keyword)}(?![a-z0-9])", title.lower()
    ) is not None


def cutshort_slugs(titles: list[str], limit: int) -> list[str]:
    """Pick the Cutshort category pages that cover the configured titles."""
    limit = max(1, limit)
    chosen: list[str] = []
    for title in titles:
        for keywords, slug in CUTSHORT_SLUG_RULES:
            if slug in chosen:
                continue
            if any(_title_has(title, keyword) for keyword in keywords):
                chosen.append(slug)
                if len(chosen) >= limit:
                    return chosen
    if not chosen:
        chosen = list(CUTSHORT_DEFAULT_SLUGS)
    return chosen[:limit]


def _cutshort_next_data(body: str) -> dict[str, Any]:
    match = re.search(
        r'<script id="__NEXT_DATA__"[^>]*>(.*?)</script>', body, re.DOTALL
    )
    if not match:
        return {}
    try:
        data = json.loads(match.group(1))
    except json.JSONDecodeError:
        return {}
    return data if isinstance(data, dict) else {}


def _mongo_object_id_to_datetime(value: str) -> datetime | None:
    """Cutshort ids are Mongo ObjectIds; the first 4 bytes are a timestamp."""
    try:
        return epoch_to_utc(int((value or "")[:8], 16))
    except (TypeError, ValueError):
        return None


def fetch_cutshort(
    client: Client, board: str = "feed", cfg: Config | None = None
) -> list[Job]:
    """Read Cutshort's server-rendered category listing pages.

    Cutshort is an India-only platform.  Each page embeds 50 jobs in its
    Next.js ``__NEXT_DATA__`` payload, including location, skills, experience,
    salary and a posted date.  Every row is tagged ``IN``.
    """
    del board
    cfg = cfg or client.cfg
    slugs = cutshort_slugs(
        cfg.query_titles or cfg.titles, cfg.max_cutshort_pages
    )
    stamp = now_utc()
    stamp_utc, stamp_local = iso_utc(stamp), iso_local(stamp)
    jobs: list[Job] = []
    seen_ids: set[str] = set()

    for slug in slugs:
        url = CUTSHORT_LISTING_URL.format(slug=slug)
        try:
            body = client.get_text(url)
        except Exception as exc:  # noqa: BLE001
            print(f"    [cutshort] {slug}: {exc}")
            continue
        data = _cutshort_next_data(body)
        try:
            page_data = (
                data["props"]["pageProps"]["dehydratedState"]
                ["queries"][0]["state"]["data"]["data"]["pageData"]
            )
        except (KeyError, IndexError, TypeError):
            print(f"    [cutshort] {slug}: no embedded job list")
            continue

        for item in page_data.get("jobs") or []:
            if not isinstance(item, dict):
                continue
            job_id = str(item.get("_id") or "")
            if not job_id or job_id in seen_ids:
                continue
            seen_ids.add(job_id)
            facts = item.get("jobFactSummary") or {}
            title = (
                item.get("headline") or facts.get("roleTitle") or ""
            ).strip()
            if not title:
                continue
            company_details = item.get("companyDetails") or {}
            company = (company_details.get("name") or "").strip()

            locations = [
                str(location) for location in item.get("locations") or []
                if location
            ]
            if not locations:
                fact_location = str(facts.get("locations") or "").strip()
                if fact_location:
                    locations = [fact_location]
            location_raw = (
                f"{', '.join(locations)}, India" if locations else "India"
            )

            employment_parts = [
                str(role).replace("_", " ")
                for role in item.get("roleTypes") or [] if role
            ]
            remote = str(item.get("remoteType") or "")
            if remote == "remote_only":
                employment_parts.append("Remote")
            elif remote == "remote_not_okay":
                employment_parts.append("On-site")
            elif remote:
                employment_parts.append(remote.replace("_", " ").title())
            employment = ", ".join(dict.fromkeys(employment_parts))

            skills = [
                str(skill) for skill in item.get("allSkills") or [] if skill
            ]
            experience = str(facts.get("experience") or "").strip()
            salary = (
                item.get("salaryRangeText") or facts.get("salary") or ""
            ).strip()
            description = "\n".join(
                part for part in (
                    html_to_text(item.get("sanitizedComment") or ""),
                    f"Experience: {experience}" if experience else "",
                    f"Salary: {salary}" if salary else "",
                    f"Skills: {', '.join(skills)}" if skills else "",
                ) if part
            )

            posted_text = str(facts.get("postedDate") or "")
            posted = parse_date_any(posted_text) or _mongo_object_id_to_datetime(
                job_id
            )
            job_url = item.get("publicUrl") or ""
            jobs.append(Job(
                site="cutshort",
                title=title,
                company=company,
                location_raw=location_raw,
                employment_type=employment,
                posted_at_utc=iso_utc(posted),
                posted_date=posted.date().isoformat() if posted else "",
                source_posted_text=(
                    facts.get("postedDateLabel") or posted_text
                ),
                job_id=job_id,
                job_url=job_url,
                apply_url=job_url,
                form_url="",
                source_page=url,
                description=description,
                country_hint="IN",
                board="feed",
                retrieved_at_utc=stamp_utc,
                retrieved_at_local=stamp_local,
            ))
    return jobs








# --------------------------------------------------------------------------- #
# Board discovery (python main.py --discover)
# --------------------------------------------------------------------------- #
# Extra Workday tenants.  Some slugs may be wrong; board health disables dead
# ones automatically after the first run.
EXTRA_SEED_BOARDS: dict[str, list[str]] = {
    "workday": [
        "target.wd5.myworkdayjobs.com/targetcareers",
        "paypal.wd1.myworkdayjobs.com/jobs",
        "mastercard.wd1.myworkdayjobs.com/CorporateCareers",
        "blackrock.wd1.myworkdayjobs.com/BlackRock_Professional",
        "autodesk.wd1.myworkdayjobs.com/Ext",
        "workday.wd5.myworkdayjobs.com/Workday",
        "zoom.wd5.myworkdayjobs.com/Zoom",
    ],
    "smartrecruiters": ["Visa", "BoschGroup"],
}

# Starter list written to data/companies.txt on first --discover.  Edit the
# file to add your own targets, one company per line.
DEFAULT_COMPANIES = [
    "razorpay", "phonepe", "paytm", "cred", "groww", "zerodha", "meesho",
    "flipkart", "swiggy", "zomato", "zepto", "ola", "myntra", "nykaa",
    "lenskart", "urban company", "dream11", "sharechat", "dailyhunt", "inmobi",
    "freshworks", "zoho", "postman", "browserstack", "chargebee", "clevertap",
    "moengage", "webengage", "hasura", "juspay", "cashfree", "pine labs",
    "slice", "jupiter", "navi", "mobikwik", "policybazaar", "upstox",
    "smallcase", "coindcx", "unacademy", "byjus", "vedantu", "upgrad",
    "physicswallah", "eruditus", "simplilearn", "cars24", "spinny", "cardekho",
    "nobroker", "delhivery", "shiprocket", "rapido", "blinkit", "bigbasket",
    "thoughtworks", "nagarro", "epam", "globallogic", "sigmoid", "fractal",
    "tiger analytics", "latentview", "tredence", "quantiphi", "gramener",
    "sarvam", "krutrim", "yellow ai", "gupshup", "haptik", "uniphore",
    "observe ai", "skit", "glance", "mpl", "games24x7", "zupee", "pocket fm",
    "apna", "databricks", "snowflake", "atlassian", "adobe", "nvidia", "intuit",
    "thoughtspot", "zscaler", "nutanix", "druva", "icertis", "mindtickle",
    "whatfix", "sprinklr", "rubrik", "cohesity", "confluent", "hashicorp",
    "elastic", "mongodb", "datadog", "cloudflare", "twilio", "stripe",
    "airbnb", "lyft", "doordash", "instacart", "robinhood", "coinbase",
    "scale ai", "anthropic", "openai", "cohere", "mistral", "huggingface",
    "weights and biases", "anyscale", "labelbox", "samsara", "gitlab", "vercel",
    "figma", "canva", "notion", "airtable", "asana", "miro", "grammarly",
    "wiz", "okta", "crowdstrike", "palantir", "toast", "affirm", "plaid",
]

DISCOVERY_SITES = ("greenhouse", "lever", "ashby", "workable", "smartrecruiters")


def _discovery_url(site: str, slug: str) -> str:
    quoted = quote(slug)
    return {
        "greenhouse": f"https://boards-api.greenhouse.io/v1/boards/{quoted}/jobs",
        "lever": f"https://api.lever.co/v0/postings/{quoted}?limit=1",
        "ashby": f"https://api.ashbyhq.com/posting-api/job-board/{quoted}",
        "workable": f"https://apply.workable.com/api/v1/widget/accounts/{quoted}",
        "smartrecruiters": (
            f"https://api.smartrecruiters.com/v1/companies/{quoted}/postings?limit=1"
        ),
    }[site]


def _discovery_has_jobs(site: str, data: Any) -> bool:
    """A board only counts as found when it really lists jobs."""
    if site == "lever":
        return isinstance(data, list) and len(data) > 0
    if not isinstance(data, dict):
        return False
    if site == "smartrecruiters":
        return bool(data.get("content")) or int(data.get("totalFound") or 0) > 0
    return bool(data.get("jobs"))


def company_slugs(name: str) -> list[str]:
    """Slug guesses for a company name ("Tiger Analytics" -> tigeranalytics, tiger-analytics)."""
    words = re.sub(r"[^a-z0-9 ]+", " ", (name or "").lower()).split()
    if not words:
        return []
    slugs = ["".join(words)]
    if len(words) > 1:
        slugs.append("-".join(words))
    return [slug for slug in dict.fromkeys(slugs) if len(slug) >= 3]


def load_company_names(path: Path) -> list[str]:
    """Read data/companies.txt, writing the starter list the first time."""
    if not path.is_file():
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            "# One company per line.  Used by: python main.py --discover\n"
            + "\n".join(DEFAULT_COMPANIES)
            + "\n",
            encoding="utf-8",
        )
    names: list[str] = []
    for raw in path.read_text(encoding="utf-8", errors="replace").splitlines():
        line = raw.strip()
        if line and not line.startswith("#"):
            names.append(line)
    return list(dict.fromkeys(names))


def discover_boards(
    client: Client,
    cfg: Config,
    known: dict[str, list[str]],
    names: list[str],
    limit: int | None = None,
) -> dict[str, list[str]]:
    """Probe each company on every supported ATS and keep boards with jobs.

    Run once with --discover; hits are saved to boards.csv, so later runs just
    scrape them.  A short slug can match an unrelated company with the same
    name, so skim data/boards.csv after the first run.
    """
    known_keys = {
        (site, board.lower()) for site, items in known.items() for board in items
    }
    if client.store is not None:
        known_keys.update(client.store.candidate_keys())
    tasks: list[tuple[str, str]] = []
    for name in names:
        for slug in company_slugs(name):
            for site in DISCOVERY_SITES:
                if site not in cfg.sites:
                    continue
                variants = {slug}
                if site == "smartrecruiters":
                    variants.add(slug.capitalize())
                for variant in sorted(variants):
                    key = (site, variant.lower())
                    if key in known_keys or key in AGGREGATOR_BOARDS:
                        continue
                    tasks.append((site, variant))

    probe_cap = cfg.discovery_probe_limit if limit is None else limit
    if probe_cap is not None:
        tasks = tasks[: max(0, int(probe_cap))]

    def probe(task: tuple[str, str]) -> tuple[str, str] | None:
        site, slug = task
        client.begin_board("discover", f"{site}/{slug}")
        try:
            data = client.get_json(_discovery_url(site, slug))
        except Exception:  # noqa: BLE001 - a miss is the normal case
            return None
        return task if _discovery_has_jobs(site, data) else None

    found: dict[str, list[str]] = {}
    seen: set[tuple[str, str]] = set()
    if not tasks:
        return found
    workers = max(1, min(cfg.workers, len(tasks)))
    with ThreadPoolExecutor(max_workers=workers) as pool:
        for hit in pool.map(probe, tasks):
            if not hit:
                continue
            site, slug = hit
            key = (site, slug.lower())
            if key in seen:
                continue
            seen.add(key)
            found.setdefault(site, []).append(slug)
    return found


def harvest_jobs_into_registry(
    jobs: Iterable[Job],
    cfg: Config,
    store: StateStore | None,
    source: str = "fetched",
) -> dict[str, int]:
    """Register companies and board candidates from job/apply URLs.

    This runs on every fetched row, not only the rows that survive the final
    filters: a rejected row can still reveal an employer's real ATS board.
    """
    stats = {"companies": 0, "candidates": 0}
    if store is None:
        return stats
    seen_companies: set[str] = set()
    seen_boards: set[tuple[str, str]] = set()
    for job in jobs:
        company = (job.company or "").strip()
        if company and company.lower() not in seen_companies:
            domain = ""
            for url in (job.apply_url, job.job_url, job.source_page):
                host = urlparse(url or "").netloc.lower()
                if host:
                    domain = host
                    break
            store.upsert_company(
                company,
                source=source,
                discovery_source=source,
                domain=domain,
                confidence=0.7,
            )
            seen_companies.add(company.lower())
            stats["companies"] += 1
        for url in (job.apply_url, job.job_url, job.source_page):
            mapped = board_key_from_url(url or "")
            if not mapped:
                continue
            site, board = mapped
            key = (site, board.lower())
            if (
                not board
                or site not in BOARD_SITES
                or site not in cfg.sites
                or key in AGGREGATOR_BOARDS
                or key in seen_boards
            ):
                continue
            store.upsert_board_candidate(
                site, board, company=company, source=source, confidence=0.9
            )
            seen_boards.add(key)
            stats["candidates"] += 1
    return stats


def harvest_stored_data_into_registry(client: Client, cfg: Config) -> dict[str, int]:
    """Build the company/board backlog from data we already have offline.

    No search engine or extra crawl is involved: stored job rows, cached raw
    payloads and the company seed file are mined for employer names and ATS
    URLs.  Candidates wait in ``board_candidates`` until a polite probe proves
    they return jobs.
    """
    stats = {"companies": 0, "candidates": 0}
    store = client.store
    if store is None or not cfg.auto_discover:
        return stats

    seen_companies: set[str] = set()
    seen_boards: set[tuple[str, str]] = set()

    def add_company(name: str, source: str, confidence: float) -> None:
        label = (name or "").strip()
        key = label.lower()
        if not label or key in seen_companies:
            return
        seen_companies.add(key)
        store.upsert_company(
            label, source=source, discovery_source=source, confidence=confidence
        )
        stats["companies"] += 1

    def add_board(site: str, board: str, company: str, source: str, confidence: float) -> None:
        key = (site.lower(), board.lower())
        if (
            not board
            or site not in BOARD_SITES
            or site not in cfg.sites
            or key in AGGREGATOR_BOARDS
            or key in seen_boards
        ):
            return
        seen_boards.add(key)
        store.upsert_board_candidate(
            site, board, company=company, source=source, confidence=confidence
        )
        stats["candidates"] += 1

    for row in store.stored_job_rows(cfg.harvest_store_rows):
        company = str(row.get("company") or "").strip()
        add_company(company, "state_db", 0.6)
        for url in (str(row.get("apply_url") or ""), str(row.get("job_url") or "")):
            mapped = board_key_from_url(url)
            if mapped:
                add_board(mapped[0], mapped[1], company, "state_db", 0.85)
        site = str(row.get("site") or "").lower()
        board = str(row.get("board") or "").strip()
        if site and board:
            add_board(site, board, company, "state_db", 0.75)

    for url in store.cached_urls(cfg.harvest_cache_urls):
        mapped = board_key_from_url(url)
        if mapped:
            add_board(mapped[0], mapped[1], "", "raw_cache", 0.95)

    company_file = cfg.data_dir / "companies.txt"
    if company_file.is_file():
        for name in load_company_names(company_file):
            add_company(name, "company_seed", 0.8)
            slug_budget = max(50, cfg.discovery_probe_limit * 5)
            for slug in company_slugs(name):
                for site in DISCOVERY_SITES:
                    if site not in cfg.sites or len(seen_boards) >= slug_budget:
                        break
                    variant = slug.capitalize() if site == "smartrecruiters" else slug
                    add_board(site, variant, name, "company_seed", 0.6)
    return stats


def probe_candidate_boards(
    client: Client,
    cfg: Config,
    boards: dict[str, list[str]],
) -> tuple[int, int]:
    """Probe a capped batch of pending candidates; promote only live boards."""
    store = client.store
    if (
        store is None
        or not cfg.auto_discover
        or cfg.discovery_probe_limit <= 0
    ):
        return 0, 0
    pending = store.pending_candidates(limit=cfg.discovery_probe_limit)
    targets = [
        row for row in pending
        if row["site"] in cfg.sites
        and row["site"] in BOARD_SITES
        and (row["site"].lower(), row["board"].lower()) not in AGGREGATOR_BOARDS
    ]
    if not targets:
        return 0, 0

    def probe(row: dict[str, Any]) -> tuple[dict[str, Any], bool, str]:
        site, board = str(row["site"]), str(row["board"])
        client.begin_board("discover", f"{site}/{board}")
        url = probe_url_for(site, board)
        if not url:
            return row, False, "no probe URL"
        try:
            if site == "workday":
                data = client.post_json(url, {
                    "appliedFacets": {},
                    "limit": 20,
                    "offset": 0,
                    "searchText": "engineer",
                })
                has_jobs = bool(data.get("jobPostings"))
            elif site == "binary":
                page = client.get(url).text
                has_jobs = bool(
                    _json_object_after(binary_flight_text(page), "initialData")
                )
            elif site in {"greenhouse", "lever", "ashby", "workable", "smartrecruiters"}:
                has_jobs = _discovery_has_jobs(site, client.get_json(url))
            else:
                client.get(url)
                has_jobs = True
        except Exception as exc:  # noqa: BLE001 - a miss is the normal case
            return row, False, str(exc)
        return row, has_jobs, ""

    results: list[tuple[dict[str, Any], bool, str]] = []
    workers = max(1, min(cfg.workers, len(targets)))
    with ThreadPoolExecutor(max_workers=workers) as pool:
        results.extend(pool.map(probe, targets))

    promoted = 0
    dead = 0
    for row, ok, error in results:
        site, board = str(row["site"]), str(row["board"])
        store.record_candidate_probe(site, board, ok, error=error)
        bucket = boards.setdefault(site, [])
        if ok:
            if board not in bucket:
                bucket.append(board)
                promoted += 1
        else:
            dead += 1
    return promoted, dead


SOURCE_YIELD_COLUMNS = [
    "RUN_ID", "SITE", "BOARD", "QUERY", "COMPANY_KEY", "SCRAPED", "KEPT",
    "UNIQUE_COMPANIES", "APPLY_LINKS", "DETAIL_FAILURES", "REQUESTS",
    "DURATION_SECONDS", "ERROR",
]


CONTACT_TEMPLATE_COLUMNS = [
    "COMPANY",
    "COMPANY_KEY",
    "PERSONA",
    "TARGET_TITLE",
    "SUGGESTED_QUERY",
    "CONTACT_NAME",
    "CONTACT_TITLE",
    "PROFILE_URL",
    "EMAIL",
    "LOCATION",
    "SOURCE",
    "EVIDENCE_TEXT",
    "SOURCE_URL",
    "NOTES",
]

CONTACT_EXPORT_COLUMNS = [
    "COMPANY",
    "COMPANY_KEY",
    "PERSONA",
    "SENIORITY_RELATION",
    "CONTACT_NAME",
    "CONTACT_TITLE",
    "PROFILE_URL",
    "EMAIL",
    "LOCATION",
    "SOURCE",
    "CONFIDENCE",
    "VERIFIED",
    "STATUS",
    "RETRIEVED_AT",
    "EVIDENCE_TEXT",
    "SOURCE_URL",
    "NOTES",
]

CONTACT_PERSONAS = [
    (
        "recruiter",
        "Technical Recruiter / Talent Acquisition / HR",
        "{company} technical recruiter OR talent acquisition India LinkedIn",
    ),
    (
        "hiring_manager",
        "Hiring Manager / Engineering Manager / Team Lead",
        "{company} hiring manager OR engineering manager AI data India LinkedIn",
    ),
    (
        "senior_peer",
        "Senior/Lead in target function (one level senior)",
        "{company} senior data scientist OR senior AI engineer OR senior ML engineer India LinkedIn",
    ),
]

CONTACT_PERSONA_TITLES = {
    persona: title for persona, title, _ in CONTACT_PERSONAS
}
PERSONA_COLUMN_PREFIX = {
    "recruiter": "RECRUITER",
    "hiring_manager": "HIRING MANAGER",
    "senior_peer": "SENIOR PEER",
}

COMPANY_CONTACT_SHEET = "Companies & Contacts"
COMPANY_CONTACT_COLUMNS = [
    "COMPANY",
    "COMPANY_KEY",
    "JOBS TODAY",
    "JOB TITLES",
    "RECRUITER NAME",
    "RECRUITER TITLE",
    "RECRUITER PROFILE",
    "RECRUITER EMAIL",
    "HIRING MANAGER NAME",
    "HIRING MANAGER TITLE",
    "HIRING MANAGER PROFILE",
    "HIRING MANAGER EMAIL",
    "SENIOR PEER NAME",
    "SENIOR PEER TITLE",
    "SENIOR PEER PROFILE",
    "SENIOR PEER EMAIL",
    "CONTACT STATUS",
    "EVIDENCE / NOTES",
]


def harvest_contact_evidence(store: StateStore, cfg: Config) -> dict[str, int]:
    """Mine contact clues from job descriptions we already stored offline."""
    stats = {"records": 0, "emails": 0, "linkedin": 0, "names": 0}

    def store_records(records: Iterable[dict[str, Any]]) -> None:
        for record in records:
            store.upsert_contact_evidence(record)
            stats["records"] += 1
            stats["names"] += int(bool(record.get("contact_name")))
            stats["emails"] += int(bool(record.get("email")))
            stats["linkedin"] += int(bool(record.get("linkedin_url")))

    for row in store.job_evidence_rows(cfg.harvest_contact_rows):
        try:
            stored = json.loads(row.get("row_json") or "{}")
        except (TypeError, ValueError):
            stored = {}
        description = ""
        if isinstance(stored, dict):
            description = str(stored.get("DESCRIPTION") or "")
        source_url = str(row.get("job_url") or row.get("apply_url") or "")
        location = " ".join(filter(None, (
            str(row.get("city") or ""),
            str(row.get("country") or ""),
            str(row.get("location_raw") or ""),
        )))
        store_records(extract_contact_evidence(
            description,
            company=str(row.get("company") or ""),
            source_url=source_url,
            source="job_description",
            location=location,
            retrieved_at=str(row.get("last_seen") or ""),
        ))

    for row in store.parsed_payload_rows(cfg.harvest_contact_payloads):
        store_records(extract_from_payload(
            row.get("jobs_json") or "",
            company=str(row.get("company") or ""),
            source_url=f"parsed:{row.get('site') or ''}/{row.get('board') or ''}",
            source="parsed_payload",
            retrieved_at=str(row.get("parsed_at") or ""),
        ))
    return stats


def contact_target_companies(
    store: StateStore, *, limit: int = 100, min_openings: int = 0
) -> list[dict[str, Any]]:
    companies = store.companies_needing_contacts(limit=max(limit * 3, limit))
    selected: list[dict[str, Any]] = []
    seen: set[str] = set()
    for row in companies:
        openings = int(row.get("opening_count") or 0)
        kept = int(row.get("kept_count") or 0)
        if openings < min_openings and kept < min_openings:
            continue
        key = str(row.get("company_key") or "")
        if key:
            seen.add(key)
        selected.append(row)
        if len(selected) >= limit:
            return selected

    # Fallback for older DBs that have jobs but no company registry rows yet.
    if len(selected) < limit:
        for row in store._rows(
            """
            SELECT company, COUNT(*) AS opening_count
            FROM jobs
            WHERE closed_at IS NULL AND TRIM(company) <> ''
            GROUP BY company
            ORDER BY opening_count DESC, company COLLATE NOCASE
            LIMIT ?
            """,
            (max(limit * 3, limit),),
        ):
            name = str(row["company"] or "").strip()
            key = normalize_company_key(name)
            if not name or key in seen:
                continue
            seen.add(key)
            selected.append({
                "company_key": key,
                "name": name,
                "opening_count": int(row["opening_count"] or 0),
                "kept_count": 0,
            })
            if len(selected) >= limit:
                break
    return selected


def build_contact_template_rows(
    companies: Iterable[dict[str, Any]],
    evidence: Iterable[dict[str, Any]] = (),
    *,
    role_hint: str = "",
) -> list[dict[str, str]]:
    """Build 3 persona rows per company, pre-filled with stored evidence."""
    best: dict[tuple[str, str], dict[str, Any]] = {}
    for item in evidence:
        key = str(item.get("company_key") or "")
        persona = str(item.get("persona") or "").lower()
        if not key or not persona:
            continue
        slot = (key, persona)
        current = best.get(slot)
        if current is None or float(item.get("confidence") or 0) > float(current.get("confidence") or 0):
            best[slot] = dict(item)

    next_role = infer_next_role(role_hint) if role_hint else "Senior / Lead in the same technical function"
    rows: list[dict[str, str]] = []
    for company in companies:
        name = str(company.get("name") or company.get("company_key") or "").strip()
        key = str(company.get("company_key") or normalize_company_key(name))
        for persona, target_title, query in CONTACT_PERSONAS:
            found = best.get((key, persona), {})
            contact_name = str(found.get("contact_name") or "").strip()
            contact_title = str(found.get("contact_title") or "").strip()
            profile = str(found.get("linkedin_url") or "").strip()
            email = str(found.get("email") or "").strip()
            evidence_text = str(found.get("evidence_text") or "").strip()
            source_url = str(found.get("source_url") or "").strip()
            suggested = query.format(company=name)
            if contact_name:
                suggested = f'"{contact_name}" {name} LinkedIn'
            elif email:
                suggested = f'"{email}" {name}'

            if persona == "senior_peer":
                target_title = contact_title or next_role
            elif persona == "hiring_manager" and contact_title:
                target_title = contact_title

            rows.append({
                "COMPANY": name,
                "COMPANY_KEY": key,
                "PERSONA": persona,
                "TARGET_TITLE": target_title,
                "SUGGESTED_QUERY": suggested,
                "CONTACT_NAME": contact_name,
                "CONTACT_TITLE": contact_title,
                "PROFILE_URL": profile,
                "EMAIL": email,
                "LOCATION": str(found.get("location") or "").strip(),
                "SOURCE": "evidence" if found else "manual",
                "EVIDENCE_TEXT": evidence_text,
                "SOURCE_URL": source_url,
                "NOTES": "Evidence is advisory - verify before use." if found else "",
            })
    return rows


def write_contact_template(path: Path, rows: Iterable[dict[str, str]]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=CONTACT_TEMPLATE_COLUMNS)
        writer.writeheader()
        for row in rows:
            writer.writerow({key: row.get(key, "") for key in CONTACT_TEMPLATE_COLUMNS})
    return path


def read_contact_rows(path: Path) -> list[dict[str, str]]:
    with path.open("r", encoding="utf-8-sig", newline="") as handle:
        reader = csv.DictReader(handle)
        return [dict(row) for row in reader]


def import_contact_rows(
    store: StateStore, rows: Iterable[dict[str, Any]], *, source_default: str = "manual"
) -> dict[str, int]:
    stats = {"imported": 0, "skipped": 0, "companies": 0}
    seen_companies: set[str] = set()
    for row in rows:
        company = str(
            row.get("COMPANY") or row.get("company") or row.get("Company") or ""
        ).strip()
        name = str(
            row.get("CONTACT_NAME") or row.get("contact_name") or row.get("name") or ""
        ).strip()
        title = str(
            row.get("CONTACT_TITLE") or row.get("contact_title") or row.get("title") or ""
        ).strip()
        profile = str(
            row.get("PROFILE_URL") or row.get("profile_url") or row.get("linkedin") or ""
        ).strip()
        email = str(row.get("EMAIL") or row.get("email") or "").strip()
        if not company or not any([name, title, profile, email]):
            stats["skipped"] += 1
            continue
        persona = str(row.get("PERSONA") or row.get("persona") or "").strip().lower()
        notes = str(row.get("NOTES") or row.get("notes") or "").strip()
        target = str(row.get("TARGET_TITLE") or row.get("target_title") or "").strip()
        evidence = str(row.get("EVIDENCE_TEXT") or row.get("evidence_text") or "").strip()
        source_url = str(row.get("SOURCE_URL") or row.get("source_url") or "").strip()
        if target and target not in notes:
            notes = f"{notes} | target: {target}".strip(" |")
        if evidence and evidence not in notes:
            notes = f"{notes} | evidence: {evidence}".strip(" |")
        if source_url and source_url not in notes:
            notes = f"{notes} | source: {source_url}".strip(" |")
        key = store.upsert_company_contact(
            company=company,
            contact_name=name,
            contact_title=title,
            persona=persona,
            seniority_relation=target,
            profile_url=profile,
            email=email,
            location=str(row.get("LOCATION") or row.get("location") or "").strip(),
            source=str(row.get("SOURCE") or row.get("source") or source_default).strip() or source_default,
            notes=notes,
        )
        if key:
            stats["imported"] += 1
            seen_companies.add(key)
        else:
            stats["skipped"] += 1
    stats["companies"] = len(seen_companies)
    return stats


def write_company_contacts_csv(path: Path, rows: Iterable[dict[str, Any]]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=CONTACT_EXPORT_COLUMNS, extrasaction="ignore")
        writer.writeheader()
        for row in rows:
            out = dict(row)
            out["COMPANY"] = row.get("company_name") or row.get("COMPANY") or ""
            out["COMPANY_KEY"] = row.get("company_key") or ""
            out["CONTACT_NAME"] = row.get("contact_name") or ""
            out["CONTACT_TITLE"] = row.get("contact_title") or ""
            out["PROFILE_URL"] = row.get("profile_url") or ""
            out["SENIORITY_RELATION"] = row.get("seniority_relation") or ""
            out["RETRIEVED_AT"] = row.get("retrieved_at") or ""
            out["EVIDENCE_TEXT"] = row.get("evidence_text") or ""
            out["SOURCE_URL"] = row.get("source_url") or ""
            writer.writerow({key: out.get(key, "") for key in CONTACT_EXPORT_COLUMNS})
    return path


def merged_contact_rows(store: StateStore) -> list[dict[str, Any]]:
    """Combine authoritative manual contacts with advisory evidence."""
    rows: list[dict[str, Any]] = []
    for row in store.company_contacts(limit=10000):
        item = dict(row)
        item["kind"] = "contact"
        rows.append(item)
    for row in store.contact_evidence(limit=10000):
        rows.append({
            "company_key": row.get("company_key", ""),
            "company_name": row.get("company_name", ""),
            "contact_name": row.get("contact_name", ""),
            "contact_title": row.get("contact_title", ""),
            "persona": row.get("persona", ""),
            "seniority_relation": "",
            "profile_url": row.get("linkedin_url", ""),
            "email": row.get("email", ""),
            "location": row.get("location", ""),
            "source": row.get("source", "job_description"),
            "confidence": row.get("confidence", 0),
            "verified": 0,
            "status": "active",
            "retrieved_at": row.get("last_seen", ""),
            "evidence_text": row.get("evidence_text", ""),
            "source_url": row.get("source_url", ""),
            "notes": "Evidence is advisory - verify before use.",
            "kind": "evidence",
        })
    return rows


def select_top_contacts(
    rows: Iterable[dict[str, Any]], *, per_company: int = 3
) -> list[dict[str, Any]]:
    """Pick up to N contacts per company, preferring persona diversity."""
    persona_order = {"recruiter": 0, "hiring_manager": 1, "senior_peer": 2}

    def rank(item: dict[str, Any]) -> tuple[int, int, float, str]:
        # Rows from company_contacts are authoritative, even when they came
        # from a confirmed/pre-filled evidence template. Raw evidence rows are
        # only a fallback and can never displace a stored contact.
        kind = str(item.get("kind") or "").lower()
        source = str(item.get("source") or "").lower()
        source_priority = 0 if kind == "contact" or source == "manual" else 1
        return (
            source_priority,
            persona_order.get(str(item.get("persona") or "").lower(), 9),
            -float(item.get("confidence") or 0),
            str(item.get("retrieved_at") or ""),
        )

    def identity(item: dict[str, Any]) -> tuple[str, str, str, str, str]:
        key = str(item.get("company_key") or normalize_company_key(
            str(item.get("company_name") or "")
        )).lower()
        name = str(item.get("contact_name") or "").strip().lower()
        title = str(item.get("contact_title") or "").strip().lower()
        if name or title:
            # A confirmed manual row and its evidence source are the same
            # person even if only one carries a profile URL or email.
            return (key, name, title, "", "")
        return (
            key, "", "",
            str(item.get("profile_url") or "").strip().lower(),
            str(item.get("email") or "").strip().lower(),
        )

    grouped: dict[str, list[dict[str, Any]]] = {}
    seen_identities: dict[str, set[tuple[str, str, str, str, str]]] = {}
    for row in sorted(rows, key=rank):
        key = identity(row)[0]
        if not key:
            continue
        bucket = grouped.setdefault(key, [])
        if identity(row) in seen_identities.setdefault(key, set()):
            continue
        seen_identities[key].add(identity(row))
        bucket.append(dict(row))

    selected: list[dict[str, Any]] = []
    for key in sorted(grouped):
        items = grouped[key]
        best_by_persona: dict[str, dict[str, Any]] = {}
        for item in items:
            persona = str(item.get("persona") or "").lower() or "_"
            if persona not in best_by_persona:
                best_by_persona[persona] = item
        picked = [
            best_by_persona[persona]
            for persona in ("recruiter", "hiring_manager", "senior_peer")
            if persona in best_by_persona
        ]
        if len(picked) < per_company:
            chosen = {id(item) for item in picked}
            for item in items:
                if id(item) in chosen:
                    continue
                picked.append(item)
                if len(picked) >= per_company:
                    break
        selected.extend(picked[:per_company])
    return selected


def harvest_evidence_from_jobs(
    store: StateStore | None,
    jobs: Iterable[Job],
    cfg: Config,
) -> dict[str, int]:
    """Mine clues from this run's kept job descriptions (offline, capped)."""
    stats = {"records": 0, "emails": 0, "linkedin": 0, "names": 0}
    if store is None:
        return stats
    limit = max(0, int(getattr(cfg, "harvest_contact_rows", 2000)))
    for index, job in enumerate(jobs):
        if index >= limit:
            break
        company = str(getattr(job, "company", "") or "").strip()
        if not company_key(company):
            continue
        location = " ".join(filter(None, (
            str(getattr(job, "city", "") or ""),
            str(getattr(job, "country", "") or ""),
            str(getattr(job, "location_raw", "") or ""),
        )))
        source_url = str(
            getattr(job, "job_url", "")
            or getattr(job, "apply_url", "")
            or getattr(job, "source_page", "")
            or ""
        )
        records = extract_contact_evidence(
            getattr(job, "description", ""),
            company=company,
            source_url=source_url,
            source="job_description",
            location=location,
            retrieved_at=str(getattr(job, "retrieved_at_utc", "") or "") or None,
        )
        for record in records:
            store.upsert_contact_evidence(record)
            stats["records"] += 1
            stats["names"] += int(bool(record.get("contact_name")))
            stats["emails"] += int(bool(record.get("email")))
            stats["linkedin"] += int(bool(record.get("linkedin_url")))
    return stats


def build_company_contact_sheet_rows(
    store: StateStore | None,
    jobs: Iterable[Job],
) -> tuple[list[dict[str, Any]], dict[str, int]]:
    """One row per company in the final results, with 3 persona contact slots."""
    stats = {"companies": 0, "manual": 0, "evidence": 0}
    companies: dict[str, dict[str, Any]] = {}
    for job in jobs:
        key = company_key(getattr(job, "company", "") or "")
        if not key:
            continue
        company = companies.setdefault(key, {
            "company_key": key,
            "company": str(getattr(job, "company", "") or "").strip(),
            "jobs": 0,
            "titles": [],
        })
        company["jobs"] += 1
        title = str(getattr(job, "title", "") or "").strip()
        if title and title not in company["titles"]:
            company["titles"].append(title)
    if not companies:
        return [], stats

    contact_rows = merged_contact_rows(store) if store is not None else []
    relevant = [
        row for row in contact_rows
        if str(row.get("company_key") or "").lower() in companies
    ]
    selected = select_top_contacts(relevant, per_company=3)
    best_by_company: dict[str, dict[str, dict[str, Any]]] = {}
    for row in selected:
        key = str(row.get("company_key") or "").lower()
        persona = str(row.get("persona") or "").lower()
        if key in companies and persona:
            best_by_company.setdefault(key, {}).setdefault(persona, row)

    rows: list[dict[str, Any]] = []
    for key, company in companies.items():
        found = best_by_company.get(key, {})
        kinds = {str(row.get("kind") or "") for row in found.values()}
        status = (
            "manual" if "contact" in kinds
            else "evidence" if "evidence" in kinds
            else "none"
        )
        stats["companies"] += 1
        stats["manual"] += int(status == "manual")
        stats["evidence"] += int(status == "evidence")

        titles = company["titles"]
        title_text = " | ".join(titles[:6])
        if len(titles) > 6:
            title_text += f" (+{len(titles) - 6} more)"

        notes: list[str] = []
        row: dict[str, Any] = {
            "COMPANY": company["company"],
            "COMPANY_KEY": key,
            "JOBS TODAY": company["jobs"],
            "JOB TITLES": title_text,
            "CONTACT STATUS": status,
        }
        for persona, target_title, query in CONTACT_PERSONAS:
            prefix = PERSONA_COLUMN_PREFIX[persona]
            contact = found.get(persona, {})
            name = str(contact.get("contact_name") or "").strip()
            title = str(contact.get("contact_title") or "").strip()
            if not title:
                title = (
                    infer_next_role(titles[0]) if persona == "senior_peer" and titles
                    else str(CONTACT_PERSONA_TITLES.get(persona) or target_title)
                )
            profile = str(contact.get("profile_url") or "").strip()
            email = str(contact.get("email") or "").strip()
            row.update({
                f"{prefix} NAME": name,
                f"{prefix} TITLE": title,
                f"{prefix} PROFILE": profile,
                f"{prefix} EMAIL": email,
            })
            if contact:
                evidence = str(contact.get("evidence_text") or "").strip()
                source_url = str(contact.get("source_url") or "").strip()
                if evidence:
                    notes.append(f"{persona}: {evidence}")
                if source_url:
                    notes.append(f"{persona} source: {source_url}")
            else:
                notes.append(f"Search: {query.format(company=company['company'])}")
        row["EVIDENCE / NOTES"] = " | ".join(dict.fromkeys(notes))[:800]
        rows.append(row)
    return rows, stats


def write_source_yield_csv(path: Path, rows: Iterable[dict[str, Any]]) -> Path:
    """Export the telemetry that drives board budgets and query tuning."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.DictWriter(
            handle, fieldnames=SOURCE_YIELD_COLUMNS, extrasaction="ignore"
        )
        writer.writeheader()
        for row in rows:
            writer.writerow({
                "RUN_ID": row.get("run_id", ""),
                "SITE": row.get("site", ""),
                "BOARD": row.get("board", ""),
                "QUERY": row.get("query", ""),
                "COMPANY_KEY": row.get("company_key", ""),
                "SCRAPED": row.get("scraped", 0),
                "KEPT": row.get("kept", 0),
                "UNIQUE_COMPANIES": row.get("unique_companies", 0),
                "APPLY_LINKS": row.get("apply_links", 0),
                "DETAIL_FAILURES": row.get("detail_failures", 0),
                "REQUESTS": row.get("requests", 0),
                "DURATION_SECONDS": round(
                    float(row.get("duration_seconds") or row.get("duration") or 0), 3
                ),
                "ERROR": row.get("error", ""),
            })
    return path


GOOGLE_HOST_SUFFIXES = (
    "google.com",
    "googleadservices.com",
    "googleusercontent.com",
    "gstatic.com",
)


def is_google_host(host: str) -> bool:
    """True for google.com and its country domains (google.co.in, google.de)."""
    host = (host or "").lower().split(":")[0]
    if not host:
        return False
    if any(host == suffix or host.endswith("." + suffix) for suffix in GOOGLE_HOST_SUFFIXES):
        return True
    return bool(re.fullmatch(r"(?:www\.)?google\.[a-z]{2,3}(?:\.[a-z]{2})?", host))


def is_google_url(url: str) -> bool:
    """True for any Google-owned URL, including /goto and search panels."""
    try:
        parsed = urlparse((url or "").strip())
    except ValueError:
        return False
    return parsed.scheme in ("http", "https") and is_google_host(parsed.netloc)




# Google Forms are Google-hosted like the jobs panel, but unlike a panel URL
# they *are* an application form, so they must survive the Google filter.
GOOGLE_FORM_RE = re.compile(
    r"https?://(?:"
    r"forms\.gle/[^\s\"'<>]+"
    r"|(?:docs|forms)\.google\.com/forms/[^\s\"'<>]+"
    r")",
    re.IGNORECASE,
)


def is_google_form_url(url: str) -> bool:
    """True for a Google Form (forms.gle or docs.google.com/forms/...)."""
    try:
        parsed = urlparse((url or "").strip())
    except ValueError:
        return False
    if parsed.scheme not in ("http", "https"):
        return False
    host = (parsed.netloc or "").lower().split(":")[0]
    if host in ("forms.gle", "www.forms.gle"):
        return True
    if host in ("forms.google.com", "www.forms.google.com"):
        return True
    return is_google_host(host) and (parsed.path or "").lower().startswith("/forms")


def extract_google_form_url(text: str | None) -> str:
    """First Google Form URL found in text or HTML, or an empty string.

    Job descriptions are the usual place: many Indian employers publish the
    role on a board but collect applications through a Google Form linked in
    the body.  The scan runs over the raw HTML too, so an anchor whose URL is
    hidden behind link text is still found before html_to_text drops it.
    """
    if not text:
        return ""
    decoded = html_lib.unescape(text)
    for match in GOOGLE_FORM_RE.findall(decoded):
        url = match.rstrip(".,;:!?'\"<>]}).")
        url = url.replace("&amp;", "&")
        if is_google_form_url(url):
            return url
    return ""


def detect_form_url(job: Job) -> None:
    """Fill ``job.form_url`` from the row's text and prefer it when no apply link exists.

    Runs before the description is truncated, so a form link anywhere in the
    posting is still found.  When a board exposes no apply link at all, the
    form becomes the apply link instead of the row being written blank.
    """
    if not job.form_url:
        job.form_url = (
            extract_google_form_url(job.description)
            or extract_google_form_url(job.source_posted_text)
            or extract_google_form_url(job.apply_url)
        )
    if not (job.apply_url or "").strip() and job.form_url:
        job.apply_url = job.form_url


















def enrich_and_filter(jobs: list[Job], cfg: Config) -> tuple[list[Job], dict[str, int]]:
    stats = {
        "scraped": len(jobs),
        "no_title_match": 0,
        "no_location_match": 0,
        "us_location": 0,
        "non_india": 0,
        "visa_friendly_us": 0,
        "too_senior": 0,
        "too_old": 0,
        "kept": 0,
    }
    kept: list[Job] = []
    for job in jobs:
        title_hit = next((t for t in cfg.titles if title_matches(job.title, t)), "")
        if not title_hit:
            stats["no_title_match"] += 1
            continue
        # Non-technical roles never reach a candidate looking for an entry-level
        # AI / data job.
        if EXCLUDE_TITLE_RE.search(job.title):
            stats["no_title_match"] += 1
            continue
        country, city = parse_location(
            job.location_raw,
            getattr(job, "country_hint", "") or "",
            getattr(job, "city_hint", "") or "",
        )
        job.country = country
        job.city = city
        raw_location = job.location_raw or ""
        us_location = is_us_location(
            country,
            raw_location,
            getattr(job, "country_hint", "") or "",
        )
        # Strict India-only gate.  Canada, the US and global remote roles are
        # dropped here even when the location keyword list would accept them.
        # An explicit opt-in keeps US roles that look visa-friendly.
        india_proven = is_india_location(
            country,
            city,
            raw_location,
            getattr(job, "country_hint", "") or "",
            getattr(job, "city_hint", "") or "",
        )
        visa_friendly_us = False
        if cfg.india_only and not india_proven:
            if cfg.us_visa_friendly and us_location and is_visa_friendly_job(job):
                visa_friendly_us = True
                stats["visa_friendly_us"] += 1
            else:
                if us_location or country == "United States":
                    stats["us_location"] += 1
                else:
                    stats["non_india"] += 1
                continue
        # With a search matrix each title only accepts the locations that were
        # enabled for it; otherwise every title accepts every location.
        if cfg.matrix is not None:
            allowed_locations = cfg.matrix.locations_for(title_hit)
        else:
            allowed_locations = list(cfg.locations)
        location_hit = next(
            (loc for loc in allowed_locations if matches_keyword(job.location_raw, loc)), ""
        )
        # An Indian city ("Bengaluru, Karnataka") proves the country even when
        # the raw string never says "India", so treat it as an India match.
        if not location_hit and (country.lower() == "india" or india_proven) and any(
            matches_keyword(loc, "india") for loc in allowed_locations
        ):
            location_hit = "India"
        if not location_hit and visa_friendly_us:
            location_hit = "US (visa-friendly)"
        if not location_hit:
            stats["no_location_match"] += 1
            if cfg.require_location_match:
                continue
        job.matched_title = title_hit
        job.matched_location = location_hit
        job.level = detect_level(job.title, job.description)
        # Entry-level only.  The years check has to run on the full description,
        # so it happens before the text is truncated to description_limit.  The
        # title is included because some boards put the band there ("Engineer
        # (2-4 yrs)") and leave it out of the body.
        years = required_years(f"{job.title}\n{job.description}")
        if cfg.skip_senior and (
            job.level in {"Senior", "Lead", "Mid-Level"}
            or SENIOR_TITLE_RE.search(job.title)
            or (years is not None and years > cfg.max_years)
        ):
            stats["too_senior"] += 1
            continue
        max_age = cfg.max_age_days_for(job.site)
        if max_age and job.posted_at_utc:
            posted = parse_iso(job.posted_at_utc)
            # Same cutoff as validate_jobs uses, so the filter and the check
            # can never disagree about a posting that sits on the boundary.
            if posted and posted < now_utc() - timedelta(days=max_age):
                stats["too_old"] += 1
                continue
        detect_form_url(job)
        job.description = (job.description or "")[: cfg.description_limit]
        kept.append(job)
    stats["kept"] = len(kept)
    return kept, stats


def dedupe(jobs: list[Job]) -> list[Job]:
    seen: set[Any] = set()
    unique: list[Job] = []
    for job in jobs:
        apply_url = (job.apply_url or "").strip()
        if apply_url:
            key: Any = apply_url.lower()
        elif (job.form_url or "").strip():
            key = job.form_url.strip().lower()
        else:
            key = (job.site, job.job_id or job.title)
        if key in seen:
            continue
        seen.add(key)
        unique.append(job)
    return unique


def company_key(company: str) -> str:
    """Normalise an employer name so case / punctuation do not split groups."""
    return normalize_company_key(company)


def best_per_company(jobs: list[Job]) -> list[Job]:
    """Keep only the highest-scoring role for each employer.

    Foundation and aggregator boards often post several near-identical roles
    under one company name.  Applying to each of them is noise, so one row per
    employer survives.  Rows without a company name are never grouped; there is
    nothing safe to group them by.
    """
    best_index: dict[str, int] = {}
    for index, job in enumerate(jobs):
        key = company_key(job.company)
        if not key:
            continue
        current = best_index.get(key)
        if current is None or job.score > jobs[current].score:
            best_index[key] = index
    return [
        job
        for index, job in enumerate(jobs)
        if not company_key(job.company)
        or best_index[company_key(job.company)] == index
    ]


def drop_republished(jobs: list[Job], store: Any) -> tuple[list[Job], list[Job]]:
    """Split out postings that reuse a company+title we have already seen.

    Internshala gives a relisted role a fresh job id each time a foundation
    reposts it, so the id-based fingerprint cannot spot the repeat.  The store
    keeps the fingerprint of the first posting that owned each company+title
    pair; a later row with the same pair but a different fingerprint is a
    relist and is returned separately so the caller can hide it.
    """
    if store is None:
        return jobs, []
    owners = store.content_owners(
        job.content_key() for job in jobs if job.content_key()
    )
    kept: list[Job] = []
    dropped: list[Job] = []
    for job in jobs:
        key = job.content_key()
        if key:
            identity = job.fingerprint or job_fingerprint(
                job.site,
                job.job_id,
                job.apply_url,
                job.job_url,
                job.title,
                job.company,
            )
            job.fingerprint = identity
            owner = owners.get(key)
            if owner and owner != identity:
                dropped.append(job)
                continue
        kept.append(job)
    return kept, dropped


def is_india_or_remote(country: str, location_raw: str) -> bool:
    """True for postings someone based in India could actually take.

    India-based rows qualify on country alone.  Remote rows only qualify when
    they also name India, so a "Remote - US" role is not counted as local.
    """
    if (country or "").strip().lower() == "india":
        return True
    text = location_raw or ""
    return bool(REMOTE_RE.search(text) and INDIA_RE.search(text))


def build_india_remote_dump(
    fetched_by_site: dict[str, list[Job]], cfg: Config
) -> list[Job]:
    """Entry-level India / remote-India (and opt-in US visa-friendly) postings.

    The main output needs the title to match a keyword.  A role such as
    "Fullstack Engineer, Pune" is still worth seeing, so it lands here instead
    - but only if it is entry level: senior, lead, mid-level and roles asking
    for more than ``MAX_YEARS`` are left out entirely.

    When ``us_visa_friendly`` is enabled, US roles that look sponsorship-friendly
    are included too, so a title the keyword list missed still surfaces.
    """
    candidates: list[Job] = []
    for jobs in fetched_by_site.values():
        for job in jobs:
            raw = job.location_raw or ""
            hint = getattr(job, "country_hint", "") or ""
            # Cheap regex gate first: running the full country/city parser over
            # 20k+ postings would cost seconds for rows that cannot qualify.
            cheap_india = bool(
                INDIA_RE.search(raw) or REMOTE_RE.search(raw) or INDIA_RE.search(hint)
            )
            cheap_us = cfg.us_visa_friendly and bool(
                US_LOCATION_RE.search(raw)
                or (hint or "").strip().lower() in {"us", "usa", "united states"}
            )
            if not cheap_india and not cheap_us:
                continue
            country, city = parse_location(
                raw, hint, getattr(job, "city_hint", "") or ""
            )
            india_ok = is_india_or_remote(country, raw)
            us_visa_ok = (
                cfg.us_visa_friendly
                and not india_ok
                and is_us_location(country, raw, hint)
                and is_visa_friendly_job(job)
            )
            if not india_ok and not us_visa_ok:
                continue
            # Same cutoff as enrich_and_filter, so the two cannot disagree.
            max_age = cfg.max_age_days_for(job.site)
            if max_age and job.posted_at_utc:
                posted = parse_iso(job.posted_at_utc)
                if posted and posted < now_utc() - timedelta(days=max_age):
                    continue
            job.country = country
            job.city = city
            detect_form_url(job)
            job.level = detect_level(job.title, job.description)
            # Non-technical roles and freelance gigs stay out, same as the main
            # list.
            if EXCLUDE_TITLE_RE.search(job.title):
                continue
            # Entry level only - a senior posting is not useful to review here.
            years = required_years(f"{job.title}\n{job.description}")
            if cfg.skip_senior and (
                job.level in {"Senior", "Lead", "Mid-Level"}
                or SENIOR_TITLE_RE.search(job.title)
                or (years is not None and years > cfg.max_years)
            ):
                continue
            # Anything whose title matches is already in the main list.
            if any(title_matches(job.title, t) for t in cfg.titles):
                continue
            candidates.append(job)
    seen: set[str] = set()
    unique: list[Job] = []
    for job in candidates:
        key = (
            (job.apply_url or "").strip().lower()
            or (job.form_url or "").strip().lower()
            or (job.job_url or "").strip().lower()
            or job.title
        )
        if key in seen:
            continue
        seen.add(key)
        unique.append(job)
    unique.sort(key=lambda job: job.posted_date or "", reverse=True)
    return unique


def score_and_sort(
    jobs: list[Job], weights: dict[str, Any] | None = None
) -> list[Job]:
    """Score every job 0-100 and sort highest first; newest wins ties."""
    weights = weights or DEFAULT_WEIGHTS
    for job in jobs:
        job.score = score_job(job, weights)
    jobs.sort(key=lambda job: job.posted_date or "", reverse=True)
    jobs.sort(key=lambda job: job.score, reverse=True)
    return jobs


# --------------------------------------------------------------------------- #
# Writers
# --------------------------------------------------------------------------- #
def write_csv(path: Path, jobs: list[Job]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=CSV_COLUMNS, extrasaction="ignore")
        writer.writeheader()
        for job in jobs:
            writer.writerow(job.as_row())
    return path


APPLY_LIST_COLUMNS = [
    "POSTED",
    "ROLE",
    "COMPANY",
    "SCORE",
    "LEVEL",
    "CITY",
    "APPLY URL",
    "GOOGLE FORM",
]


def write_apply_list(
    path: Path, jobs: list[Job], limit: int | None = None
) -> Path:
    """Write a compact, apply-first list of every job with an apply link."""
    rows = [
        job
        for job in jobs
        if (job.apply_url or "").strip() or (job.form_url or "").strip()
    ]
    rows.sort(key=lambda job: job.posted_date or "", reverse=True)
    rows.sort(key=lambda job: job.score, reverse=True)
    if limit is not None:
        rows = rows[:limit]
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.writer(handle)
        writer.writerow(APPLY_LIST_COLUMNS)
        for job in rows:
            writer.writerow([
                job.posted_date,
                job.title,
                job.company,
                job.score,
                job.level,
                job.city,
                job.apply_url,
                job.form_url,
            ])
    return path


def write_wide_dump(path: Path, jobs: list[Job]) -> Path:
    """Write the India / remote dump with short descriptions."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.DictWriter(
            handle, fieldnames=CSV_COLUMNS, extrasaction="ignore"
        )
        writer.writeheader()
        for job in jobs:
            row = job.as_row()
            row["DESCRIPTION"] = (row["DESCRIPTION"] or "")[:400]
            writer.writerow(row)
    return path


# --------------------------------------------------------------------------- #
# Validation
# --------------------------------------------------------------------------- #
@dataclass
class ValidationReport:
    """The result of checking the scraped rows before they are shipped."""

    status: str = "PASS"
    rows: int = 0
    checks: list[tuple[str, str, str]] = field(default_factory=list)

    def add(self, name: str, ok: bool, detail: str, fatal: bool = False) -> None:
        level = "PASS" if ok else ("FAIL" if fatal else "WARN")
        self.checks.append((name, level, detail))
        if not ok:
            if fatal or self.status == "PASS":
                self.status = "FAIL" if fatal else "WARN"
            if fatal:
                self.status = "FAIL"

    def render(self) -> str:
        lines = [
            "Validation report",
            "=" * 60,
            f"Status : {self.status}",
            f"Rows   : {self.rows}",
            "",
        ]
        for name, level, detail in self.checks:
            lines.append(f"[{level:4}] {name}: {detail}")
        return "\n".join(lines) + "\n"


def validate_jobs(jobs: list[Job], cfg: Config, scraped: int = 0) -> ValidationReport:
    """Check the rows that are about to be written.

    A scrape that silently produces nothing, or that leaks senior / stale
    postings, is worse than a crash - so the rows are checked before they are
    handed over.
    """
    report = ValidationReport(rows=len(jobs))

    if not jobs:
        report.add(
            "Rows written", False,
            f"no rows survived the filters (scraped {scraped})", fatal=scraped > 0,
        )
        return report
    report.add("Rows written", True, f"{len(jobs)} rows (scraped {scraped})")

    apply_urls = [(job.apply_url or "").strip() for job in jobs]
    with_apply = [url for url in apply_urls if url]
    report.add(
        "Apply links",
        len(with_apply) == len(jobs),
        f"{len(with_apply)}/{len(jobs)} rows carry an apply URL",
    )

    form_rows = [job for job in jobs if (job.form_url or "").strip()]
    report.add(
        "Google Form links",
        True,
        f"{len(form_rows)}/{len(jobs)} row(s) carry a Google Form application link",
    )


    duplicates = len(with_apply) - len(set(with_apply))
    report.add(
        "Duplicate apply URLs", duplicates == 0,
        f"{duplicates} duplicate apply URL(s)",
        fatal=duplicates > 0,
    )

    missing_title = sum(1 for job in jobs if not (job.title or "").strip())
    missing_company = sum(1 for job in jobs if not (job.company or "").strip())
    report.add(
        "Required fields",
        missing_title == 0 and missing_company == 0,
        f"{missing_title} row(s) without a title, {missing_company} without a company",
    )

    board_limit = cfg.max_age_days
    if board_limit:
        stale = 0
        undated = 0
        for job in jobs:
            posted = parse_iso(job.posted_at_utc)
            if posted is None:
                undated += 1
            elif posted < now_utc() - timedelta(days=board_limit):
                stale += 1
        report.add(
            f"Freshness (boards <= {board_limit}d)",
            stale == 0,
            f"{stale} row(s) older than {board_limit} days, {undated} without a date",
            fatal=stale > 0,
        )

    senior_rows = [
        job for job in jobs
        if job.level in {"Senior", "Lead", "Mid-Level"} or SENIOR_TITLE_RE.search(job.title)
    ]
    report.add(
        "Seniority filter", not senior_rows,
        f"{len(senior_rows)} senior / lead row(s) slipped through",
        fatal=bool(senior_rows),
    )

    levels: dict[str, int] = {}
    for job in jobs:
        levels[job.level or "Unspecified"] = levels.get(job.level or "Unspecified", 0) + 1
    report.add(
        "Level mix", True,
        ", ".join(f"{name}={count}" for name, count in sorted(levels.items())),
    )

    cities: dict[str, int] = {}
    for job in jobs:
        cities[job.city or "?"] = cities.get(job.city or "?", 0) + 1
    top = ", ".join(f"{name}={count}" for name, count in sorted(cities.items(), key=lambda kv: -kv[1])[:8])
    report.add("Cities", True, top or "(none)")

    return report


def write_validation_report(path: Path, report: ValidationReport) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(report.render(), encoding="utf-8")
    return path


# --------------------------------------------------------------------------- #
# robots.txt (advisory)
# --------------------------------------------------------------------------- #
def probe_url_for(site: str, board: str) -> str:
    """The URL the scraper actually requests for a board."""
    if site == "greenhouse":
        return f"https://boards-api.greenhouse.io/v1/boards/{quote(board)}/jobs?content=true"
    if site == "lever":
        return f"https://api.lever.co/v0/postings/{quote(board)}"
    if site == "ashby":
        return f"https://api.ashbyhq.com/posting-api/job-board/{quote(board)}"
    if site == "workday":
        host, _, site_name = board.partition("/")
        tenant = host.split(".")[0]
        return f"https://{host}/wday/cxs/{tenant}/{site_name}/jobs"
    if site == "smartrecruiters":
        return f"https://api.smartrecruiters.com/v1/companies/{quote(board)}/postings?limit=100"
    if site == "workable":
        return f"https://apply.workable.com/api/v1/widget/accounts/{quote(board)}?details=true"
    if site == "recruitee":
        return f"https://{board}.recruitee.com/api/offers/"
    if site == "teamtailor":
        return f"https://{board}.teamtailor.com/jobs.json"
    if site == "breezy":
        return f"https://{board}.breezy.hr/json"
    if site == "remotive":
        return REMOTIVE_API_URL
    if site == "remoteok":
        return REMOTEOK_API_URL
    if site == "arbeitnow":
        return ARBEITNOW_API_URL
    if site == "weworkremotely":
        return WEWORKREMOTELY_RSS_URL
    if site == "himalayas":
        return HIMALAYAS_RSS_URL
    if site == "internshala":
        return INTERNSHALA_BASE + "/jobs/"
    if site == "hirist":
        return HIRIST_API_URL
    if site == "cutshort":
        return CUTSHORT_LISTING_URL.format(slug="artificial-intelligence-ai-jobs")
    if site == "jobfound":
        return JOBFOUND_FEED_URL
    if site == "jibe":
        return f"https://{board}/api/jobs?limit=20&page=1"
    if site == "binary":
        return f"https://binary.so/{quote(board)}"
    return ""


def check_all_boards(
    client: Client,
    boards: dict[str, list[str]],
    out_dir: Path,
) -> tuple[Path, list[tuple[str, str, str, str]]]:
    """Probe every registered board once and persist the result as health.

    Uses the request the adapter itself makes (POST for Workday), so a board is
    only reported dead when its endpoint really rejects it.  ``404`` disables a
    board immediately and other failures put it on the exponential backoff, so
    a bad board is not retried on every run.
    """
    targets = [
        (site, board)
        for site in sorted(boards)
        if site in BOARD_SITES
        for board in boards.get(site, [])
    ]

    def probe(site: str, board: str) -> tuple[str, str, str, str]:
        client.begin_board(site, board)
        url = probe_url_for(site, board)
        if not url:
            return site, board, "skip", "no probe URL"
        try:
            if site == "workday":
                client.post_json(
                    url,
                    {
                        "appliedFacets": {},
                        "limit": 20,
                        "offset": 0,
                        "searchText": "engineer",
                    },
                )
            elif site == "binary":
                page = client.get(url).text
                if not _json_object_after(
                    binary_flight_text(page), "initialData"
                ):
                    return site, board, "dead", "no initialData (unknown handle)"
            else:
                client.get(url)
        except Exception as exc:  # noqa: BLE001
            return site, board, "dead", str(exc)
        return site, board, "ok", ""

    results: list[tuple[str, str, str, str]] = []
    workers = max(1, min(client.cfg.workers, len(targets) or 1))
    with ThreadPoolExecutor(max_workers=workers) as pool:
        futures = [
            pool.submit(probe, site, board) for site, board in targets
        ]
        for future in as_completed(futures):
            results.append(future.result())

    for site, board, status, error in results:
        if client.store is not None and status != "skip":
            client.store.record_board_result(
                site, board, ok=status == "ok", jobs=0, error=error
            )

    path = out_dir / "board_health.csv"
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.writer(handle)
        writer.writerow(["SITE", "BOARD", "STATUS", "ERROR"])
        for row in sorted(results):
            writer.writerow(row)
    return path, results


def check_robots(client: Client, boards: dict[str, list[str]]) -> list[tuple[str, str]]:
    """Ask each host's robots.txt whether the paths we use are allowed.

    Advisory only: the finding is reported so it can be reviewed, and the
    scrape is never silently changed because of it.
    """
    findings: list[tuple[str, str]] = []
    seen: set[str] = set()
    probes: list[str] = []
    for site, board_list in boards.items():
        for board in board_list:
            url = probe_url_for(site, board)
            if url:
                probes.append(url)
    for url in probes:
        host = urlparse(url).netloc
        if host in seen:
            continue
        seen.add(host)
        robots_url = f"https://{host}/robots.txt"
        parser = robotparser.RobotFileParser()
        parser.set_url(robots_url)
        try:
            body = client.get_text(robots_url)
        except Exception as exc:  # noqa: BLE001 - advisory only
            findings.append((host, f"robots.txt unavailable ({type(exc).__name__})"))
            continue
        if not body.strip():
            findings.append((host, "robots.txt empty - no restrictions published"))
            continue
        parser.parse(body.splitlines())
        if parser.can_fetch(client.cfg.user_agent, url):
            findings.append((host, "allowed"))
        else:
            findings.append((host, "DISALLOWED for the path this scraper uses"))
    return findings


HEADER_FILL = PatternFill("solid", fgColor="1F3864")
HEADER_FONT = Font(bold=True, color="FFFFFF")


def style_sheet(sheet: Any, columns: list[str]) -> None:
    sheet.append(columns)
    for cell in sheet[1]:
        cell.fill = HEADER_FILL
        cell.font = HEADER_FONT
        cell.alignment = Alignment(vertical="center", horizontal="left")
    sheet.freeze_panes = "A2"
    if sheet.max_row > 1:
        sheet.auto_filter.ref = (
            f"A1:{get_column_letter(len(columns))}{sheet.max_row}"
        )
    for index, name in enumerate(columns, start=1):
        letter = get_column_letter(index)
        if name in URL_COLUMNS:
            width = 46
        elif name in {"DESCRIPTION", "LOCATION (RAW)", "JOB TITLES", "EVIDENCE / NOTES"}:
            width = 52
        elif name in {"JOB POSITION", "COMPANY"}:
            width = 34
        else:
            width = 22
        sheet.column_dimensions[letter].width = width
    for row in sheet.iter_rows(min_row=2):
        for cell in row:
            cell.alignment = Alignment(vertical="top", wrap_text=True)


def add_hyperlinks(sheet: Any, columns: list[str]) -> None:
    """Make the URL columns clickable in Excel.

    Called after the rows are appended so the cell count is known.
    """
    for index, name in enumerate(columns, start=1):
        if name not in URL_COLUMNS:
            continue
        for row in range(2, sheet.max_row + 1):
            cell = sheet.cell(row=row, column=index)
            value = cell.value
            if isinstance(value, str) and value.startswith("http"):
                cell.hyperlink = value
                cell.style = "Hyperlink"


def write_workbook(
    path: Path,
    per_site: dict[str, list[Job]],
    all_jobs: list[Job],
    run_info: list[tuple[str, str]],
    summary: list[tuple[str, ...]],
    new_jobs: list[Job] | None = None,
    contact_rows: list[dict[str, Any]] | None = None,
) -> Path:
    workbook = Workbook()

    info_sheet = workbook.active
    info_sheet.title = "Run Info"
    info_sheet.append(["KEY", "VALUE"])
    for cell in info_sheet[1]:
        cell.fill = HEADER_FILL
        cell.font = HEADER_FONT
    for key, value in run_info:
        info_sheet.append([key, value])
    info_sheet.column_dimensions["A"].width = 30
    info_sheet.column_dimensions["B"].width = 110
    for row in info_sheet.iter_rows(min_row=2):
        row[1].alignment = Alignment(vertical="top", wrap_text=True)

    summary_sheet = workbook.create_sheet("Summary")
    summary_sheet.append(["SITE", "JOBS KEPT", "CSV FILE"])
    for cell in summary_sheet[1]:
        cell.fill = HEADER_FILL
        cell.font = HEADER_FONT
    for site, count, csv_name in summary:
        summary_sheet.append([site, count, csv_name])
    summary_sheet.column_dimensions["A"].width = 18
    summary_sheet.column_dimensions["B"].width = 14
    summary_sheet.column_dimensions["C"].width = 24

    for site, jobs in per_site.items():
        sheet = workbook.create_sheet(site[:31])
        style_sheet(sheet, CSV_COLUMNS)
        for job in jobs:
            row = job.as_row()
            sheet.append([row[column] for column in CSV_COLUMNS])
        add_hyperlinks(sheet, CSV_COLUMNS)
        # The filter range has to be set once the rows exist.
        if sheet.max_row > 1:
            sheet.auto_filter.ref = (
                f"A1:{get_column_letter(len(CSV_COLUMNS))}{sheet.max_row}"
            )

    all_sheet = workbook.create_sheet("All Jobs")
    style_sheet(all_sheet, CSV_COLUMNS)
    for job in all_jobs:
        row = job.as_row()
        all_sheet.append([row[column] for column in CSV_COLUMNS])
    add_hyperlinks(all_sheet, CSV_COLUMNS)
    if all_sheet.max_row > 1:
        all_sheet.auto_filter.ref = (
            f"A1:{get_column_letter(len(CSV_COLUMNS))}{all_sheet.max_row}"
        )

    if new_jobs is not None:
        new_sheet = workbook.create_sheet("New This Run")
        style_sheet(new_sheet, CSV_COLUMNS)
        for job in new_jobs:
            row = job.as_row()
            new_sheet.append([row[column] for column in CSV_COLUMNS])
        add_hyperlinks(new_sheet, CSV_COLUMNS)
        if new_sheet.max_row > 1:
            new_sheet.auto_filter.ref = (
                f"A1:{get_column_letter(len(CSV_COLUMNS))}{new_sheet.max_row}"
            )

    if contact_rows is not None:
        contact_sheet = workbook.create_sheet(COMPANY_CONTACT_SHEET)
        style_sheet(contact_sheet, COMPANY_CONTACT_COLUMNS)
        for row in contact_rows:
            contact_sheet.append([
                row.get(column, "") for column in COMPANY_CONTACT_COLUMNS
            ])
        add_hyperlinks(contact_sheet, COMPANY_CONTACT_COLUMNS)
        if contact_sheet.max_row > 1:
            contact_sheet.auto_filter.ref = (
                f"A1:{get_column_letter(len(COMPANY_CONTACT_COLUMNS))}"
                f"{contact_sheet.max_row}"
            )

    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        workbook.save(path)
        return path
    except PermissionError:
        stamp = now_utc().strftime("%Y%m%d-%H%M%S")
        fallback = path.with_name(f"{path.stem}-{stamp}{path.suffix}")
        workbook.save(fallback)
        print(
            f"    ! {path.name} is open in another program (Excel?) - "
            f"wrote {fallback.name} instead"
        )
        return fallback


# --------------------------------------------------------------------------- #
# Timing: run history, robust statistics, ETA
# --------------------------------------------------------------------------- #
def format_duration(seconds: float) -> str:
    """Human readable duration, e.g. '2m 14s'."""
    seconds = max(0, int(round(seconds)))
    if seconds < 60:
        return f"{seconds}s"
    minutes, secs = divmod(seconds, 60)
    if minutes < 60:
        return f"{minutes}m {secs:02d}s"
    hours, minutes = divmod(minutes, 60)
    return f"{hours}h {minutes:02d}m"


def percentile(sorted_values: list[float], fraction: float) -> float:
    if not sorted_values:
        return 0.0
    if len(sorted_values) == 1:
        return sorted_values[0]
    position = (len(sorted_values) - 1) * fraction
    lower = math.floor(position)
    upper = math.ceil(position)
    if lower == upper:
        return sorted_values[int(position)]
    weight = position - lower
    return sorted_values[lower] + (sorted_values[upper] - sorted_values[lower]) * weight


def robust_average(values: list[float]) -> tuple[float, int, int]:
    """Average that ignores outliers.

    Returns (average, samples_used, outliers_removed).  Outliers are anything
    outside the 1.5 x IQR fence, which keeps a single stalled or interrupted
    run from skewing the estimate.  With fewer than four samples there is not
    enough spread to detect outliers, so everything is used.
    """
    numbers = [float(value) for value in values if value is not None]
    if not numbers:
        return 0.0, 0, 0
    if len(numbers) < 4:
        return sum(numbers) / len(numbers), len(numbers), 0
    ordered = sorted(numbers)
    q1 = percentile(ordered, 0.25)
    q3 = percentile(ordered, 0.75)
    iqr = q3 - q1
    low, high = q1 - 1.5 * iqr, q3 + 1.5 * iqr
    kept = [number for number in numbers if low <= number <= high]
    removed = len(numbers) - len(kept)
    if not kept:
        return sum(numbers) / len(numbers), len(numbers), 0
    return sum(kept) / len(kept), len(kept), removed


class RunHistory:
    """Keeps the duration of previous runs so the next run can estimate its own."""

    def __init__(self, path: Path, max_entries: int = 60) -> None:
        self.path = path
        self.max_entries = max_entries
        self.entries: list[dict[str, Any]] = []
        self._load()

    def _load(self) -> None:
        if not self.path.is_file():
            return
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return
        if isinstance(data, dict):
            entries = data.get("runs")
            if isinstance(entries, list):
                self.entries = [entry for entry in entries if isinstance(entry, dict)]

    def record(self, entry: dict[str, Any]) -> None:
        self.entries.append(entry)
        self.entries = self.entries[-self.max_entries:]
        self.path.parent.mkdir(parents=True, exist_ok=True)
        payload = {"updated_at": iso_utc(now_utc()), "runs": self.entries}
        self.path.write_text(json.dumps(payload, indent=1), encoding="utf-8")

    @property
    def runs(self) -> list[dict[str, Any]]:
        return self.entries


class RunEstimator:
    """Estimates how long the run will take and how much is left.

    The estimate is seeded from previous runs - the average of the previous
    durations with outliers removed - and then refined live from the rate
    actually observed during this run.

    A short test run and a full run are not comparable, so runs whose board
    count is far from this run's are only used for the per-board rate, not for
    the raw duration average.
    """

    def __init__(self, runs: list[dict[str, Any]], total_units: int) -> None:
        self.total_units = max(1, total_units)
        self.units_done = 0
        self.started = time.monotonic()
        self.elapsed = 0.0

        durations = [
            float(run["duration_seconds"])
            for run in runs
            if run.get("duration_seconds")
        ]
        self.previous_run_count = len(durations)

        tolerance = max(1.0, self.total_units * 0.5)
        comparable = [
            float(run["duration_seconds"])
            for run in runs
            if run.get("duration_seconds")
            and run.get("board_count")
            and abs(float(run["board_count"]) - self.total_units) <= tolerance
        ]
        if len(comparable) >= 2:
            source = comparable
            self.scope = "comparable runs"
        else:
            source = durations
            self.scope = "all runs"
        self.avg_run_seconds, self.samples_used, self.outliers_removed = robust_average(source)

        rates = [
            float(run["duration_seconds"]) / float(run["board_count"])
            for run in runs
            if run.get("duration_seconds") and run.get("board_count")
        ]
        self.rate, self.rate_samples, self.rate_outliers = robust_average(rates)
        if self.rate_samples:
            overheads = [
                max(
                    0.0,
                    float(run["duration_seconds"]) - self.rate * float(run["board_count"]),
                )
                for run in runs
                if run.get("duration_seconds") and run.get("board_count")
            ]
            self.overhead, _, _ = robust_average(overheads)
        else:
            self.overhead = 0.0

        self.historical_total = self.rate * self.total_units + self.overhead

    def advance(self, units: int = 1) -> None:
        self.units_done += units
        self.elapsed = time.monotonic() - self.started

    def observed_total(self) -> float | None:
        if self.units_done < 2 or self.elapsed <= 0:
            return None
        return (self.elapsed / self.units_done) * self.total_units

    def expected_total(self) -> float:
        observed = self.observed_total()
        if self.samples_used == 0:
            return observed or 0.0
        if observed is None:
            return self.historical_total
        # Blend the live observation with the historical prior.
        return 0.6 * observed + 0.4 * self.historical_total

    def remaining(self) -> float:
        return max(0.0, self.expected_total() - self.elapsed)


class EstimateColumn(ProgressColumn):
    """Rich column showing the estimated time remaining."""

    def __init__(self, estimator: RunEstimator) -> None:
        super().__init__()
        self.estimator = estimator

    def render(self, task: Any) -> Any:
        from rich.text import Text

        remaining = self.estimator.remaining()
        if self.estimator.samples_used == 0 and self.estimator.observed_total() is None:
            return Text("-", style="dim")
        return Text(f"~{format_duration(remaining)} left", style="cyan")


# --------------------------------------------------------------------------- #
# Main
# --------------------------------------------------------------------------- #
def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Scrape AI job listings into per-site CSVs and a combined Excel workbook.",
    )
    parser.add_argument("--out", help="Output directory (default: out)")
    parser.add_argument("--boards-file", help="Board cache file (default: boards.csv)")
    parser.add_argument("--env-file", default=".env", help="Env file to read (default: .env)")
    parser.add_argument("--titles", help="Comma separated job title keywords")
    parser.add_argument("--locations", help="Comma separated location keywords")
    parser.add_argument(
        "--sites",
        help="Comma separated sites: greenhouse,lever,ashby,workday,"
        "smartrecruiters,workable,recruitee,teamtailor,breezy,jibe,"
        "jobfound,remotive,remoteok,arbeitnow,weworkremotely,himalayas,"
        "internshala,hirist,cutshort",
    )
    parser.add_argument(
        "--no-discovery", action="store_true",
        help="Deprecated no-op - search discovery has been removed",
    )
    parser.add_argument(
        "--no-india-only",
        action="store_true",
        help="Keep non-India remote rows (default is India-only output)",
    )
    parser.add_argument(
        "--us-visa-friendly",
        action="store_true",
        help="Also keep US roles whose text signals visa sponsorship/OPT/CPT (use with default India-only mode)",
    )
    parser.add_argument("--max-boards", type=int, help="Max boards per site")
    parser.add_argument("--delay", type=float, help="Seconds between HTTP requests")
    parser.add_argument(
        "--workers", type=int, help="Boards/requests to fetch concurrently (default 16)"
    )
    parser.add_argument(
        "--no-raw-cache",
        action="store_true",
        help="Re-fetch every board instead of replaying the cached responses",
    )
    parser.add_argument(
        "--no-state-db",
        action="store_true",
        help="Do not diff against previous runs (no NEW flag, no new_jobs CSV)",
    )
    parser.add_argument(
        "--keep-reposts",
        action="store_true",
        help="Keep roles a company relists under a new job id (default: hide them)",
    )
    parser.add_argument(
        "--no-robots-check",
        action="store_true",
        help="Skip the advisory robots.txt check",
    )
    parser.add_argument("--quick", action="store_true", help="Fast smoke test")
    parser.add_argument(
        "--discover",
        action="store_true",
        help=(
            "Probe the companies in data/companies.txt on Greenhouse, Lever, "
            "Ashby, Workable and SmartRecruiters, save live boards to boards.csv, "
            "then scrape as usual (run once, then normal runs reuse them)"
        ),
    )
    parser.add_argument(
        "--no-auto-discover",
        action="store_true",
        help=(
            "Do not harvest companies/board candidates from stored data or "
            "probe new candidates this run"
        ),
    )
    parser.add_argument(
        "--discover-probes",
        type=int,
        help="Max new board candidates to probe this run (default 20)",
    )
    parser.add_argument(
        "--harvest-contact-evidence",
        action="store_true",
        help=(
            "Mine contact names, emails and public LinkedIn URLs from stored job "
            "descriptions offline, then exit"
        ),
    )
    parser.add_argument(
        "--contacts-template",
        nargs="?",
        const="out/results/company_contacts_template.csv",
        help=(
            "Write a manual contact-research template (3 persona slots per company, "
            "pre-filled with any stored evidence) and exit. Optionally pass a path."
        ),
    )
    parser.add_argument(
        "--import-contacts",
        help="Import a filled contacts CSV into state.db and export company_contacts.csv",
    )
    parser.add_argument(
        "--export-contacts",
        nargs="?",
        const="out/results/company_contacts.csv",
        help="Export selected company contacts from state.db and exit. Optionally pass a path.",
    )
    parser.add_argument(
        "--max-contact-companies",
        type=int,
        default=100,
        help="Max companies to include in contact template/export selection (default 100)",
    )
    parser.add_argument(
        "--check-boards",
        action="store_true",
        help=(
            "Probe every cached board once, update board health in state.db, "
            "write out/results/board_health.csv, then exit"
        ),
    )
    return parser


def enable_utf8_output() -> None:
    """Windows consoles default to cp1252, which cannot encode the progress
    bar characters.  Switch the streams to UTF-8 so rich can render."""
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is None:
            continue
        try:
            reconfigure(encoding="utf-8", errors="replace")
        except (ValueError, OSError):
            pass


def main(argv: list[str] | None = None) -> int:
    enable_utf8_output()
    args = build_parser().parse_args(argv)
    cfg = Config.from_env(args)
    console = Console()

    started = now_utc()
    history = RunHistory(cfg.run_history_file)

    matrix_titles = cfg.matrix.titles if cfg.matrix else cfg.titles
    matrix_locations = cfg.matrix.locations if cfg.matrix else cfg.locations
    enabled_map = (
        cfg.matrix.cells
        if cfg.matrix
        else {title: list(matrix_locations) for title in matrix_titles}
    )

    title_width = max([len(title) for title in matrix_titles] + [5])
    loc_width = max([len(loc) for loc in matrix_locations] + [5])
    grid_width = title_width + 2 + len(matrix_locations) * (loc_width + 2)
    if grid_width <= max(console.width - 12, 40):
        lines = [
            "TITLE".ljust(title_width) + "  " + "  ".join(
                loc.ljust(loc_width) for loc in matrix_locations
            ),
            "-" * title_width + "  " + "  ".join(
                "-" * loc_width for _ in matrix_locations
            ),
        ]
        for title in matrix_titles:
            enabled = set(enabled_map.get(title, []))
            cells = "  ".join(
                ("1" if loc in enabled else "0").ljust(loc_width)
                for loc in matrix_locations
            )
            lines.append(title.ljust(title_width) + "  " + cells)
    else:
        lines = []
        for loc in matrix_locations:
            hits = [t for t in matrix_titles if loc in set(enabled_map.get(t, []))]
            lines.append(
                f"{loc.ljust(title_width)} : {', '.join(hits) if hits else '(none)'}"
            )

    console.print(
        Panel(
            f"[bold]Job Board Scraper[/bold] v{VERSION}\n"
            f"Titles    : {', '.join(cfg.titles)}\n"
            f"Locations : {', '.join(cfg.locations)}\n"
            f"Matrix    : {cfg.search_terms_file.resolve()}"
            f"{'' if cfg.matrix else ' (created - edit it to change the search)'}\n"
            f"Started   : {iso_utc(started)} UTC  |  {iso_local(started)}\n"
            f"Output    : {cfg.out_dir.resolve()}",
            box=box.ROUNDED,
            border_style="cyan",
        )
    )
    console.print(
        Panel(
            "\n".join(lines),
            title="Search term matrix",
            subtitle="edit the CSV to change the search",
            box=box.ROUNDED,
            border_style="cyan",
        )
    )
    console.print()

    client = Client(cfg)
    run_id = 0

    # --- Option A: manual contact workflow (no network) -------------------- #
    contact_cmd = any([
        getattr(args, "harvest_contact_evidence", False),
        getattr(args, "contacts_template", None),
        getattr(args, "import_contacts", None),
        getattr(args, "export_contacts", None),
    ])
    if contact_cmd:
        if client.store is None:
            console.print("[red]Contact commands require the state DB (remove --no-state-db).[/red]")
            return 2
        max_companies = max(1, int(getattr(args, "max_contact_companies", 100) or 100))
        if getattr(args, "harvest_contact_evidence", False):
            stats = harvest_contact_evidence(client.store, cfg)
            console.print(
                f"    Contact evidence: {stats['records']} clue(s) from stored jobs "
                f"({stats['names']} names, {stats['emails']} emails, "
                f"{stats['linkedin']} LinkedIn URLs)"
            )
        if getattr(args, "contacts_template", None):
            companies = contact_target_companies(
                client.store, limit=max_companies, min_openings=0
            )
            evidence = client.store.contact_evidence(limit=10000)
            rows = build_contact_template_rows(
                companies,
                evidence,
                role_hint=", ".join(list(matrix_titles)[:3]),
            )
            out_path = Path(args.contacts_template)
            write_contact_template(out_path, rows)
            console.print(
                f"    Contacts template: {out_path} "
                f"({len(companies)} companies, {len(rows)} persona slots)"
            )
        if getattr(args, "import_contacts", None):
            import_path = Path(args.import_contacts)
            rows = read_contact_rows(import_path)
            stats = import_contact_rows(client.store, rows)
            export_path = cfg.out_dir / "company_contacts.csv"
            exported = select_top_contacts(
                merged_contact_rows(client.store), per_company=3
            )
            write_company_contacts_csv(export_path, exported)
            console.print(
                f"    Imported contacts: {stats['imported']} row(s), "
                f"{stats['skipped']} skipped, {stats['companies']} companies"
            )
            console.print(f"    Contacts export: {export_path} ({len(exported)} row(s))")
        if getattr(args, "export_contacts", None):
            export_path = Path(args.export_contacts)
            exported = select_top_contacts(
                merged_contact_rows(client.store), per_company=3
            )
            write_company_contacts_csv(export_path, exported)
            console.print(f"    Contacts export: {export_path} ({len(exported)} row(s))")
        return 0

    if client.store is not None:
        run_id = client.store.begin_run(
            iso_utc(started),
            notes=(
                f"auto_discover={int(cfg.auto_discover)}, "
                f"discovery_probe_limit={cfg.discovery_probe_limit}, "
                f"max_boards_per_site={cfg.max_boards_per_site}"
            ),
        )

    # 1. Board list ----------------------------------------------------------
    # Boards come from the curated seed packs and the on-disk cache.  No
    # web-search discovery step is needed.
    notes: list[str] = []
    console.rule("[1/4] Loading cached board list")

    # Load / merge the board cache ------------------------------------------
    boards = load_boards_file(cfg.boards_file, cfg)
    for site in cfg.sites:
        boards.setdefault(site, [])
        # Seed boards first, then the accumulated cache fills the remaining
        # budget.
        boards[site] = list(dict.fromkeys(boards[site]))
    if getattr(args, "discover", False):
        console.rule("[1/4] Discovering boards from companies.txt")
        company_names = load_company_names(cfg.data_dir / "companies.txt")
        if client.store is not None:
            for name in company_names:
                client.store.upsert_company(
                    name, source="company_seed", discovery_source="discover",
                    confidence=0.8,
                )
        discovered = discover_boards(
            client, cfg, boards, company_names, limit=cfg.discovery_probe_limit
        )
        added = 0
        for site, found_boards in discovered.items():
            bucket = boards.setdefault(site, [])
            for found_board in found_boards:
                if client.store is not None:
                    client.store.upsert_board_candidate(
                        site, found_board, source="discover", confidence=0.9,
                        status="active",
                    )
                    client.store.record_candidate_probe(
                        site, found_board, True, jobs=1
                    )
                    client.store.upsert_board(
                        site, found_board, source="discover", reenable=True
                    )
                if found_board not in bucket:
                    bucket.append(found_board)
                    added += 1
        console.print(
            f"    Checked {len(company_names)} companies, "
            f"found {added} new live board(s): "
            + (", ".join(
                f"{s} +{len(b)}" for s, b in sorted(discovered.items())
            ) or "none")
        )
    if cfg.persist_boards:
        save_boards_file(cfg.boards_file, boards)
        console.print(
            f"    Board cache: {cfg.boards_file} "
            f"({sum(len(v) for v in boards.values())} boards)"
        )

    # Keep the health registry in sync with what the files say.  reenable=False
    # is deliberate: a board that health disabled must stay disabled even though
    # the seed packs and boards.csv mention it again on every run.
    if client.store is not None:
        client.store.upsert_boards(
            {s: bs for s, bs in boards.items() if s in BOARD_SITES},
            source="seed",
            reenable=False,
        )

    if getattr(args, "check_boards", False):
        console.rule("[1/1] Checking every cached board")
        report_path, probe_results = check_all_boards(client, boards, cfg.out_dir)
        counts: dict[str, int] = {}
        dead_by_site: dict[str, list[str]] = {}
        for site, board, status, _error in probe_results:
            counts[status] = counts.get(status, 0) + 1
            if status == "dead":
                dead_by_site.setdefault(site, []).append(board)
        console.print(
            f"    Probed {len(probe_results)} board(s): "
            f"[green]{counts.get('ok', 0)} ok[/green], "
            f"[red]{counts.get('dead', 0)} dead[/red], "
            f"{counts.get('skip', 0)} skipped"
        )
        for site in sorted(dead_by_site):
            console.print(
                f"    [red]{site}[/red]: {', '.join(sorted(dead_by_site[site]))}"
            )
        if client.store is not None:
            remaining = []
            for site in cfg.sites:
                if site in BOARD_SITES:
                    remaining.extend(client.store.boards_for(site))
            console.print(
                f"    Healthy boards left in state.db: {len(remaining)} "
                f"(dead boards are not retried)"
            )
        console.print(f"    Report: {report_path}")
        return 0

    # Self-evolving step: mine data we already have for companies and boards,
    # then probe a small capped batch.  Candidates never enter the scrape list
    # until a probe shows the board actually returns jobs.
    discovery_stats = {"companies": 0, "candidates": 0}
    promoted_candidates = dead_candidates = 0
    if cfg.auto_discover and client.store is not None:
        discovery_stats = harvest_stored_data_into_registry(client, cfg)
        promoted_candidates, dead_candidates = probe_candidate_boards(
            client, cfg, boards
        )
        console.print(
            f"    [dim]Registry: +{discovery_stats['companies']} company(ies), "
            f"+{discovery_stats['candidates']} board candidate(s); "
            f"probed {promoted_candidates + dead_candidates}, "
            f"promoted {promoted_candidates}[/dim]"
        )

    # If a board has been scanned in the past 3 runs, skip it for at least the
    # next 2 runs (cool-down). We look back through run history.
    def _should_skip_board(site: str, board: str, hist: RunHistory) -> bool:
        if site in FEED_SOURCES:
            # Query/feed sources have no board identity to cool down, and their
            # content is fresh every run.
            return False
        # Look at most recent runs first
        runs = list(reversed(hist.entries))
        seen_count = 0
        runs_checked = 0
        for run in runs:
            boards_scanned = run.get("boards_scanned") or {}
            if isinstance(boards_scanned, dict):
                scanned_list = boards_scanned.get(site) or []
            else:
                scanned_list = []
            if board in scanned_list:
                seen_count += 1
            runs_checked += 1
            if runs_checked >= 5:  # look back enough to be safe
                break
        # If it appeared in all of the last 3 runs we looked at consecutively
        # starting from most recent? Or simply appeared >=3 times in recent runs
        # and we need to enforce cooldown of >=2 runs - skip if seen in past 3 runs
        return False

    scrape_lists: dict[str, list[str]] = {}
    health_skipped = 0
    budget_totals = {"proven": 0, "exploration": 0, "recovery": 0, "skipped": 0}
    for site in cfg.sites:
        candidates = list(boards.get(site, []))
        if client.store is not None and site in BOARD_SITES:
            # The budget selects healthy, cooldown and exploration boards; only
            # disabled boards are removed here so a backing-off board can still
            # use its small recovery slot.
            meta = client.store.board_meta(site)
            enabled_boards = []
            for board in candidates:
                row = meta.get(board, {})
                if int(row.get("enabled", 1) or 0):
                    enabled_boards.append(board)
                else:
                    health_skipped += 1
            pending = client.store.pending_candidates(
                site, limit=cfg.max_boards_per_site
            )
            candidates, used = client.store.select_boards_for_run(
                site,
                enabled_boards,
                cfg.max_boards_per_site,
                exploration_boards=pending,
                exploration_ratio=cfg.exploration_ratio,
                recovery_ratio=cfg.recovery_ratio,
            )
            for key in budget_totals:
                budget_totals[key] += int(used.get(key, 0))
        else:
            candidates = candidates[: cfg.max_boards_per_site]
        filtered = []
        for board in candidates:
            if _should_skip_board(site, board, history):
                continue
            filtered.append(board)
        scrape_lists[site] = filtered
    if health_skipped:
        console.print(
            f"    [dim]Skipped {health_skipped} disabled board(s)[/dim]"
        )
    if client.store is not None:
        console.print(
            "    [dim]Board budget: "
            f"{budget_totals['proven']} proven, "
            f"{budget_totals['exploration']} exploration, "
            f"{budget_totals['recovery']} recovery[/dim]"
        )

    # 3. Scrape --------------------------------------------------------------
    fetchers = {
        "greenhouse": lambda board: fetch_greenhouse(client, board),
        "lever": lambda board: fetch_lever(client, board),
        "ashby": lambda board: fetch_ashby(client, board),
        "workday": lambda board: fetch_workday(client, board, cfg),
        "smartrecruiters": lambda board: fetch_smartrecruiters(client, board, cfg),
        "workable": lambda board: fetch_workable(client, board),
        "recruitee": lambda board: fetch_recruitee(client, board),
        "teamtailor": lambda board: fetch_teamtailor(client, board),
        "breezy": lambda board: fetch_breezy(client, board),
        "jibe": lambda board: fetch_jibe(client, board, cfg),
        "binary": lambda board: fetch_binary(client, board, cfg),
        "jobfound": lambda board: fetch_jobfound(client, board),
        "remotive": lambda board: fetch_remotive(client, board),
        "remoteok": lambda board: fetch_remoteok(client, board),
        "arbeitnow": lambda board: fetch_arbeitnow(client, board),
        "weworkremotely": lambda board: fetch_weworkremotely(client, board),
        "himalayas": lambda board: fetch_himalayas(client, board),
        "internshala": lambda board: fetch_internshala(client, board, cfg),
        "hirist": lambda board: fetch_hirist(client, board, cfg),
        "cutshort": lambda board: fetch_cutshort(client, board, cfg),
    }
    total_units = sum(
        len(scrape_lists.get(site, []))
        for site in cfg.sites
    )

    estimator = RunEstimator(history.runs, total_units)
    if estimator.samples_used:
        console.print(
            f"    [dim]Timing estimate from {estimator.previous_run_count} previous run(s): "
            f"average {format_duration(estimator.avg_run_seconds)} over {estimator.scope} "
            f"({estimator.samples_used} inlier(s), {estimator.outliers_removed} outlier(s) "
            f"removed, {estimator.rate:.1f}s/board) "
            f"-> {format_duration(estimator.historical_total)} expected for "
            f"{total_units} board(s)[/dim]"
        )
    else:
        console.print("    [dim]No previous run timings yet - this run builds the baseline[/dim]")

    console.rule("[2/4] Scraping boards")
    fetched_by_site: dict[str, list[Job]] = {}
    board_count = 0
    with Progress(
        SpinnerColumn(),
        TextColumn("[bold blue]{task.description}"),
        BarColumn(bar_width=30),
        MofNCompleteColumn(),
        TimeElapsedColumn(),
        EstimateColumn(estimator),
        console=console,
        transient=False,
    ) as progress:
        task = progress.add_task("Scraping boards", total=total_units)
        board_tasks = [
            (site, board)
            for site in cfg.sites
            for board in scrape_lists.get(site, [])
        ]
        collected_by_site: dict[str, list[Job]] = {
            site: [] for site in cfg.sites
        }
        # Jobs returned per (site, board).  Only boards that actually yielded a
        # row are allowed to close missing jobs in the state store, so a
        # transient failure never looks like "every job was removed".
        board_yield: dict[tuple[str, str], int] = {}
        source_stats: dict[tuple[str, str, str], dict[str, Any]] = {}
        board_started: dict[tuple[str, str], float] = {}

        def add_source_stat(
            site: str, board: str, query: str = "", **values: Any
        ) -> None:
            row = source_stats.setdefault(
                (site, board, query),
                {"site": site, "board": board, "query": query},
            )
            for key, value in values.items():
                if isinstance(value, (int, float)) and not isinstance(value, bool):
                    row[key] = float(row.get(key, 0)) + float(value)
                else:
                    row[key] = value

        if board_tasks:
            def run_board(site: str, board: str) -> list[Job]:
                # Tag the worker thread so Client can attribute HTTP results to
                # this board even though the fetcher swallows its exceptions.
                board_started[(site, board)] = time.monotonic()
                client.begin_board(site, board)
                return fetchers[site](board)

            with ThreadPoolExecutor(
                max_workers=max(1, min(cfg.workers, len(board_tasks)))
            ) as pool:
                future_to_board = {
                    pool.submit(run_board, site, board): (site, board)
                    for site, board in board_tasks
                }
                for future in as_completed(future_to_board):
                    site, board = future_to_board[future]
                    jobs: list[Job] = []
                    raised = False
                    try:
                        jobs = future.result()
                        collected_by_site[site].extend(jobs)
                    except Exception as exc:  # noqa: BLE001
                        raised = True
                        progress.console.print(
                            f"    [red]{site}[/red] {board}: {exc}", markup=True
                        )
                    failed, error = client.board_outcome(site, board)
                    if raised and not failed:
                        failed, error = True, error or "unhandled fetch error"
                    duration = max(
                        0.0, time.monotonic() - board_started.get(
                            (site, board), time.monotonic()
                        )
                    )
                    detail_failures = (
                        client.detail_failure_count(site, board)
                        if hasattr(client, "detail_failure_count") else 0
                    )
                    add_source_stat(
                        site, board,
                        scraped=len(jobs),
                        requests=client.board_request_counts(site, board),
                        duration=duration,
                        detail_failures=detail_failures,
                        error=error if failed else "",
                    )
                    if client.store is not None and site in BOARD_SITES:
                        client.store.record_board_result(
                            site, board,
                            ok=not failed,
                            jobs=len(jobs),
                            error=error,
                            duration=duration,
                        )
                    board_yield[(site, board)] = len(jobs)
                    progress.console.print(f"    [dim]{site:11}[/dim] {board}")
                    board_count += 1
                    estimator.advance()
                    progress.advance(task)
        fetched_by_site.update(collected_by_site)



    per_site: dict[str, list[Job]] = {}
    stats_by_site: dict[str, dict[str, int]] = {}
    for site, fetched in fetched_by_site.items():
        kept, stats = enrich_and_filter(fetched, cfg)
        per_site[site] = kept
        stats_by_site[site] = stats

    # Attribute kept rows back to their board so the growth loop can tell a
    # high-volume zero-yield board from a small board that actually produces.
    raw_by_board: dict[tuple[str, str], list[Job]] = {}
    for site, fetched in fetched_by_site.items():
        for job in fetched:
            raw_by_board.setdefault(
                (site, job.board or site), []
            ).append(job)
    kept_by_board: dict[tuple[str, str], list[Job]] = {}
    for site, kept in per_site.items():
        for job in kept:
            kept_by_board.setdefault(
                (site, job.board or site), []
            ).append(job)
    for (site, board), jobs in kept_by_board.items():
        companies = {company_key(job.company) for job in jobs if company_key(job.company)}
        apply_links = sum(
            1 for job in jobs if (job.apply_url or "").strip() or (job.form_url or "").strip()
        )
        add_source_stat(
            site, board,
            kept=len(jobs),
            unique_companies=len(companies),
            apply_links=apply_links,
        )
        queries: dict[str, int] = {}
        for job in jobs:
            if job.matched_title:
                queries[job.matched_title] = queries.get(job.matched_title, 0) + 1
        for query, count in queries.items():
            add_source_stat(site, board, query, kept=count)

    # Everything India / remote-India that the strict filters threw away, kept
    # as a browsable CSV so a rejected role can still be reconsidered.
    wide_rows = build_india_remote_dump(fetched_by_site, cfg)
    wide_reposts_hidden: list[Job] = []
    if cfg.suppress_reposts and client.store is not None:
        wide_rows, wide_reposts_hidden = drop_republished(wide_rows, client.store)
    score_and_sort(wide_rows)

    # 4. Write ---------------------------------------------------------------
    console.rule("[3/4] Writing output files")
    cfg.out_dir.mkdir(parents=True, exist_ok=True)
    all_jobs: list[Job] = []
    for site in sorted(per_site):
        all_jobs.extend(per_site[site])
    all_jobs = score_and_sort(all_jobs)
    all_jobs = dedupe(all_jobs)
    reposts_hidden: list[Job] = []
    if cfg.suppress_reposts and client.store is not None:
        all_jobs, reposts_hidden = drop_republished(all_jobs, client.store)
    all_jobs = best_per_company(all_jobs)
    score_and_sort(all_jobs)

    # Rebuild the per-site buckets from the filtered list so the site CSVs, the
    # workbook and the apply lists all agree on what survived.
    per_site = {site: [] for site in per_site}
    for job in all_jobs:
        per_site.setdefault(job.site, []).append(job)

    summary: list[tuple[str, ...]] = []
    for site in sorted(per_site):
        jobs = score_and_sort(per_site[site])
        csv_path = cfg.out_dir / f"{site}.csv"
        write_csv(csv_path, jobs)
        per_site[site] = jobs
        summary.append((site, len(jobs), csv_path.name))

    # --- Tier 3.1: persistent seen-jobs state + delta ---------------------- #
    # Harvest employer ATS links out of the rows we just scraped, so the next
    # run can scrape those boards directly (free coverage, no search credits).
    fetched_rows = [
        job for site_jobs in fetched_by_site.values() for job in site_jobs
    ]
    registry_stats = harvest_jobs_into_registry(
        fetched_rows, cfg, client.store, source="fetched"
    )
    harvested = harvest_boards_from_jobs(fetched_rows, cfg, client.store)
    for site, boards_found in harvested.items():
        bucket = boards.setdefault(site, [])
        for board in boards_found:
            if board not in bucket:
                bucket.append(board)
    if harvested and cfg.persist_boards:
        save_boards_file(cfg.boards_file, boards)

    sync_result = JobSyncResult()
    new_jobs: list[Job] = []
    state_db_enabled = client.store is not None
    if state_db_enabled:
        scope = [
            (site, board)
            for (site, board), count in board_yield.items()
            if count > 0
        ]
        entries = [job.state_entry() for job in all_jobs]
        try:
            sync_result = client.store.sync_jobs(
                entries, scope, seen_at=iso_utc(started)
            )
            # Remember the first posting behind every company+title pair so a
            # relist under a fresh job id is recognised next run.  Hidden
            # relists are logged too so repost_count reflects the churn.
            client.store.record_content(entries, seen_at=iso_utc(started))
            if reposts_hidden:
                client.store.record_content(
                    [job.state_entry() for job in reposts_hidden],
                    seen_at=iso_utc(started),
                )
        except Exception as exc:  # noqa: BLE001 - never lose the scrape over state
            print(f"    ! state store update failed: {exc}")
        new_fingerprints = set(sync_result.new)
        for job in all_jobs:
            job.is_new = job.fingerprint in new_fingerprints
        new_jobs = [job for job in all_jobs if job.is_new]

        # Refresh the company registry with this run's raw sightings and kept
        # roles.  Opening counts come from the freshly synced jobs table.
        observations: dict[tuple[str, str, str], dict[str, Any]] = {}
        for (site, board), jobs in raw_by_board.items():
            for job in jobs:
                key = company_key(job.company)
                if not key:
                    continue
                record = observations.setdefault(
                    (key, site, board),
                    {"company": job.company, "site": site, "board": board,
                     "source": "fetched", "seen": 0, "kept": 0},
                )
                record["seen"] += 1
        for (site, board), jobs in kept_by_board.items():
            for job in jobs:
                key = company_key(job.company)
                if not key:
                    continue
                record = observations.setdefault(
                    (key, site, board),
                    {"company": job.company, "site": site, "board": board,
                     "source": "fetched", "seen": 0, "kept": 0},
                )
                record["kept"] += 1
        try:
            client.store.update_company_observations(
                observations.values(), seen_at=iso_utc(started)
            )
        except Exception as exc:  # noqa: BLE001 - state must never lose the scrape
            print(f"    ! company registry update failed: {exc}")

    # Build the same-day contact sheet from the final kept jobs.  Failures are
    # advisory: the scrape and workbook must still complete without state.
    contact_sheet_rows: list[dict[str, Any]] = []
    contact_sheet_stats = {"companies": 0, "manual": 0, "evidence": 0, "clues": 0}
    try:
        clue_stats = harvest_evidence_from_jobs(client.store, all_jobs, cfg)
        contact_sheet_rows, contact_sheet_stats = build_company_contact_sheet_rows(
            client.store, all_jobs
        )
        contact_sheet_stats["clues"] = clue_stats["records"]
    except Exception as exc:  # noqa: BLE001 - contacts are optional enhancement
        print(f"    ! contact sheet skipped: {exc}")

    # Source telemetry is written even with --no-state-db so the CSV can still
    # be inspected; the DB copy is what future budget decisions read.
    source_rows: list[dict[str, Any]] = []
    for row in source_stats.values():
        item = dict(row)
        item["run_id"] = run_id
        item["duration_seconds"] = float(item.get("duration") or 0)
        source_rows.append(item)
        if client.store is not None:
            try:
                client.store.record_source_stats(
                    run_id,
                    str(item.get("site") or ""),
                    str(item.get("board") or ""),
                    query=str(item.get("query") or ""),
                    scraped=int(item.get("scraped") or 0),
                    kept=int(item.get("kept") or 0),
                    unique_companies=int(item.get("unique_companies") or 0),
                    apply_links=int(item.get("apply_links") or 0),
                    detail_failures=int(item.get("detail_failures") or 0),
                    requests=int(item.get("requests") or 0),
                    duration=float(item.get("duration") or 0),
                    error=str(item.get("error") or ""),
                )
            except Exception as exc:  # noqa: BLE001 - telemetry is non-fatal
                print(f"    ! source telemetry update failed: {exc}")
    source_yield_path = write_source_yield_csv(
        cfg.out_dir / "source_yield.csv", source_rows
    )

    # Stamp the apply list so each run keeps its own copy instead of overwriting.
    apply_list_name = f"apply_list-{started.strftime('%Y%m%d-%H%M%S')}.csv"
    apply_list_path = write_apply_list(cfg.out_dir / apply_list_name, all_jobs)
    top10_path = write_apply_list(cfg.out_dir / "top10_today.csv", all_jobs, limit=10)
    new_jobs_path: Path | None = None
    if state_db_enabled:
        new_jobs_path = write_csv(
            cfg.out_dir / f"new_jobs-{started.strftime('%Y%m%d-%H%M%S')}.csv",
            new_jobs,
        )
    wide_path = write_wide_dump(cfg.out_dir / "india_remote_all.csv", wide_rows)
    total_scraped = sum(stats["scraped"] for stats in stats_by_site.values())
    validation = validate_jobs(all_jobs, cfg, scraped=total_scraped)

    robots_findings: list[tuple[str, str]] = []
    if cfg.robots_check:
        robots_findings = check_robots(
            client, {site: scrape_lists.get(site, []) for site in cfg.sites}
        )
        blocked = [host for host, verdict in robots_findings if "DISALLOWED" in verdict]
        validation.add(
            "robots.txt", not blocked,
            f"{len(robots_findings)} host(s) checked"
            + (f", {len(blocked)} disallow the path used: {', '.join(blocked)}" if blocked else ""),
        )
    validation_path = write_validation_report(
        cfg.out_dir / "validation_report.txt", validation
    )

    finished = now_utc()
    duration = (finished - started).total_seconds()

    run_info: list[tuple[str, str]] = [
        ("Script", f"main.py v{VERSION}"),
        ("Run started (UTC)", iso_utc(started)),
        ("Run started (local)", iso_local(started)),
        ("Run finished (UTC)", iso_utc(finished)),
        ("Run finished (local)", iso_local(finished)),
        ("Duration (seconds)", f"{duration:.1f}"),
        ("Duration (human)", format_duration(duration)),
        ("Estimated total (seconds)", f"{estimator.expected_total():.1f}"),
        ("Previous runs recorded", str(estimator.previous_run_count)),
        ("Previous runs used (inliers)", str(estimator.samples_used)),
        ("Previous runs discarded (outliers)", str(estimator.outliers_removed)),
        ("Average previous run", format_duration(estimator.avg_run_seconds)),
        ("Average computed over", estimator.scope),
        ("Average seconds per board", f"{estimator.rate:.2f}"),
        ("Title keywords", ", ".join(cfg.titles)),
        ("Location keywords", ", ".join(cfg.locations)),
        ("Require location match", str(cfg.require_location_match)),
        ("India only", str(cfg.india_only)),
        ("US visa-friendly", str(cfg.us_visa_friendly)),
        ("HTTP requests made", str(client.request_count)),
        ("Boards scraped", str(board_count)),
        ("Boards file", str(cfg.boards_file.resolve())),
        ("Run history file", str(cfg.run_history_file.resolve())),
        ("Apply list", str(apply_list_path.resolve())),
        ("Top 10 today", str(top10_path.resolve())),
        (
            "Google Form links",
            str(sum(1 for job in all_jobs if (job.form_url or "").strip())),
        ),
        ("India/remote dump", f"{len(wide_rows)} rows - {wide_path.resolve()}"),
        ("India/remote dump rows", str(len(wide_rows))),
        ("Validation report", str(validation_path.resolve())),
        ("Validation status", validation.status),
        ("Freshness window - boards (days)", str(cfg.max_age_days)),
        ("Raw cache hits", str(client.raw_cache.hits)),
        ("Raw cache stores", str(client.raw_cache.stores)),
        ("Raw cache directory", str(cfg.raw_cache_dir.resolve())),
        ("Sites scraped", ", ".join(cfg.sites)),
        (
            "State DB",
            str(cfg.state_db_file.resolve()) if state_db_enabled else "disabled",
        ),
        ("New this run", str(len(new_jobs))),
        (
            "Repeat posts hidden",
            str(len(reposts_hidden) + len(wide_reposts_hidden)),
        ),
        ("Jobs seen in state", str(sync_result.seen)),
        ("Jobs closed", str(len(sync_result.closed))),
        ("Jobs changed", str(len(sync_result.changed))),
        ("Jobs reopened", str(len(sync_result.reopened))),
        (
            "New jobs CSV",
            str(new_jobs_path.resolve()) if new_jobs_path else "(disabled)",
        ),
        (
            "Boards harvested",
            ", ".join(
                f"{site}: {len(boards_found)}"
                for site, boards_found in sorted(harvested.items())
            )
            or "(none)",
        ),
        ("Auto discovery", str(cfg.auto_discover)),
        (
            "Company registry",
            f"+{registry_stats['companies']} companies, "
            f"+{registry_stats['candidates']} board candidates, "
            f"{promoted_candidates} promoted / {dead_candidates} dead probes",
        ),
        (
            "Board budget",
            f"{budget_totals['proven']} proven, "
            f"{budget_totals['exploration']} exploration, "
            f"{budget_totals['recovery']} recovery",
        ),
        ("Source yield report", str(source_yield_path.resolve())),
        (
            "Contact sheet",
            f"{contact_sheet_stats['companies']} companies, "
            f"{contact_sheet_stats['manual']} manual, "
            f"{contact_sheet_stats['evidence']} evidence, "
            f"{contact_sheet_stats['clues']} clue(s)",
        ),
    ]
    for host, verdict in robots_findings:
        run_info.append((f"robots.txt - {host}", verdict))
    run_info.extend((f"Note: {note}", "") for note in notes)
    for site, stats in sorted(stats_by_site.items()):
        run_info.append((f"Stats - {site}", (
            f"scraped={stats['scraped']}, kept={stats['kept']}, "
            f"no_title_match={stats['no_title_match']}, "
            f"no_location_match={stats['no_location_match']}, "
            f"us_location={stats['us_location']}, "
            f"visa_friendly_us={stats['visa_friendly_us']}, "
            f"non_india={stats['non_india']}, "
            f"too_senior={stats['too_senior']}, "
            f"too_old={stats['too_old']}"
        )))
    for site in sorted(boards):
        run_info.append((f"Boards - {site}", ", ".join(scrape_lists.get(site, [])) or "(none)"))

    workbook_path = cfg.out_dir / "jobs.xlsx"
    written = write_workbook(
        workbook_path,
        per_site,
        all_jobs,
        run_info,
        summary,
        new_jobs=new_jobs if state_db_enabled else None,
        contact_rows=contact_sheet_rows,
    )

    history.record({
        "started_at": iso_utc(started),
        "finished_at": iso_utc(finished),
        "duration_seconds": round(duration, 2),
        "board_count": board_count,
        "jobs_scraped": sum(stats["scraped"] for stats in stats_by_site.values()),
        "jobs_kept": len(all_jobs),
        "jobs_new": len(new_jobs),
        "jobs_closed": len(sync_result.closed),
        "boards_harvested": {
            site: list(boards_found) for site, boards_found in harvested.items()
        },
        "growth": {
            "companies_registered": registry_stats["companies"],
            "candidates_queued": registry_stats["candidates"],
            "candidates_promoted": promoted_candidates,
            "candidates_dead": dead_candidates,
            "board_budget": dict(budget_totals),
        },
        "sites": list(cfg.sites),
        "boards_scanned": {
            site: list(scrape_lists.get(site, [])) for site in cfg.sites
        },
    })
    if client.store is not None and run_id:
        client.store.finish_run(
            run_id,
            iso_utc(finished),
            jobs_seen=sync_result.seen,
            jobs_new=len(sync_result.new),
            jobs_closed=len(sync_result.closed),
            jobs_changed=len(sync_result.changed),
            notes=f"validation={validation.status}, jobs_kept={len(all_jobs)}",
        )

    # 5. Summary -------------------------------------------------------------
    console.rule("[4/4] Done")
    table = Table(box=box.ROUNDED, border_style="cyan", title="Results")
    table.add_column("Site", style="bold")
    table.add_column("Scraped", justify="right")
    table.add_column("Kept", justify="right")
    table.add_column("Duplicates", justify="right")
    table.add_column("No title match", justify="right")
    table.add_column("No location match", justify="right")
    table.add_column("US roles", justify="right")
    table.add_column("Non-India", justify="right")
    table.add_column("Too senior", justify="right")
    table.add_column("Too old", justify="right")
    table.add_column("CSV file", min_width=22)
    total_duplicates = 0
    for site in sorted(stats_by_site):
        stats = stats_by_site[site]
        kept = len(per_site.get(site, []))
        duplicates = max(0, stats["kept"] - kept)
        total_duplicates += duplicates
        table.add_row(
            site,
            str(stats["scraped"]),
            str(kept),
            str(duplicates),
            str(stats["no_title_match"]),
            str(stats["no_location_match"]),
            str(stats["us_location"]),
            str(stats["non_india"]),
            str(stats["too_senior"]),
            str(stats["too_old"]),
            f"{site}.csv",
        )
    table.add_row("[bold]TOTAL[/bold]", "", f"[bold]{len(all_jobs)}[/bold]",
                  str(total_duplicates), "", "", "", "", "", "",
                  f"{written.name}")
    console.print(table)
    if cfg.us_visa_friendly:
        visa_count = sum(
            stats["visa_friendly_us"] for stats in stats_by_site.values()
        )
        console.print(
            f"    US visa-friendly: {visa_count} role(s) kept by the opt-in filter "
            "(text mentions sponsorship/OPT/CPT and no explicit refusal)"
        )
    timing = (
        f"    Duration: {format_duration(duration)}  |  "
        f"estimated {format_duration(estimator.expected_total())}"
    )
    if estimator.samples_used:
        timing += (
            f"  |  previous average {format_duration(estimator.avg_run_seconds)} "
            f"over {estimator.scope} "
            f"({estimator.samples_used} inlier(s), {estimator.outliers_removed} outlier(s) "
            f"of {estimator.previous_run_count})"
        )
    console.print(timing)
    sheet_names = f"Run Info, Summary, {len(per_site)} site sheets, All Jobs"
    if new_jobs is not None:
        sheet_names += ", New This Run"
    sheet_names += f", {COMPANY_CONTACT_SHEET}"
    console.print(f"    Excel: {written}  ({sheet_names})")
    if state_db_enabled and new_jobs_path is not None:
        console.print(
            f"    New this run: {len(new_jobs)} job(s)  ->  {new_jobs_path}"
        )
        console.print(
            f"    State: {sync_result.seen} seen, {len(sync_result.new)} new, "
            f"{len(sync_result.changed)} changed, {len(sync_result.closed)} closed, "
            f"{len(sync_result.reopened)} reopened  ({cfg.state_db_file})"
        )
        hidden_reposts = len(reposts_hidden) + len(wide_reposts_hidden)
        if hidden_reposts:
            console.print(
                f"    Repeat posts hidden: {hidden_reposts} "
                "(same company+title relisted under a new id)"
            )
    else:
        console.print("    New this run: (state store disabled)")
    if harvested:
        console.print(
            "    Boards harvested: "
            + ", ".join(
                f"{site} +{len(boards_found)}"
                for site, boards_found in sorted(harvested.items())
            )
        )
    if cfg.auto_discover:
        console.print(
            f"    Growth: +{registry_stats['companies']} companies, "
            f"+{registry_stats['candidates']} candidates, "
            f"{promoted_candidates} board(s) promoted"
        )
    console.print(f"    Source yield: {source_yield_path}")
    console.print(f"    Apply list: {apply_list_path}")
    console.print(f"    Top 10 today: {top10_path}")
    console.print(
        f"    India/remote dump ({cfg.max_age_days}d): {wide_path} "
        f"({len(wide_rows)} rows)"
    )
    console.print(f"    Validation: {validation.status}  ->  {validation_path}")
    for name, level, detail in validation.checks:
        if level != "PASS":
            console.print(f"      [{level}] {name}: {detail}")
    disallowed = [host for host, verdict in robots_findings if "DISALLOWED" in verdict]
    if disallowed:
        console.print(
            f"    robots.txt: {len(disallowed)} host(s) disallow the path used "
            f"({', '.join(disallowed)}) - see the validation report"
        )
    elif robots_findings:
        console.print(f"    robots.txt: {len(robots_findings)} host(s) checked, no restriction hit")
    return 0


if __name__ == "__main__":
    sys.exit(main())


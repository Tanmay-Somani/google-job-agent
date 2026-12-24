#!/usr/bin/env python3
"""Shared models, config, constants and parsing helpers (Phase 1 split)."""
from __future__ import annotations

import argparse

import csv
import hashlib
import html as html_lib
import json
import math
import os
import re
import random
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Any, Iterable
from urllib.parse import parse_qs, quote, unquote, urlparse, urlsplit, urlunsplit

from cache_db import StateStore, content_key, job_fingerprint, normalize_company_key
from scoring import DEFAULT_WEIGHTS, score_job

# --------------------------------------------------------------------------- #
# Seed board list - verified working boards.  boards.csv is created from this
# on first run and accumulates every board discovered later.
# --------------------------------------------------------------------------- #
# Job aggregators repost other companies' roles: the apply link points at the
# aggregator, not the employer, and the same job arrives under many titles.
# They are kept out of the board cache.
from typing import Literal

SourceKind = Literal["board", "feed"]

VERSION = "1.4.0"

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

    def canonical_apply_url(self) -> str:
        """Canonical apply link (or Google Form link) for identity purposes."""
        from normalize import canonicalize_url
        return canonicalize_url(self.apply_url or self.form_url or "")

    def canonical_job_url(self) -> str:
        """Canonical posting URL for identity purposes."""
        from normalize import canonicalize_url
        return canonicalize_url(self.job_url)

    def dedupe_key(self) -> str:
        """Canonical identity used to collapse duplicate job rows."""
        from normalize import canonical_dedupe_key
        return canonical_dedupe_key(
            self.apply_url,
            self.form_url,
            job_url=self.job_url,
            site=self.site,
            job_id=self.job_id,
            title=self.title,
        )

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

_BINARY_FLIGHT_RE = re.compile(

    r'self\.__next_f\.push\(\[1,("(?:[^"\\]|\\.)*")\]\)', re.S

)




JOBFOUND_FEED_URL = "https://jobfound.org/feeds/jobs"

JOBFOUND_ATOM = "{http://www.w3.org/2005/Atom}"


REMOTIVE_API_URL = "https://remotive.com/api/remote-jobs?limit=200"

REMOTEOK_API_URL = "https://remoteok.com/api"

ARBEITNOW_API_URL = "https://www.arbeitnow.com/api/job-board-api"

WEWORKREMOTELY_RSS_URL = "https://weworkremotely.com/remote-jobs.rss"

HIMALAYAS_RSS_URL = "https://himalayas.app/jobs/rss"

HIMALAYAS_NS = "{https://himalayas.app/ns/jobs}"

RSS_CONTENT_NS = "{http://purl.org/rss/1.0/modules/content/}"


INTERNSHALA_BASE = "https://internshala.com"

# Keyword listing pages are server-rendered and allowed by robots.txt.  Query

# strings are disallowed (`/*?*`), so pagination is deliberately not followed.

INTERNSHALA_LISTING_URL = INTERNSHALA_BASE + "/jobs/keywords-{slug}"

INTERNSHALA_LISTINGS = (

    INTERNSHALA_LISTING_URL,

    INTERNSHALA_BASE + "/internships/keywords-{slug}",

)


HIRIST_API_URL = "https://gladiator.hirist.tech/job/search"

HIRIST_PAGE_SIZE = 30

HIRIST_PAGES = 4



CUTSHORT_LISTING_URL = "https://cutshort.io/jobs/{slug}"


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




GOOGLE_HOST_SUFFIXES = (
    "google.com",
    "googleadservices.com",
    "googleusercontent.com",
    "gstatic.com",
)

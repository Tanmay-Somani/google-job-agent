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
    google       https://www.google.com/about/careers/applications/jobs/results/

How boards are found
    SerpAPI `site:` queries (SERPAPI_KEY) are the primary discovery mechanism.
    DuckDuckGo is a best-effort fallback.  A seed list of known boards ships
    with the script and is cached in boards.csv, so the tool still produces
    results with no search access at all.  Newly discovered boards are appended
    to that cache, so each run widens the net.

Run
    python main.py                 # full run
    python main.py --quick         # fast smoke test (few boards)
    python main.py --no-discovery  # only use the cached/seed board list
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
import subprocess
import sys
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterable
from urllib.parse import parse_qs, quote, unquote, urlparse
from urllib import robotparser

import requests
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

VERSION = "1.0.0"

# --------------------------------------------------------------------------- #
# Seed board list - verified working boards.  boards.csv is created from this
# on first run and accumulates every board discovered later.
# --------------------------------------------------------------------------- #
# Job aggregators repost other companies' roles: the apply link points at the
# aggregator, not the employer, and the same job arrives under many titles.
# They are kept out of the board cache and out of discovery.
AGGREGATOR_BOARDS: set[tuple[str, str]] = {
    ("lever", "jobgether"),
}

# When Google's jobs panel offers several apply links, prefer the employer's
# own career site over a reposting aggregator.
APPLY_URL_AGGREGATORS = (
    "linkedin.",
    "naukri.",
    "indeed.",
    "glassdoor.",
    "jobgether.",
    "foundit.",
    "shine.com",
    "monster.",
    "timesjobs.",
    "instahyre.",
    "cutshort.",
    "wellfound.",
    "angel.co",
    "internshala.",
    "hirect.",
    "apna.co",
    "workindia.",
    "jooble.",
    "bebee.",
)

SEED_BOARDS: dict[str, list[str]] = {
    # Ordered by relevance to AI roles in India, so the most useful boards
    # survive the per-site cap.
    "greenhouse": [
        "scaleai", "groww", "slice", "tcs", "togetherai", "pine", "descript",
        "assemblyai", "sumologic", "netlify", "databricks", "anthropic",
        "cloudflare", "datadog", "okta", "mongodb", "elastic", "braze", "xai",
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
    ],
}

# Domains that identify each board family inside a search result URL.
SITE_DOMAINS: dict[str, list[str]] = {
    "greenhouse": ["boards.greenhouse.io", "job-boards.greenhouse.io"],
    "lever": ["jobs.lever.co"],
    "ashby": ["jobs.ashbyhq.com"],
    "workday": ["myworkdayjobs.com"],
}

# Bare `site:` queries enumerate boards far more reliably than site: plus
# extra terms (extra terms make Google relax the domain restriction).
DEFAULT_DISCOVERY_QUERIES = [
    "site:job-boards.greenhouse.io",
    "site:boards.greenhouse.io",
    "site:jobs.lever.co",
    "site:jobs.ashbyhq.com",
    "site:myworkdayjobs.com",
]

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
DESC_LEVEL_RULES: list[tuple[str, str]] = [
    ("Intern", r"\b(intern|internship|trainee|apprentice|co-?op)\b"),
    ("Graduate", r"\b(new grad|new grads|recent graduate|recently graduated)\b"),
    ("Junior", r"\b(junior|jr\.?)\b"),
    ("Entry Level", r"\b(entry[- ]level|fresher)\b"),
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
    r"transcriber|transcription|proofread\w*)\b",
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

# "3+ years of experience" / "experience in 5+ years" - either order.
YEARS_RE = re.compile(
    r"(\d{1,2})\s*\+?\s*(?:(?:-|–|to)\s*\d{1,2}\s*)?(?:years|yrs)\b[^.\n]{0,40}?experience"
    r"|experience[^.\n]{0,40}?(\d{1,2})\s*\+?\s*(?:(?:-|–|to)\s*\d{1,2}\s*)?(?:years|yrs)\b",
    re.IGNORECASE,
)


def required_years(text: str | None) -> int | None:
    """Highest number of years of experience stated in the text.

    Returns None when the text states no years at all - those jobs are not
    excluded on age grounds.
    """
    highest: int | None = None
    for match in YEARS_RE.finditer(text or ""):
        for group in (match.group(1), match.group(2)):
            if not group:
                continue
            value = int(group)
            highest = value if highest is None else max(highest, value)
    return highest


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

# --------------------------------------------------------------------------- #
# Output columns
# --------------------------------------------------------------------------- #
CSV_COLUMNS = [
    "JOB POSITION",
    "COMPANY",
    "APPLY URL",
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
    "DESCRIPTION",
]

URL_COLUMNS = {"JOB URL", "APPLY URL", "SOURCE PAGE"}


# --------------------------------------------------------------------------- #
# Small helpers
# --------------------------------------------------------------------------- #
def load_env_file(path: Path) -> dict[str, str]:
    """Read a .env file.

    Supports normal KEY=VALUE lines and also a file that contains nothing but a
    bare API key (the SerpAPI key format used here), which is treated as
    SERPAPI_KEY.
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
        elif re.fullmatch(r"[A-Za-z0-9_\-]{20,}", line):
            values.setdefault("SERPAPI_KEY", line)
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


def google_jobs_time_period(days: int) -> str | None:
    """Coarse Google ``tbs`` window for the jobs panel.

    Google only understands day / week / month / year, so a 4 or 5 day window
    is requested as "week" and narrowed locally by the age filter.
    """
    if days <= 0:
        return None
    if days <= 1:
        return "day"
    if days <= 7:
        return "week"
    if days <= 31:
        return "month"
    return "year"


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


# --------------------------------------------------------------------------- #
# Config
# --------------------------------------------------------------------------- #
@dataclass
class Config:
    titles: list[str] = field(default_factory=lambda: list(DEFAULT_TITLES))
    locations: list[str] = field(default_factory=lambda: list(DEFAULT_LOCATIONS))
    serpapi_key: str = ""
    search_provider: str = "auto"
    discovery_queries: list[str] = field(default_factory=lambda: list(DEFAULT_DISCOVERY_QUERIES))
    search_pages: int = 1
    search_title_queries: bool = False
    serpapi_max_searches: int = 10
    serpapi_weekly_limit: int = 100
    serpapi_usage_file: Path = Path("data/serpapi_usage.json")
    search_cache_file: Path = Path("data/discovery_cache.json")
    search_cache_hours: int = 168
    run_history_file: Path = Path("data/run_history.json")
    search_terms_file: Path = Path("data/search_terms.csv")
    matrix: SearchMatrix | None = None
    refresh_search: bool = False
    max_boards_per_site: int = 30
    boards_file: Path = Path("data/boards.csv")
    out_dir: Path = Path("out/results")
    data_dir: Path = Path("data")
    delay: float = 1.0
    timeout: int = 40
    # Number of boards/requests fetched concurrently. Board endpoints tolerate
    # this well; the global request delay still applies across all workers.
    workers: int = 8
    user_agent: str = (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/125.0.0.0 Safari/537.36"
    )
    proxy: str = ""
    google_careers: bool = True
    google_query: str = "AI Engineer"
    google_location: str = "India"
    # Google's jobs panel (udm=8) through the local google-scraper service.
    # Unlike a `site:` search it accepts a location, so it returns actual
    # Indian postings instead of foreign boards.  Free and unmetered.
    google_jobs: bool = True
    google_jobs_mode: str = "browser"
    google_jobs_url: str = "http://127.0.0.1:8000"
    google_jobs_timeout: int = 600
    google_jobs_python: str = ""
    google_jobs_queries: list[str] = field(default_factory=list)
    google_jobs_location: str = "India"
    google_jobs_cache: bool = True
    google_jobs_cache_hours: int = 12
    google_jobs_cache_dir: Path = Path("data/google_jobs_cache")
    require_location_match: bool = True
    persist_boards: bool = True
    max_workday_details: int = 60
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
    # Board postings stay useful for two weeks; Google's jobs panel is the slow
    # source, so it gets a tighter window.
    max_age_days: int = 14
    google_jobs_max_age_days: int = 3
    # Google's "past week" filter, passed to SerpAPI as `tbs`, so discovery
    # only returns boards that still have fresh postings.
    search_time_filter: str = "qdr:w"
    # Raw board responses are cached on disk so a re-run can re-parse without
    # re-scraping every board.
    raw_cache_dir: Path = Path("data/raw_cache")
    raw_cache_hours: int = 24
    use_raw_cache: bool = True
    # Advisory robots.txt check; findings are reported, never enforced.
    robots_check: bool = True
    sites: list[str] = field(
        default_factory=lambda: [
            "greenhouse", "lever", "ashby", "workday", "google", "google_jobs",
        ]
    )

    def max_age_days_for(self, site: str) -> int:
        """Freshness window for a source (0 disables the age filter)."""
        if site == "google_jobs":
            return self.google_jobs_max_age_days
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

        cfg.serpapi_key = env_get("SERPAPI_KEY", "", env_values)
        cfg.search_provider = env_get("SEARCH_PROVIDER", "auto", env_values).lower()
        queries = env_get("SEARCH_QUERIES", "", env_values)
        if queries:
            cfg.discovery_queries = split_list(queries)
        cfg.search_pages = int(env_get("SEARCH_PAGES", str(cfg.search_pages), env_values))
        cfg.search_title_queries = env_get(
            "SEARCH_TITLE_QUERIES", "0", env_values
        ).lower() in ("1", "true", "yes")
        cfg.serpapi_max_searches = int(
            env_get("SERPAPI_MAX_SEARCHES", str(cfg.serpapi_max_searches), env_values)
        )
        cfg.serpapi_weekly_limit = int(
            env_get("SERPAPI_WEEKLY_LIMIT", str(cfg.serpapi_weekly_limit), env_values)
        )
        cfg.data_dir = Path(env_get("DATA_DIR", str(cfg.data_dir), env_values))
        cfg.serpapi_usage_file = Path(
            env_get(
                "SERPAPI_USAGE_FILE",
                str(cfg.data_dir / "serpapi_usage.json"),
                env_values,
            )
        )
        cfg.search_cache_file = Path(
            env_get(
                "SEARCH_CACHE_FILE",
                str(cfg.data_dir / "discovery_cache.json"),
                env_values,
            )
        )
        cfg.search_cache_hours = int(
            env_get("SEARCH_CACHE_HOURS", str(cfg.search_cache_hours), env_values)
        )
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
        cfg.boards_file = Path(
            env_get("BOARDS_FILE", str(cfg.data_dir / "boards.csv"), env_values)
        )
        cfg.out_dir = Path(env_get("OUT_DIR", str(cfg.out_dir), env_values))
        cfg.delay = float(env_get("REQUEST_DELAY", str(cfg.delay), env_values))
        cfg.timeout = int(env_get("HTTP_TIMEOUT", str(cfg.timeout), env_values))
        cfg.workers = max(
            1, int(env_get("SCRAPE_WORKERS", str(cfg.workers), env_values))
        )
        cfg.proxy = env_get("PROXY_URL", "", env_values)
        cfg.user_agent = env_get("USER_AGENT", cfg.user_agent, env_values)
        cfg.google_careers = env_get("INCLUDE_GOOGLE", "1", env_values).lower() not in (
            "0", "false", "no",
        )
        cfg.google_query = env_get("GOOGLE_CAREERS_QUERY", cfg.google_query, env_values)
        cfg.google_location = env_get("GOOGLE_CAREERS_LOCATION", cfg.google_location, env_values)
        cfg.google_jobs = env_get("INCLUDE_GOOGLE_JOBS", "1", env_values).lower() not in (
            "0", "false", "no",
        )
        cfg.google_jobs_url = env_get("GOOGLE_JOBS_URL", cfg.google_jobs_url, env_values)
        cfg.google_jobs_mode = env_get(
            "GOOGLE_JOBS_MODE", cfg.google_jobs_mode, env_values
        ).lower()
        cfg.google_jobs_python = env_get(
            "GOOGLE_JOBS_PYTHON", cfg.google_jobs_python, env_values
        )
        cfg.google_jobs_timeout = int(
            env_get("GOOGLE_JOBS_TIMEOUT", str(cfg.google_jobs_timeout), env_values)
        )
        google_jobs_queries = env_get("GOOGLE_JOBS_QUERIES", "", env_values)
        if google_jobs_queries:
            cfg.google_jobs_queries = split_list(google_jobs_queries)
        cfg.google_jobs_location = env_get(
            "GOOGLE_JOBS_LOCATION", cfg.google_jobs_location, env_values
        )
        cfg.google_jobs_cache = env_get(
            "GOOGLE_JOBS_CACHE", "1", env_values
        ).lower() not in ("0", "false", "no")
        cfg.google_jobs_cache_hours = int(
            env_get("GOOGLE_JOBS_CACHE_HOURS", "12", env_values)
        )
        cfg.require_location_match = env_get(
            "REQUIRE_LOCATION_MATCH", "1", env_values
        ).lower() not in ("0", "false", "no")
        cfg.persist_boards = env_get("PERSIST_BOARDS", "1", env_values).lower() not in (
            "0", "false", "no",
        )
        cfg.max_workday_details = int(
            env_get("MAX_WORKDAY_DETAILS", str(cfg.max_workday_details), env_values)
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
        cfg.google_jobs_max_age_days = int(
            env_get(
                "GOOGLE_JOBS_MAX_AGE_DAYS",
                str(cfg.google_jobs_max_age_days),
                env_values,
            )
        )
        cfg.search_time_filter = env_get(
            "SEARCH_TIME_FILTER", cfg.search_time_filter, env_values
        ).strip()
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
        if getattr(args, "no_discovery", False):
            cfg.search_provider = "none"
        if getattr(args, "refresh_search", False):
            cfg.refresh_search = True
        if getattr(args, "no_google", False):
            cfg.google_careers = False
        if getattr(args, "no_google_jobs", False):
            cfg.google_jobs = False
        if getattr(args, "google_jobs_url", None):
            cfg.google_jobs_url = args.google_jobs_url
        if getattr(args, "google_jobs_mode", None):
            cfg.google_jobs_mode = args.google_jobs_mode
        if getattr(args, "no_google_jobs_cache", False):
            cfg.google_jobs_cache = False
        if getattr(args, "max_boards", None):
            cfg.max_boards_per_site = args.max_boards
        if getattr(args, "delay", None) is not None:
            cfg.delay = args.delay
        if getattr(args, "workers", None) is not None:
            cfg.workers = max(1, args.workers)
        if getattr(args, "no_raw_cache", False):
            cfg.use_raw_cache = False
        if getattr(args, "no_robots_check", False):
            cfg.robots_check = False
        if getattr(args, "quick", False):
            cfg.max_boards_per_site = 3
            cfg.search_pages = 1
            cfg.max_workday_details = 10
            cfg.delay = max(cfg.delay, 0.4)
        return cfg


# --------------------------------------------------------------------------- #
# HTTP client
# --------------------------------------------------------------------------- #
class Client:
    def __init__(self, cfg: Config) -> None:
        self.cfg = cfg
        self.raw_cache = RawCache(cfg.raw_cache_dir, cfg.raw_cache_hours, cfg.use_raw_cache)
        self._local = threading.local()
        self._lock = threading.Lock()
        self._last_request = 0.0
        self.request_count = 0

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

    def _throttle(self) -> None:
        # A single global clock keeps the configured delay across all workers.
        with self._lock:
            wait = self.cfg.delay - (time.monotonic() - self._last_request)
            if wait > 0:
                time.sleep(wait)
            self._last_request = time.monotonic()
            self.request_count += 1

    def _proxies(self) -> dict[str, str] | None:
        if not self.cfg.proxy:
            return None
        return {"http": self.cfg.proxy, "https": self.cfg.proxy}

    def get(self, url: str, **kwargs: Any) -> requests.Response:
        self._throttle()
        kwargs.setdefault("timeout", self.cfg.timeout)
        proxies = self._proxies()
        if proxies:
            kwargs.setdefault("proxies", proxies)
        response = self.session.get(url, **kwargs)
        response.raise_for_status()
        return response

    def get_text(self, url: str) -> str:
        return self.get(url).text

    def get_json(self, url: str) -> Any:
        return self.get(url).json()

    def post_json(self, url: str, payload: Any) -> Any:
        self._throttle()
        kwargs: dict[str, Any] = {"json": payload, "timeout": self.cfg.timeout}
        proxies = self._proxies()
        if proxies:
            kwargs["proxies"] = proxies
        response = self.session.post(url, **kwargs)
        response.raise_for_status()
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

    def as_row(self) -> dict[str, str]:
        return {
            "SITE": self.site,
            "JOB POSITION": self.title,
            "LEVEL OF ENTRY": self.level,
            "COUNTRY": self.country,
            "CITY": self.city,
            "COMPANY": self.company,
            "LOCATION (RAW)": self.location_raw,
            "EMPLOYMENT TYPE": self.employment_type,
            "POSTED AT (UTC)": self.posted_at_utc,
            "POSTED DATE": self.posted_date,
            "UPDATED AT (UTC)": self.updated_at_utc,
            "SOURCE POSTED TEXT": self.source_posted_text,
            "JOB ID": self.job_id,
            "JOB URL": self.job_url,
            "APPLY URL": self.apply_url,
            "SOURCE PAGE": self.source_page,
            "RETRIEVED AT (UTC)": self.retrieved_at_utc,
            "RETRIEVED AT (LOCAL)": self.retrieved_at_local,
            "MATCHED TITLE KEYWORD": self.matched_title,
            "MATCHED LOCATION KEYWORD": self.matched_location,
            "DESCRIPTION": self.description,
        }


# --------------------------------------------------------------------------- #
# SerpAPI credit budget + discovery cache
# --------------------------------------------------------------------------- #
class SerpApiBudget:
    """Tracks SerpAPI searches against a weekly allowance.

    SerpAPI's free tier allows 100 Google searches per week, so the budget is
    tracked on disk and a run never spends more than it is allowed to.
    """

    def __init__(self, path: Path, weekly_limit: int, per_run_limit: int) -> None:
        self.path = path
        self.weekly_limit = weekly_limit
        self.per_run_limit = per_run_limit
        self.used_this_week = 0
        self.spent_this_run = 0
        self._load()

    @staticmethod
    def _week_key(moment: datetime | None = None) -> str:
        moment = moment or now_utc()
        year, week, _ = moment.isocalendar()
        return f"{year}-W{week:02d}"

    def _load(self) -> None:
        if not self.path.is_file():
            return
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return
        entry = data.get(self._week_key())
        if isinstance(entry, dict):
            self.used_this_week = int(entry.get("searches", 0) or 0)

    def save(self) -> None:
        data: dict[str, Any] = {}
        if self.path.is_file():
            try:
                data = json.loads(self.path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                data = {}
        data[self._week_key()] = {
            "searches": self.used_this_week,
            "last_run": iso_utc(now_utc()),
        }
        # Keep only the current and previous week.
        keys = sorted(data.keys())[-2:]
        trimmed = {key: data[key] for key in keys}
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text(json.dumps(trimmed, indent=2), encoding="utf-8")

    def remaining_week(self) -> int:
        return max(0, self.weekly_limit - self.used_this_week)

    def remaining_run(self) -> int:
        return max(0, min(self.per_run_limit, self.remaining_week()))

    def spend(self, count: int = 1) -> None:
        self.used_this_week += count
        self.spent_this_run += count

    def reset(self) -> None:
        self.used_this_week = 0
        self.spent_this_run = 0
        self.save()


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


class SearchCache:
    """Caches search results on disk so repeat runs cost no SerpAPI credits."""

    def __init__(self, path: Path, hours: int) -> None:
        self.path = path
        self.hours = hours
        self.entries: dict[str, dict[str, Any]] = {}
        self.hits = 0
        self.misses = 0
        self._load()

    def _load(self) -> None:
        if not self.path.is_file():
            return
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return
        if isinstance(data, dict):
            self.entries = data.get("entries", {}) or {}

    def save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        payload = {"updated_at": iso_utc(now_utc()), "entries": self.entries}
        self.path.write_text(json.dumps(payload, indent=1), encoding="utf-8")

    def get(self, key: str) -> list[str] | None:
        entry = self.entries.get(key)
        if not entry:
            return None
        fetched = parse_iso(entry.get("fetched_at"))
        if not fetched:
            return None
        age_hours = (now_utc() - fetched).total_seconds() / 3600.0
        if age_hours > self.hours:
            return None
        self.hits += 1
        return list(entry.get("links") or [])

    def put(self, key: str, links: list[str]) -> None:
        self.misses += 1
        self.entries[key] = {"fetched_at": iso_utc(now_utc()), "links": links}


# --------------------------------------------------------------------------- #
# Discovery
# --------------------------------------------------------------------------- #
# Workday boards are addressed as <host>/<site>.  A single-segment Workday URL
# is usually a job posting, not a board, and the two are told apart by the
# requisition id the job slugs always carry ("..._JR10449781",
# "..._j000704043", "..._1209758-1").
WORKDAY_REQUISITION_RE = re.compile(r"(?:_j\d{4,}|_jr\d{5,}|\d{6,})", re.IGNORECASE)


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
        site = None
        for index, part in enumerate(parts):
            if part.lower() == "job" and index >= 2:
                site = parts[index - 1]
                break
        if site is None and parts:
            # Board homepages look like https://{tenant}.wd1.myworkdayjobs.com/{Site}
            site = parts[-1]
        if site and not WORKDAY_REQUISITION_RE.search(site):
            return "workday", f"{host}/{site}"
    return None


def serpapi_search(client: Client, query: str, page: int = 0) -> list[str]:
    """Return result URLs for one SerpAPI query."""
    params = {
        "q": query,
        "engine": "google",
        "api_key": client.cfg.serpapi_key,
        "hl": "en",
        "gl": "in",
        "num": 20,
    }
    # `tbs=qdr:w` restricts Google to results from the past week, so discovery
    # only surfaces boards that still have fresh postings.
    if client.cfg.search_time_filter:
        params["tbs"] = client.cfg.search_time_filter
    if page:
        params["start"] = page * 10
    url = "https://serpapi.com/search?" + "&".join(
        f"{key}={quote(str(value))}" for key, value in params.items()
    )
    try:
        data = client.get_json(url)
    except Exception as exc:  # noqa: BLE001 - report and continue
        print(f"    [serpapi] {query!r} failed: {exc}")
        return []
    if isinstance(data, dict) and data.get("error"):
        print(f"    [serpapi] {query!r} error: {str(data['error'])[:160]}")
        return []
    results = data.get("organic_results") or []
    links = []
    for item in results:
        link = item.get("link")
        if link:
            links.append(link)
    return links


def ddg_search(client: Client, query: str) -> list[str]:
    """Best-effort DuckDuckGo HTML scrape (often blocked by a bot challenge)."""
    url = "https://html.duckduckgo.com/html/?q=" + quote(query)
    try:
        body = client.get_text(url)
    except Exception as exc:  # noqa: BLE001
        print(f"    [ddg] {query!r} failed: {exc}")
        return []
    if "challenge" in body.lower() or "anomaly" in body.lower():
        print(f"    [ddg] {query!r} hit a bot challenge - skipping")
        return []
    links: list[str] = []
    for match in re.finditer(r'class="result__a"[^>]*href="([^"]+)"', body):
        href = match.group(1).replace("&amp;", "&")
        if "uddg=" in href:
            target = parse_qs(urlparse(href).query).get("uddg", [href])[0]
            href = unquote(target)
        links.append(href)
    return links


def discover_boards(
    client: Client,
    cfg: Config,
    budget: SerpApiBudget,
    cache: SearchCache,
) -> tuple[dict[str, list[str]], list[str]]:
    """Return ({site: [board keys]}, notes)."""
    found: dict[str, list[str]] = {site: [] for site in cfg.sites}
    notes: list[str] = []
    seen: set[tuple[str, str]] = set()

    provider = cfg.search_provider
    if provider == "auto":
        provider = "serpapi" if cfg.serpapi_key else "ddg"
    if provider == "serpapi" and not cfg.serpapi_key:
        provider = "ddg"

    if provider == "none":
        notes.append("Search discovery disabled (--no-discovery).")
        return found, notes

    queries = list(cfg.discovery_queries)
    if provider == "serpapi" and cfg.search_title_queries:
        # Optional and off by default: adding a term to a `site:` query makes
        # Google relax the domain restriction, and each extra query costs a
        # SerpAPI credit.
        for title in cfg.titles:
            for domains in SITE_DOMAINS.values():
                for domain in domains:
                    queries.append(f"site:{domain} {title}")
        queries = list(dict.fromkeys(queries))

    for query in queries:
        links: list[str] = []
        if provider == "serpapi":
            for page in range(max(1, cfg.search_pages)):
                key = f"{query}#p{page}#tbs={cfg.search_time_filter}"
                cached = None if cfg.refresh_search else cache.get(key)
                if cached is not None:
                    links.extend(cached)
                    continue
                if budget.remaining_run() <= 0:
                    print(
                        f"    [serpapi] budget reached "
                        f"({budget.spent_this_run} used this run, "
                        f"{budget.remaining_week()} left this week) - "
                        f"skipping {query!r}"
                    )
                    break
                budget.spend()
                links.extend(serpapi_search(client, query, page))
                cache.put(key, links[-20:])
        else:
            links.extend(ddg_search(client, query))

        for link in links:
            mapped = board_key_from_url(link)
            if not mapped:
                continue
            site, board = mapped
            if site not in found or not board:
                continue
            if (site, board.lower()) in AGGREGATOR_BOARDS:
                continue
            key = (site, board)
            if key in seen:
                continue
            seen.add(key)
            found[site].append(board)

    for site in found:
        found[site] = found[site][: cfg.max_boards_per_site]
    notes.append(f"Discovery provider: {provider}")
    notes.append(f"Search queries run: {len(queries)}")
    if provider == "serpapi":
        notes.append(
            f"SerpAPI searches used this run: {budget.spent_this_run} "
            f"(cache hits: {cache.hits}, live searches: {cache.misses})"
        )
        notes.append(
            f"SerpAPI searches used this week: {budget.used_this_week}/"
            f"{budget.weekly_limit}"
        )
    for site, boards in found.items():
        notes.append(f"Boards discovered for {site}: {len(boards)}")
    return found, notes


# --------------------------------------------------------------------------- #
# Board list persistence
# --------------------------------------------------------------------------- #
def load_boards_file(path: Path, cfg: Config) -> dict[str, list[str]]:
    """Seed list first (curated, known to work), then the accumulated cache."""
    boards: dict[str, list[str]] = {site: [] for site in cfg.sites}
    for site, seeds in SEED_BOARDS.items():
        boards.setdefault(site, [])
        for seed in seeds:
            if seed not in boards[site]:
                boards[site].append(seed)
    if path.is_file():
        # utf-8-sig so a BOM written by another tool does not hide the header.
        with path.open("r", encoding="utf-8-sig", newline="") as handle:
            for row in csv.DictReader(handle):
                site = (row.get("site") or "").strip().lower()
                board = (row.get("board") or "").strip()
                if site and board and (site, board.lower()) not in AGGREGATOR_BOARDS:
                    boards.setdefault(site, [])
                    if board not in boards[site]:
                        boards[site].append(board)
    return boards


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
            source_page=source_page,
            description=html_to_text(item.get("content")),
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
            source_page=source_page,
            description=html_to_text(description),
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
            source_page=source_page,
            description=html_to_text(item.get("descriptionPlain")),
            retrieved_at_utc=stamp_utc,
            retrieved_at_local=stamp_local,
        ))
    return jobs


def fetch_workday(client: Client, board: str, cfg: Config) -> list[Job]:
    """Read a Workday board via its public cxs API."""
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
            if status == 404:
                # A wrong board slug 404s for every term, so stop after one
                # request instead of repeating the failure for each keyword.
                print(f"    [workday] {board}: board not found (404)")
                return []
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
        return any(matches_keyword(title, keyword, False) for keyword in cfg.titles)

    stamp = now_utc()
    stamp_utc, stamp_local = iso_utc(stamp), iso_local(stamp)
    jobs: list[Job] = []
    # The cap is on detail requests, not on postings scanned.
    related = [
        (path, posting)
        for path, posting in postings.items()
        if title_related(posting.get("title", "") or "")
    ][: cfg.max_workday_details]

    def fetch_detail(item: tuple[str, dict[str, Any]]) -> tuple[str, dict[str, Any], dict[str, Any]]:
        path, posting = item
        try:
            detail = client.get_json_cached(base + path).get("jobPostingInfo", {}) or {}
        except Exception as exc:  # noqa: BLE001
            print(f"    [workday] {board} detail {path}: {exc}")
            detail = {}
        return path, posting, detail

    details: list[tuple[str, dict[str, Any], dict[str, Any]]] = []
    if related:
        # Detail pages are independent, so fetch them concurrently instead of
        # paying one round trip per posting.
        with ThreadPoolExecutor(
            max_workers=max(1, min(cfg.workers, len(related)))
        ) as pool:
            details = list(pool.map(fetch_detail, related))

    for path, posting, detail in details:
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
            source_page=source_page,
            description=html_to_text(detail.get("jobDescription")),
            country_hint=country_hint,
            city_hint=city_hint,
            retrieved_at_utc=stamp_utc,
            retrieved_at_local=stamp_local,
        ))
    return jobs


def fetch_google_careers(
    client: Client, cfg: Config, on_query: Any = None
) -> list[Job]:
    """Read google.com/about/careers results (embedded 'ds:1' JSON payload).

    One request per enabled title keyword, so every term in the search matrix
    is actually searched.  Results are de-duplicated by job id.
    """
    queries = list(cfg.titles) or [cfg.google_query]
    if cfg.google_query and cfg.google_query not in queries:
        queries.append(cfg.google_query)

    seen: set[str] = set()
    jobs: list[Job] = []
    for query in queries:
        url = (
            "https://www.google.com/about/careers/applications/jobs/results/?"
            + f"q={quote(query)}&location={quote(cfg.google_location)}"
        )
        try:
            body = client.get_text_cached(url)
        except Exception as exc:  # noqa: BLE001
            print(f"    [google] {query}: {exc}")
            if on_query:
                on_query()
            continue

        records = parse_google_records(body)
        stamp = now_utc()
        stamp_utc, stamp_local = iso_utc(stamp), iso_local(stamp)
        for record in records:
            if not isinstance(record, list) or len(record) < 15:
                continue
            job_id = str(record[0])
            if job_id in seen:
                continue
            seen.add(job_id)
            title = record[1] or ""
            apply_url = record[2] or ""
            description = html_to_text((record[3] or [None, ""])[1] if isinstance(record[3], list) else "")
            requirements = html_to_text((record[4] or [None, ""])[1] if isinstance(record[4], list) else "")
            company = record[7] or "Google"
            location_block = record[9] or []
            location_raw = ""
            city_hint = ""
            country_hint = ""
            if isinstance(location_block, list) and location_block:
                first = location_block[0]
                if isinstance(first, list):
                    location_raw = first[0] or ""
                    city_hint = first[2] if len(first) > 2 else ""
                    country_hint = first[5] if len(first) > 5 else ""
            posted = None
            if isinstance(record[12], list) and record[12]:
                posted = epoch_to_utc(record[12][0])
            updated = None
            if isinstance(record[13], list) and record[13]:
                updated = epoch_to_utc(record[13][0])

            job_url = f"https://www.google.com/about/careers/applications/jobs/results/{job_id}/"
            jobs.append(Job(
                site="google",
                title=title,
                company=company,
                location_raw=location_raw,
                employment_type="",
                posted_at_utc=iso_utc(posted),
                posted_date=posted.date().isoformat() if posted else "",
                updated_at_utc=iso_utc(updated),
                source_posted_text=str(record[12]) if record[12] else "",
                job_id=job_id,
                job_url=job_url,
                apply_url=apply_url or job_url,
                source_page=url,
                description=(description + "\n" + requirements).strip(),
                country_hint=country_hint,
                city_hint=city_hint,
                retrieved_at_utc=stamp_utc,
                retrieved_at_local=stamp_local,
            ))
        if on_query:
            on_query()
    return jobs


# --------------------------------------------------------------------------- #
# Google jobs panel (local google-scraper service, udm=8)
# --------------------------------------------------------------------------- #
def service_available(base_url: str, timeout: float = 5.0) -> bool:
    """True when the local google-scraper service answers its /health route.

    A plain requests call is used on purpose: the shared Client retries
    connection errors three times, which would make a stopped service look
    like a slow one.
    """
    try:
        response = requests.get(f"{base_url.rstrip('/')}/health", timeout=timeout)
    except requests.RequestException:
        return False
    return response.ok


def google_jobs_country_hint(location_raw: str, via: str = "") -> str:
    """Country to assume for a Google jobs result.

    The query is scoped with country=IN, so an Indian city ("Bengaluru") or
    "Remote" can safely be assumed Indian.  A result that names a different
    country ("Remote - US") must not be hinted, otherwise parse_location would
    override the text and label it India.
    """
    text = f"{location_raw or ''} {via or ''}"
    for name, pattern in COUNTRY_RULES:
        if (name or "").strip().lower() == "india":
            continue
        if re.search(pattern, text, re.IGNORECASE):
            return ""
    return "India"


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


def is_google_jobs_panel_url(url: str) -> bool:
    """True for Google's jobs panel, its share links and /goto redirects.

    These are navigation aids, never an application form, so they must not be
    written to APPLY URL.
    """
    if not is_google_url(url):
        return False
    parsed = urlparse(url)
    path = (parsed.path or "").lower()
    query = (parsed.query or "").lower()
    return (
        "/goto" in path
        or path in ("", "/")
        or path.rstrip("/") in ("/search", "/url")
        or "htidocid" in query
        or "ibp=htl" in query
    )


def pick_apply_url(apply_links: Any, fallback: str = "") -> str:
    """First usable employer link, else the first usable aggregator link.

    Google panel URLs (``/search?ibp=htl;jobs``, ``/goto``) are navigation
    only and are never returned.  When nothing usable is left the result is
    blank - an honest "no link" beats a Google search page the user cannot
    apply from.
    """
    candidates: list[str] = []
    for entry in apply_links or []:
        if not isinstance(entry, dict):
            continue
        link = (entry.get("link") or "").strip()
        if not link.startswith(("http://", "https://")):
            continue
        if is_google_url(link):
            continue
        candidates.append(link)
    for link in candidates:
        if not any(host in link.lower() for host in APPLY_URL_AGGREGATORS):
            return link
    return candidates[0] if candidates else ""


def google_jobs_result_to_job(
    item: dict[str, Any], source_page: str, retrieved: datetime
) -> Job | None:
    """Map one /jobs entry to a Job, or None when it cannot be used."""
    if not isinstance(item, dict):
        return None
    title = (item.get("title") or "").strip()
    link = (item.get("link") or "").strip()
    if not title or not link:
        return None
    company = (item.get("company") or "").strip()
    location_raw = (item.get("location") or "").strip()
    via = (item.get("via") or "").strip()
    posted_text = str(item.get("posted") or "")
    posted = relative_posted_to_datetime(posted_text, retrieved)

    description = (item.get("description") or "").strip()
    highlights = [
        str(highlight).strip()
        for highlight in (item.get("highlights") or [])
        if str(highlight).strip()
    ]
    if highlights:
        bullets = "\n".join(f"- {highlight}" for highlight in highlights)
        description = f"{description}\n\nHighlights:\n{bullets}".strip()

    job_id = str(item.get("id") or "").strip()
    if not job_id:
        job_id = hashlib.sha1(
            f"{title}|{company}|{location_raw}".encode("utf-8")
        ).hexdigest()[:16]

    return Job(
        site="google_jobs",
        title=title,
        company=company,
        location_raw=location_raw,
        employment_type=(item.get("employment_type") or "").strip(),
        posted_at_utc=iso_utc(posted),
        posted_date=posted.date().isoformat() if posted else "",
        source_posted_text=posted_text,
        job_id=job_id,
        job_url=link,
        apply_url=pick_apply_url(item.get("apply_links"), link),
        source_page=source_page,
        description=description,
        country_hint=google_jobs_country_hint(location_raw, via),
        retrieved_at_utc=iso_utc(retrieved),
        retrieved_at_local=iso_local(retrieved),
    )


def fetch_google_jobs(
    client: Client, cfg: Config, on_query: Any = None, notify: Any = None
) -> list[Job]:
    """Read Google's jobs panel through the local google-scraper service.

    One request per title, scoped to India.  The service keeps a three-hour
    response cache, so a re-run costs nothing.  A stopped service is reported
    and skipped: the rest of the scrape still works.
    """
    notify = notify or print
    base = (cfg.google_jobs_url or "").strip().rstrip("/")
    if not base:
        return []
    if not service_available(base):
        notify(
            f"    [google_jobs] service not reachable at {base} - start it with "
            "`python vendor/google-scraper/run.py`"
        )
        return []

    queries = list(cfg.google_jobs_queries) or list(cfg.titles)
    seen: set[str] = set()
    jobs: list[Job] = []
    failures = 0
    for query in queries:
        url = (
            f"{base}/jobs?query={quote(query)}&country=IN&language=en"
            f"&location={quote(cfg.google_jobs_location)}"
        )
        try:
            data = client.get(url, timeout=cfg.google_jobs_timeout).json()
        except Exception as exc:  # noqa: BLE001
            failures += 1
            response = getattr(exc, "response", None)
            if response is not None:
                detail = f"HTTP {response.status_code}: {(response.text or '')[:200]}"
            else:
                detail = str(exc)
            notify(f"    [google_jobs] {query}: {detail}")
            if failures >= 2:
                print(
                    "    [google_jobs] two failures in a row - stopping this source "
                    "(Google may be showing a captcha; set CAPSOLVER_API_KEY on the service)"
                )
                break
            if on_query:
                on_query()
            continue

        failures = 0
        stamp = now_utc()
        added = 0
        for item in (data or {}).get("jobs") or []:
            job = google_jobs_result_to_job(item, url, stamp)
            if job is None or job.job_id in seen:
                continue
            seen.add(job.job_id)
            jobs.append(job)
            added += 1
        returned = (data or {}).get("count", added)
        notify(f"    [google_jobs] {query}: {added} new ({returned} returned)")
        if on_query:
            on_query()
    return jobs


def google_jobs_helper_paths(cfg: Config) -> tuple[Path, Path] | None:
    """Locate the browser helper script and the Python interpreter that has
    Camoufox installed (the venv created for vendor/google-scraper)."""
    root = Path(__file__).resolve().parent / "vendor" / "google-scraper"
    script = root / "jobs_batch.py"
    if cfg.google_jobs_python:
        python = Path(cfg.google_jobs_python)
    elif os.name == "nt":
        python = root / ".venv312" / "Scripts" / "python.exe"
    else:
        python = root / ".venv312" / "bin" / "python"
    if not script.exists() or not python.exists():
        return None
    return python, script


GOOGLE_JOBS_CACHE_VERSION = "2"


def google_jobs_cache_file(cfg: Config, query: str) -> Path:
    key = hashlib.sha1(
        (
            f"{query}|{cfg.google_jobs_location}|IN|"
            f"{cfg.google_jobs_max_age_days}|v{GOOGLE_JOBS_CACHE_VERSION}"
        ).encode("utf-8")
    ).hexdigest()
    return cfg.google_jobs_cache_dir / f"{key}.json"


def read_google_jobs_cache_entry(
    cfg: Config, query: str
) -> tuple[list[dict[str, Any]], datetime] | None:
    """Return the cached jobs plus the moment they were saved.

    The save time is the reference for relative chips like "3 days ago"; using
    the replay time instead would silently age every cached posting.
    """
    if not cfg.google_jobs_cache or cfg.google_jobs_cache_hours <= 0:
        return None
    path = google_jobs_cache_file(cfg, query)
    if not path.exists():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    saved = parse_iso(data.get("saved_at"))
    if saved is None:
        return None
    if now_utc() - saved > timedelta(hours=cfg.google_jobs_cache_hours):
        return None
    jobs = data.get("jobs")
    if not isinstance(jobs, list):
        return None
    return jobs, saved


def read_google_jobs_cache(cfg: Config, query: str) -> list[dict[str, Any]] | None:
    entry = read_google_jobs_cache_entry(cfg, query)
    return entry[0] if entry else None


def write_google_jobs_cache(cfg: Config, query: str, jobs: list[dict[str, Any]]) -> None:
    if not cfg.google_jobs_cache or cfg.google_jobs_cache_hours <= 0:
        return
    path = google_jobs_cache_file(cfg, query)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            json.dumps(
                {"saved_at": iso_utc(now_utc()), "query": query, "jobs": jobs},
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
    except OSError:
        pass


def run_google_jobs_helper(
    python: Path,
    script: Path,
    cfg: Config,
    queries: list[str],
    on_query: Any = None,
    notify: Any = None,
) -> tuple[dict[str, list[dict[str, Any]]], str | None]:
    """Run the Camoufox batch helper and group its jobs by query."""
    notify = notify or print
    payload = {
        "queries": queries,
        "country": "IN",
        "language": "en",
        "location": cfg.google_jobs_location,
        "time_period": google_jobs_time_period(cfg.google_jobs_max_age_days),
        "resolve": True,
        "link_cache": (
            str(cfg.google_jobs_cache_dir / "apply_links.json")
            if cfg.google_jobs_cache
            else ""
        ),
        "link_cache_days": 14,
        "resolve_workers": 8,
        "resolve_timeout": 15,
        "browser_resolve_limit": 80,
        # Small batches plus a pause between queries keep Google from walling
        # the panel; a walled query is retried once the browser restarts.
        "chunk_size": 8,
        "query_delay": 2.0,
        "settle_seconds": 1.0,
        "wall_cooldown": 30,
        "wall_retries": 2,
        "max_walls": 4,
    }
    by_query: dict[str, list[dict[str, Any]]] = {}
    error: str | None = None
    with tempfile.TemporaryDirectory(prefix="google-jobs-") as tmp:
        payload_path = Path(tmp) / "payload.json"
        out_path = Path(tmp) / "jobs.json"
        payload_path.write_text(
            json.dumps(payload, ensure_ascii=False), encoding="utf-8"
        )
        env = dict(os.environ)
        env["PYTHONIOENCODING"] = "utf-8"
        env["PYTHONUNBUFFERED"] = "1"
        proc = subprocess.Popen(
            [str(python), str(script), str(payload_path), str(out_path)],
            cwd=str(script.parent),
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=env,
        )
        deadline = time.monotonic() + cfg.google_jobs_timeout
        try:
            if proc.stdout is not None:
                for raw in proc.stdout:
                    line = raw.rstrip()
                    if line.startswith("progress "):
                        parts = line.split(" ", 3)
                        if len(parts) == 4:
                            notify(
                                f"    [google_jobs] {parts[3]}: "
                                f"{parts[2]} returned"
                            )
                        if on_query:
                            on_query()
                    elif line.startswith("log "):
                        notify(f"    [google_jobs] {line[4:]}")
                    if time.monotonic() > deadline:
                        notify(
                            "    [google_jobs] browser helper timed out - "
                            "keeping the queries that already finished"
                        )
                        error = "browser helper timed out"
                        proc.kill()
                        break
        finally:
            try:
                proc.wait(timeout=30)
            except subprocess.TimeoutExpired:
                proc.kill()
        if not out_path.exists():
            notify("    [google_jobs] no output from the browser helper")
            return {}, error or "no output"
        try:
            data = json.loads(out_path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            notify(f"    [google_jobs] unreadable helper output: {exc}")
            return {}, error or "unreadable output"
        if data.get("error"):
            error = error or str(data["error"])
            notify(f"    [google_jobs] {data['error']}")
        for item in data.get("jobs") or []:
            if isinstance(item, dict):
                by_query.setdefault(str(item.get("query") or ""), []).append(item)
    return by_query, error


def fetch_google_jobs_browser(
    cfg: Config, on_query: Any = None, notify: Any = None
) -> list[Job]:
    """Render Google's jobs panel in Camoufox (vendor/google-scraper).

    Cached query results (12h by default) are replayed without starting a
    browser, so a re-run is nearly instant.  Fresh queries run in one batch
    and the helper streams progress lines so the run does not look frozen.
    """
    notify = notify or print
    paths = google_jobs_helper_paths(cfg)
    queries = list(cfg.google_jobs_queries) or list(cfg.titles)
    if not queries:
        return []

    items_by_query: dict[str, list[dict[str, Any]]] = {}
    retrieved_by_query: dict[str, datetime] = {}
    todo: list[str] = []
    for query in queries:
        entry = read_google_jobs_cache_entry(cfg, query)
        if entry is None:
            todo.append(query)
            continue
        items, saved_at = entry
        items_by_query[query] = items
        retrieved_by_query[query] = saved_at
        notify(f"    [google_jobs] {query}: {len(items)} cached")
        if on_query:
            on_query()

    if todo:
        if paths is None:
            notify(
                "    [google_jobs] browser helper missing - expected "
                "vendor/google-scraper/jobs_batch.py and its .venv312"
            )
            return []
        python, script = paths
        fresh, _ = run_google_jobs_helper(
            python, script, cfg, todo, on_query, notify
        )
        fresh_stamp = now_utc()
        for query, items in fresh.items():
            items_by_query[query] = items
            retrieved_by_query[query] = fresh_stamp
            # Cache every query that finished, even when a later query hit a
            # wall or the helper timed out - otherwise a warm run repeats them.
            write_google_jobs_cache(cfg, query, items)

    jobs: list[Job] = []
    seen: set[str] = set()
    for query in queries:
        page = f"https://www.google.com/search?q={quote(query)}&udm=8"
        retrieved = retrieved_by_query.get(query) or now_utc()
        for item in items_by_query.get(query, []):
            job = google_jobs_result_to_job(item, page, retrieved)
            if job is None or job.job_id in seen:
                continue
            seen.add(job.job_id)
            jobs.append(job)
    return jobs


def parse_google_records(body: str) -> list[Any]:
    """Extract the job records from the Google Careers 'ds:1' payload."""
    marker = re.search(r"AF_initDataCallback\(\{key: 'ds:1'.*?data:\s*", body, re.S)
    if not marker:
        return []
    array = extract_balanced_array(body, marker.end())
    if not array:
        return []
    try:
        data = json.loads(array)
    except json.JSONDecodeError:
        return []
    if not isinstance(data, list) or not data:
        return []
    first = data[0]
    return first if isinstance(first, list) else []


def extract_balanced_array(text: str, start: int) -> str | None:
    depth = 0
    index = start
    in_string = False
    escaped = False
    while index < len(text):
        char = text[index]
        if in_string:
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == '"':
                in_string = False
        else:
            if char == '"':
                in_string = True
            elif char in "[{":
                depth += 1
            elif char in "]}":
                depth -= 1
                if depth == 0:
                    return text[start:index + 1]
        index += 1
    return None


def enrich_and_filter(jobs: list[Job], cfg: Config) -> tuple[list[Job], dict[str, int]]:
    stats = {
        "scraped": len(jobs),
        "no_title_match": 0,
        "no_location_match": 0,
        "us_location": 0,
        "too_senior": 0,
        "too_old": 0,
        "kept": 0,
    }
    kept: list[Job] = []
    for job in jobs:
        title_hit = next((t for t in cfg.titles if matches_keyword(job.title, t)), "")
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
        if not INDIA_RE.search(raw_location) and (
            country == "United States" or US_LOCATION_RE.search(raw_location)
        ):
            stats["us_location"] += 1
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
        if not location_hit and country.lower() == "india" and any(
            matches_keyword(loc, "india") for loc in allowed_locations
        ):
            location_hit = "India"
        if not location_hit:
            stats["no_location_match"] += 1
            if cfg.require_location_match:
                continue
        job.matched_title = title_hit
        job.matched_location = location_hit
        job.level = detect_level(job.title, job.description)
        # Entry-level only.  The years check has to run on the full description,
        # so it happens before the text is truncated to description_limit.
        years = required_years(job.description)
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
        elif max_age and job.site == "google_jobs":
            # Google's panel only offers day/week server-side, so the week
            # window is narrowed here.  An undated card cannot be proven to be
            # inside the strict window, unless its chip says it is brand new.
            fresh_chip = re.search(
                r"just posted|posted today|\btoday\b|\bnow\b",
                job.source_posted_text or "",
                re.IGNORECASE,
            )
            if not fresh_chip:
                stats["too_old"] += 1
                continue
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
        else:
            key = (job.site, job.job_id or job.title)
        if key in seen:
            continue
        seen.add(key)
        unique.append(job)
    return unique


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
    """Entry-level India / remote-India postings the title filter rejected.

    The main output needs the title to match a keyword.  A role such as
    "Fullstack Engineer, Pune" is still worth seeing, so it lands here instead
    - but only if it is entry level: senior, lead, mid-level and roles asking
    for more than ``MAX_YEARS`` are left out entirely.
    """
    candidates: list[Job] = []
    for jobs in fetched_by_site.values():
        for job in jobs:
            raw = job.location_raw or ""
            hint = getattr(job, "country_hint", "") or ""
            # Cheap regex gate first: running the full country/city parser over
            # 20k+ postings would cost seconds for rows that cannot qualify.
            if not (INDIA_RE.search(raw) or REMOTE_RE.search(raw) or INDIA_RE.search(hint)):
                continue
            country, city = parse_location(
                raw, hint, getattr(job, "city_hint", "") or ""
            )
            if not is_india_or_remote(country, raw):
                continue
            # Same cutoff as enrich_and_filter, so the two cannot disagree.
            max_age = cfg.max_age_days_for(job.site)
            if max_age and job.posted_at_utc:
                posted = parse_iso(job.posted_at_utc)
                if posted and posted < now_utc() - timedelta(days=max_age):
                    continue
            job.country = country
            job.city = city
            job.level = detect_level(job.title, job.description)
            # Non-technical roles and freelance gigs stay out, same as the main
            # list.
            if EXCLUDE_TITLE_RE.search(job.title):
                continue
            # Entry level only - a senior posting is not useful to review here.
            years = required_years(job.description)
            if cfg.skip_senior and (
                job.level in {"Senior", "Lead", "Mid-Level"}
                or SENIOR_TITLE_RE.search(job.title)
                or (years is not None and years > cfg.max_years)
            ):
                continue
            # Anything whose title matches is already in the main list.
            if any(matches_keyword(job.title, t) for t in cfg.titles):
                continue
            candidates.append(job)
    seen: set[str] = set()
    unique: list[Job] = []
    for job in candidates:
        key = (
            (job.apply_url or "").strip().lower()
            or (job.job_url or "").strip().lower()
            or job.title
        )
        if key in seen:
            continue
        seen.add(key)
        unique.append(job)
    unique.sort(key=lambda job: job.posted_date or "", reverse=True)
    return unique


# --------------------------------------------------------------------------- #
# Writers
# --------------------------------------------------------------------------- #
def write_csv(path: Path, jobs: list[Job]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=CSV_COLUMNS, extrasaction="ignore")
        writer.writeheader()
        for job in jobs:
            writer.writerow(job.as_row())


APPLY_LIST_COLUMNS = [
    "POSTED",
    "ROLE",
    "COMPANY",
    "LEVEL",
    "CITY",
    "APPLY URL",
]

def write_apply_list(path: Path, jobs: list[Job]) -> Path:
    """Write a compact, apply-first list of every job with an apply link."""
    rows = [job for job in jobs if (job.apply_url or "").strip()]
    rows.sort(key=lambda job: job.posted_date or "", reverse=True)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.writer(handle)
        writer.writerow(APPLY_LIST_COLUMNS)
        for job in rows:
            writer.writerow([
                job.posted_date,
                job.title,
                job.company,
                job.level,
                job.city,
                job.apply_url,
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

    google_apply_rows = [
        job
        for job in jobs
        if job.site == "google_jobs" and is_google_url(job.apply_url or "")
    ]
    report.add(
        "Google Jobs apply links",
        not google_apply_rows,
        f"{len(google_apply_rows)} google_jobs row(s) still point at a Google "
        "panel/goto URL instead of an employer",
        fatal=bool(google_apply_rows),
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
    google_limit = cfg.google_jobs_max_age_days
    if board_limit or google_limit:
        stale = 0
        stale_google = 0
        undated = 0
        for job in jobs:
            limit = cfg.max_age_days_for(job.site)
            if not limit:
                continue
            posted = parse_iso(job.posted_at_utc)
            if posted is None:
                undated += 1
            elif posted < now_utc() - timedelta(days=limit):
                if job.site == "google_jobs":
                    stale_google += 1
                else:
                    stale += 1
        report.add(
            f"Freshness (boards <= {board_limit}d, google_jobs <= {google_limit}d)",
            stale == 0 and stale_google == 0,
            f"{stale} board row(s) older than {board_limit} days, "
            f"{stale_google} google_jobs row(s) older than {google_limit} days, "
            f"{undated} without a date",
            fatal=stale > 0 or stale_google > 0,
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
    if site == "google":
        return "https://www.google.com/about/careers/applications/jobs/results/"
    return ""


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
    if boards.get("google") is not None and "google" in boards:
        # Google Careers is queried by title keyword rather than by board.
        probes.append(probe_url_for("google", ""))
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
        elif name in {"DESCRIPTION", "LOCATION (RAW)"}:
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
        help="Comma separated sites: greenhouse,lever,ashby,workday,google,google_jobs",
    )
    parser.add_argument("--no-discovery", action="store_true", help="Do not run any web search")
    parser.add_argument(
        "--refresh-search",
        action="store_true",
        help="Ignore the cached search results and spend SerpAPI credits",
    )
    parser.add_argument("--no-google", action="store_true", help="Skip Google Careers")
    parser.add_argument(
        "--no-google-jobs",
        action="store_true",
        help="Skip Google's jobs panel (the local google-scraper service)",
    )
    parser.add_argument(
        "--google-jobs-url",
        help="Base URL of the google-scraper service (default: http://127.0.0.1:8000)",
    )
    parser.add_argument(
        "--google-jobs-mode",
        choices=("browser", "service"),
        help="browser = render the jobs panel locally (default); "
        "service = use the local google-scraper /jobs API",
    )
    parser.add_argument(
        "--no-google-jobs-cache",
        action="store_true",
        help="Re-render every Google jobs query instead of replaying <12h old results",
    )
    parser.add_argument("--max-boards", type=int, help="Max boards per site")
    parser.add_argument("--delay", type=float, help="Seconds between HTTP requests")
    parser.add_argument(
        "--workers", type=int, help="Boards/requests to fetch concurrently (default 8)"
    )
    parser.add_argument(
        "--no-raw-cache",
        action="store_true",
        help="Re-fetch every board instead of replaying the cached responses",
    )
    parser.add_argument(
        "--no-robots-check",
        action="store_true",
        help="Skip the advisory robots.txt check",
    )
    parser.add_argument("--quick", action="store_true", help="Fast smoke test")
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
    budget = SerpApiBudget(
        cfg.serpapi_usage_file, cfg.serpapi_weekly_limit, cfg.serpapi_max_searches
    )
    cache = SearchCache(cfg.search_cache_file, cfg.search_cache_hours)

    # 1. Board discovery -----------------------------------------------------
    discovered: dict[str, list[str]] = {site: [] for site in cfg.sites}
    notes: list[str] = []
    board_sites = any(
        site in cfg.sites for site in ("greenhouse", "lever", "ashby", "workday")
    )
    if cfg.search_provider != "none" and board_sites:
        console.rule("[1/4] Discovering boards via search")
        discovered, notes = discover_boards(client, cfg, budget, cache)
        for site, boards in discovered.items():
            console.print(f"    {site:11} {len(boards)} boards discovered")
        if cfg.serpapi_key:
            console.print(
                f"    [yellow]SerpAPI:[/yellow] {budget.spent_this_run} search(es) used this run, "
                f"{budget.remaining_week()}/{cfg.serpapi_weekly_limit} left this week, "
                f"{cache.hits} served from cache"
            )
            budget.save()
            cache.save()
    elif cfg.search_provider != "none":
        console.rule("[1/4] Discovery skipped - no board sites enabled")
        notes.append("Search discovery skipped (no board sites enabled).")
    else:
        console.rule("[1/4] Discovery disabled - using cached board list only")
        notes.append("Search discovery disabled.")

    # 2. Board list ----------------------------------------------------------
    boards = load_boards_file(cfg.boards_file, cfg)
    for site in cfg.sites:
        boards.setdefault(site, [])
        # Discovered boards first (they are current), then the seed list and
        # the accumulated cache fill the remaining budget.
        merged = list(dict.fromkeys(discovered.get(site, []) + boards[site]))
        # The cache keeps every board it has ever seen so the pool grows over
        # time; the per-site cap only limits what this run actually scrapes.
        boards[site] = merged
    if cfg.persist_boards:
        save_boards_file(cfg.boards_file, boards)
        console.print(
            f"    Board cache: {cfg.boards_file} "
            f"({sum(len(v) for v in boards.values())} boards)"
        )

    # If a board has been scanned in the past 3 runs, skip it for at least the
    # next 2 runs (cool-down). We look back through run history.
    def _should_skip_board(site: str, board: str, hist: RunHistory) -> bool:
        if site in ("google", "google_jobs"):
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
        if seen_count >= 3:
            return True
        return False

    scrape_lists = {}
    for site in cfg.sites:
        if site in ("google", "google_jobs"):
            scrape_lists[site] = boards.get(site, [])[: cfg.max_boards_per_site]
            continue
        candidates = boards.get(site, [])
        filtered = []
        for board in candidates:
            if _should_skip_board(site, board, history):
                continue
            filtered.append(board)
            if len(filtered) >= cfg.max_boards_per_site:
                break
        scrape_lists[site] = filtered

    # 3. Scrape --------------------------------------------------------------
    fetchers = {
        "greenhouse": lambda board: fetch_greenhouse(client, board),
        "lever": lambda board: fetch_lever(client, board),
        "ashby": lambda board: fetch_ashby(client, board),
        "workday": lambda board: fetch_workday(client, board, cfg),
    }
    total_units = sum(
        len(scrape_lists.get(site, []))
        for site in cfg.sites
        if site not in ("google", "google_jobs")
    )
    google_queries = (len(cfg.titles) + 1) if (cfg.google_careers and "google" in cfg.sites) else 0
    total_units += google_queries
    google_jobs_queries = (
        (len(cfg.google_jobs_queries) or len(cfg.titles))
        if (cfg.google_jobs and "google_jobs" in cfg.sites)
        else 0
    )
    total_units += google_jobs_queries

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
            if site not in ("google", "google_jobs")
            for board in scrape_lists.get(site, [])
        ]
        collected_by_site: dict[str, list[Job]] = {
            site: [] for site in cfg.sites if site not in ("google", "google_jobs")
        }
        if board_tasks:
            with ThreadPoolExecutor(
                max_workers=max(1, min(cfg.workers, len(board_tasks)))
            ) as pool:
                future_to_board = {
                    pool.submit(fetchers[site], board): (site, board)
                    for site, board in board_tasks
                }
                for future in as_completed(future_to_board):
                    site, board = future_to_board[future]
                    try:
                        collected_by_site[site].extend(future.result())
                    except Exception as exc:  # noqa: BLE001
                        progress.console.print(
                            f"    [red]{site}[/red] {board}: {exc}", markup=True
                        )
                    progress.console.print(f"    [dim]{site:11}[/dim] {board}")
                    board_count += 1
                    estimator.advance()
                    progress.advance(task)
        fetched_by_site.update(collected_by_site)

        if cfg.google_careers and "google" in cfg.sites:
            progress.console.print("    [dim]google       google careers[/dim]")

            def on_google_query() -> None:
                nonlocal board_count
                board_count += 1
                estimator.advance()
                progress.advance(task)

            fetched_by_site["google"] = fetch_google_careers(client, cfg, on_google_query)

        if cfg.google_jobs and "google_jobs" in cfg.sites:
            progress.console.print(
                f"    [dim]google_jobs  google jobs panel ({cfg.google_jobs_mode})[/dim]"
            )

            def on_google_jobs_query() -> None:
                nonlocal board_count
                board_count += 1
                estimator.advance()
                progress.advance(task)

            notify = lambda message: progress.console.print(message, markup=False)
            if cfg.google_jobs_mode == "service":
                fetched_by_site["google_jobs"] = fetch_google_jobs(
                    client, cfg, on_google_jobs_query, notify=notify
                )
            else:
                fetched_by_site["google_jobs"] = fetch_google_jobs_browser(
                    cfg, on_google_jobs_query, notify=notify
                )

    per_site: dict[str, list[Job]] = {}
    stats_by_site: dict[str, dict[str, int]] = {}
    for site, fetched in fetched_by_site.items():
        kept, stats = enrich_and_filter(fetched, cfg)
        per_site[site] = kept
        stats_by_site[site] = stats

    # Everything India / remote-India that the strict filters threw away, kept
    # as a browsable CSV so a rejected role can still be reconsidered.
    wide_rows = build_india_remote_dump(fetched_by_site, cfg)

    # 4. Write ---------------------------------------------------------------
    console.rule("[3/4] Writing output files")
    cfg.out_dir.mkdir(parents=True, exist_ok=True)
    all_jobs: list[Job] = []
    summary: list[tuple[str, ...]] = []
    for site in sorted(per_site):
        jobs = sorted(per_site[site], key=lambda j: (j.title.lower(), j.company.lower()))
        csv_path = cfg.out_dir / f"{site}.csv"
        write_csv(csv_path, jobs)
        per_site[site] = jobs
        all_jobs.extend(jobs)
        summary.append((site, len(jobs), csv_path.name))
    all_jobs = dedupe(all_jobs)
    apply_list_path = write_apply_list(cfg.out_dir / "apply_list.csv", all_jobs)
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
        ("Search provider", cfg.search_provider),
        ("SerpAPI key present", str(bool(cfg.serpapi_key))),
        ("SerpAPI searches this run", str(budget.spent_this_run)),
        ("SerpAPI searches this week", f"{budget.used_this_week}/{cfg.serpapi_weekly_limit}"),
        ("SerpAPI cache hits this run", str(cache.hits)),
        ("HTTP requests made", str(client.request_count)),
        ("Boards scraped", str(board_count)),
        ("Boards file", str(cfg.boards_file.resolve())),
        ("Search cache file", str(cfg.search_cache_file.resolve())),
        ("Run history file", str(cfg.run_history_file.resolve())),
        ("Apply list", str(apply_list_path.resolve())),
        ("India/remote dump", f"{len(wide_rows)} rows - {wide_path.resolve()}"),
        ("India/remote dump rows", str(len(wide_rows))),
        ("Validation report", str(validation_path.resolve())),
        ("Validation status", validation.status),
        ("Freshness window - boards (days)", str(cfg.max_age_days)),
        ("Freshness window - Google Jobs (days)", str(cfg.google_jobs_max_age_days)),
        ("Search time filter", cfg.search_time_filter or "(none)"),
        ("Google Jobs", "enabled" if (cfg.google_jobs and "google_jobs" in cfg.sites) else "disabled"),
        ("Google Jobs mode", cfg.google_jobs_mode),
        ("Google Jobs service", cfg.google_jobs_url),
        ("Google Jobs location", cfg.google_jobs_location),
        ("Google Jobs queries", str(google_jobs_queries)),
        ("Raw cache hits", str(client.raw_cache.hits)),
        ("Raw cache stores", str(client.raw_cache.stores)),
        ("Raw cache directory", str(cfg.raw_cache_dir.resolve())),
        ("Sites scraped", ", ".join(cfg.sites)),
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
            f"too_senior={stats['too_senior']}, "
            f"too_old={stats['too_old']}"
        )))
    for site in sorted(boards):
        run_info.append((f"Boards - {site}", ", ".join(scrape_lists.get(site, [])) or "(none)"))

    workbook_path = cfg.out_dir / "jobs.xlsx"
    written = write_workbook(workbook_path, per_site, all_jobs, run_info, summary)

    history.record({
        "started_at": iso_utc(started),
        "finished_at": iso_utc(finished),
        "duration_seconds": round(duration, 2),
        "board_count": board_count,
        "jobs_scraped": sum(stats["scraped"] for stats in stats_by_site.values()),
        "jobs_kept": len(all_jobs),
        "sites": list(cfg.sites),
        "boards_scanned": {
            site: list(scrape_lists.get(site, []))
            for site in cfg.sites
            if site not in ("google", "google_jobs")
        },
    })

    # 5. Summary -------------------------------------------------------------
    console.rule("[4/4] Done")
    table = Table(box=box.ROUNDED, border_style="cyan", title="Results")
    table.add_column("Site", style="bold")
    table.add_column("Scraped", justify="right")
    table.add_column("Kept", justify="right")
    table.add_column("No title match", justify="right")
    table.add_column("No location match", justify="right")
    table.add_column("US roles", justify="right")
    table.add_column("Too senior", justify="right")
    table.add_column("Too old", justify="right")
    table.add_column("CSV file", min_width=22)
    for site in sorted(stats_by_site):
        stats = stats_by_site[site]
        table.add_row(
            site,
            str(stats["scraped"]),
            str(stats["kept"]),
            str(stats["no_title_match"]),
            str(stats["no_location_match"]),
            str(stats["us_location"]),
            str(stats["too_senior"]),
            str(stats["too_old"]),
            f"{site}.csv",
        )
    table.add_row("[bold]TOTAL[/bold]", "", f"[bold]{len(all_jobs)}[/bold]", "", "", "", "", "",
                  f"{written.name}")
    console.print(table)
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
    console.print(f"    Excel: {written}  (Run Info, Summary, {len(per_site)} site sheets, All Jobs)")
    console.print(f"    Apply list: {apply_list_path}")
    console.print(
        f"    India/remote dump (boards {cfg.max_age_days}d / google_jobs "
        f"{cfg.google_jobs_max_age_days}d): {wide_path} ({len(wide_rows)} rows)"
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


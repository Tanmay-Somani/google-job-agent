#!/usr/bin/env python3
"""Source adapter."""
from __future__ import annotations

import json
import re
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from typing import Any
from urllib.parse import parse_qs, quote, unquote, urlparse, urlsplit, urlunsplit

from bs4 import BeautifulSoup

from cache_db import StateStore
from concurrent.futures import ThreadPoolExecutor
import requests
import time
from http_client import Client
from filters import extract_google_form_url
from models import *  # noqa: F401,F403
from scoring import DEFAULT_WEIGHTS, score_job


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



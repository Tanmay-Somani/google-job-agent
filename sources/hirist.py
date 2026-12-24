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

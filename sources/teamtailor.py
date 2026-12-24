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



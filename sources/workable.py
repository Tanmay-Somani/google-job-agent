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



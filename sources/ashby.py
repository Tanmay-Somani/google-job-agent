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



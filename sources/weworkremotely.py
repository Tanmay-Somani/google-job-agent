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



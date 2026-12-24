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



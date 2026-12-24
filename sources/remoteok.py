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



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


def fetch_breezy(client: Client, board: str) -> list[Job]:
    """Read a Breezy HR board (public JSON list)."""
    url = f"https://{board}.breezy.hr/json"
    try:
        data = client.get_json_cached(url)
    except Exception as exc:  # noqa: BLE001
        print(f"    [breezy] {board}: {exc}")
        return []
    if not isinstance(data, list):
        return []
    stamp = now_utc()
    stamp_utc, stamp_local = iso_utc(stamp), iso_local(stamp)
    source_page = f"https://{board}.breezy.hr/"
    jobs: list[Job] = []
    for item in data:
        if not isinstance(item, dict):
            continue
        location = item.get("location") or {}
        country = (location.get("country") or {}).get("name") if isinstance(location.get("country"), dict) else ""
        state = (location.get("state") or {}).get("name") if isinstance(location.get("state"), dict) else ""
        location_parts = [location.get("city"), state, country]
        if location.get("is_remote"):
            location_parts.append("Remote")
        location_raw = location.get("name") or ", ".join(
            str(part) for part in location_parts if part
        )
        posted = parse_date_any(item.get("published_date"))
        employment = item.get("type") or {}
        job_url = item.get("url") or ""
        jobs.append(Job(
            site="breezy",
            title=item.get("name", "") or "",
            company=(item.get("company") or {}).get("name") or board,
            location_raw=location_raw,
            employment_type=(
                employment.get("name", "") if isinstance(employment, dict) else str(employment)
            ),
            posted_at_utc=iso_utc(posted),
            posted_date=posted.date().isoformat() if posted else "",
            source_posted_text=item.get("published_date") or "",
            job_id=str(item.get("id") or item.get("friendly_id") or ""),
            job_url=job_url,
            apply_url=job_url,
            form_url="",
            source_page=source_page,
            description="",
            board=board,
            retrieved_at_utc=stamp_utc,
            retrieved_at_local=stamp_local,
        ))
    return jobs



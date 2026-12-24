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
            form_url=extract_google_form_url(description),
            source_page=source_page,
            description=html_to_text(description),
            board=board,
            retrieved_at_utc=stamp_utc,
            retrieved_at_local=stamp_local,
        ))
    return jobs



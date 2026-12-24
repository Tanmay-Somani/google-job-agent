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


def fetch_recruitee(client: Client, board: str) -> list[Job]:
    """Read a Recruitee board (public offers API)."""
    url = f"https://{board}.recruitee.com/api/offers/"
    try:
        data = client.get_json_cached(url)
    except Exception as exc:  # noqa: BLE001
        print(f"    [recruitee] {board}: {exc}")
        return []
    stamp = now_utc()
    stamp_utc, stamp_local = iso_utc(stamp), iso_local(stamp)
    source_page = f"https://{board}.recruitee.com/"
    jobs: list[Job] = []
    for item in data.get("offers") or []:
        location_parts: list[str] = []
        for loc in item.get("locations") or []:
            if not isinstance(loc, dict):
                continue
            name = loc.get("name") or ", ".join(
                str(part) for part in (loc.get("city"), loc.get("country")) if part
            )
            if name and name not in location_parts:
                location_parts.append(name)
        if not location_parts:
            fallback = item.get("location") or item.get("city") or ""
            if fallback:
                location_parts.append(str(fallback))
        if item.get("remote"):
            location_parts.append("Remote")
        location_raw = ", ".join(location_parts)
        posted = parse_date_any(item.get("published_at") or item.get("created_at"))
        description = "\n".join(
            str(part or "")
            for part in (item.get("description"), item.get("requirements"))
            if part
        )
        job_url = item.get("careers_url") or (
            f"https://{board}.recruitee.com/o/{item.get('slug', '')}"
        )
        apply_url = item.get("careers_apply_url") or job_url
        jobs.append(Job(
            site="recruitee",
            title=item.get("title", "") or "",
            company=item.get("company_name") or board,
            location_raw=location_raw,
            employment_type=item.get("employment_type_code", "") or "",
            posted_at_utc=iso_utc(posted),
            posted_date=posted.date().isoformat() if posted else "",
            source_posted_text=str(item.get("published_at") or item.get("created_at") or ""),
            job_id=str(item.get("id") or item.get("guid") or ""),
            job_url=job_url,
            apply_url=apply_url,
            form_url=extract_google_form_url(description),
            source_page=source_page,
            description=html_to_text(description),
            board=board,
            retrieved_at_utc=stamp_utc,
            retrieved_at_local=stamp_local,
        ))
    return jobs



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


def fetch_greenhouse(client: Client, board: str) -> list[Job]:
    url = f"https://boards-api.greenhouse.io/v1/boards/{quote(board)}/jobs?content=true"
    try:
        data = client.get_json_cached(url)
    except Exception as exc:  # noqa: BLE001
        print(f"    [greenhouse] {board}: {exc}")
        return []
    stamp = now_utc()
    stamp_utc, stamp_local = iso_utc(stamp), iso_local(stamp)
    source_page = f"https://boards.greenhouse.io/{board}"
    jobs: list[Job] = []
    for item in data.get("jobs") or []:
        location = (item.get("location") or {}).get("name", "") or ""
        job_id = str(item.get("id", ""))
        # absolute_url points at the posting; the #app anchor opens the form.
        absolute = item.get("absolute_url") or f"{source_page}/jobs/{job_id}"
        posted = parse_iso(item.get("first_published"))
        updated = parse_iso(item.get("updated_at"))
        jobs.append(Job(
            site="greenhouse",
            title=item.get("title", "") or "",
            company=item.get("company_name") or board,
            location_raw=location,
            employment_type="",
            posted_at_utc=iso_utc(posted),
            posted_date=posted.date().isoformat() if posted else "",
            updated_at_utc=iso_utc(updated),
            source_posted_text=item.get("first_published") or "",
            job_id=job_id,
            job_url=absolute,
            apply_url=f"{absolute}#app",
            form_url=extract_google_form_url(item.get("content")),
            source_page=source_page,
            description=html_to_text(item.get("content")),
            board=board,
            retrieved_at_utc=stamp_utc,
            retrieved_at_local=stamp_local,
        ))
    return jobs



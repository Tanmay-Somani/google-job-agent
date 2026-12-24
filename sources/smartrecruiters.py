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


def fetch_smartrecruiters(client: Client, board: str, cfg: Config) -> list[Job]:
    """Read a SmartRecruiters board (public postings API).

    The list endpoint carries the metadata; the per-posting endpoint carries the
    description.  Details are fetched only for titles that already match, so a
    board with 200 postings costs a handful of extra requests instead of 200.
    """
    base = f"https://api.smartrecruiters.com/v1/companies/{quote(board)}"
    try:
        data = client.get_json_cached(base + "/postings?limit=100")
    except Exception as exc:  # noqa: BLE001
        print(f"    [smartrecruiters] {board}: {exc}")
        return []
    postings = data.get("content") or []

    def title_related(title: str) -> bool:
        return any(title_matches(title, keyword) for keyword in cfg.titles)

    targets = [item for item in postings if title_related(item.get("name", "") or "")]
    targets = targets[: cfg.max_smartrecruiters_details]
    details: dict[str, dict[str, Any]] = {}

    def fetch_detail(item: dict[str, Any]) -> tuple[str, dict[str, Any]]:
        posting_id = str(item.get("id", ""))
        try:
            return posting_id, client.get_json_cached(f"{base}/postings/{posting_id}")
        except Exception as exc:  # noqa: BLE001
            print(f"    [smartrecruiters] {board} detail {posting_id}: {exc}")
            return posting_id, {}

    if targets:
        with ThreadPoolExecutor(max_workers=max(1, min(cfg.workers, len(targets)))) as pool:
            for posting_id, detail in pool.map(fetch_detail, targets):
                details[posting_id] = detail

    stamp = now_utc()
    stamp_utc, stamp_local = iso_utc(stamp), iso_local(stamp)
    source_page = f"https://jobs.smartrecruiters.com/{board}"
    jobs: list[Job] = []
    for item in postings:
        posting_id = str(item.get("id", ""))
        detail = details.get(posting_id, {})
        sections = ((detail.get("jobAd") or {}).get("sections") or {})
        description = "\n".join(
            str((section or {}).get("text") or "")
            for section in sections.values()
            if isinstance(section, dict)
        )
        location = item.get("location") or {}
        location_parts = [
            location.get("city"),
            location.get("region"),
            location.get("country"),
        ]
        if location.get("remote"):
            location_parts.append("Remote")
        location_raw = ", ".join(str(part) for part in location_parts if part)
        posted = parse_date_any(item.get("releasedDate"))
        employment = item.get("typeOfEmployment") or {}
        job_url = detail.get("postingUrl") or (
            f"https://jobs.smartrecruiters.com/{board}/{posting_id}"
        )
        apply_url = detail.get("applyUrl") or job_url
        jobs.append(Job(
            site="smartrecruiters",
            title=item.get("name", "") or "",
            company=(item.get("company") or {}).get("name") or board,
            location_raw=location_raw,
            employment_type=(
                employment.get("label", "") if isinstance(employment, dict) else str(employment)
            ),
            posted_at_utc=iso_utc(posted),
            posted_date=posted.date().isoformat() if posted else "",
            source_posted_text=item.get("releasedDate") or "",
            job_id=posting_id,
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



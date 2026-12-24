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


def jibe_host(board: str) -> str:
    """Normalise a Jibe board key to its host.

    A Jibe career site is a custom domain such as ``jobs.keysight.com``.  The
    board key is stored as that host, so a pasted careers URL works too.
    """
    text = (board or "").strip()
    if "://" in text:
        text = urlparse(text).netloc or text
    return text.strip("/").lower()




def fetch_jibe(client: Client, board: str, cfg: Config) -> list[Job]:
    """Read a Jibe career site through its public ``/api/jobs`` endpoint.

    Jibe (now part of iCIMS) powers the custom-domain career sites used by many
    enterprises.  The front-end calls ``https://{host}/api/jobs`` for every
    listing, and that JSON includes the full description, location, posted date
    and the employer's own ``apply_url``.  Rows come back in 100-job pages.
    """
    host = jibe_host(board)
    if not host:
        return []
    page_size = 100
    max_jobs = max(0, cfg.max_jibe_jobs) or 100
    source_page = f"https://{host}/jobs"

    def collect(query: str) -> tuple[list[dict[str, Any]], str]:
        """Page the API, returning the parsed rows and a page-1 error (if any)."""
        rows: list[dict[str, Any]] = []
        seen: set[str] = set()
        error = ""
        page = 1
        total = 0
        while len(rows) < max_jobs and page <= 50:
            url = f"https://{host}/api/jobs?limit={page_size}&page={page}{query}"
            try:
                data = client.get_json_cached(url)
            except Exception as exc:  # noqa: BLE001
                if page == 1:
                    error = str(exc)
                break
            if not isinstance(data, dict):
                break
            batch = data.get("jobs") or []
            if not isinstance(batch, list) or not batch:
                break
            total = total or int(data.get("totalCount") or 0)
            for item in batch:
                body = item.get("data") if isinstance(item, dict) else None
                if not isinstance(body, dict):
                    continue
                key = str(body.get("req_id") or body.get("slug") or "")
                if key and key in seen:
                    continue
                if key:
                    seen.add(key)
                rows.append(body)
                if len(rows) >= max_jobs:
                    break
            if total and len(rows) >= total:
                break
            if len(batch) < page_size:
                break
            page += 1
        return rows, error

    # Ask the API for one country up front when the run is India-only.  The
    # per-row location filter runs later anyway, but narrowing the request
    # means the row cap cannot cut Indian roles off a large global board.
    queries = ["&country=India"] if cfg.india_only else [""]
    # US visa-friendly mode needs US rows too, so after the India pass add an
    # unfiltered pass and merge the two by req_id/slug.
    if cfg.india_only and cfg.us_visa_friendly:
        queries.append("")
    raw: list[dict[str, Any]] = []
    merged_keys: set[str] = set()
    error = ""
    for query in queries:
        batch, batch_error = collect(query)
        if batch_error and query:
            # A tenant that ignores ?country= should still be scraped normally.
            batch, batch_error = collect("")
        if batch_error and not batch:
            error = batch_error
        for body in batch:
            key = str(body.get("req_id") or body.get("slug") or "")
            if key and key in merged_keys:
                continue
            if key:
                merged_keys.add(key)
            raw.append(body)
    if error and not raw:
        print(f"    [jibe] {host}: {error}")

    stamp = now_utc()
    stamp_utc, stamp_local = iso_utc(stamp), iso_local(stamp)
    jobs: list[Job] = []
    for body in raw:
        posted_text = str(body.get("posted_date") or "")
        posted = parse_date_any(posted_text.replace("+0000", "+00:00"))
        updated = parse_date_any(
            str(body.get("update_date") or "").replace("+0000", "+00:00")
        )
        location_raw = body.get("full_location") or body.get("short_location") or ""
        if not location_raw:
            location_parts = [
                body.get("city"),
                body.get("state"),
                body.get("country"),
            ]
            location_raw = ", ".join(str(part) for part in location_parts if part)
        remote_flag = body.get("tags2") or []
        if isinstance(remote_flag, str):
            remote_flag = [remote_flag]
        if body.get("location_type") == "ANY" or any(
            str(flag).strip().lower() == "yes" for flag in remote_flag
        ):
            location_raw = f"{location_raw}, Remote".strip(", ")
        tags = body.get("tags1") or []
        if isinstance(tags, str):
            tags = [tags]
        employment = ", ".join(str(tag) for tag in tags if tag)
        job_id = str(body.get("req_id") or body.get("slug") or "")
        meta = body.get("meta_data") or {}
        job_url = (
            (meta.get("canonical_url") if isinstance(meta, dict) else "")
            or f"https://{host}/jobs/{body.get('slug') or job_id}"
            f"?lang={body.get('language') or 'en-us'}"
        )
        apply_url = body.get("apply_url") or job_url
        description = html_to_text(body.get("description"))
        if not description:
            description = html_to_text(
                " ".join(
                    str(body.get(field) or "")
                    for field in ("qualifications", "responsibilities")
                )
            )
        jobs.append(Job(
            site="jibe",
            title=body.get("title", "") or "",
            company=body.get("hiring_organization") or host,
            location_raw=location_raw,
            employment_type=employment,
            posted_at_utc=iso_utc(posted),
            posted_date=posted.date().isoformat() if posted else "",
            updated_at_utc=iso_utc(updated),
            source_posted_text=posted_text,
            job_id=job_id,
            job_url=job_url,
            apply_url=apply_url,
            form_url=extract_google_form_url(
                " ".join(
                    str(body.get(field) or "")
                    for field in ("description", "qualifications", "responsibilities")
                )
            ),
            source_page=source_page,
            description=description,
            country_hint=str(body.get("country") or ""),
            city_hint=str(body.get("city") or ""),
            board=host,
            retrieved_at_utc=stamp_utc,
            retrieved_at_local=stamp_local,
        ))
    return jobs



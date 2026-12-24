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


def fetch_workday(client: Client, board: str, cfg: Config) -> list[Job]:
    """Read a Workday board via its public cxs API.

    The ``/wday/cxs/{tenant}/{site}/jobs`` path is the only supported shape:
    dropping ``cxs`` yields a 404/422.  A 422 means the tenant is on a
    different ``wdN`` data centre (or was retired), and every term fails the
    same way, so the board is reported once instead of once per keyword.
    """
    if "/" not in board:
        return []
    host, site = board.split("/", 1)
    tenant = host.split(".")[0]
    base = f"https://{host}/wday/cxs/{tenant}/{site}"
    source_page = f"https://{host}/{site}"

    postings: dict[str, dict[str, Any]] = {}
    # Workday's searchText is a fuzzy substring match, so short tokens work
    # better than the full title list.  Searching every title keyword cost 34
    # requests per board; these cover the same ground in nine.
    terms = list(cfg.workday_terms) or list(cfg.titles)
    for term in terms:
        if len(postings) >= cfg.max_workday_details:
            break
        # Workday rejects limit > 20 with a 400.
        payload = {"appliedFacets": {}, "limit": 20, "offset": 0, "searchText": term}
        try:
            data = client.post_json_cached(base + "/jobs", payload)
        except requests.HTTPError as exc:
            status = exc.response.status_code if exc.response is not None else 0
            if status in WORKDAY_DEAD_STATUSES:
                # 404 = unknown site slug, 422 = wrong data centre or retired
                # tenant, 403 = blocked.  Raise so the board is recorded as
                # failed/disabled instead of looking like a healthy empty board.
                reason = WORKDAY_STATUS_REASONS.get(status, "rejected")
                raise RuntimeError(f"unavailable ({status} - {reason})")
            print(f"    [workday] {board} search {term!r}: {exc}")
            continue
        except Exception as exc:  # noqa: BLE001
            print(f"    [workday] {board} search {term!r}: {exc}")
            continue
        for posting in data.get("jobPostings") or []:
            path = posting.get("externalPath")
            if path:
                postings.setdefault(path, posting)

    # Only pay for a detail request when the listing title already matches a
    # target keyword - the final filter would drop the rest anyway.
    def title_related(title: str) -> bool:
        return any(title_matches(title, keyword) for keyword in cfg.titles)

    stamp = now_utc()
    stamp_utc, stamp_local = iso_utc(stamp), iso_local(stamp)
    jobs: list[Job] = []
    # The cap is on detail requests, not on postings scanned.
    related = [
        (path, posting)
        for path, posting in postings.items()
        if title_related(posting.get("title", "") or "")
    ][: cfg.max_workday_details]

    def fetch_detail(item: tuple[str, dict[str, Any]]) -> tuple[str, dict[str, Any], dict[str, Any] | None, str]:
        path, posting = item
        last_exc: Exception | None = None
        for attempt in range(2):
            try:
                detail = client.get_json_cached(base + path).get("jobPostingInfo", {}) or {}
                return path, posting, detail, ""
            except Exception as exc:  # noqa: BLE001
                last_exc = exc
                if attempt == 0:
                    time.sleep(0.4)
        error = str(last_exc or "detail fetch failed")
        note = getattr(client, "note_detail_failure", None)
        if note is not None:
            note(error)
        return path, posting, None, error

    details: list[tuple[str, dict[str, Any], dict[str, Any], str]] = []
    if related:
        # Detail pages are independent, so fetch them concurrently instead of
        # paying one round trip per posting.
        with ThreadPoolExecutor(
            max_workers=max(1, min(cfg.workers, len(related)))
        ) as pool:
            details = list(pool.map(fetch_detail, related))

    detail_errors = [err for _, _, detail, err in details if detail is None and err]
    if detail_errors:
        sample = detail_errors[0]
        extra = f" (+{len(detail_errors) - 1} more)" if len(detail_errors) > 1 else ""
        print(f"    [workday] {board}: {len(detail_errors)} detail fetch(es) failed{extra}: {sample}")

    for path, posting, detail, _err in details:
        if detail is None:
            detail = {}
        country_hint = ""
        country_block = detail.get("country") or {}
        if isinstance(country_block, dict):
            country_hint = country_block.get("alpha2Code", "") or country_block.get("descriptor", "")
        requisition = detail.get("jobRequisitionLocation") or {}
        if not country_hint and isinstance(requisition, dict):
            nested = requisition.get("country") or {}
            if isinstance(nested, dict):
                country_hint = nested.get("alpha2Code", "") or nested.get("descriptor", "")

        posted_text = detail.get("postedOn") or posting.get("postedOn") or ""
        posted = parse_iso(detail.get("startDate"))
        if posted is None:
            posted = relative_posted_to_datetime(posted_text, stamp)
        if posted is None:
            posted = relative_posted_to_datetime(posting.get("postedOn"), stamp)

        city_hint = detail.get("location") or posting.get("locationsText") or ""
        location_raw = ", ".join(
            part for part in [city_hint, country_hint] if part
        )
        if not location_raw:
            location_raw = posting.get("locationsText", "") or ""

        job_link = detail.get("externalUrl") or f"{source_page}{path}"

        jobs.append(Job(
            site="workday",
            title=detail.get("title") or posting.get("title", "") or "",
            company=(detail.get("hiringOrganization", {}) or {}).get("name", "")
            or detail.get("companyDescription", "") or board.split("/")[0],
            location_raw=location_raw,
            employment_type=detail.get("timeType") or posting.get("timeType", "") or "",
            posted_at_utc=iso_utc(posted),
            posted_date=posted.date().isoformat() if posted else "",
            source_posted_text=str(posted_text),
            job_id=str(detail.get("jobReqId") or detail.get("jobPostingId") or path),
            job_url=job_link,
            apply_url=job_link.rstrip("/") + "/apply",
            form_url=extract_google_form_url(detail.get("jobDescription")),
            source_page=source_page,
            description=html_to_text(detail.get("jobDescription")),
            country_hint=country_hint,
            city_hint=city_hint,
            board=board,
            retrieved_at_utc=stamp_utc,
            retrieved_at_local=stamp_local,
        ))
    return jobs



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


def _title_has(title: str, keyword: str) -> bool:
    """Whole-word/phrase match so "AI" does not fire on "Data Engineer"."""
    return re.search(
        rf"(?<![a-z0-9]){re.escape(keyword)}(?![a-z0-9])", title.lower()
    ) is not None




def cutshort_slugs(titles: list[str], limit: int) -> list[str]:
    """Pick the Cutshort category pages that cover the configured titles."""
    limit = max(1, limit)
    chosen: list[str] = []
    for title in titles:
        for keywords, slug in CUTSHORT_SLUG_RULES:
            if slug in chosen:
                continue
            if any(_title_has(title, keyword) for keyword in keywords):
                chosen.append(slug)
                if len(chosen) >= limit:
                    return chosen
    if not chosen:
        chosen = list(CUTSHORT_DEFAULT_SLUGS)
    return chosen[:limit]




def _cutshort_next_data(body: str) -> dict[str, Any]:
    match = re.search(
        r'<script id="__NEXT_DATA__"[^>]*>(.*?)</script>', body, re.DOTALL
    )
    if not match:
        return {}
    try:
        data = json.loads(match.group(1))
    except json.JSONDecodeError:
        return {}
    return data if isinstance(data, dict) else {}




def _mongo_object_id_to_datetime(value: str) -> datetime | None:
    """Cutshort ids are Mongo ObjectIds; the first 4 bytes are a timestamp."""
    try:
        return epoch_to_utc(int((value or "")[:8], 16))
    except (TypeError, ValueError):
        return None




def fetch_cutshort(
    client: Client, board: str = "feed", cfg: Config | None = None
) -> list[Job]:
    """Read Cutshort's server-rendered category listing pages.

    Cutshort is an India-only platform.  Each page embeds 50 jobs in its
    Next.js ``__NEXT_DATA__`` payload, including location, skills, experience,
    salary and a posted date.  Every row is tagged ``IN``.
    """
    del board
    cfg = cfg or client.cfg
    slugs = cutshort_slugs(
        cfg.query_titles or cfg.titles, cfg.max_cutshort_pages
    )
    stamp = now_utc()
    stamp_utc, stamp_local = iso_utc(stamp), iso_local(stamp)
    jobs: list[Job] = []
    seen_ids: set[str] = set()

    for slug in slugs:
        url = CUTSHORT_LISTING_URL.format(slug=slug)
        try:
            body = client.get_text(url)
        except Exception as exc:  # noqa: BLE001
            print(f"    [cutshort] {slug}: {exc}")
            continue
        data = _cutshort_next_data(body)
        try:
            page_data = (
                data["props"]["pageProps"]["dehydratedState"]
                ["queries"][0]["state"]["data"]["data"]["pageData"]
            )
        except (KeyError, IndexError, TypeError):
            print(f"    [cutshort] {slug}: no embedded job list")
            continue

        for item in page_data.get("jobs") or []:
            if not isinstance(item, dict):
                continue
            job_id = str(item.get("_id") or "")
            if not job_id or job_id in seen_ids:
                continue
            seen_ids.add(job_id)
            facts = item.get("jobFactSummary") or {}
            title = (
                item.get("headline") or facts.get("roleTitle") or ""
            ).strip()
            if not title:
                continue
            company_details = item.get("companyDetails") or {}
            company = (company_details.get("name") or "").strip()

            locations = [
                str(location) for location in item.get("locations") or []
                if location
            ]
            if not locations:
                fact_location = str(facts.get("locations") or "").strip()
                if fact_location:
                    locations = [fact_location]
            location_raw = (
                f"{', '.join(locations)}, India" if locations else "India"
            )

            employment_parts = [
                str(role).replace("_", " ")
                for role in item.get("roleTypes") or [] if role
            ]
            remote = str(item.get("remoteType") or "")
            if remote == "remote_only":
                employment_parts.append("Remote")
            elif remote == "remote_not_okay":
                employment_parts.append("On-site")
            elif remote:
                employment_parts.append(remote.replace("_", " ").title())
            employment = ", ".join(dict.fromkeys(employment_parts))

            skills = [
                str(skill) for skill in item.get("allSkills") or [] if skill
            ]
            experience = str(facts.get("experience") or "").strip()
            salary = (
                item.get("salaryRangeText") or facts.get("salary") or ""
            ).strip()
            description = "\n".join(
                part for part in (
                    html_to_text(item.get("sanitizedComment") or ""),
                    f"Experience: {experience}" if experience else "",
                    f"Salary: {salary}" if salary else "",
                    f"Skills: {', '.join(skills)}" if skills else "",
                ) if part
            )

            posted_text = str(facts.get("postedDate") or "")
            posted = parse_date_any(posted_text) or _mongo_object_id_to_datetime(
                job_id
            )
            job_url = item.get("publicUrl") or ""
            jobs.append(Job(
                site="cutshort",
                title=title,
                company=company,
                location_raw=location_raw,
                employment_type=employment,
                posted_at_utc=iso_utc(posted),
                posted_date=posted.date().isoformat() if posted else "",
                source_posted_text=(
                    facts.get("postedDateLabel") or posted_text
                ),
                job_id=job_id,
                job_url=job_url,
                apply_url=job_url,
                form_url="",
                source_page=url,
                description=description,
                country_hint="IN",
                board="feed",
                retrieved_at_utc=stamp_utc,
                retrieved_at_local=stamp_local,
            ))
    return jobs









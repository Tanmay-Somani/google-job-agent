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


def _internshala_slug(term: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", (term or "").lower()).strip("-")




def _node_text(node: Any) -> str:
    return node.get_text(" ", strip=True) if node else ""




def fetch_internshala(
    client: Client, board: str = "feed", cfg: Config | None = None
) -> list[Job]:
    """Scrape Internshala's public keyword listing pages.

    Internshala has no public JSON API, so this reads the server-rendered HTML
    card list.  It is India-only by nature, which is why every row carries an
    ``IN`` country hint.  Only the first page of each keyword is fetched:
    robots.txt disallows query strings, so ``?page=`` pagination is off limits.
    """
    del board
    cfg = cfg or client.cfg
    terms = list(
        dict.fromkeys(term for term in (cfg.query_titles or cfg.titles) if term)
    )[: max(1, cfg.max_internshala_queries)]
    stamp = now_utc()
    stamp_utc, stamp_local = iso_utc(stamp), iso_local(stamp)
    jobs: list[Job] = []
    seen_ids: set[str] = set()

    for term, listing in [(t, l) for t in terms for l in INTERNSHALA_LISTINGS]:
        slug = _internshala_slug(term)
        if not slug:
            continue
        url = listing.format(slug=slug)
        try:
            body = client.get_text(url)
        except Exception as exc:  # noqa: BLE001
            print(f"    [internshala] {term}: {exc}")
            continue
        try:
            soup = BeautifulSoup(body, "html.parser")
        except Exception as exc:  # noqa: BLE001
            print(f"    [internshala] {term}: cannot parse HTML: {exc}")
            continue

        for card in soup.select("div.individual_internship"):
            href = (card.get("data-href") or "").strip()
            title = _node_text(card.select_one(".job-internship-name a"))
            if not href or not title:
                continue
            job_id = (card.get("internshipid") or "").strip()
            if not job_id:
                job_id = href.rstrip("/").rsplit("-", 1)[-1]
            if job_id in seen_ids:
                continue
            seen_ids.add(job_id)

            locations = [
                _node_text(anchor)
                for anchor in card.select(".locations a")
                if _node_text(anchor)
            ]
            # Internshala only lists Indian roles; make that explicit so the
            # India-only gate never has to guess.
            location_raw = ", ".join(locations) + ", India" if locations else "India"
            employment = (card.get("employment_type") or "").strip()
            status = " ".join(
                _node_text(span) for span in card.select(".status-li span")
            ).strip()
            if not employment:
                employment = status
            salary = _node_text(card.select_one(".stipend")) or _node_text(
                card.select_one(".salary")
            )
            about = _node_text(card.select_one(".about_job .text"))
            skills = [
                _node_text(skill)
                for skill in card.select(".job_skills .job_skill")
                if _node_text(skill)
            ]
            description = about
            if skills:
                description = f"{description}\nSkills: {', '.join(skills)}".strip()
            if salary:
                description = f"{description}\nStipend/Salary: {salary}".strip()

            posted_text = _node_text(card.select_one(".color-labels span"))
            posted = relative_posted_to_datetime(posted_text, stamp)
            job_url = (
                INTERNSHALA_BASE + href if href.startswith("/") else href
            )
            jobs.append(Job(
                site="internshala",
                title=title,
                company=_node_text(card.select_one(".company-name")) or "Internshala",
                location_raw=location_raw,
                employment_type=employment,
                posted_at_utc=iso_utc(posted),
                posted_date=posted.date().isoformat() if posted else "",
                source_posted_text=posted_text,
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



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


_BINARY_FLIGHT_RE = re.compile(
    r'self\.__next_f\.push\(\[1,("(?:[^"\\]|\\.)*")\]\)', re.S
)


def binary_flight_text(html: str) -> str:
    """Reassemble the Next.js RSC payload embedded in a Binary page."""
    parts: list[str] = []
    for raw in _BINARY_FLIGHT_RE.findall(html or ""):
        try:
            parts.append(json.loads(raw))
        except (ValueError, TypeError):
            continue
    return "".join(parts)




def _balanced_json(text: str, start: int) -> str | None:
    """Return the JSON object starting at ``start`` (which must be ``{``)."""
    depth = 0
    in_string = False
    escaped = False
    for index in range(start, len(text)):
        char = text[index]
        if in_string:
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == '"':
                in_string = False
            continue
        if char == '"':
            in_string = True
        elif char == "{":
            depth += 1
        elif char == "}":
            depth -= 1
            if depth == 0:
                return text[start:index + 1]
    return None




def _json_object_after(text: str, key: str) -> dict[str, Any] | None:
    """The object value that follows ``"key":`` in an RSC payload."""
    marker = f'"{key}":'
    start = text.find(marker)
    if start < 0:
        return None
    brace = text.find("{", start + len(marker))
    if brace < 0:
        return None
    candidate = _balanced_json(text, brace)
    if not candidate:
        return None
    try:
        data = json.loads(candidate)
    except ValueError:
        return None
    return data if isinstance(data, dict) else None




def _json_object_containing(
    text: str, key: str, window: int = 8000
) -> dict[str, Any] | None:
    """The smallest object containing ``"key"`` (for inline RSC records)."""
    marker = f'"{key}"'
    position = text.find(marker)
    if position < 0:
        return None
    floor = max(0, position - window)
    for start in range(position, floor - 1, -1):
        if text[start] != "{":
            continue
        candidate = _balanced_json(text, start)
        if not candidate:
            continue
        try:
            data = json.loads(candidate)
        except ValueError:
            continue
        if isinstance(data, dict) and key in data:
            return data
    return None




def _binary_flight_row(text: str, reference: str) -> str:
    """Resolve an RSC text reference such as ``$48`` to its row body."""
    ref = (reference or "").strip()
    match = re.fullmatch(r"\$([0-9a-fA-F]+)", ref)
    if not match:
        return "" if ref.startswith("$") else ref
    row = re.search(
        rf"(?m)^{re.escape(match.group(1))}:T([0-9a-fA-F]+),", text
    )
    if not row:
        return ""
    length = int(row.group(1), 16)
    return text[row.end():row.end() + length]




def _binary_locations(value: Any) -> list[str]:
    """Normalise Binary's ``locations`` field to a list of real place names.

    The RSC payload sometimes serialises an absent location as the string
    ``"$undefined"`` rather than ``null``, so a bare string must not be
    iterated character by character.
    """
    if isinstance(value, str):
        text = value.strip()
        return [] if not text or text.startswith("$") else [text]
    if isinstance(value, (list, tuple)):
        cleaned: list[str] = []
        for item in value:
            text = str(item).strip()
            if text and not text.startswith("$"):
                cleaned.append(text)
        return cleaned
    return []




def fetch_binary(client: Client, board: str, cfg: Config) -> list[Job]:
    """Read a Binary (binary.so) public career page.

    Binary is a Next.js ATS: a workspace's public page lives at
    ``https://binary.so/{handle}`` and every open role is a form at
    ``https://binary.so/{identifier}``.  The page embeds its data in the RSC
    payload, so no API key or internal endpoint is needed.

    A handle that does not exist still returns HTTP 200 with a generic page,
    so a missing ``initialData`` is raised as an error: the scrape loop then
    records the board as failed instead of healthy.
    """
    handle = (board or "").strip().strip("/")
    if not handle:
        return []
    page_url = f"https://binary.so/{quote(handle)}"
    try:
        html = client.get_text_cached(page_url)
    except Exception as exc:  # noqa: BLE001
        print(f"    [binary] {handle}: {exc}")
        return []

    initial = _json_object_after(binary_flight_text(html), "initialData")
    if not initial:
        raise ValueError(
            f"binary page has no initialData (unknown handle {handle!r})"
        )

    company = str(initial.get("pageName") or handle)
    stamp = now_utc()
    stamp_utc, stamp_local = iso_utc(stamp), iso_local(stamp)
    detail_cap = max(0, cfg.max_binary_details)
    details_fetched = 0
    jobs: list[Job] = []

    for form in initial.get("forms") or []:
        if not isinstance(form, dict):
            continue
        identifier = str(form.get("identifier") or "").strip()
        title = str(form.get("title") or "").strip()
        if not identifier or not title:
            continue

        job_url = f"https://binary.so/{quote(identifier)}"
        posted = parse_date_any(str(form.get("createdTime") or ""))
        location_raw = ", ".join(_binary_locations(form.get("locations")))
        description = ""
        status = ""

        if details_fetched < detail_cap:
            details_fetched += 1
            detail_html = ""
            try:
                detail_html = client.get_text_cached(job_url)
            except Exception as exc:  # noqa: BLE001
                # The public page already has the title and created date; a
                # failed detail fetch only costs the description.
                print(f"    [binary] {handle}/{identifier}: {exc}")
            if detail_html:
                detail_flight = binary_flight_text(detail_html)
                detail = _json_object_containing(detail_flight, "createdTimestamp")
                if detail:
                    status = str(detail.get("status") or "")
                    posted = (
                        parse_date_any(str(detail.get("publishedTimestamp") or ""))
                        or posted
                    )
                    location_raw = ", ".join(
                        _binary_locations(detail.get("locations"))
                    ) or location_raw
                    description = html_to_text(
                        _binary_flight_row(
                            detail_flight, str(detail.get("description") or "")
                        )
                    )

        if status.upper() in ("CLOSED", "ARCHIVED", "DRAFT"):
            continue

        jobs.append(Job(
            site="binary",
            title=title,
            company=company,
            location_raw=location_raw,
            posted_at_utc=iso_utc(posted),
            posted_date=posted.date().isoformat() if posted else "",
            source_posted_text=str(form.get("createdTime") or ""),
            job_id=identifier,
            job_url=job_url,
            apply_url=job_url,
            source_page=page_url,
            description=description,
            board=handle,
            retrieved_at_utc=stamp_utc,
            retrieved_at_local=stamp_local,
        ))

    return jobs



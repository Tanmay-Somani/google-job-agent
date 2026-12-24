#!/usr/bin/env python3
"""Normalization and canonical identity helpers (Phase 5).

This module is deliberately dependency-free (stdlib only) so it can be shared
by ``cache_db``, ``models``, ``filters`` and ``resolve`` without import cycles.
It provides:

* ``canonicalize_url`` - stable URL form for dedupe and fingerprints,
* ``normalize_text`` / ``normalize_compare_key`` - text cleanup,
* ``canonical_dedupe_key`` / ``dedupe_jobs`` - canonical URL + id dedupe,
* ``normalize_job_fields`` - light strip-only cleanup before filtering.
"""
from __future__ import annotations

import re
from typing import TYPE_CHECKING
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

if TYPE_CHECKING:
    from models import Job

_TRACKING_PREFIXES = ("utm_",)
_TRACKING_PARAMS = frozenset({
    "ref", "ref_src", "src", "source", "trk", "tracking",
    "fbclid", "gclid", "mc_cid", "mc_eid", "igshid",
})
_DEFAULT_PORTS = {"http": 80, "https": 443}
_TEXT_WS_RE = re.compile(r"\s+")
_COMPARE_RE = re.compile(r"[^a-z0-9]+")


def canonicalize_url(url: str) -> str:
    """Normalize a URL for dedupe: lowercase host, drop tracking params and
    fragments, strip default ports and trailing slashes, sort query keys."""
    raw = (url or "").strip()
    parts = urlsplit(raw)
    scheme = parts.scheme.lower()
    host = (parts.hostname or "").lower()
    if scheme not in _DEFAULT_PORTS or not host:
        return raw
    try:
        port = parts.port
    except ValueError:
        port = None
    netloc = host
    if port is not None and port != _DEFAULT_PORTS[scheme]:
        netloc = f"{host}:{port}"
    path = parts.path.rstrip("/") or ("/" if parts.path else "")
    query = sorted(
        (k, v) for k, v in parse_qsl(parts.query, keep_blank_values=True)
        if not _is_tracking_param(k)
    )
    return urlunsplit((scheme, netloc, path, urlencode(query), ""))


def _is_tracking_param(key: str) -> bool:
    key = key.lower()
    return key in _TRACKING_PARAMS or key.startswith(_TRACKING_PREFIXES)


def normalize_text(text: str) -> str:
    """Collapse runs of whitespace and trim the edges."""
    return _TEXT_WS_RE.sub(" ", text or "").strip()


def normalize_compare_key(text: str) -> str:
    """Lowercase alphanumeric comparison key (shared by dedupe and grouping)."""
    return _COMPARE_RE.sub(" ", normalize_text(text).lower()).strip()


def canonical_dedupe_key(
    apply_url: str = "",
    form_url: str = "",
    *,
    job_url: str = "",
    site: str = "",
    job_id: str = "",
    title: str = "",
) -> str:
    """Stable identity for one posting across boards and repeated runs.

    Canonical apply/form URLs win (tracking params and casing ignored); the
    site plus job id or title is the fallback when no usable link exists.
    Returns ``""`` when there is nothing reliable to key on.
    """
    for url in (apply_url, form_url):
        canon = canonicalize_url(url)
        if canon:
            return "url:" + canon.lower()
    ident = normalize_compare_key(job_id or title)
    if not ident:
        ident = canonicalize_url(job_url).lower()
    if not ident:
        return ""
    return f"id:{(site or '').strip().lower()}|{ident}"


def dedupe_jobs(jobs: list["Job"]) -> list["Job"]:
    """Collapse duplicate rows using canonical URL/id identities.

    First seen wins, input order is preserved, and jobs are never mutated.
    Rows with no reliable identity are all kept.
    """
    seen: set[str] = set()
    unique: list["Job"] = []
    for job in jobs:
        key = canonical_dedupe_key(
            job.apply_url,
            job.form_url,
            job_url=job.job_url,
            site=job.site,
            job_id=job.job_id,
            title=job.title,
        )
        if key:
            if key in seen:
                continue
            seen.add(key)
        unique.append(job)
    return unique


def normalize_job_fields(jobs: list["Job"]) -> list["Job"]:
    """Strip whitespace on free-text fields before filtering/dedupe.

    Deliberately does not rewrite the URLs themselves so CSV output stays
    faithful to the source payload; canonical forms are used for identity only.
    """
    fields = (
        "title", "company", "location_raw", "employment_type",
        "job_id", "job_url", "apply_url", "form_url", "source_page",
        "description", "country", "city",
    )
    for job in jobs:
        for name in fields:
            value = getattr(job, name, None)
            if isinstance(value, str):
                setattr(job, name, value.strip())
    return jobs

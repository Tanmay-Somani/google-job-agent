#!/usr/bin/env python3
"""Filtering, dedupe, form detection, dump building (Phase 1 split)."""
from __future__ import annotations

import html as html_lib
import re
from datetime import timedelta
from typing import Any
from urllib.parse import parse_qs, urlparse, urlsplit, urlunsplit

from cache_db import job_fingerprint, normalize_company_key
from models import *  # noqa: F401,F403
from scoring import DEFAULT_WEIGHTS, score_job

GOOGLE_FORM_RE = re.compile(
    r"https?://(?:"
    r"forms\.gle/[^\s\"'<>]+"
    r"|(?:docs|forms)\.google\.com/forms/[^\s\"'<>]+"
    r")",
    re.IGNORECASE,
)


def is_google_form_url(url: str) -> bool:
    """True for a Google Form (forms.gle or docs.google.com/forms/...)."""
    try:
        parsed = urlparse((url or "").strip())
    except ValueError:
        return False
    if parsed.scheme not in ("http", "https"):
        return False
    host = (parsed.netloc or "").lower().split(":")[0]
    if host in ("forms.gle", "www.forms.gle"):
        return True
    if host in ("forms.google.com", "www.forms.google.com"):
        return True
    return is_google_host(host) and (parsed.path or "").lower().startswith("/forms")


def extract_google_form_url(text: str | None) -> str:
    """First Google Form URL found in text or HTML, or an empty string.

    Job descriptions are the usual place: many Indian employers publish the
    role on a board but collect applications through a Google Form linked in
    the body.  The scan runs over the raw HTML too, so an anchor whose URL is
    hidden behind link text is still found before html_to_text drops it.
    """
    if not text:
        return ""
    decoded = html_lib.unescape(text)
    for match in GOOGLE_FORM_RE.findall(decoded):
        url = match.rstrip(".,;:!?'\"<>]}).")
        url = url.replace("&amp;", "&")
        if is_google_form_url(url):
            return url
    return ""


def detect_form_url(job: Job) -> None:
    """Fill ``job.form_url`` from the row's text and prefer it when no apply link exists.

    Runs before the description is truncated, so a form link anywhere in the
    posting is still found.  When a board exposes no apply link at all, the
    form becomes the apply link instead of the row being written blank.
    """
    if not job.form_url:
        job.form_url = (
            extract_google_form_url(job.description)
            or extract_google_form_url(job.source_posted_text)
            or extract_google_form_url(job.apply_url)
        )
    if not (job.apply_url or "").strip() and job.form_url:
        job.apply_url = job.form_url


















def enrich_and_filter(jobs: list[Job], cfg: Config) -> tuple[list[Job], dict[str, int]]:
    stats = {
        "scraped": len(jobs),
        "no_title_match": 0,
        "no_location_match": 0,
        "us_location": 0,
        "non_india": 0,
        "visa_friendly_us": 0,
        "too_senior": 0,
        "too_old": 0,
        "kept": 0,
    }
    kept: list[Job] = []
    for job in jobs:
        title_hit = next((t for t in cfg.titles if title_matches(job.title, t)), "")
        if not title_hit:
            stats["no_title_match"] += 1
            continue
        # Non-technical roles never reach a candidate looking for an entry-level
        # AI / data job.
        if EXCLUDE_TITLE_RE.search(job.title):
            stats["no_title_match"] += 1
            continue
        country, city = parse_location(
            job.location_raw,
            getattr(job, "country_hint", "") or "",
            getattr(job, "city_hint", "") or "",
        )
        job.country = country
        job.city = city
        raw_location = job.location_raw or ""
        us_location = is_us_location(
            country,
            raw_location,
            getattr(job, "country_hint", "") or "",
        )
        # Strict India-only gate.  Canada, the US and global remote roles are
        # dropped here even when the location keyword list would accept them.
        # An explicit opt-in keeps US roles that look visa-friendly.
        india_proven = is_india_location(
            country,
            city,
            raw_location,
            getattr(job, "country_hint", "") or "",
            getattr(job, "city_hint", "") or "",
        )
        visa_friendly_us = False
        if cfg.india_only and not india_proven:
            if cfg.us_visa_friendly and us_location and is_visa_friendly_job(job):
                visa_friendly_us = True
                stats["visa_friendly_us"] += 1
            else:
                if us_location or country == "United States":
                    stats["us_location"] += 1
                else:
                    stats["non_india"] += 1
                continue
        # With a search matrix each title only accepts the locations that were
        # enabled for it; otherwise every title accepts every location.
        if cfg.matrix is not None:
            allowed_locations = cfg.matrix.locations_for(title_hit)
        else:
            allowed_locations = list(cfg.locations)
        location_hit = next(
            (loc for loc in allowed_locations if matches_keyword(job.location_raw, loc)), ""
        )
        # An Indian city ("Bengaluru, Karnataka") proves the country even when
        # the raw string never says "India", so treat it as an India match.
        if not location_hit and (country.lower() == "india" or india_proven) and any(
            matches_keyword(loc, "india") for loc in allowed_locations
        ):
            location_hit = "India"
        if not location_hit and visa_friendly_us:
            location_hit = "US (visa-friendly)"
        if not location_hit:
            stats["no_location_match"] += 1
            if cfg.require_location_match:
                continue
        job.matched_title = title_hit
        job.matched_location = location_hit
        job.level = detect_level(job.title, job.description)
        # Entry-level only.  The years check has to run on the full description,
        # so it happens before the text is truncated to description_limit.  The
        # title is included because some boards put the band there ("Engineer
        # (2-4 yrs)") and leave it out of the body.
        years = required_years(f"{job.title}\n{job.description}")
        if cfg.skip_senior and (
            job.level in {"Senior", "Lead", "Mid-Level"}
            or SENIOR_TITLE_RE.search(job.title)
            or (years is not None and years > cfg.max_years)
        ):
            stats["too_senior"] += 1
            continue
        max_age = cfg.max_age_days_for(job.site)
        if max_age and job.posted_at_utc:
            posted = parse_iso(job.posted_at_utc)
            # Same cutoff as validate_jobs uses, so the filter and the check
            # can never disagree about a posting that sits on the boundary.
            if posted and posted < now_utc() - timedelta(days=max_age):
                stats["too_old"] += 1
                continue
        detect_form_url(job)
        job.description = (job.description or "")[: cfg.description_limit]
        kept.append(job)
    stats["kept"] = len(kept)
    return kept, stats


def dedupe(jobs: list[Job]) -> list[Job]:
    """Collapse duplicate rows using canonical URL/id identities."""
    from normalize import dedupe_jobs
    return dedupe_jobs(jobs)


def company_key(company: str) -> str:
    """Normalise an employer name so case / punctuation do not split groups."""
    return normalize_company_key(company)


def best_per_company(jobs: list[Job]) -> list[Job]:
    """Keep only the highest-scoring role for each employer.

    Foundation and aggregator boards often post several near-identical roles
    under one company name.  Applying to each of them is noise, so one row per
    employer survives.  Rows without a company name are never grouped; there is
    nothing safe to group them by.
    """
    best_index: dict[str, int] = {}
    for index, job in enumerate(jobs):
        key = company_key(job.company)
        if not key:
            continue
        current = best_index.get(key)
        if current is None or job.score > jobs[current].score:
            best_index[key] = index
    return [
        job
        for index, job in enumerate(jobs)
        if not company_key(job.company)
        or best_index[company_key(job.company)] == index
    ]


def drop_republished(jobs: list[Job], store: Any) -> tuple[list[Job], list[Job]]:
    """Split out postings that reuse a company+title we have already seen.

    Internshala gives a relisted role a fresh job id each time a foundation
    reposts it, so the id-based fingerprint cannot spot the repeat.  The store
    keeps the fingerprint of the first posting that owned each company+title
    pair; a later row with the same pair but a different fingerprint is a
    relist and is returned separately so the caller can hide it.
    """
    if store is None:
        return jobs, []
    owners = store.content_owners(
        job.content_key() for job in jobs if job.content_key()
    )
    kept: list[Job] = []
    dropped: list[Job] = []
    for job in jobs:
        key = job.content_key()
        if key:
            identity = job.fingerprint or job_fingerprint(
                job.site,
                job.job_id,
                job.apply_url,
                job.job_url,
                job.title,
                job.company,
            )
            job.fingerprint = identity
            owner = owners.get(key)
            if owner and owner != identity:
                dropped.append(job)
                continue
        kept.append(job)
    return kept, dropped


def is_india_or_remote(country: str, location_raw: str) -> bool:
    """True for postings someone based in India could actually take.

    India-based rows qualify on country alone.  Remote rows only qualify when
    they also name India, so a "Remote - US" role is not counted as local.
    """
    if (country or "").strip().lower() == "india":
        return True
    text = location_raw or ""
    return bool(REMOTE_RE.search(text) and INDIA_RE.search(text))


def build_india_remote_dump(
    fetched_by_site: dict[str, list[Job]], cfg: Config
) -> list[Job]:
    """Entry-level India / remote-India (and opt-in US visa-friendly) postings.

    The main output needs the title to match a keyword.  A role such as
    "Fullstack Engineer, Pune" is still worth seeing, so it lands here instead
    - but only if it is entry level: senior, lead, mid-level and roles asking
    for more than ``MAX_YEARS`` are left out entirely.

    When ``us_visa_friendly`` is enabled, US roles that look sponsorship-friendly
    are included too, so a title the keyword list missed still surfaces.
    """
    candidates: list[Job] = []
    for jobs in fetched_by_site.values():
        for job in jobs:
            raw = job.location_raw or ""
            hint = getattr(job, "country_hint", "") or ""
            # Cheap regex gate first: running the full country/city parser over
            # 20k+ postings would cost seconds for rows that cannot qualify.
            cheap_india = bool(
                INDIA_RE.search(raw) or REMOTE_RE.search(raw) or INDIA_RE.search(hint)
            )
            cheap_us = cfg.us_visa_friendly and bool(
                US_LOCATION_RE.search(raw)
                or (hint or "").strip().lower() in {"us", "usa", "united states"}
            )
            if not cheap_india and not cheap_us:
                continue
            country, city = parse_location(
                raw, hint, getattr(job, "city_hint", "") or ""
            )
            india_ok = is_india_or_remote(country, raw)
            us_visa_ok = (
                cfg.us_visa_friendly
                and not india_ok
                and is_us_location(country, raw, hint)
                and is_visa_friendly_job(job)
            )
            if not india_ok and not us_visa_ok:
                continue
            # Same cutoff as enrich_and_filter, so the two cannot disagree.
            max_age = cfg.max_age_days_for(job.site)
            if max_age and job.posted_at_utc:
                posted = parse_iso(job.posted_at_utc)
                if posted and posted < now_utc() - timedelta(days=max_age):
                    continue
            job.country = country
            job.city = city
            detect_form_url(job)
            job.level = detect_level(job.title, job.description)
            # Non-technical roles and freelance gigs stay out, same as the main
            # list.
            if EXCLUDE_TITLE_RE.search(job.title):
                continue
            # Entry level only - a senior posting is not useful to review here.
            years = required_years(f"{job.title}\n{job.description}")
            if cfg.skip_senior and (
                job.level in {"Senior", "Lead", "Mid-Level"}
                or SENIOR_TITLE_RE.search(job.title)
                or (years is not None and years > cfg.max_years)
            ):
                continue
            # Anything whose title matches is already in the main list.
            if any(title_matches(job.title, t) for t in cfg.titles):
                continue
            candidates.append(job)
    seen: set[str] = set()
    unique: list[Job] = []
    for job in candidates:
        key = (
            (job.apply_url or "").strip().lower()
            or (job.form_url or "").strip().lower()
            or (job.job_url or "").strip().lower()
            or job.title
        )
        if key in seen:
            continue
        seen.add(key)
        unique.append(job)
    unique.sort(key=lambda job: job.posted_date or "", reverse=True)
    return unique


def score_and_sort(
    jobs: list[Job], weights: dict[str, Any] | None = None
) -> list[Job]:
    """Score every job 0-100 and sort highest first; newest wins ties."""
    weights = weights or DEFAULT_WEIGHTS
    for job in jobs:
        job.score = score_job(job, weights)
    jobs.sort(key=lambda job: job.posted_date or "", reverse=True)
    jobs.sort(key=lambda job: job.score, reverse=True)
    return jobs


# --------------------------------------------------------------------------- #
# Writers
# --------------------------------------------------------------------------- #


def is_google_host(host: str) -> bool:
    """True for google.com and its country domains (google.co.in, google.de)."""
    host = (host or "").lower().split(":")[0]
    if not host:
        return False
    if any(host == suffix or host.endswith("." + suffix) for suffix in GOOGLE_HOST_SUFFIXES):
        return True
    return bool(re.fullmatch(r"(?:www\.)?google\.[a-z]{2,3}(?:\.[a-z]{2})?", host))


def is_google_url(url: str) -> bool:
    """True for any Google-owned URL, including /goto and search panels."""
    try:
        parsed = urlparse((url or "").strip())
    except ValueError:
        return False
    return parsed.scheme in ("http", "https") and is_google_host(parsed.netloc)




# Google Forms are Google-hosted like the jobs panel, but unlike a panel URL
# they *are* an application form, so they must survive the Google filter.
GOOGLE_FORM_RE = re.compile(
    r"https?://(?:"
    r"forms\.gle/[^\s\"'<>]+"
    r"|(?:docs|forms)\.google\.com/forms/[^\s\"'<>]+"
    r")",
    re.IGNORECASE,
)

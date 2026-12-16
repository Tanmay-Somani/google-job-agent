"""Offline contact-evidence extraction from job data we already store.

This module never makes a network request.  It reads public job-description
text and records *evidence* (names, emails, public LinkedIn URLs, reporting
lines) so the manual contact workflow can be pre-filled.  Evidence is advisory:
it is stored separately from manual contacts and is never treated as verified.
"""

from __future__ import annotations

import html
import json
import re
from datetime import datetime, timezone
from typing import Any, Iterable

from cache_db import normalize_company_key

# A labelled person: "Recruiter: Jane Doe", "Hiring Manager - John Smith".
# The label is case-insensitive, the name must be capitalised, which keeps
# "Recruiter will review..." from becoming a fake contact.
LABELLED_CONTACT_RE = re.compile(
    r"(?P<label>(?i:recruiter|talent acquisition(?:\s+(?:partner|specialist|lead|manager))?|"
    r"hr(?:\s+(?:business partner|manager|contact))?|hiring manager|"
    r"engineering manager|data science manager|analytics manager|people partner|"
    r"talent partner|technical recruiter))\s*(?::|-|–|—|,)?\s*"
    r"(?P<name>[A-Z][a-z'’'-]+(?:\s+[A-Z][a-z'’'-]+){1,2})"
)

REPORTING_RE = re.compile(
    r"(?i:reports? to|reporting to|you will report to)\s+([^\n.;]{3,140})",
    re.MULTILINE,
)

NAME_AT_START_RE = re.compile(
    r"^\s*(?P<name>[A-Z][a-z'’'-]+(?:\s+[A-Z][a-z'’'-]+){0,2})"
)

EMAIL_RE = re.compile(
    r"\b[A-Z0-9._%+-]+@[A-Z0-9.-]+\.[A-Z]{2,}\b", re.IGNORECASE
)

LINKEDIN_RE = re.compile(
    r"https?://(?:www\.)?linkedin\.com/in/[A-Za-z0-9_%.-]+/?", re.IGNORECASE
)

SENIOR_TITLE_RE = re.compile(
    r"(?i:(?:senior|sr\.?|lead|principal|staff)\s+"
    r"(?:ai|ml|machine learning|data|analytics|research|software|platform)?\s*"
    r"(?:engineer|scientist|analyst|manager|architect|developer)|"
    r"(?:engineering|data science|analytics|product)\s+manager|"
    r"head of\s+(?:ai|ml|data|analytics|engineering|machine learning))"
)

RECRUITER_LABELS = {
    "recruiter", "technical recruiter", "talent acquisition",
    "talent acquisition partner", "talent acquisition specialist",
    "talent acquisition lead", "talent acquisition manager",
    "hr", "hr business partner", "hr manager", "hr contact",
    "people partner", "talent partner",
}

MANAGER_LABELS = {
    "hiring manager", "engineering manager", "data science manager",
    "analytics manager", "product manager",
}

BOILERPLATE_RE = re.compile(
    r"equal opportunity|eeo|affirmative action|reasonable accommodation|"
    r"we are an equal",
    re.IGNORECASE,
)

ROLE_FAMILIES = (
    ("data scientist", "Senior Data Scientist / Lead Data Scientist"),
    ("data science", "Senior Data Scientist / Lead Data Scientist"),
    ("data analyst", "Senior Data Analyst / Analytics Manager"),
    ("analytics", "Senior Analytics Engineer / Analytics Manager"),
    ("data engineer", "Senior Data Engineer / Data Engineering Lead"),
    ("machine learning", "Senior ML Engineer / ML Engineering Lead"),
    ("mlops", "Senior MLOps Engineer / ML Platform Lead"),
    ("llm", "Senior LLM Engineer / AI Engineering Lead"),
    ("ai", "Senior AI Engineer / AI Engineering Lead"),
    ("research", "Senior Research Scientist / Research Lead"),
    ("engineer", "Senior Software Engineer / Engineering Manager"),
)


def clean_text(value: Any) -> str:
    """Strip markup and normalise whitespace before regex extraction."""
    text = str(value or "")
    text = html.unescape(text)
    text = re.sub(r"<(script|style)[^>]*>.*?</\1>", " ", text, flags=re.I | re.S)
    text = re.sub(r"<[^>]+>", " ", text)
    text = text.replace("\xa0", " ")
    return re.sub(r"[ \t]+", " ", text).strip()


def window(text: str, start: int, end: int, radius: int = 220) -> str:
    left = max(0, start - radius)
    right = min(len(text), end + radius)
    return re.sub(r"\s+", " ", text[left:right]).strip()


def persona_for_label(label: str) -> str:
    key = clean_text(label).lower().strip()
    if key in RECRUITER_LABELS or "recruit" in key or "talent" in key or key.startswith("hr"):
        return "recruiter"
    if key in MANAGER_LABELS or "manager" in key or "hiring" in key:
        return "hiring_manager"
    return "senior_peer"


def infer_next_role(title: str) -> str:
    """Map a target role to the technical position one level above it."""
    lower = clean_text(title).lower()
    for needle, suggestion in ROLE_FAMILIES:
        if needle in lower:
            return suggestion
    if "scientist" in lower:
        return "Senior Scientist / Science Lead"
    if "analyst" in lower:
        return "Senior Analyst / Analytics Lead"
    if "engineer" in lower:
        return "Senior Engineer / Engineering Manager"
    return "Senior / Lead in the same technical function"


def _add_record(
    records: list[dict[str, Any]],
    *,
    company: str,
    contact_name: str,
    contact_title: str,
    persona: str,
    evidence_text: str,
    source_url: str,
    source: str,
    location: str,
    retrieved_at: str,
    confidence: float,
    linkedin_url: str = "",
    email: str = "",
) -> None:
    name = clean_text(contact_name)
    title = clean_text(contact_title)
    linkedin = clean_text(linkedin_url)
    mail = clean_text(email).lower()
    if not any([name, title, linkedin, mail]):
        return
    records.append({
        "company": clean_text(company),
        "company_key": normalize_company_key(company),
        "contact_name": name,
        "contact_title": title,
        "persona": persona,
        "email": mail,
        "linkedin_url": linkedin,
        "evidence_text": clean_text(evidence_text)[:800],
        "source_url": clean_text(source_url),
        "source": source,
        "location": clean_text(location),
        "retrieved_at": retrieved_at,
        "confidence": round(max(0.0, min(1.0, confidence)), 3),
    })


def extract_contact_evidence(
    text: Any,
    *,
    company: str,
    source_url: str = "",
    source: str = "job_description",
    location: str = "",
    retrieved_at: str | None = None,
    max_records: int = 20,
) -> list[dict[str, Any]]:
    """Extract advisory contact evidence from one public job description."""
    plain = clean_text(text)
    if not plain:
        return []
    stamp = retrieved_at or datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
    records: list[dict[str, Any]] = []

    for match in LABELLED_CONTACT_RE.finditer(plain):
        snippet = window(plain, match.start(), match.end())
        if BOILERPLATE_RE.search(snippet):
            continue
        label = clean_text(match.group("label"))
        _add_record(
            records,
            company=company,
            contact_name=match.group("name"),
            contact_title=label.title(),
            persona=persona_for_label(label),
            evidence_text=snippet,
            source_url=source_url,
            source=source,
            location=location,
            retrieved_at=stamp,
            confidence=0.8 if ":" in match.group(0) or "-" in match.group(0) else 0.65,
        )

    for match in REPORTING_RE.finditer(plain):
        snippet = window(plain, match.start(), match.end())
        if BOILERPLATE_RE.search(snippet):
            continue
        detail = clean_text(match.group(1))
        name_match = NAME_AT_START_RE.match(detail)
        title_match = SENIOR_TITLE_RE.search(detail) or SENIOR_TITLE_RE.search(snippet)
        name = name_match.group("name") if name_match else ""
        title = clean_text(title_match.group(0)) if title_match else ""
        if not name and not title:
            continue
        _add_record(
            records,
            company=company,
            contact_name=name,
            contact_title=title or clean_text(detail)[:80],
            persona="hiring_manager" if "manager" in title.lower() else "senior_peer",
            evidence_text=snippet,
            source_url=source_url,
            source=source,
            location=location,
            retrieved_at=stamp,
            confidence=0.6 if name and title else 0.45,
        )

    emails = [clean_text(match.group(0)).lower() for match in EMAIL_RE.finditer(plain)]
    profiles = [
        clean_text(match.group(0)).rstrip(".,;):]")
        for match in LINKEDIN_RE.finditer(plain)
    ]
    contexts = [window(plain, match.start(), match.end()) for match in EMAIL_RE.finditer(plain)]
    contexts += [window(plain, match.start(), match.end()) for match in LINKEDIN_RE.finditer(plain)]
    contexts = list(dict.fromkeys(contexts))
    if emails or profiles:
        _add_record(
            records,
            company=company,
            contact_name="",
            contact_title="Public contact detail in job description",
            persona="recruiter" if any(
                word in " ".join(contexts).lower()
                for word in ("recruit", "hr", "talent", "contact")
            ) else "senior_peer",
            evidence_text=" | ".join(contexts[:4]),
            source_url=source_url,
            source=source,
            location=location,
            retrieved_at=stamp,
            confidence=0.7 if profiles else 0.5,
            linkedin_url=profiles[0] if profiles else "",
            email=emails[0] if emails else "",
        )

    records.sort(key=lambda item: (-float(item["confidence"]), item["persona"]))
    return records[: max(0, int(max_records))]


def _text_fields(obj: Any) -> Iterable[str]:
    """Yield description-like strings from a parsed ATS payload."""
    if isinstance(obj, dict):
        for key, value in obj.items():
            lower = str(key).lower()
            if lower in {
                "description", "description_html", "content",
                "job_description", "details",
            } and isinstance(value, str):
                yield value
            elif isinstance(value, (dict, list)):
                yield from _text_fields(value)
    elif isinstance(obj, list):
        for item in obj:
            yield from _text_fields(item)


def extract_from_payload(
    payload: Any,
    *,
    company: str,
    source_url: str = "",
    source: str = "raw_payload",
    location: str = "",
    retrieved_at: str | None = None,
    max_records: int = 20,
) -> list[dict[str, Any]]:
    """Extract evidence from a stored JSON payload (ATS board response)."""
    if isinstance(payload, str):
        try:
            payload = json.loads(payload)
        except (TypeError, ValueError):
            return []
    if not isinstance(payload, (dict, list)):
        return []
    records: list[dict[str, Any]] = []
    for text in _text_fields(payload):
        records.extend(extract_contact_evidence(
            text,
            company=company,
            source_url=source_url,
            source=source,
            location=location,
            retrieved_at=retrieved_at,
            max_records=max_records,
        ))
        if len(records) >= max_records:
            break
    return records[:max_records]

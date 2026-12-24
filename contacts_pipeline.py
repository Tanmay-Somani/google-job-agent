#!/usr/bin/env python3
"""Contact evidence harvesting and template building (Phase 1 split)."""
from __future__ import annotations

import csv
import json
from pathlib import Path
from typing import Any, Iterable

from cache_db import StateStore, normalize_company_key
from contacts import extract_contact_evidence, extract_from_payload, infer_next_role
from filters import company_key
from models import *  # noqa: F401,F403

def harvest_contact_evidence(store: StateStore, cfg: Config) -> dict[str, int]:
    """Mine contact clues from job descriptions we already stored offline."""
    stats = {"records": 0, "emails": 0, "linkedin": 0, "names": 0}

    def store_records(records: Iterable[dict[str, Any]]) -> None:
        for record in records:
            store.upsert_contact_evidence(record)
            stats["records"] += 1
            stats["names"] += int(bool(record.get("contact_name")))
            stats["emails"] += int(bool(record.get("email")))
            stats["linkedin"] += int(bool(record.get("linkedin_url")))

    for row in store.job_evidence_rows(cfg.harvest_contact_rows):
        try:
            stored = json.loads(row.get("row_json") or "{}")
        except (TypeError, ValueError):
            stored = {}
        description = ""
        if isinstance(stored, dict):
            description = str(stored.get("DESCRIPTION") or "")
        source_url = str(row.get("job_url") or row.get("apply_url") or "")
        location = " ".join(filter(None, (
            str(row.get("city") or ""),
            str(row.get("country") or ""),
            str(row.get("location_raw") or ""),
        )))
        store_records(extract_contact_evidence(
            description,
            company=str(row.get("company") or ""),
            source_url=source_url,
            source="job_description",
            location=location,
            retrieved_at=str(row.get("last_seen") or ""),
        ))

    for row in store.parsed_payload_rows(cfg.harvest_contact_payloads):
        store_records(extract_from_payload(
            row.get("jobs_json") or "",
            company=str(row.get("company") or ""),
            source_url=f"parsed:{row.get('site') or ''}/{row.get('board') or ''}",
            source="parsed_payload",
            retrieved_at=str(row.get("parsed_at") or ""),
        ))
    return stats


def contact_target_companies(
    store: StateStore, *, limit: int = 100, min_openings: int = 0
) -> list[dict[str, Any]]:
    companies = store.companies_needing_contacts(limit=max(limit * 3, limit))
    selected: list[dict[str, Any]] = []
    seen: set[str] = set()
    for row in companies:
        openings = int(row.get("opening_count") or 0)
        kept = int(row.get("kept_count") or 0)
        if openings < min_openings and kept < min_openings:
            continue
        key = str(row.get("company_key") or "")
        if key:
            seen.add(key)
        selected.append(row)
        if len(selected) >= limit:
            return selected

    # Fallback for older DBs that have jobs but no company registry rows yet.
    if len(selected) < limit:
        for row in store._rows(
            """
            SELECT company, COUNT(*) AS opening_count
            FROM jobs
            WHERE closed_at IS NULL AND TRIM(company) <> ''
            GROUP BY company
            ORDER BY opening_count DESC, company COLLATE NOCASE
            LIMIT ?
            """,
            (max(limit * 3, limit),),
        ):
            name = str(row["company"] or "").strip()
            key = normalize_company_key(name)
            if not name or key in seen:
                continue
            seen.add(key)
            selected.append({
                "company_key": key,
                "name": name,
                "opening_count": int(row["opening_count"] or 0),
                "kept_count": 0,
            })
            if len(selected) >= limit:
                break
    return selected


def build_contact_template_rows(
    companies: Iterable[dict[str, Any]],
    evidence: Iterable[dict[str, Any]] = (),
    *,
    role_hint: str = "",
) -> list[dict[str, str]]:
    """Build 3 persona rows per company, pre-filled with stored evidence."""
    best: dict[tuple[str, str], dict[str, Any]] = {}
    for item in evidence:
        key = str(item.get("company_key") or "")
        persona = str(item.get("persona") or "").lower()
        if not key or not persona:
            continue
        slot = (key, persona)
        current = best.get(slot)
        if current is None or float(item.get("confidence") or 0) > float(current.get("confidence") or 0):
            best[slot] = dict(item)

    next_role = infer_next_role(role_hint) if role_hint else "Senior / Lead in the same technical function"
    rows: list[dict[str, str]] = []
    for company in companies:
        name = str(company.get("name") or company.get("company_key") or "").strip()
        key = str(company.get("company_key") or normalize_company_key(name))
        for persona, target_title, query in CONTACT_PERSONAS:
            found = best.get((key, persona), {})
            contact_name = str(found.get("contact_name") or "").strip()
            contact_title = str(found.get("contact_title") or "").strip()
            profile = str(found.get("linkedin_url") or "").strip()
            email = str(found.get("email") or "").strip()
            evidence_text = str(found.get("evidence_text") or "").strip()
            source_url = str(found.get("source_url") or "").strip()
            suggested = query.format(company=name)
            if contact_name:
                suggested = f'"{contact_name}" {name} LinkedIn'
            elif email:
                suggested = f'"{email}" {name}'

            if persona == "senior_peer":
                target_title = contact_title or next_role
            elif persona == "hiring_manager" and contact_title:
                target_title = contact_title

            rows.append({
                "COMPANY": name,
                "COMPANY_KEY": key,
                "PERSONA": persona,
                "TARGET_TITLE": target_title,
                "SUGGESTED_QUERY": suggested,
                "CONTACT_NAME": contact_name,
                "CONTACT_TITLE": contact_title,
                "PROFILE_URL": profile,
                "EMAIL": email,
                "LOCATION": str(found.get("location") or "").strip(),
                "SOURCE": "evidence" if found else "manual",
                "EVIDENCE_TEXT": evidence_text,
                "SOURCE_URL": source_url,
                "NOTES": "Evidence is advisory - verify before use." if found else "",
            })
    return rows


def read_contact_rows(path: Path) -> list[dict[str, str]]:
    with path.open("r", encoding="utf-8-sig", newline="") as handle:
        reader = csv.DictReader(handle)
        return [dict(row) for row in reader]


def import_contact_rows(
    store: StateStore, rows: Iterable[dict[str, Any]], *, source_default: str = "manual"
) -> dict[str, int]:
    stats = {"imported": 0, "skipped": 0, "companies": 0}
    seen_companies: set[str] = set()
    for row in rows:
        company = str(
            row.get("COMPANY") or row.get("company") or row.get("Company") or ""
        ).strip()
        name = str(
            row.get("CONTACT_NAME") or row.get("contact_name") or row.get("name") or ""
        ).strip()
        title = str(
            row.get("CONTACT_TITLE") or row.get("contact_title") or row.get("title") or ""
        ).strip()
        profile = str(
            row.get("PROFILE_URL") or row.get("profile_url") or row.get("linkedin") or ""
        ).strip()
        email = str(row.get("EMAIL") or row.get("email") or "").strip()
        if not company or not any([name, title, profile, email]):
            stats["skipped"] += 1
            continue
        persona = str(row.get("PERSONA") or row.get("persona") or "").strip().lower()
        notes = str(row.get("NOTES") or row.get("notes") or "").strip()
        target = str(row.get("TARGET_TITLE") or row.get("target_title") or "").strip()
        evidence = str(row.get("EVIDENCE_TEXT") or row.get("evidence_text") or "").strip()
        source_url = str(row.get("SOURCE_URL") or row.get("source_url") or "").strip()
        if target and target not in notes:
            notes = f"{notes} | target: {target}".strip(" |")
        if evidence and evidence not in notes:
            notes = f"{notes} | evidence: {evidence}".strip(" |")
        if source_url and source_url not in notes:
            notes = f"{notes} | source: {source_url}".strip(" |")
        key = store.upsert_company_contact(
            company=company,
            contact_name=name,
            contact_title=title,
            persona=persona,
            seniority_relation=target,
            profile_url=profile,
            email=email,
            location=str(row.get("LOCATION") or row.get("location") or "").strip(),
            source=str(row.get("SOURCE") or row.get("source") or source_default).strip() or source_default,
            notes=notes,
        )
        if key:
            stats["imported"] += 1
            seen_companies.add(key)
        else:
            stats["skipped"] += 1
    stats["companies"] = len(seen_companies)
    return stats


def merged_contact_rows(store: StateStore) -> list[dict[str, Any]]:
    """Combine authoritative manual contacts with advisory evidence."""
    rows: list[dict[str, Any]] = []
    for row in store.company_contacts(limit=10000):
        item = dict(row)
        item["kind"] = "contact"
        rows.append(item)
    for row in store.contact_evidence(limit=10000):
        rows.append({
            "company_key": row.get("company_key", ""),
            "company_name": row.get("company_name", ""),
            "contact_name": row.get("contact_name", ""),
            "contact_title": row.get("contact_title", ""),
            "persona": row.get("persona", ""),
            "seniority_relation": "",
            "profile_url": row.get("linkedin_url", ""),
            "email": row.get("email", ""),
            "location": row.get("location", ""),
            "source": row.get("source", "job_description"),
            "confidence": row.get("confidence", 0),
            "verified": 0,
            "status": "active",
            "retrieved_at": row.get("last_seen", ""),
            "evidence_text": row.get("evidence_text", ""),
            "source_url": row.get("source_url", ""),
            "notes": "Evidence is advisory - verify before use.",
            "kind": "evidence",
        })
    return rows


def select_top_contacts(
    rows: Iterable[dict[str, Any]], *, per_company: int = 3
) -> list[dict[str, Any]]:
    """Pick up to N contacts per company, preferring persona diversity."""
    persona_order = {"recruiter": 0, "hiring_manager": 1, "senior_peer": 2}

    def rank(item: dict[str, Any]) -> tuple[int, int, float, str]:
        # Rows from company_contacts are authoritative, even when they came
        # from a confirmed/pre-filled evidence template. Raw evidence rows are
        # only a fallback and can never displace a stored contact.
        kind = str(item.get("kind") or "").lower()
        source = str(item.get("source") or "").lower()
        source_priority = 0 if kind == "contact" or source == "manual" else 1
        return (
            source_priority,
            persona_order.get(str(item.get("persona") or "").lower(), 9),
            -float(item.get("confidence") or 0),
            str(item.get("retrieved_at") or ""),
        )

    def identity(item: dict[str, Any]) -> tuple[str, str, str, str, str]:
        key = str(item.get("company_key") or normalize_company_key(
            str(item.get("company_name") or "")
        )).lower()
        name = str(item.get("contact_name") or "").strip().lower()
        title = str(item.get("contact_title") or "").strip().lower()
        if name or title:
            # A confirmed manual row and its evidence source are the same
            # person even if only one carries a profile URL or email.
            return (key, name, title, "", "")
        return (
            key, "", "",
            str(item.get("profile_url") or "").strip().lower(),
            str(item.get("email") or "").strip().lower(),
        )

    grouped: dict[str, list[dict[str, Any]]] = {}
    seen_identities: dict[str, set[tuple[str, str, str, str, str]]] = {}
    for row in sorted(rows, key=rank):
        key = identity(row)[0]
        if not key:
            continue
        bucket = grouped.setdefault(key, [])
        if identity(row) in seen_identities.setdefault(key, set()):
            continue
        seen_identities[key].add(identity(row))
        bucket.append(dict(row))

    selected: list[dict[str, Any]] = []
    for key in sorted(grouped):
        items = grouped[key]
        best_by_persona: dict[str, dict[str, Any]] = {}
        for item in items:
            persona = str(item.get("persona") or "").lower() or "_"
            if persona not in best_by_persona:
                best_by_persona[persona] = item
        picked = [
            best_by_persona[persona]
            for persona in ("recruiter", "hiring_manager", "senior_peer")
            if persona in best_by_persona
        ]
        if len(picked) < per_company:
            chosen = {id(item) for item in picked}
            for item in items:
                if id(item) in chosen:
                    continue
                picked.append(item)
                if len(picked) >= per_company:
                    break
        selected.extend(picked[:per_company])
    return selected


def harvest_evidence_from_jobs(
    store: StateStore | None,
    jobs: Iterable[Job],
    cfg: Config,
) -> dict[str, int]:
    """Mine clues from this run's kept job descriptions (offline, capped)."""
    stats = {"records": 0, "emails": 0, "linkedin": 0, "names": 0}
    if store is None:
        return stats
    limit = max(0, int(getattr(cfg, "harvest_contact_rows", 2000)))
    for index, job in enumerate(jobs):
        if index >= limit:
            break
        company = str(getattr(job, "company", "") or "").strip()
        if not company_key(company):
            continue
        location = " ".join(filter(None, (
            str(getattr(job, "city", "") or ""),
            str(getattr(job, "country", "") or ""),
            str(getattr(job, "location_raw", "") or ""),
        )))
        source_url = str(
            getattr(job, "job_url", "")
            or getattr(job, "apply_url", "")
            or getattr(job, "source_page", "")
            or ""
        )
        records = extract_contact_evidence(
            getattr(job, "description", ""),
            company=company,
            source_url=source_url,
            source="job_description",
            location=location,
            retrieved_at=str(getattr(job, "retrieved_at_utc", "") or "") or None,
        )
        for record in records:
            store.upsert_contact_evidence(record)
            stats["records"] += 1
            stats["names"] += int(bool(record.get("contact_name")))
            stats["emails"] += int(bool(record.get("email")))
            stats["linkedin"] += int(bool(record.get("linkedin_url")))
    return stats


def build_company_contact_sheet_rows(
    store: StateStore | None,
    jobs: Iterable[Job],
) -> tuple[list[dict[str, Any]], dict[str, int]]:
    """One row per company in the final results, with 3 persona contact slots."""
    stats = {"companies": 0, "manual": 0, "evidence": 0}
    companies: dict[str, dict[str, Any]] = {}
    for job in jobs:
        key = company_key(getattr(job, "company", "") or "")
        if not key:
            continue
        company = companies.setdefault(key, {
            "company_key": key,
            "company": str(getattr(job, "company", "") or "").strip(),
            "jobs": 0,
            "titles": [],
        })
        company["jobs"] += 1
        title = str(getattr(job, "title", "") or "").strip()
        if title and title not in company["titles"]:
            company["titles"].append(title)
    if not companies:
        return [], stats

    contact_rows = merged_contact_rows(store) if store is not None else []
    relevant = [
        row for row in contact_rows
        if str(row.get("company_key") or "").lower() in companies
    ]
    selected = select_top_contacts(relevant, per_company=3)
    best_by_company: dict[str, dict[str, dict[str, Any]]] = {}
    for row in selected:
        key = str(row.get("company_key") or "").lower()
        persona = str(row.get("persona") or "").lower()
        if key in companies and persona:
            best_by_company.setdefault(key, {}).setdefault(persona, row)

    rows: list[dict[str, Any]] = []
    for key, company in companies.items():
        found = best_by_company.get(key, {})
        kinds = {str(row.get("kind") or "") for row in found.values()}
        status = (
            "manual" if "contact" in kinds
            else "evidence" if "evidence" in kinds
            else "none"
        )
        stats["companies"] += 1
        stats["manual"] += int(status == "manual")
        stats["evidence"] += int(status == "evidence")

        titles = company["titles"]
        title_text = " | ".join(titles[:6])
        if len(titles) > 6:
            title_text += f" (+{len(titles) - 6} more)"

        notes: list[str] = []
        row: dict[str, Any] = {
            "COMPANY": company["company"],
            "COMPANY_KEY": key,
            "JOBS TODAY": company["jobs"],
            "JOB TITLES": title_text,
            "CONTACT STATUS": status,
        }
        for persona, target_title, query in CONTACT_PERSONAS:
            prefix = PERSONA_COLUMN_PREFIX[persona]
            contact = found.get(persona, {})
            name = str(contact.get("contact_name") or "").strip()
            title = str(contact.get("contact_title") or "").strip()
            if not title:
                title = (
                    infer_next_role(titles[0]) if persona == "senior_peer" and titles
                    else str(CONTACT_PERSONA_TITLES.get(persona) or target_title)
                )
            profile = str(contact.get("profile_url") or "").strip()
            email = str(contact.get("email") or "").strip()
            row.update({
                f"{prefix} NAME": name,
                f"{prefix} TITLE": title,
                f"{prefix} PROFILE": profile,
                f"{prefix} EMAIL": email,
            })
            if contact:
                evidence = str(contact.get("evidence_text") or "").strip()
                source_url = str(contact.get("source_url") or "").strip()
                if evidence:
                    notes.append(f"{persona}: {evidence}")
                if source_url:
                    notes.append(f"{persona} source: {source_url}")
            else:
                notes.append(f"Search: {query.format(company=company['company'])}")
        row["EVIDENCE / NOTES"] = " | ".join(dict.fromkeys(notes))[:800]
        rows.append(row)
    return rows, stats



#!/usr/bin/env python3
"""CSV/XLSX/validation exporters (Phase 1 split)."""
from __future__ import annotations

import csv
import json
import math
from datetime import timedelta
from pathlib import Path
from typing import Any, Iterable

from openpyxl import Workbook
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter

from http_client import HEADER_FILL, HEADER_FONT
from models import *  # noqa: F401,F403

def write_csv(path: Path, jobs: list[Job]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=CSV_COLUMNS, extrasaction="ignore")
        writer.writeheader()
        for job in jobs:
            writer.writerow(job.as_row())
    return path


APPLY_LIST_COLUMNS = [
    "POSTED",
    "ROLE",
    "COMPANY",
    "SCORE",
    "LEVEL",
    "CITY",
    "APPLY URL",
    "GOOGLE FORM",
]


APPLY_LIST_COLUMNS = [
    "POSTED",
    "ROLE",
    "COMPANY",
    "SCORE",
    "LEVEL",
    "CITY",
    "APPLY URL",
    "GOOGLE FORM",
]


def write_apply_list(
    path: Path, jobs: list[Job], limit: int | None = None
) -> Path:
    """Write a compact, apply-first list of every job with an apply link."""
    rows = [
        job
        for job in jobs
        if (job.apply_url or "").strip() or (job.form_url or "").strip()
    ]
    rows.sort(key=lambda job: job.posted_date or "", reverse=True)
    rows.sort(key=lambda job: job.score, reverse=True)
    if limit is not None:
        rows = rows[:limit]
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.writer(handle)
        writer.writerow(APPLY_LIST_COLUMNS)
        for job in rows:
            writer.writerow([
                job.posted_date,
                job.title,
                job.company,
                job.score,
                job.level,
                job.city,
                job.apply_url,
                job.form_url,
            ])
    return path


def write_wide_dump(path: Path, jobs: list[Job]) -> Path:
    """Write the India / remote dump with short descriptions."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.DictWriter(
            handle, fieldnames=CSV_COLUMNS, extrasaction="ignore"
        )
        writer.writeheader()
        for job in jobs:
            row = job.as_row()
            row["DESCRIPTION"] = (row["DESCRIPTION"] or "")[:400]
            writer.writerow(row)
    return path


# --------------------------------------------------------------------------- #
# Validation
# --------------------------------------------------------------------------- #
def validate_jobs(jobs: list[Job], cfg: Config, scraped: int = 0) -> ValidationReport:
    """Check the rows that are about to be written.

    A scrape that silently produces nothing, or that leaks senior / stale
    postings, is worse than a crash - so the rows are checked before they are
    handed over.
    """
    report = ValidationReport(rows=len(jobs))

    if not jobs:
        report.add(
            "Rows written", False,
            f"no rows survived the filters (scraped {scraped})", fatal=scraped > 0,
        )
        return report
    report.add("Rows written", True, f"{len(jobs)} rows (scraped {scraped})")

    apply_urls = [(job.apply_url or "").strip() for job in jobs]
    with_apply = [url for url in apply_urls if url]
    report.add(
        "Apply links",
        len(with_apply) == len(jobs),
        f"{len(with_apply)}/{len(jobs)} rows carry an apply URL",
    )

    form_rows = [job for job in jobs if (job.form_url or "").strip()]
    report.add(
        "Google Form links",
        True,
        f"{len(form_rows)}/{len(jobs)} row(s) carry a Google Form application link",
    )


    duplicates = len(with_apply) - len(set(with_apply))
    report.add(
        "Duplicate apply URLs", duplicates == 0,
        f"{duplicates} duplicate apply URL(s)",
        fatal=duplicates > 0,
    )

    missing_title = sum(1 for job in jobs if not (job.title or "").strip())
    missing_company = sum(1 for job in jobs if not (job.company or "").strip())
    report.add(
        "Required fields",
        missing_title == 0 and missing_company == 0,
        f"{missing_title} row(s) without a title, {missing_company} without a company",
    )

    board_limit = cfg.max_age_days
    if board_limit:
        stale = 0
        undated = 0
        for job in jobs:
            posted = parse_iso(job.posted_at_utc)
            if posted is None:
                undated += 1
            elif posted < now_utc() - timedelta(days=board_limit):
                stale += 1
        report.add(
            f"Freshness (boards <= {board_limit}d)",
            stale == 0,
            f"{stale} row(s) older than {board_limit} days, {undated} without a date",
            fatal=stale > 0,
        )

    senior_rows = [
        job for job in jobs
        if job.level in {"Senior", "Lead", "Mid-Level"} or SENIOR_TITLE_RE.search(job.title)
    ]
    report.add(
        "Seniority filter", not senior_rows,
        f"{len(senior_rows)} senior / lead row(s) slipped through",
        fatal=bool(senior_rows),
    )

    levels: dict[str, int] = {}
    for job in jobs:
        levels[job.level or "Unspecified"] = levels.get(job.level or "Unspecified", 0) + 1
    report.add(
        "Level mix", True,
        ", ".join(f"{name}={count}" for name, count in sorted(levels.items())),
    )

    cities: dict[str, int] = {}
    for job in jobs:
        cities[job.city or "?"] = cities.get(job.city or "?", 0) + 1
    top = ", ".join(f"{name}={count}" for name, count in sorted(cities.items(), key=lambda kv: -kv[1])[:8])
    report.add("Cities", True, top or "(none)")

    return report


def write_validation_report(path: Path, report: ValidationReport) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(report.render(), encoding="utf-8")
    return path


# --------------------------------------------------------------------------- #
# robots.txt (advisory)
# --------------------------------------------------------------------------- #
def style_sheet(sheet: Any, columns: list[str]) -> None:
    sheet.append(columns)
    for cell in sheet[1]:
        cell.fill = HEADER_FILL
        cell.font = HEADER_FONT
        cell.alignment = Alignment(vertical="center", horizontal="left")
    sheet.freeze_panes = "A2"
    if sheet.max_row > 1:
        sheet.auto_filter.ref = (
            f"A1:{get_column_letter(len(columns))}{sheet.max_row}"
        )
    for index, name in enumerate(columns, start=1):
        letter = get_column_letter(index)
        if name in URL_COLUMNS:
            width = 46
        elif name in {"DESCRIPTION", "LOCATION (RAW)", "JOB TITLES", "EVIDENCE / NOTES"}:
            width = 52
        elif name in {"JOB POSITION", "COMPANY"}:
            width = 34
        else:
            width = 22
        sheet.column_dimensions[letter].width = width
    for row in sheet.iter_rows(min_row=2):
        for cell in row:
            cell.alignment = Alignment(vertical="top", wrap_text=True)


def add_hyperlinks(sheet: Any, columns: list[str]) -> None:
    """Make the URL columns clickable in Excel.

    Called after the rows are appended so the cell count is known.
    """
    for index, name in enumerate(columns, start=1):
        if name not in URL_COLUMNS:
            continue
        for row in range(2, sheet.max_row + 1):
            cell = sheet.cell(row=row, column=index)
            value = cell.value
            if isinstance(value, str) and value.startswith("http"):
                cell.hyperlink = value
                cell.style = "Hyperlink"


def write_workbook(
    path: Path,
    per_site: dict[str, list[Job]],
    all_jobs: list[Job],
    run_info: list[tuple[str, str]],
    summary: list[tuple[str, ...]],
    new_jobs: list[Job] | None = None,
    contact_rows: list[dict[str, Any]] | None = None,
) -> Path:
    workbook = Workbook()

    info_sheet = workbook.active
    info_sheet.title = "Run Info"
    info_sheet.append(["KEY", "VALUE"])
    for cell in info_sheet[1]:
        cell.fill = HEADER_FILL
        cell.font = HEADER_FONT
    for key, value in run_info:
        info_sheet.append([key, value])
    info_sheet.column_dimensions["A"].width = 30
    info_sheet.column_dimensions["B"].width = 110
    for row in info_sheet.iter_rows(min_row=2):
        row[1].alignment = Alignment(vertical="top", wrap_text=True)

    summary_sheet = workbook.create_sheet("Summary")
    summary_sheet.append(["SITE", "JOBS KEPT", "CSV FILE"])
    for cell in summary_sheet[1]:
        cell.fill = HEADER_FILL
        cell.font = HEADER_FONT
    for site, count, csv_name in summary:
        summary_sheet.append([site, count, csv_name])
    summary_sheet.column_dimensions["A"].width = 18
    summary_sheet.column_dimensions["B"].width = 14
    summary_sheet.column_dimensions["C"].width = 24

    for site, jobs in per_site.items():
        sheet = workbook.create_sheet(site[:31])
        style_sheet(sheet, CSV_COLUMNS)
        for job in jobs:
            row = job.as_row()
            sheet.append([row[column] for column in CSV_COLUMNS])
        add_hyperlinks(sheet, CSV_COLUMNS)
        # The filter range has to be set once the rows exist.
        if sheet.max_row > 1:
            sheet.auto_filter.ref = (
                f"A1:{get_column_letter(len(CSV_COLUMNS))}{sheet.max_row}"
            )

    all_sheet = workbook.create_sheet("All Jobs")
    style_sheet(all_sheet, CSV_COLUMNS)
    for job in all_jobs:
        row = job.as_row()
        all_sheet.append([row[column] for column in CSV_COLUMNS])
    add_hyperlinks(all_sheet, CSV_COLUMNS)
    if all_sheet.max_row > 1:
        all_sheet.auto_filter.ref = (
            f"A1:{get_column_letter(len(CSV_COLUMNS))}{all_sheet.max_row}"
        )

    if new_jobs is not None:
        new_sheet = workbook.create_sheet("New This Run")
        style_sheet(new_sheet, CSV_COLUMNS)
        for job in new_jobs:
            row = job.as_row()
            new_sheet.append([row[column] for column in CSV_COLUMNS])
        add_hyperlinks(new_sheet, CSV_COLUMNS)
        if new_sheet.max_row > 1:
            new_sheet.auto_filter.ref = (
                f"A1:{get_column_letter(len(CSV_COLUMNS))}{new_sheet.max_row}"
            )

    if contact_rows is not None:
        contact_sheet = workbook.create_sheet(COMPANY_CONTACT_SHEET)
        style_sheet(contact_sheet, COMPANY_CONTACT_COLUMNS)
        for row in contact_rows:
            contact_sheet.append([
                row.get(column, "") for column in COMPANY_CONTACT_COLUMNS
            ])
        add_hyperlinks(contact_sheet, COMPANY_CONTACT_COLUMNS)
        if contact_sheet.max_row > 1:
            contact_sheet.auto_filter.ref = (
                f"A1:{get_column_letter(len(COMPANY_CONTACT_COLUMNS))}"
                f"{contact_sheet.max_row}"
            )

    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        workbook.save(path)
        return path
    except PermissionError:
        stamp = now_utc().strftime("%Y%m%d-%H%M%S")
        fallback = path.with_name(f"{path.stem}-{stamp}{path.suffix}")
        workbook.save(fallback)
        print(
            f"    ! {path.name} is open in another program (Excel?) - "
            f"wrote {fallback.name} instead"
        )
        return fallback


# --------------------------------------------------------------------------- #
# Timing: run history, robust statistics, ETA
# --------------------------------------------------------------------------- #
def write_source_yield_csv(path: Path, rows: Iterable[dict[str, Any]]) -> Path:
    """Export the telemetry that drives board budgets and query tuning."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.DictWriter(
            handle, fieldnames=SOURCE_YIELD_COLUMNS, extrasaction="ignore"
        )
        writer.writeheader()
        for row in rows:
            writer.writerow({
                "RUN_ID": row.get("run_id", ""),
                "SITE": row.get("site", ""),
                "BOARD": row.get("board", ""),
                "QUERY": row.get("query", ""),
                "COMPANY_KEY": row.get("company_key", ""),
                "SCRAPED": row.get("scraped", 0),
                "KEPT": row.get("kept", 0),
                "UNIQUE_COMPANIES": row.get("unique_companies", 0),
                "APPLY_LINKS": row.get("apply_links", 0),
                "DETAIL_FAILURES": row.get("detail_failures", 0),
                "REQUESTS": row.get("requests", 0),
                "DURATION_SECONDS": round(
                    float(row.get("duration_seconds") or row.get("duration") or 0), 3
                ),
                "ERROR": row.get("error", ""),
            })
    return path




def write_contact_template(path: Path, rows: Iterable[dict[str, str]]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=CONTACT_TEMPLATE_COLUMNS)
        writer.writeheader()
        for row in rows:
            writer.writerow({key: row.get(key, "") for key in CONTACT_TEMPLATE_COLUMNS})
    return path


def write_company_contacts_csv(path: Path, rows: Iterable[dict[str, Any]]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=CONTACT_EXPORT_COLUMNS, extrasaction="ignore")
        writer.writeheader()
        for row in rows:
            out = dict(row)
            out["COMPANY"] = row.get("company_name") or row.get("COMPANY") or ""
            out["COMPANY_KEY"] = row.get("company_key") or ""
            out["CONTACT_NAME"] = row.get("contact_name") or ""
            out["CONTACT_TITLE"] = row.get("contact_title") or ""
            out["PROFILE_URL"] = row.get("profile_url") or ""
            out["SENIORITY_RELATION"] = row.get("seniority_relation") or ""
            out["RETRIEVED_AT"] = row.get("retrieved_at") or ""
            out["EVIDENCE_TEXT"] = row.get("evidence_text") or ""
            out["SOURCE_URL"] = row.get("source_url") or ""
            writer.writerow({key: out.get(key, "") for key in CONTACT_EXPORT_COLUMNS})
    return path



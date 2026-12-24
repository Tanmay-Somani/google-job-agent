#!/usr/bin/env python3
"""
Job Board Scraper
=================
Scrapes AI-engineering job listings from several job boards and writes them to
one CSV per site plus a combined Excel workbook.
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from rich.console import Console

# Phase 1/2 split: shared modules re-exported for backwards compatibility.
from models import *  # noqa: F401,F403
from normalize import canonicalize_url, canonical_dedupe_key, dedupe_jobs, normalize_job_fields  # noqa: F401
from http_client import *  # noqa: F401,F403
from filters import *  # noqa: F401,F403
from exporters import *  # noqa: F401,F403
from discovery import *  # noqa: F401,F403
from contacts_pipeline import *  # noqa: F401,F403
from runtime_utils import *  # noqa: F401,F403
from sources.registry import *  # noqa: F401,F403
# Backwards-compatible re-exports of moved source helpers.
from sources.arbeitnow import fetch_arbeitnow  # noqa: F401
from sources.binary import fetch_binary, _binary_flight_row  # noqa: F401
from sources.breezy import fetch_breezy  # noqa: F401
from sources.cutshort import fetch_cutshort, cutshort_slugs  # noqa: F401
from sources.himalayas import fetch_himalayas  # noqa: F401
from sources.hirist import fetch_hirist  # noqa: F401
from sources.internshala import fetch_internshala  # noqa: F401
from sources.jibe import fetch_jibe, jibe_host  # noqa: F401
from sources.jobfound import parse_jobfound_feed, strip_jobfound_tracking  # noqa: F401
from sources.recruitee import fetch_recruitee  # noqa: F401
from sources.remoteok import fetch_remoteok  # noqa: F401
from sources.remotive import fetch_remotive  # noqa: F401
from sources.smartrecruiters import fetch_smartrecruiters  # noqa: F401
from sources.teamtailor import fetch_teamtailor  # noqa: F401
from sources.weworkremotely import fetch_weworkremotely  # noqa: F401
from sources.workable import fetch_workable  # noqa: F401
from sources.workday import fetch_workday  # noqa: F401
from pipeline import SearchRequest, RunResult, render_banner, run_search  # noqa: F401
from resolve import (  # noqa: F401
    Resolution, resolve_url, resolve_many, render_resolutions, run_resolve,
    resolutions_as_json,
)
from surfaces import (  # noqa: F401
    RunPlan, plan_run, render_plan, run_dry_run, run_evolve, scrape_jobs,
)

console = Console()


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Scrape AI job listings into per-site CSVs and a combined Excel workbook.",
    )
    parser.add_argument("--out", help="Output directory (default: out)")
    parser.add_argument("--boards-file", help="Board cache file (default: boards.csv)")
    parser.add_argument("--env-file", default=".env", help="Env file to read (default: .env)")
    parser.add_argument("--titles", help="Comma separated job title keywords")
    parser.add_argument("--locations", help="Comma separated location keywords")
    parser.add_argument(
        "--sites",
        help="Comma separated sites: greenhouse,lever,ashby,workday,"
        "smartrecruiters,workable,recruitee,teamtailor,breezy,jibe,"
        "jobfound,remotive,remoteok,arbeitnow,weworkremotely,himalayas,"
        "internshala,hirist,cutshort",
    )
    parser.add_argument(
        "--no-discovery", action="store_true",
        help="Deprecated no-op - search discovery has been removed",
    )
    parser.add_argument(
        "--no-india-only",
        action="store_true",
        help="Keep non-India remote rows (default is India-only output)",
    )
    parser.add_argument(
        "--us-visa-friendly",
        action="store_true",
        help="Also keep US roles whose text signals visa sponsorship/OPT/CPT (use with default India-only mode)",
    )
    parser.add_argument("--max-boards", type=int, help="Max boards per site")
    parser.add_argument("--delay", type=float, help="Seconds between HTTP requests")
    parser.add_argument(
        "--workers", type=int, help="Boards/requests to fetch concurrently (default 16)"
    )
    parser.add_argument(
        "--no-raw-cache",
        action="store_true",
        help="Re-fetch every board instead of replaying the cached responses",
    )
    parser.add_argument(
        "--no-state-db",
        action="store_true",
        help="Do not diff against previous runs (no NEW flag, no new_jobs CSV)",
    )
    parser.add_argument(
        "--keep-reposts",
        action="store_true",
        help="Keep roles a company relists under a new job id (default: hide them)",
    )
    parser.add_argument(
        "--no-robots-check",
        action="store_true",
        help="Skip the advisory robots.txt check",
    )
    parser.add_argument("--quick", action="store_true", help="Fast smoke test")
    parser.add_argument(
        "--discover",
        action="store_true",
        help=(
            "Probe the companies in data/companies.txt on Greenhouse, Lever, "
            "Ashby, Workable and SmartRecruiters, save live boards to boards.csv, "
            "then scrape as usual (run once, then normal runs reuse them)"
        ),
    )
    parser.add_argument(
        "--no-auto-discover",
        action="store_true",
        help=(
            "Do not harvest companies/board candidates from stored data or "
            "probe new candidates this run"
        ),
    )
    parser.add_argument(
        "--discover-probes",
        type=int,
        help="Max new board candidates to probe this run (default 20)",
    )
    parser.add_argument(
        "--harvest-contact-evidence",
        action="store_true",
        help=(
            "Mine contact names, emails and public LinkedIn URLs from stored job "
            "descriptions offline, then exit"
        ),
    )
    parser.add_argument(
        "--contacts-template",
        nargs="?",
        const="out/results/company_contacts_template.csv",
        help=(
            "Write a manual contact-research template (3 persona slots per company, "
            "pre-filled with any stored evidence) and exit. Optionally pass a path."
        ),
    )
    parser.add_argument(
        "--import-contacts",
        help="Import a filled contacts CSV into state.db and export company_contacts.csv",
    )
    parser.add_argument(
        "--export-contacts",
        nargs="?",
        const="out/results/company_contacts.csv",
        help="Export selected company contacts from state.db and exit. Optionally pass a path.",
    )
    parser.add_argument(
        "--max-contact-companies",
        type=int,
        default=100,
        help="Max companies to include in contact template/export selection (default 100)",
    )
    parser.add_argument(
        "--check-boards",
        action="store_true",
        help=(
            "Probe every cached board once, update board health in state.db, "
            "write out/results/board_health.csv, then exit"
        ),
    )
    opt_group = parser.add_mutually_exclusive_group()
    opt_group.add_argument(
        "--resolve",
        nargs="+",
        metavar="URL",
        help="Resolve job/board URL(s) to their source adapter and board key, then exit",
    )
    opt_group.add_argument(
        "--dry-run",
        action="store_true",
        help="Show the offline run plan (sites, boards, budgets, outputs) and exit",
    )
    opt_group.add_argument(
        "--evolve",
        action="store_true",
        help=(
            "Run an offline growth pass: mine stored data for company/board "
            "candidates, probe a capped batch, refresh source_yield.csv, then exit"
        ),
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Print --resolve results as JSON instead of human-readable blocks",
    )
    return parser


def enable_utf8_output() -> None:
    """Windows consoles default to cp1252, which cannot encode the progress
    bar characters.  Switch the streams to UTF-8 so rich can render."""
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is None:
            continue
        try:
            reconfigure(encoding="utf-8", errors="replace")
        except (ValueError, OSError):
            pass


def main(argv: list[str] | None = None) -> int:
    enable_utf8_output()
    parser = build_parser()
    args = parser.parse_args(argv)
    console = Console()
    if getattr(args, "json", False) and not getattr(args, "resolve", None):
        parser.error("--json requires --resolve")
    if getattr(args, "resolve", None):
        return run_resolve(args.resolve, console, as_json=args.json)
    cfg = Config.from_env(args)
    if getattr(args, "dry_run", False):
        run_dry_run(cfg, console)
        return 0
    if getattr(args, "evolve", False):
        stats = run_evolve(cfg, console)
        return 2 if stats.get("error") else 0
    render_banner(cfg, console)
    client = Client(cfg)
    matrix_titles = cfg.matrix.titles if cfg.matrix else cfg.titles
    # --- Option A: manual contact workflow (no network) -------------------- #
    contact_cmd = any([
        getattr(args, "harvest_contact_evidence", False),
        getattr(args, "contacts_template", None),
        getattr(args, "import_contacts", None),
        getattr(args, "export_contacts", None),
    ])
    if contact_cmd:
        if client.store is None:
            console.print("[red]Contact commands require the state DB (remove --no-state-db).[/red]")
            return 2
        max_companies = max(1, int(getattr(args, "max_contact_companies", 100) or 100))
        if getattr(args, "harvest_contact_evidence", False):
            stats = harvest_contact_evidence(client.store, cfg)
            console.print(
                f"    Contact evidence: {stats['records']} clue(s) from stored jobs "
                f"({stats['names']} names, {stats['emails']} emails, "
                f"{stats['linkedin']} LinkedIn URLs)"
            )
        if getattr(args, "contacts_template", None):
            companies = contact_target_companies(
                client.store, limit=max_companies, min_openings=0
            )
            evidence = client.store.contact_evidence(limit=10000)
            rows = build_contact_template_rows(
                companies,
                evidence,
                role_hint=", ".join(list(matrix_titles)[:3]),
            )
            out_path = Path(args.contacts_template)
            write_contact_template(out_path, rows)
            console.print(
                f"    Contacts template: {out_path} "
                f"({len(companies)} companies, {len(rows)} persona slots)"
            )
        if getattr(args, "import_contacts", None):
            import_path = Path(args.import_contacts)
            rows = read_contact_rows(import_path)
            stats = import_contact_rows(client.store, rows)
            export_path = cfg.out_dir / "company_contacts.csv"
            exported = select_top_contacts(
                merged_contact_rows(client.store), per_company=3
            )
            write_company_contacts_csv(export_path, exported)
            console.print(
                f"    Imported contacts: {stats['imported']} row(s), "
                f"{stats['skipped']} skipped, {stats['companies']} companies"
            )
            console.print(f"    Contacts export: {export_path} ({len(exported)} row(s))")
        if getattr(args, "export_contacts", None):
            export_path = Path(args.export_contacts)
            exported = select_top_contacts(
                merged_contact_rows(client.store), per_company=3
            )
            write_company_contacts_csv(export_path, exported)
            console.print(f"    Contacts export: {export_path} ({len(exported)} row(s))")
        return 0

    run_search(SearchRequest.from_args(args), console=console, show_banner=False, cfg=cfg)
    return 0


if __name__ == "__main__":
    sys.exit(main())

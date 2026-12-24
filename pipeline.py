#!/usr/bin/env python3
"""Typed search facade and result model (Phase 3).

``run_search(SearchRequest(...))`` is the programmatic entry point equivalent
to a normal CLI run.  It reuses the exact pipeline steps as ``main.py`` and
writes ``<out_dir>/run_summary.json`` alongside the CSV/XLSX outputs.
"""
from __future__ import annotations

import argparse
import json
from dataclasses import asdict, dataclass, field
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from rich import box
from rich.console import Console
from rich.panel import Panel
from rich.table import Table

from cache_db import StateStore, content_key, job_fingerprint, normalize_company_key
from contacts import extract_contact_evidence, extract_from_payload, infer_next_role
from scoring import DEFAULT_WEIGHTS, score_job

from models import *  # noqa: F401,F403
from normalize import canonicalize_url, canonical_dedupe_key, dedupe_jobs, normalize_job_fields  # noqa: F401
from http_client import Client, RawCache, check_robots
from filters import (
    is_google_host, is_google_url, is_google_form_url, extract_google_form_url,
    detect_form_url, enrich_and_filter, dedupe, company_key, best_per_company,
    drop_republished, is_india_or_remote, build_india_remote_dump, score_and_sort,
)
from exporters import (
    write_csv, write_apply_list, write_wide_dump, validate_jobs, write_validation_report,
    style_sheet, add_hyperlinks, write_workbook, write_source_yield_csv,
    write_contact_template, write_company_contacts_csv,
)
from discovery import (
    board_key_from_url, load_seed_packs, load_boards_file, harvest_boards_from_jobs,
    save_boards_file, _discovery_url, _discovery_has_jobs, company_slugs, load_company_names,
    discover_boards, harvest_jobs_into_registry, harvest_stored_data_into_registry,
    probe_candidate_boards, check_all_boards,
)
from contacts_pipeline import (
    harvest_contact_evidence, contact_target_companies, build_contact_template_rows,
    read_contact_rows, import_contact_rows, merged_contact_rows, select_top_contacts,
    harvest_evidence_from_jobs, build_company_contact_sheet_rows,
)
from runtime_utils import format_duration, percentile, robust_average, RunHistory, RunEstimator, EstimateColumn
from sources.registry import SOURCES, BOARD_SITES, FEED_SOURCES, DISCOVERY_SITES, fetchers_for, probe_url_for
from resolve import Resolution, resolve_url, resolve_many, run_resolve  # noqa: F401


@dataclass(frozen=True)
class SearchRequest:
    """Typed, transport-independent search request.

    Mirrors the CLI overrides; any omitted field falls back to ``.env`` /
    ``data/search_terms.csv`` / ``Config`` defaults.  ``to_config()`` converts
    it to the ``Config`` consumed by the scraper modules.
    """

    out: str | None = None
    boards_file: str | None = None
    env_file: str = ".env"
    titles: str | None = None
    locations: str | None = None
    sites: str | None = None
    max_boards: int | None = None
    delay: float | None = None
    workers: int | None = None
    no_raw_cache: bool = False
    no_state_db: bool = False
    keep_reposts: bool = False
    no_india_only: bool = False
    us_visa_friendly: bool = False
    no_robots_check: bool = False
    quick: bool = False
    discover: bool = False
    no_auto_discover: bool = False
    discover_probes: int | None = None
    check_boards: bool = False
    resolve: list[str] | None = None
    resolve_json: bool = False
    dry_run: bool = False
    evolve: bool = False

    @classmethod
    def from_args(cls, args: argparse.Namespace | SimpleNamespace) -> "SearchRequest":
        fields = {f.name for f in cls.__dataclass_fields__.values()}
        kwargs = {name: getattr(args, name) for name in fields if hasattr(args, name)}
        if "resolve_json" in fields and not kwargs.get("resolve_json"):
            if getattr(args, "json", False):
                kwargs["resolve_json"] = True
        return cls(**kwargs)

    def to_namespace(self) -> SimpleNamespace:
        return SimpleNamespace(**asdict(self))

    def to_config(self) -> Config:
        return Config.from_env(self.to_namespace())


@dataclass
class RunResult:
    """Typed outcome of one ``run_search`` call."""

    mode: str = "scrape"
    version: str = VERSION
    run_id: int = 0
    started_at: str = ""
    finished_at: str = ""
    duration_seconds: float = 0.0
    sites: list[str] = field(default_factory=list)
    boards_scanned: dict[str, list[str]] = field(default_factory=dict)
    boards_scraped: int = 0
    stats_by_site: dict[str, dict[str, int]] = field(default_factory=dict)
    jobs_scraped: int = 0
    jobs_kept: int = 0
    jobs_new: int = 0
    jobs: list[Job] = field(default_factory=list)
    new_jobs: list[Job] = field(default_factory=list)
    wide_rows: list[Job] = field(default_factory=list)
    outputs: dict[str, str] = field(default_factory=dict)
    validation: dict[str, Any] = field(default_factory=dict)
    growth: dict[str, Any] = field(default_factory=dict)
    state: dict[str, Any] = field(default_factory=dict)
    warnings: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    plan: dict[str, Any] | None = None
    summary_path: Path | None = None

    def to_dict(self) -> dict[str, Any]:
        """JSON-serializable summary (metadata and counts, not full job rows)."""
        return {
            "mode": self.mode,
            "version": self.version,
            "run_id": self.run_id,
            "started_at": self.started_at,
            "finished_at": self.finished_at,
            "duration_seconds": round(self.duration_seconds, 2),
            "sites": self.sites,
            "boards_scanned": self.boards_scanned,
            "boards_scraped": self.boards_scraped,
            "jobs_scraped": self.jobs_scraped,
            "jobs_kept": self.jobs_kept,
            "jobs_new": self.jobs_new,
            "stats_by_site": self.stats_by_site,
            "outputs": self.outputs,
            "validation": self.validation,
            "growth": self.growth,
            "state": self.state,
            "warnings": self.warnings,
            "errors": self.errors,
            "plan": self.plan,
        }

    def write_summary(self, out_dir: Path, name: str = "run_summary.json") -> Path:
        path = out_dir / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            json.dumps(self.to_dict(), indent=2, ensure_ascii=False) + "\n",
            encoding="utf-8",
        )
        self.summary_path = path
        return path


def render_banner(cfg: Config, console: Console) -> tuple[datetime, RunHistory]:
    """Print the startup panels and return the run clock + history."""
    started = now_utc()
    history = RunHistory(cfg.run_history_file)

    matrix_titles = cfg.matrix.titles if cfg.matrix else cfg.titles
    matrix_locations = cfg.matrix.locations if cfg.matrix else cfg.locations
    enabled_map = (
        cfg.matrix.cells
        if cfg.matrix
        else {title: list(matrix_locations) for title in matrix_titles}
    )

    title_width = max([len(title) for title in matrix_titles] + [5])
    loc_width = max([len(loc) for loc in matrix_locations] + [5])
    grid_width = title_width + 2 + len(matrix_locations) * (loc_width + 2)
    if grid_width <= max(console.width - 12, 40):
        lines = [
            "TITLE".ljust(title_width) + "  " + "  ".join(
                loc.ljust(loc_width) for loc in matrix_locations
            ),
            "-" * title_width + "  " + "  ".join(
                "-" * loc_width for _ in matrix_locations
            ),
        ]
        for title in matrix_titles:
            enabled = set(enabled_map.get(title, []))
            cells = "  ".join(
                ("1" if loc in enabled else "0").ljust(loc_width)
                for loc in matrix_locations
            )
            lines.append(title.ljust(title_width) + "  " + cells)
    else:
        lines = []
        for loc in matrix_locations:
            hits = [t for t in matrix_titles if loc in set(enabled_map.get(t, []))]
            lines.append(
                f"{loc.ljust(title_width)} : {', '.join(hits) if hits else '(none)'}"
            )

    console.print(
        Panel(
            f"[bold]Job Board Scraper[/bold] v{VERSION}\n"
            f"Titles    : {', '.join(cfg.titles)}\n"
            f"Locations : {', '.join(cfg.locations)}\n"
            f"Matrix    : {cfg.search_terms_file.resolve()}"
            f"{'' if cfg.matrix else ' (created - edit it to change the search)'}\n"
            f"Started   : {iso_utc(started)} UTC  |  {iso_local(started)}\n"
            f"Output    : {cfg.out_dir.resolve()}",
            box=box.ROUNDED,
            border_style="cyan",
        )
    )
    console.print(
        Panel(
            "\n".join(lines),
            title="Search term matrix",
            subtitle="edit the CSV to change the search",
            box=box.ROUNDED,
            border_style="cyan",
        )
    )
    console.print()

    return started, history


def run_search(
    request: SearchRequest | None = None,
    *,
    console: Console | None = None,
    show_banner: bool = True,
    cfg: Config | None = None,
) -> RunResult:
    """Execute one full search and return a typed ``RunResult``.

    Also writes ``<out_dir>/run_summary.json`` (default out/results/run_summary.json).
    """
    request = request or SearchRequest()
    cfg = cfg if cfg is not None else request.to_config()
    console = console or Console()
    if request.resolve:
        run_resolve(request.resolve, console, cfg, as_json=request.resolve_json)
        return RunResult(mode="resolve")
    if request.dry_run or request.evolve:
        # Local imports keep surfaces <-> pipeline acyclic.
        from surfaces import run_dry_run, run_evolve
        if request.dry_run:
            plan = run_dry_run(cfg, console)
            return RunResult(mode="dry_run", plan=plan.to_dict())
        stats = run_evolve(cfg, console)
        return RunResult(mode="evolve", growth=stats)
    if show_banner:
        started, history = render_banner(cfg, console)
    else:
        started = now_utc()
        history = RunHistory(cfg.run_history_file)
    args = request.to_namespace()
    client = Client(cfg)
    warnings: list[str] = []
    errors: list[str] = []
    run_id = 0
    if client.store is not None:
        run_id = client.store.begin_run(
            iso_utc(started),
            notes=(
                f"auto_discover={int(cfg.auto_discover)}, "
                f"discovery_probe_limit={cfg.discovery_probe_limit}, "
                f"max_boards_per_site={cfg.max_boards_per_site}"
            ),
        )

    # 1. Board list ----------------------------------------------------------
    # Boards come from the curated seed packs and the on-disk cache.  No
    # web-search discovery step is needed.
    notes: list[str] = []
    console.rule("[1/4] Loading cached board list")

    # Load / merge the board cache ------------------------------------------
    boards = load_boards_file(cfg.boards_file, cfg)
    for site in cfg.sites:
        boards.setdefault(site, [])
        # Seed boards first, then the accumulated cache fills the remaining
        # budget.
        boards[site] = list(dict.fromkeys(boards[site]))
    if getattr(args, "discover", False):
        console.rule("[1/4] Discovering boards from companies.txt")
        company_names = load_company_names(cfg.data_dir / "companies.txt")
        if client.store is not None:
            for name in company_names:
                client.store.upsert_company(
                    name, source="company_seed", discovery_source="discover",
                    confidence=0.8,
                )
        discovered = discover_boards(
            client, cfg, boards, company_names, limit=cfg.discovery_probe_limit
        )
        added = 0
        for site, found_boards in discovered.items():
            bucket = boards.setdefault(site, [])
            for found_board in found_boards:
                if client.store is not None:
                    client.store.upsert_board_candidate(
                        site, found_board, source="discover", confidence=0.9,
                        status="active",
                    )
                    client.store.record_candidate_probe(
                        site, found_board, True, jobs=1
                    )
                    client.store.upsert_board(
                        site, found_board, source="discover", reenable=True
                    )
                if found_board not in bucket:
                    bucket.append(found_board)
                    added += 1
        console.print(
            f"    Checked {len(company_names)} companies, "
            f"found {added} new live board(s): "
            + (", ".join(
                f"{s} +{len(b)}" for s, b in sorted(discovered.items())
            ) or "none")
        )
    if cfg.persist_boards:
        save_boards_file(cfg.boards_file, boards)
        console.print(
            f"    Board cache: {cfg.boards_file} "
            f"({sum(len(v) for v in boards.values())} boards)"
        )

    # Keep the health registry in sync with what the files say.  reenable=False
    # is deliberate: a board that health disabled must stay disabled even though
    # the seed packs and boards.csv mention it again on every run.
    if client.store is not None:
        client.store.upsert_boards(
            {s: bs for s, bs in boards.items() if s in BOARD_SITES},
            source="seed",
            reenable=False,
        )
    if getattr(args, "check_boards", False):
        console.rule("[1/1] Checking every cached board")
        report_path, probe_results = check_all_boards(client, boards, cfg.out_dir)
        counts: dict[str, int] = {}
        dead_by_site: dict[str, list[str]] = {}
        for site, board, status, _error in probe_results:
            counts[status] = counts.get(status, 0) + 1
            if status == "dead":
                dead_by_site.setdefault(site, []).append(board)
        console.print(
            f"    Probed {len(probe_results)} board(s): "
            f"[green]{counts.get('ok', 0)} ok[/green], "
            f"[red]{counts.get('dead', 0)} dead[/red], "
            f"{counts.get('skip', 0)} skipped"
        )
        for site in sorted(dead_by_site):
            console.print(
                f"    [red]{site}[/red]: {', '.join(sorted(dead_by_site[site]))}"
            )
        if client.store is not None:
            remaining = []
            for site in cfg.sites:
                if site in BOARD_SITES:
                    remaining.extend(client.store.boards_for(site))
            console.print(
                f"    Healthy boards left in state.db: {len(remaining)} "
                f"(dead boards are not retried)"
            )
        console.print(f"    Report: {report_path}")
        return RunResult(
            mode="check_boards",
            started_at=iso_utc(started),
            finished_at=iso_utc(now_utc()),
            duration_seconds=(now_utc() - started).total_seconds(),
            run_id=run_id,
            warnings=warnings,
        )
    # Self-evolving step: mine data we already have for companies and boards,
    # then probe a small capped batch.  Candidates never enter the scrape list
    # until a probe shows the board actually returns jobs.
    discovery_stats = {"companies": 0, "candidates": 0}
    promoted_candidates = dead_candidates = 0
    if cfg.auto_discover and client.store is not None:
        discovery_stats = harvest_stored_data_into_registry(client, cfg)
        promoted_candidates, dead_candidates = probe_candidate_boards(
            client, cfg, boards
        )
        console.print(
            f"    [dim]Registry: +{discovery_stats['companies']} company(ies), "
            f"+{discovery_stats['candidates']} board candidate(s); "
            f"probed {promoted_candidates + dead_candidates}, "
            f"promoted {promoted_candidates}[/dim]"
        )

    # If a board has been scanned in the past 3 runs, skip it for at least the
    # next 2 runs (cool-down). We look back through run history.
    def _should_skip_board(site: str, board: str, hist: RunHistory) -> bool:
        if site in FEED_SOURCES:
            # Query/feed sources have no board identity to cool down, and their
            # content is fresh every run.
            return False
        # Look at most recent runs first
        runs = list(reversed(hist.entries))
        seen_count = 0
        runs_checked = 0
        for run in runs:
            boards_scanned = run.get("boards_scanned") or {}
            if isinstance(boards_scanned, dict):
                scanned_list = boards_scanned.get(site) or []
            else:
                scanned_list = []
            if board in scanned_list:
                seen_count += 1
            runs_checked += 1
            if runs_checked >= 5:  # look back enough to be safe
                break
        # If it appeared in all of the last 3 runs we looked at consecutively
        # starting from most recent? Or simply appeared >=3 times in recent runs
        # and we need to enforce cooldown of >=2 runs - skip if seen in past 3 runs
        return False

    scrape_lists: dict[str, list[str]] = {}
    health_skipped = 0
    budget_totals = {"proven": 0, "exploration": 0, "recovery": 0, "skipped": 0}
    for site in cfg.sites:
        candidates = list(boards.get(site, []))
        if client.store is not None and site in BOARD_SITES:
            # The budget selects healthy, cooldown and exploration boards; only
            # disabled boards are removed here so a backing-off board can still
            # use its small recovery slot.
            meta = client.store.board_meta(site)
            enabled_boards = []
            for board in candidates:
                row = meta.get(board, {})
                if int(row.get("enabled", 1) or 0):
                    enabled_boards.append(board)
                else:
                    health_skipped += 1
            pending = client.store.pending_candidates(
                site, limit=cfg.max_boards_per_site
            )
            candidates, used = client.store.select_boards_for_run(
                site,
                enabled_boards,
                cfg.max_boards_per_site,
                exploration_boards=pending,
                exploration_ratio=cfg.exploration_ratio,
                recovery_ratio=cfg.recovery_ratio,
            )
            for key in budget_totals:
                budget_totals[key] += int(used.get(key, 0))
        else:
            candidates = candidates[: cfg.max_boards_per_site]
        filtered = []
        for board in candidates:
            if _should_skip_board(site, board, history):
                continue
            filtered.append(board)
        scrape_lists[site] = filtered
    if health_skipped:
        console.print(
            f"    [dim]Skipped {health_skipped} disabled board(s)[/dim]"
        )
    if client.store is not None:
        console.print(
            "    [dim]Board budget: "
            f"{budget_totals['proven']} proven, "
            f"{budget_totals['exploration']} exploration, "
            f"{budget_totals['recovery']} recovery[/dim]"
        )

    # 3. Scrape --------------------------------------------------------------
    fetchers = fetchers_for(client, cfg)
    total_units = sum(
        len(scrape_lists.get(site, []))
        for site in cfg.sites
    )

    estimator = RunEstimator(history.runs, total_units)
    if estimator.samples_used:
        console.print(
            f"    [dim]Timing estimate from {estimator.previous_run_count} previous run(s): "
            f"average {format_duration(estimator.avg_run_seconds)} over {estimator.scope} "
            f"({estimator.samples_used} inlier(s), {estimator.outliers_removed} outlier(s) "
            f"removed, {estimator.rate:.1f}s/board) "
            f"-> {format_duration(estimator.historical_total)} expected for "
            f"{total_units} board(s)[/dim]"
        )
    else:
        console.print("    [dim]No previous run timings yet - this run builds the baseline[/dim]")

    console.rule("[2/4] Scraping boards")
    fetched_by_site: dict[str, list[Job]] = {}
    board_count = 0
    with Progress(
        SpinnerColumn(),
        TextColumn("[bold blue]{task.description}"),
        BarColumn(bar_width=30),
        MofNCompleteColumn(),
        TimeElapsedColumn(),
        EstimateColumn(estimator),
        console=console,
        transient=False,
    ) as progress:
        task = progress.add_task("Scraping boards", total=total_units)
        board_tasks = [
            (site, board)
            for site in cfg.sites
            for board in scrape_lists.get(site, [])
        ]
        collected_by_site: dict[str, list[Job]] = {
            site: [] for site in cfg.sites
        }
        # Jobs returned per (site, board).  Only boards that actually yielded a
        # row are allowed to close missing jobs in the state store, so a
        # transient failure never looks like "every job was removed".
        board_yield: dict[tuple[str, str], int] = {}
        source_stats: dict[tuple[str, str, str], dict[str, Any]] = {}
        board_started: dict[tuple[str, str], float] = {}

        def add_source_stat(
            site: str, board: str, query: str = "", **values: Any
        ) -> None:
            row = source_stats.setdefault(
                (site, board, query),
                {"site": site, "board": board, "query": query},
            )
            for key, value in values.items():
                if isinstance(value, (int, float)) and not isinstance(value, bool):
                    row[key] = float(row.get(key, 0)) + float(value)
                else:
                    row[key] = value

        if board_tasks:
            def run_board(site: str, board: str) -> list[Job]:
                # Tag the worker thread so Client can attribute HTTP results to
                # this board even though the fetcher swallows its exceptions.
                board_started[(site, board)] = time.monotonic()
                client.begin_board(site, board)
                return fetchers[site](board)

            with ThreadPoolExecutor(
                max_workers=max(1, min(cfg.workers, len(board_tasks)))
            ) as pool:
                future_to_board = {
                    pool.submit(run_board, site, board): (site, board)
                    for site, board in board_tasks
                }
                for future in as_completed(future_to_board):
                    site, board = future_to_board[future]
                    jobs: list[Job] = []
                    raised = False
                    try:
                        jobs = future.result()
                        collected_by_site[site].extend(jobs)
                    except Exception as exc:  # noqa: BLE001
                        raised = True
                        progress.console.print(
                            f"    [red]{site}[/red] {board}: {exc}", markup=True
                        )
                    failed, error = client.board_outcome(site, board)
                    if raised and not failed:
                        failed, error = True, error or "unhandled fetch error"
                    duration = max(
                        0.0, time.monotonic() - board_started.get(
                            (site, board), time.monotonic()
                        )
                    )
                    detail_failures = (
                        client.detail_failure_count(site, board)
                        if hasattr(client, "detail_failure_count") else 0
                    )
                    add_source_stat(
                        site, board,
                        scraped=len(jobs),
                        requests=client.board_request_counts(site, board),
                        duration=duration,
                        detail_failures=detail_failures,
                        error=error if failed else "",
                    )
                    if client.store is not None and site in BOARD_SITES:
                        client.store.record_board_result(
                            site, board,
                            ok=not failed,
                            jobs=len(jobs),
                            error=error,
                            duration=duration,
                        )
                    board_yield[(site, board)] = len(jobs)
                    progress.console.print(f"    [dim]{site:11}[/dim] {board}")
                    board_count += 1
                    estimator.advance()
                    progress.advance(task)
        fetched_by_site.update(collected_by_site)



    # fetch -> normalize -> filter -> dedupe -> upsert
    for fetched in fetched_by_site.values():
        normalize_job_fields(fetched)

    per_site: dict[str, list[Job]] = {}
    stats_by_site: dict[str, dict[str, int]] = {}
    for site, fetched in fetched_by_site.items():
        kept, stats = enrich_and_filter(fetched, cfg)
        per_site[site] = kept
        stats_by_site[site] = stats

    # Attribute kept rows back to their board so the growth loop can tell a
    # high-volume zero-yield board from a small board that actually produces.
    raw_by_board: dict[tuple[str, str], list[Job]] = {}
    for site, fetched in fetched_by_site.items():
        for job in fetched:
            raw_by_board.setdefault(
                (site, job.board or site), []
            ).append(job)
    kept_by_board: dict[tuple[str, str], list[Job]] = {}
    for site, kept in per_site.items():
        for job in kept:
            kept_by_board.setdefault(
                (site, job.board or site), []
            ).append(job)
    for (site, board), jobs in kept_by_board.items():
        companies = {company_key(job.company) for job in jobs if company_key(job.company)}
        apply_links = sum(
            1 for job in jobs if (job.apply_url or "").strip() or (job.form_url or "").strip()
        )
        add_source_stat(
            site, board,
            kept=len(jobs),
            unique_companies=len(companies),
            apply_links=apply_links,
        )
        queries: dict[str, int] = {}
        for job in jobs:
            if job.matched_title:
                queries[job.matched_title] = queries.get(job.matched_title, 0) + 1
        for query, count in queries.items():
            add_source_stat(site, board, query, kept=count)

    # Everything India / remote-India that the strict filters threw away, kept
    # as a browsable CSV so a rejected role can still be reconsidered.
    wide_rows = build_india_remote_dump(fetched_by_site, cfg)
    wide_reposts_hidden: list[Job] = []
    if cfg.suppress_reposts and client.store is not None:
        wide_rows, wide_reposts_hidden = drop_republished(wide_rows, client.store)
    score_and_sort(wide_rows)

    # 4. Write ---------------------------------------------------------------
    console.rule("[3/4] Writing output files")
    cfg.out_dir.mkdir(parents=True, exist_ok=True)
    all_jobs: list[Job] = []
    for site in sorted(per_site):
        all_jobs.extend(per_site[site])
    all_jobs = score_and_sort(all_jobs)
    all_jobs = dedupe(all_jobs)
    reposts_hidden: list[Job] = []
    if cfg.suppress_reposts and client.store is not None:
        all_jobs, reposts_hidden = drop_republished(all_jobs, client.store)
    all_jobs = best_per_company(all_jobs)
    score_and_sort(all_jobs)

    # Rebuild the per-site buckets from the filtered list so the site CSVs, the
    # workbook and the apply lists all agree on what survived.
    per_site = {site: [] for site in per_site}
    for job in all_jobs:
        per_site.setdefault(job.site, []).append(job)

    summary: list[tuple[str, ...]] = []
    for site in sorted(per_site):
        jobs = score_and_sort(per_site[site])
        csv_path = cfg.out_dir / f"{site}.csv"
        write_csv(csv_path, jobs)
        per_site[site] = jobs
        summary.append((site, len(jobs), csv_path.name))

    # --- Tier 3.1: persistent seen-jobs state + delta ---------------------- #
    # Harvest employer ATS links out of the rows we just scraped, so the next
    # run can scrape those boards directly (free coverage, no search credits).
    fetched_rows = [
        job for site_jobs in fetched_by_site.values() for job in site_jobs
    ]
    registry_stats = harvest_jobs_into_registry(
        fetched_rows, cfg, client.store, source="fetched"
    )
    harvested = harvest_boards_from_jobs(fetched_rows, cfg, client.store)
    for site, boards_found in harvested.items():
        bucket = boards.setdefault(site, [])
        for board in boards_found:
            if board not in bucket:
                bucket.append(board)
    if harvested and cfg.persist_boards:
        save_boards_file(cfg.boards_file, boards)

    sync_result = JobSyncResult()
    new_jobs: list[Job] = []
    state_db_enabled = client.store is not None
    if state_db_enabled:
        scope = [
            (site, board)
            for (site, board), count in board_yield.items()
            if count > 0
        ]
        entries = [job.state_entry() for job in all_jobs]
        try:
            sync_result = client.store.sync_jobs(
                entries, scope, seen_at=iso_utc(started)
            )
            # Remember the first posting behind every company+title pair so a
            # relist under a fresh job id is recognised next run.  Hidden
            # relists are logged too so repost_count reflects the churn.
            client.store.record_content(entries, seen_at=iso_utc(started))
            if reposts_hidden:
                client.store.record_content(
                    [job.state_entry() for job in reposts_hidden],
                    seen_at=iso_utc(started),
                )
        except Exception as exc:  # noqa: BLE001 - never lose the scrape over state
            warnings.append(f"state store update failed: {exc}")
            print(f"    ! state store update failed: {exc}")
        new_fingerprints = set(sync_result.new)
        for job in all_jobs:
            job.is_new = job.fingerprint in new_fingerprints
        new_jobs = [job for job in all_jobs if job.is_new]

        # Refresh the company registry with this run's raw sightings and kept
        # roles.  Opening counts come from the freshly synced jobs table.
        observations: dict[tuple[str, str, str], dict[str, Any]] = {}
        for (site, board), jobs in raw_by_board.items():
            for job in jobs:
                key = company_key(job.company)
                if not key:
                    continue
                record = observations.setdefault(
                    (key, site, board),
                    {"company": job.company, "site": site, "board": board,
                     "source": "fetched", "seen": 0, "kept": 0},
                )
                record["seen"] += 1
        for (site, board), jobs in kept_by_board.items():
            for job in jobs:
                key = company_key(job.company)
                if not key:
                    continue
                record = observations.setdefault(
                    (key, site, board),
                    {"company": job.company, "site": site, "board": board,
                     "source": "fetched", "seen": 0, "kept": 0},
                )
                record["kept"] += 1
        try:
            client.store.update_company_observations(
                observations.values(), seen_at=iso_utc(started)
            )
        except Exception as exc:  # noqa: BLE001 - state must never lose the scrape
            warnings.append(f"company registry update failed: {exc}")
            print(f"    ! company registry update failed: {exc}")

    # Build the same-day contact sheet from the final kept jobs.  Failures are
    # advisory: the scrape and workbook must still complete without state.
    contact_sheet_rows: list[dict[str, Any]] = []
    contact_sheet_stats = {"companies": 0, "manual": 0, "evidence": 0, "clues": 0}
    try:
        clue_stats = harvest_evidence_from_jobs(client.store, all_jobs, cfg)
        contact_sheet_rows, contact_sheet_stats = build_company_contact_sheet_rows(
            client.store, all_jobs
        )
        contact_sheet_stats["clues"] = clue_stats["records"]
    except Exception as exc:  # noqa: BLE001 - contacts are optional enhancement
        warnings.append(f"contact sheet skipped: {exc}")
        print(f"    ! contact sheet skipped: {exc}")

    # Source telemetry is written even with --no-state-db so the CSV can still
    # be inspected; the DB copy is what future budget decisions read.
    source_rows: list[dict[str, Any]] = []
    for row in source_stats.values():
        item = dict(row)
        item["run_id"] = run_id
        item["duration_seconds"] = float(item.get("duration") or 0)
        source_rows.append(item)
        if client.store is not None:
            try:
                client.store.record_source_stats(
                    run_id,
                    str(item.get("site") or ""),
                    str(item.get("board") or ""),
                    query=str(item.get("query") or ""),
                    scraped=int(item.get("scraped") or 0),
                    kept=int(item.get("kept") or 0),
                    unique_companies=int(item.get("unique_companies") or 0),
                    apply_links=int(item.get("apply_links") or 0),
                    detail_failures=int(item.get("detail_failures") or 0),
                    requests=int(item.get("requests") or 0),
                    duration=float(item.get("duration") or 0),
                    error=str(item.get("error") or ""),
                )
            except Exception as exc:  # noqa: BLE001 - telemetry is non-fatal
                warnings.append(f"source telemetry update failed: {exc}")
                print(f"    ! source telemetry update failed: {exc}")
    source_yield_path = write_source_yield_csv(
        cfg.out_dir / "source_yield.csv", source_rows
    )

    # Stamp the apply list so each run keeps its own copy instead of overwriting.
    apply_list_name = f"apply_list-{started.strftime('%Y%m%d-%H%M%S')}.csv"
    apply_list_path = write_apply_list(cfg.out_dir / apply_list_name, all_jobs)
    top10_path = write_apply_list(cfg.out_dir / "top10_today.csv", all_jobs, limit=10)
    new_jobs_path: Path | None = None
    if state_db_enabled:
        new_jobs_path = write_csv(
            cfg.out_dir / f"new_jobs-{started.strftime('%Y%m%d-%H%M%S')}.csv",
            new_jobs,
        )
    wide_path = write_wide_dump(cfg.out_dir / "india_remote_all.csv", wide_rows)
    total_scraped = sum(stats["scraped"] for stats in stats_by_site.values())
    validation = validate_jobs(all_jobs, cfg, scraped=total_scraped)

    robots_findings: list[tuple[str, str]] = []
    if cfg.robots_check:
        robots_findings = check_robots(
            client, {site: scrape_lists.get(site, []) for site in cfg.sites}
        )
        blocked = [host for host, verdict in robots_findings if "DISALLOWED" in verdict]
        validation.add(
            "robots.txt", not blocked,
            f"{len(robots_findings)} host(s) checked"
            + (f", {len(blocked)} disallow the path used: {', '.join(blocked)}" if blocked else ""),
        )
    validation_path = write_validation_report(
        cfg.out_dir / "validation_report.txt", validation
    )

    finished = now_utc()
    duration = (finished - started).total_seconds()

    run_info: list[tuple[str, str]] = [
        ("Script", f"main.py v{VERSION}"),
        ("Run started (UTC)", iso_utc(started)),
        ("Run started (local)", iso_local(started)),
        ("Run finished (UTC)", iso_utc(finished)),
        ("Run finished (local)", iso_local(finished)),
        ("Duration (seconds)", f"{duration:.1f}"),
        ("Duration (human)", format_duration(duration)),
        ("Estimated total (seconds)", f"{estimator.expected_total():.1f}"),
        ("Previous runs recorded", str(estimator.previous_run_count)),
        ("Previous runs used (inliers)", str(estimator.samples_used)),
        ("Previous runs discarded (outliers)", str(estimator.outliers_removed)),
        ("Average previous run", format_duration(estimator.avg_run_seconds)),
        ("Average computed over", estimator.scope),
        ("Average seconds per board", f"{estimator.rate:.2f}"),
        ("Title keywords", ", ".join(cfg.titles)),
        ("Location keywords", ", ".join(cfg.locations)),
        ("Require location match", str(cfg.require_location_match)),
        ("India only", str(cfg.india_only)),
        ("US visa-friendly", str(cfg.us_visa_friendly)),
        ("HTTP requests made", str(client.request_count)),
        ("Boards scraped", str(board_count)),
        ("Boards file", str(cfg.boards_file.resolve())),
        ("Run history file", str(cfg.run_history_file.resolve())),
        ("Apply list", str(apply_list_path.resolve())),
        ("Top 10 today", str(top10_path.resolve())),
        (
            "Google Form links",
            str(sum(1 for job in all_jobs if (job.form_url or "").strip())),
        ),
        ("India/remote dump", f"{len(wide_rows)} rows - {wide_path.resolve()}"),
        ("India/remote dump rows", str(len(wide_rows))),
        ("Validation report", str(validation_path.resolve())),
        ("Validation status", validation.status),
        ("Freshness window - boards (days)", str(cfg.max_age_days)),
        ("Raw cache hits", str(client.raw_cache.hits)),
        ("Raw cache stores", str(client.raw_cache.stores)),
        ("Raw cache directory", str(cfg.raw_cache_dir.resolve())),
        ("Sites scraped", ", ".join(cfg.sites)),
        (
            "State DB",
            str(cfg.state_db_file.resolve()) if state_db_enabled else "disabled",
        ),
        ("New this run", str(len(new_jobs))),
        (
            "Repeat posts hidden",
            str(len(reposts_hidden) + len(wide_reposts_hidden)),
        ),
        ("Jobs seen in state", str(sync_result.seen)),
        ("Jobs closed", str(len(sync_result.closed))),
        ("Jobs changed", str(len(sync_result.changed))),
        ("Jobs reopened", str(len(sync_result.reopened))),
        (
            "New jobs CSV",
            str(new_jobs_path.resolve()) if new_jobs_path else "(disabled)",
        ),
        (
            "Boards harvested",
            ", ".join(
                f"{site}: {len(boards_found)}"
                for site, boards_found in sorted(harvested.items())
            )
            or "(none)",
        ),
        ("Auto discovery", str(cfg.auto_discover)),
        (
            "Company registry",
            f"+{registry_stats['companies']} companies, "
            f"+{registry_stats['candidates']} board candidates, "
            f"{promoted_candidates} promoted / {dead_candidates} dead probes",
        ),
        (
            "Board budget",
            f"{budget_totals['proven']} proven, "
            f"{budget_totals['exploration']} exploration, "
            f"{budget_totals['recovery']} recovery",
        ),
        ("Source yield report", str(source_yield_path.resolve())),
        (
            "Contact sheet",
            f"{contact_sheet_stats['companies']} companies, "
            f"{contact_sheet_stats['manual']} manual, "
            f"{contact_sheet_stats['evidence']} evidence, "
            f"{contact_sheet_stats['clues']} clue(s)",
        ),
    ]
    for host, verdict in robots_findings:
        run_info.append((f"robots.txt - {host}", verdict))
    run_info.extend((f"Note: {note}", "") for note in notes)
    for site, stats in sorted(stats_by_site.items()):
        run_info.append((f"Stats - {site}", (
            f"scraped={stats['scraped']}, kept={stats['kept']}, "
            f"no_title_match={stats['no_title_match']}, "
            f"no_location_match={stats['no_location_match']}, "
            f"us_location={stats['us_location']}, "
            f"visa_friendly_us={stats['visa_friendly_us']}, "
            f"non_india={stats['non_india']}, "
            f"too_senior={stats['too_senior']}, "
            f"too_old={stats['too_old']}"
        )))
    for site in sorted(boards):
        run_info.append((f"Boards - {site}", ", ".join(scrape_lists.get(site, [])) or "(none)"))

    workbook_path = cfg.out_dir / "jobs.xlsx"
    written = write_workbook(
        workbook_path,
        per_site,
        all_jobs,
        run_info,
        summary,
        new_jobs=new_jobs if state_db_enabled else None,
        contact_rows=contact_sheet_rows,
    )

    history.record({
        "started_at": iso_utc(started),
        "finished_at": iso_utc(finished),
        "duration_seconds": round(duration, 2),
        "board_count": board_count,
        "jobs_scraped": sum(stats["scraped"] for stats in stats_by_site.values()),
        "jobs_kept": len(all_jobs),
        "jobs_new": len(new_jobs),
        "jobs_closed": len(sync_result.closed),
        "boards_harvested": {
            site: list(boards_found) for site, boards_found in harvested.items()
        },
        "growth": {
            "companies_registered": registry_stats["companies"],
            "candidates_queued": registry_stats["candidates"],
            "candidates_promoted": promoted_candidates,
            "candidates_dead": dead_candidates,
            "board_budget": dict(budget_totals),
        },
        "sites": list(cfg.sites),
        "boards_scanned": {
            site: list(scrape_lists.get(site, [])) for site in cfg.sites
        },
    })
    if client.store is not None and run_id:
        client.store.finish_run(
            run_id,
            iso_utc(finished),
            jobs_seen=sync_result.seen,
            jobs_new=len(sync_result.new),
            jobs_closed=len(sync_result.closed),
            jobs_changed=len(sync_result.changed),
            notes=f"validation={validation.status}, jobs_kept={len(all_jobs)}",
        )
    console.rule("[4/4] Done")
    table = Table(box=box.ROUNDED, border_style="cyan", title="Results")
    table.add_column("Site", style="bold")
    table.add_column("Scraped", justify="right")
    table.add_column("Kept", justify="right")
    table.add_column("Duplicates", justify="right")
    table.add_column("No title match", justify="right")
    table.add_column("No location match", justify="right")
    table.add_column("US roles", justify="right")
    table.add_column("Non-India", justify="right")
    table.add_column("Too senior", justify="right")
    table.add_column("Too old", justify="right")
    table.add_column("CSV file", min_width=22)
    total_duplicates = 0
    for site in sorted(stats_by_site):
        stats = stats_by_site[site]
        kept = len(per_site.get(site, []))
        duplicates = max(0, stats["kept"] - kept)
        total_duplicates += duplicates
        table.add_row(
            site,
            str(stats["scraped"]),
            str(kept),
            str(duplicates),
            str(stats["no_title_match"]),
            str(stats["no_location_match"]),
            str(stats["us_location"]),
            str(stats["non_india"]),
            str(stats["too_senior"]),
            str(stats["too_old"]),
            f"{site}.csv",
        )
    table.add_row("[bold]TOTAL[/bold]", "", f"[bold]{len(all_jobs)}[/bold]",
                  str(total_duplicates), "", "", "", "", "", "",
                  f"{written.name}")
    console.print(table)
    if cfg.us_visa_friendly:
        visa_count = sum(
            stats["visa_friendly_us"] for stats in stats_by_site.values()
        )
        console.print(
            f"    US visa-friendly: {visa_count} role(s) kept by the opt-in filter "
            "(text mentions sponsorship/OPT/CPT and no explicit refusal)"
        )
    timing = (
        f"    Duration: {format_duration(duration)}  |  "
        f"estimated {format_duration(estimator.expected_total())}"
    )
    if estimator.samples_used:
        timing += (
            f"  |  previous average {format_duration(estimator.avg_run_seconds)} "
            f"over {estimator.scope} "
            f"({estimator.samples_used} inlier(s), {estimator.outliers_removed} outlier(s) "
            f"of {estimator.previous_run_count})"
        )
    console.print(timing)
    sheet_names = f"Run Info, Summary, {len(per_site)} site sheets, All Jobs"
    if new_jobs is not None:
        sheet_names += ", New This Run"
    sheet_names += f", {COMPANY_CONTACT_SHEET}"
    console.print(f"    Excel: {written}  ({sheet_names})")
    if state_db_enabled and new_jobs_path is not None:
        console.print(
            f"    New this run: {len(new_jobs)} job(s)  ->  {new_jobs_path}"
        )
        console.print(
            f"    State: {sync_result.seen} seen, {len(sync_result.new)} new, "
            f"{len(sync_result.changed)} changed, {len(sync_result.closed)} closed, "
            f"{len(sync_result.reopened)} reopened  ({cfg.state_db_file})"
        )
        hidden_reposts = len(reposts_hidden) + len(wide_reposts_hidden)
        if hidden_reposts:
            console.print(
                f"    Repeat posts hidden: {hidden_reposts} "
                "(same company+title relisted under a new id)"
            )
    else:
        console.print("    New this run: (state store disabled)")
    if harvested:
        console.print(
            "    Boards harvested: "
            + ", ".join(
                f"{site} +{len(boards_found)}"
                for site, boards_found in sorted(harvested.items())
            )
        )
    if cfg.auto_discover:
        console.print(
            f"    Growth: +{registry_stats['companies']} companies, "
            f"+{registry_stats['candidates']} candidates, "
            f"{promoted_candidates} board(s) promoted"
        )
    console.print(f"    Source yield: {source_yield_path}")
    console.print(f"    Apply list: {apply_list_path}")
    console.print(f"    Top 10 today: {top10_path}")
    console.print(
        f"    India/remote dump ({cfg.max_age_days}d): {wide_path} "
        f"({len(wide_rows)} rows)"
    )
    console.print(f"    Validation: {validation.status}  ->  {validation_path}")
    for name, level, detail in validation.checks:
        if level != "PASS":
            console.print(f"      [{level}] {name}: {detail}")
    disallowed = [host for host, verdict in robots_findings if "DISALLOWED" in verdict]
    if disallowed:
        console.print(
            f"    robots.txt: {len(disallowed)} host(s) disallow the path used "
            f"({', '.join(disallowed)}) - see the validation report"
        )
    elif robots_findings:
        console.print(f"    robots.txt: {len(robots_findings)} host(s) checked, no restriction hit")

    result = RunResult(
        mode="scrape",
        version=VERSION,
        run_id=run_id,
        started_at=iso_utc(started),
        finished_at=iso_utc(finished),
        duration_seconds=duration,
        sites=list(cfg.sites),
        boards_scanned={site: list(scrape_lists.get(site, [])) for site in cfg.sites},
        boards_scraped=board_count,
        stats_by_site=stats_by_site,
        jobs_scraped=sum(stats["scraped"] for stats in stats_by_site.values()),
        jobs_kept=len(all_jobs),
        jobs_new=len(new_jobs),
        jobs=all_jobs,
        new_jobs=new_jobs,
        wide_rows=wide_rows,
        outputs={
            "workbook": str(written.resolve()),
            "apply_list": str(apply_list_path.resolve()),
            "top10_today": str(top10_path.resolve()),
            "new_jobs_csv": str(new_jobs_path.resolve()) if new_jobs_path else "",
            "india_remote_dump": str(wide_path.resolve()),
            "validation_report": str(validation_path.resolve()),
            "source_yield": str(source_yield_path.resolve()),
            "run_summary": str((cfg.out_dir / "run_summary.json").resolve()),
        },
        validation={
            "status": validation.status,
            "checks": [list(check) for check in validation.checks],
        },
        growth={
            "companies_registered": registry_stats["companies"],
            "candidates_queued": registry_stats["candidates"],
            "candidates_promoted": promoted_candidates,
            "candidates_dead": dead_candidates,
            "boards_harvested": {
                site: list(boards_found) for site, boards_found in harvested.items()
            },
            "board_budget": dict(budget_totals),
        },
        state={
            "enabled": state_db_enabled,
            "jobs_seen": sync_result.seen,
            "jobs_new": len(sync_result.new),
            "jobs_closed": len(sync_result.closed),
            "jobs_changed": len(sync_result.changed),
            "jobs_reopened": len(sync_result.reopened),
            "reposts_hidden": len(reposts_hidden) + len(wide_reposts_hidden),
        },
        warnings=warnings + [
            f"robots.txt DISALLOWED for {host}"
            for host, verdict in robots_findings if "DISALLOWED" in verdict
        ],
        errors=errors,
    )
    result.write_summary(cfg.out_dir)
    return result

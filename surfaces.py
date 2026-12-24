#!/usr/bin/env python3
"""Optional surfaces and workers (Phase 6).

The normal CLI scrape is unchanged; these are opt-in entry points for
inspection, growth maintenance and programmatic callers:

* ``plan_run`` / ``render_plan`` — ``--dry-run``: offline run plan (no HTTP),
* ``run_evolve`` — ``--evolve``: growth harvest / capped candidate probe /
  telemetry export without a full scrape,
* ``scrape_jobs`` — JobSpy-style keyword facade returning a typed ``RunResult``.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from rich import box
from rich.console import Console
from rich.panel import Panel

from discovery import (
    harvest_stored_data_into_registry, load_boards_file, probe_candidate_boards,
    save_boards_file,
)
from exporters import write_source_yield_csv
from http_client import Client
from models import Config
from sources.registry import BOARD_SITES, FEED_SOURCES, SOURCES, probe_url_for


@dataclass(frozen=True)
class RunPlan:
    """Read-only description of what a normal scrape would do."""

    sites: list[str] = field(default_factory=list)
    sources: list[str] = field(default_factory=list)
    titles: list[str] = field(default_factory=list)
    locations: list[str] = field(default_factory=list)
    boards_by_site: dict[str, list[str]] = field(default_factory=dict)
    total_boards: int = 0
    probe_sample: dict[str, str] = field(default_factory=dict)
    outputs: dict[str, str] = field(default_factory=dict)
    budgets: dict[str, Any] = field(default_factory=dict)

    @property
    def board_sites(self) -> list[str]:
        return [site for site in self.sites if site in BOARD_SITES]

    def to_dict(self) -> dict[str, Any]:
        return {
            "sites": self.sites,
            "sources": self.sources,
            "titles": self.titles,
            "locations": self.locations,
            "boards_by_site": self.boards_by_site,
            "total_boards": self.total_boards,
            "probe_sample": self.probe_sample,
            "outputs": self.outputs,
            "budgets": self.budgets,
        }


def plan_run(cfg: Config) -> RunPlan:
    """Build the offline run plan from config + cached board list."""
    boards = load_boards_file(cfg.boards_file, cfg)
    by_site = {site: list(boards.get(site, [])) for site in cfg.sites}
    by_site.update({k: list(v) for k, v in boards.items() if k not in by_site})
    total = sum(len(v) for v in by_site.values())
    matrix_titles = cfg.matrix.titles if cfg.matrix else cfg.titles
    matrix_locations = cfg.matrix.locations if cfg.matrix else cfg.locations

    probe_sample: dict[str, str] = {}
    for site, bucket in by_site.items():
        if bucket and site in BOARD_SITES:
            url = probe_url_for(site, bucket[0])
            if url:
                probe_sample[site] = url
        elif site in FEED_SOURCES:
            url = probe_url_for(site, "feed")
            if url:
                probe_sample[site] = url

    out = cfg.out_dir
    outputs = {
        "workbook": str((out / "jobs.xlsx").resolve()),
        "per_site_csv": str(out.resolve()),
        "apply_list": str((out / "apply_list-<timestamp>.csv").resolve()),
        "top10_today": str((out / "top10_today.csv").resolve()),
        "india_remote_dump": str((out / "india_remote_all.csv").resolve()),
        "validation_report": str((out / "validation_report.txt").resolve()),
        "source_yield": str((out / "source_yield.csv").resolve()),
        "run_summary": str((out / "run_summary.json").resolve()),
    }
    budgets = {
        "max_boards_per_site": cfg.max_boards_per_site,
        "delay": cfg.delay,
        "workers": cfg.workers,
        "discovery_probe_limit": cfg.discovery_probe_limit,
        "max_age_days": cfg.max_age_days,
        "india_only": cfg.india_only,
        "us_visa_friendly": cfg.us_visa_friendly,
        "auto_discover": cfg.auto_discover,
        "raw_cache": cfg.use_raw_cache,
        "state_db": cfg.use_state_db,
        "suppress_reposts": cfg.suppress_reposts,
    }
    return RunPlan(
        sites=list(cfg.sites),
        sources=sorted(SOURCES),
        titles=list(matrix_titles),
        locations=list(matrix_locations),
        boards_by_site=by_site,
        total_boards=total,
        probe_sample=probe_sample,
        outputs=outputs,
        budgets=budgets,
    )


def render_plan(plan: RunPlan, console: Console | None = None) -> None:
    """Print the offline plan with rich panels (no HTTP requests)."""
    console = console or Console()

    def preview(items: list[str], limit: int = 8) -> str:
        shown = ", ".join(items[:limit])
        return shown + (f" ... (+{len(items) - limit} more)" if len(items) > limit else "")

    console.rule("[bold cyan]Dry run - no requests will be made[/bold cyan]")
    console.print(
        Panel(
            f"Sources   : {len(plan.sources)} registered, {len(plan.sites)} enabled\n"
            f"Board sites: {', '.join(plan.board_sites) or '(none)'}\n"
            f"Feed sources: {', '.join(s for s in plan.sites if s in FEED_SOURCES) or '(none)'}\n"
            f"Titles    : {preview(plan.titles)}\n"
            f"Locations : {preview(plan.locations)}\n"
            f"Board cache: {plan.total_boards} board(s) across {len(plan.boards_by_site)} site(s)\n"
            f"Workers   : {plan.budgets['workers']}  |  delay: {plan.budgets['delay']}s  |  "
            f"max boards/site: {plan.budgets['max_boards_per_site']}\n"
            f"India only: {plan.budgets['india_only']}  |  "
            f"US visa-friendly: {plan.budgets['us_visa_friendly']}",
            title="Run plan", box=box.ROUNDED, border_style="cyan",
        )
    )
    lines = [
        f"{site:16} {len(plan.boards_by_site.get(site, [])):4d} board(s)"
        + (f"   probe: {plan.probe_sample[site]}" if site in plan.probe_sample else "")
        for site in plan.sites
    ]
    console.print(Panel("\n".join(lines), title="Boards by site", box=box.ROUNDED))
    out_lines = [f"{key:20} {path}" for key, path in plan.outputs.items()]
    console.print(Panel("\n".join(out_lines), title="Output files", box=box.ROUNDED))


def run_dry_run(cfg: Config, console: Console | None = None) -> RunPlan:
    plan = plan_run(cfg)
    render_plan(plan, console)
    return plan


def run_evolve(
    cfg: Config,
    console: Console | None = None,
    *,
    probe: bool = True,
) -> dict[str, Any]:
    """Offline growth pass: mine stored data, optionally probe capped
    candidates, and refresh the source-yield telemetry export.

    Returns a stats dict with an ``"error"`` key if the state DB is disabled.
    """
    console = console or Console()
    if not cfg.use_state_db:
        console.print("[red]--evolve requires the state DB (remove --no-state-db).[/red]")
        return {"error": "state DB disabled"}
    client = Client(cfg)
    if client.store is None:
        console.print("[red]--evolve requires the state DB (remove --no-state-db).[/red]")
        return {"error": "state DB disabled"}

    try:
        stats: dict[str, Any] = harvest_stored_data_into_registry(client, cfg)
        boards = load_boards_file(cfg.boards_file, cfg)
        promoted, dead = 0, 0
        if probe and cfg.auto_discover and cfg.discovery_probe_limit > 0:
            promoted, dead = probe_candidate_boards(client, cfg, boards)
            if promoted and cfg.persist_boards:
                save_boards_file(cfg.boards_file, boards)
        pending = len(client.store.pending_candidates(limit=1000))

        runs = client.store.recent_runs(1)
        run_id = int(runs[0]["run_id"]) if runs else 0
        source_rows = client.store.source_stats_for_run(run_id)
        yield_path = write_source_yield_csv(cfg.out_dir / "source_yield.csv", source_rows)

        stats.update({
            "promoted": promoted,
            "dead": dead,
            "pending": pending,
            "source_yield": str(yield_path.resolve()),
            "telemetry_rows": len(source_rows),
        })
        console.print(
            f"    Growth: +{stats['companies']} companies, +{stats['candidates']} candidates, "
            f"{promoted} promoted / {dead} dead, {pending} pending"
        )
        console.print(f"    Source yield: {yield_path} ({len(source_rows)} row(s))")
        return stats
    finally:
        client.store.close()


def scrape_jobs(**overrides: Any):
    """JobSpy-style programmatic entry point returning a typed ``RunResult``.

    Accepts any ``SearchRequest`` field as a keyword argument, e.g.
    ``scrape_jobs(titles="AI", locations="India", quick=True)``.
    """
    from pipeline import RunResult, SearchRequest, run_search

    console = overrides.pop("console", None)
    request = overrides.pop("request", None)
    if request is None:
        valid = set(SearchRequest.__dataclass_fields__)
        unknown = set(overrides) - valid
        if unknown:
            raise TypeError(
                f"unknown SearchRequest field(s): {', '.join(sorted(unknown))}"
            )
        request = SearchRequest(**overrides)
    result: RunResult = run_search(request, console=console, show_banner=False)
    return result

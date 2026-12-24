#!/usr/bin/env python3
"""Board loading, discovery, probing, health checks (Phase 1 split)."""
from __future__ import annotations

import csv
import re
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Any, Iterable
from urllib.parse import parse_qs, urlparse

from cache_db import StateStore, normalize_company_key
from models import *  # noqa: F401,F403
from sources.registry import (
    BOARD_SITES, DISCOVERY_SITES, FEED_SOURCES, SOURCES, probe_url_for,
)

def board_key_from_url(url: str) -> tuple[str, str] | None:
    """Map a job-board URL to (site, board key)."""
    try:
        parsed = urlparse(url)
    except ValueError:
        return None
    host = (parsed.netloc or "").lower()
    path = (parsed.path or "").strip("/")
    parts = [part for part in path.split("/") if part]

    if host.endswith("greenhouse.io"):
        board = None
        if parts and parts[0] != "embed":
            board = parts[0]
        else:
            board = parse_qs(parsed.query).get("for", [None])[0]
        if board:
            return "greenhouse", board

    if host == "jobs.lever.co" or host.endswith(".jobs.lever.co"):
        if parts:
            return "lever", parts[0]

    if host == "jobs.ashbyhq.com" or host.endswith(".jobs.ashbyhq.com"):
        board = None
        if parts and parts[0] != "embed":
            board = parts[0]
        else:
            board = parse_qs(parsed.query).get("for", [None])[0]
        if board:
            return "ashby", board

    if host.endswith("myworkdayjobs.com"):
        # The cxs API path already names the site:
        #   /wday/cxs/{tenant}/{site}/jobs
        if len(parts) >= 4 and parts[0].lower() == "wday" and parts[1].lower() == "cxs":
            site = parts[3]
        else:
            rest = list(parts)
            if rest and WORKDAY_LOCALE_RE.fullmatch(rest[0]):
                rest = rest[1:]
            # The site is the first path segment.  A URL that starts at /job/
            # or /apply/ is a posting with no board slug in it.
            site = rest[0] if rest else ""
            if site.lower() in {"job", "apply"}:
                site = ""
        if site and not WORKDAY_REQUISITION_RE.search(site):
            return "workday", f"{host}/{site}"

    if host.endswith("smartrecruiters.com"):
        # https://jobs.smartrecruiters.com/{company}/{posting-id}-{slug}
        if parts and parts[0].lower() not in {"www", "api"}:
            return "smartrecruiters", parts[0]

    if host == "apply.workable.com":
        # https://apply.workable.com/{account}/j/{shortcode}
        if parts and parts[0].lower() not in {"j", "api", "www"}:
            return "workable", parts[0]
    if host.endswith(".workable.com"):
        sub = host[: -len(".workable.com")]
        if sub and sub not in {"www", "apply", "api"}:
            return "workable", sub

    if host.endswith(".recruitee.com"):
        sub = host[: -len(".recruitee.com")]
        if sub and sub not in {"www", "api"}:
            return "recruitee", sub

    if host.endswith(".teamtailor.com"):
        sub = host[: -len(".teamtailor.com")]
        if sub and sub not in {"www", "api"}:
            return "teamtailor", sub

    if host.endswith(".breezy.hr"):
        sub = host[: -len(".breezy.hr")]
        if sub and sub not in {"www", "api", "marketing"}:
            return "breezy", sub
    return None




# --------------------------------------------------------------------------- #
# Board list persistence
# --------------------------------------------------------------------------- #
def load_seed_packs(seeds_dir: Path) -> dict[str, list[str]]:
    """Read every ``data/seeds/*.csv`` pack into ``{site: [board]}``.

    A seed pack is a curated list of boards that is merged into the board list
    on every run, so coverage grows without spending search credits.  Rows for
    aggregator boards are dropped, exactly as they are in the main cache.
    """
    packs: dict[str, list[str]] = {}
    if not seeds_dir or not seeds_dir.is_dir():
        return packs
    # India packs load first so their boards sit at the front of each site list
    # and survive the per-site ``MAX_BOARDS_PER_SITE`` cutoff.  The tool is
    # India-only by default, so a curated Indian board outranks a global one.
    paths = sorted(
        seeds_dir.glob("*.csv"),
        key=lambda path: (not path.name.lower().startswith("india"), path.name),
    )
    for path in paths:
        try:
            with path.open("r", encoding="utf-8-sig", newline="") as handle:
                rows = list(csv.DictReader(handle))
        except OSError:
            continue
        for row in rows:
            site = (row.get("site") or "").strip().lower()
            board = (row.get("board") or "").strip()
            if not site or not board:
                continue
            if (site, board.lower()) in AGGREGATOR_BOARDS:
                continue
            bucket = packs.setdefault(site, [])
            if board not in bucket:
                bucket.append(board)
    return packs


def load_boards_file(path: Path, cfg: Config) -> dict[str, list[str]]:
    """Curated seeds first, then the seed packs, then the accumulated cache."""
    boards: dict[str, list[str]] = {site: [] for site in cfg.sites}

    def add(site: str, board: str) -> None:
        boards.setdefault(site, [])
        if board not in boards[site]:
            boards[site].append(board)

    # Curated seed packs load before the hardcoded defaults.  India packs are
    # already ordered first inside ``load_seed_packs``, so the boards most
    # likely to carry Indian roles sit at the front of each site list and
    # survive the per-site ``MAX_BOARDS_PER_SITE`` cutoff.
    for site, seeds in load_seed_packs(cfg.seeds_dir).items():
        for seed in seeds:
            add(site, seed)
    for site, seeds in SEED_BOARDS.items():
        for seed in seeds:
            add(site, seed)
    for site, seeds in EXTRA_SEED_BOARDS.items():
        for seed in seeds:
            add(site, seed)
    if path.is_file():
        # utf-8-sig so a BOM written by another tool does not hide the header.
        with path.open("r", encoding="utf-8-sig", newline="") as handle:
            for row in csv.DictReader(handle):
                site = (row.get("site") or "").strip().lower()
                board = (row.get("board") or "").strip()
                if site and board and (site, board.lower()) not in AGGREGATOR_BOARDS:
                    add(site, board)
    return boards


def harvest_boards_from_jobs(
    jobs: Iterable[Job], cfg: Config, store: StateStore | None = None
) -> dict[str, list[str]]:
    """Turn employer apply links on scraped jobs into new board candidates.

    A feed row often applies through the employer's own ATS
    (Greenhouse, Lever, Ashby, ...).  Those links name a board we can scrape
    directly next run, which is free coverage: no guessing.
    """
    found: dict[str, list[str]] = {}
    enabled = set(cfg.sites)
    for job in jobs:
        for url in (job.apply_url, job.job_url):
            if not url:
                continue
            mapped = board_key_from_url(url)
            if not mapped:
                continue
            site, board = mapped
            if not board or site not in BOARD_SITES or site not in enabled:
                continue
            if (site, board.lower()) in AGGREGATOR_BOARDS:
                continue
            bucket = found.setdefault(site, [])
            if board not in bucket:
                bucket.append(board)
    if store is not None and found:
        store.upsert_boards(found, source="harvest")
    return found


def save_boards_file(path: Path, boards: dict[str, list[str]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.writer(handle)
        writer.writerow(["site", "board"])
        for site in sorted(boards):
            for board in sorted(set(boards[site])):
                writer.writerow([site, board])


# --------------------------------------------------------------------------- #
# Adapters
# --------------------------------------------------------------------------- #
def _discovery_url(site: str, slug: str) -> str:
    """Discovery endpoint from the source adapter."""
    adapter = SOURCES.get(site)
    if adapter is None or adapter.discovery_url is None:
        raise KeyError(f"No discovery endpoint for source: {site}")
    return adapter.discovery_url(slug)


def _discovery_has_jobs(site: str, data: Any) -> bool:
    """A board only counts as found when it really lists jobs (per adapter)."""
    adapter = SOURCES.get(site)
    if adapter is None or adapter.discovery_has_jobs is None:
        return False
    return adapter.discovery_has_jobs(data)


def company_slugs(name: str) -> list[str]:
    """Slug guesses for a company name ("Tiger Analytics" -> tigeranalytics, tiger-analytics)."""
    words = re.sub(r"[^a-z0-9 ]+", " ", (name or "").lower()).split()
    if not words:
        return []
    slugs = ["".join(words)]
    if len(words) > 1:
        slugs.append("-".join(words))
    return [slug for slug in dict.fromkeys(slugs) if len(slug) >= 3]


def load_company_names(path: Path) -> list[str]:
    """Read data/companies.txt, writing the starter list the first time."""
    if not path.is_file():
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            "# One company per line.  Used by: python main.py --discover\n"
            + "\n".join(DEFAULT_COMPANIES)
            + "\n",
            encoding="utf-8",
        )
    names: list[str] = []
    for raw in path.read_text(encoding="utf-8", errors="replace").splitlines():
        line = raw.strip()
        if line and not line.startswith("#"):
            names.append(line)
    return list(dict.fromkeys(names))


def discover_boards(
    client: Client,
    cfg: Config,
    known: dict[str, list[str]],
    names: list[str],
    limit: int | None = None,
) -> dict[str, list[str]]:
    """Probe each company on every supported ATS and keep boards with jobs.

    Run once with --discover; hits are saved to boards.csv, so later runs just
    scrape them.  A short slug can match an unrelated company with the same
    name, so skim data/boards.csv after the first run.
    """
    known_keys = {
        (site, board.lower()) for site, items in known.items() for board in items
    }
    if client.store is not None:
        known_keys.update(client.store.candidate_keys())
    tasks: list[tuple[str, str]] = []
    for name in names:
        for slug in company_slugs(name):
            for site in DISCOVERY_SITES:
                if site not in cfg.sites:
                    continue
                variants = {slug}
                if site == "smartrecruiters":
                    variants.add(slug.capitalize())
                for variant in sorted(variants):
                    key = (site, variant.lower())
                    if key in known_keys or key in AGGREGATOR_BOARDS:
                        continue
                    tasks.append((site, variant))

    probe_cap = cfg.discovery_probe_limit if limit is None else limit
    if probe_cap is not None:
        tasks = tasks[: max(0, int(probe_cap))]

    def probe(task: tuple[str, str]) -> tuple[str, str] | None:
        site, slug = task
        client.begin_board("discover", f"{site}/{slug}")
        try:
            data = client.get_json(_discovery_url(site, slug))
        except Exception:  # noqa: BLE001 - a miss is the normal case
            return None
        return task if _discovery_has_jobs(site, data) else None

    found: dict[str, list[str]] = {}
    seen: set[tuple[str, str]] = set()
    if not tasks:
        return found
    workers = max(1, min(cfg.workers, len(tasks)))
    with ThreadPoolExecutor(max_workers=workers) as pool:
        for hit in pool.map(probe, tasks):
            if not hit:
                continue
            site, slug = hit
            key = (site, slug.lower())
            if key in seen:
                continue
            seen.add(key)
            found.setdefault(site, []).append(slug)
    return found


def harvest_jobs_into_registry(
    jobs: Iterable[Job],
    cfg: Config,
    store: StateStore | None,
    source: str = "fetched",
) -> dict[str, int]:
    """Register companies and board candidates from job/apply URLs.

    This runs on every fetched row, not only the rows that survive the final
    filters: a rejected row can still reveal an employer's real ATS board.
    """
    stats = {"companies": 0, "candidates": 0}
    if store is None:
        return stats
    seen_companies: set[str] = set()
    seen_boards: set[tuple[str, str]] = set()
    for job in jobs:
        company = (job.company or "").strip()
        if company and company.lower() not in seen_companies:
            domain = ""
            for url in (job.apply_url, job.job_url, job.source_page):
                host = urlparse(url or "").netloc.lower()
                if host:
                    domain = host
                    break
            store.upsert_company(
                company,
                source=source,
                discovery_source=source,
                domain=domain,
                confidence=0.7,
            )
            seen_companies.add(company.lower())
            stats["companies"] += 1
        for url in (job.apply_url, job.job_url, job.source_page):
            mapped = board_key_from_url(url or "")
            if not mapped:
                continue
            site, board = mapped
            key = (site, board.lower())
            if (
                not board
                or site not in BOARD_SITES
                or site not in cfg.sites
                or key in AGGREGATOR_BOARDS
                or key in seen_boards
            ):
                continue
            store.upsert_board_candidate(
                site, board, company=company, source=source, confidence=0.9
            )
            seen_boards.add(key)
            stats["candidates"] += 1
    return stats


def harvest_stored_data_into_registry(client: Client, cfg: Config) -> dict[str, int]:
    """Build the company/board backlog from data we already have offline.

    No search engine or extra crawl is involved: stored job rows, cached raw
    payloads and the company seed file are mined for employer names and ATS
    URLs.  Candidates wait in ``board_candidates`` until a polite probe proves
    they return jobs.
    """
    stats = {"companies": 0, "candidates": 0}
    store = client.store
    if store is None or not cfg.auto_discover:
        return stats

    seen_companies: set[str] = set()
    seen_boards: set[tuple[str, str]] = set()

    def add_company(name: str, source: str, confidence: float) -> None:
        label = (name or "").strip()
        key = label.lower()
        if not label or key in seen_companies:
            return
        seen_companies.add(key)
        store.upsert_company(
            label, source=source, discovery_source=source, confidence=confidence
        )
        stats["companies"] += 1

    def add_board(site: str, board: str, company: str, source: str, confidence: float) -> None:
        key = (site.lower(), board.lower())
        if (
            not board
            or site not in BOARD_SITES
            or site not in cfg.sites
            or key in AGGREGATOR_BOARDS
            or key in seen_boards
        ):
            return
        seen_boards.add(key)
        store.upsert_board_candidate(
            site, board, company=company, source=source, confidence=confidence
        )
        stats["candidates"] += 1

    for row in store.stored_job_rows(cfg.harvest_store_rows):
        company = str(row.get("company") or "").strip()
        add_company(company, "state_db", 0.6)
        for url in (str(row.get("apply_url") or ""), str(row.get("job_url") or "")):
            mapped = board_key_from_url(url)
            if mapped:
                add_board(mapped[0], mapped[1], company, "state_db", 0.85)
        site = str(row.get("site") or "").lower()
        board = str(row.get("board") or "").strip()
        if site and board:
            add_board(site, board, company, "state_db", 0.75)

    for url in store.cached_urls(cfg.harvest_cache_urls):
        mapped = board_key_from_url(url)
        if mapped:
            add_board(mapped[0], mapped[1], "", "raw_cache", 0.95)

    company_file = cfg.data_dir / "companies.txt"
    if company_file.is_file():
        for name in load_company_names(company_file):
            add_company(name, "company_seed", 0.8)
            slug_budget = max(50, cfg.discovery_probe_limit * 5)
            for slug in company_slugs(name):
                for site in DISCOVERY_SITES:
                    if site not in cfg.sites or len(seen_boards) >= slug_budget:
                        break
                    variant = slug.capitalize() if site == "smartrecruiters" else slug
                    add_board(site, variant, name, "company_seed", 0.6)
    return stats


def probe_candidate_boards(
    client: Client,
    cfg: Config,
    boards: dict[str, list[str]],
) -> tuple[int, int]:
    """Probe a capped batch of pending candidates; promote only live boards."""
    store = client.store
    if (
        store is None
        or not cfg.auto_discover
        or cfg.discovery_probe_limit <= 0
    ):
        return 0, 0
    pending = store.pending_candidates(limit=cfg.discovery_probe_limit)
    targets = [
        row for row in pending
        if row["site"] in cfg.sites
        and row["site"] in BOARD_SITES
        and (row["site"].lower(), row["board"].lower()) not in AGGREGATOR_BOARDS
    ]
    if not targets:
        return 0, 0

    def probe(row: dict[str, Any]) -> tuple[dict[str, Any], bool, str]:
        site, board = str(row["site"]), str(row["board"])
        client.begin_board("discover", f"{site}/{board}")
        adapter = SOURCES.get(site)
        if adapter is None or adapter.probe is None or not probe_url_for(site, board):
            return row, False, "no probe URL"
        try:
            has_jobs = bool(adapter.probe(client, board, require_jobs=True))
        except Exception as exc:  # noqa: BLE001 - a miss is the normal case
            return row, False, str(exc)
        return row, has_jobs, ""

    results: list[tuple[dict[str, Any], bool, str]] = []
    workers = max(1, min(cfg.workers, len(targets)))
    with ThreadPoolExecutor(max_workers=workers) as pool:
        results.extend(pool.map(probe, targets))

    promoted = 0
    dead = 0
    for row, ok, error in results:
        site, board = str(row["site"]), str(row["board"])
        store.record_candidate_probe(site, board, ok, error=error)
        bucket = boards.setdefault(site, [])
        if ok:
            if board not in bucket:
                bucket.append(board)
                promoted += 1
        else:
            dead += 1
    return promoted, dead


def check_all_boards(
    client: Client,
    boards: dict[str, list[str]],
    out_dir: Path,
) -> tuple[Path, list[tuple[str, str, str, str]]]:
    """Probe every registered board once and persist the result as health.

    Uses the request the adapter itself makes (POST for Workday), so a board is
    only reported dead when its endpoint really rejects it.  ``404`` disables a
    board immediately and other failures put it on the exponential backoff, so
    a bad board is not retried on every run.
    """
    targets = [
        (site, board)
        for site in sorted(boards)
        if site in BOARD_SITES
        for board in boards.get(site, [])
    ]

    def probe(site: str, board: str) -> tuple[str, str, str, str]:
        client.begin_board(site, board)
        adapter = SOURCES.get(site)
        if adapter is None or adapter.probe is None or not probe_url_for(site, board):
            return site, board, "skip", "no probe URL"
        try:
            adapter.probe(client, board)
        except Exception as exc:  # noqa: BLE001
            return site, board, "dead", str(exc)
        return site, board, "ok", ""

    results: list[tuple[str, str, str, str]] = []
    workers = max(1, min(client.cfg.workers, len(targets) or 1))
    with ThreadPoolExecutor(max_workers=workers) as pool:
        futures = [
            pool.submit(probe, site, board) for site, board in targets
        ]
        for future in as_completed(futures):
            results.append(future.result())

    for site, board, status, error in results:
        if client.store is not None and status != "skip":
            client.store.record_board_result(
                site, board, ok=status == "ok", jobs=0, error=error
            )

    path = out_dir / "board_health.csv"
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.writer(handle)
        writer.writerow(["SITE", "BOARD", "STATUS", "ERROR"])
        for row in sorted(results):
            writer.writerow(row)
    return path, results



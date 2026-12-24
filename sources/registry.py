#!/usr/bin/env python3
"""Central registry of all source adapters (Phase 2).

Adding a source = add one module under ``sources/`` and one ``SourceAdapter``
entry here.  The rest of the app (scrape loop, health check, discovery,
resolution) reads this registry instead of hard-coded if/elif chains.
"""
from __future__ import annotations

from typing import Any
from urllib.parse import quote

from http_client import Client
from models import *  # noqa: F401,F403
from sources import (
    greenhouse, lever, ashby, workday, smartrecruiters, workable,
    recruitee, teamtailor, breezy, jibe, binary, jobfound,
    remotive, remoteok, arbeitnow, weworkremotely, himalayas,
    internshala, hirist, cutshort,
)
from sources.base import SourceAdapter

SOURCES: dict[str, SourceAdapter] = {}


def register(adapter: SourceAdapter) -> None:
    SOURCES[adapter.key] = adapter


def _simple(key: str, fetch, *, kind: str = "board", probe_url=None,
            discovery_url=None, discovery_has_jobs=None, discoverable=False,
            board_domains=(), url_hint_params=(), description="") -> None:
    register(SourceAdapter(
        key=key, kind=kind, fetch=fetch, probe_url=probe_url,
        probe=(lambda client, board, require_jobs=False: _probe_board(
            client, key, board, require_jobs=require_jobs,
        )),
        discovery_url=discovery_url,
        discovery_has_jobs=discovery_has_jobs,
        discoverable=discoverable, board_domains=tuple(board_domains),
        url_hint_params=tuple(url_hint_params), description=description,
    ))


# Discovery endpoints and "board has jobs" predicates, keyed by source.
DISCOVERY_SPECS: dict[str, tuple[Any, Any]] = {
    "greenhouse": (
        lambda slug: f"https://boards-api.greenhouse.io/v1/boards/{quote(slug)}/jobs",
        lambda data: isinstance(data, dict) and bool(data.get("jobs")),
    ),
    "lever": (
        lambda slug: f"https://api.lever.co/v0/postings/{quote(slug)}?limit=1",
        lambda data: isinstance(data, list) and len(data) > 0,
    ),
    "ashby": (
        lambda slug: f"https://api.ashbyhq.com/posting-api/job-board/{quote(slug)}",
        lambda data: isinstance(data, dict) and bool(data.get("jobs")),
    ),
    "workable": (
        lambda slug: f"https://apply.workable.com/api/v1/widget/accounts/{quote(slug)}",
        lambda data: isinstance(data, dict) and bool(data.get("jobs")),
    ),
    "smartrecruiters": (
        lambda slug: f"https://api.smartrecruiters.com/v1/companies/{quote(slug)}/postings?limit=1",
        lambda data: isinstance(data, dict) and (
            bool(data.get("content")) or int(data.get("totalFound") or 0) > 0
        ),
    ),
}


def _probe_board(
    client: Client,
    site: str,
    board: str,
    *,
    require_jobs: bool = False,
) -> bool:
    """Probe one board using the same request its scraper makes."""
    from sources.binary import _json_object_after, binary_flight_text

    url = probe_url_for(site, board)
    if not url:
        return False
    if site == "workday":
        data = client.post_json(url, {
            "appliedFacets": {},
            "limit": 20,
            "offset": 0,
            "searchText": "engineer",
        })
        return bool(data.get("jobPostings")) if require_jobs else True
    if site == "binary":
        page = client.get(url).text
        has_jobs = bool(_json_object_after(binary_flight_text(page), "initialData"))
        if not has_jobs and not require_jobs:
            raise ValueError("no initialData (unknown handle)")
        return has_jobs
    if require_jobs and site in DISCOVERY_SPECS:
        return DISCOVERY_SPECS[site][1](client.get_json(url))
    client.get(url)
    return True


def _probe(site: str):
    """Build the adapter's probe URL (used by discovery + health checks)."""
    from urllib.parse import quote
    def build(board: str) -> str:
        if site == "greenhouse":
            return f"https://boards-api.greenhouse.io/v1/boards/{quote(board)}/jobs?content=true"
        if site == "lever":
            return f"https://api.lever.co/v0/postings/{quote(board)}"
        if site == "ashby":
            return f"https://api.ashbyhq.com/posting-api/job-board/{quote(board)}"
        if site == "workday":
            host, _, site_name = board.partition("/")
            tenant = host.split(".")[0]
            return f"https://{host}/wday/cxs/{tenant}/{site_name}/jobs"
        if site == "smartrecruiters":
            return f"https://api.smartrecruiters.com/v1/companies/{quote(board)}/postings?limit=100"
        if site == "workable":
            return f"https://apply.workable.com/api/v1/widget/accounts/{quote(board)}?details=true"
        if site == "recruitee":
            return f"https://{board}.recruitee.com/api/offers/"
        if site == "teamtailor":
            return f"https://{board}.teamtailor.com/jobs.json"
        if site == "breezy":
            return f"https://{board}.breezy.hr/json"
        if site == "remotive": return REMOTIVE_API_URL
        if site == "remoteok": return REMOTEOK_API_URL
        if site == "arbeitnow": return ARBEITNOW_API_URL
        if site == "weworkremotely": return WEWORKREMOTELY_RSS_URL
        if site == "himalayas": return HIMALAYAS_RSS_URL
        if site == "internshala": return INTERNSHALA_BASE + "/jobs/"
        if site == "hirist": return HIRIST_API_URL
        if site == "cutshort": return CUTSHORT_LISTING_URL.format(slug="artificial-intelligence-ai-jobs")
        if site == "jobfound": return JOBFOUND_FEED_URL
        if site == "jibe": return f"https://{board}/api/jobs?limit=20&page=1"
        if site == "binary": return f"https://binary.so/{quote(board)}"
        return ""
    return build


def _fetch_simple(fn):
    return lambda client, board, cfg: fn(client, board)


def _fetch_cfg(fn):
    return lambda client, board, cfg: fn(client, board, cfg)


def _fetch_default_board(fn):
    return lambda client, board, cfg: fn(client, board or "feed")


def build_registry() -> None:
    if SOURCES:
        return
    def discover_spec(site: str) -> tuple[Any, Any]:
        return DISCOVERY_SPECS[site]

    _simple("greenhouse", _fetch_simple(greenhouse.fetch_greenhouse), probe_url=_probe("greenhouse"),
            discoverable=True, discovery_url=discover_spec("greenhouse")[0],
            discovery_has_jobs=discover_spec("greenhouse")[1],
            board_domains=("boards-api.greenhouse.io", "job-boards.greenhouse.io"),
            url_hint_params=("gh_jid",), description="Greenhouse job boards")
    _simple("lever", _fetch_simple(lever.fetch_lever), probe_url=_probe("lever"),
            discoverable=True, discovery_url=discover_spec("lever")[0],
            discovery_has_jobs=discover_spec("lever")[1],
            board_domains=("jobs.lever.co", "api.lever.co"),
            description="Lever job boards")
    _simple("ashby", _fetch_simple(ashby.fetch_ashby), probe_url=_probe("ashby"),
            discoverable=True, discovery_url=discover_spec("ashby")[0],
            discovery_has_jobs=discover_spec("ashby")[1],
            board_domains=("jobs.ashbyhq.com", "api.ashbyhq.com"),
            description="Ashby job boards")
    _simple("workday", _fetch_cfg(workday.fetch_workday), probe_url=_probe("workday"),
            board_domains=("myworkdayjobs.com",),
            description="Workday career portals")
    _simple("smartrecruiters", _fetch_cfg(smartrecruiters.fetch_smartrecruiters), probe_url=_probe("smartrecruiters"),
            discoverable=True, discovery_url=discover_spec("smartrecruiters")[0],
            discovery_has_jobs=discover_spec("smartrecruiters")[1],
            board_domains=("api.smartrecruiters.com", "jobs.smartrecruiters.com"),
            url_hint_params=("jobId",), description="SmartRecruiters boards")
    _simple("workable", _fetch_simple(workable.fetch_workable), probe_url=_probe("workable"),
            discoverable=True, discovery_url=discover_spec("workable")[0],
            discovery_has_jobs=discover_spec("workable")[1],
            board_domains=("apply.workable.com", "workable.com"),
            url_hint_params=("job_id",), description="Workable boards")
    _simple("recruitee", _fetch_simple(recruitee.fetch_recruitee), probe_url=_probe("recruitee"),
            discoverable=False, board_domains=("recruitee.com",),
            description="Recruitee boards")
    _simple("teamtailor", _fetch_simple(teamtailor.fetch_teamtailor), probe_url=_probe("teamtailor"),
            discoverable=False, board_domains=("teamtailor.com",),
            description="Teamtailor boards")
    _simple("breezy", _fetch_simple(breezy.fetch_breezy), probe_url=_probe("breezy"),
            discoverable=False, board_domains=("breezy.hr",),
            description="Breezy HR boards")
    _simple("jibe", _fetch_cfg(jibe.fetch_jibe), probe_url=_probe("jibe"),
            description="Jibe/iCIMS custom career sites")
    _simple("binary", _fetch_cfg(binary.fetch_binary), probe_url=_probe("binary"),
            board_domains=("binary.so",), description="Binary (binary.so) career pages")

    feeds = [
        ("jobfound", jobfound.fetch_jobfound, ("jobfound.org",)),
        ("remotive", remotive.fetch_remotive, ("remotive.com",)),
        ("remoteok", remoteok.fetch_remoteok, ("remoteok.com",)),
        ("arbeitnow", arbeitnow.fetch_arbeitnow, ("arbeitnow.com",)),
        ("weworkremotely", weworkremotely.fetch_weworkremotely, ("weworkremotely.com",)),
        ("himalayas", himalayas.fetch_himalayas, ("himalayas.app",)),
        ("internshala", internshala.fetch_internshala, ("internshala.com",)),
        ("hirist", hirist.fetch_hirist, ("hirist.tech",)),
        ("cutshort", cutshort.fetch_cutshort, ("cutshort.io",)),
    ]
    for key, fn, domains in feeds:
        _simple(key, _fetch_default_board(fn), kind="feed", probe_url=_probe(key),
                board_domains=domains, description=f"{key} feed source")


build_registry()

BOARD_SITES = frozenset(k for k, a in SOURCES.items() if a.kind == "board")
FEED_SOURCES = frozenset(k for k, a in SOURCES.items() if a.kind == "feed")
DISCOVERY_SITES = ("greenhouse", "lever", "ashby", "workable", "smartrecruiters")


def get_source(site: str) -> SourceAdapter | None:
    return SOURCES.get((site or "").lower())


def fetchers_for(client: Client, cfg: Config) -> dict[str, Any]:
    return {
        key: (lambda board, adapter=adapter: adapter.fetch(client, board, cfg))
        for key, adapter in SOURCES.items()
    }


def probe_url_for(site: str, board: str) -> str:
    adapter = get_source(site)
    if adapter is None or adapter.probe_url is None:
        return ""
    return adapter.probe_url(board)

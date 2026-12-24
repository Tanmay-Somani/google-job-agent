#!/usr/bin/env python3
"""URL and source resolution (Phase 4).

Given a pasted job or board URL, ``resolve_url`` answers three questions using
the Phase 2 adapter registry (never hard-coded if/elif chains):

* which source adapter handles it (``site`` / ``adapter.kind``),
* which board key it belongs to (``board``, or ``"feed"`` for query/feed sources),
* the canonical URL and probe endpoint used for dedupe and health checks.

It is purely offline: ``--resolve URL [URL ...]`` reports the resolution
without making any HTTP requests or starting a scrape.
"""
from __future__ import annotations

import json
import re
from dataclasses import asdict, dataclass
from typing import Any
from urllib.parse import parse_qsl, urlsplit

from rich.console import Console

from discovery import board_key_from_url, load_boards_file
from models import Config
from normalize import canonicalize_url  # noqa: F401 - re-exported for callers
from sources.base import SourceAdapter
from sources.registry import SOURCES, get_source, probe_url_for

_DEFAULT_PORTS = {"http": 80, "https": 443}
_JOB_SEGMENTS = frozenset({"job", "posting", "postings", "apply", "job-details"})
_SUBDOMAIN_SOURCES = {
    "recruitee": "recruitee.com",
    "teamtailor": "teamtailor.com",
    "breezy": "breezy.hr",
}
_RESERVED_SUBDOMAINS = frozenset({"www", "api", "app", "jobs", "careers", "marketing", "apply"})
_DIGITS_RE = re.compile(r"\d")


@dataclass(frozen=True)
class Resolution:
    """The outcome of resolving one input URL against the source registry."""

    url: str
    site: str | None = None
    board: str | None = None
    kind: str = ""
    probe_url: str = ""
    canonical_url: str = ""
    is_job_url: bool = False
    confidence: str = "unknown"  # "exact" | "domain" | "hint" | "unknown"
    reason: str = ""

    @property
    def resolved(self) -> bool:
        return self.site is not None

    def as_board_key(self) -> tuple[str, str] | None:
        """Return ``(site, board)`` for adding to the board cache / scraping."""
        if self.site is None or self.board is None:
            return None
        return self.site, self.board

    def adapter(self) -> SourceAdapter | None:
        return get_source(self.site) if self.site else None

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["resolved"] = self.resolved
        return data


def is_job_posting_url(
    url: str,
    site: str | None = None,
    *,
    query: dict[str, str] | None = None,
    path_parts: list[str] | None = None,
) -> bool:
    """Heuristic: does this URL point to one posting rather than a board root?"""
    parts = urlsplit((url or "").strip())
    query = query if query is not None else {
        k.lower(): v for k, v in parse_qsl(parts.query, keep_blank_values=True)
    }
    path_parts = path_parts if path_parts is not None else [
        p for p in parts.path.split("/") if p
    ]

    for adapter in SOURCES.values():
        if any(q.lower() in query for q in adapter.url_hint_params):
            return True

    for i, seg in enumerate(path_parts):
        low = seg.lower()
        if low in _JOB_SEGMENTS and i + 1 < len(path_parts):
            return True
        if low == "jobs" and i + 1 < len(path_parts) and site not in {"cutshort", "internshala"}:
            return True
    for i, seg in enumerate(path_parts):
        low = seg.lower()
        if i + 1 < len(path_parts) and (
            (site == "recruitee" and low == "o")
            or (site == "workable" and low == "j")
        ):
            return True
    if site == "lever" and len(path_parts) >= 3:
        return True
    if site == "smartrecruiters" and len(path_parts) >= 2 and _DIGITS_RE.search(path_parts[1]):
        return True
    return False


def _domain_match(host: str, domain: str) -> int:
    """Return a specificity score for ``host`` matching ``domain`` (0 = no match)."""
    domain = (domain or "").lower().lstrip(".")
    if not domain:
        return 0
    if host == domain:
        return len(domain) + 1
    if host.endswith("." + domain):
        return len(domain)
    return 0


def _slug_from_subdomain(site: str, host: str, domain: str) -> str | None:
    if site not in _SUBDOMAIN_SOURCES or not host.endswith("." + domain):
        return None
    sub = host[: -len("." + domain)]
    sub = sub.split(".")[0].lower()
    if not sub or sub in _RESERVED_SUBDOMAINS:
        return None
    return sub


def _slug_from_cached_boards(
    site: str, host: str, cfg: Config, path_parts: list[str] | None = None
) -> str | None:
    """Match custom-domain sources (Jibe/Binary) against cached board probes."""
    try:
        boards = load_boards_file(cfg.boards_file, cfg).get(site, [])
    except OSError:
        return None
    first = path_parts[0].lower() if path_parts else None
    for board in boards:
        probe = probe_url_for(site, board)
        if not probe or (urlsplit(probe).hostname or "").lower() != host:
            continue
        probe_parts = [p for p in urlsplit(probe).path.split("/") if p]
        if first and probe_parts and probe_parts[0].lower() not in {"api", "jobs"}:
            if probe_parts[0].lower() != first:
                continue
        return board
    return None


def _build(
    url: str,
    site: str,
    board: str,
    adapter: SourceAdapter,
    *,
    confidence: str,
    reason: str,
    query: dict[str, str],
    path_parts: list[str],
) -> Resolution:
    return Resolution(
        url=url,
        site=site,
        board=board,
        kind=adapter.kind,
        probe_url=probe_url_for(site, board),
        canonical_url=canonicalize_url(url),
        is_job_url=is_job_posting_url(url, site, query=query, path_parts=path_parts),
        confidence=confidence,
        reason=reason,
    )


def resolve_url(url: str, cfg: Config | None = None) -> Resolution:
    """Resolve one URL to a source adapter, board key and probe endpoint."""
    raw = (url or "").strip()
    parts = urlsplit(raw)
    host = (parts.hostname or "").lower()
    scheme = parts.scheme.lower()
    if scheme not in _DEFAULT_PORTS or not host:
        return Resolution(url=raw, reason="not an http(s) URL", confidence="unknown")

    query = {k.lower(): v for k, v in parse_qsl(parts.query, keep_blank_values=True)}
    path_parts = [p for p in parts.path.split("/") if p]

    # 1. Exact, path-aware board resolution (including Workday cxS locale rules).
    board_key = board_key_from_url(raw)
    if board_key:
        site, board = board_key
        adapter = get_source(site)
        if adapter is not None:
            return _build(
                raw, site, board, adapter, confidence="exact",
                reason="matched board URL pattern", query=query, path_parts=path_parts,
            )

    # 2. Registry-driven domain / query-hint resolution.
    candidates: list[tuple[int, str, SourceAdapter, str | None]] = []
    for site, adapter in SOURCES.items():
        score = max((_domain_match(host, d) for d in adapter.board_domains), default=0)
        hint = next((p for p in adapter.url_hint_params if p.lower() in query), None)
        if score or hint:
            candidates.append((score + (10 if hint else 0), site, adapter, hint))
    candidates.sort(key=lambda item: (-item[0], item[1]))

    for _, site, adapter, hint in candidates:
        confidence = "hint" if hint else "domain"
        if adapter.kind == "feed":
            return _build(
                raw, site, "feed", adapter, confidence=confidence,
                reason=f"matched {hint or host} to {site} feed",
                query=query, path_parts=path_parts,
            )
        domain = max(adapter.board_domains, key=lambda d: _domain_match(host, d)) if adapter.board_domains else ""
        slug = _slug_from_subdomain(site, host, domain)
        if not slug and cfg is not None:
            slug = _slug_from_cached_boards(site, host, cfg, path_parts)
        if slug:
            return _build(
                raw, site, slug, adapter, confidence=confidence,
                reason=f"matched {hint or host} to {site} board '{slug}'",
                query=query, path_parts=path_parts,
            )
        if hint:
            return Resolution(
                url=raw, site=site, board=None, kind=adapter.kind,
                probe_url="", canonical_url=canonicalize_url(raw),
                is_job_url=True, confidence="hint",
                reason=f"query hint '{hint}' identifies {site}, but board slug is unknown",
            )

    return Resolution(
        url=raw, canonical_url=canonicalize_url(raw),
        reason="no source adapter matches this URL", confidence="unknown",
    )


def resolve_many(urls: list[str] | tuple[str, ...], cfg: Config | None = None) -> list[Resolution]:
    return [resolve_url(u, cfg) for u in urls]


def render_resolutions(resolutions: list[Resolution], console: Console | None = None) -> int:
    """Print one compact block per URL; return 0 when all resolved, else 1."""
    console = console or Console()
    console.rule("[bold cyan]URL resolution[/bold cyan]")
    for index, res in enumerate(resolutions, 1):
        color = "red" if not res.resolved else "green"
        console.print(f"[{color}][{index}/{len(resolutions)}][/{color}] {res.url}")
        if res.resolved:
            details = (
                f"    site={res.site}  board={res.board}  kind={res.kind}  "
                f"job={'yes' if res.is_job_url else 'no'}  confidence={res.confidence}"
            )
            console.print(details)
            if res.probe_url:
                console.print(f"    probe : {res.probe_url}")
            if res.canonical_url and res.canonical_url != res.url:
                console.print(f"    canon : {res.canonical_url}")
        else:
            console.print(f"    [red]unresolved ({res.confidence}): {res.reason}[/red]")
    unknown = [res for res in resolutions if not res.resolved]
    if unknown:
        console.print(f"[yellow]{len(unknown)} of {len(resolutions)} URL(s) could not be resolved.[/yellow]")
        return 1
    return 0


def run_resolve(
    urls: list[str] | tuple[str, ...],
    console: Console | None = None,
    cfg: Config | None = None,
    *,
    as_json: bool = False,
) -> int:
    """CLI entry point for ``--resolve``; returns a process exit code.

    With ``as_json=True`` prints the structured resolutions instead of the
    human-readable blocks (useful for scripting).
    """
    resolutions = resolve_many(urls, cfg)
    if as_json:
        console.print_json(resolutions_as_json(urls, cfg))
        return 0 if all(r.resolved for r in resolutions) else 1
    return render_resolutions(resolutions, console)


def resolutions_as_json(
    urls: list[str] | tuple[str, ...], cfg: Config | None = None
) -> str:
    return json.dumps([r.to_dict() for r in resolve_many(urls, cfg)], indent=2, ensure_ascii=False)

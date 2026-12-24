#!/usr/bin/env python3
"""Common source-adapter contract for all scrapers."""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Callable

from http_client import Client
from models import Config, Job, SourceKind


@dataclass(frozen=True)
class SourceAdapter:
    """One source family: how to discover, probe and scrape it.

    ``fetch`` takes ``(client, board, cfg)`` and returns normalized ``Job`` rows.
    ``probe_url`` returns the exact URL the source's probe/health check uses;
    ``probe`` performs that check and ``discovery_*`` handles candidate
    discovery.  ``kind`` distinguishes per-tenant ATS boards (``"board"``)
    from single query/feed sources (``"feed"``), keeping discovery logic
    data-driven.
    """

    key: str
    kind: SourceKind
    fetch: Callable[[Client, str, Config], list[Job]]
    probe_url: Callable[[str], str] | None = None
    probe: Callable[..., bool] | None = None
    discovery_url: Callable[[str], str] | None = None
    discovery_has_jobs: Callable[[Any], bool] | None = None
    discoverable: bool = False
    board_domains: tuple[str, ...] = ()
    url_hint_params: tuple[str, ...] = ()
    description: str = ""

#!/usr/bin/env python3
"""HTTP client, raw cache, robots checks (Phase 1 split)."""
from __future__ import annotations

import hashlib
import json
import random
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib import robotparser
from urllib.parse import urlparse

import requests
from openpyxl.styles import Font, PatternFill
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

from cache_db import StateStore
from models import *  # noqa: F401,F403

# --------------------------------------------------------------------------- #
# Job record
# --------------------------------------------------------------------------- #
@dataclass
class RawCache:
    """Stores raw board responses on disk.

    Re-runs then re-parse the stored payloads instead of hitting every board
    again, which keeps repeated scrapes cheap and lets a parsing fix be replayed
    over the same data.  Entries expire after `hours`.
    """

    def __init__(self, directory: Path, hours: int, enabled: bool = True) -> None:
        self.directory = directory
        self.hours = hours
        self.enabled = enabled
        self.hits = 0
        self.misses = 0
        self.stores = 0
        self._lock = threading.Lock()

    @staticmethod
    def _key(method: str, url: str, payload: Any = None) -> str:
        raw = f"{method}\n{url}"
        if payload is not None:
            raw += "\n" + json.dumps(payload, sort_keys=True)
        return hashlib.sha1(raw.encode("utf-8")).hexdigest()

    def _path(self, key: str) -> Path:
        return self.directory / f"{key}.json"

    def get(self, method: str, url: str, payload: Any = None) -> str | None:
        if not self.enabled:
            return None
        path = self._path(self._key(method, url, payload))
        if not path.is_file():
            with self._lock:
                self.misses += 1
            return None
        try:
            entry = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            with self._lock:
                self.misses += 1
            return None
        fetched = parse_iso(entry.get("fetched_at"))
        if not fetched or (now_utc() - fetched).total_seconds() / 3600.0 > self.hours:
            with self._lock:
                self.misses += 1
            return None
        body = entry.get("body")
        if not isinstance(body, str):
            with self._lock:
                self.misses += 1
            return None
        with self._lock:
            self.hits += 1
        return body

    def put(self, method: str, url: str, payload: Any, body: str) -> None:
        if not self.enabled:
            return
        key = self._key(method, url, payload)
        path = self._path(key)
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(
                json.dumps({
                    "method": method,
                    "url": url,
                    "payload": payload,
                    "fetched_at": iso_utc(now_utc()),
                    "body": body,
                }),
                encoding="utf-8",
            )
        except OSError:
            return
        with self._lock:
            self.stores += 1




class Client:
    def __init__(self, cfg: Config) -> None:
        self.cfg = cfg
        self.raw_cache = RawCache(cfg.raw_cache_dir, cfg.raw_cache_hours, cfg.use_raw_cache)
        # The persistent job-state store is optional so a --no-state-db run
        # behaves exactly like the pre-delta scraper.
        self.store = (
            StateStore(cfg.state_db_file, hours=24, enabled=cfg.use_state_db)
            if cfg.use_state_db
            else None
        )
        self._local = threading.local()
        # Throttling is per host: one lock and one clock per host so workers on
        # different boards never queue behind each other.  A single global
        # clock serialised the whole run to ~2 requests/second.
        self._throttle_lock = threading.Lock()
        self._host_locks: dict[str, threading.Lock] = {}
        self._host_last: dict[str, float] = {}
        self.request_count = 0
        # Per-board HTTP outcome for the fetch that is currently running in this
        # thread.  Fetchers swallow their exceptions and return [], so this is
        # how the scrape loop tells "alive board with no matches" (ok) apart
        # from "404 / timeout / blocked" (failed) when it updates health.
        self._board_ctx = threading.local()
        self.board_outcomes: dict[tuple[str, str], list[Any]] = {}
        self.detail_failures: dict[tuple[str, str], int] = {}
        self._outcomes_lock = threading.Lock()

    # -- board health bookkeeping ----------------------------------------- #
    def begin_board(self, site: str, board: str) -> None:
        """Tag the current worker thread with the board it is fetching."""
        self._board_ctx.site = site
        self._board_ctx.board = board

    def note_board_result(self, ok: bool, error: str = "") -> None:
        """Record one HTTP result for the board tagged on this thread."""
        site = getattr(self._board_ctx, "site", None)
        board = getattr(self._board_ctx, "board", None)
        if not site or not board:
            return
        with self._outcomes_lock:
            record = self.board_outcomes.setdefault((site, board), [0, 0, ""])
            if ok:
                record[0] += 1
            else:
                record[1] += 1
                record[2] = error

    def board_outcome(self, site: str, board: str) -> tuple[bool, str]:
        """``(failed, error)`` for a board.

        A board only counts as failed when every request it made failed.  One
        good request is enough to keep it enabled, so a single flaky keyword
        inside Workday cannot disable the whole tenant.
        """
        with self._outcomes_lock:
            record = self.board_outcomes.get((site, board))
            if not record:
                return False, ""
            ok_count, fail_count, error = record
            return (ok_count == 0 and fail_count > 0), error

    def board_request_counts(self, site: str, board: str) -> int:
        """Requests made for one board, including successful cache-free probes."""
        with self._outcomes_lock:
            record = self.board_outcomes.get((site, board))
            return int(record[0] + record[1]) if record else 0

    def note_detail_failure(self, error: str = "") -> None:
        """Count a per-posting detail failure without failing the whole board."""
        site = getattr(self._board_ctx, "site", None)
        board = getattr(self._board_ctx, "board", None)
        if not site or not board:
            return
        with self._outcomes_lock:
            key = (str(site), str(board))
            self.detail_failures[key] = self.detail_failures.get(key, 0) + 1

    def detail_failure_count(self, site: str, board: str) -> int:
        with self._outcomes_lock:
            return int(self.detail_failures.get((site, board), 0))

    def _make_session(self) -> requests.Session:
        retry = Retry(
            total=3,
            connect=1, read=1, other=1,  # NEW: one retry for connection/SSL errors
            backoff_factor=1.2,
            status_forcelist=(429, 500, 502, 503, 504),
            allowed_methods=frozenset({"GET", "POST"}),
            respect_retry_after_header=True,
        )
        pool = max(8, self.cfg.workers * 2)
        adapter = HTTPAdapter(max_retries=retry, pool_connections=pool, pool_maxsize=pool)
        session = requests.Session()
        session.mount("https://", adapter)
        session.mount("http://", adapter)
        session.headers.update({
            "User-Agent": self.cfg.user_agent,
            "Accept-Language": "en-US,en;q=0.9",
        })
        return session

    @property
    def session(self) -> requests.Session:
        # requests.Session is not safe to share across threads, so each worker
        # gets its own connection pool.
        session = getattr(self._local, "session", None)
        if session is None:
            session = self._make_session()
            self._local.session = session
        return session

    def _throttle(self, host: str = "") -> None:
        # Per-host clock.  Board APIs get a short delay; repost hosts
        # keep the full, polite REQUEST_DELAY.
        key = (host or "").lower()
        base, jitter = self._delay_for(key)
        target = base + (random.uniform(0.0, jitter) if jitter > 0 else 0.0)
        with self._throttle_lock:
            lock = self._host_locks.get(key)
            if lock is None:
                lock = self._host_locks[key] = threading.Lock()
        with lock:
            elapsed = time.monotonic() - self._host_last.get(key, 0.0)
            if elapsed < target:
                time.sleep(target - elapsed)
            self._host_last[key] = time.monotonic()
        with self._throttle_lock:
            self.request_count += 1

    # Hosts that punish rapid requests (search engines and repost boards).
    SENSITIVE_HOST_PARTS = (
        "linkedin.com",
        "naukri.com",
        "indeed.com",
    )

    def is_sensitive_host(self, host: str) -> bool:
        host = (host or "").lower()
        return any(part in host for part in self.SENSITIVE_HOST_PARTS)

    def _delay_for(self, host: str) -> tuple[float, float]:
        if self.is_sensitive_host(host):
            return (self.cfg.delay, self.cfg.delay_jitter)
        return (self.cfg.board_delay, self.cfg.board_jitter)

    def _proxies(self) -> dict[str, str] | None:
        if not self.cfg.proxy:
            return None
        return {"http": self.cfg.proxy, "https": self.cfg.proxy}

    def get(self, url: str, **kwargs: Any) -> requests.Response:
        self._throttle(urlparse(url).netloc)
        kwargs.setdefault("timeout", self.cfg.timeout)
        proxies = self._proxies()
        if proxies:
            kwargs.setdefault("proxies", proxies)
        try:
            response = self.session.get(url, **kwargs)
            response.raise_for_status()
        except requests.RequestException as exc:
            status = getattr(getattr(exc, "response", None), "status_code", "")
            self.note_board_result(False, f"{status} {exc}".strip())
            raise
        self.note_board_result(True)
        return response

    def get_text(self, url: str) -> str:
        return self.get(url).text

    def get_json(self, url: str) -> Any:
        return self.get(url).json()

    def post_json(self, url: str, payload: Any) -> Any:
        self._throttle(urlparse(url).netloc)
        kwargs: dict[str, Any] = {"json": payload, "timeout": self.cfg.timeout}
        proxies = self._proxies()
        if proxies:
            kwargs["proxies"] = proxies
        try:
            response = self.session.post(url, **kwargs)
            response.raise_for_status()
        except requests.RequestException as exc:
            status = getattr(getattr(exc, "response", None), "status_code", "")
            self.note_board_result(False, f"{status} {exc}".strip())
            raise
        self.note_board_result(True)
        return response.json()

    # -- cached variants -------------------------------------------------- #
    # Board listings rarely change within a day.  These wrappers store the raw
    # payload on disk and replay it on the next run.
    def get_json_cached(self, url: str) -> Any:
        cached = self.raw_cache.get("GET", url)
        if cached is not None:
            return json.loads(cached)
        response = self.get(url)
        self.raw_cache.put("GET", url, None, response.text)
        return response.json()

    def get_text_cached(self, url: str) -> str:
        cached = self.raw_cache.get("GET", url)
        if cached is not None:
            return cached
        text = self.get_text(url)
        self.raw_cache.put("GET", url, None, text)
        return text

    def post_json_cached(self, url: str, payload: Any) -> Any:
        cached = self.raw_cache.get("POST", url, payload)
        if cached is not None:
            return json.loads(cached)
        data = self.post_json(url, payload)
        self.raw_cache.put("POST", url, payload, json.dumps(data))
        return data


def check_robots(client: Client, boards: dict[str, list[str]]) -> list[tuple[str, str]]:
    """Ask each host's robots.txt whether the paths we use are allowed.

    Advisory only: the finding is reported so it can be reviewed, and the
    scrape is never silently changed because of it.
    """
    findings: list[tuple[str, str]] = []
    seen: set[str] = set()
    probes: list[str] = []
    for site, board_list in boards.items():
        for board in board_list:
            from sources.registry import probe_url_for
            url = probe_url_for(site, board)
            if url:
                probes.append(url)
    for url in probes:
        host = urlparse(url).netloc
        if host in seen:
            continue
        seen.add(host)
        robots_url = f"https://{host}/robots.txt"
        parser = robotparser.RobotFileParser()
        parser.set_url(robots_url)
        try:
            body = client.get_text(robots_url)
        except Exception as exc:  # noqa: BLE001 - advisory only
            findings.append((host, f"robots.txt unavailable ({type(exc).__name__})"))
            continue
        if not body.strip():
            findings.append((host, "robots.txt empty - no restrictions published"))
            continue
        parser.parse(body.splitlines())
        if parser.can_fetch(client.cfg.user_agent, url):
            findings.append((host, "allowed"))
        else:
            findings.append((host, "DISALLOWED for the path this scraper uses"))
    return findings


HEADER_FILL = PatternFill("solid", fgColor="1F3864")
HEADER_FONT = Font(bold=True, color="FFFFFF")



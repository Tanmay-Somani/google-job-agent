"""SQLite state store for boards and raw HTTP responses.

Phase 1 of the cache evolution: keep the existing file-cache classes working,
but give the scraper a real database with board health, yield, and HTTP
metadata (ETag / Last-Modified / content hash).  The database is the source of
truth for board discovery; ``data/boards.csv`` is kept as a readable export.

The store is intentionally dependency-free (stdlib sqlite3) so it stays fully
offline and testable.
"""

from __future__ import annotations

import hashlib
import json
import re
import sqlite3
import threading
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterable

# Exponential backoff for a board that keeps failing.  After the last step the
# board is disabled instead of being retried forever.
BACKOFF_HOURS = (1, 6, 24, 72, 168)
DISABLE_AFTER_FAILURES = 6


def job_fingerprint(
    site: str,
    job_id: str = "",
    apply_url: str = "",
    job_url: str = "",
    title: str = "",
    company: str = "",
) -> str:
    """Stable identity for a posting: the source site plus its own job id.

    A board occasionally omits the id, so the apply/job URL and finally
    title+company are used as fallbacks.  The raw
    ``site + id`` pair is hashed to keep the table compact and index friendly.
    """
    site = (site or "").strip().lower()
    ident = (job_id or "").strip()
    if not ident:
        from normalize import canonicalize_url
        ident = canonicalize_url(apply_url or job_url or "").lower()
    if not ident:
        ident = (
            f"{(title or '').strip().lower()}|{(company or '').strip().lower()}"
        )
    return hashlib.sha1(f"{site}\n{ident}".encode("utf-8")).hexdigest()


def normalize_company_key(name: str) -> str:
    """Normalised identity for a company, shared by the registry and jobs.

    The ATS discoveries and the job rows use the same key so a company found
    through an apply URL is recognised when the same employer later appears in
    a job row (case and punctuation do not split the registry).
    """
    return re.sub(r"[^a-z0-9]+", " ", (name or "").lower()).strip()


def content_key(company: str, title: str) -> str:
    """Stable company+title identity, independent of the board's posting id.

    Some boards (Internshala especially) hand a relisted role a brand-new job
    id each time a foundation reposts it, so the id-based fingerprint sees a
    new job every run.  Hashing the normalised employer and title instead lets
    the store recognise the relist as the same role.  A blank employer or title
    returns ``""`` because there is nothing reliable to match on.
    """
    company_norm = re.sub(r"[^a-z0-9]+", " ", (company or "").lower()).strip()
    title_norm = re.sub(r"[^a-z0-9]+", " ", (title or "").lower()).strip()
    if not company_norm or not title_norm:
        return ""
    return hashlib.sha1(f"{company_norm}\n{title_norm}".encode("utf-8")).hexdigest()


@dataclass
class JobSyncResult:
    """What one run's job snapshot changed in the persistent store."""

    new: list[str] = field(default_factory=list)
    closed: list[str] = field(default_factory=list)
    changed: list[str] = field(default_factory=list)
    reopened: list[str] = field(default_factory=list)
    seen: int = 0


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _iso(moment: datetime | None = None) -> str:
    moment = moment or _now()
    return moment.astimezone(timezone.utc).isoformat(timespec="seconds").replace(
        "+00:00", "Z"
    )


def _parse(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None


def cache_key(method: str, url: str, payload: Any = None) -> str:
    """Same key the file cache uses, so migration can reuse existing entries."""
    raw = f"{method}\n{url}"
    if payload is not None:
        raw += "\n" + json.dumps(payload, sort_keys=True)
    return hashlib.sha1(raw.encode("utf-8")).hexdigest()


class StateStore:
    """A small, thread-safe SQLite store for boards + cached responses.

    The public ``get`` / ``put`` methods mirror ``RawCache`` on purpose: the
    scraper can swap one for the other without changing call sites.
    """

    def __init__(self, path: Path, hours: int = 24, enabled: bool = True) -> None:
        self.path = Path(path)
        self.hours = hours
        self.enabled = enabled
        self.hits = 0
        self.misses = 0
        self.stores = 0
        self._lock = threading.RLock()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(
            str(self.path), check_same_thread=False, timeout=30
        )
        self._conn.row_factory = sqlite3.Row
        try:
            self._conn.execute("PRAGMA journal_mode=WAL")
            self._conn.execute("PRAGMA synchronous=NORMAL")
        except sqlite3.DatabaseError:
            pass
        self._create_schema()

    # -- plumbing --------------------------------------------------------- #
    def close(self) -> None:
        with self._lock:
            try:
                self._conn.close()
            except sqlite3.Error:
                pass

    def _create_schema(self) -> None:
        with self._lock:
            self._conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS boards (
                    site          TEXT NOT NULL,
                    board         TEXT NOT NULL,
                    source        TEXT NOT NULL DEFAULT 'seed',
                    first_seen    TEXT NOT NULL,
                    last_seen     TEXT,
                    last_ok       TEXT,
                    last_error    TEXT,
                    ok_count      INTEGER NOT NULL DEFAULT 0,
                    fail_count    INTEGER NOT NULL DEFAULT 0,
                    yield_7d      INTEGER NOT NULL DEFAULT 0,
                    next_fetch_at TEXT,
                    enabled       INTEGER NOT NULL DEFAULT 1,
                    PRIMARY KEY (site, board)
                );

                CREATE TABLE IF NOT EXISTS http_cache (
                    url_hash      TEXT PRIMARY KEY,
                    method        TEXT NOT NULL,
                    url           TEXT NOT NULL,
                    payload_hash  TEXT,
                    status        INTEGER,
                    etag          TEXT,
                    last_modified TEXT,
                    fetched_at    TEXT NOT NULL,
                    expires_at    TEXT NOT NULL,
                    body          TEXT NOT NULL,
                    body_hash     TEXT
                );

                CREATE INDEX IF NOT EXISTS idx_http_expires
                    ON http_cache (expires_at);

                CREATE TABLE IF NOT EXISTS meta (
                    key   TEXT PRIMARY KEY,
                    value TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS jobs (
                    fingerprint   TEXT PRIMARY KEY,
                    site          TEXT NOT NULL,
                    board         TEXT NOT NULL DEFAULT '',
                    job_id        TEXT NOT NULL DEFAULT '',
                    company       TEXT NOT NULL DEFAULT '',
                    title         TEXT NOT NULL DEFAULT '',
                    location_raw  TEXT NOT NULL DEFAULT '',
                    country       TEXT NOT NULL DEFAULT '',
                    city          TEXT NOT NULL DEFAULT '',
                    apply_url     TEXT NOT NULL DEFAULT '',
                    job_url       TEXT NOT NULL DEFAULT '',
                    content_hash  TEXT NOT NULL DEFAULT '',
                    first_seen    TEXT NOT NULL,
                    last_seen     TEXT NOT NULL,
                    last_changed  TEXT NOT NULL,
                    closed_at     TEXT,
                    row_json      TEXT NOT NULL DEFAULT '{}'
                );

                CREATE INDEX IF NOT EXISTS idx_jobs_site_board
                    ON jobs (site, board);
                CREATE INDEX IF NOT EXISTS idx_jobs_open
                    ON jobs (closed_at, last_seen);

                -- The first posting that owned each company+title pair.  A
                -- later posting with a different fingerprint is a relist of
                -- that role (foundations rotate the board's job id), so it can
                -- be hidden instead of treated as a new job.
                CREATE TABLE IF NOT EXISTS job_content (
                    content_key       TEXT PRIMARY KEY,
                    first_fingerprint TEXT NOT NULL,
                    company           TEXT NOT NULL DEFAULT '',
                    title             TEXT NOT NULL DEFAULT '',
                    first_seen        TEXT NOT NULL,
                    last_seen         TEXT NOT NULL,
                    repost_count      INTEGER NOT NULL DEFAULT 0
                );

                CREATE INDEX IF NOT EXISTS idx_job_content_first_seen
                    ON job_content (first_seen);

                CREATE TABLE IF NOT EXISTS runs (
                    run_id        INTEGER PRIMARY KEY AUTOINCREMENT,
                    started_at    TEXT NOT NULL,
                    finished_at   TEXT,
                    status        TEXT NOT NULL DEFAULT 'running',
                    jobs_seen     INTEGER NOT NULL DEFAULT 0,
                    jobs_new      INTEGER NOT NULL DEFAULT 0,
                    jobs_closed   INTEGER NOT NULL DEFAULT 0,
                    jobs_changed  INTEGER NOT NULL DEFAULT 0,
                    notes         TEXT
                );

                -- Parsed board payloads keyed by the raw body hash.  When a
                -- board's payload has not changed, the next run reuses this
                -- instead of rebuilding thousands of Job objects.
                CREATE TABLE IF NOT EXISTS parsed_boards (
                    site       TEXT NOT NULL,
                    board      TEXT NOT NULL,
                    body_hash  TEXT NOT NULL,
                    jobs_json  TEXT NOT NULL,
                    parsed_at  TEXT NOT NULL,
                    PRIMARY KEY (site, board)
                );

                -- Growth layer.  Companies and board candidates are discovered
                -- from stored data (jobs, apply URLs, raw cache) and promoted
                -- only after a probe proves they return jobs.  Nothing here is
                -- destructive: dead boards are marked, never deleted.
                CREATE TABLE IF NOT EXISTS companies (
                    company_key      TEXT PRIMARY KEY,
                    name             TEXT NOT NULL DEFAULT '',
                    aliases          TEXT NOT NULL DEFAULT '[]',
                    domain           TEXT NOT NULL DEFAULT '',
                    source           TEXT NOT NULL DEFAULT '',
                    discovery_source TEXT NOT NULL DEFAULT '',
                    confidence       REAL NOT NULL DEFAULT 0.5,
                    status           TEXT NOT NULL DEFAULT 'active',
                    board_count      INTEGER NOT NULL DEFAULT 0,
                    opening_count    INTEGER NOT NULL DEFAULT 0,
                    kept_count       INTEGER NOT NULL DEFAULT 0,
                    first_seen       TEXT NOT NULL,
                    last_seen        TEXT NOT NULL,
                    notes            TEXT NOT NULL DEFAULT ''
                );

                CREATE INDEX IF NOT EXISTS idx_companies_status
                    ON companies (status);

                CREATE TABLE IF NOT EXISTS board_candidates (
                    site          TEXT NOT NULL,
                    board         TEXT NOT NULL,
                    company_key   TEXT NOT NULL DEFAULT '',
                    name          TEXT NOT NULL DEFAULT '',
                    source        TEXT NOT NULL DEFAULT '',
                    confidence    REAL NOT NULL DEFAULT 0.5,
                    status        TEXT NOT NULL DEFAULT 'pending',
                    first_seen    TEXT NOT NULL,
                    last_seen     TEXT NOT NULL,
                    last_probe_at TEXT,
                    probe_error   TEXT NOT NULL DEFAULT '',
                    probes        INTEGER NOT NULL DEFAULT 0,
                    PRIMARY KEY (site, board)
                );

                CREATE INDEX IF NOT EXISTS idx_candidates_status
                    ON board_candidates (status, confidence);

                CREATE TABLE IF NOT EXISTS source_stats (
                    run_id           INTEGER NOT NULL,
                    site             TEXT NOT NULL,
                    board            TEXT NOT NULL DEFAULT '',
                    query            TEXT NOT NULL DEFAULT '',
                    company_key      TEXT NOT NULL DEFAULT '',
                    scraped          INTEGER NOT NULL DEFAULT 0,
                    kept             INTEGER NOT NULL DEFAULT 0,
                    unique_companies INTEGER NOT NULL DEFAULT 0,
                    apply_links      INTEGER NOT NULL DEFAULT 0,
                    detail_failures  INTEGER NOT NULL DEFAULT 0,
                    requests         INTEGER NOT NULL DEFAULT 0,
                    duration_seconds REAL NOT NULL DEFAULT 0,
                    error            TEXT NOT NULL DEFAULT '',
                    PRIMARY KEY (run_id, site, board, query, company_key)
                );

                CREATE INDEX IF NOT EXISTS idx_source_stats_run
                    ON source_stats (run_id, site, board);

                CREATE TABLE IF NOT EXISTS company_contacts (
                    company_key      TEXT NOT NULL DEFAULT '',
                    company_name     TEXT NOT NULL DEFAULT '',
                    contact_name     TEXT NOT NULL DEFAULT '',
                    contact_title    TEXT NOT NULL DEFAULT '',
                    persona          TEXT NOT NULL DEFAULT '',
                    seniority_relation TEXT NOT NULL DEFAULT '',
                    profile_url      TEXT NOT NULL DEFAULT '',
                    email            TEXT NOT NULL DEFAULT '',
                    location         TEXT NOT NULL DEFAULT '',
                    source           TEXT NOT NULL DEFAULT 'manual',
                    confidence       REAL NOT NULL DEFAULT 0.5,
                    verified         INTEGER NOT NULL DEFAULT 0,
                    status           TEXT NOT NULL DEFAULT 'active',
                    retrieved_at     TEXT NOT NULL,
                    notes            TEXT NOT NULL DEFAULT '',
                    PRIMARY KEY (company_key, contact_name, contact_title, profile_url)
                );

                CREATE INDEX IF NOT EXISTS idx_company_contacts_company
                    ON company_contacts (company_key, status);

                -- Advisory evidence mined from job descriptions. Kept apart
                -- from manual contacts so imported/manual rows always win.
                CREATE TABLE IF NOT EXISTS contact_evidence (
                    evidence_key  TEXT PRIMARY KEY,
                    company_key   TEXT NOT NULL DEFAULT '',
                    company_name  TEXT NOT NULL DEFAULT '',
                    contact_name  TEXT NOT NULL DEFAULT '',
                    contact_title TEXT NOT NULL DEFAULT '',
                    persona       TEXT NOT NULL DEFAULT '',
                    email         TEXT NOT NULL DEFAULT '',
                    linkedin_url  TEXT NOT NULL DEFAULT '',
                    evidence_text TEXT NOT NULL DEFAULT '',
                    source_url    TEXT NOT NULL DEFAULT '',
                    source        TEXT NOT NULL DEFAULT 'job_description',
                    location      TEXT NOT NULL DEFAULT '',
                    confidence    REAL NOT NULL DEFAULT 0,
                    seen_count    INTEGER NOT NULL DEFAULT 1,
                    first_seen    TEXT NOT NULL,
                    last_seen     TEXT NOT NULL
                );

                CREATE INDEX IF NOT EXISTS idx_contact_evidence_company
                    ON contact_evidence (company_key, persona, confidence);
                """
            )
            # Existing databases predate the health/growth columns.  Add them
            # in place instead of forcing a destructive rebuild.
            self._ensure_columns("boards", {
                "status": "TEXT NOT NULL DEFAULT 'active'",
                "manual": "INTEGER NOT NULL DEFAULT 0",
                "last_probe_at": "TEXT",
                "probes": "INTEGER NOT NULL DEFAULT 0",
                "yield_30d": "INTEGER NOT NULL DEFAULT 0",
                "requests_30d": "INTEGER NOT NULL DEFAULT 0",
                "avg_duration": "REAL NOT NULL DEFAULT 0",
            })
            self._conn.execute(
                "UPDATE boards SET status = 'disabled' "
                "WHERE enabled = 0 AND status = 'active'"
            )
            self._conn.commit()
            self._backfill_content()

    def _ensure_columns(
        self, table: str, columns: dict[str, str]
    ) -> None:
        """Add missing columns to an older database without rebuilding it."""
        with self._lock:
            existing = {
                str(row[1])
                for row in self._conn.execute(f"PRAGMA table_info({table})")
            }
            for name, definition in columns.items():
                if name not in existing:
                    self._conn.execute(
                        f"ALTER TABLE {table} ADD COLUMN {name} {definition}"
                    )

    def _backfill_content(self) -> None:
        """Seed ``job_content`` from the job history exactly once.

        Existing state.db files predate the content table, so without this a
        repost would survive the first run after the upgrade.  The earliest
        stored row for each company+title becomes the owner.
        """
        if self._meta("content_backfill_v1"):
            return
        rows = self._rows(
            "SELECT fingerprint, company, title, first_seen FROM jobs "
            "ORDER BY first_seen"
        )
        with self._lock:
            for row in rows:
                key = content_key(
                    str(row["company"] or ""), str(row["title"] or "")
                )
                if not key:
                    continue
                self._conn.execute(
                    """
                    INSERT OR IGNORE INTO job_content (
                        content_key, first_fingerprint, company, title,
                        first_seen, last_seen
                    ) VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (
                        key,
                        str(row["fingerprint"]),
                        str(row["company"] or ""),
                        str(row["title"] or ""),
                        str(row["first_seen"]),
                        str(row["first_seen"]),
                    ),
                )
            self._conn.commit()
        self._set_meta("content_backfill_v1", _iso())

    def _rows(self, sql: str, params: tuple[Any, ...] = ()) -> list[sqlite3.Row]:
        with self._lock:
            return list(self._conn.execute(sql, params).fetchall())

    def _execute(self, sql: str, params: tuple[Any, ...] = ()) -> sqlite3.Cursor:
        with self._lock:
            cursor = self._conn.execute(sql, params)
            self._conn.commit()
            return cursor

    def _meta(self, key: str) -> str | None:
        rows = self._rows("SELECT value FROM meta WHERE key = ?", (key,))
        return rows[0]["value"] if rows else None

    def _set_meta(self, key: str, value: str) -> None:
        self._execute(
            "INSERT INTO meta (key, value) VALUES (?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (key, value),
        )

    # -- board registry --------------------------------------------------- #
    def upsert_board(
        self, site: str, board: str, source: str = "manual", reenable: bool = True
    ) -> None:
        """Add or refresh a board.

        ``reenable=False`` preserves a board that health has disabled.  Bulk
        loads (seed packs + the CSV export) must use it, otherwise every run
        resurrects a board that 404'd on the previous run and the backoff is
        pointless.  A fresh discovery or a successful fetch passes True.
        """
        site = (site or "").strip().lower()
        board = (board or "").strip()
        if not site or not board:
            return
        now = _iso()
        manual = 1 if source == "manual" else 0
        self._execute(
            """
            INSERT INTO boards (
                site, board, source, first_seen, last_seen, enabled,
                status, manual
            ) VALUES (?, ?, ?, ?, ?, 1, 'active', ?)
            ON CONFLICT(site, board) DO UPDATE SET
                last_seen = excluded.last_seen,
                source = CASE WHEN ? = 'manual' THEN excluded.source
                              ELSE boards.source END,
                manual = CASE WHEN ? = 1 THEN 1 ELSE boards.manual END,
                enabled = CASE WHEN ? = 1 THEN 1 ELSE boards.enabled END,
                status = CASE WHEN ? = 1 THEN 'active' ELSE boards.status END
            """,
            (
                site, board, source, now, now, manual,
                source, manual, 1 if reenable else 0, 1 if reenable else 0,
            ),
        )

    def upsert_boards(
        self,
        mapping: dict[str, list[str]],
        source: str = "manual",
        reenable: bool = True,
    ) -> int:
        added = 0
        for site, boards in (mapping or {}).items():
            for board in boards or []:
                if not board:
                    continue
                self.upsert_board(site, board, source, reenable=reenable)
                added += 1
        return added

    def boards_for(
        self,
        site: str,
        include_disabled: bool = False,
        recent_days: int = 30,
    ) -> list[str]:
        """Boards for a site, most valuable first.

        ``yield_7d`` counts raw rows scraped, so huge global boards would
        always win the per-site cap even when they contribute no India or
        entry-level jobs.  Order by what actually produced a *kept* posting
        recently, then push currently-failing boards to the back.
        """
        cutoff = _iso(_now() - timedelta(days=max(1, recent_days)))
        rows = self._rows(
            """
            SELECT board FROM boards
            WHERE site = ? AND (enabled = 1 OR ? = 1)
            ORDER BY
                EXISTS (
                    SELECT 1 FROM jobs j
                    WHERE j.site = boards.site
                      AND j.board = boards.board
                      AND j.first_seen >= ?
                ) DESC,
                CASE status
                    WHEN 'active' THEN 0
                    WHEN 'degraded' THEN 1
                    WHEN 'cooldown' THEN 2
                    ELSE 3
                END ASC,
                manual DESC,
                CASE
                    WHEN last_error IS NOT NULL
                     AND (last_ok IS NULL OR last_error > last_ok)
                    THEN 1 ELSE 0
                END ASC,
                fail_count ASC,
                yield_30d DESC,
                yield_7d DESC,
                board COLLATE NOCASE
            """,
            (site, 1 if include_disabled else 0, cutoff),
        )
        return [row["board"] for row in rows]

    def board_meta(self, site: str) -> dict[str, dict[str, Any]]:
        rows = self._rows(
            """
            SELECT board, yield_7d, yield_30d, ok_count, fail_count,
                   requests_30d, avg_duration, next_fetch_at, enabled,
                   status, manual
            FROM boards WHERE site = ?
            """,
            (site,),
        )
        return {row["board"]: dict(row) for row in rows}

    def board_count(self, include_disabled: bool = False) -> int:
        rows = self._rows(
            "SELECT COUNT(*) AS n FROM boards WHERE enabled = 1 OR ? = 1",
            (1 if include_disabled else 0,),
        )
        return int(rows[0]["n"]) if rows else 0

    def is_due(self, site: str, board: str, now: datetime | None = None) -> bool:
        rows = self._rows(
            "SELECT enabled, next_fetch_at FROM boards WHERE site = ? AND board = ?",
            (site, board),
        )
        if not rows:
            # A board that is not in the registry yet is always worth a probe.
            return True
        row = rows[0]
        if not int(row["enabled"] or 0):
            return False
        next_fetch = _parse(row["next_fetch_at"])
        return next_fetch is None or next_fetch <= (now or _now())

    def select_boards_for_run(
        self,
        site: str,
        candidates: Iterable[str],
        cap: int,
        *,
        exploration_boards: Iterable[str | dict[str, Any]] = (),
        exploration_ratio: float = 0.2,
        recovery_ratio: float = 0.1,
        now: datetime | None = None,
    ) -> tuple[list[str], dict[str, int]]:
        """Pick boards with a proven / exploration / recovery budget.

        Proven boards are ordered by kept jobs per request, not raw volume.
        New candidates get a small exploration slot so they can prove
        themselves, and backing-off boards get a recovery slot.  Unused slots
        roll back to the proven pool, so a quiet week never wastes budget.
        """
        cap = max(0, int(cap))
        wanted = list(dict.fromkeys(
            value for value in (str(item).strip() for item in (candidates or []))
            if value
        ))
        if cap == 0 or not wanted:
            return [], {"proven": 0, "exploration": 0, "recovery": 0, "skipped": 0}

        moment = now or _now()
        meta = self.board_meta(site)
        cutoff = _iso(moment - timedelta(days=30))
        kept_rows = self._rows(
            "SELECT board, COUNT(*) AS n FROM jobs WHERE site = ? "
            "AND first_seen >= ? GROUP BY board",
            (site, cutoff),
        )
        kept = {
            str(row["board"]): int(row["n"] or 0) for row in kept_rows
        }

        exploration_confidence: dict[str, float] = {}
        for item in exploration_boards:
            if isinstance(item, dict):
                board = str(item.get("board") or "").strip()
                confidence = float(item.get("confidence") or 0.5)
            else:
                board, confidence = str(item).strip(), 0.5
            if board:
                exploration_confidence[board.lower()] = max(
                    exploration_confidence.get(board.lower(), 0.0), confidence
                )

        proven: list[str] = []
        recovery: list[str] = []
        exploration: list[str] = []
        skipped = 0
        for board in wanted:
            row = meta.get(board)
            if row:
                if not int(row["enabled"] or 0):
                    skipped += 1
                    continue
                next_fetch = _parse(row["next_fetch_at"])
                recovering = str(row["status"] or "") in {"cooldown", "degraded"}
                if next_fetch and next_fetch > moment and not recovering:
                    skipped += 1
                    continue
            else:
                recovering = False
            if board.lower() in exploration_confidence:
                exploration.append(board)
            elif recovering:
                recovery.append(board)
            else:
                # Unknown boards (not registered yet) and healthy boards both
                # land in the proven pool; the yield sort below decides them.
                proven.append(board)

        def cost(board: str) -> float:
            row = meta.get(board, {})
            requests = int(row.get("requests_30d") or 0) or (
                int(row.get("ok_count") or 0) + int(row.get("fail_count") or 0)
            )
            return max(1, requests)

        proven.sort(key=lambda board: (
            -int((meta.get(board) or {}).get("manual") or 0),
            kept.get(board, 0) == 0,
            -kept.get(board, 0) / cost(board),
            int((meta.get(board) or {}).get("fail_count") or 0),
            board.lower(),
        ))
        exploration.sort(key=lambda board: (
            -exploration_confidence.get(board.lower(), 0.5), board.lower()
        ))
        recovery.sort(key=lambda board: (
            str((meta.get(board) or {}).get("next_fetch_at") or ""),
            int((meta.get(board) or {}).get("fail_count") or 0),
            board.lower(),
        ))

        if cap < 5:
            exploration_target = 1 if cap >= 3 else 0
            proven_target = cap - exploration_target
            recovery_target = 0
        else:
            exploration_target = min(cap - 1, int(cap * max(0.0, exploration_ratio)))
            recovery_target = min(
                cap - exploration_target - 1,
                int(cap * max(0.0, recovery_ratio)),
            )
            proven_target = cap - exploration_target - recovery_target

        selected: list[str] = []
        used = {"proven": 0, "exploration": 0, "recovery": 0}
        for name, pool, target in (
            ("proven", proven, proven_target),
            ("exploration", exploration, exploration_target),
            ("recovery", recovery, recovery_target),
        ):
            take = pool[:target]
            del pool[:target]
            selected.extend(take)
            used[name] = len(take)

        for name, pool in (
            ("proven", proven), ("exploration", exploration), ("recovery", recovery)
        ):
            room = cap - len(selected)
            if room <= 0:
                break
            take = pool[:room]
            del pool[:room]
            selected.extend(take)
            used[name] += len(take)
        used["skipped"] = skipped
        return selected, used

    def record_board_result(
        self,
        site: str,
        board: str,
        ok: bool,
        jobs: int = 0,
        error: str = "",
        duration: float = 0.0,
    ) -> None:
        """Update health and yield after a board fetch.

        A success resets the failure counter and decays the yield towards the
        latest job count.  A failure pushes the next attempt out exponentially;
        repeated 404s and too many failures disable the board.
        """
        rows = self._rows(
            "SELECT ok_count, fail_count, yield_7d, yield_30d, "
            "requests_30d, avg_duration FROM boards "
            "WHERE site = ? AND board = ?",
            (site, board),
        )
        now = _now()
        if not rows:
            self.upsert_board(site, board, source="runtime")
            rows = self._rows(
                "SELECT ok_count, fail_count, yield_7d, yield_30d, "
            "requests_30d, avg_duration FROM boards "
                "WHERE site = ? AND board = ?",
                (site, board),
            )
        old = rows[0] if rows else {
            "ok_count": 0, "fail_count": 0, "yield_7d": 0,
            "yield_30d": 0, "requests_30d": 0, "avg_duration": 0,
        }
        cutoff = _iso(now - timedelta(days=30))
        kept_recent = self._rows(
            "SELECT COUNT(*) AS n FROM jobs WHERE site = ? AND board = ? "
            "AND first_seen >= ?",
            (site, board, cutoff),
        )
        kept_30d = int(kept_recent[0]["n"]) if kept_recent else 0
        requests_30d = int(old["requests_30d"] or 0) + 1
        avg_duration = (
            duration if not old["avg_duration"] else
            float(old["avg_duration"]) * 0.7 + duration * 0.3
        )
        if ok:
            old_ok = int(old["ok_count"] or 0)
            # First success uses the raw count; later runs use an EMA so one
            # quiet day does not bury a productive board.
            updated_yield = jobs if old_ok == 0 else int(
                int(old["yield_7d"] or 0) * 0.7 + jobs * 0.3
            )
            self._execute(
                """
                UPDATE boards SET
                    last_ok = ?, last_seen = ?, last_error = NULL,
                    ok_count = ?, fail_count = 0, yield_7d = ?,
                    yield_30d = ?, requests_30d = ?, avg_duration = ?,
                    status = 'active', last_probe_at = ?, probes = probes + 1,
                    next_fetch_at = NULL, enabled = 1
                WHERE site = ? AND board = ?
                """,
                (
                    _iso(now), _iso(now), old_ok + 1, updated_yield,
                    kept_30d, requests_30d, avg_duration, _iso(now),
                    site, board,
                ),
            )
            return

        failures = int(old["fail_count"] or 0) + 1
        error_text = error or ""
        lowered = error_text.lower()
        not_found = "404" in error_text
        dead_board = (
            not_found
            or "422" in error_text
            or "410" in error_text
            or "wrong data centre" in lowered
            or "retired tenant" in lowered
            or "board not found" in lowered
        )
        disabled = dead_board or failures >= DISABLE_AFTER_FAILURES
        step = min(failures, len(BACKOFF_HOURS)) - 1
        delay = timedelta(hours=BACKOFF_HOURS[step])
        status = "disabled" if disabled else "cooldown"
        self._execute(
            """
            UPDATE boards SET
                last_seen = ?, last_error = ?, fail_count = ?,
                yield_30d = ?, requests_30d = ?, avg_duration = ?,
                status = ?, last_probe_at = ?, probes = probes + 1,
                next_fetch_at = ?, enabled = ?
            WHERE site = ? AND board = ?
            """,
            (
                _iso(now),
                error_text[:500],
                failures,
                kept_30d,
                requests_30d,
                avg_duration,
                status,
                _iso(now),
                None if disabled else _iso(now + delay),
                0 if disabled else 1,
                site,
                board,
            ),
        )

    # -- company registry + candidate discovery ---------------------------- #
    def upsert_company(
        self,
        name: str,
        *,
        source: str = "",
        discovery_source: str = "",
        domain: str = "",
        alias: str = "",
        confidence: float = 0.5,
        status: str = "active",
        now: str | None = None,
    ) -> str:
        """Register a company, merging aliases without losing its first source.

        A company disabled or blacklisted by hand stays that way; automatic
        discoveries only refresh its sightings and confidence.
        """
        label = (name or "").strip()
        extra = (alias or "").strip()
        key = normalize_company_key(label or extra)
        if not key:
            return ""
        seen_at = now or _iso()
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM companies WHERE company_key = ?", (key,)
            ).fetchone()
            aliases: list[str] = []
            if row is not None:
                try:
                    stored = json.loads(row["aliases"] or "[]")
                    if isinstance(stored, list):
                        aliases = [str(value) for value in stored if value]
                except (TypeError, ValueError):
                    aliases = []
            for value in (label, extra):
                if value and value not in aliases:
                    aliases.append(value)
            if row is None:
                self._conn.execute(
                    """
                    INSERT INTO companies (
                        company_key, name, aliases, domain, source,
                        discovery_source, confidence, status,
                        first_seen, last_seen, notes
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, '')
                    """,
                    (
                        key, label or extra, json.dumps(aliases, ensure_ascii=False),
                        (domain or "").strip().lower(), source,
                        discovery_source or source, confidence, status,
                        seen_at, seen_at,
                    ),
                )
            else:
                locked = str(row["status"] or "") in {"disabled", "blacklisted", "manual"}
                self._conn.execute(
                    """
                    UPDATE companies SET
                        name = CASE WHEN name = '' THEN ? ELSE name END,
                        aliases = ?,
                        domain = CASE WHEN domain = '' THEN ? ELSE domain END,
                        source = CASE WHEN source = '' THEN ? ELSE source END,
                        discovery_source = CASE WHEN discovery_source = ''
                                               THEN ? ELSE discovery_source END,
                        confidence = MAX(confidence, ?),
                        status = CASE WHEN ? = 1 THEN companies.status ELSE ? END,
                        last_seen = ?
                    WHERE company_key = ?
                    """,
                    (
                        label or extra,
                        json.dumps(aliases, ensure_ascii=False),
                        (domain or "").strip().lower(),
                        source,
                        discovery_source or source,
                        confidence,
                        1 if locked else 0,
                        status,
                        seen_at,
                        key,
                    ),
                )
            self._conn.commit()
        return key

    def set_company_status(self, name: str, status: str) -> None:
        """Explicit status change (manual overrides win over auto-discovery)."""
        key = normalize_company_key(name)
        if key:
            self._execute(
                "UPDATE companies SET status = ?, last_seen = ? WHERE company_key = ?",
                (status, _iso(), key),
            )

    def upsert_board_candidate(
        self,
        site: str,
        board: str,
        *,
        company: str = "",
        source: str = "",
        confidence: float = 0.5,
        status: str = "pending",
        now: str | None = None,
    ) -> str:
        """Queue a board for a polite probe before it becomes a live board."""
        site = (site or "").strip().lower()
        board = (board or "").strip()
        if not site or not board:
            return ""
        key = normalize_company_key(company)
        seen_at = now or _iso()
        with self._lock:
            live = self._conn.execute(
                "SELECT enabled, status FROM boards WHERE site = ? AND board = ?",
                (site, board),
            ).fetchone()
            if live is not None and int(live["enabled"] or 0):
                status = "active"
            elif live is not None and str(live["status"] or "") == "disabled":
                status = "dead"
            row = self._conn.execute(
                "SELECT * FROM board_candidates WHERE site = ? AND board = ?",
                (site, board),
            ).fetchone()
            if row is None:
                self._conn.execute(
                    """
                    INSERT INTO board_candidates (
                        site, board, company_key, name, source, confidence,
                        status, first_seen, last_seen
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (site, board, key, (company or "").strip(), source,
                     confidence, status, seen_at, seen_at),
                )
            else:
                # Once probed, only an explicit probe result moves the status.
                probed = str(row["status"] or "") in {"active", "dead", "rejected"}
                self._conn.execute(
                    """
                    UPDATE board_candidates SET
                        company_key = CASE WHEN company_key = '' THEN ? ELSE company_key END,
                        name = CASE WHEN name = '' THEN ? ELSE name END,
                        confidence = MAX(confidence, ?),
                        last_seen = ?,
                        status = CASE WHEN ? = 1 THEN status ELSE ? END
                    WHERE site = ? AND board = ?
                    """,
                    (key, (company or "").strip(), confidence, seen_at,
                     1 if probed else 0, status, site, board),
                )
            self._conn.commit()
        self._refresh_company_board_counts()
        return key

    def pending_candidates(
        self, site: str | None = None, limit: int = 50
    ) -> list[dict[str, Any]]:
        sql = (
            "SELECT site, board, company_key, name, source, confidence, status "
            "FROM board_candidates WHERE status = 'pending'"
        )
        params: tuple[Any, ...] = ()
        if site:
            sql += " AND site = ?"
            params = (site,)
        sql += " ORDER BY confidence DESC, last_seen DESC LIMIT ?"
        rows = self._rows(sql, (*params, max(1, int(limit))))
        return [dict(row) for row in rows]

    def candidate_keys(self) -> set[tuple[str, str]]:
        rows = self._rows("SELECT site, board FROM board_candidates")
        return {
            (str(row["site"]).lower(), str(row["board"]).lower())
            for row in rows
        }

    def record_candidate_probe(
        self,
        site: str,
        board: str,
        ok: bool,
        *,
        error: str = "",
        jobs: int = 0,
    ) -> None:
        """Promote a candidate only after its probe returned live data."""
        status = "active" if ok else "dead"
        self._execute(
            """
            UPDATE board_candidates SET
                status = ?, last_probe_at = ?, probe_error = ?,
                probes = probes + 1, last_seen = ?
            WHERE site = ? AND board = ?
            """,
            (status, _iso(), (error or "")[:500], _iso(), site, board),
        )
        if ok:
            self.upsert_board(site, board, source="candidate", reenable=True)
        self._refresh_company_board_counts()

    def _refresh_company_board_counts(self) -> None:
        rows = self._rows(
            "SELECT company_key, COUNT(*) AS n FROM board_candidates "
            "WHERE status = 'active' AND company_key <> '' GROUP BY company_key"
        )
        counts = {str(row["company_key"]): int(row["n"] or 0) for row in rows}
        with self._lock:
            for key, count in counts.items():
                self._conn.execute(
                    "UPDATE companies SET board_count = ? WHERE company_key = ?",
                    (count, key),
                )
            self._conn.commit()

    def update_company_observations(
        self, observations: Iterable[dict[str, Any]], seen_at: str | None = None
    ) -> None:
        """Refresh company counts from this run's rows and stored open jobs.

        ``observations`` are aggregates of ``{company, site, board, seen, kept}``.
        ``opening_count`` is the number of currently open postings in the state
        store; ``kept_count`` is what survived this run's filters.
        """
        seen_at = seen_at or _iso()
        buckets = [dict(item) for item in (observations or []) if item]
        for item in buckets:
            company = str(item.get("company") or "").strip()
            if company:
                self.upsert_company(
                    company,
                    source=str(item.get("source") or "job"),
                    discovery_source=str(item.get("source") or "job"),
                    confidence=0.55,
                    now=seen_at,
                )

        kept: dict[str, int] = {}
        for item in buckets:
            key = normalize_company_key(str(item.get("company") or ""))
            if key:
                kept[key] = kept.get(key, 0) + int(item.get("kept") or 0)
        openings: dict[str, int] = {}
        for row in self._rows(
            "SELECT company FROM jobs WHERE closed_at IS NULL"
        ):
            key = normalize_company_key(str(row["company"] or ""))
            if key:
                openings[key] = openings.get(key, 0) + 1
        self._refresh_company_board_counts()
        with self._lock:
            for key in sorted(set(kept) | set(openings)):
                self._conn.execute(
                    """
                    UPDATE companies SET
                        opening_count = ?, kept_count = ?, last_seen = ?
                    WHERE company_key = ?
                    """,
                    (openings.get(key, 0), kept.get(key, 0), seen_at, key),
                )
            self._conn.commit()

    def companies(self, limit: int = 100) -> list[dict[str, Any]]:
        rows = self._rows(
            "SELECT * FROM companies ORDER BY kept_count DESC, last_seen DESC LIMIT ?",
            (max(1, int(limit)),),
        )
        return [dict(row) for row in rows]

    # -- contacts (manual / imported, Option A) --------------------------- #
    def upsert_company_contact(
        self,
        *,
        company: str,
        contact_name: str = "",
        contact_title: str = "",
        persona: str = "",
        seniority_relation: str = "",
        profile_url: str = "",
        email: str = "",
        location: str = "",
        source: str = "manual",
        confidence: float = 0.5,
        verified: bool = False,
        status: str = "active",
        notes: str = "",
        retrieved_at: str | None = None,
    ) -> str:
        """Store a contact lead for a company.

        Manual rows are authoritative. Identity is based on company key plus
        name/title/profile URL so the same person can be refreshed safely.
        """
        company_name = (company or "").strip()
        company_key = normalize_company_key(company_name)
        if not company_key:
            return ""
        name = (contact_name or "").strip()
        title = (contact_title or "").strip()
        url = (profile_url or "").strip()
        seen_at = retrieved_at or _iso()
        if not any([name, title, url, (email or "").strip()]):
            return ""
        with self._lock:
            existing = self._conn.execute(
                """
                SELECT source, status FROM company_contacts
                WHERE company_key = ? AND contact_name = ? AND contact_title = ?
                  AND profile_url = ?
                """,
                (company_key, name, title, url),
            ).fetchone()
            manual_locked = bool(
                existing and str(existing["source"] or "") == "manual"
                and source != "manual"
            )
            if existing is None:
                self._conn.execute(
                    """
                    INSERT INTO company_contacts (
                        company_key, company_name, contact_name, contact_title,
                        persona, seniority_relation, profile_url, email, location,
                        source, confidence, verified, status, retrieved_at, notes
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        company_key, company_name, name, title,
                        (persona or "").strip(), (seniority_relation or "").strip(),
                        url, (email or "").strip(), (location or "").strip(),
                        (source or "manual").strip(), float(confidence),
                        1 if verified else 0, (status or "active").strip(),
                        seen_at, (notes or "").strip(),
                    ),
                )
            elif not manual_locked:
                self._conn.execute(
                    """
                    UPDATE company_contacts SET
                        company_name = CASE WHEN ? <> '' THEN ? ELSE company_name END,
                        persona = CASE WHEN ? <> '' THEN ? ELSE persona END,
                        seniority_relation = CASE WHEN ? <> '' THEN ? ELSE seniority_relation END,
                        email = CASE WHEN ? <> '' THEN ? ELSE email END,
                        location = CASE WHEN ? <> '' THEN ? ELSE location END,
                        source = CASE WHEN ? <> '' THEN ? ELSE source END,
                        confidence = MAX(confidence, ?),
                        verified = MAX(verified, ?),
                        status = CASE WHEN ? <> '' THEN ? ELSE status END,
                        retrieved_at = ?,
                        notes = CASE WHEN ? <> '' THEN ? ELSE notes END
                    WHERE company_key = ? AND contact_name = ? AND contact_title = ?
                      AND profile_url = ?
                    """,
                    (
                        company_name, company_name,
                        (persona or "").strip(), (persona or "").strip(),
                        (seniority_relation or "").strip(), (seniority_relation or "").strip(),
                        (email or "").strip(), (email or "").strip(),
                        (location or "").strip(), (location or "").strip(),
                        (source or "").strip(), (source or "").strip(),
                        float(confidence),
                        1 if verified else 0,
                        (status or "").strip(), (status or "").strip(),
                        seen_at,
                        (notes or "").strip(), (notes or "").strip(),
                        company_key, name, title, url,
                    ),
                )
            self._conn.commit()
        return company_key

    def company_contacts(
        self,
        company: str | None = None,
        *,
        limit: int = 500,
        active_only: bool = True,
    ) -> list[dict[str, Any]]:
        where = []
        params: list[Any] = []
        if company:
            where.append("company_key = ?")
            params.append(normalize_company_key(company))
        if active_only:
            where.append("status = 'active'")
        sql = "SELECT * FROM company_contacts"
        if where:
            sql += " WHERE " + " AND ".join(where)
        sql += " ORDER BY company_name COLLATE NOCASE, persona, confidence DESC, retrieved_at DESC LIMIT ?"
        params.append(max(1, int(limit)))
        return [dict(row) for row in self._rows(sql, tuple(params))]

    def upsert_contact_evidence(
        self,
        record: dict[str, Any],
        *,
        now: str | None = None,
    ) -> str:
        """Store one advisory contact clue without overwriting manual rows."""
        company = str(record.get("company") or "").strip()
        key = normalize_company_key(company) or str(record.get("company_key") or "").strip()
        if not key:
            return ""
        name = str(record.get("contact_name") or "").strip()
        title = str(record.get("contact_title") or "").strip()
        email = str(record.get("email") or "").strip().lower()
        profile = str(record.get("linkedin_url") or "").strip()
        identity = hashlib.sha1(
            "||".join((
                key, name.lower(), title.lower(), email, profile.lower()
            )).encode("utf-8")
        ).hexdigest()
        seen_at = now or str(record.get("retrieved_at") or _iso())
        with self._lock:
            row = self._conn.execute(
                "SELECT first_seen FROM contact_evidence WHERE evidence_key = ?",
                (identity,),
            ).fetchone()
            if row is None:
                self._conn.execute(
                    """
                    INSERT INTO contact_evidence (
                        evidence_key, company_key, company_name, contact_name,
                        contact_title, persona, email, linkedin_url, evidence_text,
                        source_url, source, location, confidence, seen_count,
                        first_seen, last_seen
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1, ?, ?)
                    """,
                    (
                        identity, key, company, name, title,
                        str(record.get("persona") or "").strip(), email, profile,
                        str(record.get("evidence_text") or "").strip()[:800],
                        str(record.get("source_url") or "").strip(),
                        str(record.get("source") or "job_description").strip(),
                        str(record.get("location") or "").strip(),
                        float(record.get("confidence") or 0),
                        seen_at, seen_at,
                    ),
                )
            else:
                self._conn.execute(
                    """
                    UPDATE contact_evidence SET
                        confidence = MAX(confidence, ?),
                        seen_count = seen_count + 1,
                        last_seen = ?,
                        evidence_text = CASE WHEN ? <> '' THEN ? ELSE evidence_text END,
                        source_url = CASE WHEN source_url = '' THEN ? ELSE source_url END
                    WHERE evidence_key = ?
                    """,
                    (
                        float(record.get("confidence") or 0), seen_at,
                        str(record.get("evidence_text") or "").strip()[:800],
                        str(record.get("evidence_text") or "").strip()[:800],
                        str(record.get("source_url") or "").strip(),
                        identity,
                    ),
                )
            self._conn.commit()
        return identity

    def contact_evidence(
        self,
        company: str | None = None,
        *,
        limit: int = 1000,
    ) -> list[dict[str, Any]]:
        sql = "SELECT * FROM contact_evidence"
        params: list[Any] = []
        if company:
            sql += " WHERE company_key = ?"
            params.append(normalize_company_key(company))
        sql += " ORDER BY company_name COLLATE NOCASE, confidence DESC, last_seen DESC LIMIT ?"
        params.append(max(1, int(limit)))
        return [dict(row) for row in self._rows(sql, tuple(params))]

    def job_evidence_rows(self, limit: int = 2000) -> list[dict[str, Any]]:
        """Stored job rows with their full description JSON, newest first."""
        rows = self._rows(
            """
            SELECT fingerprint, site, board, company, title, location_raw,
                   country, city, job_url, apply_url, row_json, last_seen
            FROM jobs
            WHERE TRIM(company) <> ''
            ORDER BY last_seen DESC
            LIMIT ?
            """,
            (max(1, int(limit)),),
        )
        return [dict(row) for row in rows]

    def parsed_payload_rows(self, limit: int = 500) -> list[dict[str, Any]]:
        """Parsed ATS board payloads that can contain description text."""
        rows = self._rows(
            """
            SELECT pb.site, pb.board, pb.jobs_json, pb.parsed_at,
                   COALESCE(MAX(j.company), '') AS company
            FROM parsed_boards pb
            LEFT JOIN jobs j
              ON j.site = pb.site AND j.board = pb.board
            GROUP BY pb.site, pb.board
            ORDER BY pb.parsed_at DESC
            LIMIT ?
            """,
            (max(1, int(limit)),),
        )
        return [dict(row) for row in rows]

    def companies_needing_contacts(self, limit: int = 100) -> list[dict[str, Any]]:
        """Companies with openings/kept roles, ranked for contact research."""
        rows = self._rows(
            """
            SELECT c.*,
                   (
                       SELECT COUNT(*) FROM company_contacts cc
                       WHERE cc.company_key = c.company_key AND cc.status = 'active'
                   ) AS contact_count
            FROM companies c
            WHERE c.status NOT IN ('disabled', 'blacklisted')
            ORDER BY c.kept_count DESC, c.opening_count DESC, c.last_seen DESC
            LIMIT ?
            """,
            (max(1, int(limit)),),
        )
        return [dict(row) for row in rows]

    def cached_urls(self, limit: int = 500) -> list[str]:
        """Recent raw-cache URLs, used to discover boards from stored payloads."""
        rows = self._rows(
            "SELECT url FROM http_cache WHERE url <> '' "
            "ORDER BY fetched_at DESC LIMIT ?",
            (max(1, int(limit)),),
        )
        return [str(row["url"]) for row in rows]

    def stored_job_rows(self, limit: int = 2000) -> list[dict[str, Any]]:
        """Stored job sources for off-line discovery (no extra requests)."""
        rows = self._rows(
            "SELECT site, board, company, apply_url, job_url FROM jobs "
            "ORDER BY last_seen DESC LIMIT ?",
            (max(1, int(limit)),),
        )
        return [dict(row) for row in rows]

    # -- telemetry --------------------------------------------------------- #
    def record_source_stats(
        self,
        run_id: int,
        site: str,
        board: str = "",
        *,
        query: str = "",
        company_key: str = "",
        scraped: int = 0,
        kept: int = 0,
        unique_companies: int = 0,
        apply_links: int = 0,
        detail_failures: int = 0,
        requests: int = 0,
        duration: float = 0.0,
        error: str = "",
    ) -> None:
        """Accumulate per run / site / board / query yield and cost."""
        if not run_id:
            return
        self._execute(
            """
            INSERT INTO source_stats (
                run_id, site, board, query, company_key, scraped, kept,
                unique_companies, apply_links, detail_failures, requests,
                duration_seconds, error
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(run_id, site, board, query, company_key) DO UPDATE SET
                scraped = source_stats.scraped + excluded.scraped,
                kept = source_stats.kept + excluded.kept,
                unique_companies = MAX(source_stats.unique_companies, excluded.unique_companies),
                apply_links = source_stats.apply_links + excluded.apply_links,
                detail_failures = source_stats.detail_failures + excluded.detail_failures,
                requests = source_stats.requests + excluded.requests,
                duration_seconds = source_stats.duration_seconds + excluded.duration_seconds,
                error = CASE WHEN excluded.error <> '' THEN excluded.error
                             ELSE source_stats.error END
            """,
            (
                int(run_id),
                (site or "").strip().lower(),
                (board or "").strip(),
                (query or "").strip(),
                (company_key or "").strip(),
                max(0, int(scraped)),
                max(0, int(kept)),
                max(0, int(unique_companies)),
                max(0, int(apply_links)),
                max(0, int(detail_failures)),
                max(0, int(requests)),
                max(0.0, float(duration)),
                (error or "")[:500],
            ),
        )

    def source_stats_for_run(self, run_id: int) -> list[dict[str, Any]]:
        if not run_id:
            return []
        rows = self._rows(
            "SELECT run_id, site, board, query, company_key, scraped, kept, "
            "unique_companies, apply_links, detail_failures, requests, "
            "duration_seconds, error FROM source_stats "
            "WHERE run_id = ? ORDER BY site, board, query, company_key",
            (int(run_id),),
        )
        return [dict(row) for row in rows]

    # -- runs + job state ------------------------------------------------- #
    def begin_run(self, started_at: str, notes: str = "") -> int:
        cursor = self._execute(
            "INSERT INTO runs (started_at, status, notes) VALUES (?, 'running', ?)",
            (started_at, notes),
        )
        return int(cursor.lastrowid or 0)

    def finish_run(
        self,
        run_id: int,
        finished_at: str,
        *,
        status: str = "complete",
        jobs_seen: int = 0,
        jobs_new: int = 0,
        jobs_closed: int = 0,
        jobs_changed: int = 0,
        notes: str | None = None,
    ) -> None:
        if notes is None:
            self._execute(
                """
                UPDATE runs SET
                    finished_at = ?, status = ?, jobs_seen = ?, jobs_new = ?,
                    jobs_closed = ?, jobs_changed = ?
                WHERE run_id = ?
                """,
                (
                    finished_at,
                    status,
                    jobs_seen,
                    jobs_new,
                    jobs_closed,
                    jobs_changed,
                    run_id,
                ),
            )
            return
        self._execute(
            """
            UPDATE runs SET
                finished_at = ?, status = ?, jobs_seen = ?, jobs_new = ?,
                jobs_closed = ?, jobs_changed = ?, notes = ?
            WHERE run_id = ?
            """,
            (
                finished_at,
                status,
                jobs_seen,
                jobs_new,
                jobs_closed,
                jobs_changed,
                notes,
                run_id,
            ),
        )

    def recent_runs(self, limit: int = 10) -> list[dict[str, Any]]:
        rows = self._rows(
            "SELECT * FROM runs ORDER BY run_id DESC LIMIT ?", (max(1, limit),)
        )
        return [dict(row) for row in rows]

    def job_count(self, open_only: bool = False) -> int:
        rows = self._rows(
            "SELECT COUNT(*) AS n FROM jobs WHERE ? = 0 OR closed_at IS NULL",
            (1 if open_only else 0,),
        )
        return int(rows[0]["n"]) if rows else 0

    def content_owners(self, keys: Iterable[str]) -> dict[str, str]:
        """Map each content key to the fingerprint that first owned it."""
        wanted = sorted({str(key) for key in keys if key})
        owners: dict[str, str] = {}
        if not wanted:
            return owners
        with self._lock:
            # Stay under SQLite's bound-parameter limit on older builds.
            for start in range(0, len(wanted), 500):
                chunk = wanted[start:start + 500]
                placeholders = ",".join("?" for _ in chunk)
                rows = self._conn.execute(
                    "SELECT content_key, first_fingerprint FROM job_content "
                    f"WHERE content_key IN ({placeholders})",
                    chunk,
                ).fetchall()
                for row in rows:
                    owners[str(row["content_key"])] = str(
                        row["first_fingerprint"]
                    )
        return owners

    def record_content(
        self, entries: Iterable[dict[str, Any]], seen_at: str | None = None
    ) -> int:
        """Remember the first posting that owned each company+title pair.

        Entries that reuse a key owned by a different fingerprint are recorded
        as relists (``repost_count`` grows) but never take ownership, so a
        foundation cannot reset the clock by relisting under a new job id.
        Returns the number of relists seen.
        """
        seen_at = seen_at or _iso()
        relists = 0
        with self._lock:
            for entry in entries:
                key = str(entry.get("content_key") or "")
                if not key:
                    key = content_key(
                        str(entry.get("company") or ""),
                        str(entry.get("title") or ""),
                    )
                fingerprint = str(entry.get("fingerprint") or "")
                if not key or not fingerprint:
                    continue
                row = self._conn.execute(
                    "SELECT first_fingerprint FROM job_content "
                    "WHERE content_key = ?",
                    (key,),
                ).fetchone()
                if row is None:
                    self._conn.execute(
                        """
                        INSERT INTO job_content (
                            content_key, first_fingerprint, company, title,
                            first_seen, last_seen, repost_count
                        ) VALUES (?, ?, ?, ?, ?, ?, 0)
                        """,
                        (
                            key,
                            fingerprint,
                            str(entry.get("company") or ""),
                            str(entry.get("title") or ""),
                            seen_at,
                            seen_at,
                        ),
                    )
                elif str(row["first_fingerprint"]) != fingerprint:
                    relists += 1
                    self._conn.execute(
                        "UPDATE job_content SET last_seen = ?, "
                        "repost_count = repost_count + 1 "
                        "WHERE content_key = ?",
                        (seen_at, key),
                    )
                else:
                    self._conn.execute(
                        "UPDATE job_content SET last_seen = ? "
                        "WHERE content_key = ?",
                        (seen_at, key),
                    )
            self._conn.commit()
        return relists

    def sync_jobs(
        self,
        entries: Iterable[dict[str, Any]],
        scope: Iterable[tuple[str, str]] = (),
        seen_at: str | None = None,
    ) -> JobSyncResult:
        """Persist this run's jobs and diff them against the stored state.

        ``entries`` are dicts with at least ``fingerprint`` and ``site`` (see
        ``Job.state_entry``).  ``scope`` lists the ``(site, board)`` pairs that
        were fetched successfully this run: only those boards may have missing
        jobs closed, so a backed-off or failed board never loses its history.

        Everything is committed in one transaction, which makes the update
        cheap and leaves the store consistent if the process dies mid-run.
        """
        batch = [entry for entry in entries if entry.get("fingerprint")]
        scope_list = [
            ((site or "").strip().lower(), (board or site or "").strip())
            for site, board in scope
            if site
        ]
        if not batch and not scope_list:
            return JobSyncResult()

        seen_at = seen_at or _iso()
        result = JobSyncResult()
        with self._lock:
            try:
                for entry in batch:
                    result.seen += 1
                    fingerprint = str(entry["fingerprint"])
                    site = (entry.get("site") or "").strip().lower()
                    board = (entry.get("board") or site).strip()
                    content_hash = str(entry.get("content_hash") or "")
                    row = self._conn.execute(
                        "SELECT content_hash, closed_at FROM jobs "
                        "WHERE fingerprint = ?",
                        (fingerprint,),
                    ).fetchone()
                    values = (
                        site,
                        board,
                        str(entry.get("job_id") or ""),
                        str(entry.get("company") or ""),
                        str(entry.get("title") or ""),
                        str(entry.get("location_raw") or ""),
                        str(entry.get("country") or ""),
                        str(entry.get("city") or ""),
                        str(entry.get("apply_url") or ""),
                        str(entry.get("job_url") or ""),
                        content_hash,
                    )
                    row_json = str(entry.get("row_json") or "{}")
                    if row is None:
                        self._conn.execute(
                            """
                            INSERT INTO jobs (
                                fingerprint, site, board, job_id, company, title,
                                location_raw, country, city, apply_url, job_url,
                                content_hash, first_seen, last_seen, last_changed,
                                closed_at, row_json
                            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, ?)
                            """,
                            (
                                fingerprint,
                                *values,
                                seen_at,
                                seen_at,
                                seen_at,
                                row_json,
                            ),
                        )
                        result.new.append(fingerprint)
                        continue

                    changed = (row["content_hash"] or "") != content_hash
                    reopened = row["closed_at"] is not None
                    self._conn.execute(
                        """
                        UPDATE jobs SET
                            site = ?, board = ?, job_id = ?, company = ?,
                            title = ?, location_raw = ?, country = ?, city = ?,
                            apply_url = ?, job_url = ?, content_hash = ?,
                            row_json = ?, last_seen = ?,
                            last_changed = CASE WHEN ? = 1 THEN ? ELSE last_changed END,
                            closed_at = NULL
                        WHERE fingerprint = ?
                        """,
                        (
                            *values,
                            row_json,
                            seen_at,
                            1 if changed else 0,
                            seen_at,
                            fingerprint,
                        ),
                    )
                    if changed:
                        result.changed.append(fingerprint)
                    if reopened:
                        result.reopened.append(fingerprint)

                for site, board in scope_list:
                    missing = self._conn.execute(
                        """
                        SELECT fingerprint FROM jobs
                        WHERE site = ? AND board = ? AND closed_at IS NULL
                          AND last_seen <> ?
                        """,
                        (site, board, seen_at),
                    ).fetchall()
                    if not missing:
                        continue
                    result.closed.extend(str(row["fingerprint"]) for row in missing)
                    self._conn.execute(
                        """
                        UPDATE jobs SET closed_at = ?
                        WHERE site = ? AND board = ? AND closed_at IS NULL
                          AND last_seen <> ?
                        """,
                        (seen_at, site, board, seen_at),
                    )
                self._conn.commit()
            except Exception:
                self._conn.rollback()
                raise
        return result

    # -- parsed board reuse ----------------------------------------------- #
    def get_parsed_board(
        self, site: str, board: str, body_hash: str
    ) -> list[dict[str, Any]] | None:
        """The stored Job payload for a board, but only for this exact body."""
        rows = self._rows(
            "SELECT body_hash, jobs_json FROM parsed_boards "
            "WHERE site = ? AND board = ?",
            ((site or "").strip().lower(), board or ""),
        )
        if not rows or rows[0]["body_hash"] != body_hash:
            return None
        try:
            data = json.loads(rows[0]["jobs_json"])
        except (TypeError, ValueError):
            return None
        return data if isinstance(data, list) else None

    def put_parsed_board(
        self, site: str, board: str, body_hash: str, jobs: list[dict[str, Any]]
    ) -> None:
        self._execute(
            """
            INSERT INTO parsed_boards (site, board, body_hash, jobs_json, parsed_at)
            VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(site, board) DO UPDATE SET
                body_hash = excluded.body_hash,
                jobs_json = excluded.jobs_json,
                parsed_at = excluded.parsed_at
            """,
            (
                (site or "").strip().lower(),
                board or "",
                body_hash,
                json.dumps(jobs, ensure_ascii=False),
                _iso(),
            ),
        )

    # -- HTTP response cache ---------------------------------------------- #
    def note_hit(self) -> None:
        with self._lock:
            self.hits += 1

    def note_miss(self) -> None:
        with self._lock:
            self.misses += 1

    def get(self, method: str, url: str, payload: Any = None) -> str | None:
        if not self.enabled:
            return None
        rows = self._rows(
            "SELECT body, expires_at FROM http_cache WHERE url_hash = ?",
            (cache_key(method, url, payload),),
        )
        if not rows:
            self.note_miss()
            return None
        expires = _parse(rows[0]["expires_at"])
        if not expires or expires <= _now():
            self.note_miss()
            return None
        self.note_hit()
        return rows[0]["body"]

    def get_meta(self, method: str, url: str, payload: Any = None) -> dict[str, Any] | None:
        """Return the cached row including conditional-request metadata."""
        if not self.enabled:
            return None
        rows = self._rows(
            """
            SELECT body, etag, last_modified, fetched_at, expires_at, status
            FROM http_cache WHERE url_hash = ?
            """,
            (cache_key(method, url, payload),),
        )
        if not rows:
            return None
        row = rows[0]
        expires = _parse(row["expires_at"])
        return {
            "body": row["body"],
            "etag": row["etag"],
            "last_modified": row["last_modified"],
            "fetched_at": row["fetched_at"],
            "expires_at": row["expires_at"],
            "status": row["status"],
            "fresh": bool(expires and expires > _now()),
        }

    def put(
        self,
        method: str,
        url: str,
        payload: Any,
        body: str,
        etag: str | None = None,
        last_modified: str | None = None,
        status: int | None = None,
    ) -> None:
        if not self.enabled:
            return
        now = _now()
        payload_hash = (
            hashlib.sha1(
                json.dumps(payload, sort_keys=True).encode("utf-8")
            ).hexdigest()
            if payload is not None
            else None
        )
        self._execute(
            """
            INSERT INTO http_cache (
                url_hash, method, url, payload_hash, status, etag,
                last_modified, fetched_at, expires_at, body, body_hash
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(url_hash) DO UPDATE SET
                status = excluded.status,
                etag = excluded.etag,
                last_modified = excluded.last_modified,
                fetched_at = excluded.fetched_at,
                expires_at = excluded.expires_at,
                body = excluded.body,
                body_hash = excluded.body_hash
            """,
            (
                cache_key(method, url, payload),
                method,
                url,
                payload_hash,
                status,
                etag,
                last_modified,
                _iso(now),
                _iso(now + timedelta(hours=self.hours)),
                body,
                hashlib.sha1(body.encode("utf-8")).hexdigest(),
            ),
        )
        with self._lock:
            self.stores += 1

    def touch(self, method: str, url: str, payload: Any = None) -> None:
        """Refresh the TTL after a 304 Not Modified."""
        now = _now()
        self._execute(
            "UPDATE http_cache SET fetched_at = ?, expires_at = ? WHERE url_hash = ?",
            (_iso(now), _iso(now + timedelta(hours=self.hours)), cache_key(method, url, payload)),
        )

    def prune(self, keep_days: int = 7) -> int:
        cutoff = _iso(_now() - timedelta(days=keep_days))
        cursor = self._execute(
            "DELETE FROM http_cache WHERE expires_at < ?", (cutoff,)
        )
        return int(cursor.rowcount or 0)

    # -- one-time migration from the file cache --------------------------- #
    def migrate_from_files(
        self,
        boards_csv: Path | None = None,
        raw_cache_dir: Path | None = None,
        hours: int | None = None,
    ) -> None:
        """Import the old JSON/CSV state once, then never again."""
        if boards_csv and self._meta("migrated_boards_csv") is None:
            self._import_boards_csv(Path(boards_csv))
            self._set_meta("migrated_boards_csv", _iso())
        if raw_cache_dir and self._meta("migrated_raw_cache") is None:
            self._import_raw_cache(Path(raw_cache_dir), hours or self.hours)
            self._set_meta("migrated_raw_cache", _iso())

    def _import_boards_csv(self, path: Path) -> None:
        if not path.is_file():
            return
        import csv

        now = _iso()
        rows: list[tuple[str, str, str, str, str]] = []
        try:
            with path.open("r", encoding="utf-8-sig", newline="") as handle:
                for row in csv.DictReader(handle):
                    site = (row.get("site") or "").strip().lower()
                    board = (row.get("board") or "").strip()
                    if site and board:
                        rows.append((site, board, "legacy_csv", now, now))
        except (OSError, csv.Error):
            return
        if not rows:
            return
        # One transaction for the whole file: committing per row made the
        # one-time migration needlessly slow.
        with self._lock:
            self._conn.executemany(
                """
                INSERT INTO boards (
                    site, board, source, first_seen, last_seen, enabled
                ) VALUES (?, ?, ?, ?, ?, 1)
                ON CONFLICT(site, board) DO UPDATE SET
                    last_seen = excluded.last_seen
                """,
                rows,
            )
            self._conn.commit()

    def _import_raw_cache(self, directory: Path, hours: int) -> None:
        if not directory.is_dir():
            return
        rows: list[tuple[Any, ...]] = []
        for path in directory.glob("*.json"):
            try:
                entry = json.loads(path.read_text(encoding="utf-8"))
                method = str(entry.get("method") or "GET")
                url = str(entry.get("url") or "")
                body = entry.get("body")
                fetched = _parse(entry.get("fetched_at")) or _now()
                if not url or not isinstance(body, str):
                    continue
                payload = entry.get("payload")
                rows.append(
                    (
                        cache_key(method, url, payload),
                        method,
                        url,
                        None,
                        _iso(fetched),
                        _iso(fetched + timedelta(hours=hours)),
                        body,
                        hashlib.sha1(body.encode("utf-8")).hexdigest(),
                    )
                )
            except (OSError, ValueError, TypeError):
                continue
        if not rows:
            return
        with self._lock:
            self._conn.executemany(
                """
                INSERT OR IGNORE INTO http_cache (
                    url_hash, method, url, payload_hash, status, etag,
                    last_modified, fetched_at, expires_at, body, body_hash
                ) VALUES (?, ?, ?, ?, NULL, NULL, NULL, ?, ?, ?, ?)
                """,
                rows,
            )
            self._conn.commit()

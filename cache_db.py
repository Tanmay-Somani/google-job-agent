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

    A board occasionally omits the id (Google Jobs synthesises one), so the
    apply/job URL and finally title+company are used as fallbacks.  The raw
    ``site + id`` pair is hashed to keep the table compact and index friendly.
    """
    site = (site or "").strip().lower()
    ident = (job_id or "").strip()
    if not ident:
        ident = (apply_url or job_url or "").strip().lower()
    if not ident:
        ident = (
            f"{(title or '').strip().lower()}|{(company or '').strip().lower()}"
        )
    return hashlib.sha1(f"{site}\n{ident}".encode("utf-8")).hexdigest()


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
                """
            )
            self._conn.commit()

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
        self._execute(
            """
            INSERT INTO boards (site, board, source, first_seen, last_seen, enabled)
            VALUES (?, ?, ?, ?, ?, 1)
            ON CONFLICT(site, board) DO UPDATE SET
                last_seen = excluded.last_seen,
                enabled = CASE WHEN ? = 1 THEN 1 ELSE boards.enabled END
            """,
            (site, board, source, now, now, 1 if reenable else 0),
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

    def boards_for(self, site: str, include_disabled: bool = False) -> list[str]:
        rows = self._rows(
            """
            SELECT board FROM boards
            WHERE site = ? AND (enabled = 1 OR ? = 1)
            ORDER BY yield_7d DESC, fail_count ASC, board COLLATE NOCASE
            """,
            (site, 1 if include_disabled else 0),
        )
        return [row["board"] for row in rows]

    def board_meta(self, site: str) -> dict[str, dict[str, Any]]:
        rows = self._rows(
            """
            SELECT board, yield_7d, ok_count, fail_count, next_fetch_at, enabled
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

    def record_board_result(
        self,
        site: str,
        board: str,
        ok: bool,
        jobs: int = 0,
        error: str = "",
    ) -> None:
        """Update health and yield after a board fetch.

        A success resets the failure counter and decays the yield towards the
        latest job count.  A failure pushes the next attempt out exponentially;
        repeated 404s and too many failures disable the board.
        """
        rows = self._rows(
            "SELECT ok_count, fail_count, yield_7d FROM boards "
            "WHERE site = ? AND board = ?",
            (site, board),
        )
        now = _now()
        if not rows:
            self.upsert_board(site, board, source="runtime")
            rows = self._rows(
                "SELECT ok_count, fail_count, yield_7d FROM boards "
                "WHERE site = ? AND board = ?",
                (site, board),
            )
        old = rows[0] if rows else {"ok_count": 0, "fail_count": 0, "yield_7d": 0}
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
                    next_fetch_at = NULL, enabled = 1
                WHERE site = ? AND board = ?
                """,
                (_iso(now), _iso(now), old_ok + 1, updated_yield, site, board),
            )
            return

        failures = int(old["fail_count"] or 0) + 1
        not_found = "404" in (error or "")
        disabled = not_found or failures >= DISABLE_AFTER_FAILURES
        step = min(failures, len(BACKOFF_HOURS)) - 1
        delay = timedelta(hours=BACKOFF_HOURS[step])
        self._execute(
            """
            UPDATE boards SET
                last_seen = ?, last_error = ?, fail_count = ?,
                next_fetch_at = ?, enabled = ?
            WHERE site = ? AND board = ?
            """,
            (
                _iso(now),
                (error or "")[:500],
                failures,
                None if disabled else _iso(now + delay),
                0 if disabled else 1,
                site,
                board,
            ),
        )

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

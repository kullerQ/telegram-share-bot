"""Bounded, optional monitoring. Only sanitized application events cross this boundary."""

from __future__ import annotations

import asyncio
import logging
import shutil
import sqlite3
import threading
import time
from collections import OrderedDict, deque
from contextlib import closing
from dataclasses import astuple, dataclass
from pathlib import Path
from typing import Any

from telegram_share_bot.diagnostics import report
from telegram_share_bot.log_archive import positive

log = logging.getLogger(__name__)
DAY = 86400
ERRORS = ("failed", "cache_send_failed")
TERMINAL = {*ERRORS, "complete", "cancelled", "denied", "stopped"}
try:
    VERSION = (Path(__file__).resolve().parents[1] / "VERSION").read_text().strip()
except OSError:
    VERSION = "unknown"


@dataclass(frozen=True, slots=True)
class Event:
    op: str
    at: float
    provider: str
    route: str
    fmt: str
    source: str
    stage: str
    elapsed: float
    cache: str
    failure: str
    result: str
    timeline: str
    version: str = VERSION
    diagnostics: str = ""


class History:
    def __init__(self, path: Path) -> None:
        self.path = path
        self.days = positive("MONITORING_DAYS", 30)
        self.diagnostics = min(self.days, positive("LOG_DIAGNOSTICS_RETENTION_DAYS", 7))
        self.rows = positive("MONITORING_MAX_REQUESTS", 20000)
        self.started = time.time()
        self.outcomes: deque[Event] | None = None
        self.pending: deque[Event] = deque(maxlen=256)
        self.recent: OrderedDict[str, Event] = OrderedDict()
        self.lock = threading.Lock()
        self.stop = asyncio.Event()
        self.task: asyncio.Task[None] | None = None
        self.available = False
        self.dropped = 0
        self.last_cleanup = 0.0

    def _expire(self) -> None:
        while self.recent and (
            len(self.recent) > 100 or next(iter(self.recent.values())).at < time.time() - 1800
        ):
            self.recent.popitem(last=False)

    def record(self, event: Event, terminal: bool) -> None:
        # Worker-thread progress callbacks must never wait for disk I/O.
        with self.lock:
            self.recent[event.op] = event
            self.recent.move_to_end(event.op)
            self._expire()
            if terminal:
                if len(self.pending) == self.pending.maxlen:
                    self.dropped += 1
                self.pending.append(event)
                if self.outcomes is not None:
                    self.outcomes.append(event)

    def take_outcomes(self) -> list[Event]:
        with self.lock:
            if not self.outcomes:
                return []
            batch = list(self.outcomes)
            self.outcomes.clear()
            return batch

    def activity(self) -> list[Event]:
        with self.lock:
            self._expire()
            return list(reversed(self.recent.values()))

    def flush(self) -> None:
        now = time.time()
        with self.lock:
            self._expire()
            if not self.pending and now - self.last_cleanup < 3600:
                return
            batch = list(self.pending)
            self.pending.clear()
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with closing(sqlite3.connect(self.path, timeout=1)) as db, db:
                db.execute("PRAGMA secure_delete=ON")
                db.execute("PRAGMA foreign_keys=ON")
                db.execute("""CREATE TABLE IF NOT EXISTS requests(
                    op TEXT PRIMARY KEY, at REAL, provider TEXT, route TEXT, fmt TEXT,
                    source TEXT, stage TEXT, elapsed REAL, cache TEXT, failure TEXT,
                    result TEXT, timeline TEXT, version TEXT)""")
                db.execute("CREATE INDEX IF NOT EXISTS by_time ON requests(at DESC)")
                db.execute("""CREATE TABLE IF NOT EXISTS diagnostics(
                    op TEXT PRIMARY KEY REFERENCES requests(op) ON DELETE CASCADE,
                    details TEXT NOT NULL)""")
                db.executemany(
                    "INSERT OR REPLACE INTO requests VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    [astuple(e)[:-1] for e in batch],
                )
                if batch:
                    try:
                        disk = (
                            f"Free disk: {shutil.disk_usage(self.path.parent).free // 1024**2} MiB"
                        )
                    except OSError:
                        disk = "Free disk: unknown"
                    db.executemany(
                        "INSERT OR REPLACE INTO diagnostics VALUES(?,?)",
                        [(e.op, e.diagnostics + "\n" + disk) for e in batch if e.diagnostics],
                    )
                db.execute(
                    """DELETE FROM diagnostics WHERE op IN
                    (SELECT op FROM requests WHERE at < ?)""",
                    (now - self.diagnostics * DAY,),
                )
                db.execute("DELETE FROM requests WHERE at < ?", (now - self.days * DAY,))
                db.execute(
                    """DELETE FROM requests WHERE op IN
                    (SELECT op FROM requests ORDER BY at DESC LIMIT -1 OFFSET ?)""",
                    (self.rows,),
                )
                db.execute(
                    "UPDATE requests SET timeline='' WHERE at < ? AND timeline!=''",
                    (now - self.diagnostics * DAY,),
                )
            self.available = True
            self.last_cleanup = now
        except (OSError, sqlite3.Error):
            if self.available or not self.last_cleanup:
                log.warning("Monitoring storage unavailable, continuing media delivery")
            self.available = False
            self.last_cleanup = now - 3590
            self.dropped += len(batch)

    async def run(self) -> None:
        while not self.stop.is_set():
            await asyncio.to_thread(self.flush)
            try:
                await asyncio.wait_for(self.stop.wait(), timeout=1)
            except TimeoutError:
                pass
        await asyncio.to_thread(self.flush)

    def _read(self, sql: str, params: tuple[object, ...]) -> list[tuple[Any, ...]]:
        if not self.available:
            return []
        try:
            with closing(
                sqlite3.connect(self.path.resolve().as_uri() + "?mode=ro", uri=True, timeout=1)
            ) as db:
                return db.execute(sql, params).fetchall()
        except (OSError, sqlite3.Error):
            log.warning("Monitoring query unavailable")
            return []

    def diagnostic_report(self, op: str) -> str | None:
        rows = self._read(
            """SELECT r.*,d.details FROM requests r
            JOIN diagnostics d ON r.op=d.op WHERE r.op=? AND r.at>=?""",
            (op, time.time() - self.diagnostics * DAY),
        )
        if not rows:
            return None
        return report(Event(*rows[0][:-1]), rows[0][-1])

    def search(
        self,
        *,
        since: float = 0,
        until: float = 1e12,
        issues: bool = False,
        provider: str = "",
        op: str = "",
        offset: int = 0,
        limit: int = 6,
    ) -> list[Event]:
        rows = self._read(
            """SELECT * FROM requests WHERE at>=? AND at<?
            AND (?=0 OR stage IN ('failed','cache_send_failed'))
            AND (?='' OR provider=?) AND (?='' OR op=?)
            ORDER BY at DESC LIMIT ? OFFSET ?""",
            (since, until, issues, provider, provider, op, op, min(100, max(1, limit)), offset),
        )
        return [Event(*row) for row in rows]

    def stats(self, since: float, until: float = 1e12) -> list[tuple[Any, ...]]:
        return self._read(
            """SELECT provider,count(*),sum(stage='complete'),
            sum(stage IN ('failed','cache_send_failed')),sum(stage='cancelled'),
            sum(cache='hit'),avg(elapsed) FROM requests WHERE at>=? AND at<?
            GROUP BY provider ORDER BY count(*) DESC""",
            (since, until),
        )

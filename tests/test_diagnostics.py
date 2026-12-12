import asyncio
import sqlite3
import tempfile
import time
import unittest
from pathlib import Path

import httpx
from telegram.error import BadRequest

from telegram_share_bot.diagnostics import (
    Diagnostics,
    exception_details,
    record,
    selection,
    worker_scope,
)
from telegram_share_bot.monitoring import DAY, Event, History


class DiagnosticTests(unittest.IsolatedAsyncioTestCase):
    def test_external_failures_use_fixed_categories_only(self):
        request = httpx.Request("GET", "https://example.com/private?sig=secret")
        exc = httpx.HTTPStatusError("secret", request=request, response=httpx.Response(403))
        self.assertIn("HTTP status: 403", exception_details(exc))
        self.assertNotIn("secret", exception_details(exc))
        details = exception_details(BadRequest("File is too big: secret"))
        self.assertIn("Telegram: file is too big", details)
        self.assertNotIn("secret", details)

    async def test_workers_are_isolated_and_selectors_restricted(self):
        def work(id):
            data = Diagnostics()
            with worker_scope(data):
                selection("format", id)
                selection("format", "https://example.com/private?sig=secret")
            record("outside")
            return data.finish(False)

        a, b = await asyncio.gather(
            asyncio.to_thread(work, "137+140"), asyncio.to_thread(work, "251")
        )
        self.assertIn("137+140", a)
        self.assertNotIn("137+140", b)
        self.assertIn("251", b)
        self.assertNotIn("secret", a + b)
        self.assertNotIn("outside", a + b)

    async def test_reports_expire_independently_and_cascade(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "monitor.db"
            h = History(path)
            for op, age in [("today", 0), ("week", 8)]:
                h.record(
                    Event(
                        op,
                        time.time() - DAY * age,
                        "x",
                        "inline",
                        "post",
                        "",
                        "complete",
                        1,
                        "hit",
                        "none",
                        "",
                        "timeline",
                        diagnostics="snapshot",
                    ),
                    True,
                )
            h.flush()
            restored = History(path)
            restored.flush()
            self.assertEqual(len(restored.search()), 2)
            self.assertIsNone(restored.diagnostic_report("week"))
            self.assertIn("snapshot", restored.diagnostic_report("today"))
            restored.rows = 1
            restored.record(
                Event(
                    "new",
                    time.time(),
                    "x",
                    "inline",
                    "post",
                    "",
                    "complete",
                    1,
                    "hit",
                    "none",
                    "",
                    "timeline",
                ),
                True,
            )
            restored.flush()
            with sqlite3.connect(path) as db:
                self.assertEqual(db.execute("SELECT COUNT(*) FROM diagnostics").fetchone()[0], 0)
            db.close()

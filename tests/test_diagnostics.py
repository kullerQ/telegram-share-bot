import asyncio
import sqlite3
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

import httpx
from telegram.error import BadRequest
from yt_dlp.utils import DownloadError as YError
from yt_dlp.utils import ExtractorError

from telegram_share_bot.diagnostics import (
    Diagnostics,
    exception_details,
    record,
    selection,
    worker_scope,
)
from telegram_share_bot.handlers.trace import _SendTrace
from telegram_share_bot.media.models import DownloadedMedia, DownloadError, MediaFormat, MediaKind
from telegram_share_bot.media.transfer import _download_sync
from telegram_share_bot.monitoring import DAY, Event, History


class DiagnosticTests(unittest.IsolatedAsyncioTestCase):
    def test_x_source_preserves_only_public_attachment(self):
        for suffix in ("video/2", "photo/1"):
            trace = _SendTrace("op", "inline", MediaFormat.VIDEO, None, "twitter")
            url = f"https://twitter.com/demo/status/123/{suffix}"
            trace.event("start", source_url=url + "?s=20")
            self.assertEqual(trace.source, f"https://x.com/demo/status/123/{suffix}")
            trace.event("start", source_url=url + "?sig=secret")
            self.assertEqual(trace.source, "<redacted-url>")

    def test_extraction_facts_on_recovery_and_failure(self):
        def missing(*args):
            raise YError("private") from ExtractorError("Video #1 is unavailable", expected=True)

        for failed in (False, True):
            data = Diagnostics()
            with (
                tempfile.TemporaryDirectory() as tmp,
                worker_scope(data),
                patch("telegram_share_bot.media.transfer.is_safe_media_url", return_value=True),
                patch(
                    "telegram_share_bot.media.transfer._extract_info_cached", side_effect=missing
                ),
                patch("telegram_share_bot.media.transfer.download_x_media") as fallback,
            ):
                if failed:
                    fallback.side_effect = DownloadError("private")
                else:
                    fallback.return_value = DownloadedMedia(
                        Path(tmp) / "media", "private", MediaKind.VIDEO, 5
                    )
                try:
                    _download_sync("https://x.com/demo/status/123/video/1", Path(tmp), 1000000, 30)
                except DownloadError:
                    self.assertTrue(failed)
                    report = data.finish(True)
                else:
                    self.assertFalse(failed)
                    report = data.finish(False)
                self.assertIn("yt-dlp: video #1 unavailable", report)
                self.assertIn(
                    "FxEmbed fallback: failed" if failed else "FxEmbed fallback: recovered video",
                    report,
                )
                self.assertNotIn("private", report)
        self.assertNotIn(
            "secret",
            exception_details(ExtractorError("Video #1 is unavailable secret", expected=True)),
        )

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

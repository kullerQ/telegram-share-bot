import tempfile
import time
import unittest
from pathlib import Path

from telegram_share_bot.handlers.trace import _SendTrace
from telegram_share_bot.media.models import MediaFormat
from telegram_share_bot.monitoring import DAY, Event, History


class HistoryTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.h = History(Path(tmp.name) / "monitor.db")

    def test_trace_search_stats_and_redaction(self):
        trace = _SendTrace("abc", "inline", MediaFormat.VIDEO, None, "youtube", history=self.h)
        trace.event("start", source_url="https://youtu.be/dQw4w9WgXcQ?sig=secret")
        trace.event("download")
        trace.event("failed", failure="source")
        trace.event("cancelled")
        self.h.flush()
        result = self.h.search(issues=True, provider="youtube")
        self.assertEqual(len(result), 1)
        self.assertNotIn("secret", repr(result))
        self.assertIn("download", result[0].timeline)
        self.assertEqual(self.h.stats(0)[0][1:4], (1, 0, 1))
        self.assertFalse(self.h.search(provider="x"))

    def test_expiry_and_limits(self):
        self.h.rows = 2
        for n in range(120):
            self.h.record(
                Event(
                    str(n),
                    time.time() - n * 8 * DAY,
                    "x",
                    "direct",
                    "post",
                    "",
                    "complete",
                    1,
                    "hit",
                    "none",
                    "",
                    "stage",
                ),
                True,
            )
        self.h.flush()
        rows = self.h.search()
        self.assertEqual([r.op for r in rows], ["0", "1"])
        self.assertEqual(rows[1].timeline, "")
        self.assertLessEqual(len(self.h.activity()), 100)

    def test_storage_failure_is_optional(self):
        self.h.path.mkdir()
        with self.assertLogs("telegram_share_bot.monitoring", level="WARNING"):
            self.h.flush()
        self.assertFalse(self.h.available)
        self.assertEqual(self.h.search(), [])

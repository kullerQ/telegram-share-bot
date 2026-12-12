import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import AsyncMock

from telegram.error import NetworkError

from telegram_share_bot.admin import Panel
from telegram_share_bot.alerts import Alerts, Incidents, PollHealth
from telegram_share_bot.monitoring import Event, History


def outcome(stage="failed", at=0):
    return Event(
        "id", at, "youtube", "inline", "video", "sensitive", stage, 1, "miss", "timeout", "", ""
    )


class AlertTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.h = History(Path(tmp.name) / "history.db")
        self.alerts = Alerts(Panel(frozenset({42}), self.h), PollHealth())

    def test_group_and_recover(self):
        incidents = Incidents(2)
        self.assertIsNone(incidents.request(outcome()))
        self.assertIsNone(incidents.request(outcome(at=601)))
        self.assertIn("failures", incidents.request(outcome(at=602)))
        self.assertIsNone(incidents.request(outcome(at=603)))
        for _ in range(2):
            self.assertIsNone(incidents.request(outcome("complete")))
        self.assertIn("recovered", incidents.request(outcome("complete")))

    async def test_owner_only_no_source_and_retries(self):
        bot = AsyncMock()
        self.alerts.incidents = Incidents(2)
        for _ in range(3):
            self.h.record(outcome(at=time.time()), True)
        await self.alerts.check()
        bot.send_message.side_effect = NetworkError("private")
        await self.alerts.deliver(bot)
        await self.alerts.deliver(bot)
        bot.send_message.assert_awaited_once()
        kwargs = bot.send_message.await_args.kwargs
        self.assertEqual(kwargs["chat_id"], 42)
        self.assertNotIn("sensitive", kwargs["text"])
        self.assertTrue(kwargs["protect_content"])
        self.assertIn("<pre>", kwargs["text"])
        self.assertIn("failures", kwargs["reply_markup"].inline_keyboard[0][0].copy_text.text)
        self.assertEqual(len(self.alerts.outbox[42]), 1)

    async def test_poll_recovery_and_clean_shutdown(self):
        self.alerts.start_marker()
        self.alerts.poll.last -= 70
        await self.alerts.check()
        await self.alerts.check()
        self.alerts.poll.last = time.monotonic()
        await self.alerts.check()
        self.assertEqual(len([s for s in self.alerts.outbox[42] if "poll" in s]), 2)
        await self.alerts.close()
        self.assertFalse(self.alerts.marker.exists())

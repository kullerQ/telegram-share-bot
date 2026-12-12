import logging
import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

from telegram import Message

from telegram_share_bot.admin import Panel, Session, formatted, owners
from telegram_share_bot.monitoring import Event, History


class AdminTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.h = History(Path(tmp.name) / "history.db")
        self.panel = Panel(frozenset({42}), self.h)
        self.update = MagicMock()
        self.update.effective_user.id = 42
        self.update.effective_user.is_bot = False
        self.update.effective_chat.type = "private"
        self.update.effective_chat.id = 42
        self.bot = AsyncMock()
        self.bot.send_message.return_value.message_id = 99
        self.context = MagicMock(bot=self.bot)
        self.q = self.update.callback_query
        self.q.answer = AsyncMock()
        self.q.message.message_id = 99

    def test_system_events_omit_raw_messages_and_arguments(self):
        record = logging.LogRecord(
            "example", logging.ERROR, "worker.py", 18, "private caption %s", ("secret",), None
        )
        self.panel.events.handle(record)
        text, _ = self.panel.page(Session(), "warnings:0")
        self.assertIn("worker:18", text)
        self.assertNotIn("private", text)
        self.assertNotIn("secret", text)

    def test_explicit_admin_ids_only(self):
        for value in ("", "42,invalid", "-1", "0", "42,"):
            with patch.dict(os.environ, ADMIN_USER_IDS=value, ALLOWED_USER_IDS="42"):
                self.assertFalse(owners())
        with patch.dict(os.environ, ADMIN_USER_IDS="42, 43"):
            self.assertEqual(owners(), {42, 43})

    async def test_private_owner_only(self):
        for chat, user in [("group", 42), ("private", 43)]:
            self.update.effective_chat.type = chat
            self.update.effective_user.id = user
            self.update.effective_chat.id = user
            await self.panel.open(self.update, self.context)
        self.bot.send_message.assert_not_called()

    async def test_button_requires_current_owner_message_and_session(self):
        await self.panel.open(self.update, self.context)
        self.assertTrue(self.bot.send_message.await_args.kwargs["protect_content"])
        s = self.panel.sessions[42]
        self.q.data = f"adm:{s.token}:stats"
        self.q.message.message_id = 98
        await self.panel.callback(self.update, self.context)
        self.q.message.message_id = 99
        self.update.effective_user.id = 43
        await self.panel.callback(self.update, self.context)
        self.bot.edit_message_text.assert_not_called()
        self.update.effective_user.id = 42
        await self.panel.callback(self.update, self.context)
        self.bot.edit_message_text.assert_awaited_once()
        s.expires = 0
        await self.panel.callback(self.update, self.context)
        self.bot.edit_message_text.assert_awaited_once()

    async def test_live_overview_stops_refresh_and_preserves_copy_when_paused(self):
        await self.panel.open(self.update, self.context)
        s = self.panel.sessions[42]
        self.q.message = MagicMock(spec=Message, message_id=99, text="Live activity")
        self.q.edit_message_reply_markup = AsyncMock()
        for key in ["live", "pause", "live", "home"]:
            self.q.data = f"adm:{s.token}:{key}"
            await self.panel.callback(self.update, self.context)
            if key in {"live", "pause"}:
                method = (
                    self.q.edit_message_reply_markup
                    if key == "pause"
                    else self.bot.edit_message_text
                )
                buttons = method.await_args.kwargs["reply_markup"].inline_keyboard
                self.assertIn("← Overview", [b.text for row in buttons for b in row])
                self.assertTrue(any(b.copy_text for row in buttons for b in row))
        self.assertIsNone(s.live)
        self.assertIn("Share Bot", self.bot.edit_message_text.await_args.kwargs["text"])

    async def test_long_report_exports_only_displayed_text_to_owner(self):
        await self.panel.open(self.update, self.context)
        s = self.panel.sessions[42]
        report = "x" * 256 + "<a>&"
        self.assertEqual(
            s.keyboard([], report[:256]).inline_keyboard[0][0].copy_text.text, report[:256]
        )
        self.q.data = s.keyboard([], report).inline_keyboard[0][0].callback_data
        self.q.message = MagicMock(spec=Message, message_id=99, text=report)
        self.update.effective_user.id = 43
        await self.panel.callback(self.update, self.context)
        self.bot.send_message.assert_awaited_once()
        self.update.effective_user.id = 42
        await self.panel.callback(self.update, self.context)
        sent = self.bot.send_message.await_args.kwargs
        self.assertEqual(sent["chat_id"], 42)
        self.assertEqual(sent["text"], "<pre>" + "x" * 256 + "&lt;a&gt;&amp;</pre>")
        self.assertFalse(sent["protect_content"])
        self.assertIn("<pre>&lt;test&gt;</pre>", formatted("warnings:0", "UTC\n\n<test>"))

    async def test_report_and_file_require_active_owner_and_existing_snapshot(self):
        for op, details in [("abc", "test <&>"), ("long", "a" * 4100), ("old", "")]:
            self.h.record(
                Event(
                    op,
                    time.time(),
                    "x",
                    "inline",
                    "post",
                    "",
                    "complete",
                    1,
                    "miss",
                    "none",
                    "",
                    "timeline",
                    diagnostics=details,
                ),
                True,
            )
        self.h.flush()
        await self.panel.open(self.update, self.context)
        s = self.panel.sessions[42]
        for op in ("old", "abc", "long"):
            _, rows = self.panel.page(s, "op:" + op)
            s.keyboard(rows)
            if op == "old":
                self.assertNotIn("report:old", s.actions)
                continue
            self.q.data = f"adm:{s.token}:report:{op}"
            if op == "abc":
                self.update.effective_user.id = 43
                await self.panel.callback(self.update, self.context)
                self.bot.send_message.assert_awaited_once()
                self.update.effective_user.id = 42
                await self.panel.callback(self.update, self.context)
                sent = self.bot.send_message.await_args.kwargs
                self.assertIn("test &lt;&amp;&gt;", sent["text"])
                self.assertFalse(sent["protect_content"])
                self.q.data = f"adm:{s.token}:file:{op}"
            await self.panel.callback(self.update, self.context)
            doc = self.bot.send_document.await_args.kwargs
            self.assertEqual(doc["filename"], f"diagnostic_{op}.txt")
            self.assertEqual(doc["chat_id"], 42)
            self.assertEqual(doc["document"].decode(), self.h.diagnostic_report(op))

    def test_pages_use_only_safe_history(self):
        s = Session()
        for i in range(7):
            self.h.record(
                Event(
                    str(i),
                    time.time(),
                    "youtube",
                    "inline",
                    "video",
                    "",
                    "failed",
                    2.5,
                    "miss",
                    "timeout",
                    "",
                    "trace",
                ),
                True,
            )
        self.h.flush()
        for key in ["home", "stats", "system", "live", "list:0:1:-:0", "filter:1:0", "op:1"]:
            text, rows = self.panel.page(s, key)
            self.assertTrue(text)
            for row in s.keyboard(rows).inline_keyboard:
                for button in row:
                    self.assertLessEqual(len(button.callback_data.encode()), 64)
        self.assertIn("trace", text)

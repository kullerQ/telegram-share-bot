import json
import re
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

from telegram import Bot
from telegram.error import BadRequest, TimedOut
from telegram.request import HTTPXRequest

from telegram_share_bot.admin import Panel
from telegram_share_bot.config import Settings
from telegram_share_bot.handlers.preferences import _resolve_user_caption
from telegram_share_bot.handlers.rich_settings import render
from telegram_share_bot.monitoring import Event, History
from telegram_share_bot.rich import deliver
from telegram_share_bot.storage.user_settings import (
    CaptionPreference,
    UserSettingsStore,
    UserSharingSettings,
)


class RichPanels(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.settings = Settings(
            bot_token="test:token",
            storage_chat_id=1,
            max_file_bytes=1024,
            download_timeout_seconds=10,
            download_dir=self.root,
            cache_db_path=self.root / "cache.db",
            delete_storage_messages=True,
            allow_public=True,
        )

    async def test_wire_payload(self):
        bot = Bot("123:test")
        response = (200, b'{"ok":true,"result":{"message_id":77}}')
        with patch.object(
            HTTPXRequest, "do_request", new_callable=AsyncMock, return_value=response
        ) as req:
            self.assertEqual(await deliver(bot, 42, "<h2>Admin</h2>", protected=True), 77)
            args = req.await_args.kwargs
            self.assertTrue(args["url"].endswith("/sendRichMessage"))
            self.assertTrue(args["request_data"].parameters["protect_content"])
            req.return_value = (200, b'{"ok":true,"result":true}')
            await deliver(bot, 42, '<img src="tg://photo?id=sample"/>', message=77, preview=b"png")
            args = req.await_args.kwargs
            self.assertTrue(args["url"].endswith("/editMessageText"))
            data = args["request_data"]
            self.assertNotIn("text", data.parameters)
            self.assertIn("preview", data.multipart_data)
            rich = json.loads(data.json_parameters["rich_message"])
            self.assertEqual(rich["media"][0]["media"]["media"], "attach://preview")

    async def test_rejection_falls_back_but_timeout_does_not_duplicate(self):
        bot = MagicMock(spec=Bot)
        bot.do_api_request = AsyncMock(side_effect=[BadRequest("invalid markup"), TimedOut()])
        self.assertIsNone(await deliver(bot, 42, "test"))
        with self.assertRaises(TimedOut):
            await deliver(bot, 42, "test")

    async def test_settings_choices(self):
        store = UserSettingsStore(self.root / "prefs.db")
        await store.set_caption(42, CaptionPreference.OFF)
        p = await store.get(42)
        self.assertIsNone(
            _resolve_user_caption(
                p,
                self.settings,
                media_title="Title",
                original_url="https://example.org",
                custom_caption="hidden",
            ).text
        )
        home = render(42, p, self.settings, "main")
        self.assertIn("✓ Off", home)
        self.assertIn("menu:confirm", home)
        self.assertNotIn("all:reset", home)
        self.assertIn("all:reset", render(42, p, self.settings, "confirm"))
        choices = render(42, p, self.settings, "languages")
        self.assertEqual(choices.count("settings:42:x_language:"), 20)
        self.assertNotIn(
            "menu:languages",
            render(42, UserSharingSettings(x_display="original"), self.settings, "x"),
        )
        self.assertNotIn("tg-emoji", choices)
        self.assertTrue(all(len(v.encode()) <= 64 for v in re.findall('data="([^"]+)"', choices)))

    async def test_admin_navigation_and_export(self):
        h = History(self.root / "history.db")
        self.addCleanup(h.flush)
        for stage in ("failed", "complete"):
            h.record(
                Event(
                    stage,
                    time.time(),
                    "twitter",
                    "inline",
                    "video",
                    "https://x.com/demo/status/123/video/1",
                    stage,
                    1.3,
                    "miss",
                    "source" if stage == "failed" else "none",
                    "",
                    "start\nend",
                    diagnostics="SETTINGS\nQuality: auto\n\nDELIVERY\nAttempts: 0\n"
                    "DETAILS\n<unsafe>&\n\nENVIRONMENT\nPython",
                ),
                True,
            )
        h.flush()
        panel = Panel(frozenset({42}), h)
        ctx = MagicMock()
        ctx.bot = MagicMock(spec=Bot)
        ctx.bot.do_api_request = AsyncMock(return_value={"message_id": 77})
        update = MagicMock()
        update.effective_user.id = update.effective_chat.id = 42
        update.effective_chat.type = "private"
        update.effective_user.is_bot = False
        await panel.open(update, ctx)
        s = panel.sessions[42]
        self.assertIn("op:failed", s.actions)
        self.assertNotIn("op:complete", s.actions)
        self.assertTrue(ctx.bot.do_api_request.await_args.args[1]["protect_content"])
        q = update.callback_query
        q.message.message_id = 77
        q.answer = AsyncMock()
        q.data = f"adm:{s.token}:op:failed"
        await panel.callback(update, ctx)
        html = ctx.bot.edit_message_text.await_args.kwargs["api_kwargs"]["rich_message"]["html"]
        self.assertIn("Request failed", html)
        self.assertIn("&lt;unsafe&gt;&amp;", html)
        self.assertIn("file:failed", s.actions)
        self.assertIn("report:failed", s.actions)
        self.assertNotIn("file:complete", s.actions)
        await panel.refresh(ctx.bot, 42, s, "op:complete")
        self.assertIn(
            "Request completed",
            ctx.bot.edit_message_text.await_args.kwargs["api_kwargs"]["rich_message"]["html"],
        )

"""Public X post selection, snapshots, settings and Telegram delivery."""

import sqlite3
import tempfile
import threading
import time
import unittest
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
from PIL import Image
from telegram import InputMediaPhoto
from telegram.constants import ChatType

from telegram_share_bot.config import Settings
from telegram_share_bot.handlers.direct import _run_direct_download, settings_callback, url_message
from telegram_share_bot.handlers.prepare import _prepare_inline_media
from telegram_share_bot.handlers.query import inline_query
from telegram_share_bot.media.models import DownloadedMedia, DownloadError, MediaFormat, MediaKind
from telegram_share_bot.media.x_render import Layout, render
from telegram_share_bot.media.x_source import Attachment, Snapshot, parse_post, snapshot
from telegram_share_bot.platforms.urls import x_target
from telegram_share_bot.storage.media_cache import MediaCache, _cache_key
from telegram_share_bot.storage.user_settings import UserSettingsStore, UserSharingSettings

URL = "https://x.com/example/status/123"
POLL = {
    "choices": [{"label": "First", "count": 6426}, {"label": "Second", "count": 7981}],
    "total_votes": 14407,
    "time_left_en": "17 hours left",
}
DATA = {
    "type": "status",
    "id": "123",
    "author": {"name": "Example", "screen_name": "example"},
    "text": "Bonjour",
    "lang": "fr",
    "translation": {"target_lang": "en", "text": "Hello"},
    "views": 0,
    "likes": 100,
}


class TestSnapshot(unittest.IsolatedAsyncioTestCase):
    async def test_affiliation_requires_matching_author_and_trusted_badge(self):
        author = dict(DATA["author"], id="77", verification={"verified": True})
        data = dict(DATA, author=author)
        url = "https://pbs.twimg.com/profile_images/123/logo.jpg"
        keys = []
        for author_id, image, expected in (
            ("77", url, url),
            ("88", url, ""),
            ("77", "https://example.com/profile_images/logo.jpg", ""),
        ):
            label = {"user_label_type": "BusinessLabel", "badge": {"url": image}}
            user = {"id_str": author_id, "highlighted_label": label}
            with (
                patch("telegram_share_bot.media.x_source._lookup", return_value=data),
                patch("telegram_share_bot.media.x_source.syndication",
                      return_value={"id_str": "123", "user": user}),
            ):
                result = await snapshot(URL, MediaFormat.POST, UserSharingSettings())
            self.assertEqual(result.posts[0].affiliation, expected)
            self.assertTrue(result.posts[0].verified)
            keys.append(result.key)
        self.assertNotEqual(keys[0], keys[1])
        self.assertEqual(keys[1], keys[2])

    async def test_poll_updates_refresh_the_post_and_quote(self):
        for quoted in (True, False):

            def payload(poll, quoted=quoted):
                post = dict(DATA, poll=poll)
                return dict(DATA, quote=post) if quoted else post

            updated = dict(POLL, choices=[dict(c, count=c["count"] + 1) for c in POLL["choices"]])
            final = dict(POLL, time_left_en="Final results")
            with patch(
                "telegram_share_bot.media.x_source._lookup",
                side_effect=[payload(p) for p in (POLL, updated, final, POLL)],
            ):
                snapshots = [
                    await snapshot(URL, MediaFormat.POST, UserSharingSettings()) for _ in range(4)
                ]
            self.assertEqual(snapshots[0].posts[-1].poll.votes, 14407)
            self.assertEqual(len({s.key for s in snapshots}), 3)
            self.assertEqual(snapshots[0].key, snapshots[-1].key)

    def test_bad_poll_preserves_post(self):
        for bad in (
            None,
            [],
            [None, None],
            [{"label": "A", "count": -1}] * 2,
            [{"label": "A", "count": True}] * 2,
            [{"label": "A"}] * 2,
        ):
            post = parse_post(dict(DATA, poll={"choices": bad}), "en")
            self.assertIsNone(post.poll)
            self.assertEqual(post.text, "Bonjour")

    def test_attachment_position_survives_normalization(self):
        self.assertEqual(x_target(URL + "?s=20"), ("123", "post", 0))
        self.assertEqual(
            x_target("https://twitter.com/i/web/status/123/video/2"), ("123", "video", 2)
        )
        for bad in [
            URL + "/photo/0",
            URL + "/extra",
            URL.replace("x.com", "x.com.invalid"),
            URL.replace("x.com", "a@x.com"),
        ]:
            self.assertIsNone(x_target(bad))
        self.assertEqual(
            len({_cache_key(URL + suffix) for suffix in ("", "/video/1", "/video/2")}), 3
        )

    def test_cache_reflects_visible_changes(self):
        def key(token, **changes):
            data = dict(
                DATA,
                media={"all": [{"type": "photo", "url": "https://pbs.twimg.com/example?" + token}]},
            )
            data.update(changes)
            return Snapshot((parse_post(data, "en"),), "dark", "translated", "en").key

        self.assertEqual(key("a"), key("b"))
        self.assertNotEqual(key("a"), key("a", likes=101))
        self.assertNotEqual(key("a"), key("a", text="Salut"))
        self.assertEqual(parse_post(DATA, "en").counts, (0, None, None, 100, None))
        self.assertEqual(parse_post(DATA, "pl").translation, "")

    async def test_translation_and_one_quote(self):
        quote = dict(DATA, id="456", quote=DATA)
        with patch(
            "telegram_share_bot.media.x_source._lookup", return_value=dict(DATA, quote=quote)
        ) as lookup:
            s = await snapshot(URL, MediaFormat.POST, UserSharingSettings())
            self.assertEqual(lookup.await_args.args[1:], ("123", "en"))
            self.assertEqual([p.translation for p in s.posts], ["Hello", "Hello"])
            self.assertNotEqual(s.key, replace(s, theme="light").key)

    async def test_original_fallback_and_protected_posts(self):
        with patch(
            "telegram_share_bot.media.x_source._lookup",
            side_effect=[httpx.ReadTimeout("timeout"), dict(DATA, translation=None)],
        ) as lookup:
            s = await snapshot(URL, MediaFormat.POST, UserSharingSettings())
            self.assertEqual(lookup.await_args.args[-1], "")
            self.assertEqual(s.posts[0].text, "Bonjour")
            self.assertFalse(s.posts[0].translation)
        with self.assertRaises(DownloadError):
            parse_post(dict(DATA, author={"screen_name": "example", "protected": True}), "en")

    async def test_numbered_photo_only(self):
        data = dict(
            DATA,
            media={
                "all": [
                    {"type": "video", "url": "https://video.twimg.com/v.mp4"},
                    {"type": "photo", "url": "https://pbs.twimg.com/p.jpg"},
                ]
            },
        )
        with patch("telegram_share_bot.media.x_source._lookup", return_value=data):
            s = await snapshot(URL + "/photo/2", MediaFormat.PHOTO, UserSharingSettings())
            self.assertEqual(s.photo_index, 2)
            for i in [1, 3]:
                with self.assertRaises(DownloadError):
                    await snapshot(URL + f"/photo/{i}", MediaFormat.PHOTO, UserSharingSettings())


class TestPostDelivery(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        db = self.root / "settings.db"
        with sqlite3.connect(db) as c:
            c.execute(
                "CREATE TABLE user_settings(user_id INTEGER PRIMARY KEY, "
                "video_quality TEXT DEFAULT 'auto-best', caption TEXT, "
                "default_format TEXT, updated_at TIMESTAMP)"
            )
            c.execute("INSERT INTO user_settings(user_id,default_format) VALUES (42,'audio')")
        c.close()
        self.store = UserSettingsStore(db)
        settings = Settings(
            bot_token="test:token",
            storage_chat_id=1,
            max_file_bytes=1024,
            download_timeout_seconds=10,
            download_dir=self.root / "downloads",
            cache_db_path=self.root / "cache.db",
            delete_storage_messages=False,
            allow_public=True,
            download_cooldown_seconds=0,
        )
        self.ctx = MagicMock()
        self.ctx.application.bot_data = {
            "settings": settings,
            "media_cache": MediaCache(settings.cache_db_path),
            "user_settings": self.store,
        }
        self.ctx.bot_data = self.ctx.application.bot_data

    async def test_migration_picker_ownership_and_reset(self):
        p = await self.store.get(42)
        self.assertEqual(p, UserSharingSettings(default_format=MediaFormat.AUDIO))
        q = MagicMock(
            data="settings:42:x_language:pl", answer=AsyncMock(), edit_message_text=AsyncMock()
        )
        q.from_user.id = 43
        await settings_callback(MagicMock(callback_query=q), self.ctx)
        self.assertEqual(await self.store.get(42), p)
        q.from_user.id = 42
        await settings_callback(MagicMock(callback_query=q), self.ctx)
        self.assertEqual(await self.store.get(42), replace(p, x_language="pl"))
        self.assertIn("Polski", str(q.edit_message_text.await_args.kwargs["reply_markup"]))
        self.assertEqual(await self.store.reset(42), UserSharingSettings())

    async def test_private_post_offered_even_with_default(self):
        msg = MagicMock(text=URL, chat_id=42, reply_text=AsyncMock())
        update = MagicMock(
            effective_message=msg,
            effective_chat=MagicMock(type=ChatType.PRIVATE),
            effective_user=MagicMock(id=42),
        )
        await url_message(update, self.ctx)
        row = msg.reply_text.await_args.kwargs["reply_markup"].inline_keyboard[0]
        self.assertEqual([b.callback_data.split(":")[0] for b in row], ["video", "audio", "post"])

    async def test_inline_choices(self):
        for suffix, expected in [
            ("", ["audio", "video", "post"]),
            ("/video/1", ["audio", "video"]),
            ("/photo/1", ["photo"]),
        ]:
            q = MagicMock(query=URL + suffix, answer=AsyncMock())
            q.from_user.id = 42
            with patch(
                "telegram_share_bot.handlers.query.platform_previews.resolve_preview",
                return_value=None,
            ):
                await inline_query(MagicMock(inline_query=q), self.ctx)
            self.assertEqual(
                [r.id.split(":")[0] for r in q.answer.await_args.kwargs["results"]], expected
            )

    async def test_private_photo_reused_inline(self):
        bot = self.ctx.bot
        bot.send_photo = AsyncMock(
            return_value=SimpleNamespace(
                video=None,
                audio=None,
                animation=None,
                document=None,
                photo=[SimpleNamespace(file_id="small"), SimpleNamespace(file_id="large")],
            )
        )
        bot.edit_message_media = AsyncMock()
        bot.edit_message_text = AsyncMock()
        work = self.root / "work"
        work.mkdir()
        path = work / "post.jpg"
        path.write_bytes(b"jpeg")
        media = DownloadedMedia(path, "Post", MediaKind.PHOTO, None, 1080, 360)
        s = Snapshot((parse_post(dict(DATA, poll=POLL), "en"),), "dark", "translated", "en")
        kwargs = dict(url=URL, user_id=42, media_format=MediaFormat.POST)
        with (
            patch("telegram_share_bot.handlers.state.snapshot", return_value=s),
            patch(
                "telegram_share_bot.handlers.direct.download_media", return_value=media
            ) as download,
        ):
            await _run_direct_download(
                self.ctx,
                chat_id=42,
                custom_caption=None,
                time_range=None,
                status_message=AsyncMock(),
                **kwargs,
            )
            self.assertEqual(download.await_args.kwargs["x_snapshot"], s)
        with (
            patch("telegram_share_bot.handlers.state.snapshot", return_value=s),
            patch("telegram_share_bot.handlers.prepare.download_media") as render,
        ):
            await _prepare_inline_media(
                self.ctx, inline_message_id="inline", result_id="post:test", **kwargs
            )
            render.assert_not_called()
        bot.send_photo.assert_awaited_once()
        result = bot.edit_message_media.await_args.kwargs["media"]
        self.assertIsInstance(result, InputMediaPhoto)
        self.assertEqual(result.media, "large")


class TestLayout(unittest.TestCase):
    def test_poll_labels_and_proportional_fills(self):
        post = parse_post(dict(DATA, poll=POLL), "")
        for theme in ("light", "dark"):
            layout = Layout(replace(self.s, theme=theme), self.root, self.deadline, self.abort)
            with patch.object(layout, "text", wraps=layout.text) as labels:
                layout.poll(post.poll, 0, 0, 1000)
            self.assertEqual(
                [call.args[0] for call in labels.call_args_list],
                ["First", "44.6%", "Second", "55.4%", "14,407 votes · 17 hours left"],
            )
            first, second = layout.parts[0][2], layout.parts[3][2]
            self.assertNotEqual(first.getpixel((500, 40)), second.getpixel((500, 40)))
            self.assertEqual(first.getpixel((100, 40)), second.getpixel((500, 40)))

    def test_empty_and_closed_polls_render_in_quotes(self):
        for votes in (0, 1):
            choices = [{"label": str(i), "count": votes if i == 0 else 0} for i in range(4)]
            poll = dict(choices=choices, time_left_en="Final results")
            quote = parse_post(dict(DATA, poll=poll), "")
            s = replace(self.s, posts=(self.post, quote))
            layout = Layout(s, self.root, self.deadline, self.abort)
            with patch.object(layout, "text", wraps=layout.text) as labels:
                layout.compose()
            values = [call.args[0] for call in labels.call_args_list]
            self.assertEqual(values.count("0.0%"), 4 - votes)
            self.assertEqual(values.count("100.0%"), votes)
            self.assertIn(("1 vote" if votes else "0 votes") + " · Final results", values)

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.post = parse_post(DATA, "en")
        self.s = Snapshot((self.post,), "dark", "both", "en")
        self.deadline = time.monotonic() + 30
        self.abort = threading.Event()

        # Isolate layout from host-specific Pango and font availability.
        def label(value, size, width, **kwargs):
            return Image.new("RGBA", (width, 800 if len(value) > 100 else size), "gray")

        renderer = patch.object(Layout, "text", staticmethod(label))
        renderer.start()
        self.addCleanup(renderer.stop)

    def test_text_and_single_image_become_native_photos(self):
        with patch("telegram_share_bot.media.x_render.fetch_assets"):
            for i, theme in enumerate(["dark", "light"]):
                with self.subTest(theme=theme):
                    media = (Attachment("photo", "p", ""),) if i else ()
                    if i:
                        Image.new("RGB", (300, 200), "red").save(
                            self.root / "asset0-0", format="PNG"
                        )
                    s = replace(self.s, theme=theme, posts=(replace(self.post, media=media),))
                    result = render(s, self.root, 10000000, 120, self.deadline, self.abort)
                    self.assertIs(result.kind, MediaKind.PHOTO)
                    with Image.open(result.path) as photo:
                        self.assertEqual(photo.getpixel((0, 0)), (255 * i,) * 3)
                        if i:
                            self.assertGreater(photo.getpixel((540, 500))[0], 240)

    def test_long_bilingual_body_scrolls_together(self):
        post = replace(self.post, text="a" * 200, translation="b" * 200)
        layout = Layout(replace(self.s, posts=(post,)), self.root, self.deadline, self.abort)
        canvas = layout.compose()
        self.assertIsNotNone(layout.scroll)
        self.assertLess(canvas.height, 1200)
        self.assertEqual(canvas.getpixel((540, 500))[3], 0)

    def test_twenty_gifs_use_actual_clip_durations_in_source_order(self):
        items = [
            {"type": "gif", "url": f"https://video.twimg.com/{i}.mp4", "duration": 0}
            for i in range(20)
        ]
        post = parse_post(dict(DATA, media={"all": items}), "en")
        self.assertEqual([a.url for a in post.media], [item["url"] for item in items])
        for i in range(20):
            (self.root / f"asset0-{i}").write_bytes(b"\x00\x00\x00\x18ftyp")
        layout = Layout(replace(self.s, posts=(post,)), self.root, self.deadline, self.abort)
        probes = [
            SimpleNamespace(display_dimensions=(320, 240), duration=1 + i / 10, audio_codec=None)
            for i in range(20)
        ]
        with patch("telegram_share_bot.media.x_render._probe_video_file", side_effect=probes):
            layout.compose()
        self.assertEqual(len(layout.slots), 1)
        self.assertEqual([a.seconds for a in layout.slots[0].items], [p.duration for p in probes])

    def test_oversized_carousel_has_distinct_error(self):
        item = {"type": "gif", "url": "https://video.twimg.com/clip.mp4"}
        with self.assertRaisesRegex(DownloadError, "more than 20"):
            parse_post(dict(DATA, media={"all": [item] * 21}), "en")
        with self.assertRaisesRegex(DownloadError, "Unsupported X attachment"):
            parse_post(dict(DATA, media={"all": [{"type": "unknown"}]}), "en")

    def test_carousel_uses_one_slot_in_source_order(self):
        media = tuple(Attachment("photo", str(i), "") for i in range(4))
        for i in range(4):
            Image.new("RGB", (40, 30), "red").save(self.root / f"asset0-{i}", format="PNG")
        layout = Layout(
            replace(self.s, posts=(replace(self.post, media=media),)),
            self.root,
            self.deadline,
            self.abort,
        )
        layout.compose()
        self.assertEqual(len(layout.slots), 1)
        items = layout.slots[0].items
        self.assertEqual([a.path.stem for a in items], [f"asset0-{i}" for i in range(4)])
        self.assertEqual(sum(a.seconds for a in items), 8)

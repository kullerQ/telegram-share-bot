"""Unit tests for cache validation & graceful fallback behavior."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
from telegram.constants import ChatType, KeyboardButtonStyle
from telegram.error import BadRequest, NetworkError

from telegram_share_bot import strings
from telegram_share_bot.config import Settings
from telegram_share_bot.handlers import (
    PendingClipChoice,
    _cancel_keyboard,
    _clip_choice_keyboard,
    _format_choice_keyboard,
    _prepare_inline_media,
    _retry_keyboard,
    _run_direct_download,
    clip_choice_callback,
    direct_format_callback,
    private_choice_cancel_callback,
    url_message,
    video_command,
)
from telegram_share_bot.media.models import (
    DirectMediaStream,
    DownloadedMedia,
    DownloadError,
    MediaFormat,
    MediaKind,
    TimeRange,
    VideoQualityPolicy,
)
from telegram_share_bot.storage.media_cache import MediaCache
from telegram_share_bot.storage.user_settings import UserSettingsStore


class TestCacheFallback(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.db_path = Path(self.temp_dir.name) / "test_fallback.db"
        self.cache = MediaCache(self.db_path)
        self.settings = Settings(
            bot_token="test:token",
            storage_chat_id=-100123456789,
            max_file_bytes=50 * 1024 * 1024,
            download_timeout_seconds=30,
            download_dir=Path(self.temp_dir.name) / "downloads",
            cache_db_path=self.db_path,
            delete_storage_messages=False,
            normalize_quiet_audio=False,
            allow_public=True,
            max_downloads_per_user=3,
        )

    async def asyncTearDown(self) -> None:
        self.temp_dir.cleanup()

    async def test_direct_cached_send_errors_preserve_file_and_skip_download(self) -> None:
        for index, error in enumerate(
            (NetworkError("temporary connection failure"), BadRequest("chat not found"))
        ):
            with self.subTest(error=type(error).__name__):
                url = f"https://youtu.be/cache-preserve{index}"
                await self.cache.set(
                    url,
                    f"cached-file-{index}",
                    MediaKind.VIDEO,
                    "Cached",
                    30,
                    quality_policy=VideoQualityPolicy.AUTO.value,
                    video_width=1280,
                    video_height=720,
                )
                context = MagicMock()
                context.application.bot_data = {
                    "settings": self.settings,
                    "media_cache": self.cache,
                }
                context.bot.send_video = AsyncMock(side_effect=error)
                status = MagicMock()
                status.edit_text = AsyncMock()
                status.delete = AsyncMock()

                with patch(
                    "telegram_share_bot.handlers.direct.download_media", new=AsyncMock()
                ) as download:
                    await _run_direct_download(
                        context,
                        chat_id=42,
                        user_id=42,
                        url=url,
                        custom_caption=None,
                        time_range=None,
                        status_message=status,
                    )

                download.assert_not_awaited()
                status.edit_text.assert_any_await(strings.DIRECT_CACHED_SEND_FAILED)
                self.assertIsNotNone(
                    await self.cache.get(url, quality_policy=VideoQualityPolicy.AUTO.value)
                )

    async def test_inline_cached_send_errors_preserve_file_and_offer_retry(self) -> None:
        for index, error in enumerate(
            (NetworkError("temporary connection failure"), BadRequest("invalid caption entities"))
        ):
            with self.subTest(error=type(error).__name__):
                url = f"https://youtu.be/inline-cache-preserve{index}"
                await self.cache.set(
                    url,
                    f"inline-cached-file-{index}",
                    MediaKind.VIDEO,
                    "Cached",
                    30,
                    quality_policy=VideoQualityPolicy.AUTO.value,
                    video_width=1280,
                    video_height=720,
                )
                context = MagicMock()
                context.application.bot_data = {
                    "settings": self.settings,
                    "media_cache": self.cache,
                    "pending_inline": {},
                    "inline_prepare_tasks": {},
                    "cancelled_inline": set(),
                }
                context.bot.edit_message_media = AsyncMock(side_effect=error)
                context.bot.edit_message_text = AsyncMock()

                with patch(
                    "telegram_share_bot.handlers.prepare.download_media", new=AsyncMock()
                ) as download:
                    await _prepare_inline_media(
                        context,
                        inline_message_id=f"inline-cache-{index}",
                        url=url,
                        result_id=f"result-cache-{index}",
                        user_id=42,
                    )

                download.assert_not_awaited()
                context.bot.edit_message_media.assert_awaited_once()
                context.bot.edit_message_text.assert_awaited_once()
                feedback = context.bot.edit_message_text.await_args.kwargs
                self.assertEqual(
                    feedback["text"], strings.INLINE_CHOSEN_CACHED_SEND_FAILED
                )
                self.assertTrue(
                    feedback["reply_markup"].inline_keyboard[0][0].callback_data.startswith(
                        "retry:"
                    )
                )
                self.assertIn(
                    f"result-cache-{index}", context.application.bot_data["pending_inline"]
                )
                cached = await self.cache.get(url, quality_policy=VideoQualityPolicy.AUTO.value)
                self.assertIsNotNone(cached)
                assert cached is not None
                self.assertEqual(cached.file_id, f"inline-cached-file-{index}")

    async def test_auto_send_uses_cached_best_video_without_downloading(self) -> None:
        url = "https://youtu.be/quality1234"
        await self.cache.set(
            url,
            "AUTO_ID",
            MediaKind.VIDEO,
            "Auto",
            40,
            quality_policy=VideoQualityPolicy.AUTO.value,
            video_width=1280,
            video_height=720,
        )
        await self.cache.set(
            url,
            "BEST_ID",
            MediaKind.VIDEO,
            "Best",
            40,
            quality_policy=VideoQualityPolicy.BEST.value,
            video_width=1920,
            video_height=1080,
        )
        context = MagicMock()
        context.application.bot_data = {
            "settings": self.settings,
            "media_cache": self.cache,
        }
        context.bot.send_video = AsyncMock(
            return_value=MagicMock(video=MagicMock(width=1920, height=1080), animation=None)
        )
        status = MagicMock()
        status.edit_text = AsyncMock()
        status.delete = AsyncMock()
        with (
            self.assertLogs("telegram_share_bot.handlers", level="INFO") as captured,
            patch("telegram_share_bot.handlers.direct.download_media", AsyncMock()) as download,
        ):
            await _run_direct_download(
                context,
                chat_id=42,
                user_id=42,
                url=url,
                custom_caption="private caption marker",
                time_range=None,
                status_message=status,
            )
        self.assertEqual(context.bot.send_video.await_args.kwargs["video"], "BEST_ID")
        download.assert_not_awaited()
        self.assertTrue(
            any("provider=youtube route=direct format=video" in line for line in captured.output)
        )
        self.assertTrue(
            any("stage=complete" in line and "cache=hit" in line for line in captured.output)
        )
        self.assertNotIn("private caption marker", " ".join(captured.output))

    async def test_private_url_offers_video_audio_and_selected_cache_fallback(self) -> None:
        url = "https://www.youtube.com/watch?v=dQw4w9WgXcQ"
        stale_file_id = "STALE_FILE_ID_123"
        await self.cache.set(
            url=url,
            file_id=stale_file_id,
            kind=MediaKind.VIDEO,
            title="Old Title",
            duration=100,
            quality_policy=VideoQualityPolicy.AUTO.value,
            video_width=1280,
            video_height=720,
        )

        context = MagicMock()
        context.application.bot_data = {
            "settings": self.settings,
            "media_cache": self.cache,
        }
        context.bot.send_video = AsyncMock()
        context.bot.send_video.side_effect = [
            BadRequest("Wrong file identifier/HTTP URL specified"),
            MagicMock(
                animation=None,
                video=MagicMock(file_id="NEW_FRESH_FILE_ID", width=1920, height=1080),
            ),
        ]

        update = MagicMock()
        message = MagicMock()
        message.text = url
        message.chat_id = 123456
        status_msg = MagicMock(spec=__import__("telegram").Message)
        status_msg.edit_text = AsyncMock()
        message.reply_text = AsyncMock(return_value=status_msg)
        update.effective_message = message
        update.effective_user = MagicMock(id=42)

        await url_message(update, context)
        keyboard = message.reply_text.await_args.kwargs["reply_markup"]
        self.assertEqual(
            [button.callback_data.split(":", 1)[0] for button in keyboard.inline_keyboard[0]],
            ["video", "audio"],
        )
        self.assertEqual(len(keyboard.inline_keyboard), 2)
        self.assertEqual(keyboard.inline_keyboard[1][0].callback_data[:14], "direct-cancel:")
        self.assertEqual(context.bot.send_video.call_count, 0)

        choice_id = keyboard.inline_keyboard[0][0].callback_data.split(":", 1)[1]
        context.application.bot_data["pending_clip_choice"] = {
            choice_id: PendingClipChoice(url, None, None, message.chat_id)
        }
        update.callback_query = MagicMock()
        update.callback_query.from_user = MagicMock(id=42)
        update.callback_query.data = f"video:{choice_id}"
        update.callback_query.message = status_msg
        update.callback_query.answer = AsyncMock()

        work_dir = Path(self.temp_dir.name) / "work1"
        work_dir.mkdir(parents=True, exist_ok=True)
        fresh_media = DownloadedMedia(
            path=work_dir / "video.mp4",
            title="Fresh Download",
            kind=MediaKind.VIDEO,
            duration=120,
            width=1920,
            height=1080,
        )
        fresh_media.path.write_bytes(b"dummy video data")
        with (
            patch(
                "telegram_share_bot.handlers.direct.get_direct_stream",
                AsyncMock(return_value=None),
            ),
            patch(
                "telegram_share_bot.handlers.direct.download_media",
                AsyncMock(return_value=fresh_media),
            ),
        ):
            await direct_format_callback(update, context)

        self.assertEqual(context.bot.send_video.call_count, 2)
        self.assertEqual(
            [call.args[0] for call in status_msg.edit_text.await_args_list].count(
                strings.DIRECT_DOWNLOADING
            ),
            1,
        )
        updated = await self.cache.get(
            url,
            media_format=MediaFormat.VIDEO,
            quality_policy=VideoQualityPolicy.AUTO.value,
        )
        self.assertIsNotNone(updated)
        assert updated is not None
        self.assertEqual(updated.file_id, "NEW_FRESH_FILE_ID")

    async def test_saved_private_format_and_quality_send_automatically(self) -> None:
        store = UserSettingsStore(Path(self.temp_dir.name) / "data" / "user_settings.db")
        await store.set_format(42, MediaFormat.VIDEO)
        await store.set_quality(42, VideoQualityPolicy.BALANCED)
        context = MagicMock()
        context.application.bot_data = {
            "settings": self.settings,
            "media_cache": self.cache,
            "user_settings": store,
        }
        update = MagicMock()
        update.effective_user.id = 42
        update.effective_message.text = "https://youtu.be/example1234"
        update.effective_message.chat_id = 42
        status = MagicMock()
        update.effective_message.reply_text = AsyncMock(return_value=status)

        with patch(
            "telegram_share_bot.handlers.direct._run_direct_download", new=AsyncMock()
        ) as run_download:
            await url_message(update, context)

        run_download.assert_awaited_once()
        self.assertEqual(run_download.await_args.kwargs["media_format"], MediaFormat.VIDEO)
        self.assertEqual(
            run_download.await_args.kwargs["quality_policy"], VideoQualityPolicy.BALANCED
        )
        self.assertEqual(run_download.await_args.kwargs["status_message"], status)
        update.effective_message.reply_text.assert_awaited_once_with(strings.DIRECT_PREPARING)

    async def test_clip_link_keeps_clip_and_full_choice_with_saved_quality(self) -> None:
        store = UserSettingsStore(Path(self.temp_dir.name) / "data" / "clip_settings.db")
        await store.set_quality(42, VideoQualityPolicy.BALANCED)
        context = MagicMock()
        context.application.bot_data = {
            "settings": self.settings,
            "media_cache": self.cache,
            "user_settings": store,
        }
        update = MagicMock()
        update.effective_user.id = 42
        update.effective_message.text = "https://youtu.be/example1234?t=60 30"
        update.effective_message.chat_id = 42
        update.effective_message.reply_text = AsyncMock()

        with patch(
            "telegram_share_bot.handlers.direct._run_direct_download", new=AsyncMock()
        ) as run_download:
            await url_message(update, context)

        run_download.assert_not_awaited()
        markup = update.effective_message.reply_text.await_args.kwargs["reply_markup"]
        self.assertIn("clip-balanced:", markup.inline_keyboard[0][0].callback_data)
        self.assertIn("full-balanced:", markup.inline_keyboard[1][0].callback_data)
        self.assertEqual(len(markup.inline_keyboard), 3)

    async def test_private_choices_offer_only_saved_video_quality(self) -> None:
        for quality, video_prefix, clip_prefix, full_prefix in (
            (VideoQualityPolicy.AUTO, "video:", "clip:", "full:"),
            (VideoQualityPolicy.BEST, "video-best:", "clip-best:", "full-best:"),
            (
                VideoQualityPolicy.BALANCED,
                "video-balanced:",
                "clip-balanced:",
                "full-balanced:",
            ),
        ):
            with self.subTest(quality=quality):
                plain = _format_choice_keyboard("id", quality).inline_keyboard
                self.assertEqual(len(plain), 2)
                self.assertEqual(plain[1][0].callback_data, "direct-cancel:id")
                self.assertEqual(plain[1][0].to_dict()["style"], KeyboardButtonStyle.DANGER)
                self.assertEqual(len(plain[0]), 2)
                self.assertEqual(plain[0][0].callback_data, f"{video_prefix}id")
                self.assertEqual(plain[0][1].callback_data, "audio:id")
                self.assertEqual(plain[0][0].to_dict()["style"], KeyboardButtonStyle.PRIMARY)
                self.assertNotIn("style", plain[0][1].to_dict())

                clip = _clip_choice_keyboard("id", TimeRange(60, 120), quality).inline_keyboard
                self.assertEqual(len(clip), 3)
                self.assertEqual(clip[2][0].callback_data, "direct-cancel:id")
                self.assertEqual(clip[0][0].callback_data, f"{clip_prefix}id")
                self.assertEqual(clip[1][0].callback_data, f"{full_prefix}id")
                self.assertEqual(clip[0][1].callback_data, "clipaudio:id")
                self.assertEqual(clip[1][1].callback_data, "fullaudio:id")
                self.assertIn(quality.name.title(), clip[0][0].text)
                self.assertIn(quality.name.title(), clip[1][0].text)
                self.assertEqual(clip[0][0].to_dict()["style"], KeyboardButtonStyle.PRIMARY)
                self.assertNotIn("style", clip[0][1].to_dict())
                self.assertNotIn("style", clip[1][0].to_dict())
                self.assertNotIn("style", clip[1][1].to_dict())

    async def test_button_styles_follow_action_and_saved_format(self) -> None:
        clip = _clip_choice_keyboard(
            "id", TimeRange(60, 120), VideoQualityPolicy.AUTO, MediaFormat.AUDIO
        ).inline_keyboard
        self.assertNotIn("style", clip[0][0].to_dict())
        self.assertEqual(clip[0][1].to_dict()["style"], KeyboardButtonStyle.PRIMARY)
        self.assertNotIn("style", clip[1][0].to_dict())
        self.assertNotIn("style", clip[1][1].to_dict())

        cancel = _cancel_keyboard("id").inline_keyboard[0][0]
        retry = _retry_keyboard("id", TimeRange(60, 120)).inline_keyboard[0]
        self.assertEqual(cancel.to_dict()["style"], KeyboardButtonStyle.DANGER)
        self.assertEqual(retry[0].to_dict()["style"], KeyboardButtonStyle.PRIMARY)
        self.assertNotIn("style", retry[1].to_dict())
        self.assertEqual(clip[2][0].to_dict()["style"], KeyboardButtonStyle.DANGER)

    async def test_cancel_private_choices_prevents_later_download(self) -> None:
        for time_range, selected_callback, selected_data in (
            (None, direct_format_callback, "video:choice"),
            (TimeRange(60, 120), clip_choice_callback, "clip:choice"),
        ):
            with self.subTest(time_range=time_range):
                context = MagicMock()
                context.application.bot_data = {
                    "settings": self.settings,
                    "pending_clip_choice": {
                        "choice": PendingClipChoice(
                            "https://youtu.be/example1234", None, time_range, 42, owner_user_id=42
                        )
                    },
                }
                message = MagicMock(spec=__import__("telegram").Message)
                message.edit_text = AsyncMock()
                query = MagicMock()
                query.from_user = MagicMock(id=42)
                query.message = message
                query.answer = AsyncMock()
                query.data = "direct-cancel:choice"
                update = MagicMock(callback_query=query)

                await private_choice_cancel_callback(update, context)
                self.assertEqual(context.application.bot_data["pending_clip_choice"], {})
                message.edit_text.assert_awaited_once_with(
                    strings.DIRECT_CANCELLED, reply_markup=None
                )
                query.data = selected_data
                with patch(
                    "telegram_share_bot.handlers.inline._run_direct_download", new=AsyncMock()
                ) as run_download:
                    await selected_callback(update, context)
                run_download.assert_not_awaited()
                self.assertEqual(
                    query.answer.await_args.kwargs["text"], strings.DIRECT_CLIP_EXPIRED
                )

    async def test_private_choice_cannot_be_cancelled_by_another_user(self) -> None:
        context = MagicMock()
        pending = PendingClipChoice(
            "https://youtu.be/example1234", None, None, 42, owner_user_id=42
        )
        context.application.bot_data = {
            "settings": self.settings,
            "pending_clip_choice": {"choice": pending},
        }
        message = MagicMock(spec=__import__("telegram").Message)
        message.edit_text = AsyncMock()
        query = MagicMock()
        query.from_user = MagicMock(id=99)
        query.message = message
        query.answer = AsyncMock()
        query.data = "direct-cancel:choice"

        await private_choice_cancel_callback(MagicMock(callback_query=query), context)
        self.assertIs(context.application.bot_data["pending_clip_choice"]["choice"], pending)
        message.edit_text.assert_not_awaited()
        query.answer.assert_awaited_once_with(text=strings.SETTINGS_NOT_YOURS, show_alert=True)

    async def test_private_choice_cannot_be_selected_by_another_user(self) -> None:
        for selected_callback, selected_data in (
            (direct_format_callback, "video:choice"),
            (clip_choice_callback, "clip:choice"),
        ):
            with self.subTest(selected_data=selected_data):
                context = MagicMock()
                pending = PendingClipChoice(
                    "https://youtu.be/example1234",
                    None,
                    TimeRange(60, 120),
                    42,
                    owner_user_id=42,
                )
                context.application.bot_data = {
                    "settings": self.settings,
                    "pending_clip_choice": {"choice": pending},
                }
                query = MagicMock()
                query.from_user = MagicMock(id=99)
                query.message = MagicMock(spec=__import__("telegram").Message)
                query.answer = AsyncMock()
                query.data = selected_data
                with patch(
                    "telegram_share_bot.handlers.inline._run_direct_download", new=AsyncMock()
                ) as run_download:
                    await selected_callback(MagicMock(callback_query=query), context)
                self.assertIs(
                    context.application.bot_data["pending_clip_choice"]["choice"], pending
                )
                run_download.assert_not_awaited()
                query.answer.assert_awaited_once_with(
                    text=strings.SETTINGS_NOT_YOURS, show_alert=True
                )

    async def test_private_quality_buttons_pass_the_selected_policy(self) -> None:
        context = MagicMock()
        context.application.bot_data = {"settings": self.settings}
        status = MagicMock(spec=__import__("telegram").Message)
        status.edit_text = AsyncMock()

        for prefix, expected in (
            ("video-best", VideoQualityPolicy.BEST),
            ("video-balanced", VideoQualityPolicy.BALANCED),
        ):
            with self.subTest(prefix=prefix):
                choice_id = prefix
                context.application.bot_data["pending_clip_choice"] = {
                    choice_id: PendingClipChoice("https://youtu.be/example1234", None, None, 42)
                }
                update = MagicMock()
                update.callback_query.from_user = MagicMock(id=42)
                update.callback_query.data = f"{prefix}:{choice_id}"
                update.callback_query.message = status
                update.callback_query.answer = AsyncMock()
                with patch(
                    "telegram_share_bot.handlers.inline._run_direct_download", new=AsyncMock()
                ) as run_download:
                    await direct_format_callback(update, context)
                self.assertEqual(run_download.await_args.kwargs["quality_policy"], expected)
                status.edit_text.assert_not_awaited()

    async def test_clip_choice_does_not_repeat_download_status(self) -> None:
        context = MagicMock()
        context.application.bot_data = {"settings": self.settings}
        context.application.bot_data["pending_clip_choice"] = {
            "clip-id": PendingClipChoice(
                "https://youtu.be/example1234", None, TimeRange(60, 120), 42
            )
        }
        status = MagicMock(spec=__import__("telegram").Message)
        status.edit_text = AsyncMock()
        update = MagicMock()
        update.callback_query.from_user = MagicMock(id=42)
        update.callback_query.data = "clip:clip-id"
        update.callback_query.message = status
        update.callback_query.answer = AsyncMock()

        with patch(
            "telegram_share_bot.handlers.inline._run_direct_download", new=AsyncMock()
        ) as run_download:
            await clip_choice_callback(update, context)

        run_download.assert_awaited_once()
        self.assertEqual(run_download.await_args.kwargs["time_range"], TimeRange(60, 120))
        status.edit_text.assert_not_awaited()

    async def test_video_command_accepts_best_and_balanced_before_link(self) -> None:
        context = MagicMock()
        context.application.bot_data = {"settings": self.settings}
        update = MagicMock()
        update.effective_chat.type = ChatType.PRIVATE
        update.effective_user.id = 42
        status = MagicMock(spec=__import__("telegram").Message)
        update.effective_message.reply_text = AsyncMock(return_value=status)

        for mode, expected in (
            ("best", VideoQualityPolicy.BEST),
            ("balanced", VideoQualityPolicy.BALANCED),
        ):
            with self.subTest(mode=mode):
                update.effective_message.text = f"/video {mode} https://youtu.be/example1234"
                with patch(
                    "telegram_share_bot.handlers.direct._run_direct_download", new=AsyncMock()
                ) as run_download:
                    await video_command(update, context)
                self.assertEqual(run_download.await_args.kwargs["quality_policy"], expected)

    async def test_inline_prepare_cache_hit_and_evict_on_bad_request(self) -> None:
        url = "https://www.youtube.com/watch?v=dQw4w9WgXcQ"
        stale_file_id = "STALE_INLINE_FILE_ID"

        await self.cache.set(
            url=url,
            file_id=stale_file_id,
            kind=MediaKind.VIDEO,
            title="Stale Inline",
            duration=60,
            quality_policy=VideoQualityPolicy.AUTO.value,
            video_width=1280,
            video_height=720,
        )

        context = MagicMock()
        context.application.bot_data = {
            "settings": self.settings,
            "media_cache": self.cache,
            "inline_prepare_tasks": {},
            "cancelled_inline": set(),
        }

        # First edit_message_media fails with BadRequest (stale file_id),
        # second call succeeds after fresh upload
        context.bot.edit_message_media = AsyncMock()
        context.bot.edit_message_media.side_effect = [
            BadRequest("Wrong remote file identifier specified"),
            None,
        ]
        context.bot.edit_message_text = AsyncMock()

        work_dir = Path(self.temp_dir.name) / "work2"
        work_dir.mkdir(parents=True, exist_ok=True)
        fresh_media = DownloadedMedia(
            path=work_dir / "inline_video.mp4",
            title="Fresh Inline",
            kind=MediaKind.VIDEO,
            duration=60,
            width=1920,
            height=1080,
        )
        fresh_media.path.write_bytes(b"dummy inline data")

        download_mock = AsyncMock(return_value=fresh_media)
        upload_mock = AsyncMock(
            return_value=(
                "FRESH_INLINE_FILE_ID",
                "Fresh Inline",
                MediaKind.VIDEO,
                fresh_media.height,
            )
        )
        with (
            patch(
                "telegram_share_bot.handlers.prepare.get_direct_stream",
                AsyncMock(return_value=None),
            ),
            patch("telegram_share_bot.handlers.prepare.download_media", download_mock),
            patch("telegram_share_bot.handlers.prepare._upload_for_file_id", upload_mock),
            self.assertLogs("telegram_share_bot.handlers", level="DEBUG") as captured,
        ):
            await _prepare_inline_media(
                context,
                inline_message_id="msg_xyz",
                url=url,
                result_id="res_123",
                user_id=42,
                custom_caption="private inline caption marker",
            )

        operation_ids = {
            line.split("op=", 1)[1].split()[0]
            for line in captured.output
            if "send op=" in line
        }
        self.assertEqual(len(operation_ids), 1)
        self.assertTrue(
            any("provider=youtube route=inline format=video" in line for line in captured.output)
        )
        self.assertTrue(
            any("cache=evicted" in line and "stage=complete" in line for line in captured.output)
        )
        self.assertTrue(any("stage=download" in line for line in captured.output))
        self.assertTrue(any("stage=upload" in line for line in captured.output))
        self.assertNotIn("user_id=", " ".join(captured.output))
        self.assertNotIn(url, " ".join(captured.output))
        self.assertNotIn("private inline caption marker", " ".join(captured.output))
        # edit_message_media was called twice (once failed, once succeeded with fresh download)
        self.assertEqual(context.bot.edit_message_media.call_count, 2)
        # Cache was updated with new file_id
        updated = await self.cache.get(url, quality_policy=VideoQualityPolicy.AUTO.value)
        self.assertIsNotNone(updated)
        assert updated is not None
        self.assertEqual(updated.file_id, "FRESH_INLINE_FILE_ID")

    async def test_inline_audio_prepare_uses_direct_stream(self) -> None:
        url = "https://x.com/example/status/12345"
        context = MagicMock()
        context.application.bot_data = {
            "settings": self.settings,
            "media_cache": self.cache,
        }
        context.bot.edit_message_media = AsyncMock()
        context.bot.edit_message_text = AsyncMock()

        mock_stream = DirectMediaStream(
            direct_url="https://video.twimg.com/test.m4a",
            title="Twitter Audio",
            kind=MediaKind.AUDIO,
            duration=30,
        )

        stream_mock = AsyncMock(return_value=mock_stream)
        direct_upload = AsyncMock(
            return_value=("DIRECT_FILE_ID_789", "Twitter Audio", MediaKind.AUDIO)
        )
        with (
            patch("telegram_share_bot.handlers.prepare.get_direct_stream", stream_mock),
            patch(
                "telegram_share_bot.handlers.prepare._upload_direct_url_for_file_id",
                direct_upload,
            ) as mock_direct_upload,
            patch("telegram_share_bot.handlers.prepare.download_media") as mock_download,
        ):
            await _prepare_inline_media(
                context,
                inline_message_id="msg_direct",
                url=url,
                result_id="res_direct",
                media_format=MediaFormat.AUDIO,
            )

            # Direct upload was called and download_media was skipped
            mock_direct_upload.assert_awaited_once()
            mock_download.assert_not_called()
            context.bot.edit_message_media.assert_awaited_once()

            cached = await self.cache.get(url, media_format=MediaFormat.AUDIO)
            self.assertIsNotNone(cached)
            assert cached is not None
            self.assertEqual(cached.file_id, "DIRECT_FILE_ID_789")

    async def test_timed_out_audio_discovery_does_not_start_a_second_extractor(self) -> None:
        context = MagicMock()
        context.application.bot_data = {
            "settings": self.settings,
            "media_cache": self.cache,
        }
        context.bot.edit_message_text = AsyncMock()
        timed_out = DownloadError("Direct discovery timed out.", retryable=True)

        with (
            patch(
                "telegram_share_bot.handlers.prepare.get_direct_stream",
                AsyncMock(side_effect=timed_out),
            ),
            patch("telegram_share_bot.handlers.prepare.download_media") as download,
        ):
            await _prepare_inline_media(
                context,
                inline_message_id="audio-discovery-timeout",
                url="https://x.com/example/status/timeout",
                result_id="audio-discovery-timeout-result",
                user_id=42,
                media_format=MediaFormat.AUDIO,
            )

        download.assert_not_called()
        self.assertIn(
            "audio-discovery-timeout-result",
            context.application.bot_data["pending_inline"],
        )

    async def test_direct_audio_stream_fallback_to_download_when_telegram_fails(self) -> None:
        url = "https://x.com/example/status/67890"
        context = MagicMock()
        context.application.bot_data = {
            "settings": self.settings,
            "media_cache": self.cache,
        }
        context.bot.edit_message_media = AsyncMock()
        context.bot.edit_message_text = AsyncMock()

        mock_stream = DirectMediaStream(
            direct_url="https://video.twimg.com/failed.m4a",
            title="Fallback Audio",
            kind=MediaKind.AUDIO,
            duration=15,
        )

        work_dir = Path(self.temp_dir.name) / "work3"
        work_dir.mkdir(parents=True, exist_ok=True)
        fresh_media = DownloadedMedia(
            path=work_dir / "fallback_audio.m4a",
            title="Fallback Audio",
            kind=MediaKind.AUDIO,
            duration=15,
        )
        fresh_media.path.write_bytes(b"dummy")

        stream_mock = AsyncMock(return_value=mock_stream)
        download_mock = AsyncMock(return_value=fresh_media)
        upload_mock = AsyncMock(
            return_value=("LOCAL_FALLBACK_FILE_ID", "Fallback Audio", MediaKind.AUDIO, None)
        )
        with (
            patch("telegram_share_bot.handlers.prepare.get_direct_stream", stream_mock),
            patch(
                "telegram_share_bot.handlers.prepare._upload_direct_url_for_file_id",
                AsyncMock(return_value=None),  # Direct upload failed
            ),
            patch("telegram_share_bot.handlers.prepare.download_media", download_mock),
            patch("telegram_share_bot.handlers.prepare._upload_for_file_id", upload_mock),
        ):
            await _prepare_inline_media(
                context,
                inline_message_id="msg_fallback",
                url=url,
                result_id="res_fallback",
                media_format=MediaFormat.AUDIO,
            )

            context.bot.edit_message_media.assert_awaited_once()
            cached = await self.cache.get(url, media_format=MediaFormat.AUDIO)
            self.assertIsNotNone(cached)
            assert cached is not None
            self.assertEqual(cached.file_id, "LOCAL_FALLBACK_FILE_ID")

    async def test_inline_prepare_handles_network_error_on_upload(self) -> None:
        url = "https://www.youtube.com/watch?v=dQw4w9WgXcQ"
        context = MagicMock()
        context.application.bot_data = {
            "settings": self.settings,
            "media_cache": self.cache,
            "inline_prepare_tasks": {},
            "cancelled_inline": set(),
        }
        context.bot.edit_message_media = AsyncMock()
        context.bot.edit_message_text = AsyncMock()

        work_dir = Path(self.temp_dir.name) / "work_net"
        work_dir.mkdir(parents=True, exist_ok=True)
        fresh_media = DownloadedMedia(
            path=work_dir / "video.mp4",
            title="Net Fail",
            kind=MediaKind.VIDEO,
            duration=10,
            width=1920,
            height=1080,
        )
        fresh_media.path.write_bytes(b"dummy")

        read_error = NetworkError("httpx.ReadError: private marker")
        read_error.__cause__ = httpx.ReadError("private marker")
        with (
            self.assertLogs("telegram_share_bot.handlers", level="INFO") as logs,
            patch(
                "telegram_share_bot.handlers.prepare.get_direct_stream",
                AsyncMock(return_value=None),
            ),
            patch(
                "telegram_share_bot.handlers.prepare.download_media",
                AsyncMock(return_value=fresh_media),
            ),
            patch(
                "telegram_share_bot.handlers.prepare._upload_for_file_id",
                AsyncMock(side_effect=read_error),
            ),
        ):
            await _prepare_inline_media(
                context,
                inline_message_id="msg_net",
                url=url,
                result_id="res_net",
            )

        failures = [record for record in logs.records if "stage=failed" in record.getMessage()]
        self.assertEqual(len(failures), 1)
        self.assertEqual(failures[0].levelname, "WARNING")
        self.assertIn("failure=upload_network", failures[0].getMessage())
        self.assertFalse(failures[0].exc_info)
        self.assertNotIn("private marker", " ".join(logs.output))
        context.bot.edit_message_media.assert_not_awaited()
        edit_calls = context.bot.edit_message_text.await_args_list
        self.assertTrue(edit_calls)
        last_text = edit_calls[-1].kwargs.get("text") or ""
        self.assertEqual(last_text, strings.INLINE_CHOSEN_UPLOAD_FAILED)

    async def test_send_media_retries_transient_network_error(self) -> None:
        from telegram_share_bot.handlers import _send_media_to_chat
        from telegram_share_bot.handlers.trace import _SendTrace

        work_dir = Path(self.temp_dir.name) / "work_retry"
        work_dir.mkdir(parents=True, exist_ok=True)
        media = DownloadedMedia(
            path=work_dir / "video.mp4",
            title="Retry",
            kind=MediaKind.VIDEO,
            duration=5,
            width=1920,
            height=1080,
        )
        media.path.write_bytes(b"video-bytes")

        context = MagicMock()
        context.application.bot_data = {"settings": self.settings}
        ok_msg = MagicMock(
            animation=None,
            video=MagicMock(file_id="OK_AFTER_RETRY", width=1920, height=1080),
        )
        context.bot.send_video = AsyncMock(side_effect=[NetworkError("httpx.ReadError: "), ok_msg])

        trace = _SendTrace("retry-test", "direct", MediaFormat.VIDEO, None, "youtube")
        with (
            patch("telegram_share_bot.handlers.delivery.asyncio.sleep", AsyncMock()),
            self.assertLogs("telegram_share_bot.handlers", level="INFO") as logs,
        ):
            result = await _send_media_to_chat(
                context,
                chat_id=self.settings.storage_chat_id,
                media=media,
                settings=self.settings,
                force_storage_caption=True,
                trace=trace,
            )

        self.assertTrue(any("op=retry-test stage=upload attempt=1/" in s for s in logs.output))
        self.assertEqual(result, ok_msg)
        self.assertEqual(context.bot.send_video.await_count, 2)


if __name__ == "__main__":
    unittest.main()

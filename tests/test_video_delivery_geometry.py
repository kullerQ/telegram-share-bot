"""Display geometry is explicit, validated, and retained across Telegram sends."""

from __future__ import annotations

import asyncio
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from telegram.constants import ChatType
from telegram.error import BadRequest, NetworkError, TelegramError, TimedOut

from telegram_share_bot import strings
from telegram_share_bot.config import Settings
from telegram_share_bot.handlers.delivery import (
    _input_media,
    _send_cached_media_to_chat,
    _send_media_to_chat,
    _upload_for_file_id,
)
from telegram_share_bot.handlers.direct import (
    _edit_direct_status,
    _run_direct_download,
    video_command,
)
from telegram_share_bot.handlers.inline import chosen_inline_result
from telegram_share_bot.handlers.preferences import _RenderedCaption
from telegram_share_bot.handlers.prepare import _prepare_inline_media
from telegram_share_bot.handlers.state import (
    _active_inline_map,
    _pending_map,
    _user_download_counts,
)
from telegram_share_bot.handlers.trace import _SendTrace
from telegram_share_bot.media.models import (
    DownloadedMedia,
    MediaFormat,
    MediaKind,
    VideoMetadataError,
)
from telegram_share_bot.media.work import MediaWorkSupervisor
from telegram_share_bot.monitoring import History
from telegram_share_bot.storage.media_cache import CachedMedia, MediaCache
from telegram_share_bot.storage.user_settings import UserSharingSettings


def _message(kind: MediaKind, width: object = 720, height: object = 1280, file_id: str = "good"):
    visual = SimpleNamespace(width=width, height=height, file_id=file_id)
    return SimpleNamespace(
        video=visual if kind is MediaKind.VIDEO else None,
        animation=visual if kind is MediaKind.ANIMATION else None,
        audio=None,
        document=None,
        message_id=123,
    )


class TestVideoDeliveryGeometry(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.settings = Settings(
            bot_token="test:token",
            storage_chat_id=1,
            max_file_bytes=1024,
            download_timeout_seconds=10,
            download_dir=self.root / "downloads",
            cache_db_path=self.root / "cache.db",
            delete_storage_messages=True,
            allow_public=True,
            download_cooldown_seconds=0,
        )
        self.cache = MediaCache(self.settings.cache_db_path)
        self.context = MagicMock()
        self.context.application.bot_data = {"settings": self.settings, "media_cache": self.cache}
        self.context.bot.delete_message = AsyncMock()
        self.context.bot.edit_message_media = AsyncMock()
        self.context.bot.edit_message_text = AsyncMock()
        self.context.bot.send_video = AsyncMock(return_value=_message(MediaKind.VIDEO))
        self.context.bot.send_animation = AsyncMock(return_value=_message(MediaKind.ANIMATION))
        work = self.root / "media"
        work.mkdir()
        path = work / "video.mp4"
        path.write_bytes(b"original video bytes")
        self.media = DownloadedMedia(path, "Title", MediaKind.VIDEO, 12, 720, 1280)
        self.url = "https://www.tiktok.com/@example/video/123"
        self.preferences = UserSharingSettings()

    async def asyncTearDown(self) -> None:
        self.temp.cleanup()

    def _command_update(self, status: object, url: str | None = None) -> MagicMock:
        message = MagicMock(
            text=f"/video {url or self.url}", chat_id=1, reply_text=AsyncMock(return_value=status)
        )
        return MagicMock(
            effective_message=message,
            effective_chat=MagicMock(type=ChatType.PRIVATE),
            effective_user=MagicMock(id=42),
        )

    async def _assert_capacity_released(self, supervisor: MediaWorkSupervisor) -> None:
        from telegram_share_bot.handlers.state import _user_download_counts

        self.assertNotIn(42, _user_download_counts(self.context))
        lease = await supervisor.try_acquire(10)
        self.assertIsNotNone(lease)
        await lease.release()

    async def test_success_and_failure_snapshots_survive_cleanup(self) -> None:
        history = History(self.root / "monitoring.db")
        self.context.application.bot_data["history"] = history

        async def reject(**kwargs):
            try:
                raise TimeoutError("sensitive exception")
            except TimeoutError as cause:
                raise BadRequest("private rejection") from cause

        for fail in (True, False):
            self.media.path.parent.mkdir(exist_ok=True)
            self.media.path.write_bytes(b"fixture")
            self.context.bot.send_video.side_effect = reject if fail else None
            with patch(
                "telegram_share_bot.handlers.direct.download_media", return_value=self.media
            ):
                await video_command(
                    self._command_update(AsyncMock(), self.url + "?sig=private"), self.context
                )
            self.assertFalse(self.media.path.exists())
            history.flush()
            event = history.search()[0]
            text = history.diagnostic_report(event.op)
            self.assertIn("resolution=720x1280", text)
            self.assertIn("File upload attempts: 1", text)
            self.assertNotIn("sensitive", text)
            self.assertNotIn("private", text)
            self.assertNotIn("Title", text)
            self.assertNotIn(self.settings.bot_token, text)
            if fail:
                self.assertIn("Exception: BadRequest", text)
                self.assertIn("Cause: TimeoutError", text)
                self.assertIn("telegram_share_bot.handlers.delivery:", text)
            else:
                self.assertIn("Status: complete", text)
                self.assertNotIn("FAILURE", text)

    async def test_video_command_delivers_once_despite_failing_progress_edits(self) -> None:
        supervisor = MediaWorkSupervisor(1)
        self.context.application.bot_data["media_work_supervisor"] = supervisor
        errors = (
            BadRequest("synthetic edit rejection"),
            NetworkError("synthetic connection error"),
            TelegramError("synthetic edit failure"),
        )
        for index, error in enumerate(errors):
            with self.subTest(error=type(error).__name__):
                self.media.path.parent.mkdir(exist_ok=True)
                self.media.path.write_bytes(b"fixture")
                self.context.bot.send_video.reset_mock()
                status = MagicMock(edit_text=AsyncMock(side_effect=error), delete=AsyncMock())

                async def download(**kwargs: object) -> DownloadedMedia:
                    await asyncio.to_thread(kwargs["on_optimizing"])
                    await asyncio.to_thread(kwargs["on_normalizing"])
                    return self.media

                url = f"{self.url}{index}"
                with patch(
                    "telegram_share_bot.handlers.direct.download_media",
                    AsyncMock(side_effect=download),
                ):
                    await video_command(self._command_update(status, url), self.context)
                self.context.bot.send_video.assert_awaited_once()
                status.delete.assert_awaited_once()
                self.assertGreaterEqual(status.edit_text.await_count, 4)
                self.assertIsNotNone(await self.cache.get_preferred_video(url))
                self.assertFalse(self.media.path.exists())
                await self._assert_capacity_released(supervisor)

    async def test_video_command_task_cancellation_during_progress_releases_capacity(self) -> None:
        supervisor = MediaWorkSupervisor(1)
        self.context.application.bot_data["media_work_supervisor"] = supervisor
        entered = asyncio.Event()

        async def pending_edit(text: str) -> None:
            if text == strings.DIRECT_DOWNLOADING:
                raise NetworkError("synthetic progress failure")
            entered.set()
            await asyncio.Event().wait()

        status = MagicMock(edit_text=AsyncMock(side_effect=pending_edit), delete=AsyncMock())
        with patch("telegram_share_bot.handlers.direct.download_media",
                   AsyncMock(return_value=self.media)) as download:
            task = asyncio.create_task(video_command(self._command_update(status), self.context))
            await asyncio.wait_for(entered.wait(), timeout=1)
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
        download.assert_awaited_once()
        self.assertFalse(self.media.path.exists())
        self.context.bot.send_video.assert_not_awaited()
        await self._assert_capacity_released(supervisor)

    async def test_final_status_edits_still_report_telegram_errors(self) -> None:
        status = MagicMock(edit_text=AsyncMock(side_effect=NetworkError("synthetic failure")))
        with self.assertRaises(NetworkError):
            await _edit_direct_status(status, strings.DIRECT_UPLOAD_FAILED)

    async def test_fresh_and_cached_video_and_animation_keep_portrait_geometry(self) -> None:
        for kind in (MediaKind.VIDEO, MediaKind.ANIMATION):
            with self.subTest(kind=kind):
                sender = (
                    self.context.bot.send_video
                    if kind is MediaKind.VIDEO
                    else self.context.bot.send_animation
                )
                media = DownloadedMedia(self.media.path, "Title", kind, 12, 720, 1280)
                await _send_media_to_chat(self.context, 1, media, self.settings)
                self.assertEqual(sender.await_args.kwargs["width"], 720)
                self.assertEqual(sender.await_args.kwargs["height"], 1280)
                cached = CachedMedia(self.url, "good", kind, "Title", 12, 1280, 720)
                await _send_cached_media_to_chat(self.context, 1, cached)
                self.assertEqual(sender.await_args.kwargs["width"], 720)
                self.assertEqual(sender.await_args.kwargs["height"], 1280)
                inline = _input_media(
                    "good", "Title", kind, caption=_RenderedCaption(None), width=720, height=1280
                )
                self.assertEqual((inline.width, inline.height), (720, 1280))
        self.assertEqual(self.media.path.read_bytes(), b"original video bytes")

    async def test_invalid_server_geometry_is_not_retried_or_kept(self) -> None:
        for width, height in ((0, 0), (720, 720), (None, 1280), (True, 1280)):
            with self.subTest(width=width, height=height):
                self.context.bot.send_video.reset_mock()
                self.context.bot.delete_message.reset_mock()
                self.context.bot.send_video.return_value = _message(MediaKind.VIDEO, width, height)
                with self.assertRaises(VideoMetadataError) as caught:
                    await _send_media_to_chat(self.context, 1, self.media, self.settings)
                self.assertTrue(caught.exception.retryable)
                self.context.bot.send_video.assert_awaited_once()
                self.context.bot.delete_message.assert_awaited_once_with(chat_id=1, message_id=123)

    async def test_missing_local_dimensions_fail_before_upload(self) -> None:
        media = DownloadedMedia(self.media.path, "Title", MediaKind.VIDEO, 12)
        with self.assertRaises(VideoMetadataError):
            await _send_media_to_chat(self.context, 1, media, self.settings)
        self.context.bot.send_video.assert_not_awaited()

    async def test_scaled_server_dimensions_preserve_shape_and_storage_geometry(self) -> None:
        self.context.bot.send_video.return_value = _message(MediaKind.VIDEO, 360, 640)
        result = await _upload_for_file_id(self.context, self.settings, self.media)
        self.assertEqual(result, ("good", "Title", MediaKind.VIDEO, 1280))
        self.context.bot.delete_message.assert_awaited_once()

    async def test_storage_cleanup_log_omits_telegram_identity_and_exception_text(self) -> None:
        self.context.bot.delete_message.side_effect = TelegramError("private caption")
        with self.assertLogs("telegram_share_bot.handlers", level="DEBUG") as logs:
            result = await _upload_for_file_id(self.context, self.settings, self.media)
        self.assertEqual(result[0], "good")
        output = "\n".join(logs.output)
        self.assertIn("Could not delete storage message", output)
        self.assertNotIn("123", output)
        self.assertNotIn("private caption", output)

    async def test_metadata_log_contains_operation_and_safe_dimensions(self) -> None:
        trace = _SendTrace("op-test", "direct", MediaFormat.VIDEO, None, "youtube")
        with self.assertLogs("telegram_share_bot.handlers", level="DEBUG") as logs:
            await _send_media_to_chat(self.context, 1, self.media, self.settings, trace=trace)
        text = "\n".join(logs.output)
        self.assertIn("op=op-test", text)
        self.assertIn("stage=video_metadata", text)
        self.assertIn("local_width=720 local_height=1280", text)
        self.assertIn("telegram_width=720 telegram_height=1280", text)
        self.assertNotIn(self.settings.bot_token, text)
        self.assertNotIn("Title", text)

    async def test_direct_bad_geometry_gets_feedback_and_no_cache_entry(self) -> None:
        self.context.bot.send_video.return_value = _message(MediaKind.VIDEO, 720, 720)
        status = MagicMock(edit_text=AsyncMock(), delete=AsyncMock())
        with patch(
            "telegram_share_bot.handlers.direct.download_media", AsyncMock(return_value=self.media)
        ):
            await _run_direct_download(
                self.context,
                chat_id=42,
                user_id=42,
                url=self.url,
                custom_caption=None,
                time_range=None,
                status_message=status,
                preferences=self.preferences,
            )
        self.assertEqual(
            status.edit_text.await_args.args[0], strings.TELEGRAM_VIDEO_METADATA_FAILED
        )
        self.assertIsNone(await self.cache.get_preferred_video(self.url))
        self.context.bot.send_video.assert_awaited_once()

    async def test_bad_cached_geometry_evicts_and_refreshes_once(self) -> None:
        await self.cache.set(
            self.url,
            "bad",
            MediaKind.VIDEO,
            "Title",
            12,
            quality_policy="auto-best",
            video_width=720,
            video_height=1280,
        )
        self.context.bot.send_video.side_effect = [
            _message(MediaKind.VIDEO, 720, 720, "bad"),
            _message(MediaKind.VIDEO),
        ]
        status = MagicMock(edit_text=AsyncMock(), delete=AsyncMock())
        download = AsyncMock(return_value=self.media)
        with patch("telegram_share_bot.handlers.direct.download_media", download):
            await _run_direct_download(
                self.context,
                chat_id=42,
                user_id=42,
                url=self.url,
                custom_caption=None,
                time_range=None,
                status_message=status,
                preferences=self.preferences,
            )
        download.assert_awaited_once()
        self.assertEqual(self.context.bot.send_video.await_count, 2)
        cached = await self.cache.get_preferred_video(self.url)
        self.assertIsNotNone(cached)
        self.assertEqual(cached.file_id, "good")
        self.assertEqual((cached.video_width, cached.video_height), (720, 1280))

    async def test_inline_bad_metadata_preserves_retry_and_does_not_cache(self) -> None:
        self.context.bot.send_video.return_value = _message(MediaKind.VIDEO, 720, 720)
        with patch(
            "telegram_share_bot.handlers.prepare.download_media", AsyncMock(return_value=self.media)
        ):
            await _prepare_inline_media(
                self.context,
                inline_message_id="inline-test",
                user_id=42,
                result_id="result-test",
                url=self.url,
                preferences=self.preferences,
            )
        self.context.bot.edit_message_media.assert_not_awaited()
        error = self.context.bot.edit_message_text.await_args.kwargs
        self.assertEqual(error["text"], strings.TELEGRAM_VIDEO_METADATA_FAILED)
        self.assertEqual(
            error["reply_markup"].inline_keyboard[0][0].text, strings.INLINE_RETRY_BUTTON
        )
        self.assertIsNone(await self.cache.get_preferred_video(self.url))

    async def test_fresh_then_cached_inline_keeps_identical_geometry(self) -> None:
        history = History(self.root / "monitoring.db")
        self.context.application.bot_data["history"] = history
        download = AsyncMock(return_value=self.media)
        with patch("telegram_share_bot.handlers.prepare.download_media", download):
            for inline_id in ("first", "second"):
                await _prepare_inline_media(
                    self.context,
                    inline_message_id=inline_id,
                    user_id=42,
                    result_id=inline_id,
                    url=self.url,
                    preferences=self.preferences,
                )
                sent = self.context.bot.edit_message_media.await_args.kwargs["media"]
                self.assertEqual((sent.width, sent.height), (720, 1280))
                history.flush()
                report = history.diagnostic_report(history.search()[0].op)
                self.assertIn("resolution=720x1280", report)
                self.assertIn("Cache: miss" if inline_id == "first" else "Cache: hit", report)
                self.assertNotIn("Title", report)
                self.assertNotIn("inline-test", report)
        download.assert_awaited_once()
        self.context.bot.send_video.assert_awaited_once()


    async def _assert_resources_released(self, supervisor: MediaWorkSupervisor) -> None:
        self.assertFalse(self.media.path.exists())
        self.assertNotIn(42, _user_download_counts(self.context))
        lease = await supervisor.try_acquire(10)
        self.assertIsNotNone(lease)
        await lease.release()

    async def test_rejected_upload_is_attempted_once_for_every_media_kind(self) -> None:
        for kind, method in ((MediaKind.VIDEO, "send_video"),
                             (MediaKind.ANIMATION, "send_animation"),
                             (MediaKind.AUDIO, "send_audio"),
                             (MediaKind.DOCUMENT, "send_document")):
            with self.subTest(kind=kind):
                sender = AsyncMock(side_effect=BadRequest("synthetic rejection"))
                setattr(self.context.bot, method, sender)
                media = DownloadedMedia(self.media.path, "Title", kind, 12, 720, 1280)
                with patch(
                    "telegram_share_bot.handlers.delivery.asyncio.sleep", AsyncMock()
                ) as sleep:
                    with self.assertRaises(BadRequest):
                        await _send_media_to_chat(self.context, 1, media, self.settings)
                sender.assert_awaited_once()
                sleep.assert_not_awaited()

    async def test_uncertain_timeout_keeps_existing_retry_behavior(self) -> None:
        sent = _message(MediaKind.VIDEO)
        self.context.bot.send_video.side_effect = [TimedOut(), sent]
        with patch("telegram_share_bot.handlers.delivery.asyncio.sleep", AsyncMock()) as sleep:
            result = await _send_media_to_chat(self.context, 1, self.media, self.settings)
        self.assertIs(result, sent)
        self.assertEqual(self.context.bot.send_video.await_count, 2)
        sleep.assert_awaited_once()

    async def test_video_command_rejection_releases_resources_without_caching(self) -> None:
        supervisor = MediaWorkSupervisor(1)
        self.context.application.bot_data["media_work_supervisor"] = supervisor
        self.context.bot.send_video.side_effect = BadRequest("synthetic rejection")
        status = MagicMock(
            edit_text=AsyncMock(
                side_effect=[BadRequest("synthetic progress rejection"), None, None]
            ),
            delete=AsyncMock(),
        )
        message = MagicMock(text=f"/video {self.url}", chat_id=1,
                            reply_text=AsyncMock(return_value=status))
        update = MagicMock(effective_message=message,
                           effective_chat=MagicMock(type=ChatType.PRIVATE),
                           effective_user=MagicMock(id=42))
        with (
            patch("telegram_share_bot.handlers.direct.download_media",
                  AsyncMock(return_value=self.media)),
            patch("telegram_share_bot.handlers.delivery.asyncio.sleep", AsyncMock()) as sleep,
            self.assertLogs("telegram_share_bot.handlers", level="INFO") as logs,
        ):
            await video_command(update, self.context)
        self.context.bot.send_video.assert_awaited_once()
        sleep.assert_not_awaited()
        status.edit_text.assert_awaited_with(strings.DIRECT_UPLOAD_REJECTED)
        status.delete.assert_not_awaited()
        self.assertTrue(any("failure=upload_rejected" in line for line in logs.output))
        self.assertIsNone(await self.cache.get_preferred_video(self.url))
        await self._assert_resources_released(supervisor)

    async def test_chosen_inline_upload_rejection_is_terminal_and_releases_resources(self) -> None:
        supervisor = MediaWorkSupervisor(1)
        self.context.application.bot_data["media_work_supervisor"] = supervisor
        self.context.bot.send_video.side_effect = BadRequest("synthetic rejection")
        chosen = MagicMock(inline_message_id="inline-rejected", result_id="video:rejected",
                           query=self.url, from_user=MagicMock(id=42))
        with (
            patch("telegram_share_bot.handlers.prepare.download_media",
                  AsyncMock(return_value=self.media)),
            patch("telegram_share_bot.handlers.delivery.asyncio.sleep", AsyncMock()) as sleep,
        ):
            await chosen_inline_result(MagicMock(chosen_inline_result=chosen), self.context)
            task = _active_inline_map(self.context)["inline-rejected"].task
            await task
        self.context.bot.send_video.assert_awaited_once()
        sleep.assert_not_awaited()
        self.context.bot.edit_message_media.assert_not_awaited()
        final = self.context.bot.edit_message_text.await_args.kwargs
        self.assertEqual(final["text"], strings.INLINE_CHOSEN_UPLOAD_REJECTED)
        self.assertEqual(final["reply_markup"].inline_keyboard, ())
        self.assertNotIn("video:rejected", _pending_map(self.context))
        self.assertNotIn("inline-rejected", _active_inline_map(self.context))
        self.assertIsNone(await self.cache.get_preferred_video(self.url))
        await self._assert_resources_released(supervisor)
        await asyncio.sleep(0)

    async def test_chosen_inline_transient_upload_retries_then_completes(self) -> None:
        supervisor = MediaWorkSupervisor(1)
        self.context.application.bot_data["media_work_supervisor"] = supervisor
        self.context.bot.send_video.side_effect = [
            NetworkError("synthetic temporary failure"), _message(MediaKind.VIDEO)
        ]
        chosen = MagicMock(inline_message_id="inline-transient", result_id="video:transient",
                           query=self.url, from_user=MagicMock(id=42))
        with (
            patch("telegram_share_bot.handlers.prepare.download_media",
                  AsyncMock(return_value=self.media)),
            patch("telegram_share_bot.handlers.delivery.asyncio.sleep", AsyncMock()) as sleep,
        ):
            await chosen_inline_result(MagicMock(chosen_inline_result=chosen), self.context)
            await _active_inline_map(self.context)["inline-transient"].task
        self.assertEqual(self.context.bot.send_video.await_count, 2)
        sleep.assert_awaited_once()
        self.context.bot.edit_message_media.assert_awaited_once()
        self.assertIsNotNone(await self.cache.get_preferred_video(self.url))
        self.assertNotIn("video:transient", _pending_map(self.context))
        self.assertNotIn("inline-transient", _active_inline_map(self.context))
        await self._assert_resources_released(supervisor)
        await asyncio.sleep(0)

    async def test_final_inline_edit_rejection_keeps_existing_cache_and_retry_state(self) -> None:
        self.context.bot.edit_message_media.side_effect = BadRequest("synthetic edit rejection")
        with patch("telegram_share_bot.handlers.prepare.download_media",
                   AsyncMock(return_value=self.media)):
            await _prepare_inline_media(
                self.context, inline_message_id="inline-final-edit", url=self.url,
                result_id="video:final-edit", user_id=42,
            )
        self.context.bot.send_video.assert_awaited_once()
        self.context.bot.edit_message_media.assert_awaited_once()
        self.assertIsNotNone(await self.cache.get_preferred_video(self.url))
        self.assertIn("video:final-edit", _pending_map(self.context))
        keyboard = self.context.bot.edit_message_text.await_args.kwargs["reply_markup"]
        self.assertTrue(any(button.callback_data == "retry:video:final-edit"
                            for row in keyboard.inline_keyboard for button in row))
        self.assertFalse(self.media.path.exists())

    async def test_deleted_inline_progress_skips_upload_and_cleans_up(self) -> None:
        self.context.bot.edit_message_text.side_effect = [
            None, BadRequest("Message to edit not found")
        ]
        with patch("telegram_share_bot.handlers.prepare.download_media", return_value=self.media):
            await _prepare_inline_media(
                self.context, inline_message_id="gone", url=self.url, result_id="gone", user_id=42
            )
        self.context.bot.send_video.assert_not_awaited()
        self.context.bot.edit_message_media.assert_not_awaited()
        self.assertNotIn("gone", _pending_map(self.context))
        self.assertFalse(self.media.path.exists())

    async def test_missing_final_inline_target_preserves_fresh_and_cached_media(self) -> None:
        self.context.bot.edit_message_media.side_effect = [
            BadRequest("MESSAGE_ID_INVALID"), BadRequest("message not found")
        ]
        with (
            patch("telegram_share_bot.handlers.prepare.download_media", return_value=self.media),
            self.assertLogs("telegram_share_bot.handlers", level="INFO") as logs,
        ):
            for key in ("fresh", "cached"):
                await _prepare_inline_media(
                    self.context, inline_message_id=key, url=self.url, result_id=key, user_id=42
                )
                self.assertNotIn(key, _pending_map(self.context))
                self.assertIsNotNone(await self.cache.get_preferred_video(self.url))
        self.context.bot.send_video.assert_awaited_once()
        self.assertEqual(self.context.bot.edit_message_text.await_count, 2)
        self.assertEqual(self.context.bot.edit_message_media.await_count, 2)
        self.assertEqual(" ".join(logs.output).count("failure=inline_message_unavailable"), 2)
        self.assertNotIn("upload_network", " ".join(logs.output))

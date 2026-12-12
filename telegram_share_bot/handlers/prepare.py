"""Telegram command and inline-query handlers."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time
from typing import Any
from uuid import uuid4

from telegram import InlineKeyboardMarkup
from telegram.error import BadRequest, NetworkError, TelegramError, TimedOut
from telegram.ext import ContextTypes

from telegram_share_bot import strings
from telegram_share_bot.media.direct import get_direct_stream
from telegram_share_bot.media.duration import ensure_full_media_duration
from telegram_share_bot.media.jobs import cleanup_media, download_media
from telegram_share_bot.media.models import (
    DownloadedMedia,
    DownloadError,
    MediaFormat,
    TimeRange,
    VideoQualityPolicy,
)
from telegram_share_bot.media.work import MediaWorkLease
from telegram_share_bot.platforms.icons import provider_for_log
from telegram_share_bot.platforms.urls import safe_url_for_log
from telegram_share_bot.storage.user_settings import (
    UserSharingSettings,
)

from .delivery import (
    _cancel_keyboard,
    _edit_inline_text,
    _inline_message_missing,
    _input_media,
    _retry_keyboard,
    _upload_direct_url_for_file_id,
    _upload_for_file_id,
    is_invalid_cached_file_id_error,
)
from .preferences import _resolve_user_caption, _user_preferences
from .state import (
    _EMPTY_KEYBOARD,
    ActiveInlineRequest,
    _acquire_download_slot,
    _cache,
    _cache_quality_policy,
    _cancelled_set,
    _finalize_inline_request,
    _pending_map,
    _release_user_download_slot,
    _settings,
    _store_pending_url,
    _task_map,
    _x_snapshot,
)
from .trace import _download_failure_category, _SendTrace

logger = logging.getLogger("telegram_share_bot.handlers")


async def _prepare_inline_media(
    context: ContextTypes.DEFAULT_TYPE,
    *,
    inline_message_id: str,
    url: str,
    result_id: str,
    user_id: int | None = None,
    custom_caption: str | None = None,
    time_range: TimeRange | None = None,
    media_format: MediaFormat = MediaFormat.VIDEO,
    quality_policy: VideoQualityPolicy = VideoQualityPolicy.AUTO,
    preferences: UserSharingSettings | None = None,
    active_request: ActiveInlineRequest | None = None,
) -> None:
    settings = _settings(context)
    if preferences is None:
        preferences = await _user_preferences(context, user_id)
    cache = _cache(context)
    cache_quality = _cache_quality_policy(media_format, quality_policy)
    display_url = safe_url_for_log(url)
    media: DownloadedMedia | None = None
    work_lease: MediaWorkLease | None = None
    keep_pending_for_retry = False
    trace = _SendTrace(uuid4().hex[:12], "inline", media_format, time_range, provider_for_log(url))
    trace.history = context.application.bot_data.get("history")
    trace.diagnostic.configure(settings, quality_policy, time_range)
    trace.event("start", source_url=url)

    missing = False

    async def edit_status(text: str, reply_markup: InlineKeyboardMarkup) -> None:
        nonlocal missing
        if not missing:
            if not await _edit_inline_text(context, inline_message_id, text, reply_markup):
                missing = True

    def register_worker(worker: asyncio.Task[Any]) -> None:
        if active_request is not None:
            active_request.lease.track_worker(context, worker)

    async def keep_cached_entry_and_offer_retry(failure: str) -> None:
        nonlocal keep_pending_for_retry
        trace.event("cache_send_failed", failure=failure, level=logging.WARNING)
        trace.cache_outcome = "preserved"
        keep_pending_for_retry = True
        _store_pending_url(
            context,
            result_id,
            url,
            custom_caption=custom_caption,
            time_range=time_range,
            media_format=media_format,
            quality_policy=quality_policy,
            preferences=preferences,
            owner_user_id=user_id,
        )
        await edit_status(
            strings.INLINE_CHOSEN_CACHED_SEND_FAILED,
            reply_markup=_retry_keyboard(result_id, time_range, media_format),
        )

    try:
        post = None
        if media_format in (MediaFormat.POST, MediaFormat.PHOTO):
            trace.event("post_lookup")
            post = await _x_snapshot(context, url, media_format, preferences)
            trace.diagnostic.post(post)
            cache_quality = post.key
        # 1. Attempt instant send from cache
        cached = (
            await cache.get_preferred_video(
                url, time_range=time_range, quality_policy=cache_quality
            )
            if media_format is MediaFormat.VIDEO
            else await cache.get(
                url, time_range=time_range, media_format=media_format, quality_policy=cache_quality
            )
        )
        if cached is not None:
            trace.cache_outcome = "hit"
            trace.event("cached_delivery")
            trace.describe_remote(cached)
            try:
                if inline_message_id in _cancelled_set(context):
                    return
                caption = _resolve_user_caption(
                    preferences,
                    settings,
                    media_title=cached.title,
                    original_url=url,
                    custom_caption=custom_caption,
                )
                await context.bot.edit_message_media(
                    media=_input_media(
                        cached.file_id, cached.title, cached.kind, caption=caption,
                        width=cached.video_width, height=cached.video_height,
                    ),
                    inline_message_id=inline_message_id,
                    reply_markup=_EMPTY_KEYBOARD,
                )
                trace.event("complete")
                return
            except BadRequest as exc:
                if _inline_message_missing(exc):
                    missing = True
                    return
                if not is_invalid_cached_file_id_error(exc):
                    await keep_cached_entry_and_offer_retry("bad_request")
                    return
                trace.event("cache_fallback", failure="invalid_file_id", level=logging.WARNING)
                removed = await cache.evict_entry(cached)
                trace.cache_outcome = "evicted" if removed else "changed"
            except NetworkError:
                await keep_cached_entry_and_offer_retry("network")
                return
            except TelegramError:
                await keep_cached_entry_and_offer_retry("telegram_error")
                return
            except Exception:
                await keep_cached_entry_and_offer_retry("unexpected")
                return

        # 2. Cache miss or fallback to download pipeline
        if inline_message_id in _cancelled_set(context):
            return
        # The chosen article already contains the checking status and Cancel button.
        # Try direct URL import via Telegram first (fastest, zero local upload bandwidth).
        # Skip for clips — that path would send the whole video.
        queue_started_at = time.monotonic()
        trace.event("queued")
        work_lease = await _acquire_download_slot(context, settings.download_timeout_seconds)
        trace.event("preparing")
        if time.monotonic() - queue_started_at >= 0.1:
            trace.event("queue", stage_started_at=queue_started_at)
        if (
            time_range is None
            and media_format is MediaFormat.AUDIO
            and not settings.normalize_quiet_audio
            and settings.http_proxy is None
        ):
            discovery_started_at = time.monotonic()
            direct_stream = await get_direct_stream(
                url=url,
                max_file_bytes=settings.max_file_bytes,
                timeout_seconds=min(15, settings.download_timeout_seconds),
                allowed_hosts=settings.allowed_media_hosts,
                media_format=media_format,
                https_only=settings.https_only,
                work_lease=work_lease,
                on_worker_registered=register_worker,
            )
            trace.event("discovery", stage_started_at=discovery_started_at)
            if direct_stream is not None:
                trace.event("telegram_url_import")
                trace.describe_remote(direct_stream)
                ensure_full_media_duration(
                    direct_stream.duration, settings.max_media_duration_seconds
                )
                if inline_message_id in _cancelled_set(context):
                    return
                await edit_status(
                    strings.INLINE_UPLOADING.format(url=display_url),
                    reply_markup=_cancel_keyboard(result_id),
                )
                if missing:
                    return
                file_id_info = await _upload_direct_url_for_file_id(
                    context, settings, direct_stream
                )
                if file_id_info is not None:
                    file_id, title, kind = file_id_info
                    await cache.set(
                        url=url,
                        file_id=file_id,
                        kind=kind,
                        title=title,
                        duration=direct_stream.duration,
                        time_range=None,
                        media_format=media_format,
                        quality_policy=cache_quality,
                    )
                    if inline_message_id in _cancelled_set(context):
                        return
                    caption = _resolve_user_caption(
                        preferences,
                        settings,
                        media_title=title,
                        original_url=url,
                        custom_caption=custom_caption,
                    )
                    await context.bot.edit_message_media(
                        media=_input_media(file_id, title, kind, caption=caption),
                        inline_message_id=inline_message_id,
                        reply_markup=_EMPTY_KEYBOARD,
                    )
                    trace.cache_outcome = "direct_url"
                    trace.event("complete")
                    return
                trace.event("direct_url_fallback", failure="telegram_fetch")

        await edit_status(
            strings.INLINE_DOWNLOADING.format(url=display_url),
            reply_markup=_cancel_keyboard(result_id),
        )
        if missing:
            return
        loop = asyncio.get_running_loop()

        def show_optimization_status(
            message: str = strings.OPTIMIZING_FOR_TELEGRAM,
        ) -> None:
            trace.event(
                "audio_analysis" if message == strings.CHECKING_AUDIO_VOLUME else "optimization"
            )
            future = asyncio.run_coroutine_threadsafe(
                edit_status(
                    strings.INLINE_PROGRESS.format(message=message, url=display_url),
                    reply_markup=_cancel_keyboard(result_id),
                ),
                loop,
            )
            with contextlib.suppress(Exception):
                future.result(timeout=5)

        if inline_message_id in _cancelled_set(context):
            return
        download_started_at = time.monotonic()
        trace.result = ""
        trace.event("downloading")
        media = await download_media(
            x_snapshot=post,
            diagnostics=trace.diagnostic if trace.history else None,
            url=url,
            download_dir=settings.download_dir,
            max_file_bytes=settings.max_file_bytes,
            timeout_seconds=settings.download_timeout_seconds,
            allowed_hosts=settings.allowed_media_hosts,
            https_only=settings.https_only,
            slideshow_slide_ms=settings.slideshow_slide_ms,
            slideshow_max_images=settings.slideshow_max_images,
            slideshow_images_loop=settings.slideshow_images_loop,
            time_range=time_range,
            media_format=media_format,
            quality_policy=quality_policy,
            max_estimated_download_seconds=settings.max_estimated_download_seconds,
            max_media_duration_seconds=settings.max_media_duration_seconds,
            normalize_quiet_audio=settings.normalize_quiet_audio,
            on_normalizing=lambda: show_optimization_status(strings.CHECKING_AUDIO_VOLUME),
            on_optimizing=show_optimization_status,
            work_lease=work_lease,
            on_worker_registered=register_worker,
        )
        trace.describe(media)
        trace.event("download", stage_started_at=download_started_at)
        if inline_message_id in _cancelled_set(context):
            return
        await edit_status(
            strings.INLINE_UPLOADING.format(url=display_url),
            reply_markup=_cancel_keyboard(result_id),
        )
        if missing:
            return
        trace.event("uploading")
        upload_started_at = time.monotonic()
        try:
            file_id, title, kind, video_height = await _upload_for_file_id(
                context, settings, media, trace=trace
            )
        except BadRequest:
            trace.event("failed", failure="upload_rejected", level=logging.WARNING)
            await edit_status(
                strings.INLINE_CHOSEN_UPLOAD_REJECTED,
                reply_markup=_EMPTY_KEYBOARD,
            )
            return
        trace.event("upload", stage_started_at=upload_started_at)
        await cache.set(
            url=url,
            file_id=file_id,
            kind=kind,
            title=title,
            duration=media.duration,
            time_range=time_range,
            media_format=media_format,
            quality_policy=cache_quality,
            video_height=video_height,
            video_width=media.width,
        )
        if inline_message_id in _cancelled_set(context):
            return
        caption = _resolve_user_caption(
            preferences,
            settings,
            media_title=title,
            original_url=url,
            custom_caption=custom_caption,
        )
        trace.event("inline_delivery")
        await context.bot.edit_message_media(
            media=_input_media(
                file_id, title, kind, caption=caption, width=media.width, height=media.height
            ),
            inline_message_id=inline_message_id,
            reply_markup=_EMPTY_KEYBOARD,
        )
        trace.event("complete")
    except asyncio.CancelledError:
        trace.event("cancelled")
        raise
    except DownloadError as exc:
        if inline_message_id in _cancelled_set(context):
            return
        trace.event("failed", failure=_download_failure_category(exc), level=logging.WARNING)
        keep_pending_for_retry = exc.retryable
        if keep_pending_for_retry:
            _store_pending_url(
                context,
                result_id,
                url,
                custom_caption=custom_caption,
                time_range=time_range,
                media_format=media_format,
                quality_policy=quality_policy,
                preferences=preferences,
                owner_user_id=user_id,
            )
        await edit_status(
            str(exc) or strings.INLINE_CHOSEN_DOWNLOAD_FAILED,
            reply_markup=(
                _retry_keyboard(result_id, time_range, media_format)
                if keep_pending_for_retry
                else _EMPTY_KEYBOARD
            ),
        )
    except (NetworkError, TimedOut) as exc:
        if inline_message_id in _cancelled_set(context):
            return
        if isinstance(exc, BadRequest):
            if _inline_message_missing(exc):
                missing = True
                return
            await keep_cached_entry_and_offer_retry("bad_request")
            return
        trace.event("failed", failure="upload_network", level=logging.WARNING)
        keep_pending_for_retry = True
        _store_pending_url(
            context,
            result_id,
            url,
            custom_caption=custom_caption,
            time_range=time_range,
            media_format=media_format,
            quality_policy=quality_policy,
            preferences=preferences,
            owner_user_id=user_id,
        )
        await edit_status(
            strings.INLINE_CHOSEN_UPLOAD_FAILED,
            reply_markup=_retry_keyboard(result_id, time_range, media_format),
        )
    except Exception:
        if inline_message_id in _cancelled_set(context):
            return
        trace.event("failed", failure="unexpected", level=logging.ERROR, exc_info=True)
        await edit_status(
            strings.INLINE_CHOSEN_PREPARE_FAILED,
            reply_markup=_EMPTY_KEYBOARD,
        )
    finally:
        if missing:
            trace.event("stopped", failure="inline_message_unavailable")
        elif not trace.finished:
            trace.event("cancelled")
        if missing or not keep_pending_for_retry:
            _pending_map(context).pop(result_id, None)
        if media is not None:
            try:
                await asyncio.to_thread(cleanup_media, media)
            except Exception:
                logger.warning("Inline media cleanup failed category=filesystem")
        try:
            if work_lease is not None:
                await work_lease.release()
        finally:
            if active_request is not None:
                await _finalize_inline_request(context, inline_message_id, active_request)
            else:
                _task_map(context).pop(inline_message_id, None)
                _cancelled_set(context).discard(inline_message_id)
                await _release_user_download_slot(context, user_id)

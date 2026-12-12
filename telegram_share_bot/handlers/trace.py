"""Structured send-operation tracing helpers."""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass, field

from telegram_share_bot import strings
from telegram_share_bot.media.models import (
    DownloadError,
    MediaFormat,
    TimeRange,
    VideoMetadataError,
    VideoUnavailableError,
)
from telegram_share_bot.platforms.urls import media_source_for_log

logger = logging.getLogger("telegram_share_bot.handlers")


@dataclass(slots=True)
class _SendTrace:
    operation_id: str
    route: str
    media_format: MediaFormat
    time_range: TimeRange | None
    provider: str
    started_at: float = field(default_factory=time.monotonic)
    cache_outcome: str = "miss"

    def event(
        self,
        stage: str,
        *,
        source_url: str | None = None,
        stage_started_at: float | None = None,
        failure: str = "none",
        level: int = logging.INFO,
        exc_info: bool = False,
        local_width: int | None = None,
        local_height: int | None = None,
        telegram_width: int | None = None,
        telegram_height: int | None = None,
    ) -> None:
        """Include only a sanitized source on the initial send event."""
        stage_seconds = (
            f"{time.monotonic() - stage_started_at:.1f}"
            if stage_started_at is not None
            else "-"
        )
        geometry = ""
        if local_width is not None or local_height is not None:
            geometry = (
                f" local_width={local_width} local_height={local_height}"
                f" telegram_width={telegram_width} telegram_height={telegram_height}"
            )
        logger.log(
            level,
            "send op=%s provider=%s route=%s format=%s scope=%s stage=%s elapsed_s=%.1f "
            "stage_s=%s cache=%s failure=%s%s",
            self.operation_id,
            self.provider,
            self.route,
            self.media_format.value,
            "clip" if self.time_range is not None else "full",
            stage,
            time.monotonic() - self.started_at,
            stage_seconds,
            self.cache_outcome,
            failure,
            geometry,
            exc_info=exc_info,
            extra={"media_source": media_source_for_log(source_url)} if source_url else None,
        )


def _download_failure_category(exc: DownloadError) -> str:
    """Classify expected failures without putting source text in logs."""
    message = str(exc)
    if isinstance(exc, VideoMetadataError):
        return "video_metadata"
    if isinstance(exc, VideoUnavailableError):
        return "no_video"
    if message == strings.AUDIO_UNAVAILABLE:
        return "no_audio"
    if message.startswith("Download timed out"):
        return "timeout"
    if message.startswith(("Media exceeds", "Clips longer")):
        return "duration_limit"
    if message.startswith(("File exceeds", "File is too large", "The best source quality")):
        return "size_limit"
    return "source_retryable" if exc.retryable else "source"

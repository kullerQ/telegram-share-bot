"""Structured send-operation tracing helpers."""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass, field

from telegram_share_bot import strings
from telegram_share_bot.diagnostics import Diagnostics
from telegram_share_bot.media.models import (
    DirectMediaStream,
    DownloadedMedia,
    DownloadError,
    MediaFormat,
    TimeRange,
    VideoMetadataError,
    VideoUnavailableError,
)
from telegram_share_bot.monitoring import ERRORS, TERMINAL, Event, History
from telegram_share_bot.platforms.urls import media_source_for_log, x_target
from telegram_share_bot.storage.media_cache import CachedMedia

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

    history: History | None = None
    diagnostic: Diagnostics = field(default_factory=Diagnostics)
    source: str = ""
    timeline: list[str] = field(default_factory=list)
    finished: bool = False
    result: str = ""

    def describe_remote(self, media: CachedMedia | DirectMediaStream) -> None:
        self.result = f"kind={media.kind.value}"
        if media.duration:
            self.result += f" duration_s={media.duration}"
        if isinstance(media, CachedMedia):
            if media.video_width and media.video_height:
                self.result += f" resolution={media.video_width}x{media.video_height}"
        elif media.size_bytes:
            self.result += f" bytes={media.size_bytes}"

    def describe(self, media: DownloadedMedia) -> None:
        fields = [f"kind={media.kind.value}"]
        suffix = media.path.suffix.lower()
        if suffix in {".mp4", ".m4a", ".mp3", ".webm", ".jpg", ".png", ".gif", ".ogg", ".mov"}:
            fields.append(f"container={suffix[1:]}")
        try:
            fields.append(f"bytes={media.path.stat().st_size}")
        except OSError:
            pass
        if media.width and media.height:
            fields.append(f"resolution={media.width}x{media.height}")
        if media.duration:
            fields.append(f"duration_s={media.duration}")
        self.result = " ".join(fields)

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
            f"{time.monotonic() - stage_started_at:.1f}" if stage_started_at is not None else "-"
        )
        terminal = stage in TERMINAL
        if self.finished:
            return
        self.finished = terminal
        if not terminal and stage != "start" and level == logging.INFO:
            level = logging.DEBUG
        geometry = ""
        if local_width is not None or local_height is not None:
            geometry = (
                f" local_width={local_width} local_height={local_height}"
                f" telegram_width={telegram_width} telegram_height={telegram_height}"
            )
        details = f"send op={self.operation_id} provider={self.provider} route={self.route} "
        details += f"format={self.media_format.value} scope={'clip' if self.time_range else 'full'}"
        details += f" stage={stage}"
        if stage != "start":
            details += (
                f" elapsed_s={time.monotonic() - self.started_at:.1f} cache={self.cache_outcome}"
            )
        if stage_started_at is not None:
            details += f" stage_s={stage_seconds}"
        if failure != "none":
            details += f" failure={failure}"
        if terminal and self.result:
            details += f" {self.result}"
        if source_url:
            self.source = media_source_for_log(source_url)[:512]
            if self.source.startswith(("https://", "http://")):
                target = x_target(source_url)
                if target and target[2]:
                    base = (
                        self.source
                        if "/status/" in self.source
                        else f"https://x.com/i/status/{target[0]}"
                    )
                    self.source = f"{base}/{target[1]}/{target[2]}"[:512]
        if self.history is not None:
            elapsed = time.monotonic() - self.started_at
            timing = f" ({stage_seconds}s)" if stage_started_at is not None else ""
            self.timeline.append(f"+{elapsed:.1f}s {stage}{timing}")
            diagnostic = ""
            if terminal:
                try:
                    current = self.history.activity()
                    active = sum(e.stage not in TERMINAL for e in current)
                    queued = sum(e.stage == "queued" for e in current)
                    diagnostic = self.diagnostic.finish(stage in ERRORS)
                    diagnostic += f"\nRecent active requests: {active} · queued: {queued}"
                except Exception:
                    logger.warning("Diagnostic snapshot unavailable")
            else:
                self.diagnostic.last_stage = stage
            if geometry:
                self.diagnostic.add(geometry.strip())
            if failure != "none" and not terminal:
                self.diagnostic.add(f"{stage}: {failure}")
            self.history.record(
                Event(
                    self.operation_id,
                    time.time(),
                    self.provider,
                    self.route,
                    self.media_format.value + (" clip" if self.time_range else ""),
                    self.source,
                    stage,
                    elapsed,
                    self.cache_outcome,
                    failure,
                    self.result,
                    "\n".join(self.timeline[-32:])[:2048],
                    diagnostics=diagnostic,
                ),
                terminal,
            )
        logger.log(
            level,
            "%s%s",
            details,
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

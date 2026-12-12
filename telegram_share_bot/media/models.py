"""Core media request and result types shared across media operations."""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
from pathlib import Path

from telegram_share_bot import strings


class MediaKind(str, Enum):
    VIDEO = "video"
    ANIMATION = "animation"
    AUDIO = "audio"
    PHOTO = "photo"
    DOCUMENT = "document"
    # Old X video cache entries did not distinguish animated GIFs from videos.
    LEGACY_VIDEO = "legacy_video"


class MediaFormat(str, Enum):
    """The requested output form, independent of the resulting file type."""

    POST = "post"
    PHOTO = "photo"
    VIDEO = "video"
    AUDIO = "audio"


class VideoQualityPolicy(str, Enum):
    """Per-send video selection policy; audio requests ignore this value."""

    AUTO = "auto-best"
    BEST = "source-best"
    BALANCED = "balanced"


@dataclass(frozen=True, slots=True)
class DownloadedMedia:
    path: Path
    title: str
    kind: MediaKind
    duration: int | None
    width: int | None = None
    height: int | None = None


@dataclass(frozen=True, slots=True)
class PreparedVideo:
    """Verified video file and its final display dimensions."""

    path: Path
    width: int
    height: int


@dataclass(frozen=True, slots=True)
class DirectMediaStream:
    direct_url: str
    title: str
    kind: MediaKind
    duration: int | None = None
    size_bytes: int | None = None


@dataclass(frozen=True, slots=True)
class TimeRange:
    """Clip window in whole seconds.

    ``end is None`` means through the end of the video (resolved at download).
    When ``end`` is set, it must be greater than ``start``.
    """

    start: int
    end: int | None = None

    @property
    def duration_seconds(self) -> int | None:
        if self.end is None:
            return None
        return self.end - self.start

    def cache_suffix(self) -> str:
        if self.end is None:
            return f"#t={self.start}-end"
        return f"#t={self.start}-{self.end}"


@dataclass(frozen=True, slots=True)
class MediaRequest:
    """Parsed inline/direct query: URL, optional caption, optional YouTube clip."""

    url: str | None
    custom_caption: str | None = None
    time_range: TimeRange | None = None


def _is_transient_download_error(message: str) -> bool:
    """Recognize network failures that may succeed when the user retries."""
    message = message.lower()
    # Media CDN URLs are signed and can briefly return 403 while source metadata
    # is being refreshed. Keep unrelated permission-denied responses permanent.
    if "http error 403" in message and "unable to download video data" in message:
        return True
    markers = (
        "timed out",
        "timeout",
        "temporary failure",
        "temporarily unavailable",
        "connection reset",
        "connection refused",
        "connection aborted",
        "remote end closed",
        "network is unreachable",
        "http error 408",
        "http error 429",
        "http error 500",
        "http error 502",
        "http error 503",
        "http error 504",
    )
    return any(marker in message for marker in markers)


class DownloadError(Exception):
    """Raised when a URL cannot be downloaded within bot limits."""

    def __init__(self, message: str, *, retryable: bool | None = None) -> None:
        super().__init__(message)
        self.retryable = (
            _is_transient_download_error(message) if retryable is None else retryable
        )


class VideoUnavailableError(DownloadError):
    """Raised when the requested link contains audio but no playable video."""

    def __init__(self) -> None:
        super().__init__(strings.VIDEO_UNAVAILABLE, retryable=False)


class VideoMetadataError(DownloadError):
    """Raised when Telegram reports unusable dimensions for a prepared video."""

    def __init__(self) -> None:
        super().__init__(strings.TELEGRAM_VIDEO_METADATA_FAILED, retryable=True)

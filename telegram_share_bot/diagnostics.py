"""Request-scoped diagnostic facts. Never capture raw log lines, arguments or exception text."""

from __future__ import annotations

import os
import platform
import re
import sys
import time
import traceback
from collections import Counter
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from datetime import UTC, datetime
from importlib.metadata import PackageNotFoundError, version
from typing import TYPE_CHECKING

import httpx
from telegram.error import BadRequest, NetworkError
from yt_dlp.utils import ExtractorError

from telegram_share_bot import strings
from telegram_share_bot.media.models import DownloadError, TimeRange, VideoQualityPolicy

if TYPE_CHECKING:
    from telegram_share_bot.config import Settings
    from telegram_share_bot.media.x_source import Snapshot
    from telegram_share_bot.monitoring import Event


def package(name: str) -> str:
    try:
        return version(name)
    except PackageNotFoundError:
        return "unknown"


def revision() -> str:
    value = os.getenv("BOT_REVISION", "")
    return value if re.fullmatch("[a-f0-9]{7,40}", value) else "unknown"


def ffmpeg_version() -> str:
    value = os.getenv("FFMPEG_VERSION", "")
    return value if re.fullmatch(r"[0-9.]{1,20}", value) else "unknown"


RUNTIME = (
    f"Revision: {revision()}\nPython: {platform.python_version()}\n"
    f"FFmpeg: {ffmpeg_version()}\nyt-dlp: {package('yt-dlp')}\n"
    f"python-telegram-bot: {package('python-telegram-bot')}"
)
_worker: ContextVar[Diagnostics | None] = ContextVar("diagnostics", default=None)


@contextmanager
def worker_scope(value: Diagnostics | None) -> Iterator[None]:
    token = _worker.set(value)
    try:
        yield
    finally:
        _worker.reset(token)


def record(line: str) -> None:
    """Only call with fixed labels, numeric values or explicitly allowlisted strings."""
    current = _worker.get()
    if current is not None:
        current.add(line)


def selection(kind: str, value: object) -> None:
    # Provider-supplied format identifiers can contain arbitrary strings.
    if isinstance(value, str) and re.fullmatch(
        r"[0-9]{1,5}(?:-[0-9]{1,3})?(?:\+[0-9]{1,5})?", value
    ):
        record(f"{kind}: {value}")


def codecs(video: str, audio: str | None) -> None:
    known = {
        "h264",
        "hevc",
        "vp9",
        "vp8",
        "av1",
        "mpeg4",
        "aac",
        "mp3",
        "opus",
        "vorbis",
        "flac",
        "ac3",
    }
    record(
        f"Video codec: {video if video in known else 'other'} · "
        f"audio: {audio if audio in known else 'other' if audio else 'none'}"
    )


# Return fixed categories only. Telegram and extractor errors can echo user input.
_REASON = {
    strings.VIDEO_UNAVAILABLE: "no playable video",
    "X media exceeds the download limit.": "X download size limit",
    strings.AUDIO_UNAVAILABLE: "no playable audio",
    strings.DOWNLOAD_BUSY: "queue full",
    strings.DOWNLOAD_CLIP_OUT_OF_BOUNDS: "clip outside video",
    strings.DOWNLOAD_FIT_FFMPEG_FAILED: "video optimization failed",
    strings.DOWNLOAD_EXTRACT_FAILED: "extraction failed",
    strings.DOWNLOAD_SLOW_SOURCE: "source too slow",
    strings.DOWNLOAD_LIVE_UNSUPPORTED: "live stream",
    strings.DOWNLOAD_EMPTY_FILE: "empty download",
    "Unsupported X attachment.": "unsupported X attachment",
    "This X post is unavailable. Check that the post is public.": "X post unavailable",
    "This post is too long to render.": "render text limit",
    "This rendered post exceeds the upload limit.": "render size limit",
}


def extraction_reason(error: BaseException | None) -> str | None:
    """Never include free-form provider text in a diagnostic report."""
    if not isinstance(error, ExtractorError) or not error.expected:
        return None
    if error.orig_msg == "No video could be found in this tweet":
        return "no video in X metadata"
    if match := re.fullmatch(r"Video #([1-9][0-9]?) is unavailable", error.orig_msg):
        return f"video #{match[1]} unavailable"
    if match := re.fullmatch(r"Media #([1-9][0-9]?) is not a video", error.orig_msg):
        return f"attachment #{match[1]} is not a video"
    return None


def exception_details(exc: BaseException | None) -> str:
    lines = []
    seen: set[int] = set()
    while exc is not None and id(exc) not in seen and len(seen) < 5:
        seen.add(id(exc))
        name = type(exc).__name__
        label = "Exception" if len(seen) == 1 else "Cause"
        lines.append(f"{label}: {name if re.fullmatch('[A-Za-z_]{1,64}', name) else 'unknown'}")
        if reason := extraction_reason(exc):
            lines.append(f"yt-dlp: {reason}")
        if isinstance(exc, httpx.HTTPStatusError):
            lines.append(f"HTTP status: {exc.response.status_code}")
        if isinstance(exc, DownloadError):
            reason = _REASON.get(str(exc))
            if reason:
                lines.append(f"Reason: {reason}")
            lines.append(f"Retryable: {exc.retryable}")
        elif isinstance(exc, BadRequest):
            for reason in (
                "file is too big",
                "wrong file identifier",
                "message to edit not found",
                "message is not modified",
                "video_content_type_invalid",
                "photo_invalid_dimensions",
                "video_file_invalid",
            ):
                if reason in exc.message.lower():
                    lines.append(f"Telegram: {reason}")
                    break
            lines.append("Retryable: False")
        elif isinstance(exc, NetworkError):
            lines.append("Retryable: True")
        for frame, lineno in list(traceback.walk_tb(exc.__traceback__))[-8:]:
            module = frame.f_globals.get("__name__", "")
            if (
                isinstance(module, str)
                and module.split(".")[0]
                in {"telegram_share_bot", "telegram", "yt_dlp", "httpx", "httpcore", "asyncio"}
                and re.fullmatch(r"[a-zA-Z0-9_.]{1,100}", module)
            ):
                lines.append(f"  {module}:{lineno}")
        exc = exc.__cause__ or (None if exc.__suppress_context__ else exc.__context__)
    return "\n".join(lines)


@dataclass
class Diagnostics:
    config: str = ""
    facts: list[str] = field(default_factory=list)
    started: float = field(default_factory=time.monotonic)
    attempts: int = 0
    last_stage: str = "start"

    def add(self, line: str) -> None:
        if len(self.facts) < 48:
            self.facts.append(f"+{time.monotonic() - self.started:.2f}s {line[:160]}")

    def configure(
        self, settings: Settings, quality: VideoQualityPolicy, clip: TimeRange | None
    ) -> None:
        window = (
            f"{clip.start}s to {str(clip.end) + 's' if clip.end is not None else 'end'}"
            if clip
            else "full"
        )
        dns = settings.proxy_dns_protection if settings.http_proxy else "n/a"
        self.config = (
            f"Range: {window}\nVideo quality policy: {quality.value}\n"
            f"Upload limit: {settings.max_file_bytes} bytes\n"
            f"Timeouts: download {settings.download_timeout_seconds}s · "
            f"upload {settings.upload_timeout_seconds}s\n"
            f"Normalize quiet audio: {settings.normalize_quiet_audio}\n"
            f"Proxy enabled: {bool(settings.http_proxy)}\n"
            f"Proxy DNS protection: {dns}"
        )

    def post(self, snapshot: Snapshot) -> None:
        kinds = Counter(
            a.kind
            for p in snapshot.posts
            for a in p.media
            if a.kind in {"gif", "photo", "animated_gif", "video"}
        )
        media = ", ".join(f"{n} {k}" for k, n in kinds.items()) or "text only"
        self.add(f"FxEmbed · {media} · quoted: {len(snapshot.posts) > 1}")
        if snapshot.photo_index:
            self.add(f"Photo position: {snapshot.photo_index}")
        else:
            theme = snapshot.theme if snapshot.theme in {"dark", "light"} else "unknown"
            mode = (
                snapshot.display
                if snapshot.display in {"translated", "both", "original"}
                else "unknown"
            )
            lang = (
                snapshot.language
                if re.fullmatch("[a-z]{2}(-[a-z]{2})?", snapshot.language)
                else "-"
            )
            self.add(
                f"Theme: {theme} · translation: {mode} ({lang}) · applied: "
                f"{any(p.translation for p in snapshot.posts)}"
            )

    def finish(self, failed: bool) -> str:
        failure = ""
        if failed:
            failure = (
                f"FAILURE\nLast stage: {self.last_stage}\n{exception_details(sys.exception())}\n\n"
            )
        return (
            f"{failure}SETTINGS\n{self.config}\n\n"
            f"DELIVERY\nFile upload attempts: {self.attempts}\n"
            "DETAILS\n" + "\n".join(self.facts) + "\n\nENVIRONMENT\n" + RUNTIME
        )[:12000]


def report(event: Event, details: str) -> str:
    timestamp = datetime.fromtimestamp(event.at, UTC).strftime("%Y-%m-%d %H:%M:%S UTC")
    return (
        f"SHARE BOT · DIAGNOSTIC REPORT v1\nBot: {event.version}\n"
        f"Time: {timestamp}\nOperation: {event.op}\nStatus: {event.stage}\n"
        f"Category: {event.failure}\n\nREQUEST\nProvider: {event.provider}\n"
        f"Source: {event.source or 'unavailable'}\nRoute: {event.route}\nFormat: {event.fmt}\n"
        f"Cache: {event.cache}\nElapsed: {event.elapsed:.2f}s\n"
        f"Media: {event.result or 'unavailable'}\n\nPROCESSING\n{event.timeline}\n\n{details}"
    )

"""Recover public X videos that yt-dlp's status metadata omits."""

from __future__ import annotations

import asyncio
import math
import re
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import httpx
from yt_dlp.utils import ExtractorError

from telegram_share_bot import strings
from telegram_share_bot.diagnostics import record
from telegram_share_bot.media.duration import ensure_full_media_duration
from telegram_share_bot.media.models import (
    DownloadedMedia,
    DownloadError,
    MediaFormat,
    MediaKind,
    VideoQualityPolicy,
    VideoUnavailableError,
)
from telegram_share_bot.media.transcode import (
    _convert_audio_for_telegram,
    _optimize_video_file,
    _probe_video_file,
)
from telegram_share_bot.media.x_source import TEMPORARY, _lookup, client, parse_post
from telegram_share_bot.platforms.urls import has_url_credentials, x_target


def missing_video(url: str, error: Exception) -> bool:
    """Match only the pinned extractor's missing-attachment errors, never access errors."""
    target = x_target(url)
    cause = error.__cause__ or error.__context__
    if (
        not target
        or target[1] == "photo"
        or not isinstance(cause, ExtractorError)
        or not cause.expected
    ):
        return False
    index = target[2]
    return cause.orig_msg in {
        "No video could be found in this tweet",
        f"Video #{index} is unavailable",
        f"Media #{index} is not a video",
    }


def _select(data: dict[str, Any], index: int) -> tuple[dict[str, Any], str]:
    # The index counts all attachments, including photos. Never silently substitute #1.
    post = parse_post(data, "")
    if not post.media and data.get("quote"):
        data = data["quote"]
        post = parse_post(data, "")
    for pos, item in enumerate(post.media, 1):
        if (not index or index == pos) and item.kind != "photo":
            raw: dict[str, Any] = data["media"]["all"][pos - 1]
            return raw, post.handle
    raise VideoUnavailableError()


def _variants(item: dict[str, Any], quality: VideoQualityPolicy) -> list[str]:
    choices: dict[str, tuple[int, int]] = {}
    for variant in [item, *(item.get("formats") or [])]:
        url = variant.get("url")
        if not isinstance(url, str) or has_url_credentials(url):
            continue
        parsed = urlsplit(url)
        if (
            parsed.scheme != "https"
            or parsed.hostname != "video.twimg.com"
            or parsed.port not in (443, None)
            or not parsed.path.lower().endswith(".mp4")
        ):
            continue
        match = re.search(r"/(\d{2,5})x(\d{2,5})/", parsed.path)
        side = min(map(int, match.groups())) if match else 0
        bitrate = variant.get("bitrate")
        choices[url] = max(choices.get(url, (0, 0)), (side, bitrate if type(bitrate) is int else 0))
    if not choices:
        raise VideoUnavailableError()

    def rank(url: str) -> tuple[int, int, int]:
        side, rate = choices[url]
        return (int(quality is VideoQualityPolicy.BALANCED and side == 720), side, rate)

    ranked = sorted(choices, key=rank, reverse=True)
    return ranked[:1] if quality is VideoQualityPolicy.BEST else ranked[:4]


async def _fetch(
    post_id: str,
    index: int,
    path: Path,
    quality: VideoQualityPolicy,
    source_limit: int,
    max_duration: int,
    abort: threading.Event | None,
    deadline: float,
) -> tuple[str, bool]:
    def check() -> None:
        if (abort and abort.is_set()) or time.monotonic() >= deadline:
            raise DownloadError("X download stopped.")

    check()
    try:
        async with asyncio.timeout(deadline - time.monotonic()), client() as c:
            data = await _lookup(c, post_id, "")
            record("FxEmbed: public metadata received")
            item, handle = _select(data, index)
            record("FxEmbed: playable attachment selected")
            ensure_full_media_duration(item.get("duration"), max_duration)
            remaining = source_limit
            oversized = False
            for url in _variants(item, quality):
                check()
                try:
                    async with c.stream("GET", url) as response:
                        response.raise_for_status()
                        if int(response.headers.get("content-length", "0")) > remaining:
                            oversized = True
                            continue
                        with path.open("wb") as stream:
                            async for chunk in response.aiter_bytes(65536):
                                check()
                                remaining -= len(chunk)
                                if remaining < 0:
                                    raise DownloadError("X media exceeds the download limit.")
                                stream.write(chunk)
                        record(f"FxEmbed: downloaded {source_limit - remaining} bytes")
                        return handle, item["type"] != "video"
                except httpx.HTTPStatusError as exc:
                    if exc.response.status_code != 404:
                        raise
            if not oversized:
                raise VideoUnavailableError()
            raise DownloadError(
                strings.DOWNLOAD_BEST_QUALITY_FAILED
                if quality is VideoQualityPolicy.BEST
                else "X media exceeds the download limit."
            )
    except (httpx.HTTPError, TimeoutError, KeyError, TypeError, ValueError, AttributeError) as exc:
        raise DownloadError(TEMPORARY, retryable=True) from exc


def download_x_media(
    url: str,
    work_dir: Path,
    *,
    media_format: MediaFormat,
    quality: VideoQualityPolicy,
    max_file_bytes: int,
    source_limit: int,
    max_duration: int,
    deadline: float,
    abort: threading.Event | None,
    on_optimizing: Callable[[], None] | None,
) -> DownloadedMedia:
    target = x_target(url)
    if not target or target[1] == "photo":
        raise VideoUnavailableError()
    path = work_dir / "x-video.mp4"
    handle, animation = asyncio.run(
        _fetch(target[0], target[2], path, quality, source_limit, max_duration, abort, deadline)
    )
    with path.open("rb") as stream:
        if stream.read(8)[4:] != b"ftyp":
            raise DownloadError("Unsupported X video container.")
    probe = _probe_video_file(path, deadline)
    if probe.duration <= 0:
        raise DownloadError("Could not read the X video duration.")
    ensure_full_media_duration(probe.duration, max_duration)
    duration = math.ceil(probe.duration)
    title = "Post by @" + handle
    if media_format is MediaFormat.AUDIO:
        if not probe.audio_codec:
            raise DownloadError(strings.AUDIO_UNAVAILABLE)
        audio = _convert_audio_for_telegram(
            path, max_file_bytes=max_file_bytes, deadline=deadline, abort_event=abort
        )
        return DownloadedMedia(audio, title, MediaKind.AUDIO, duration)
    video = _optimize_video_file(
        path,
        max_file_bytes=max_file_bytes,
        deadline=deadline,
        abort_event=abort,
        on_optimizing=on_optimizing,
    )
    return DownloadedMedia(
        video.path,
        title,
        MediaKind.ANIMATION if animation else MediaKind.VIDEO,
        duration,
        video.width,
        video.height,
    )

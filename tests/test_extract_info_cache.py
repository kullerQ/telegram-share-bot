"""Unit tests for in-process extract_info memoization."""

from __future__ import annotations

import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

import yt_dlp

from telegram_share_bot import strings
from telegram_share_bot.media.metadata import (
    _EXTRACT_INFO_CACHE_MAX,
    _EXTRACT_INFO_TTL_SECONDS,
    _extract_info_cache,
    _extract_info_cached,
    _looks_like_stale_cdn_url,
    clear_extract_info_cache,
    is_twitter_animation,
)
from telegram_share_bot.media.models import DownloadError, MediaFormat
from telegram_share_bot.media.transcode import _VideoProbe
from telegram_share_bot.media.transfer import _download_sync


@patch(
    "telegram_share_bot.media.transcode._probe_video_file",
    new=lambda *_: _VideoProbe(60, "h264", "yuv420p", "aac", 1280, 720),
)
class TestExtractInfoCache(unittest.TestCase):
    def setUp(self) -> None:
        clear_extract_info_cache()

    def tearDown(self) -> None:
        clear_extract_info_cache()

    def test_second_call_hits_cache(self) -> None:
        ydl = MagicMock()
        ydl.extract_info.return_value = {"id": "abc", "title": "t", "url": "https://cdn.example/v.mp4"}

        first, from_cache_1 = _extract_info_cached(ydl, "https://example.com/v")
        second, from_cache_2 = _extract_info_cached(ydl, "https://example.com/v")

        self.assertFalse(from_cache_1)
        self.assertTrue(from_cache_2)
        self.assertEqual(first["id"], "abc")
        self.assertEqual(second["id"], "abc")
        self.assertEqual(ydl.extract_info.call_count, 1)
        # Cache hit must return an independent copy.
        second["id"] = "mutated"
        third, _ = _extract_info_cached(ydl, "https://example.com/v")
        self.assertEqual(third["id"], "abc")

    def test_force_refresh_bypasses_cache(self) -> None:
        ydl = MagicMock()
        ydl.extract_info.side_effect = [
            {"id": "old", "title": "a"},
            {"id": "new", "title": "b"},
        ]

        _extract_info_cached(ydl, "https://example.com/v")
        refreshed, from_cache = _extract_info_cached(
            ydl, "https://example.com/v", force_refresh=True
        )

        self.assertFalse(from_cache)
        self.assertEqual(refreshed["id"], "new")
        self.assertEqual(ydl.extract_info.call_count, 2)

    def test_ttl_expiry_reextracts(self) -> None:
        ydl = MagicMock()
        ydl.extract_info.side_effect = [
            {"id": "old"},
            {"id": "fresh"},
        ]
        url = "https://example.com/ttl"

        with patch(
            "telegram_share_bot.media.metadata.time.monotonic",
            side_effect=[
                100.0,
                100.0 + _EXTRACT_INFO_TTL_SECONDS + 1,
            ],
        ):
            _extract_info_cached(ydl, url)
            result, from_cache = _extract_info_cached(ydl, url)

        self.assertFalse(from_cache)
        self.assertEqual(result["id"], "fresh")
        self.assertEqual(ydl.extract_info.call_count, 2)

    def test_cache_bounded(self) -> None:
        ydl = MagicMock()

        def _info(url: str) -> dict[str, str]:
            return {"id": url}

        ydl.extract_info.side_effect = lambda url, download=False: _info(url)

        for i in range(_EXTRACT_INFO_CACHE_MAX + 10):
            _extract_info_cached(ydl, f"https://example.com/{i}")

        self.assertLessEqual(len(_extract_info_cache), _EXTRACT_INFO_CACHE_MAX)

    def test_stale_cdn_detector(self) -> None:
        self.assertTrue(
            _looks_like_stale_cdn_url(
                Exception("ERROR: unable to download video data: HTTP Error 403: Forbidden")
            )
        )
        self.assertTrue(
            _looks_like_stale_cdn_url(Exception("URL has expired"))
        )
        self.assertFalse(
            _looks_like_stale_cdn_url(Exception("File is larger than max-filesize"))
        )
        self.assertFalse(
            _looks_like_stale_cdn_url(Exception("Unsupported URL"))
        )

    def test_x_animated_gif_is_distinguished_from_a_silent_video(self) -> None:
        self.assertTrue(
            is_twitter_animation(
                {
                    "extractor_key": "Twitter",
                    "thumbnails": [
                        {
                            "url": "https://pbs.twimg.com/tweet_video_thumb/gif.jpg?name=orig"
                        }
                    ],
                }
            )
        )
        self.assertFalse(
            is_twitter_animation(
                {
                    "extractor_key": "Twitter",
                    "thumbnails": [
                        {
                            "url": "https://pbs.twimg.com/ext_tw_video_thumb/123/video.jpg"
                        }
                    ],
                }
            )
        )
        self.assertFalse(
            is_twitter_animation(
                {
                    "extractor_key": "Youtube",
                    "thumbnails": [
                        {"url": "https://pbs.twimg.com/tweet_video_thumb/gif.jpg"}
                    ],
                }
            )
        )

    def test_download_retries_once_on_stale_cached_extract(self) -> None:
        url = "https://www.youtube.com/watch?v=stale123"
        info = {
            "id": "stale123",
            "title": "Clip",
            "ext": "mp4",
            "url": "https://cdn.example/expired.mp4",
        }
        fresh_info = {
            "id": "stale123",
            "title": "Clip",
            "ext": "mp4",
            "url": "https://cdn.example/fresh.mp4",
        }

        mock_ydl = MagicMock()
        # First extract (cache miss via direct path simulation) + refresh.
        mock_ydl.extract_info.side_effect = [info, fresh_info]

        calls = {"n": 0}

        def process_ie_result(extracted: dict, download: bool = True) -> dict:
            calls["n"] += 1
            if calls["n"] == 1:
                raise yt_dlp.utils.DownloadError(
                    "ERROR: unable to download video data: HTTP Error 403: Forbidden"
                )
            # Simulate a completed download on the retry.
            return {**extracted, "requested_downloads": []}

        mock_ydl.process_ie_result.side_effect = process_ie_result
        mock_ydl.prepare_filename.return_value = "clip.mp4"

        with tempfile.TemporaryDirectory() as tmp_dir:
            download_dir = Path(tmp_dir)

            def fake_resolve(info, work_dir, ydl):
                path = work_dir / "clip.mp4"
                path.write_bytes(b"video-bytes")
                return path

            with (
                patch("telegram_share_bot.media.transfer.is_safe_media_url", return_value=True),
                patch("telegram_share_bot.media.transfer.create_youtube_dl") as mock_cls,
            ):
                mock_cls.return_value.__enter__.return_value = mock_ydl
                with patch(
                    "telegram_share_bot.media.transfer._resolve_downloaded_path",
                    side_effect=fake_resolve,
                ):
                    # Seed cache as if get_direct_stream already extracted.
                    _extract_info_cached(mock_ydl, url)
                    self.assertEqual(mock_ydl.extract_info.call_count, 1)

                    media = _download_sync(
                        url=url,
                        download_dir=download_dir,
                        max_file_bytes=10 * 1024 * 1024,
                        timeout_seconds=30,
                        abort_event=threading.Event(),
                    )

            self.assertEqual(media.title, "Clip")
            # Seed + one forced refresh.
            self.assertEqual(mock_ydl.extract_info.call_count, 2)
            self.assertEqual(mock_ydl.process_ie_result.call_count, 2)

    def test_download_uses_single_format_after_probe_selected_a_merge(self) -> None:
        url = "https://www.tiktok.com/@example/video/123"
        title = "ТГК: @example"
        metadata = {
            "id": "123",
            "title": title,
            "extractor": "TikTok",
            "formats": [
                {
                    "format_id": format_id,
                    "url": f"https://cdn.example/{format_id}.{ext}",
                    "ext": ext,
                    "vcodec": vcodec,
                    "acodec": acodec,
                }
                for format_id, ext, vcodec, acodec in (
                    ("h264", "mp4", "h264", "aac"),
                    ("hevc", "mp4", "hevc", "none"),
                    ("audio", "m4a", "none", "aac"),
                )
            ],
        }
        with yt_dlp.YoutubeDL({"format": "hevc+audio", "quiet": True}) as probe:
            extracted = probe.process_ie_result(metadata, download=False)
            self.assertEqual(extracted["format_id"], "hevc+audio")
            with patch.object(probe, "extract_info", return_value=extracted):
                _extract_info_cached(probe, url)

        def download(filename: str, info: dict) -> tuple[bool, bool]:
            self.assertEqual(info["format_id"], "h264")
            self.assertEqual(info["url"], "https://cdn.example/h264.mp4")
            self.assertNotIn("requested_formats", info)
            Path(filename).write_bytes(b"video")
            return True, True

        with (
            tempfile.TemporaryDirectory() as tmp_dir,
            patch("telegram_share_bot.media.transfer.is_safe_media_url", return_value=True),
            patch("telegram_share_bot.media.transfer.try_tiktok_slideshow", return_value=None),
            patch.object(yt_dlp.YoutubeDL, "dl", side_effect=download),
        ):
            media = _download_sync(url, Path(tmp_dir), 1024 * 1024, 10)

        self.assertEqual(media.title, title)
        self.assertEqual(media.path.name, "selected.mp4")
        with yt_dlp.YoutubeDL({"quiet": True}) as probe:
            cached, from_cache = _extract_info_cached(probe, url)
            self.assertTrue(from_cache)
            self.assertIn("requested_formats", cached)

    def test_audio_403_after_stale_extract_refresh_is_retryable(self) -> None:
        url = "https://www.youtube.com/watch?v=stale-audio"
        info = {
            "id": "stale-audio",
            "title": "Audio",
            "formats": [
                {
                    "format_id": "audio",
                    "ext": "m4a",
                    "acodec": "aac",
                    "vcodec": "none",
                    "filesize": 1024,
                }
            ],
        }
        mock_ydl = MagicMock()
        mock_ydl.extract_info.return_value = info
        mock_ydl.process_ie_result.side_effect = yt_dlp.utils.DownloadError(
            "ERROR: unable to download video data: HTTP Error 403: Forbidden"
        )

        with tempfile.TemporaryDirectory() as tmp_dir:
            with (
                patch("telegram_share_bot.media.transfer.is_safe_media_url", return_value=True),
                patch("telegram_share_bot.media.transfer.create_youtube_dl") as mock_cls,
            ):
                mock_cls.return_value.__enter__.return_value = mock_ydl
                _extract_info_cached(mock_ydl, url)

                with self.assertRaises(DownloadError) as raised:
                    _download_sync(
                        url=url,
                        download_dir=Path(tmp_dir),
                        max_file_bytes=10 * 1024 * 1024,
                        timeout_seconds=30,
                        media_format=MediaFormat.AUDIO,
                    )

        self.assertEqual(
            str(raised.exception), strings.DOWNLOAD_FAILED_RETRYABLE
        )
        self.assertTrue(raised.exception.retryable)
        self.assertFalse(DownloadError("HTTP Error 403: Forbidden").retryable)
        self.assertEqual(mock_ydl.extract_info.call_count, 2)
        self.assertGreaterEqual(mock_ydl.process_ie_result.call_count, 2)

    def test_download_does_not_retry_non_stale_errors(self) -> None:
        url = "https://www.youtube.com/watch?v=big123"
        info = {"id": "big123", "title": "Huge", "ext": "mp4"}

        mock_ydl = MagicMock()
        mock_ydl.extract_info.return_value = info
        mock_ydl.process_ie_result.side_effect = yt_dlp.utils.DownloadError(
            "ERROR: File is larger than max-filesize"
        )

        with tempfile.TemporaryDirectory() as tmp_dir:
            with (
                patch("telegram_share_bot.media.transfer.is_safe_media_url", return_value=True),
                patch("telegram_share_bot.media.transfer.create_youtube_dl") as mock_cls,
            ):
                mock_cls.return_value.__enter__.return_value = mock_ydl
                with self.assertRaises(DownloadError):
                    _download_sync(
                        url=url,
                        download_dir=Path(tmp_dir),
                        max_file_bytes=1024,
                        timeout_seconds=30,
                    )

        # Only the initial extract — no refresh retry.
        self.assertEqual(mock_ydl.extract_info.call_count, 1)
        self.assertEqual(mock_ydl.process_ie_result.call_count, 1)


if __name__ == "__main__":
    unittest.main()

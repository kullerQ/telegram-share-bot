import asyncio
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

import httpx
from yt_dlp.utils import DownloadError as YError
from yt_dlp.utils import ExtractorError

from telegram_share_bot.media.models import (
    DownloadError,
    VideoUnavailableError,
)
from telegram_share_bot.media.models import VideoQualityPolicy as Policy
from telegram_share_bot.media.x_fallback import _fetch, _select, _variants, missing_video

POST = "https://x.com/demo/status/123"
LOW = "https://video.twimg.com/1280x720/a.mp4"
HIGH = "https://video.twimg.com/1920x1080/b.mp4"
VIDEO = {"type": "video", "duration": 5, "url": HIGH, "formats": [{"url": LOW}]}
STATUS = {
    "type": "status",
    "id": "123",
    "author": {"screen_name": "demo"},
    "media": {"all": [{"type": "photo", "url": "https://pbs.twimg.com/photo.jpg"}, VIDEO]},
}


class XFallbackTests(unittest.TestCase):
    def test_only_expected_missing_video_errors(self):
        exc = YError("redacted")
        exc.__context__ = ExtractorError("Video #2 is unavailable", expected=True)
        self.assertTrue(missing_video(POST + "/video/2", exc))
        for url in (
            POST + "/video/1",
            POST + "/photo/2",
            POST.replace("x.com", "example.org") + "/video/2",
        ):
            self.assertFalse(missing_video(url, exc))
        exc.__context__ = ExtractorError("No video could be found in this tweet", expected=True)
        self.assertTrue(missing_video(POST, exc))
        exc.__context__ = ExtractorError("Login required", expected=True)
        self.assertFalse(missing_video(POST, exc))

    def test_positions_and_quotes(self):
        self.assertEqual(_select(STATUS, 0), (VIDEO, "demo"))
        self.assertEqual(_select({**STATUS, "media": {}, "quote": STATUS}, 2), (VIDEO, "demo"))
        for index in (1, 3):
            with self.assertRaises(VideoUnavailableError):
                _select(STATUS, index)
        with self.assertRaises(DownloadError):
            _select({**STATUS, "author": {"screen_name": "demo", "protected": True}}, 2)

    def test_quality_and_untrusted_urls(self):
        self.assertEqual(_variants(VIDEO, Policy.AUTO), [HIGH, LOW])
        self.assertEqual(_variants(VIDEO, Policy.BEST), [HIGH])
        self.assertEqual(_variants(VIDEO, Policy.BALANCED), [LOW, HIGH])
        for url in (
            HIGH.replace("https", "http"),
            HIGH.replace(".com", ".com.evil"),
            HIGH.replace("//", "//user@"),
            HIGH + ".m3u8",
        ):
            with self.assertRaises(VideoUnavailableError):
                _variants({"url": url}, Policy.AUTO)

    def test_stream_limits_and_deadline(self):
        def respond(request):
            if request.url.host == "api.fxtwitter.com":
                return httpx.Response(200, json={"status": STATUS})
            return httpx.Response(200, content=b"large" if str(request.url) == HIGH else b"ok")

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "media"

            def fetch(limit, deadline):
                with patch(
                    "telegram_share_bot.media.x_fallback.client",
                    return_value=httpx.AsyncClient(transport=httpx.MockTransport(respond)),
                ):
                    return asyncio.run(
                        _fetch("123", 2, path, Policy.AUTO, limit, 60, None, deadline)
                    )

            with self.assertRaises(DownloadError):
                fetch(2, 0)
            with self.assertRaises(DownloadError):
                fetch(1, time.monotonic() + 10)
            self.assertFalse(path.exists())
            self.assertEqual(fetch(2, time.monotonic() + 10), ("demo", False))
            self.assertEqual(path.read_bytes(), b"ok")

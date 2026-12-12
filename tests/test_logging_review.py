"""Focused checks for secret-safe operational log formatting."""

from __future__ import annotations

import asyncio
import io
import logging
import logging.handlers
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import httpx

from telegram_share_bot.logging_filters import (
    RedactTelegramBotUrlFilter,
    RedactTelegramBotUrlFormatter,
    configure_logging,
)


class TestLogRedaction(unittest.TestCase):
    def test_send_source_is_canonical_and_only_on_start(self) -> None:
        from telegram_share_bot.handlers.trace import _SendTrace
        from telegram_share_bot.media.models import MediaFormat

        formatter = RedactTelegramBotUrlFormatter("%(message)s")
        for raw, expected in (
            (
                "https://youtu.be/dQw4w9WgXcQ?si=secret",
                "https://www.youtube.com/watch?v=dQw4w9WgXcQ",
            ),
            (
                "https://www.tiktok.com/@demo/video/123?foo=secret",
                "https://www.tiktok.com/@demo/video/123",
            ),
            ("https://x.com/demo/status/123#secret", "https://x.com/demo/status/123"),
            ("https://instagram.com/p/ABC/?igsh=secret", "https://www.instagram.com/p/ABC/"),
            ("https://example.com/secret?key=secret", "https://example.com"),
            ("https://youtu.be/dQw4w9WgXcQ?sig=secret", "<redacted-url>"),
            ("https://user:secret@example.com/path", "<redacted-url>"),
        ):
            with (
                self.subTest(expected=expected),
                self.assertLogs("telegram_share_bot.handlers", level="DEBUG") as logs,
            ):
                trace = _SendTrace("op", "inline", MediaFormat.VIDEO, None, "test")
                trace.event("start", source_url=raw)
                trace.event("download")
            first, second = logs.records
            self.assertNotIn("secret", repr(first.__dict__))
            self.assertTrue(formatter.format(first).endswith(" source=" + expected))
            self.assertNotIn("source=", formatter.format(second))

    def test_filter_and_formatter_hide_tokens_and_all_url_queries(self) -> None:
        token = "123456789:abcdefghijklmnopqrstuvwxyzABCDEFGHI"
        record = logging.LogRecord(
            "httpx",
            logging.WARNING,
            __file__,
            1,
            "request %s token %s video https://youtube.com/watch?v=private-id&si=secret",
            (httpx.URL(f"https://api.telegram.org/bot{token}/sendVideo?key=secret"), token),
            None,
        )
        self.assertTrue(RedactTelegramBotUrlFilter().filter(record))
        message = RedactTelegramBotUrlFormatter("%(message)s").format(record)
        self.assertIn("sendVideo", message)
        self.assertIn("<redacted-bot-token>", message)
        self.assertNotIn(token, message)
        self.assertNotIn("?", message)
        self.assertNotIn("private-id", message)
        self.assertNotIn("secret", message)

    def test_unknown_exception_keeps_origin_without_private_request_data(self) -> None:
        formatter = RedactTelegramBotUrlFormatter("%(message)s")
        try:
            try:
                raise ValueError("private-cause")
            except ValueError as cause:
                raise RuntimeError("private caption 987654 password=private-value") from cause
        except RuntimeError:
            record = logging.LogRecord(
                "test", logging.ERROR, __file__, 1,
                "failed for https://example.com/private-path", (), sys.exc_info(),
            )
        # A previous handler may have already cached an unredacted traceback.
        logging.Formatter().format(record)
        output = formatter.format(record)
        self.assertIn("Traceback", output)
        self.assertIn("ValueError", output)
        self.assertNotIn("private-cause", output)
        self.assertIn("RuntimeError", output)
        self.assertIn("in test_unknown_exception_keeps_origin", output)
        secrets = ("private caption", "987654", "private-value", "example.com", "private-path")
        for private in secrets:
            self.assertNotIn(private, output)

    def test_exception_arguments_are_classified_without_private_text(self) -> None:
        for args in (
            (RuntimeError("private caption password=secret"),),
            {"error": RuntimeError("private caption password=secret")},
        ):
            template = "failed %s" if isinstance(args, tuple) else "failed %(error)s"
            record_args = (args,) if isinstance(args, dict) else args
            record = logging.LogRecord(
                "test", logging.ERROR, __file__, 1, template, record_args, None
            )
            RedactTelegramBotUrlFilter().filter(record)
            output = RedactTelegramBotUrlFormatter("%(message)s").format(record)
            self.assertEqual(output, "failed RuntimeError")

    def test_everyday_trace_contains_only_start_and_outcome(self) -> None:
        from telegram_share_bot.handlers.trace import _SendTrace
        from telegram_share_bot.media.models import MediaFormat

        trace = _SendTrace("test", "inline", MediaFormat.AUDIO, None, "youtube")
        with self.assertLogs("telegram_share_bot.handlers", level="INFO") as logs:
            for stage in ("start", "download", "audio_analysis", "upload", "complete"):
                trace.event(stage)
        self.assertEqual(len(logs.records), 2)
        self.assertIn("stage=start", logs.output[0])
        self.assertIn("stage=complete", logs.output[1])
        self.assertNotIn("failure=none", logs.output[1])

    def test_concurrent_send_traces_keep_separate_operation_context(self) -> None:
        from telegram_share_bot.handlers.trace import _SendTrace
        from telegram_share_bot.media.models import MediaFormat

        async def run() -> None:
            async def send(operation: str, provider: str) -> None:
                trace = _SendTrace(operation, "direct", MediaFormat.VIDEO, None, provider)
                trace.event("download")
                await asyncio.sleep(0)
                trace.event("complete")

            await asyncio.gather(send("first-op", "youtube"), send("second-op", "tiktok"))

        with self.assertLogs("telegram_share_bot.handlers", level="DEBUG") as logs:
            asyncio.run(run())
        for operation, provider in (("first-op", "youtube"), ("second-op", "tiktok")):
            lines = [line for line in logs.output if f"op={operation} " in line]
            self.assertEqual(len(lines), 2)
            self.assertTrue(all(f"provider={provider} " in line for line in lines))
            self.assertIn("stage=download", lines[0])
            self.assertIn("stage=complete", lines[1])

    def test_configured_rotating_file_redacts_output_and_reuses_handler(self) -> None:
        root = logging.getLogger()
        httpx_logger = logging.getLogger("httpx")
        old_level = root.level
        old_httpx_level = httpx_logger.level
        old_filters = httpx_logger.filters[:]
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "test.log"
            stream = logging.StreamHandler(io.StringIO())
            with patch.object(root, "handlers", [stream]):
                try:
                    configure_logging(log_file=path)
                    configure_logging(log_file=path)
                    files = [
                        h for h in root.handlers
                        if isinstance(h, logging.handlers.RotatingFileHandler)
                    ]
                    self.assertEqual(len(files), 1)
                    self.assertEqual((files[0].maxBytes, files[0].backupCount), (10485760, 3))
                    try:
                        raise RuntimeError("private caption password=secret")
                    except RuntimeError:
                        root.exception("Unexpected operation failure")
                    root.warning("source https://example.com/private-path?signature=secret")
                    files[0].flush()
                    output = path.read_text()
                    self.assertIn("RuntimeError", output)
                    self.assertIn("test_configured_rotating_file", output)
                    for secret in ("private caption", "password", "secret", "example.com"):
                        self.assertNotIn(secret, output)
                    self.assertEqual(httpx_logger.level, logging.WARNING)
                finally:
                    for handler in root.handlers:
                        handler.close()
                    root.setLevel(old_level)
                    httpx_logger.setLevel(old_httpx_level)
                    httpx_logger.filters[:] = old_filters

    def test_filter_redacts_authority_credentials_and_malformed_url_queries(self) -> None:
        record = logging.LogRecord(
            "telegram_share_bot.media",
            logging.WARNING,
            __file__,
            1,
            "failed for https://alice:password@example.com/video?token=secret "
            "and https://bob:private@[broken/path?sig=hidden",
            (),
            None,
        )
        RedactTelegramBotUrlFilter().filter(record)
        message = RedactTelegramBotUrlFormatter("%(message)s").format(record)
        for secret in ("alice", "password", "bob", "private", "token", "secret", "sig", "hidden"):
            self.assertNotIn(secret, message)


if __name__ == "__main__":
    unittest.main()

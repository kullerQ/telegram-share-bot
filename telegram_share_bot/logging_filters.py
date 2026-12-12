"""Logging helpers that keep secrets out of log output."""

from __future__ import annotations

import copy
import logging
import logging.handlers
import os
import re
import traceback
from pathlib import Path
from types import TracebackType
from typing import Any
from urllib.parse import urlsplit, urlunsplit

from telegram_share_bot.platforms.urls import media_source_for_log

# httpx logs: HTTP Request: POST https://api.telegram.org/bot<TOKEN>/<method> "..."
# request.url is an httpx.URL object, not a str — redact via str(value).
_TELEGRAM_BOT_URL_RE = re.compile(
    r"https://api\.telegram\.org/bot[^/\s]+/([A-Za-z0-9_]+)"
)
_TELEGRAM_BOT_TOKEN_RE = re.compile(r"\b\d{6,}:[A-Za-z0-9_-]{20,}\b")
# Any http(s) URL with a query string — remove every query parameter.
_HTTP_URL_WITH_QUERY_RE = re.compile(
    r"https?://[^\s<>\"']+\?[^\s<>\"']+",
    re.IGNORECASE,
)
_HTTP_URL_WITH_USERINFO_RE = re.compile(
    r"https?://[^/\s<>\"']*@[^/\s<>\"']+",
    re.IGNORECASE,
)


def _strip_url_query(match: re.Match[str]) -> str:
    try:
        parts = urlsplit(match.group(0))
        return urlunsplit((parts.scheme, parts.netloc, parts.path, "", ""))
    except ValueError:
        # A malformed URL may still contain credentials or signed values.
        return "<redacted-url>"


def _strip_url_userinfo(match: re.Match[str]) -> str:
    value = match.group(0)
    scheme_end = value.find("://") + 3
    authority = value[scheme_end:].split("/", maxsplit=1)[0]
    host = authority.rsplit("@", maxsplit=1)[-1]
    return value[:scheme_end] + host


_AUTH_HEADER_RE = re.compile(
    r"\b((?:proxy-)?authorization)\s*[:=]\s*(?:basic|bearer)\s+[^\s,;\"']+",
    re.IGNORECASE,
)


def _redact_telegram_secrets(value: str) -> str:
    """Replace Bot API URLs with the method name; mask bare tokens; strip URL queries."""
    text = _AUTH_HEADER_RE.sub(r"\1: <redacted>", value)
    text = _HTTP_URL_WITH_USERINFO_RE.sub(_strip_url_userinfo, text)
    text = _HTTP_URL_WITH_QUERY_RE.sub(_strip_url_query, text)
    text = _TELEGRAM_BOT_URL_RE.sub(r"\1", text)
    return _TELEGRAM_BOT_TOKEN_RE.sub("<redacted-bot-token>", text)


def _redact_value(value: Any) -> Any:
    if isinstance(value, BaseException):
        return type(value).__name__
    text = value if isinstance(value, str) else str(value)
    redacted = _redact_telegram_secrets(text)
    if isinstance(value, str):
        return redacted
    # Replace non-str args (e.g. httpx.URL) when redaction changed the text.
    if redacted != text:
        return redacted
    return value


class RedactTelegramBotUrlFilter(logging.Filter):
    """Rewrite Telegram Bot API URLs/tokens in log record fields."""

    def filter(self, record: logging.LogRecord) -> bool:
        record.msg = _redact_value(record.msg)
        if isinstance(record.args, tuple):
            record.args = tuple(_redact_value(arg) for arg in record.args)
        elif isinstance(record.args, dict):
            record.args = {key: _redact_value(val) for key, val in record.args.items()}
        return True


_HTTP_URL_RE = re.compile(r"""https?://[^\s<>"']+""", re.IGNORECASE)


class RedactTelegramBotUrlFormatter(logging.Formatter):
    """Final-pass redaction after the message is fully formatted."""

    def formatException(
        self,
        ei: tuple[type[BaseException], BaseException, TracebackType | None]
        | tuple[None, None, None],
    ) -> str:
        # External exception messages can contain request data or credentials.
        error = ei[1]
        tb = ei[2]
        traces = []
        seen: set[int] = set()
        while error is not None and id(error) not in seen:
            seen.add(id(error))
            lines = ["Traceback (most recent call last):"]
            for frame, lineno in traceback.walk_tb(tb):
                code = frame.f_code
                lines.append(f'  File "{code.co_filename}", line {lineno}, in {code.co_name}')
            lines.append(type(error).__name__)
            traces.append("\n".join(lines))
            error = error.__cause__ or (None if error.__suppress_context__ else error.__context__)
            tb = error.__traceback__ if error else None
        return "\n\n".join(reversed(traces))

    def format(self, record: logging.LogRecord) -> str:
        if record.exc_info:
            record = copy.copy(record)
            record.exc_text = None
        text = _redact_telegram_secrets(super().format(record))
        text = _HTTP_URL_RE.sub("<redacted-url>", text)
        # Keep general log redaction intact, including arbitrary URLs in exceptions.
        source = getattr(record, "media_source", None)
        if isinstance(source, str):
            text += f" source={media_source_for_log(source)}"
        return text


def configure_logging(
    level: int = logging.INFO,
    log_file: str | Path | None = None,
) -> None:
    """Configure root logging with Telegram secret redaction and optional file logging."""
    root = logging.getLogger()
    root.setLevel(level)
    # Keep Telegram update payloads and HTTP internals out of diagnostic mode.
    mode = os.getenv("LOG_LEVEL", "INFO").strip().upper()
    logging.getLogger("telegram_share_bot").setLevel(
        logging.DEBUG if mode == "DEBUG" else level
    )

    formatter = RedactTelegramBotUrlFormatter(
        fmt="%(asctime)s %(levelname)s %(name)s: %(message)s"
    )
    redact_filter = RedactTelegramBotUrlFilter()

    if not root.handlers:
        stream_handler = logging.StreamHandler()
        stream_handler.setFormatter(formatter)
        stream_handler.addFilter(redact_filter)
        root.addHandler(stream_handler)
    else:
        for existing in root.handlers:
            existing.setFormatter(formatter)
            existing.addFilter(redact_filter)

    httpx_logger = logging.getLogger("httpx")
    httpx_logger.addFilter(redact_filter)
    httpx_logger.setLevel(logging.WARNING)  # Polling requests are routine, not send progress.

    file_target = log_file or os.getenv("LOG_FILE")
    if file_target:
        target_path = Path(file_target)
        try:
            target_path.parent.mkdir(parents=True, exist_ok=True)
            has_file_handler = any(
                isinstance(h, logging.handlers.RotatingFileHandler)
                and getattr(h, "baseFilename", None) == str(target_path.resolve())
                for h in root.handlers
            )
            if not has_file_handler:
                file_handler = logging.handlers.RotatingFileHandler(
                    target_path,
                    maxBytes=10 * 1024 * 1024,
                    backupCount=3,
                    encoding="utf-8",
                )
                file_handler.setFormatter(formatter)
                file_handler.addFilter(redact_filter)
                root.addHandler(file_handler)
        except Exception as exc:
            root.warning("Could not initialize log file at %s: %s", target_path, exc)

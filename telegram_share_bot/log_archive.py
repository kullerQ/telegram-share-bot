"""UTC archives with bounded size, age and ownership."""

import gzip
import logging
import logging.handlers
import os
import re
import shutil
import tempfile
from datetime import UTC, datetime
from pathlib import Path


def positive(name: str, default: int) -> int:
    try:
        value = int(os.getenv(name, str(default)))
        if 0 < value <= 100000:
            return value
    except ValueError:
        pass
    logging.getLogger(__name__).warning("Invalid %s, using %s", name, default)
    return default


def utc_day(timestamp: float) -> str:
    return datetime.fromtimestamp(timestamp, UTC).date().isoformat()


class ArchiveHandler(logging.handlers.RotatingFileHandler):
    def __init__(self, path: Path) -> None:
        self.active = path.absolute()
        self.archive = self.active.parent / "archive"
        if self.archive.is_symlink() or self.active.is_symlink():
            raise OSError("Unsafe log destination")
        self.archive.mkdir(exist_ok=True)
        if not self.active.exists():
            self.active.touch()
        self.days = positive("LOG_RETENTION_DAYS", 30)
        self.total = positive("LOG_MAX_TOTAL_MB", 100) * 1024**2
        self.compress = os.getenv("LOG_COMPRESS", "true").lower() != "false"
        limit = min(positive("LOG_MAX_FILE_MB", 10) * 1024**2, self.total)
        super().__init__(self.active, maxBytes=limit, encoding="utf-8", delay=True)
        self.day = utc_day(self.active.stat().st_mtime) if self.active.exists() else self.today()
        if self.active.exists() and self.active.stat().st_size and self.day != self.today():
            self.doRollover()
        else:
            self.prune()

    @staticmethod
    def today() -> str:
        return datetime.now(UTC).date().isoformat()

    def shouldRollover(self, record: logging.LogRecord) -> bool:
        if self.stream is None:
            self.stream = self._open()
        current = self.stream.tell()
        if not current:
            self.day = self.today()
            return False
        return (
            self.day != self.today()
            or current + len((self.format(record) + "\n").encode()) > self.maxBytes
        )

    def prune(self) -> None:
        if self.archive.is_symlink():
            raise OSError("Unsafe archive directory")
        pattern = re.compile(re.escape(self.active.name) + r"\.(\d{4}-\d\d-\d\d)\.\d{6}(?:\.gz)?")
        used = self.maxBytes  # Reserve room for the active file.
        today = datetime.fromisoformat(self.today())
        for path in sorted(self.archive.iterdir(), reverse=True):
            match = pattern.fullmatch(path.name)
            if not match or path.is_symlink() or not path.is_file():
                continue
            try:
                age = (today - datetime.fromisoformat(match[1])).days
            except ValueError:
                continue
            size = path.stat().st_size
            if age >= self.days or used + size > self.total:
                path.unlink()
            else:
                used += size

    def handleError(self, record: logging.LogRecord) -> None:
        # Never let the default logging error path print unsanitized arguments.
        import sys

        print("Log archive unavailable. Check disk space and permissions.", file=sys.stderr)

    def doRollover(self) -> None:
        if self.stream:
            self.stream.close()
            self.stream = None
        if self.archive.is_symlink() or self.active.is_symlink():
            raise OSError("Unsafe log destination")
        prefix = f"{self.active.name}.{self.day}."
        number = 1
        while True:
            target = self.archive / f"{prefix}{number:06d}"
            compressed = Path(str(target) + ".gz")
            if not any(p.exists() or p.is_symlink() for p in (target, compressed)):
                break
            number += 1
        if self.compress:
            with tempfile.TemporaryDirectory(dir=self.archive) as tmp:
                staging = Path(tmp) / "archive.gz"
                with self.active.open("rb") as src, gzip.open(staging, "wb") as dst:
                    shutil.copyfileobj(src, dst)
                staging.replace(compressed)
            self.active.unlink()
        else:
            self.active.rename(target)
        self.day = self.today()
        self.prune()

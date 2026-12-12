import gzip
import logging
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from telegram_share_bot.log_archive import ArchiveHandler


class ArchiveTests(unittest.TestCase):
    def test_creates_active_file_before_first_record(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "bot.log"
            handler = ArchiveHandler(path)
            try:
                self.assertTrue(path.is_file())
                self.assertEqual(path.read_bytes(), b"")
            finally:
                handler.close()

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "bot.log"
        self.record = logging.makeLogRecord({"msg": "example"})

    def test_rolls_by_day_and_size(self):
        with patch.object(ArchiveHandler, "today", return_value="2026-12-10") as today:
            h = ArchiveHandler(self.path)
            self.addCleanup(h.close)
            h.emit(self.record)
            today.return_value = "2026-12-11"
            h.emit(self.record)
            h.maxBytes = 10
            h.emit(self.record)
            files = sorted(h.archive.glob("*.gz"))
            self.assertEqual(len(files), 2)
            self.assertIn("2026-12-10", files[0].name)
            self.assertEqual(gzip.decompress(files[0].read_bytes()).strip(), b"example")

    def test_prune_only_owned_archives(self):
        archive = self.path.parent / "archive"
        archive.mkdir()
        old = archive / "bot.log.2001-01-02.000001.gz"
        keep = archive / "unrelated.gz"
        old.touch()
        keep.touch()
        self.path.write_text("first")
        os.utime(self.path, (10000, 10000))
        h = ArchiveHandler(self.path)
        self.addCleanup(h.close)
        self.assertFalse(old.exists())
        self.assertTrue(keep.exists())
        h.total = h.maxBytes
        h.emit(self.record)
        h.doRollover()
        self.assertEqual(list(archive.iterdir()), [keep])

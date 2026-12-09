"""Retention checks for the private PDF file archive."""

from __future__ import annotations

import json
import os
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from backend import archive


class ArchiveTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        os.environ["FILE_KEEP_DIR"] = self.tmp.name
        os.environ["FILE_KEEP_ENABLED"] = "true"
        os.environ["FILE_KEEP_DAYS"] = "3"
        os.environ["FILE_KEEP_MAX_MB"] = "1"

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_store_list_and_resolve(self) -> None:
        item_id = archive.store_one("compress", "input", "scan.pdf", b"%PDF-1.4 test")
        self.assertIsNotNone(item_id)
        items = archive.list_items()
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]["tool"], "compress")
        self.assertEqual(items[0]["files"][0]["name"], "scan.pdf")
        stored = items[0]["files"][0]["stored"]
        path = archive.resolve(item_id or "", stored)
        self.assertIsNotNone(path)
        assert path is not None
        self.assertEqual(path.read_bytes(), b"%PDF-1.4 test")
        self.assertIsNone(archive.resolve("../etc", stored))
        self.assertIsNone(archive.resolve(item_id or "", "../meta.json"))

    def test_disabled_writes_nothing(self) -> None:
        os.environ["FILE_KEEP_ENABLED"] = "false"
        self.assertIsNone(archive.store_one("merge", "input", "a.pdf", b"%PDF"))
        self.assertEqual(archive.list_items(), [])

    def test_purge_drops_old_days(self) -> None:
        old = datetime.now(timezone.utc).date() - timedelta(days=5)
        folder = Path(self.tmp.name) / old.isoformat() / "abcdabcdabcdabcd"
        folder.mkdir(parents=True)
        (folder / "meta.json").write_text(json.dumps({"id": "abcdabcdabcdabcd", "epoch": 1}), encoding="utf-8")
        removed = archive.purge()
        self.assertEqual(removed, 1)
        self.assertFalse(folder.exists())
        archive.store_one("split", "output", "page.pdf", b"%PDF-new")
        self.assertEqual(len(archive.list_items()), 1)


if __name__ == "__main__":
    unittest.main()

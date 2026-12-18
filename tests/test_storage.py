from __future__ import annotations

import os
import sqlite3
import tempfile
import unittest
from pathlib import Path

from qq_digest.storage import (
    MAIN_DB_NAME,
    ORIGINALS_DB_NAME,
    migrate_storage,
    read_recorded_storage_dir,
    remember_storage_dir,
    resolve_storage_dir,
)


def write_db(path: Path, value: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path))
    conn.execute("CREATE TABLE t(value TEXT)")
    conn.execute("INSERT INTO t(value) VALUES (?)", (value,))
    conn.commit()
    conn.close()


def read_db(path: Path) -> str:
    conn = sqlite3.connect(str(path))
    try:
        return conn.execute("SELECT value FROM t").fetchone()[0]
    finally:
        conn.close()


class StorageTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name)
        self.default = self.base / "plugin_data"
        self.default.mkdir()

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_custom_dir_is_created(self) -> None:
        target = self.base / "custom" / "digest"
        resolved = resolve_storage_dir(self.default, str(target))
        self.assertEqual(resolved, target)
        self.assertTrue(target.is_dir())

    def test_default_to_custom_copies_both_databases(self) -> None:
        write_db(self.default / MAIN_DB_NAME, "main")
        write_db(self.default / ORIGINALS_DB_NAME, "originals")
        target = self.base / "custom"
        copied = migrate_storage(self.default, target)
        self.assertEqual(set(copied), {MAIN_DB_NAME, ORIGINALS_DB_NAME})
        self.assertEqual(read_db(target / MAIN_DB_NAME), "main")
        self.assertEqual(read_db(target / ORIGINALS_DB_NAME), "originals")
        # 旧文件保留
        self.assertEqual(read_db(self.default / MAIN_DB_NAME), "main")

    def test_recorded_custom_to_new_custom_migrates_from_previous(self) -> None:
        old = self.base / "old"
        write_db(old / MAIN_DB_NAME, "custom-a")
        remember_storage_dir(self.default, old)
        self.assertEqual(read_recorded_storage_dir(self.default), old.resolve())
        new = self.base / "new"
        copied = migrate_storage(self.default, new)
        self.assertEqual(copied, [MAIN_DB_NAME])
        self.assertEqual(read_db(new / MAIN_DB_NAME), "custom-a")

    def test_existing_target_database_is_not_overwritten(self) -> None:
        write_db(self.default / MAIN_DB_NAME, "old-default")
        target = self.base / "existing"
        write_db(target / MAIN_DB_NAME, "keep-me")
        copied = migrate_storage(self.default, target)
        self.assertEqual(copied, [])
        self.assertEqual(read_db(target / MAIN_DB_NAME), "keep-me")


if __name__ == "__main__":
    unittest.main()

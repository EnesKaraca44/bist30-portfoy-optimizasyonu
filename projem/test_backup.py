"""scripts/backup_db.py testleri: çevrimiçi yedek, bütünlük kontrolü, saklama, çıkış kodları."""
import os
import shutil
import sqlite3
import sys
import tempfile
import unittest
from datetime import datetime, timedelta
from unittest.mock import patch

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import testing_db  # noqa: F401  (proje importlarindan once: gercek DB'yi korur, agi kapatir)

from scripts import backup_db  # noqa: E402


class BackupTests(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="mpt_backup_test_")
        self.src = os.path.join(self.tmpdir, "mpt_veritabani.db")
        self.dest = os.path.join(self.tmpdir, "backups")
        conn = sqlite3.connect(self.src)
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("CREATE TABLE t (id INTEGER PRIMARY KEY, ad TEXT)")
        conn.executemany("INSERT INTO t (ad) VALUES (?)", [(f"satır {i} ğüşiöç",) for i in range(500)])
        conn.commit()
        # Bağlantı açık kalır: WAL'da commit edilmiş ama checkpoint edilmemiş veri var
        self.writer = conn

    def tearDown(self):
        self.writer.close()
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def test_backup_creates_valid_copy(self):
        now = datetime(2026, 12, 22, 10, 30, 5)
        path = backup_db.backup_database(self.src, self.dest, keep=5, now=now)
        self.assertEqual(path.name, "mpt_veritabani_20261222_103005.db")
        self.assertTrue(path.is_file())
        self.assertEqual(backup_db.integrity_check(path), "ok")
        conn = sqlite3.connect(str(path))
        try:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM t").fetchone()[0], 500)
            self.assertEqual(conn.execute("PRAGMA journal_mode").fetchone()[0].lower(), "delete")
            self.assertIn("ğüşiöç", conn.execute("SELECT ad FROM t WHERE id=1").fetchone()[0])
        finally:
            conn.close()
        # Kısmi dosya ve yan dosyalar kalmamalı
        leftovers = [n for n in os.listdir(self.dest) if n != path.name]
        self.assertEqual(leftovers, [])

    def test_backup_while_writer_active(self):
        """Uygulama yazarken (açık bağlantı) yedek alınabilir; son commit dahildir."""
        self.writer.execute("INSERT INTO t (ad) VALUES ('son')")
        self.writer.commit()
        path = backup_db.backup_database(self.src, self.dest, keep=0)
        conn = sqlite3.connect(str(path))
        try:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM t").fetchone()[0], 501)
        finally:
            conn.close()

    def test_source_not_modified(self):
        before = os.path.getmtime(self.src), os.path.getsize(self.src)
        backup_db.backup_database(self.src, self.dest, keep=0)
        self.assertEqual((os.path.getmtime(self.src), os.path.getsize(self.src)), before)

    def test_same_second_does_not_overwrite(self):
        now = datetime(2026, 1, 1, 0, 0, 0)
        p1 = backup_db.backup_database(self.src, self.dest, keep=0, now=now)
        p2 = backup_db.backup_database(self.src, self.dest, keep=0, now=now)
        self.assertNotEqual(p1, p2)
        self.assertEqual(p2.name, "mpt_veritabani_20260101_000000_1.db")
        self.assertEqual(backup_db.list_backups(self.dest, "mpt_veritabani"), [p1, p2])

    def test_retention_keeps_newest(self):
        start = datetime(2026, 1, 1, 12, 0, 0)
        os.makedirs(self.dest)
        unrelated = os.path.join(self.dest, "notlar.txt")
        other_db = os.path.join(self.dest, "baska_20200101_000000.db")
        for p in (unrelated, other_db):
            with open(p, "w") as f:
                f.write("x")
        paths = [backup_db.backup_database(self.src, self.dest, keep=3, now=start + timedelta(days=i))
                 for i in range(6)]
        remaining = backup_db.list_backups(self.dest, "mpt_veritabani")
        self.assertEqual(remaining, paths[-3:])
        for p in paths[:3]:
            self.assertFalse(p.exists())
        # Başka dosyalara dokunulmaz
        self.assertTrue(os.path.exists(unrelated))
        self.assertTrue(os.path.exists(other_db))

    def test_keep_zero_keeps_all(self):
        start = datetime(2026, 1, 1)
        for i in range(4):
            backup_db.backup_database(self.src, self.dest, keep=0, now=start + timedelta(hours=i))
        self.assertEqual(len(backup_db.list_backups(self.dest, "mpt_veritabani")), 4)

    def test_integrity_failure_removes_copy(self):
        with patch.object(backup_db, "integrity_check", return_value="*** in database main ***"):
            with self.assertRaises(backup_db.IntegrityCheckError):
                backup_db.backup_database(self.src, self.dest, keep=5)
        self.assertEqual(os.listdir(self.dest), [])

    def test_env_defaults(self):
        with patch.dict(os.environ, {"MPT_DB_PATH": self.src, "BACKUP_DIR": self.dest, "BACKUP_KEEP": "2"}):
            self.assertEqual(str(backup_db.default_db_path()), self.src)
            self.assertEqual(str(backup_db.default_backup_dir()), self.dest)
            self.assertEqual(backup_db.default_keep(), 2)
        with patch.dict(os.environ, {"BACKUP_KEEP": "abc"}):
            with self.assertLogs("backup_db", level="WARNING"):
                self.assertEqual(backup_db.default_keep(), backup_db.DEFAULT_KEEP)

    # --- CLI / çıkış kodları ----------------------------------------------

    def test_main_success(self):
        with patch.dict(os.environ, {"MPT_DB_PATH": self.src, "BACKUP_DIR": self.dest, "BACKUP_KEEP": "1"}):
            for _ in range(3):
                self.assertEqual(backup_db.main(["--quiet"]), backup_db.EXIT_OK)
        self.assertEqual(len(backup_db.list_backups(self.dest, "mpt_veritabani")), 1)

    def test_main_source_missing(self):
        missing = os.path.join(self.tmpdir, "yok.db")
        with self.assertLogs("backup_db", level="ERROR"):
            rc = backup_db.main(["--db", missing, "--dest", self.dest, "--quiet"])
        self.assertEqual(rc, backup_db.EXIT_SOURCE_MISSING)
        self.assertFalse(os.path.exists(missing))

    def test_main_integrity_failed(self):
        with patch.object(backup_db, "integrity_check", return_value="bozuk"), \
                self.assertLogs("backup_db", level="ERROR"):
            rc = backup_db.main(["--db", self.src, "--dest", self.dest, "--quiet"])
        self.assertEqual(rc, backup_db.EXIT_INTEGRITY_FAILED)

    def test_main_unexpected_error(self):
        with patch.object(backup_db, "backup_database", side_effect=OSError("disk dolu")), \
                self.assertLogs("backup_db", level="ERROR"):
            rc = backup_db.main(["--db", self.src, "--dest", self.dest, "--quiet"])
        self.assertEqual(rc, backup_db.EXIT_ERROR)


if __name__ == "__main__":
    unittest.main()

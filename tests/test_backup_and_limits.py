# -*- coding: utf-8 -*-
"""备份校验/恢复闭环与 TMDB HTTP 响应上限测试。"""
import os
import sqlite3
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import app as A
import db_backup
import metadata as M
import settings


class BackupRestoreTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.old_db = A.DB_PATH
        self.old_s = settings._db_path
        self.db = os.path.join(self.tmp.name, "chase.db")
        A.DB_PATH = self.db
        settings.init(self.db)
        A.init_db()

    def tearDown(self):
        A.DB_PATH = self.old_db
        settings._db_path = self.old_s
        self.tmp.cleanup()

    def _set_shows(self, names):
        conn = sqlite3.connect(self.db)
        conn.execute("DELETE FROM shows")
        for n in names:
            conn.execute("INSERT INTO shows(name, created_at) VALUES(?, '2026-01-01 00:00:00')", (n,))
        conn.commit()
        conn.close()

    def _shows(self):
        conn = sqlite3.connect(self.db)
        try:
            return [r[0] for r in conn.execute("SELECT name FROM shows ORDER BY name")]
        finally:
            conn.close()

    def test_verify_and_restore_roundtrip(self):
        self._set_shows(["剧A", "剧B"])
        bak = db_backup.backup_db(self.db, keep=5)
        self.assertTrue(bak and os.path.exists(bak))
        v = db_backup.verify_db(bak)
        self.assertTrue(v["ok"], v)
        self.assertIn("shows", v["tables"])
        # 备份后改库
        self._set_shows(["剧C"])
        self.assertEqual(self._shows(), ["剧C"])
        # 未确认时拒绝恢复
        r = db_backup.restore_db(self.db, bak)
        self.assertFalse(r["ok"])
        self.assertEqual(self._shows(), ["剧C"])
        # 显式确认后恢复成功，并保留恢复前现场副本
        r = db_backup.restore_db(self.db, bak, yes=True)
        self.assertTrue(r["ok"], r)
        self.assertEqual(self._shows(), ["剧A", "剧B"])
        self.assertTrue(r.get("pre_restore") and os.path.exists(r["pre_restore"]))
        pre = sqlite3.connect(r["pre_restore"])
        try:
            got = [x[0] for x in pre.execute("SELECT name FROM shows")]
        finally:
            pre.close()
        self.assertEqual(got, ["剧C"])
        self.assertTrue(db_backup.verify_db(self.db)["ok"])

    def test_verify_rejects_corrupt_and_missing(self):
        bad = os.path.join(self.tmp.name, "bad.db")
        with open(bad, "wb") as f:
            f.write(b"not a sqlite database")
        self.assertFalse(db_backup.verify_db(bad)["ok"])
        self.assertFalse(db_backup.verify_db(bad + "-missing")["ok"])
        self.assertFalse(db_backup.restore_db(self.db, bad, yes=True)["ok"])

    def test_list_backups_and_retention(self):
        self._set_shows(["剧A"])
        b1 = db_backup.backup_db(self.db, keep=2)
        b2 = db_backup.backup_db(self.db, keep=2)
        b3 = db_backup.backup_db(self.db, keep=2)
        rows = db_backup.list_backups(self.db)
        chase = [r for r in rows if r["name"].startswith("chase-")]
        self.assertLessEqual(len(chase), 2)
        self.assertTrue(all(r["size"] > 0 for r in chase))
        self.assertTrue(os.path.exists(b3))
        self.assertFalse(os.path.exists(b1) and os.path.exists(b2) and os.path.exists(b3)
                         and len(chase) == 3)

    def test_cli_list_backup_verify(self):
        self._set_shows(["剧A"])
        self.assertEqual(db_backup.main(["--db", self.db, "--backup", "--keep", "3"]), 0)
        self.assertEqual(db_backup.main(["--db", self.db, "--list"]), 0)
        rows = db_backup.list_backups(self.db)
        bak = [r for r in rows if r["name"].startswith("chase-")][0]["path"]
        self.assertEqual(db_backup.main(["--db", self.db, "--verify", bak]), 0)


class _FakeResp:
    def __init__(self, data):
        self._data = data

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def read(self, n=-1):
        if n is None or n < 0:
            return self._data
        return self._data[:n]


class _FakeOpener:
    def __init__(self, data):
        self._data = data

    def open(self, req, timeout=30):
        return _FakeResp(self._data)


class MetadataLimitsTest(unittest.TestCase):
    def setUp(self):
        self._old_opener = M._opener
        self._old_proxy = M.TMDB_PROXY
        self._old_sleep = M.time.sleep

    def tearDown(self):
        M._opener = self._old_opener
        M.TMDB_PROXY = self._old_proxy
        M.time.sleep = self._old_sleep

    def test_json_response_size_limit(self):
        M.time.sleep = lambda s: None
        big = b"{" + b" " * (M.MAX_JSON_BYTES + 100) + b"}"
        with mock.patch.object(M, "_op", lambda: _FakeOpener(big)):
            with self.assertRaises(ValueError) as cm:
                M._get("https://api.themoviedb.org/3/search/tv?api_key=secret")
            self.assertIn("上限", str(cm.exception))

    def test_normal_json_ok(self):
        M.time.sleep = lambda s: None
        with mock.patch.object(M, "_op", lambda: _FakeOpener(b'{"results": [1]}')):
            self.assertEqual(M._get("https://api.themoviedb.org/3/x"), {"results": [1]})

    def test_image_size_limit(self):
        M.time.sleep = lambda s: None
        big = b"x" * (M.MAX_IMAGE_BYTES + 10)
        with mock.patch.object(M, "_op", lambda: _FakeOpener(big)):
            with self.assertRaises(ValueError) as cm:
                M.image_bytes("/poster.jpg")
            self.assertIn("上限", str(cm.exception))

    def test_proxy_validation(self):
        M._opener = None
        M.TMDB_PROXY = "ftp://proxy:8080"
        with self.assertRaises(ValueError):
            M._op()
        M._opener = None
        M.TMDB_PROXY = "http://user:pass@proxy:8080"
        with self.assertRaises(ValueError):
            M._op()
        M._opener = None
        M.TMDB_PROXY = "http://127.0.0.1:7890"
        self.assertIsNotNone(M._op())

    def test_error_log_does_not_leak_key(self):
        from io import StringIO
        import contextlib
        M.time.sleep = lambda s: None
        buf = StringIO()
        with contextlib.redirect_stdout(buf), \
                mock.patch.object(M, "_op", lambda: _FakeOpener(b"bad-json")):
            with self.assertRaises(Exception):
                M._get("https://api.themoviedb.org/3/x?api_key=TOPSECRET")
        out = buf.getvalue()
        self.assertNotIn("TOPSECRET", out)
        self.assertIn("/3/x", out)


if __name__ == "__main__":
    unittest.main()

# -*- coding: utf-8 -*-
"""数据库迁移/备份与 TMDB single-flight 测试。"""
import os
import sqlite3
import sys
import tempfile
import threading
import time
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import app as A
import metadata as M


class DbTest(unittest.TestCase):
    def setUp(self):
        import settings
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.old_path = A.DB_PATH
        self.old_settings_db = settings._db_path
        self.db = os.path.join(self.tmp.name, "chase.db")
        A.DB_PATH = self.db
        settings.init(self.db)

    def tearDown(self):
        import settings
        A.DB_PATH = self.old_path
        settings._db_path = self.old_settings_db
        self.tmp.cleanup()

    def test_init_db_wal_migration_idempotent(self):
        A.init_db()
        A.init_db()  # 重复执行应幂等
        conn = sqlite3.connect(self.db)
        mode = conn.execute("PRAGMA journal_mode").fetchone()[0].lower()
        self.assertEqual(mode, "wal")
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        for t in ("shows", "logs", "folders", "folder_logs", "folder_snapshots",
                  "task_jobs", "schema_migrations", "settings"):
            self.assertIn(t, tables)
        versions = [r[0] for r in conn.execute("SELECT version FROM schema_migrations ORDER BY version")]
        self.assertEqual(versions, [1, 2, 3, 4, 5, 6])
        tcols = {r[1] for r in conn.execute("PRAGMA table_info(task_jobs)")}
        for col in ("cancel_requested", "progress", "parent_id"):
            self.assertIn(col, tcols)
        idx = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='index'")}
        self.assertIn("idx_task_jobs_dedup", idx)
        self.assertIn("idx_shows_enabled", idx)
        self.assertIn("idx_folder_logs_fid", idx)
        # 旧库缺少的列能被迁移补上
        cols = {r[1] for r in conn.execute("PRAGMA table_info(shows)")}
        self.assertIn("interval_min", cols)
        self.assertIn("tmdb_id", cols)
        self.assertIn("save_cloud", cols)
        conn.close()

    def test_backup_db_creates_readable_copy_and_retention(self):
        A.init_db()
        conn = sqlite3.connect(self.db)
        conn.execute("INSERT INTO shows(name, created_at) VALUES('测试剧', '2026-01-01 00:00:00')")
        conn.commit()
        conn.close()
        # 预置几个旧备份，验证只保留最近 keep 份
        bdir = os.path.join(self.tmp.name, "backups")
        os.makedirs(bdir, exist_ok=True)
        for i in range(3):
            with open(os.path.join(bdir, "chase-2020010%d-000000.db" % (i + 1)), "wb") as f:
                f.write(b"x")
        out = A.backup_db(keep=2)
        self.assertTrue(out and os.path.exists(out))
        self.assertTrue(os.path.basename(out).startswith("chase-"))
        files = sorted(f for f in os.listdir(bdir) if f.startswith("chase-"))
        self.assertLessEqual(len(files), 2)
        c = sqlite3.connect(out)
        row = c.execute("SELECT name FROM shows").fetchone()
        c.close()
        self.assertEqual(row[0], "测试剧")

    def test_backup_db_missing_file(self):
        A.DB_PATH = os.path.join(self.tmp.name, "no-such.db")
        self.assertIsNone(A.backup_db())


class MetadataSingleFlightTest(unittest.TestCase):
    def setUp(self):
        M.clear_lookup_cache()

    def test_single_flight_same_key(self):
        calls = [0]
        lock = threading.Lock()

        def producer():
            with lock:
                calls[0] += 1
            time.sleep(0.15)
            return {"v": 42}

        results = []
        rlock = threading.Lock()

        def worker():
            r = M._cached(("k", "sf"), producer, ttl=60)
            with rlock:
                results.append(r)

        threads = [threading.Thread(target=worker) for _ in range(6)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(5)
        self.assertEqual(calls[0], 1, "同 key 并发查询只应真正执行一次")
        self.assertEqual(results, [{"v": 42}] * 6)

    def test_producer_failure_not_cached_and_waiters_retry(self):
        calls = [0]

        def bad():
            calls[0] += 1
            raise RuntimeError("boom")

        with self.assertRaises(RuntimeError):
            M._cached(("k", "bad"), bad, ttl=60)
        with self.assertRaises(RuntimeError):
            M._cached(("k", "bad"), bad, ttl=60)
        self.assertEqual(calls[0], 2)

    def test_ttl_expiry(self):
        calls = [0]

        def producer():
            calls[0] += 1
            return calls[0]

        self.assertEqual(M._cached(("k", "ttl"), producer, ttl=0.01), 1)
        time.sleep(0.03)
        self.assertEqual(M._cached(("k", "ttl"), producer, ttl=0.01), 2)

    def test_tmdb_semaphore_limits_concurrency(self):
        self.assertEqual(M._tmdb_sem._value, 4)


if __name__ == "__main__":
    unittest.main()

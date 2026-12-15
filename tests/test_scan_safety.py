# -*- coding: utf-8 -*-
"""扫描完整性协议与影视目录任务安全性测试。"""
import json
import os
import sqlite3
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import core
import folders


class FakeAlist(core.Alist):
    """用内存目录树替换 Alist 网络接口。tree[path] = [(name, is_dir, size)] 或 Exception。"""

    def __init__(self, tree):
        super().__init__()
        self.tree = tree
        self.calls = []

    def list_dir_meta(self, path, page=1, per_page=1000):
        self.calls.append(path)
        val = self.tree.get(path)
        if isinstance(val, Exception):
            raise val
        if val is None:
            return [], 0
        return ([{"name": n, "is_dir": d, "size": s} for n, d, s in val], len(val))


class ScanProtocolTest(unittest.TestCase):
    def test_complete_scan(self):
        tree = {
            "/src": [("剧A", True, 0), ("readme.txt", False, 1)],
            "/src/剧A": [("01.mp4", False, 100), ("02.mp4", False, 90)],
        }
        res = FakeAlist(tree).walk("/src", max_files=100, deadline=30)
        self.assertTrue(res.complete)
        self.assertFalse(res.truncated)
        self.assertEqual(res.failed_dirs, [])
        self.assertEqual(res.scanned_dirs, 2)
        self.assertEqual(len(res.files), 3)
        self.assertEqual(res.scanned_files, 3)
        self.assertEqual([r for r, _ in res], ["readme.txt", "剧A/01.mp4", "剧A/02.mp4"])
        # 兼容列表用法
        self.assertEqual(len(res), 3)
        self.assertTrue(bool(res))
        self.assertEqual(res[0][0], "readme.txt")

    def test_subdir_failure_marks_incomplete_but_keeps_files(self):
        tree = {
            "/src": [("A", True, 0), ("B", True, 0)],
            "/src/A": [("01.mp4", False, 100)],
            "/src/B": RuntimeError("timeout"),
        }
        res = FakeAlist(tree).walk("/src", max_files=100, deadline=30)
        self.assertFalse(res.complete)
        self.assertEqual(res.failed_dirs, ["/src/B"])
        self.assertEqual(len(res.files), 1)
        self.assertEqual(res.files[0][0], "A/01.mp4")

    def test_root_failure_raises(self):
        tree = {"/src": RuntimeError("列目录失败")}
        with self.assertRaises(RuntimeError) as cm:
            FakeAlist(tree).walk("/src", max_files=100, deadline=30)
        self.assertIn("无法读取分享根目录", str(cm.exception))

    def test_truncated_by_max_files(self):
        tree = {"/src": [("f%d.mp4" % i, False, i) for i in range(5)]}
        logs = []
        res = FakeAlist(tree).walk("/src", max_files=2, deadline=30, on_log=logs.append)
        self.assertFalse(res.complete)
        self.assertTrue(res.truncated)
        self.assertLessEqual(len(res.files), 2)
        self.assertTrue(any("上限" in m for m in logs))

    def test_timeout_raises(self):
        import time
        tree = {"/src": [("A", True, 0), ("B", True, 0)],
                "/src/A": [("01.mp4", False, 1)],
                "/src/B": [("02.mp4", False, 1)]}
        fa = FakeAlist(tree)
        real = fa.list_dir_meta

        def slow(path, page=1, per_page=1000):
            time.sleep(0.03)
            return real(path, page, per_page)

        fa.list_dir_meta = slow
        with self.assertRaises(RuntimeError) as cm:
            fa.walk("/src", max_files=100, deadline=0.01)
        self.assertIn("扫描超时", str(cm.exception))

    def test_pagination_uses_total(self):
        tree = {"/src": [("f%d.mp4" % i, False, i) for i in range(3)]}
        fa = FakeAlist(tree)
        real = fa.list_dir_meta
        pages = []

        def paged(path, page=1, per_page=1000):
            if page == 1:
                pages.append(1)
                return real(path, 1, 2)[0][:2], 3
            pages.append(2)
            return real(path, 1, 2)[0][2:], 3

        fa.list_dir_meta = paged
        res = fa.walk("/src", max_files=100, deadline=30)
        self.assertTrue(res.complete)
        self.assertEqual(len(res.files), 3)
        self.assertEqual(pages, [1, 2])


class _StopAfter(Exception):
    pass


class FolderRunTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = os.path.join(self.tmp.name, "folders.db")
        folders.init_tables(self.db)
        self.target = os.path.join(self.tmp.name, "lib")
        os.makedirs(self.target, exist_ok=True)
        conn = folders._db(self.db)
        cur = conn.execute(
            "INSERT INTO folders(alist_path,target_path,library,enabled,interval_min,created_at) "
            "VALUES(?,?,?,1,120,'2026-01-01 00:00:00')",
            ("/src/剧", self.target, "电视剧"))
        self.fid = cur.lastrowid
        conn.commit()
        conn.close()
        self._orig = (folders._spawn_bg, folders._scan_urls, folders._write_direct,
                      folders.Alist, folders._after_write)

    def tearDown(self):
        (folders._spawn_bg, folders._scan_urls, folders._write_direct,
         folders.Alist, folders._after_write) = self._orig
        self.tmp.cleanup()

    def _snapshot(self):
        conn = folders._db(self.db)
        row = conn.execute("SELECT value FROM folder_snapshots WHERE folder_id=?",
                           (self.fid,)).fetchone()
        log = dict(conn.execute("SELECT * FROM folder_logs WHERE folder_id=? ORDER BY id DESC LIMIT 1",
                                (self.fid,)).fetchone())
        conn.close()
        return (json.loads(row["value"]) if row and row["value"] else None), log

    def test_partial_scan_keeps_snapshot(self):
        conn = folders._db(self.db)
        conn.execute("INSERT OR REPLACE INTO folder_snapshots(folder_id,value) VALUES(?,?)",
                     (self.fid, json.dumps(["old/01.mp4"])))
        conn.commit()
        conn.close()
        scan = core.ScanResult(files=[("剧/01.mp4", 10)], complete=False,
                               failed_dirs=["/src/剧/B"], scanned_dirs=2, scanned_files=1,
                               elapsed_seconds=0.1)
        folders.Alist = lambda: mock.Mock(walk=mock.Mock(return_value=scan))
        folders._scan_urls = lambda p: {}
        folders._write_direct = lambda *a, **k: (["S|剧|1|1"], [], 0, [], [os.path.join(self.target, "剧")], 0)
        folders._after_write = lambda *a, **k: None
        folders._spawn_bg = lambda *a, **k: None
        r = folders.run_folder(self.db, self.fid)
        self.assertEqual(r["status"], "partial")
        snap, log = self._snapshot()
        self.assertEqual(snap, ["old/01.mp4"], "部分扫描不得覆盖完整快照")
        self.assertEqual(log["status"], "partial")
        self.assertIn("不完整", log["details"])

    def test_complete_scan_updates_snapshot(self):
        conn = folders._db(self.db)
        conn.execute("INSERT OR REPLACE INTO folder_snapshots(folder_id,value) VALUES(?,?)",
                     (self.fid, json.dumps(["old/gone.mp4", "S|剧|1|1"])))
        conn.commit()
        conn.close()
        scan = core.ScanResult(files=[("剧/01.mp4", 10)], complete=True, scanned_dirs=1,
                               scanned_files=1, elapsed_seconds=0.1)
        folders.Alist = lambda: mock.Mock(walk=mock.Mock(return_value=scan))
        folders._scan_urls = lambda p: {}
        folders._write_direct = lambda *a, **k: (["S|剧|1|1"], [], 0, [], [], 0)
        folders._after_write = lambda *a, **k: None
        folders._spawn_bg = lambda *a, **k: None
        r = folders.run_folder(self.db, self.fid)
        self.assertEqual(r["status"], "completed")
        snap, log = self._snapshot()
        self.assertIn("S|剧|1|1", snap)
        # 完整扫描里已不存在的旧条目应从快照移除，后续若重新出现会再次写入
        self.assertNotIn("old/gone.mp4", snap)
        self.assertEqual(log["status"], "completed")

    def test_failed_write_not_in_snapshot(self):
        scan = core.ScanResult(files=[("剧/01.mp4", 10), ("剧/02.mp4", 10)], complete=True,
                               scanned_dirs=1, scanned_files=2, elapsed_seconds=0.1)
        folders.Alist = lambda: mock.Mock(walk=mock.Mock(return_value=scan))
        folders._scan_urls = lambda p: {}
        # 第一集写入成功，第二集失败（既不 ok 也不 skip）
        folders._write_direct = lambda *a, **k: (["S|剧|1|1"], [], 1, ["02.mp4"], [], 0)
        folders._after_write = lambda *a, **k: None
        folders._spawn_bg = lambda *a, **k: None
        r = folders.run_folder(self.db, self.fid)
        self.assertEqual(r["status"], "completed_with_errors")
        snap, log = self._snapshot()
        self.assertIn("S|剧|1|1", snap)
        self.assertNotIn("S|剧|1|2", snap, "写入失败的条目不能进入快照")

    def test_root_failure_releases_fid_and_marks_failed(self):
        folders.Alist = lambda: mock.Mock(walk=mock.Mock(side_effect=RuntimeError("无法读取分享根目录: x")))
        folders._spawn_bg = lambda *a, **k: None
        # 加速 walk 重试等待
        with mock.patch.object(folders.time, "sleep", lambda s: None):
            r = folders.run_folder(self.db, self.fid)
        self.assertEqual(r["status"], "failed")
        _, log = self._snapshot()
        self.assertEqual(log["status"], "failed")
        self.assertIn("失败", log["details"])
        # 失败后同一个 fid 仍可再次执行（fid 占用已释放，状态已落盘）
        scan = core.ScanResult(files=[], complete=True, scanned_dirs=1, scanned_files=0)
        folders.Alist = lambda: mock.Mock(walk=mock.Mock(return_value=scan))
        r2 = folders.run_folder(self.db, self.fid)
        self.assertEqual(r2["status"], "empty")

    def test_missing_folder(self):
        r = folders.run_folder(self.db, 9999)
        self.assertFalse(r["ok"])
        self.assertIn("不存在", r["msg"])

    def test_write_direct_uses_tmp_and_atomic_mv(self):
        scripts = []

        def fake_exec(script, timeout=600):
            scripts.append(script)
            # 模拟所有条目写入成功
            n = script.count("echo OK")
            return 0, "\n".join("OK%d" % i for i in range(200)), ""

        with mock.patch.object(folders, "exec_script", fake_exec), \
                mock.patch.object(folders.stage, "nfo_files", lambda *a, **k: [("tvshow.nfo", "<tvshow/>")]):
            ok, skip, errs, samples, dirs, dedup = folders._write_direct(
                self.target, [("k1", {"rel": "剧A/Season 01/剧A - S01E01 - 标题.strm",
                                     "url_rel": "剧A/01.mp4", "season": 1})],
                False, "/alist/src", existing={})
        self.assertEqual(errs, 0)
        self.assertIn("k1", ok)
        self.assertTrue(scripts)
        joined = "\n".join(scripts)
        self.assertIn(".chase_tmp", joined, "写入应先落到临时文件")
        self.assertIn("mv -f", joined, "临时文件写完后原子替换")
        self.assertIn("base64 -d", joined)
        self.assertIn("cmp -s -", joined)


if __name__ == "__main__":
    unittest.main()

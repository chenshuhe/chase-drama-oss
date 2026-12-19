# -*- coding: utf-8 -*-
"""多源影视同步测试：统一扫描契约、本地 direct、多源并存、迁移与回滚、来源 API。"""
import json
import os
import shutil
import sqlite3
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import app as A
import db_backup
import folders
import metadata
import settings
from sources import LocalDirectorySourceAdapter, ScanResult, MediaFile
from sources.alist_adapter import AlistSourceAdapter


def _write(path, data=b"video-data"):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "wb") as f:
        f.write(data)


def _sample_tree(root):
    """按需求文档 13.2 准备本地样例目录（files 可直接放进 movies/ 或 tv/ 作为来源根）。"""
    _write(os.path.join(root, "movies", "星际穿越 (2014)", "星际穿越 (2014).mkv"), b"movie-interstellar")
    _write(os.path.join(root, "movies", "测试电影 (2020)", "测试电影 (2020).mp4"), b"movie-test")
    _write(os.path.join(root, "tv", "测试剧", "Season 01", "测试剧 S01E01.mkv"), b"episode-1")
    _write(os.path.join(root, "tv", "测试剧", "Season 01", "测试剧 S01E02.mkv"), b"episode-2")


class FakeAlist:
    """可替换 list_dir_meta/walk 的 Alist 替身（不访问网络）。"""

    def __init__(self, tree):
        self.tree = tree

    def list_dir_meta(self, path, page=1, per_page=1000):
        val = self.tree.get(path)
        if isinstance(val, Exception):
            raise val
        if val is None:
            return [], 0
        return ([{"name": n, "is_dir": d, "size": s} for n, d, s in val], len(val))

    def walk(self, root, max_files=None, on_log=None, deadline=None):
        import core
        res = core.ScanResult()
        prefix = root.rstrip("/")
        root_norm = prefix or "/"
        stack = [root]
        while stack:
            cur = stack.pop()
            try:
                items, _total = self.list_dir_meta(cur)
            except Exception as exc:
                if (cur.rstrip("/") or "/") == root_norm:
                    res.error = "无法读取分享根目录: %s" % exc
                    raise RuntimeError(res.error) from exc
                res.failed_dirs.append(cur)
                continue
            res.scanned_dirs += 1
            for it in items or []:
                name = it.get("name") or ""
                full = cur.rstrip("/") + "/" + name
                if it.get("is_dir"):
                    stack.append(full)
                else:
                    rel = full[len(prefix):].lstrip("/") if full.startswith(prefix) else full
                    res.files.append((rel, int(it.get("size") or 0)))
                    if max_files and len(res.files) >= max_files:
                        res.truncated = True
                        res.scanned_files = len(res.files)
                        res.complete = False
                        return res
        res.scanned_files = len(res.files)
        res.complete = (not res.truncated) and (not res.failed_dirs) and not res.error
        return res


EMBY_LIBS = [
    {"ItemId": "lib-movies", "LibraryOptions": {"PathInfos": [{"Path": "/media/movies"}]}},
    {"ItemId": "lib-tv", "LibraryOptions": {"PathInfos": [{"Path": "/media/tv"}]}},
]


class FakeEmby:
    libs = [dict(x) for x in EMBY_LIBS]
    calls = []
    fail_update = False

    def api(self, path, method="GET", data=None, retry=True, timeout=60):
        type(self).calls.append((path, method, data))
        if path == "/Library/VirtualFolders":
            return list(type(self).libs)
        if path == "/Library/Media/Updated":
            if type(self).fail_update:
                raise RuntimeError("emby timeout")
            return {}
        return {}


class AdapterContractTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.root = os.path.join(self.tmp.name, "sample-local")
        _sample_tree(self.root)

    def tearDown(self):
        self.tmp.cleanup()

    def test_alist_adapter_returns_unified_scan_result(self):
        tree = {"/src": [("剧A", True, 0), ("readme.txt", False, 1)],
                "/src/剧A": [("01.mp4", False, 100), ("02.mp4", False, 90)]}
        ad = AlistSourceAdapter(client_factory=lambda: FakeAlist(tree))
        res = ad.scan({"id": 1, "source_root": "/src"})
        self.assertIsInstance(res, ScanResult)
        self.assertTrue(res.complete)
        self.assertEqual(res.scanned_count, 3)
        self.assertEqual(res.failed_dirs, [])
        self.assertEqual(res.errors, [])
        self.assertTrue(res.started_at and res.finished_at)
        mf = [f for f in res.files if f.relative_path == "剧A/01.mp4"][0]
        self.assertEqual(mf.locator_type, "alist_path")
        self.assertEqual(mf.locator, "剧A/01.mp4")
        self.assertEqual(mf.size, 100)
        self.assertEqual(mf.source_id, 1)
        self.assertTrue(ad.get_identity({"source_root": "/src"}, mf).startswith("alist:/src/"))

    def test_alist_adapter_partial_marks_incomplete(self):
        tree = {"/src": [("A", True, 0), ("B", True, 0)],
                "/src/A": [("01.mp4", False, 100)],
                "/src/B": RuntimeError("timeout")}
        res = AlistSourceAdapter(client_factory=lambda: FakeAlist(tree)).scan({"source_root": "/src"})
        self.assertFalse(res.complete)
        self.assertEqual(res.failed_dirs, ["/src/B"])
        self.assertTrue(res.errors)
        self.assertEqual(len(res.files), 1)

    def test_alist_adapter_root_failure_raises(self):
        tree = {"/src": RuntimeError("无法读取分享根目录")}
        with mock.patch("time.sleep", lambda s: None):
            with self.assertRaises(RuntimeError):
                AlistSourceAdapter(client_factory=lambda: FakeAlist(tree)).scan({"source_root": "/src"})

    def test_local_scan_recursive_and_fingerprint(self):
        ad = LocalDirectorySourceAdapter()
        res = ad.scan({"id": 3, "source_root": self.root})
        self.assertIsInstance(res, ScanResult)
        self.assertTrue(res.complete)
        self.assertEqual(len(res.files), 4)
        self.assertFalse(res.failed_dirs)
        self.assertTrue(res.started_at and res.finished_at)
        rels = [f.relative_path for f in res.files]
        self.assertEqual(rels, sorted(rels))
        ep = [f for f in res.files if f.name == "测试剧 S01E01.mkv"][0]
        self.assertEqual(ep.extension, ".mkv")
        self.assertEqual(ep.locator_type, "local_path")
        self.assertTrue(os.path.isabs(ep.locator))
        self.assertIsNotNone(ep.mtime_ns)
        ident = ad.get_identity({"source_root": self.root}, ep)
        self.assertIn(ep.relative_path, ident)
        self.assertIn(str(ep.size), ident)
        self.assertTrue(ident.startswith(ep.relative_path))
        # 解析：电影/剧集/季/集复用同一套命名规则（按来源根目录分别解析）
        tv_root = os.path.join(self.root, "tv")
        tv_res = ad.scan({"source_root": tv_root})
        entries, dupes, unresolved = folders._parse_files(tv_res.files, False)
        self.assertIn("S|测试剧|1|1", entries)
        self.assertIn("S|测试剧|1|2", entries)
        self.assertEqual(entries["S|测试剧|1|1"]["source_rel"],
                         "测试剧/Season 01/测试剧 S01E01.mkv")
        movies_res = ad.scan({"source_root": os.path.join(self.root, "movies")})
        mentries, _d, _u = folders._parse_files(movies_res.files, True)
        self.assertTrue(any(k.startswith("M|") for k in mentries))

    def test_local_root_missing_raises_not_empty(self):
        ad = LocalDirectorySourceAdapter()
        missing = os.path.join(self.root, "does-not-exist")
        with self.assertRaises(RuntimeError):
            ad.scan({"source_root": missing})
        v = ad.validate({"source_root": missing})
        self.assertFalse(v["ok"])
        self.assertIn("不存在", v["msg"])

    def test_local_path_safety(self):
        ad = LocalDirectorySourceAdapter()
        for bad in ("relative/path", os.path.join(self.root, "..", "escape"), "/", "C:\\"):
            with self.assertRaises(ValueError, msg=bad):
                ad.normalize_root(bad)
        # 允许根目录白名单
        with mock.patch.dict(os.environ, {"LOCAL_SOURCE_ROOTS": os.path.join(self.tmp.name, "other")}):
            with mock.patch.object(settings, "get", return_value=""):
                with self.assertRaises(ValueError):
                    ad.normalize_root(self.root)

    def test_local_subdir_failure_incomplete(self):
        os.makedirs(os.path.join(self.root, "movies", "bad"), exist_ok=True)
        _write(os.path.join(self.root, "movies", "bad", "x.mkv"), b"1")
        ad = LocalDirectorySourceAdapter()
        real = os.scandir

        def fake_scandir(path):
            if os.path.basename(str(path)) == "bad":
                raise PermissionError("denied")
            return real(path)

        with mock.patch("sources.local_adapter.os.scandir", side_effect=fake_scandir):
            res = ad.scan({"source_root": os.path.join(self.root, "movies")})
        self.assertFalse(res.complete)
        self.assertIn("bad", res.failed_dirs)
        self.assertTrue(res.errors)
        self.assertEqual(len(res.files), 2)

    def test_local_root_permission_raises(self):
        ad = LocalDirectorySourceAdapter()
        with mock.patch("sources.local_adapter.os.scandir", side_effect=PermissionError("denied")):
            with self.assertRaises(RuntimeError) as cm:
                ad.scan({"source_root": os.path.join(self.root, "movies")})
        self.assertIn("无法读取", str(cm.exception))

    def test_local_truncated_and_exclude_and_ext(self):
        ad = LocalDirectorySourceAdapter()
        res = ad.scan({"source_root": os.path.join(self.root, "movies")}, max_files=1, deadline=30)
        self.assertTrue(res.truncated)
        self.assertFalse(res.complete)
        self.assertLessEqual(len(res.files), 1)
        res2 = ad.scan({"source_root": os.path.join(self.root, "movies"),
                        "exclude_patterns": "*.mp4"})
        self.assertTrue(res2.complete)
        self.assertEqual([f.extension for f in res2.files], [".mkv"])
        res3 = ad.scan({"source_root": os.path.join(self.root, "movies"), "include_ext": ".mp4"})
        self.assertEqual(len(res3.files), 1)
        self.assertEqual(res3.files[0].extension, ".mp4")

    def test_local_cancel_checkpoint(self):
        class Stop(Exception):
            pass

        ad = LocalDirectorySourceAdapter()

        def cancel():
            raise Stop()

        with self.assertRaises(Stop):
            ad.scan({"source_root": self.root}, cancel_check=cancel)

    def test_local_validate_reports_counts_and_write_perm(self):
        ad = LocalDirectorySourceAdapter()
        v = ad.validate({"source_root": os.path.join(self.root, "tv"), "write_nfo": True})
        self.assertTrue(v["ok"])
        self.assertTrue(v["exists"] and v["readable"] and v["writable"])
        self.assertEqual(v["video_count"], 2)
        with mock.patch("sources.local_adapter.os.access",
                        side_effect=lambda p, mode: mode != os.W_OK):
            v2 = ad.validate({"source_root": os.path.join(self.root, "tv"), "write_nfo": True})
        self.assertFalse(v2["ok"])
        self.assertIn("不可写", v2["msg"])

    def test_local_symlink_escape_and_follow(self):
        ad = LocalDirectorySourceAdapter()
        outside = os.path.join(self.tmp.name, "outside.mkv")
        _write(outside, b"secret")
        link = os.path.join(self.root, "movies", "escape.mkv")
        try:
            os.symlink(outside, link)
        except (OSError, NotImplementedError):
            self.skipTest("当前环境不支持创建符号链接")
        res = ad.scan({"source_root": os.path.join(self.root, "movies")})
        self.assertFalse(res.complete)
        self.assertTrue(any("越界符号链接" in e for e in res.errors))
        self.assertNotIn("escape.mkv", [f.relative_path for f in res.files])

    def test_local_follow_symlink_cycle_detected(self):
        ad = LocalDirectorySourceAdapter()
        d = os.path.join(self.root, "movies")
        loop = os.path.join(d, "loop")
        try:
            os.symlink(d, loop, target_is_directory=True)
        except (OSError, NotImplementedError):
            self.skipTest("当前环境不支持创建目录符号链接")
        res = ad.scan({"source_root": d, "follow_symlinks": 1})
        self.assertFalse(res.complete)
        self.assertTrue(any("循环" in e for e in res.errors))


class LocalDirectSyncTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.db = os.path.join(self.tmp.name, "chase.db")
        self.old_db = A.DB_PATH
        self.old_s = settings._db_path
        A.DB_PATH = self.db
        settings.init(self.db)
        settings.save({"NFO_OVERWRITE": "0"})
        folders.init_tables(self.db)
        self.root = os.path.join(self.tmp.name, "sample-local")
        _sample_tree(self.root)
        self.src_movies = os.path.join(self.root, "movies")
        self.src_tv = os.path.join(self.root, "tv")
        FakeEmby.calls = []
        FakeEmby.fail_update = False
        FakeEmby.libs = [dict(x) for x in EMBY_LIBS]
        self.patches = [
            mock.patch.object(folders, "Emby", FakeEmby),
            mock.patch.object(folders, "_tmdb_ok", lambda s: True),
            mock.patch.object(metadata, "search_series",
                              lambda *a, **k: {"id": 100, "release_date": "2014-01-01",
                                               "first_air_date": "2020-01-01", "overview": "plot"}),
            mock.patch.object(metadata, "season_full",
                              lambda *a, **k: {"name": "第 1 季", "overview": "season plot"}),
        ]
        for p in self.patches:
            p.start()

    def tearDown(self):
        for p in reversed(self.patches):
            p.stop()
        A.DB_PATH = self.old_db
        settings._db_path = self.old_s
        self.tmp.cleanup()

    def _source(self, name, root, library, emby_path, **kw):
        conn = folders._db(self.db)
        cur = conn.execute(
            "INSERT INTO media_sources(name,source_type,source_root,target_mode,target_path,"
            "emby_path,library,enabled,interval_min,write_nfo,follow_symlinks,created_at,updated_at) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (name, "local", root, "direct", kw.get("target_path", root), emby_path, library,
             1, 120, int(kw.get("write_nfo", 1)), int(kw.get("follow_symlinks", 0)), "", ""))
        conn.commit()
        sid = cur.lastrowid
        conn.close()
        return sid

    def _snap(self, sid):
        conn = folders._db(self.db)
        row = conn.execute("SELECT value FROM media_source_snapshots WHERE source_id=?",
                           (sid,)).fetchone()
        conn.close()
        return json.loads(row["value"]) if row and row["value"] else None

    def _log(self, sid):
        conn = folders._db(self.db)
        row = conn.execute("SELECT * FROM media_source_logs WHERE source_id=? ORDER BY id DESC LIMIT 1",
                           (sid,)).fetchone()
        conn.close()
        return dict(row) if row else None

    def test_movies_direct_nfo_no_strm_no_touch(self):
        sid = self._source("本地电影", self.src_movies, "电影", "/media/movies")
        before = {}
        for root, _dirs, files in os.walk(self.src_movies):
            for fn in files:
                p = os.path.join(root, fn)
                st = os.stat(p)
                before[p] = (st.st_size, st.st_mtime_ns, open(p, "rb").read())
        r = folders.run_source(self.db, sid)
        self.assertEqual(r["status"], "completed", r.get("details"))
        self.assertEqual(r["new"], 2)
        # NFO 在真实视频所在目录，且没有生成任何 strm
        self.assertTrue(os.path.isfile(os.path.join(self.src_movies, "星际穿越 (2014)", "movie.nfo")))
        self.assertTrue(os.path.isfile(os.path.join(self.src_movies, "测试电影 (2020)", "movie.nfo")))
        for root, _dirs, files in os.walk(self.src_movies):
            for fn in files:
                self.assertFalse(fn.endswith(".strm"), fn)
        # 原始视频内容、名称、mtime 均未改变
        for p, (size, mtime_ns, data) in before.items():
            st = os.stat(p)
            self.assertEqual(st.st_size, size)
            self.assertEqual(st.st_mtime_ns, mtime_ns)
            self.assertEqual(open(p, "rb").read(), data)
        self.assertIn("<movie>", open(os.path.join(self.src_movies, "星际穿越 (2014)", "movie.nfo"),
                                      encoding="utf-8").read())
        snap = self._snap(sid)
        self.assertEqual(len(snap), 2)
        log = self._log(sid)
        self.assertEqual(log["status"], "completed")
        self.assertEqual(log["total_count"], 2)
        self.assertEqual(log["new_count"], 2)
        self.assertEqual(log["incomplete_count"], 0)
        # Emby 批量刷新：只发一次 /Library/Media/Updated，包含两个电影目录
        upd = [c for c in FakeEmby.calls if c[0] == "/Library/Media/Updated"]
        self.assertEqual(len(upd), 1)
        paths = [u["Path"] for u in upd[0][2]["Updates"]]
        self.assertTrue(any(p.startswith("/media/movies/星际穿越 (2014)") for p in paths))
        self.assertTrue(any(p.startswith("/media/movies/测试电影 (2020)") for p in paths))
        # manifest 登记生成的 NFO
        conn = folders._db(self.db)
        arts = [r[0] for r in conn.execute(
            "SELECT artifact_path FROM media_source_artifacts WHERE source_id=?", (sid,)).fetchall()]
        conn.close()
        self.assertEqual(len(arts), 2)
        self.assertTrue(all(a.endswith("movie.nfo") for a in arts))

    def test_tv_direct_nfo(self):
        sid = self._source("本地剧集", self.src_tv, "电视剧", "/media/tv")
        r = folders.run_source(self.db, sid)
        self.assertEqual(r["status"], "completed", r.get("details"))
        show_dir = os.path.join(self.src_tv, "测试剧")
        season_dir = os.path.join(show_dir, "Season 01")
        self.assertTrue(os.path.isfile(os.path.join(show_dir, "tvshow.nfo")))
        self.assertTrue(os.path.isfile(os.path.join(season_dir, "season.nfo")))
        self.assertIn("<tvshow>", open(os.path.join(show_dir, "tvshow.nfo"), encoding="utf-8").read())
        self.assertIn("<season>", open(os.path.join(season_dir, "season.nfo"), encoding="utf-8").read())
        for root, _dirs, files in os.walk(self.src_tv):
            for fn in files:
                self.assertFalse(fn.endswith(".strm"), fn)
        self.assertEqual(len(self._snap(sid)), 2)
        upd = [c for c in FakeEmby.calls if c[0] == "/Library/Media/Updated"]
        self.assertEqual(len(upd), 1)
        paths = [u["Path"] for u in upd[0][2]["Updates"]]
        self.assertIn("/media/tv/测试剧/Season 01", paths)
        self.assertIn("/media/tv/测试剧", paths)

    def test_incremental_add_change_delete(self):
        sid = self._source("本地电影", self.src_movies, "电影", "/media/movies")
        r1 = folders.run_source(self.db, sid)
        self.assertEqual(r1["new"], 2)
        # 再同步无变化：不应重复写 NFO，也不应再请求 Emby
        FakeEmby.calls.clear()
        r2 = folders.run_source(self.db, sid)
        self.assertEqual(r2["status"], "completed")
        self.assertEqual(r2["new"], 0)
        self.assertEqual(r2["changed"], 0)
        self.assertEqual([c for c in FakeEmby.calls if c[0] == "/Library/Media/Updated"], [])
        # 新增视频
        new_dir = os.path.join(self.src_movies, "新片 (2021)")
        new_file = os.path.join(new_dir, "新片 (2021).mkv")
        _write(new_file, b"new-movie")
        r3 = folders.run_source(self.db, sid)
        self.assertEqual(r3["status"], "completed")
        self.assertGreaterEqual(r3["new"], 1)
        self.assertTrue(os.path.isfile(os.path.join(new_dir, "movie.nfo")))
        self.assertEqual(len(self._snap(sid)), 3)
        # 修改已有视频（大小变化）
        with open(new_file, "ab") as f:
            f.write(b"-modified")
        r4 = folders.run_source(self.db, sid)
        self.assertGreaterEqual(r4["changed"], 1)
        log4 = self._log(sid)
        self.assertGreaterEqual(log4["changed_count"], 1)
        # 删除视频：只记录 missing，不删除其他文件
        other = os.path.join(self.src_movies, "星际穿越 (2014)", "星际穿越 (2014).mkv")
        os.remove(other)
        r5 = folders.run_source(self.db, sid)
        self.assertEqual(r5["status"], "completed")
        self.assertTrue(any("不删除任何原视频" in x for x in r5["details"]))
        self.assertTrue(os.path.isfile(new_file))
        self.assertTrue(os.path.isfile(os.path.join(self.src_movies, "测试电影 (2020)", "测试电影 (2020).mp4")))
        self.assertEqual(len(self._snap(sid)), 2)
        # 缺失文件被移出快照；其余文件仍在
        self.assertNotIn("星际穿越 (2014)/星际穿越 (2014).mkv", self._snap(sid))

    def test_write_nfo_disabled(self):
        sid = self._source("只扫描", self.src_movies, "电影", "/media/movies", write_nfo=0)
        r = folders.run_source(self.db, sid)
        self.assertEqual(r["status"], "completed")
        for root, _dirs, files in os.walk(self.src_movies):
            for fn in files:
                self.assertFalse(fn.endswith((".nfo", ".strm")), fn)
        upd = [c for c in FakeEmby.calls if c[0] == "/Library/Media/Updated"]
        self.assertEqual(len(upd), 1)
        self.assertTrue(any("NFO 生成已关闭" in x for x in r["details"]))

    def test_existing_user_nfo_protected_and_generated_nfo_updated(self):
        user_dir = os.path.join(self.src_movies, "星际穿越 (2014)")
        user_nfo = os.path.join(user_dir, "movie.nfo")
        with open(user_nfo, "w", encoding="utf-8") as f:
            f.write("USER-CUSTOM-NFO")
        settings.save({"NFO_OVERWRITE": "1"})
        sid = self._source("本地电影", self.src_movies, "电影", "/media/movies")
        r = folders.run_source(self.db, sid)
        self.assertEqual(r["status"], "completed")
        # 用户已有 NFO 不在 manifest 中：即使开启覆盖也保留
        self.assertEqual(open(user_nfo, encoding="utf-8").read(), "USER-CUSTOM-NFO")
        self.assertTrue(any("保留用户已有 NFO" in x for x in r["details"]))
        # 另一个目录由程序生成 movie.nfo，manifest 登记后可被覆盖更新
        gen_nfo = os.path.join(self.src_movies, "测试电影 (2020)", "movie.nfo")
        self.assertTrue(os.path.isfile(gen_nfo))
        old = open(gen_nfo, encoding="utf-8").read()
        with mock.patch.object(metadata, "search_series",
                               lambda *a, **k: {"id": 777, "release_date": "2020-01-01",
                                                "overview": "new plot"}):
            r2 = folders.run_source(self.db, sid, forced=True)
        new = open(gen_nfo, encoding="utf-8").read()
        self.assertNotEqual(old, new)
        self.assertIn("777", new)
        self.assertEqual(open(user_nfo, encoding="utf-8").read(), "USER-CUSTOM-NFO")
        self.assertIn(r2["status"], ("completed", "completed_with_errors"))

    def test_emby_unmapped_and_timeout(self):
        FakeEmby.libs = [{"ItemId": "other", "LibraryOptions": {"PathInfos": [{"Path": "/other"}]}}]
        sid = self._source("本地电影", self.src_movies, "电影", "/media/movies")
        r = folders.run_source(self.db, sid)
        self.assertEqual(r["status"], "completed_with_errors")
        self.assertIn("未匹配到任何媒体库", r["emby"]["msg"])
        self.assertTrue(any("[emby]" in x for x in r["details"]))
        self.assertEqual(len(json.loads(self._log(sid)["details"])), 4)
        # 恢复库映射，但 Emby API 超时：文件/NFO 已写完且原视频不被修改
        FakeEmby.libs = [{"ItemId": "lib-movies", "LibraryOptions": {"PathInfos": [{"Path": "/media/movies"}]}}]
        FakeEmby.fail_update = True
        sid2 = self._source("本地剧集", self.src_tv, "电视剧", "/media/movies")
        r2 = folders.run_source(self.db, sid2)
        self.assertEqual(r2["status"], "completed_with_errors")
        self.assertIn("Emby 刷新失败", r2["emby"]["msg"])
        self.assertTrue(os.path.isfile(os.path.join(self.src_tv, "测试剧", "tvshow.nfo")))
        self.assertEqual(open(os.path.join(self.src_tv, "测试剧", "Season 01", "测试剧 S01E01.mkv"), "rb").read(),
                         b"episode-1")

    def test_partial_scan_keeps_snapshot(self):
        sid = self._source("本地电影", self.src_movies, "电影", "/media/movies")
        folders.run_source(self.db, sid)
        old_snap = self._snap(sid)
        self.assertIsInstance(old_snap, dict)
        # 新增一个文件，同时模拟扫描不完整（子目录失败）
        new_dir = os.path.join(self.src_movies, "新片 (2022)")
        _write(os.path.join(new_dir, "新片 (2022).mkv"), b"new")
        ad = LocalDirectorySourceAdapter()
        real = ad.scan({"id": sid, "source_root": self.src_movies})
        partial = ScanResult(files=list(real.files), complete=False, scanned_count=len(real.files),
                             failed_dirs=["broken"], errors=["目录读取失败 broken"])
        fake_ad = mock.Mock()
        fake_ad.scan = mock.Mock(return_value=partial)
        fake_ad.get_identity = ad.get_identity
        with mock.patch.object(folders, "_adapter_for", return_value=fake_ad):
            r = folders.run_source(self.db, sid)
        self.assertEqual(r["status"], "partial")
        self.assertIn("未更新快照", " ".join(r["details"]))
        self.assertEqual(self._snap(sid), old_snap)
        log = self._log(sid)
        self.assertEqual(log["status"], "partial")
        self.assertEqual(log["incomplete_count"], 1)

    def test_root_missing_fails_keeps_snapshot(self):
        sid = self._source("本地剧集", self.src_tv, "电视剧", "/media/tv")
        folders.run_source(self.db, sid)
        old_snap = self._snap(sid)
        shutil.rmtree(self.src_tv)
        r = folders.run_source(self.db, sid)
        self.assertEqual(r["status"], "failed")
        self.assertTrue(any("失败" in x for x in r["details"]))
        self.assertEqual(self._snap(sid), old_snap)
        log = self._log(sid)
        self.assertEqual(log["status"], "failed")
        self.assertGreaterEqual(log["error_count"], 1)

    def test_two_local_sources_isolated_and_conflict_report(self):
        sid1 = self._source("来源A", self.src_movies, "电影", "/media/movies")
        sid2 = self._source("来源B", self.root, "混合", "/media")
        folders.run_source(self.db, sid1)
        folders.run_source(self.db, sid2)
        snap1, snap2 = self._snap(sid1), self._snap(sid2)
        self.assertEqual(len(snap1), 2)
        self.assertEqual(len(snap2), 4)
        logs = folders._db(self.db).execute("SELECT source_id FROM media_source_logs").fetchall()
        self.assertEqual({r["source_id"] for r in logs}, {sid1, sid2})
        conf = folders.list_source_conflicts(self.db)
        self.assertGreaterEqual(conf["count"], 1)
        self.assertEqual(conf["conflicts"][0]["type"], "path_overlap")
        # 禁用一个来源不影响另一个来源的结果
        conn = folders._db(self.db)
        conn.execute("UPDATE media_sources SET enabled=0 WHERE id=?", (sid1,))
        conn.commit()
        conn.close()
        got = folders.list_sources(self.db)["sources"]
        self.assertEqual({s["id"]: s["enabled"] for s in got}[sid1], 0)
        self.assertEqual(_snapshot_key_count(self.db, sid2), 4)

    # ------------------------------------------------------------ 本地同步修复/优化回归
    def test_nested_local_layout_categories(self):
        root = os.path.join(self.tmp.name, "nested")
        _write(os.path.join(root, "movies", "分类A", "星际穿越 (2014)", "星际穿越 (2014).mkv"), b"m1")
        _write(os.path.join(root, "movies", "分类B", "测试电影 (2020)", "4K", "测试电影 (2020).mp4"), b"m2")
        _write(os.path.join(root, "tv", "剧集", "国产剧", "测试剧", "Season 01", "测试剧 S01E01.mkv"), b"e1")
        _write(os.path.join(root, "tv", "剧集", "国产剧", "测试剧", "Season 01", "测试剧 S01E02.mkv"), b"e2")
        sid = self._source("嵌套电影", os.path.join(root, "movies"), "电影", "/media/movies")
        r = folders.run_source(self.db, sid)
        self.assertEqual(r["status"], "completed", r.get("details"))
        self.assertEqual(r["new"], 2)
        self.assertEqual(r["unresolved"], 0)
        self.assertTrue(os.path.isfile(os.path.join(
            root, "movies", "分类A", "星际穿越 (2014)", "movie.nfo")))
        self.assertTrue(os.path.isfile(os.path.join(
            root, "movies", "分类B", "测试电影 (2020)", "4K", "movie.nfo")))
        self.assertEqual(len(self._snap(sid)), 2)
        sid2 = self._source("嵌套剧集", os.path.join(root, "tv"), "电视剧", "/media/tv")
        r2 = folders.run_source(self.db, sid2)
        self.assertEqual(r2["status"], "completed", r2.get("details"))
        self.assertEqual(r2["unresolved"], 0)
        show_dir = os.path.join(root, "tv", "剧集", "国产剧", "测试剧")
        self.assertTrue(os.path.isfile(os.path.join(show_dir, "tvshow.nfo")))
        self.assertTrue(os.path.isfile(os.path.join(show_dir, "Season 01", "season.nfo")))
        self.assertEqual(len(self._snap(sid2)), 2)

    def test_single_show_and_movie_at_root(self):
        tv_root = os.path.join(self.tmp.name, "single-show")
        _write(os.path.join(tv_root, "Season 01", "测试剧 S01E01.mkv"), b"e1")
        sid = self._source("单剧根", tv_root, "电视剧", "/media/tv")
        r = folders.run_source(self.db, sid)
        self.assertEqual(r["status"], "completed", r.get("details"))
        self.assertTrue(os.path.isfile(os.path.join(tv_root, "tvshow.nfo")))
        self.assertTrue(os.path.isfile(os.path.join(tv_root, "Season 01", "season.nfo")))
        nfo = open(os.path.join(tv_root, "tvshow.nfo"), encoding="utf-8").read()
        self.assertIn("single-show", nfo)
        movie_root = os.path.join(self.tmp.name, "single-movie")
        _write(os.path.join(movie_root, "测试电影 (2020).mkv"), b"m1")
        sid2 = self._source("单影根", movie_root, "电影", "/media/movies")
        r2 = folders.run_source(self.db, sid2)
        self.assertEqual(r2["status"], "completed", r2.get("details"))
        self.assertTrue(os.path.isfile(os.path.join(movie_root, "movie.nfo")))

    def test_multiple_movies_at_root_report_error(self):
        root = os.path.join(self.tmp.name, "flat-root")
        _write(os.path.join(root, "电影A (2020).mkv"), b"a")
        _write(os.path.join(root, "电影B (2021).mkv"), b"b")
        sid = self._source("根多片", root, "电影", "/media/movies")
        r = folders.run_source(self.db, sid)
        self.assertEqual(r["status"], "completed_with_errors", r.get("details"))
        self.assertFalse(os.path.isfile(os.path.join(root, "movie.nfo")))
        self.assertTrue(any("独立目录" in x for x in r["details"]))

    def test_rm_and_m4v_parsed(self):
        root = os.path.join(self.tmp.name, "exts")
        _write(os.path.join(root, "星际穿越 (2014)", "星际穿越 (2014).m4v"), b"m1")
        _write(os.path.join(root, "测试电影 (2020)", "测试电影 (2020).rm"), b"m2")
        sid = self._source("扩展名", root, "电影", "/media/movies")
        r = folders.run_source(self.db, sid)
        self.assertEqual(r["status"], "completed", r.get("details"))
        self.assertEqual(r["new"], 2)
        self.assertEqual(r["unresolved"], 0)

    def test_missing_nfo_repaired_incrementally(self):
        sid = self._source("本地电影", self.src_movies, "电影", "/media/movies")
        folders.run_source(self.db, sid)
        nfo = os.path.join(self.src_movies, "星际穿越 (2014)", "movie.nfo")
        os.remove(nfo)
        FakeEmby.calls.clear()
        r = folders.run_source(self.db, sid)
        self.assertEqual(r["status"], "completed", r.get("details"))
        self.assertTrue(os.path.isfile(nfo))
        self.assertIn("补写缺失 NFO", " ".join(r["details"]))
        upd = [c for c in FakeEmby.calls if c[0] == "/Library/Media/Updated"]
        self.assertEqual(len(upd), 1)
        paths = [u["Path"] for u in upd[0][2]["Updates"]]
        self.assertIn("/media/movies/星际穿越 (2014)", paths)
        # 无变化的再次同步不应重复写/重复通知
        FakeEmby.calls.clear()
        r2 = folders.run_source(self.db, sid)
        self.assertEqual(r2["status"], "completed")
        self.assertEqual([c for c in FakeEmby.calls if c[0] == "/Library/Media/Updated"], [])

    def test_enable_nfo_later_backfills(self):
        os.remove(os.path.join(self.src_movies, "星际穿越 (2014)", "movie.nfo")) if os.path.isfile(
            os.path.join(self.src_movies, "星际穿越 (2014)", "movie.nfo")) else None
        sid = self._source("先关闭", self.src_movies, "电影", "/media/movies", write_nfo=0)
        folders.run_source(self.db, sid)
        self.assertFalse(os.path.isfile(os.path.join(self.src_movies, "星际穿越 (2014)", "movie.nfo")))
        conn = folders._db(self.db)
        conn.execute("UPDATE media_sources SET write_nfo=1 WHERE id=?", (sid,))
        conn.commit()
        conn.close()
        r = folders.run_source(self.db, sid)
        self.assertEqual(r["status"], "completed", r.get("details"))
        self.assertTrue(os.path.isfile(os.path.join(self.src_movies, "星际穿越 (2014)", "movie.nfo")))
        self.assertTrue(os.path.isfile(os.path.join(self.src_movies, "测试电影 (2020)", "movie.nfo")))

    def test_unmatched_movie_excluded_from_emby_refresh(self):
        sid = self._source("本地电影", self.src_movies, "电影", "/media/movies")
        with mock.patch.object(folders, "_tmdb_ok", lambda s: s != "星际穿越 (2014)"):
            r = folders.run_source(self.db, sid)
        self.assertEqual(r["status"], "completed", r.get("details"))
        self.assertFalse(os.path.isfile(os.path.join(
            self.src_movies, "星际穿越 (2014)", "movie.nfo")))
        self.assertTrue(os.path.isfile(os.path.join(
            self.src_movies, "测试电影 (2020)", "movie.nfo")))
        snap = self._snap(sid)
        self.assertNotIn("星际穿越 (2014)/星际穿越 (2014).mkv", snap)
        upd = [c for c in FakeEmby.calls if c[0] == "/Library/Media/Updated"]
        paths = [u["Path"] for u in upd[0][2]["Updates"]]
        self.assertFalse(any("星际穿越" in p for p in paths))
        self.assertTrue(any("测试电影" in p for p in paths))

    def test_preview_recognizes_movie_library_by_english_name(self):
        sid = self._source("英文电影库", self.src_movies, "Movies", "/media/movies")
        pv = folders.preview_source(self.db, sid)
        self.assertTrue(pv["ok"])
        self.assertEqual(pv["entries"], 2)
        self.assertEqual(pv["unmatched_count"], 0)
        self.assertTrue(any(x.endswith("movie.nfo") for x in pv["nfo_plan_sample"]))

    def test_preview_skips_unmatched_movie_nfo(self):
        sid = self._source("本地电影", self.src_movies, "电影", "/media/movies")
        with mock.patch.object(folders, "_tmdb_ok", lambda s: s != "星际穿越 (2014)"):
            pv = folders.preview_source(self.db, sid)
        self.assertEqual(pv["unmatched_count"], 1)
        self.assertFalse(any("星际穿越" in x for x in pv["nfo_plan_sample"]))
        self.assertTrue(any("测试电影" in x for x in pv["nfo_plan_sample"]))

    def test_legacy_missing_last_status_falls_back_to_latest_log(self):
        sid = self._source("兼容老状态", self.src_movies, "电影", "/media/movies")
        conn = folders._db(self.db)
        conn.execute("UPDATE media_sources SET last_status='' WHERE id=?", (sid,))
        conn.execute(
            "INSERT INTO media_source_logs(source_id,source_type,source_name,started_at,status) "
            "VALUES(?,?,?,?,'completed')", (sid, "local", "兼容老状态", "2026-01-01 00:00:00"))
        conn.commit()
        conn.close()
        rows = folders.list_sources(self.db)["sources"]
        row = [r for r in rows if r["id"] == sid][0]
        self.assertEqual(row["last_status"], "completed")


def _snapshot_key_count(db, sid):
    conn = folders._db(db)
    row = conn.execute("SELECT value FROM media_source_snapshots WHERE source_id=?", (sid,)).fetchone()
    conn.close()
    return len(json.loads(row["value"]))


class MultiSourceCoexistTest(unittest.TestCase):
    """Alist + 本地来源并存：来源隔离、不完整不推进快照、单源失败不影响其他来源。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.db = os.path.join(self.tmp.name, "chase.db")
        self.old_db = A.DB_PATH
        self.old_s = settings._db_path
        A.DB_PATH = self.db
        settings.init(self.db)
        settings.save({"NFO_OVERWRITE": "0"})
        folders.init_tables(self.db)
        self.addCleanup(self._cleanup)
        conn = folders._db(self.db)
        cur = conn.execute(
            "INSERT INTO media_sources(name,source_type,source_root,target_mode,target_path,emby_path,"
            "library,enabled,interval_min,write_nfo,created_at,updated_at) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
            ("Alist 剧集", "alist", "/src/剧", "strm", self._libdir("tv"), self._libdir("tv"),
             "电视剧", 1, 120, 1, "", ""))
        self.alist_sid = cur.lastrowid
        self.local_root = os.path.join(self.tmp.name, "local-movies")
        _sample_tree(self.local_root)
        cur = conn.execute(
            "INSERT INTO media_sources(name,source_type,source_root,target_mode,target_path,emby_path,"
            "library,enabled,interval_min,write_nfo,created_at,updated_at) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
            ("本地电影", "local", os.path.join(self.local_root, "movies"), "direct",
             os.path.join(self.local_root, "movies"), "/media/movies", "电影", 1, 120, 1, "", ""))
        self.local_sid = cur.lastrowid
        conn.commit()
        conn.close()

    def _libdir(self, name):
        p = os.path.join(self.tmp.name, "lib", name)
        os.makedirs(p, exist_ok=True)
        return p

    def _cleanup(self):
        A.DB_PATH = self.old_db
        settings._db_path = self.old_s
        self.tmp.cleanup()

    def test_alist_and_local_coexist_with_isolated_state(self):
        tree = {"/src/剧": [("测试剧", True, 0)],
                "/src/剧/测试剧": [("01.mp4", False, 100), ("02.mp4", False, 100)]}
        fake_alist = FakeAlist(tree)
        written = []

        def fake_write_direct(target, items, is_movie, alist_path="", existing=None, artifact_sink=None):
            ok = [k for k, _v in items]
            for k in ok:
                dst = os.path.join(target, items[[x[0] for x in items].index(k)][1]["rel"])
                written.append(dst)
                if artifact_sink:
                    artifact_sink("strm", dst)
            dirs = [os.path.join(target, v["rel"].split("/")[0]) for _k, v in items]
            return ok, [], 0, [], list(dict.fromkeys(dirs)), 0

        with mock.patch.object(folders, "Alist", lambda: fake_alist), \
                mock.patch.object(folders, "_scan_urls", lambda p: {}), \
                mock.patch.object(folders, "_write_direct", fake_write_direct), \
                mock.patch.object(folders, "_spawn_bg", lambda *a, **k: None), \
                mock.patch.object(folders, "Emby", FakeEmby), \
                mock.patch.object(folders, "_tmdb_ok", lambda s: True), \
                mock.patch.object(metadata, "search_series", lambda *a, **k: {}), \
                mock.patch.object(metadata, "season_full", lambda *a, **k: {}):
            r_alist = folders.run_source(self.db, self.alist_sid)
            self.assertEqual(r_alist["status"], "completed", r_alist.get("details"))
            r_local = folders.run_source(self.db, self.local_sid)
            self.assertEqual(r_local["status"], "completed", r_local.get("details"))
            # Alist 来源的 STRM 写到了 Alist 目标目录，本地目录没有 strm
            self.assertTrue(any(p.startswith(self._libdir("tv")) for p in written))
            for root, _d, files in os.walk(self.local_root):
                for fn in files:
                    self.assertFalse(fn.endswith(".strm"))
            # 两个来源快照互不覆盖：Alist 是列表，本地是 dict
            conn = folders._db(self.db)
            s1 = json.loads(conn.execute("SELECT value FROM media_source_snapshots WHERE source_id=?",
                                         (self.alist_sid,)).fetchone()["value"])
            s2 = json.loads(conn.execute("SELECT value FROM media_source_snapshots WHERE source_id=?",
                                         (self.local_sid,)).fetchone()["value"])
            conn.close()
            self.assertIsInstance(s1, list)
            self.assertIn("S|测试剧|1|1", s1)
            self.assertIsInstance(s2, dict)
            self.assertEqual(len(s2), 2)
            # 每个来源独立日志
            conn = folders._db(self.db)
            logs = conn.execute("SELECT source_id, source_type, status FROM media_source_logs "
                                "ORDER BY id").fetchall()
            conn.close()
            self.assertEqual([(r["source_id"], r["source_type"]) for r in logs],
                             [(self.alist_sid, "alist"), (self.local_sid, "local")])
            self.assertTrue(all(r["status"] == "completed" for r in logs))
            # 本地来源失败不影响 Alist 来源结果/快照
            shutil.rmtree(os.path.join(self.local_root, "movies"))
            r_fail = folders.run_source(self.db, self.local_sid)
            self.assertEqual(r_fail["status"], "failed")
            conn = folders._db(self.db)
            s1b = json.loads(conn.execute("SELECT value FROM media_source_snapshots WHERE source_id=?",
                                          (self.alist_sid,)).fetchone()["value"])
            s2b = json.loads(conn.execute("SELECT value FROM media_source_snapshots WHERE source_id=?",
                                          (self.local_sid,)).fetchone()["value"])
            conn.close()
            self.assertEqual(s1b, s1)
            self.assertEqual(s2b, s2)
            # Alist 子目录失败 -> 不推进快照
            tree["/src/剧/测试剧"] = RuntimeError("timeout")
            fake_alist.tree = {"/src/剧": [("测试剧", True, 0), ("B", True, 0)],
                               "/src/剧/测试剧": RuntimeError("timeout"),
                               "/src/剧/B": [("x.mp4", False, 10)]}
            with mock.patch("time.sleep", lambda s: None):
                r_part = folders.run_source(self.db, self.alist_sid)
            self.assertEqual(r_part["status"], "partial")
            conn = folders._db(self.db)
            s1c = json.loads(conn.execute("SELECT value FROM media_source_snapshots WHERE source_id=?",
                                          (self.alist_sid,)).fetchone()["value"])
            conn.close()
            self.assertEqual(s1c, s1)


LEGACY_SCHEMA = """
CREATE TABLE shows (id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT);
CREATE TABLE settings (key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE folders (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    alist_path TEXT NOT NULL UNIQUE,
    target_path TEXT NOT NULL,
    library TEXT NOT NULL DEFAULT '',
    enabled INTEGER DEFAULT 1,
    interval_min INTEGER DEFAULT 120,
    last_sync TEXT DEFAULT '',
    last_msg TEXT DEFAULT '',
    last_new INTEGER DEFAULT 0,
    created_at TEXT DEFAULT ''
);
CREATE TABLE folder_snapshots (folder_id INTEGER PRIMARY KEY, value TEXT);
CREATE TABLE folder_logs (
    id INTEGER PRIMARY KEY AUTOINCREMENT, folder_id INTEGER, alist_path TEXT,
    started_at TEXT, finished_at TEXT, status TEXT,
    new_count INTEGER DEFAULT 0, skip_count INTEGER DEFAULT 0,
    error_count INTEGER DEFAULT 0, details TEXT DEFAULT '[]'
);
"""


class LegacyMigrationTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.db = os.path.join(self.tmp.name, "old.db")

    def tearDown(self):
        self.tmp.cleanup()

    def _make_old_db(self):
        conn = sqlite3.connect(self.db)
        conn.executescript(LEGACY_SCHEMA)
        conn.execute("INSERT INTO folders(id,alist_path,target_path,library,enabled,interval_min,"
                     "last_sync,last_msg,last_new,created_at) VALUES(?,?,?,?,?,?,?,?,?,?)",
                     (1, "/每日更新/电影", "/media/电影", "电影", 1, 60,
                      "2026-01-01 10:00:00", "完成", 3, "2025-12-01 00:00:00"))
        conn.execute("INSERT INTO folders(id,alist_path,target_path,library,enabled,interval_min,"
                     "last_sync,last_msg,last_new,created_at) VALUES(?,?,?,?,?,?,?,?,?,?)",
                     (2, "/每日更新/剧集", "/media/剧集", "电视剧", 0, 240,
                      "2026-01-02 11:00:00", "停用", 0, "2025-12-02 00:00:00"))
        conn.execute("INSERT INTO folder_snapshots(folder_id,value) VALUES(?,?)",
                     (1, json.dumps(["S|旧剧|1|1", "M|旧电影"])))
        conn.execute("INSERT INTO folder_logs(folder_id,alist_path,started_at,finished_at,status,"
                     "new_count,skip_count,error_count,details) VALUES(?,?,?,?,?,?,?,?,?)",
                     (1, "/每日更新/电影", "2026-01-01 09:59:00", "2026-01-01 10:00:00",
                      "completed", 3, 5, 1, '["ok"]'))
        conn.execute("INSERT INTO folder_logs(folder_id,alist_path,started_at,finished_at,status,"
                     "new_count,skip_count,error_count,details) VALUES(?,?,?,?,?,?,?,?,?)",
                     (2, "/每日更新/剧集", "2026-01-02 10:59:00", "2026-01-02 11:00:00",
                      "partial", 0, 2, 0, '["partial"]'))
        conn.commit()
        conn.close()

    def test_migration_preserves_fields_snapshot_logs_and_backs_up(self):
        self._make_old_db()
        folders.init_tables(self.db)
        backups = [f for f in db_backup.list_backups(self.db)
                   if os.path.basename(f["path"]).startswith("pre-migration-")]
        self.assertTrue(backups, "迁移前必须生成 pre-migration 备份")
        conn = folders._db(self.db)
        rows = [dict(r) for r in conn.execute("SELECT * FROM media_sources ORDER BY id").fetchall()]
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[0]["source_type"], "alist")
        self.assertEqual(rows[0]["source_root"], "/每日更新/电影")
        self.assertEqual(rows[0]["target_path"], "/media/电影")
        self.assertEqual(rows[0]["library"], "电影")
        self.assertEqual(rows[0]["enabled"], 1)
        self.assertEqual(rows[0]["interval_min"], 60)
        self.assertEqual(rows[0]["target_mode"], "strm")
        self.assertEqual(rows[0]["last_sync"], "2026-01-01 10:00:00")
        self.assertEqual(rows[0]["last_msg"], "完成")
        self.assertEqual(rows[0]["last_new"], 3)
        self.assertEqual(rows[0]["legacy_folder_id"], 1)
        self.assertEqual(rows[1]["legacy_folder_id"], 2)
        self.assertEqual(rows[1]["enabled"], 0)
        # 快照保留
        snap = conn.execute("SELECT value FROM media_source_snapshots WHERE source_id=?",
                            (rows[0]["id"],)).fetchone()
        self.assertEqual(json.loads(snap["value"]), ["S|旧剧|1|1", "M|旧电影"])
        self.assertIsNone(conn.execute("SELECT 1 FROM media_source_snapshots WHERE source_id=?",
                                       (rows[1]["id"],)).fetchone())
        # 日志保留（含旧日志 id 关联）
        logs = [dict(r) for r in conn.execute(
            "SELECT * FROM media_source_logs ORDER BY id").fetchall()]
        self.assertEqual(len(logs), 2)
        self.assertEqual(logs[0]["source_id"], rows[0]["id"])
        self.assertEqual(logs[0]["new_count"], 3)
        self.assertEqual(logs[0]["skipped_count"], 5)
        self.assertEqual(logs[0]["error_count"], 1)
        self.assertEqual(logs[0]["legacy_log_id"], 1)
        self.assertEqual(logs[1]["status"], "partial")
        self.assertEqual(logs[1]["incomplete_count"], 1)
        self.assertTrue(conn.execute("SELECT 1 FROM media_migrations WHERE name=?",
                                     ("folders_to_media_sources_v1",)).fetchone())
        conn.close()
        # 幂等：重复执行不重复添加来源/日志
        folders.init_tables(self.db)
        conn = folders._db(self.db)
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM media_sources").fetchone()[0], 2)
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM media_source_logs").fetchone()[0], 2)
        conn.close()

    def test_rollback_by_restoring_pre_migration_backup(self):
        self._make_old_db()
        folders.init_tables(self.db)
        backup = [f for f in db_backup.list_backups(self.db)
                  if os.path.basename(f["path"]).startswith("pre-migration-")][0]["path"]
        out = db_backup.restore_db(self.db, backup, yes=True)
        self.assertTrue(out["ok"], out)
        conn = sqlite3.connect(self.db)
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM folders").fetchone()[0], 2)
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM folder_snapshots").fetchone()[0], 1)
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM folder_logs").fetchone()[0], 2)
        # 备份在迁移前生成：新表为空
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM media_sources").fetchone()[0], 0)
        conn.close()

    def test_migration_failure_rolls_back_and_keeps_old_data(self):
        self._make_old_db()
        with mock.patch.object(folders, "_verify_legacy_migration",
                               side_effect=RuntimeError("迁移校验失败")):
            with self.assertRaises(RuntimeError):
                folders.init_tables(self.db)
        conn = sqlite3.connect(self.db)
        conn.row_factory = sqlite3.Row
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM folders").fetchone()[0], 2)
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM folder_snapshots").fetchone()[0], 1)
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM folder_logs").fetchone()[0], 2)
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM media_sources").fetchone()[0], 0)
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM media_migrations").fetchone()[0], 0)
        conn.close()
        # 修复后重试可正常迁移且不重复
        folders.init_tables(self.db)
        folders.init_tables(self.db)
        conn = sqlite3.connect(self.db)
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM media_sources").fetchone()[0], 2)
        conn.close()

    def test_legacy_api_compat(self):
        self._make_old_db()
        old_db = A.DB_PATH
        old_s = settings._db_path
        A.DB_PATH = self.db
        settings.init(self.db)
        try:
            folders.init_tables(self.db)
            client = A.app.test_client()
            r = client.get("/api/folders")
            self.assertEqual(r.status_code, 200)
            rows = r.get_json()["folders"]
            self.assertEqual(len(rows), 2)
            self.assertEqual({x["alist_path"] for x in rows}, {"/每日更新/电影", "/每日更新/剧集"})
            self.assertEqual({x["id"] for x in rows}, {1, 2})
            self.assertEqual(rows[0]["library"], "电影")
            # 旧编辑接口：alist_path -> source_root
            r2 = client.post("/api/folders/1", json={"alist_path": "/新路径/电影", "library": "电影2",
                                                     "interval_min": 90})
            self.assertEqual(r2.status_code, 200, r2.get_json())
            conn = folders._db(self.db)
            row = conn.execute("SELECT * FROM media_sources WHERE legacy_folder_id=1").fetchone()
            conn.close()
            self.assertEqual(row["source_root"], "/新路径/电影")
            self.assertEqual(row["library"], "电影2")
            self.assertEqual(row["interval_min"], 90)
            # 旧日志接口仍可读
            logs = client.get("/api/folders/logs").get_json()["logs"]
            self.assertEqual(len(logs), 2)
            self.assertIn("folder_id", logs[0])
            self.assertIsInstance(logs[0]["details"], list)
            # 新 API 列表同时暴露来源字段
            srcs = client.get("/api/sources").get_json()["sources"]
            self.assertEqual(len(srcs), 2)
            self.assertTrue(all("last_complete" in s for s in srcs))
            # 旧删除接口只删配置不动物理文件
            r3 = client.post("/api/folders/2/delete")
            self.assertEqual(r3.status_code, 200)
            self.assertEqual(client.get("/api/folders").get_json()["folders"][0]["id"], 1)
        finally:
            A.DB_PATH = old_db
            settings._db_path = old_s


class SourceApiTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.db = os.path.join(self.tmp.name, "chase.db")
        self.old_db = A.DB_PATH
        self.old_s = settings._db_path
        A.DB_PATH = self.db
        settings.init(self.db)
        settings.save({"NFO_OVERWRITE": "0"})
        folders.init_tables(self.db)
        self.src = os.path.join(self.tmp.name, "movies")
        _write(os.path.join(self.src, "星际穿越 (2014)", "星际穿越 (2014).mkv"), b"m")
        FakeEmby.calls = []
        FakeEmby.fail_update = False
        FakeEmby.libs = [dict(x) for x in EMBY_LIBS]
        self.client = A.app.test_client()

    def tearDown(self):
        A.DB_PATH = self.old_db
        settings._db_path = self.old_s
        self.tmp.cleanup()

    def test_source_crud_validation_test_preview_delete(self):
        # 本地来源必须填 Emby 路径；不接受 mirror 模式
        r = self.client.post("/api/sources/create", json={
            "name": "x", "source_type": "local", "source_root": self.src,
            "library": "电影", "emby_path": ""})
        self.assertEqual(r.status_code, 400)
        self.assertIn("Emby 路径", r.get_json()["msg"])
        r = self.client.post("/api/sources/create", json={
            "name": "x", "source_type": "local", "source_root": self.src,
            "library": "电影", "emby_path": "/media/movies", "target_mode": "mirror"})
        self.assertEqual(r.status_code, 400)
        self.assertIn("mirror", r.get_json()["msg"])
        # 正常创建
        with mock.patch.object(folders, "Emby", FakeEmby), \
                mock.patch.object(folders, "_tmdb_ok", lambda s: True):
            r = self.client.post("/api/sources/create", json={
                "name": "本地电影", "source_type": "local", "source_root": self.src,
                "emby_path": "/media/movies", "library": "电影", "interval_min": 60,
                "write_nfo": True, "follow_symlinks": False})
        self.assertEqual(r.status_code, 200, r.get_json())
        sid = r.get_json()["id"]
        # 重复来源路径 409
        rdup = self.client.post("/api/sources/create", json={
            "name": "重复", "source_type": "local", "source_root": self.src,
            "emby_path": "/media/movies", "library": "电影"})
        self.assertEqual(rdup.status_code, 409)
        # 列表字段
        lst = self.client.get("/api/sources").get_json()
        self.assertEqual(len(lst["sources"]), 1)
        s = lst["sources"][0]
        for key in ("name", "source_type", "source_root", "target_mode", "emby_path", "library",
                    "enabled", "interval_min", "last_status", "last_total", "last_changed",
                    "last_errors", "last_complete", "last_incomplete", "next_sync"):
            self.assertIn(key, s)
        # 测试来源：目录可读、视频数、Emby 映射
        with mock.patch.object(folders, "Emby", FakeEmby):
            t = self.client.post("/api/sources/%d/test" % sid, json={}).get_json()
        self.assertTrue(t["ok"])
        self.assertEqual(t["video_count"], 1)
        self.assertTrue(t["emby"]["ok"])
        # 执行前预览：只读，不写 NFO、不更新快照
        with mock.patch.object(folders, "Emby", FakeEmby), \
                mock.patch.object(folders, "_tmdb_ok", lambda s: True):
            p = self.client.post("/api/sources/%d/preview" % sid).get_json()
        self.assertTrue(p["ok"])
        self.assertEqual(p["total"], 1)
        self.assertEqual(p["new"], 1)
        self.assertTrue(p["never_delete"])
        self.assertFalse(os.path.exists(os.path.join(self.src, "星际穿越 (2014)", "movie.nfo")))
        conn = folders._db(self.db)
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM media_source_snapshots").fetchone()[0], 0)
        conn.close()
        # 编辑 / 启停 / 间隔
        r = self.client.post("/api/sources/%d" % sid, json={"interval_min": 30, "name": "改名"})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.get_json()["source"]["interval_min"], 30)
        self.assertEqual(r.get_json()["source"]["name"], "改名")
        self.assertEqual(self.client.post("/api/sources/%d" % sid, json={"interval_min": 1}).status_code, 400)
        self.assertTrue(self.client.post("/api/sources/%d/toggle" % sid, json={"enabled": False}).get_json()["ok"])
        self.assertEqual(self.client.get("/api/sources").get_json()["sources"][0]["enabled"], 0)
        self.assertTrue(self.client.post("/api/sources/%d/interval" % sid, json={"interval_min": 45}).get_json()["ok"])
        # 来源类型不可修改
        bad = self.client.post("/api/sources/%d" % sid, json={"source_type": "alist"})
        self.assertEqual(bad.status_code, 400)
        # 删除：只删配置，原视频保留
        d = self.client.post("/api/sources/%d/delete" % sid).get_json()
        self.assertTrue(d["ok"])
        self.assertEqual(self.client.get("/api/sources").get_json()["sources"], [])
        self.assertTrue(os.path.isfile(os.path.join(self.src, "星际穿越 (2014)", "星际穿越 (2014).mkv")))

    def test_alist_source_create_and_validate(self):
        tree = {"/src/剧": [("01.mp4", False, 10)]}
        fake = FakeAlist(tree)
        with mock.patch.object(folders, "Alist", lambda: fake), mock.patch.object(folders, "Emby", FakeEmby):
            r = self.client.post("/api/sources/create", json={
                "name": "Alist 剧集", "source_type": "alist", "source_root": "/src/剧",
                "target_path": "/media/tv", "emby_path": "/media/tv", "library": "电视剧"})
            self.assertEqual(r.status_code, 200, r.get_json())
            sid = r.get_json()["id"]
            t = self.client.post("/api/sources/%d/test" % sid, json={}).get_json()
        self.assertTrue(t["ok"])
        self.assertIn("Alist", t["msg"])
        src = self.client.get("/api/sources").get_json()["sources"][0]
        self.assertEqual(src["target_mode"], "strm")
        self.assertEqual(src["source_root"], "/src/剧")
        # Alist 不允许 direct
        bad = self.client.post("/api/sources/create", json={
            "name": "bad", "source_type": "alist", "source_root": "/src/x",
            "target_path": "/media/x", "library": "电影", "target_mode": "direct"})
        self.assertEqual(bad.status_code, 400)


if __name__ == "__main__":
    unittest.main()

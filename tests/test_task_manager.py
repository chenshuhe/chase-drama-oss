# -*- coding: utf-8 -*-
"""统一任务中心测试：并发上限、去重、路径互斥、失败隔离、启动恢复。"""
import os
import sqlite3
import sys
import tempfile
import threading
import time
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import task_manager as TM


class TaskManagerTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = os.path.join(self.tmp.name, "t.db")
        self.tm = TM.TaskManager(self.db, max_workers=2)

    def tearDown(self):
        try:
            self.tm.stop()
        except Exception:
            pass
        self.tmp.cleanup()

    def test_norm_and_overlap(self):
        self.assertEqual(TM.norm_path("/lib/Show/../Show/"), "/lib/Show")
        self.assertEqual(TM.norm_path("lib//Show"), "/lib/Show")
        self.assertTrue(TM.paths_overlap("/lib/Show", "/lib/Show"))
        self.assertTrue(TM.paths_overlap("/lib/Show", "/lib/Show/Season 01"))
        self.assertTrue(TM.paths_overlap("/lib/Show/Season 01", "/lib/Show"))
        self.assertFalse(TM.paths_overlap("/lib/Show", "/lib/Show2"))
        self.assertFalse(TM.paths_overlap("/lib/A", "/lib/B"))
        self.assertFalse(TM.paths_overlap("", "/lib/A"))

    def test_concurrency_limit_and_parallel(self):
        lock = threading.Lock()
        cur = [0]
        peak = [0]

        def work(p, job):
            with lock:
                cur[0] += 1
                peak[0] = max(peak[0], cur[0])
            time.sleep(0.25)
            with lock:
                cur[0] -= 1
            return {"ok": True}

        self.tm.register("work", work)
        self.tm.start()
        ids = [self.tm.submit("work", {"i": i}, paths=["/lib/S%d" % i])["id"]
               for i in range(6)]
        for jid in ids:
            self.tm.wait(jid, timeout=10)
        jobs = [self.tm.get(j) for j in ids]
        self.assertEqual([j["status"] for j in jobs], ["succeeded"] * 6)
        self.assertEqual(peak[0], 2, "并发数应等于配置的 2，且不同路径可并发")

    def test_dedup_same_show(self):
        calls = [0]

        def work(p, job):
            calls[0] += 1
            time.sleep(0.2)
            return {"ok": True}

        self.tm.register("work", work)
        self.tm.start()
        a = self.tm.submit("work", {"id": 1}, dedup_key="show:1", paths=["/lib/A"])
        b = self.tm.submit("work", {"id": 1}, dedup_key="show:1", paths=["/lib/A"])
        self.assertFalse(a["dedup"])
        self.assertTrue(b["dedup"])
        self.assertEqual(a["id"], b["id"])
        self.tm.wait(a["id"], timeout=5)
        time.sleep(0.1)
        self.assertEqual(calls[0], 1)

    def test_parent_child_path_mutex(self):
        events = []
        elock = threading.Lock()

        def work(p, job):
            with elock:
                events.append((p["tag"], "start", time.time()))
            time.sleep(0.2)
            with elock:
                events.append((p["tag"], "end", time.time()))
            return {"ok": True}

        self.tm.register("work", work)
        self.tm.start()
        a = self.tm.submit("work", {"tag": "parent"}, paths=["/lib/Show"])
        b = self.tm.submit("work", {"tag": "child"}, paths=["/lib/Show/Season 01"])
        c = self.tm.submit("work", {"tag": "other"}, paths=["/lib/Other"])
        for x in (a, b, c):
            self.tm.wait(x["id"], timeout=10)

        def interval(tag):
            st = [t for tg, k, t in events if tg == tag and k == "start"][0]
            en = [t for tg, k, t in events if tg == tag and k == "end"][0]
            return st, en

        ps, pe = interval("parent")
        cs, ce = interval("child")
        self.assertTrue(cs >= pe or ce <= ps, "父子路径任务不应重叠执行")
        os_, oe = interval("other")
        # 另一个目录的任务应与 parent 并行（而不是等 parent 结束）
        self.assertTrue(os_ < pe, "无冲突路径应可并发")

    def test_failure_isolated_and_worker_survives(self):
        def work(p, job):
            if p.get("bad"):
                raise RuntimeError("boom")
            return {"ok": True}

        self.tm.register("work", work)
        self.tm.start()
        bad = self.tm.submit("work", {"bad": True}, paths=["/lib/Bad"])
        good = self.tm.submit("work", {}, paths=["/lib/Good"])
        jb = self.tm.wait(bad["id"], timeout=5)
        jg = self.tm.wait(good["id"], timeout=5)
        self.assertEqual(jb["status"], "failed")
        self.assertIn("boom", jb["error"])
        self.assertEqual(jg["status"], "succeeded")
        # 失败后 worker 未死：还能继续执行新任务
        nxt = self.tm.submit("work", {}, paths=["/lib/Next"])
        self.assertEqual(self.tm.wait(nxt["id"], timeout=5)["status"], "succeeded")

    def test_business_fail_result_marks_failed(self):
        self.tm.register("work", lambda p, j: {"ok": False, "msg": "业务失败"})
        self.tm.start()
        r = self.tm.submit("work", {}, paths=["/lib/F"])
        j = self.tm.wait(r["id"], timeout=5)
        self.assertEqual(j["status"], "failed")
        self.assertIn("业务失败", j["error"])

    def test_recover_interrupted_on_start(self):
        conn = sqlite3.connect(self.db)
        conn.execute(
            "INSERT INTO task_jobs(kind,payload,status,created_at,started_at) "
            "VALUES('work','{}','running','2026-01-01 00:00:00','2026-01-01 00:00:01')")
        conn.execute(
            "INSERT INTO task_jobs(kind,payload,status,created_at) "
            "VALUES('work','{}','queued','2026-01-01 00:00:00')")
        conn.commit()
        conn.close()
        self.tm.register("work", lambda p, j: {"ok": True})
        self.tm.start()
        rows = self.tm.list()
        by_status = {}
        for r in rows:
            by_status.setdefault(r["status"], []).append(r)
        self.assertEqual(len(by_status.get("interrupted", [])), 1)
        # 旧的 queued 任务在启动后被重新调度执行
        deadline = time.time() + 5
        while time.time() < deadline:
            rows = self.tm.list()
            if any(r["created_at"] == "2026-01-01 00:00:00" and r["status"] == "succeeded"
                   for r in rows):
                break
            time.sleep(0.05)
        self.assertTrue(any(r["created_at"] == "2026-01-01 00:00:00"
                            and r["status"] == "succeeded" for r in rows))

    def test_max_workers_clamped(self):
        self.assertEqual(TM.clamp_workers(0), 1)
        self.assertEqual(TM.clamp_workers(2), 2)
        self.assertEqual(TM.clamp_workers(9), 3)
        self.assertEqual(TM.clamp_workers("x"), 2)


if __name__ == "__main__":
    unittest.main()

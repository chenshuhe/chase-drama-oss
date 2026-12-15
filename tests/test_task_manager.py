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

    def test_cancel_queued_immediately(self):
        gate = threading.Event()

        def work(p, job):
            gate.wait(2)
            return {"ok": True}

        self.tm.register("work", work)
        self.tm.start()
        # 占满 2 个 worker
        blockers = [self.tm.submit("work", {}, paths=["/lib/B%d" % i]) for i in range(2)]
        time.sleep(0.1)
        q = self.tm.submit("work", {}, paths=["/lib/Q"])
        r = self.tm.cancel(q["id"])
        self.assertTrue(r["ok"])
        self.assertEqual(r["status"], "cancelled")
        j = self.tm.get(q["id"])
        self.assertEqual(j["status"], "cancelled")
        gate.set()
        for b in blockers:
            self.tm.wait(b["id"], timeout=5)

    def test_cancel_running_at_checkpoint(self):
        started = threading.Event()
        release = threading.Event()

        def work(p, job):
            started.set()
            # 模拟任务运行中的安全检查点
            while not release.is_set():
                self.tm.check_cancel(job["id"])
                time.sleep(0.02)
            return {"ok": True}

        self.tm.register("work", work)
        self.tm.start()
        r = self.tm.submit("work", {}, paths=["/lib/C"])
        self.assertTrue(started.wait(3))
        c = self.tm.cancel(r["id"])
        self.assertTrue(c["ok"])
        self.assertEqual(c["status"], "cancelling")
        time.sleep(0.08)  # 等待任务在下一个检查点看到取消标记
        release.set()
        j = self.tm.wait(r["id"], timeout=5)
        self.assertEqual(j["status"], "cancelled")
        self.assertEqual(j["error"], "用户取消")

    def test_retry_creates_new_job_with_parent(self):
        n = [0]

        def work(p, job):
            n[0] += 1
            if n[0] == 1:
                raise RuntimeError("first fail")
            return {"ok": True}

        self.tm.register("work", work)
        self.tm.start()
        r = self.tm.submit("work", {"x": 1}, dedup_key="k:1", paths=["/lib/R"])
        j = self.tm.wait(r["id"], timeout=5)
        self.assertEqual(j["status"], "failed")
        rr = self.tm.retry(r["id"])
        self.assertTrue(rr["ok"])
        self.assertNotEqual(rr["id"], r["id"])
        j2 = self.tm.wait(rr["id"], timeout=5)
        self.assertEqual(j2["status"], "succeeded")
        self.assertEqual(j2["parent_id"], r["id"])
        # 原记录保持不变
        old = self.tm.get(r["id"])
        self.assertEqual(old["status"], "failed")

    def test_retry_rejects_active_or_missing(self):
        gate = threading.Event()

        def work(p, job):
            gate.wait(2)
            return {"ok": True}

        self.tm.register("work", work)
        self.tm.start()
        r = self.tm.submit("work", {}, paths=["/lib/RA"])
        self.assertFalse(self.tm.retry(r["id"])["ok"])
        gate.set()
        self.tm.wait(r["id"], timeout=5)
        self.assertFalse(self.tm.retry(99999)["ok"])

    def test_progress_updates(self):
        def work(p, job):
            self.tm.set_progress(job["id"], message="处理中 1/2", current=1, total=2,
                                 stage="write")
            return {"ok": True}

        self.tm.register("work", work)
        self.tm.start()
        r = self.tm.submit("work", {}, paths=["/lib/P"])
        self.tm.wait(r["id"], timeout=5)
        j = self.tm.get(r["id"])
        self.assertEqual(j["progress"], {"current": 1, "total": 2, "stage": "write"})
        self.assertEqual(j["message"], "处理中 1/2")

    def test_stop_waits_for_running_and_rejects_new(self):
        self.tm.stop()
        r = self.tm.submit("work", {}, paths=["/lib/Stopped"])
        self.assertTrue(r.get("rejected"))
        self.assertIsNone(r.get("id"))

    def test_recover_cancelled_status_in_counts(self):
        c = self.tm.counts()
        self.assertIn("cancelled", c)


if __name__ == "__main__":
    unittest.main()

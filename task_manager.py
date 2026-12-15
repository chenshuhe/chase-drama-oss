# -*- coding: utf-8 -*-
"""统一任务中心：有界并发、去重、路径互斥、状态持久化、启动恢复。

设计要点（对应升级路线图与实施说明）：
- 所有后台同步任务都通过本模块提交，不再各自随手 threading.Thread。
- 固定 worker 数量由 SYNC_MAX_WORKERS 控制：默认 2，允许 1–3。
- 同一 dedup_key（如同一部剧 show:<id>）在 queued/running 期间只保留一个任务。
- 资源锁按「目标路径」规范化后判断：相同路径与父子路径互斥；无冲突的任务可并发。
- 任务状态写入 SQLite task_jobs：queued / running / succeeded / failed / interrupted。
- 进程启动时把上次残留的 running 任务标记为 interrupted，避免永远卡在运行中。
- 执行器通过 register(kind, fn) 注册，fn(payload, job) 返回 dict 结果或抛出异常。
"""
import json
import os
import posixpath
import sqlite3
import threading
import time
import traceback
from datetime import datetime, timedelta, timezone

CN_TZ = timezone(timedelta(hours=8))
STATUSES = ("queued", "running", "succeeded", "failed", "interrupted", "cancelled")
DEFAULT_MAX_WORKERS = 2
MAX_WORKERS_LIMIT = 3

SCHEMA = """
CREATE TABLE IF NOT EXISTS task_jobs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    kind TEXT NOT NULL,
    dedup_key TEXT DEFAULT '',
    paths TEXT DEFAULT '[]',
    payload TEXT DEFAULT '{}',
    status TEXT NOT NULL DEFAULT 'queued',
    message TEXT DEFAULT '',
    result TEXT DEFAULT '',
    error TEXT DEFAULT '',
    cancel_requested INTEGER DEFAULT 0,
    progress TEXT DEFAULT '',
    parent_id INTEGER DEFAULT 0,
    created_at TEXT DEFAULT '',
    started_at TEXT DEFAULT '',
    finished_at TEXT DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_task_jobs_status ON task_jobs(status, id);
CREATE INDEX IF NOT EXISTS idx_task_jobs_dedup ON task_jobs(dedup_key, status);
"""

_tm = None
_tm_lock = threading.Lock()


def _now():
    return datetime.now(CN_TZ).strftime("%Y-%m-%d %H:%M:%S")


class TaskCancelled(Exception):
    """任务在安全检查点收到取消请求。"""


def clamp_workers(n):
    try:
        n = int(n)
    except (TypeError, ValueError):
        n = DEFAULT_MAX_WORKERS
    return max(1, min(MAX_WORKERS_LIMIT, n))


def norm_path(p):
    """规范化目标路径，用于互斥判断：统一分隔符、折叠 .. 与多余斜杠。"""
    s = str(p or "").strip().replace("\\", "/")
    if not s:
        return ""
    if not s.startswith("/"):
        s = "/" + s
    s = posixpath.normpath(s)
    if s.startswith("//"):
        s = "/" + s.lstrip("/")
    return s.rstrip("/") or "/"


def paths_overlap(a, b):
    """相同路径或父子路径视为冲突。"""
    if not a or not b:
        return False
    return a == b or a.startswith(b + "/") or b.startswith(a + "/")


def any_overlap(paths_a, paths_b):
    for a in paths_a or []:
        for b in paths_b or []:
            if paths_overlap(a, b):
                return True
    return False


class TaskManager:
    def __init__(self, db_path, max_workers=DEFAULT_MAX_WORKERS, logger=None):
        self.db_path = db_path
        self._target_workers = clamp_workers(max_workers)
        self._logger = logger
        self._handlers = {}
        self._cv = threading.Condition()
        self._wcv = threading.Condition()
        self._wq = []               # 已占用路径锁、等待 worker 执行的任务
        self._start_lock = threading.Lock()
        self._submit_lock = threading.Lock()
        self._pending = []          # 内存里待调度的 queued 任务 id 列表（按提交顺序）
        self._busy = 0
        self._running_locks = []    # [(job_id, [paths])]
        self._started = False
        self._stopped = False
        self._threads = []
        self._worker_threads = 0
        self._keeper = None
        self._ensure_schema()

    # ------------------------------------------------------------ 存储
    def _conn(self):
        conn = sqlite3.connect(self.db_path, timeout=30)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout=10000")
        return conn

    def _ensure_schema(self):
        conn = self._conn()
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA synchronous=NORMAL")
            conn.executescript(SCHEMA)
            cols = {r[1] for r in conn.execute("PRAGMA table_info(task_jobs)")}
            for col, ddl in (("cancel_requested", "INTEGER DEFAULT 0"),
                             ("progress", "TEXT DEFAULT ''"),
                             ("parent_id", "INTEGER DEFAULT 0")):
                if col not in cols:
                    conn.execute("ALTER TABLE task_jobs ADD COLUMN %s %s" % (col, ddl))
            conn.commit()
        finally:
            conn.close()
        # 维持一条常驻连接：避免 WAL 模式下最后一个连接关闭时反复删除/重建 -wal/-shm，
        # 在 Windows 上多线程高频开关连接会偶发 "attempt to write a readonly database"。
        try:
            self._keeper = sqlite3.connect(self.db_path, timeout=30, check_same_thread=False)
            self._keeper.execute("PRAGMA busy_timeout=10000")
            self._keeper.execute("SELECT 1 FROM task_jobs LIMIT 1").fetchone()
        except Exception:
            self._keeper = None

    def _retry(self, fn, attempts=5):
        """对 SQLite 瞬时 readonly/locked/busy 做短重试。"""
        last = None
        for i in range(attempts):
            try:
                return fn()
            except sqlite3.OperationalError as exc:
                msg = str(exc).lower()
                if not any(k in msg for k in ("readonly", "locked", "busy")):
                    raise
                last = exc
                time.sleep(0.05 * (i + 1))
        raise last

    def _log(self, msg, level="INFO"):
        if self._logger:
            try:
                self._logger(msg, level)
                return
            except Exception:
                pass
        print("[task] %s %s" % (level, msg), flush=True)

    # ------------------------------------------------------------ 生命周期
    def register(self, kind, fn):
        self._handlers[kind] = fn

    def start(self):
        with self._start_lock:
            if self._started:
                return self
            self._started = True
            self._stopped = False
            self.recover_interrupted()
            # 重新加载尚未执行的 queued 任务（按 id 顺序）
            conn = self._conn()
            try:
                rows = conn.execute(
                    "SELECT id FROM task_jobs WHERE status='queued' ORDER BY id").fetchall()
                self._pending = [r["id"] for r in rows]
            finally:
                conn.close()
            disp = threading.Thread(target=self._dispatch_loop, name="task-dispatcher",
                                    daemon=True)
            disp.start()
            self._threads.append(disp)
            self._spawn_workers(self._target_workers)
            with self._cv:
                self._cv.notify_all()
        return self

    def stop(self, timeout=10.0):
        """优雅停机：停止接收新任务，等待已开始任务到安全检查点/完成，再唤醒并退出线程。"""
        with self._cv:
            self._stopped = True
            self._cv.notify_all()
        with self._wcv:
            self._wcv.notify_all()
        deadline = time.time() + max(0.0, float(timeout))
        while time.time() < deadline:
            with self._cv:
                if self._busy <= 0:
                    break
                self._cv.wait(timeout=0.1)
        me = threading.current_thread()
        for t in list(self._threads):
            if t is me:
                continue
            try:
                t.join(timeout=1.0)
            except Exception:
                pass
        try:
            if self._keeper is not None:
                self._keeper.close()
                self._keeper = None
        except Exception:
            pass
        with self._cv:
            self._started = False

    def recover_interrupted(self):
        """启动恢复：上次进程退出时仍处于 running 的任务标记为 interrupted。"""
        conn = self._conn()
        try:
            cur = conn.execute(
                "UPDATE task_jobs SET status='interrupted', finished_at=?, "
                "error=CASE WHEN error<>'' THEN error ELSE '服务重启，任务中断' END "
                "WHERE status='running'", (_now(),))
            conn.commit()
            n = cur.rowcount
        finally:
            conn.close()
        if n:
            self._log("启动恢复：%d 个未完成任务标记为 interrupted" % n, "WARN")
        return n

    def set_max_workers(self, n):
        n = clamp_workers(n)
        with self._cv:
            old = self._target_workers
            self._target_workers = n
            if n > old:
                self._spawn_workers(n - self._worker_threads)
            self._cv.notify_all()
        return n

    def _spawn_workers(self, count):
        for _ in range(max(0, int(count))):
            idx = self._worker_threads
            self._worker_threads += 1
            t = threading.Thread(target=self._worker_loop, args=(idx,),
                                 name="task-worker-%d" % idx, daemon=True)
            t.start()
            self._threads.append(t)

    # ------------------------------------------------------------ 提交/查询
    def submit(self, kind, payload=None, dedup_key="", paths=None, message=""):
        """提交任务。返回 {"id": int, "dedup": bool, "status": str}。

        同一 dedup_key 在 queued/running 时不会重复创建，直接返回已有任务。
        任务中心已停止时返回 rejected，调用方不应再降级成绕过队列的线程。
        """
        if self._stopped or not self._started:
            return {"id": None, "dedup": False, "status": "stopped", "rejected": True,
                    "msg": "任务中心未运行或正在停止"}
        payload = payload or {}
        paths = [norm_path(p) for p in (paths or []) if norm_path(p)]
        dedup_key = str(dedup_key or "")
        with self._submit_lock:
            def _do():
                conn = self._conn()
                try:
                    if dedup_key:
                        row = conn.execute(
                            "SELECT id, status FROM task_jobs WHERE dedup_key=? AND status IN ('queued','running') "
                            "ORDER BY id LIMIT 1", (dedup_key,)).fetchone()
                        if row:
                            return {"id": row["id"], "dedup": True, "status": row["status"]}, False
                    cur = conn.execute(
                        "INSERT INTO task_jobs(kind,dedup_key,paths,payload,status,message,created_at) "
                        "VALUES(?,?,?,?,'queued',?,?)",
                        (kind, dedup_key, json.dumps(paths, ensure_ascii=False),
                         json.dumps(payload, ensure_ascii=False), message[:300], _now()))
                    jid = cur.lastrowid
                    conn.commit()
                    return jid, True
                finally:
                    conn.close()
            got, created = self._retry(_do)
            if not created:
                return got
            jid = got
        with self._cv:
            self._pending.append(jid)
            self._cv.notify_all()
        return {"id": jid, "dedup": False, "status": "queued"}

    def _load(self, jid):
        conn = self._conn()
        try:
            row = conn.execute("SELECT * FROM task_jobs WHERE id=?", (jid,)).fetchone()
            return dict(row) if row else None
        finally:
            conn.close()

    def get(self, jid):
        job = self._load(jid)
        if job:
            try:
                job["payload"] = json.loads(job.get("payload") or "{}")
            except Exception:
                job["payload"] = {}
            try:
                job["paths"] = json.loads(job.get("paths") or "[]")
            except Exception:
                job["paths"] = []
            try:
                job["result"] = json.loads(job.get("result") or "null")
            except Exception:
                pass
            try:
                job["progress"] = json.loads(job.get("progress") or "{}")
            except Exception:
                job["progress"] = {}
        return job

    def cancel(self, jid):
        """请求取消任务：queued 立即取消；running 仅置取消标记，由任务在安全检查点退出。"""
        job = self._load(jid)
        if not job:
            return {"ok": False, "msg": "任务不存在"}
        st = job["status"]
        if st == "queued":
            def _do():
                conn = self._conn()
                try:
                    conn.execute(
                        "UPDATE task_jobs SET status='cancelled', finished_at=?, "
                        "error=CASE WHEN error<>'' THEN error ELSE '用户取消' END WHERE id=?",
                        (_now(), jid))
                    conn.commit()
                finally:
                    conn.close()
            self._retry(_do)
            return {"ok": True, "id": jid, "status": "cancelled"}
        if st == "running":
            def _do():
                conn = self._conn()
                try:
                    conn.execute("UPDATE task_jobs SET cancel_requested=1 WHERE id=?", (jid,))
                    conn.commit()
                finally:
                    conn.close()
            self._retry(_do)
            return {"ok": True, "id": jid, "status": "cancelling",
                    "msg": "已请求取消，任务会在下一个安全检查点停止"}
        return {"ok": False, "msg": "任务已结束（%s），无法取消" % st}

    def is_cancelled(self, jid):
        if not jid:
            return False
        try:
            job = self._load(jid)
            return bool(job and job.get("cancel_requested"))
        except Exception:
            return False

    def check_cancel(self, jid):
        if self.is_cancelled(jid):
            raise TaskCancelled("用户取消")

    def retry(self, jid):
        """手动重试：创建一条新任务并关联 parent_id，不覆盖原记录。"""
        job = self._load(jid)
        if not job:
            return {"ok": False, "msg": "任务不存在"}
        if job["status"] in ("queued", "running"):
            return {"ok": False, "msg": "任务尚未结束，不能重试"}
        try:
            payload = json.loads(job.get("payload") or "{}")
            paths = json.loads(job.get("paths") or "[]")
        except Exception:
            payload, paths = {}, []
        got = self.submit(job["kind"], payload=payload, dedup_key=job.get("dedup_key") or "",
                          paths=paths, message="重试 #%d" % jid)
        if got.get("rejected"):
            return {"ok": False, "msg": got.get("msg") or "任务中心不可用"}
        if not got.get("dedup"):
            def _do():
                conn = self._conn()
                try:
                    conn.execute("UPDATE task_jobs SET parent_id=? WHERE id=?",
                                 (jid, got["id"]))
                    conn.commit()
                finally:
                    conn.close()
            try:
                self._retry(_do)
            except Exception:
                pass
        return {"ok": True, "id": got["id"], "dedup": bool(got.get("dedup")),
                "parent_id": jid, "status": got.get("status")}

    def set_progress(self, jid, message=None, current=None, total=None, stage=None):
        """更新步骤级进度（message + progress JSON）。失败静默，不影响业务。"""
        if not jid:
            return
        prog = {}
        if current is not None:
            prog["current"] = current
        if total is not None:
            prog["total"] = total
        if stage:
            prog["stage"] = str(stage)[:60]
        def _do():
            conn = self._conn()
            try:
                if message is not None:
                    conn.execute("UPDATE task_jobs SET message=?, progress=? WHERE id=?",
                                 (str(message)[:300],
                                  json.dumps(prog, ensure_ascii=False), jid))
                elif prog:
                    conn.execute("UPDATE task_jobs SET progress=? WHERE id=?",
                                 (json.dumps(prog, ensure_ascii=False), jid))
                conn.commit()
            finally:
                conn.close()
        try:
            self._retry(_do)
        except Exception:
            pass

    def list(self, limit=50, status=None):
        limit = max(1, min(500, int(limit or 50)))
        conn = self._conn()
        try:
            if status:
                rows = conn.execute(
                    "SELECT * FROM task_jobs WHERE status=? ORDER BY id DESC LIMIT ?",
                    (status, limit)).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM task_jobs ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
            return [dict(r) for r in rows]
        finally:
            conn.close()

    def counts(self):
        conn = self._conn()
        try:
            out = {s: 0 for s in STATUSES}
            for r in conn.execute("SELECT status, COUNT(*) c FROM task_jobs GROUP BY status"):
                out[r["status"]] = r["c"]
            return out
        finally:
            conn.close()

    def wait(self, jid, timeout=None):
        """等待任务结束（测试/同步调用用），返回最终 job 或 None。"""
        deadline = time.time() + timeout if timeout is not None else None
        while True:
            job = self._load(jid)
            if not job or job["status"] not in ("queued", "running"):
                return job
            if deadline is not None and time.time() >= deadline:
                return job
            time.sleep(0.05)

    def running_paths(self):
        with self._cv:
            return [(jid, list(ps)) for jid, ps in self._running_locks]

    # ------------------------------------------------------------ 调度
    def _next_runnable_locked(self):
        """在持有 self._cv 时调用：取第一个路径不冲突的 queued 任务并占用路径锁。"""
        for i, jid in enumerate(self._pending):
            job = self._load(jid)
            if not job or job["status"] != "queued":
                self._pending.pop(i)
                return self._next_runnable_locked()
            try:
                paths = json.loads(job.get("paths") or "[]")
            except Exception:
                paths = []
            conflict = False
            for _rj, rpaths in self._running_locks:
                if any_overlap(paths, rpaths):
                    conflict = True
                    break
            if conflict:
                continue
            self._pending.pop(i)
            self._running_locks.append((jid, paths))
            return job
        return None

    def _dispatch_loop(self):
        while True:
            with self._cv:
                while True:
                    if self._stopped:
                        return
                    if self._busy < self._target_workers and self._pending:
                        job = self._next_runnable_locked()
                        if job is not None:
                            self._busy += 1
                            self._mark_running(job["id"])
                            with self._wcv:
                                self._wq.append(job)
                                self._wcv.notify()
                            continue
                    self._cv.wait(timeout=1.0)

    def _worker_loop(self, idx):
        while True:
            with self._wcv:
                while not self._wq and not self._stopped:
                    self._wcv.wait(timeout=1.0)
                if self._stopped and not self._wq:
                    return
                job = self._wq.pop(0)
            self._execute(job)

    def _mark_running(self, jid, message=None):
        def _do():
            conn = self._conn()
            try:
                conn.execute("UPDATE task_jobs SET status='running', started_at=? WHERE id=?",
                             (_now(), jid))
                if message is not None:
                    conn.execute("UPDATE task_jobs SET message=? WHERE id=?", (message[:300], jid))
                conn.commit()
            finally:
                conn.close()
        try:
            self._retry(_do)
        except Exception as exc:
            self._log("标记任务运行失败 #%s: %s" % (jid, exc), "WARN")

    def _finish(self, jid, status, result=None, error="", message=None):
        def _do():
            conn = self._conn()
            try:
                conn.execute(
                    "UPDATE task_jobs SET status=?, finished_at=?, result=?, error=?, "
                    "message=COALESCE(?, message) WHERE id=?",
                    (status, _now(),
                     json.dumps(result, ensure_ascii=False, default=str) if result is not None else "",
                     str(error or "")[:2000], (message[:300] if message is not None else None), jid))
                conn.commit()
            finally:
                conn.close()
        try:
            self._retry(_do)
        except Exception as exc:
            self._log("写任务结果失败 #%s: %s" % (jid, exc), "WARN")

    def _release(self, jid):
        with self._cv:
            self._running_locks = [(j, ps) for j, ps in self._running_locks if j != jid]
            self._busy = max(0, self._busy - 1)
            self._cv.notify_all()

    def _execute(self, job):
        jid = job["id"]
        kind = job["kind"]
        try:
            payload = json.loads(job.get("payload") or "{}")
        except Exception:
            payload = {}
        fn = self._handlers.get(kind)
        status, result, error, msg = "failed", None, "", None
        if not fn:
            error = "未注册任务处理器: %s" % kind
        elif job.get("cancel_requested"):
            status, error, msg = "cancelled", "用户取消", "已取消"
        else:
            try:
                out = fn(payload, job)
                status = "succeeded"
                result = out
                if isinstance(out, dict):
                    if out.get("ok") is False:
                        # 业务失败也保留在 failed，但 result 仍记录原因便于排查
                        status = "failed"
                        error = str(out.get("msg") or "任务返回失败")
                    msg = out.get("msg")
            except TaskCancelled as exc:
                status = "cancelled"
                error = str(exc) or "用户取消"
                msg = "已取消"
            except Exception as exc:
                status = "failed"
                error = "%s: %s" % (type(exc).__name__, exc)
                self._log("任务 #%s (%s) 失败: %s\n%s" % (jid, kind, exc, traceback.format_exc()), "ERROR")
        try:
            self._finish(jid, status, result=result, error=error, message=msg)
        finally:
            self._release(jid)


# ---------------------------------------------------------------- 模块级单例
def init(db_path, max_workers=DEFAULT_MAX_WORKERS, logger=None):
    """创建（或替换）全局任务中心。不会自动 start，由调用方注册处理器后再 start。"""
    global _tm
    with _tm_lock:
        if _tm is not None:
            try:
                _tm.stop()
            except Exception:
                pass
        _tm = TaskManager(db_path, max_workers=max_workers, logger=logger)
        return _tm


def get():
    return _tm


def _get_active():
    tm = get()
    if tm is None:
        return None
    return tm


def check_cancel(jid):
    tm = _get_active()
    if tm is not None and jid:
        tm.check_cancel(jid)


def update_progress(jid, message=None, current=None, total=None, stage=None):
    tm = _get_active()
    if tm is not None and jid:
        tm.set_progress(jid, message=message, current=current, total=total, stage=stage)


def submit(kind, payload=None, dedup_key="", paths=None, message=""):
    tm = get()
    if tm is None:
        return None
    return tm.submit(kind, payload=payload, dedup_key=dedup_key, paths=paths, message=message)

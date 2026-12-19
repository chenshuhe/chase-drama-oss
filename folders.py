"""影视同步：按 Alist 目录批量生成 strm（原 strm-sync 的能力，并入追剧助手）。

与追剧（单剧/单分享）共用一个 app、一个容器、一个 Emby 库管理；
数据落在 chase.db：folders / folder_snapshots / folder_logs。
"""
import json
import os
import shlex
import sqlite3
import threading
import re
import time
import traceback
from datetime import datetime, timedelta, timezone

import naming
import naming_lib as nm
import quality
import stage
from core import Alist, Emby, exec_script
from sources import get_adapter, MediaFile, ScanResult as UnifiedScanResult
from sources.local_adapter import LocalDirectorySourceAdapter
from sources.writers import AlistStrmWriter, LocalDirectWriter, ArtifactManifest

CN_TZ = timezone(timedelta(hours=8))
_VIDEO_SUFFIXES = tuple(sorted(naming.VIDEO_EXT | {".strm"}))

PENDING_LIB = "/volume_img/xiaoya/_未匹配电影"
PENDING_CF = "/volume_img/xiaoya/_冲突电影"
SYNC_MOVIE = "/volume_img/xiaoya/电影/中国/云盘同步"


def _library_is_movie(library):
    lib = str(library or "")
    return ("电影" in lib) or ("movie" in lib.lower())


def _tmdb_ok(name):
    """片名能否在 TMDB 搜到；查不了时按匹配处理，避免误伤。"""
    try:
        import metadata
        name = metadata.strip_decor(name) or name
        r = metadata.tmdb("/search/movie", query=name, language="zh-CN", include_adult="false")
        return bool((r or {}).get("results"))
    except Exception:
        return True


def pending_rows(conn, page=1, size=30):
    total = conn.execute("SELECT COUNT(*) FROM pending_movies").fetchone()[0]
    rows = conn.execute(
        "SELECT id,name,kind,note,created_at,files FROM pending_movies ORDER BY kind, name LIMIT ? OFFSET ?",
        (size, (page - 1) * size)).fetchall()
    out = []
    for r in rows:
        d = dict(r)
        try:
            d["nfiles"] = len(json.loads(d.pop("files") or "[]"))
        except Exception:
            d["nfiles"] = 0
        out.append(d)
    return {"total": total, "page": page, "size": size, "items": out}


def restore_pending(db_path, pid, new_name=None, skip_after=False):
    """未匹配/冲突条目改名后重新匹配并写回媒体库。"""
    conn = _db(db_path)
    row = conn.execute("SELECT * FROM pending_movies WHERE id=?", (pid,)).fetchone()
    if not row:
        conn.close()
        return {"ok": False, "msg": "记录不存在"}
    row = dict(row)
    name = (new_name or row.get("name") or "").strip()
    try:
        import metadata
        name = metadata.strip_decor(name) or name
    except Exception:
        pass
    if new_name and name != row.get("name"):
        conn.execute("UPDATE pending_movies SET name=?,updated_at=? WHERE id=?", (name, now(), pid))
        conn.commit()
    if not _tmdb_ok(name):
        conn.close()
        return {"ok": False, "msg": "TMDB 仍搜不到「%s」，换个片名（中文名/英文名/带年份）再试" % name}
    files = json.loads(row.get("files") or "[]")
    target = row.get("target") or SYNC_MOVIE
    clean = stage.clean_dir_name(name)
    # 修：清洗结果必须仍是合法的单层目录名，否则 /api/pending/rename 的
    # 用户输入（如 '..'、'../../etc'）会拼出媒体库之外的写入路径。
    if not clean or clean in (".", "..") or os.path.isabs(clean) \
            or "/" in clean or "\\" in clean or ".." in clean:
        conn.close()
        return {"ok": False, "msg": "片名不合法：不能包含路径分隔符或 .."}
    entries = {}
    for i, fobj in enumerate(files):
        rel = fobj.get("rel") or ""
        parts = [p for p in rel.split("/") if p]
        if not parts or not fobj.get("url_rel"):
            continue
        if "extras" in parts:
            out_rel = "%s/extras/%s" % (clean, parts[-1])
        else:
            out_rel = "%s/%s" % (clean, parts[-1])
        entries["R|%d" % i] = {"rel": out_rel, "url_rel": fobj["url_rel"], "show": name}
    if not entries:
        conn.close()
        return {"ok": False, "msg": "记录里没有可写入的文件"}
    ok, skip, errs, samples, dirs, _dedup = _write_direct(target, list(entries.items()), True, row["alist_path"])
    if not ok:
        conn.close()
        return {"ok": False, "msg": "写入失败: %s" % ("; ".join(samples) or errs)}
    src_root = PENDING_LIB if row.get("kind") != "conflict" else PENDING_CF
    root_real = os.path.realpath(src_root)
    for fobj in files:
        rel = fobj.get("rel") or ""
        if not rel:
            continue
        p = os.path.realpath(os.path.join(src_root, rel))
        # 只删精确文件且必须仍在待处理目录内；不再用拼接目录的 rm -rf
        if p == root_real or not p.startswith(root_real + os.sep):
            continue
        exec_script("rm -f %s" % _SQ(p), timeout=60)
    conn.execute("DELETE FROM pending_movies WHERE id=?", (pid,))
    conn.commit()
    conn.close()
    if dirs and not skip_after:
        _spawn_bg("emby_after_write", _after_write,
                  {"target_path": target, "dirs": dirs, "is_movie": True},
                  dedup_key="emby_after_write:%s" % target, paths=[target])
    return {"ok": True, "msg": "已匹配「%s」并写回媒体库" % name}


# alist 目录 -> (目标目录, Emby 库名, 是否电影)
LIBRARY_MAP = {
    "/每日更新/同步更新中/综艺实时同步更新": ("/volume_img/xiaoya/综艺", "综艺", False),
    "/综艺/国内综艺": ("/volume_img/xiaoya/综艺/国内综艺", "综艺", False),
    "/每日更新/同步更新中/动漫实时同步更新": ("/volume_img/xiaoya/动漫", "动漫", False),
    "/每日更新/同步更新中/电影实时同步更新": ("/volume_img/xiaoya/电影/中国/云盘同步", "电影", True),
    "/每日更新/同步更新中/电视剧实时同步更新": ("/volume_img/xiaoya/电视剧", "电视剧", False),
    "/每日更新/擦边短剧（夸克）": ("/volume_img/xiaoya/短剧", "短剧", False),
    "/每日更新/爽文短剧": ("/volume_img/xiaoya/短剧", "短剧", False),
}
MIGRATE_DB = os.environ.get("STRM_SYNC_DB", "/strm-sync/sync.db")

_lock = threading.Lock()
_state = {"running": False, "current": ""}
_active_fids = set()
_active_guard = threading.Lock()


def _claim_fid(fid):
    with _active_guard:
        if fid in _active_fids:
            return False
        _active_fids.add(fid)
        return True


def _release_fid(fid):
    with _active_guard:
        _active_fids.discard(fid)
        _state["running"] = bool(_active_fids)
        _state["current"] = ",".join(str(x) for x in list(_active_fids)[:3])


def source_paths(db_path, sid):
    """来源任务需要占用的互斥路径：目标路径 + 来源路径 + Emby 路径。"""
    conn = None
    try:
        conn = _db(db_path)
        src = _resolve_source_for_folder(conn, sid)
        if not src:
            return []
        out = []
        for key in ("target_path", "source_root", "emby_path"):
            p = str(src.get(key) or "").strip()
            if p and p not in out:
                out.append(p)
        return out
    except Exception:
        return []
    finally:
        if conn is not None:
            conn.close()


def folder_paths(db_path, fid):
    """兼容旧入口：按旧 folder id 或新 source id 返回互斥路径。"""
    return source_paths(db_path, fid)


def now():
    return datetime.now(CN_TZ).strftime("%Y-%m-%d %H:%M:%S")


def _db(path):
    conn = sqlite3.connect(path, timeout=30)
    conn.row_factory = sqlite3.Row
    return conn


def _table_exists(conn, name):
    try:
        return bool(conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)).fetchone())
    except sqlite3.Error:
        return False


def init_tables(db_path):
    conn = _db(db_path)
    conn.executescript("""
        -- 旧表保留用于兼容旧 API / 旧数据回滚（迁移后不再作为主存储）
        CREATE TABLE IF NOT EXISTS folders (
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
        CREATE TABLE IF NOT EXISTS folder_snapshots (
            folder_id INTEGER PRIMARY KEY,
            value TEXT
        );
        CREATE TABLE IF NOT EXISTS folder_logs (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            folder_id INTEGER,
            alist_path TEXT,
            started_at TEXT,
            finished_at TEXT,
            status TEXT,
            new_count INTEGER DEFAULT 0,
            skip_count INTEGER DEFAULT 0,
            error_count INTEGER DEFAULT 0,
            details TEXT DEFAULT '[]'
        );
        CREATE INDEX IF NOT EXISTS idx_folder_logs_fid ON folder_logs(folder_id, id DESC);
        CREATE INDEX IF NOT EXISTS idx_folders_enabled ON folders(enabled, id);

        -- 多来源媒体同步主表
        CREATE TABLE IF NOT EXISTS media_sources (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT NOT NULL,
            source_type TEXT NOT NULL,
            source_root TEXT NOT NULL,
            target_mode TEXT NOT NULL DEFAULT 'strm',
            target_path TEXT DEFAULT '',
            emby_path TEXT DEFAULT '',
            library TEXT NOT NULL DEFAULT '',
            enabled INTEGER NOT NULL DEFAULT 1,
            interval_min INTEGER NOT NULL DEFAULT 120,
            include_ext TEXT DEFAULT '',
            exclude_patterns TEXT DEFAULT '',
            follow_symlinks INTEGER NOT NULL DEFAULT 0,
            write_nfo INTEGER NOT NULL DEFAULT 1,
            priority INTEGER NOT NULL DEFAULT 0,
            legacy_folder_id INTEGER,
            last_sync TEXT DEFAULT '',
            last_status TEXT DEFAULT '',
            last_msg TEXT DEFAULT '',
            last_new INTEGER DEFAULT 0,
            created_at TEXT DEFAULT '',
            updated_at TEXT DEFAULT ''
        );
        CREATE UNIQUE INDEX IF NOT EXISTS idx_media_sources_legacy
            ON media_sources(legacy_folder_id) WHERE legacy_folder_id IS NOT NULL;
        CREATE INDEX IF NOT EXISTS idx_media_sources_enabled
            ON media_sources(enabled, id);
        CREATE INDEX IF NOT EXISTS idx_media_sources_type
            ON media_sources(source_type, id);

        CREATE TABLE IF NOT EXISTS media_source_snapshots (
            source_id INTEGER PRIMARY KEY,
            value TEXT NOT NULL DEFAULT '[]',
            version INTEGER NOT NULL DEFAULT 1,
            scanned_at TEXT DEFAULT ''
        );
        CREATE TABLE IF NOT EXISTS media_source_logs (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            source_id INTEGER NOT NULL,
            source_type TEXT NOT NULL,
            source_name TEXT DEFAULT '',
            started_at TEXT NOT NULL,
            finished_at TEXT DEFAULT '',
            status TEXT NOT NULL,
            total_count INTEGER DEFAULT 0,
            new_count INTEGER DEFAULT 0,
            changed_count INTEGER DEFAULT 0,
            skipped_count INTEGER DEFAULT 0,
            error_count INTEGER DEFAULT 0,
            incomplete_count INTEGER DEFAULT 0,
            details TEXT DEFAULT '[]',
            legacy_log_id INTEGER
        );
        CREATE UNIQUE INDEX IF NOT EXISTS idx_media_source_logs_legacy
            ON media_source_logs(legacy_log_id) WHERE legacy_log_id IS NOT NULL;
        CREATE INDEX IF NOT EXISTS idx_media_source_logs_sid
            ON media_source_logs(source_id, id DESC);

        -- 程序生成物 manifest：仅用于证明哪些 NFO/STRM 是本程序生成的
        CREATE TABLE IF NOT EXISTS media_source_artifacts (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            source_id INTEGER NOT NULL,
            artifact_path TEXT NOT NULL,
            source_path TEXT DEFAULT '',
            kind TEXT NOT NULL DEFAULT 'nfo',
            created_at TEXT DEFAULT '',
            updated_at TEXT DEFAULT '',
            UNIQUE(source_id, artifact_path)
        );
        CREATE INDEX IF NOT EXISTS idx_media_source_artifacts_sid
            ON media_source_artifacts(source_id);

        CREATE TABLE IF NOT EXISTS media_migrations (
            name TEXT PRIMARY KEY,
            applied_at TEXT,
            detail TEXT
        );
    """)
    conn.commit()
    # 首次启动：从旧 strm-sync 的 sync.db 导入目录配置与历史快照
    try:
        if conn.execute("SELECT COUNT(*) FROM folders").fetchone()[0] == 0 and os.path.exists(MIGRATE_DB):
            import_db(conn, MIGRATE_DB)
    except Exception:
        pass
    # 旧 folders -> media_sources 正式迁移（迁移前备份，失败回滚且保留旧表）
    mig_error = None
    try:
        _migrate_legacy_folders(conn, db_path)
    except Exception as exc:
        mig_error = exc
    if mig_error is not None:
        try:
            conn.close()
        except Exception:
            pass
        raise mig_error
    try:
        conn.execute("UPDATE folders SET last_sync=? WHERE last_sync IS NULL OR last_sync=''", (now(),))
        conn.commit()
    finally:
        conn.close()


def _verify_legacy_migration(conn, legacy_rows):
    """迁移校验：逐条比较关键字段、快照与日志关联；不一致抛异常触发回滚。"""
    for old in legacy_rows:
        fid = old["id"]
        new = conn.execute("SELECT * FROM media_sources WHERE legacy_folder_id=?", (fid,)).fetchone()
        if not new:
            raise RuntimeError("迁移校验失败: 旧目录 %s 未迁移" % fid)
        checks = (
            ("source_root", str(old["alist_path"] or ""), str(new["source_root"] or "")),
            ("target_path", str(old["target_path"] or ""), str(new["target_path"] or "")),
            ("library", str(old["library"] or ""), str(new["library"] or "")),
            ("enabled", int(old["enabled"] or 0), int(new["enabled"] or 0)),
            ("interval_min", int(old["interval_min"] or 120), int(new["interval_min"] or 0)),
            ("last_sync", str(old["last_sync"] or ""), str(new["last_sync"] or "")),
            ("last_msg", str(old["last_msg"] or ""), str(new["last_msg"] or "")),
            ("last_new", int(old["last_new"] or 0), int(new["last_new"] or 0)),
        )
        for name, a, b in checks:
            if a != b:
                raise RuntimeError("迁移校验失败: 目录 %s 字段 %s 不一致 (%r != %r)" % (fid, name, a, b))
        snap = conn.execute("SELECT value FROM folder_snapshots WHERE folder_id=?", (fid,)).fetchone()
        if snap is not None and snap["value"]:
            got = conn.execute("SELECT value FROM media_source_snapshots WHERE source_id=?",
                               (new["id"],)).fetchone()
            if not got or (got["value"] or "") != (snap["value"] or ""):
                raise RuntimeError("迁移校验失败: 目录 %s 快照未保留" % fid)
        for lg in conn.execute("SELECT id FROM folder_logs WHERE folder_id=?", (fid,)).fetchall():
            got = conn.execute("SELECT 1 FROM media_source_logs WHERE legacy_log_id=?",
                               (lg["id"],)).fetchone()
            if not got:
                raise RuntimeError("迁移校验失败: 目录 %s 日志 %s 未迁移" % (fid, lg["id"]))
    # 无重复迁移
    dup = conn.execute("SELECT COUNT(*) FROM (SELECT legacy_folder_id FROM media_sources "
                       "WHERE legacy_folder_id IS NOT NULL GROUP BY legacy_folder_id HAVING COUNT(*) > 1)").fetchone()[0]
    if dup:
        raise RuntimeError("迁移校验失败: 存在重复迁移来源")


def _migrate_legacy_folders(conn, db_path):
    """把旧 folders 逐步迁移到 media_sources（幂等、迁移前备份、失败回滚）。"""
    if not _table_exists(conn, "folders"):
        return
    if not _table_exists(conn, "media_sources"):
        return
    try:
        rows = [dict(r) for r in conn.execute("SELECT * FROM folders ORDER BY id").fetchall()]
    except sqlite3.Error:
        return
    if not rows:
        return
    migrated = {r[0] for r in conn.execute(
        "SELECT legacy_folder_id FROM media_sources WHERE legacy_folder_id IS NOT NULL").fetchall()}
    pending = [r for r in rows if r["id"] not in migrated]
    if not pending:
        return
    # 迁移前自动备份（旧数据绝不先删）
    backed = None
    try:
        if db_path and os.path.exists(db_path) and os.path.getsize(db_path) > 0:
            import db_backup
            backed = db_backup.backup_db(db_path, keep=10, prefix="pre-migration")
            if not backed:
                raise RuntimeError("备份函数返回空")
    except Exception as exc:
        raise RuntimeError("迁移前自动备份失败，已中止迁移（旧数据未改动）: %s" % exc)
    try:
        for r in pending:
            cur = conn.execute(
                "INSERT INTO media_sources(name,source_type,source_root,target_mode,target_path,"
                "emby_path,library,enabled,interval_min,include_ext,exclude_patterns,"
                "follow_symlinks,write_nfo,priority,legacy_folder_id,last_sync,last_status,"
                "last_msg,last_new,created_at,updated_at) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (str(r["alist_path"] or ""), "alist", str(r["alist_path"] or ""), "strm",
                 str(r["target_path"] or ""), str(r["target_path"] or ""),
                 str(r["library"] or ""), int(r["enabled"] or 0), int(r["interval_min"] or 120),
                 "", "", 0, 1, 0, r["id"], str(r["last_sync"] or ""), "",
                 str(r["last_msg"] or ""), int(r["last_new"] or 0),
                 str(r["created_at"] or now()), now()))
            sid = cur.lastrowid
            snap = conn.execute("SELECT value FROM folder_snapshots WHERE folder_id=?",
                                (r["id"],)).fetchone()
            if snap is not None and (snap["value"] or ""):
                conn.execute(
                    "INSERT OR REPLACE INTO media_source_snapshots(source_id,value,version,scanned_at) "
                    "VALUES(?,?,?,?)", (sid, snap["value"], 1, now()))
            for lg in conn.execute("SELECT * FROM folder_logs WHERE folder_id=? ORDER BY id",
                                   (r["id"],)).fetchall():
                conn.execute(
                    "INSERT OR IGNORE INTO media_source_logs(source_id,source_type,source_name,"
                    "started_at,finished_at,status,total_count,new_count,changed_count,"
                    "skipped_count,error_count,incomplete_count,details,legacy_log_id) "
                    "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (sid, "alist", str(r["alist_path"] or ""), str(lg["started_at"] or ""),
                     str(lg["finished_at"] or ""), str(lg["status"] or ""),
                     int(lg["new_count"] or 0) + int(lg["skip_count"] or 0),
                     int(lg["new_count"] or 0), 0, int(lg["skip_count"] or 0),
                     int(lg["error_count"] or 0),
                     1 if str(lg["status"] or "") in ("partial",) else 0,
                     str(lg["details"] or "[]"), lg["id"]))
        _verify_legacy_migration(conn, rows)
        conn.commit()
        conn.execute(
            "INSERT OR REPLACE INTO media_migrations(name,applied_at,detail) VALUES(?,?,?)",
            ("folders_to_media_sources_v1", now(),
             "migrated=%d backup=%s" % (len(pending), backed or "")))
        conn.commit()
    except Exception:
        try:
            conn.rollback()
        except Exception:
            pass
        raise


def import_db(conn, path):
    # 旧库放在只读挂载上，WAL 模式无法直接打开，先拷贝到可写临时目录
    import shutil
    tmp = "/tmp/strm_sync_old.db"
    try:
        shutil.copyfile(path, tmp)
        path = tmp
    except Exception:
        pass
    old = sqlite3.connect(path)
    old.row_factory = sqlite3.Row
    try:
        for row in old.execute("SELECT * FROM sync_folders"):
            tgt, lib, movie = LIBRARY_MAP.get(row["alist_path"], ("", row["emby_library"], False))
            if not tgt:
                continue
            conn.execute(
                "INSERT OR IGNORE INTO folders(alist_path,target_path,library,enabled,"
                "interval_min,last_sync,last_msg,created_at) VALUES(?,?,?,?,?,?,?,?)",
                (row["alist_path"], tgt, lib, int(row["enabled"] or 0), 120, "", "", now()))
            fid = conn.execute("SELECT id FROM folders WHERE alist_path=?",
                               (row["alist_path"],)).fetchone()[0]
            snap = old.execute("SELECT value FROM emby_cache WHERE key=?",
                               ("snapshot_" + row["alist_path"].replace("/", "_"),)).fetchone()
            # 迁移过来的目录不要立刻全量跑，先给一个 last_sync，等间隔到点或手动触发
            conn.execute("UPDATE folders SET last_sync=? WHERE id=? AND (last_sync IS NULL OR last_sync='')",
                         (now(), fid))
            if snap:
                conn.execute("INSERT OR REPLACE INTO folder_snapshots(folder_id,value) VALUES(?,?)",
                             (fid, snap["value"]))
        conn.commit()
    finally:
        old.close()


# ---------------------------------------------------------------- 多来源辅助
def _truthy(v):
    if isinstance(v, bool):
        return v
    return str(v or "").strip().lower() in ("1", "true", "yes", "on")


def _is_abs_path(p):
    """同时接受 POSIX 绝对路径（容器内 /media/...）与当前系统绝对路径（测试用 C:/...）。"""
    p = str(p or "")
    return p.startswith("/") or os.path.isabs(p) or p.startswith("\\\\")


def _load_snapshot_value(conn, source):
    try:
        row = conn.execute("SELECT value, version FROM media_source_snapshots WHERE source_id=?",
                           (source["id"],)).fetchone()
    except sqlite3.Error:
        row = None
    if row and row["value"] is not None:
        return row["value"], int(row["version"] or 1)
    lfid = source.get("legacy_folder_id")
    if lfid:
        r = conn.execute("SELECT value FROM folder_snapshots WHERE folder_id=?", (lfid,)).fetchone()
        if r and r["value"] is not None:
            return r["value"], 1
    return "", 1


def _snapshot(conn, fid):
    """兼容旧调用：读取 Alist 快照 key 集合（优先 media_source_snapshots）。"""
    raw = ""
    row = conn.execute("SELECT value FROM media_source_snapshots WHERE source_id=?", (fid,)).fetchone()
    if row and row["value"] is not None:
        raw = row["value"]
    else:
        row = conn.execute("SELECT value FROM folder_snapshots WHERE folder_id=?", (fid,)).fetchone()
        if row and row["value"] is not None:
            raw = row["value"]
    try:
        data = json.loads(raw or "[]")
    except Exception:
        return set()
    if isinstance(data, dict):
        return set((data.get("files") or data).keys())
    return set(data or [])


def _snapshot_local(conn, source):
    """本地来源快照：{relative_path: identity}。"""
    raw, _ver = _load_snapshot_value(conn, source)
    try:
        data = json.loads(raw or "{}")
    except Exception:
        return {}
    if isinstance(data, dict):
        files = data.get("files") if isinstance(data.get("files"), dict) else data
        return {str(k): str(v) for k, v in files.items()}
    if isinstance(data, list):
        out = {}
        for item in data:
            s = str(item)
            rel = s.split("|", 1)[0]
            out[rel] = s
        return out
    return {}


def _save_source_snapshot(conn, source, value, version):
    conn.execute(
        "INSERT INTO media_source_snapshots(source_id,value,version,scanned_at) VALUES(?,?,?,?) "
        "ON CONFLICT(source_id) DO UPDATE SET value=excluded.value, version=excluded.version, "
        "scanned_at=excluded.scanned_at",
        (source["id"], json.dumps(value, ensure_ascii=False), int(version), now()))
    if source.get("legacy_folder_id") and source.get("source_type") == "alist" and isinstance(value, list):
        conn.execute("INSERT OR REPLACE INTO folder_snapshots(folder_id,value) VALUES(?,?)",
                     (source["legacy_folder_id"], json.dumps(value, ensure_ascii=False)))


def _insert_media_source(conn, fields, legacy_folder_id=None):
    cols = ["name", "source_type", "source_root", "target_mode", "target_path", "emby_path",
            "library", "enabled", "interval_min", "include_ext", "exclude_patterns",
            "follow_symlinks", "write_nfo", "priority", "legacy_folder_id", "last_sync",
            "last_status", "last_msg", "last_new", "created_at", "updated_at"]
    vals = [fields.get("name", ""), fields.get("source_type", "alist"),
            fields.get("source_root", ""), fields.get("target_mode", "strm"),
            fields.get("target_path", ""), fields.get("emby_path", ""),
            fields.get("library", ""), int(fields.get("enabled", 1) or 0),
            int(fields.get("interval_min", 120) or 120),
            fields.get("include_ext", ""), fields.get("exclude_patterns", ""),
            int(fields.get("follow_symlinks", 0) or 0),
            int(fields.get("write_nfo", 1) if fields.get("write_nfo") is not None else 1),
            int(fields.get("priority", 0) or 0), legacy_folder_id,
            fields.get("last_sync", ""), fields.get("last_status", ""),
            fields.get("last_msg", ""), int(fields.get("last_new", 0) or 0),
            fields.get("created_at") or now(), fields.get("updated_at") or now()]
    cur = conn.execute("INSERT INTO media_sources(%s) VALUES(%s)"
                       % (",".join(cols), ",".join("?" * len(cols))), tuple(vals))
    return cur.lastrowid


def _ensure_source_for_folder(conn, fid):
    """测试/旧数据可能在 init 之后才写入 folders：按需把单条旧目录迁移为 source。"""
    row = conn.execute("SELECT * FROM media_sources WHERE legacy_folder_id=?", (fid,)).fetchone()
    if row:
        return dict(row)
    f = conn.execute("SELECT * FROM folders WHERE id=?", (fid,)).fetchone()
    if not f:
        return None
    f = dict(f)
    try:
        fields = {
            "name": str(f["alist_path"] or ""), "source_type": "alist",
            "source_root": str(f["alist_path"] or ""), "target_mode": "strm",
            "target_path": str(f["target_path"] or ""), "emby_path": str(f["target_path"] or ""),
            "library": str(f["library"] or ""), "enabled": int(f["enabled"] or 0),
            "interval_min": int(f["interval_min"] or 120), "write_nfo": 1,
            "last_sync": str(f["last_sync"] or ""), "last_msg": str(f["last_msg"] or ""),
            "last_new": int(f["last_new"] or 0), "created_at": str(f["created_at"] or now()),
        }
        sid = _insert_media_source(conn, fields, legacy_folder_id=fid)
        snap = conn.execute("SELECT value FROM folder_snapshots WHERE folder_id=?", (fid,)).fetchone()
        if snap is not None and (snap["value"] or ""):
            conn.execute(
                "INSERT OR REPLACE INTO media_source_snapshots(source_id,value,version,scanned_at) "
                "VALUES(?,?,?,?)", (sid, snap["value"], 1, now()))
        for lg in conn.execute("SELECT * FROM folder_logs WHERE folder_id=? ORDER BY id",
                               (fid,)).fetchall():
            conn.execute(
                "INSERT OR IGNORE INTO media_source_logs(source_id,source_type,source_name,"
                "started_at,finished_at,status,total_count,new_count,changed_count,"
                "skipped_count,error_count,incomplete_count,details,legacy_log_id) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (sid, "alist", str(f["alist_path"] or ""), str(lg["started_at"] or ""),
                 str(lg["finished_at"] or ""), str(lg["status"] or ""),
                 int(lg["new_count"] or 0) + int(lg["skip_count"] or 0),
                 int(lg["new_count"] or 0), 0, int(lg["skip_count"] or 0),
                 int(lg["error_count"] or 0), 1 if str(lg["status"] or "") == "partial" else 0,
                 str(lg["details"] or "[]"), lg["id"]))
        conn.commit()
    except sqlite3.IntegrityError:
        conn.rollback()
        row = conn.execute("SELECT * FROM media_sources WHERE legacy_folder_id=?", (fid,)).fetchone()
        return dict(row) if row else None
    row = conn.execute("SELECT * FROM media_sources WHERE id=?", (sid,)).fetchone()
    return dict(row) if row else None


def _resolve_source_for_folder(conn, fid):
    """resolve run_folder 的旧 fid：旧映射优先，其次按需迁移旧 folders 行，最后按新 source id。"""
    row = conn.execute("SELECT * FROM media_sources WHERE legacy_folder_id=?", (fid,)).fetchone()
    if row:
        return dict(row)
    f = conn.execute("SELECT id FROM folders WHERE id=?", (fid,)).fetchone()
    if f:
        got = _ensure_source_for_folder(conn, fid)
        if got:
            return got
    row = conn.execute("SELECT * FROM media_sources WHERE id=?", (fid,)).fetchone()
    return dict(row) if row else None


def _resolve_source(conn, sid):
    row = conn.execute("SELECT * FROM media_sources WHERE id=?", (sid,)).fetchone()
    if row:
        return dict(row)
    row = conn.execute("SELECT * FROM media_sources WHERE legacy_folder_id=?", (sid,)).fetchone()
    return dict(row) if row else None


def _adapter_for(source):
    if source.get("source_type") == "alist":
        # 使用模块级 Alist（测试可替换 folders.Alist）
        return get_adapter("alist", client_factory=lambda: Alist())
    return get_adapter(source.get("source_type"))


def _find_duplicate_source(conn, fields, exclude_id=None):
    rows = conn.execute("SELECT id,source_type,source_root FROM media_sources").fetchall()
    for r in rows:
        if exclude_id and int(r["id"]) == int(exclude_id):
            continue
        if r["source_type"] != fields.get("source_type"):
            continue
        a = str(r["source_root"] or "").replace("\\", "/").rstrip("/")
        b = str(fields.get("source_root") or "").replace("\\", "/").rstrip("/")
        if os.name == "nt":
            a, b = a.lower(), b.lower()
        if a == b:
            return dict(r)
    return None


def prepare_source(body, existing=None):
    """校验并规范化来源配置；返回 (fields_dict, error_msg)。"""
    body = body if isinstance(body, dict) else {}
    cur = dict(existing or {})

    def pick(k, default=None):
        if k in body:
            return body.get(k)
        if k in cur and cur.get(k) is not None:
            return cur.get(k)
        return default

    src_type = str(pick("source_type", "alist") or "alist").strip().lower()
    if src_type not in ("alist", "local"):
        return None, "来源类型必须是 alist 或 local"
    if existing and src_type != existing.get("source_type"):
        return None, "来源类型创建后不可修改"
    root = str(pick("source_root", "") or "").strip()
    if not root:
        return None, "来源路径不能为空"
    if src_type == "alist":
        if not root.startswith("/"):
            return None, "Alist 来源路径必须以 / 开头"
        root = "/" + "/".join(p for p in root.split("/") if p)
        if not root:
            return None, "Alist 来源路径不能为空"
        mode = str(pick("target_mode", "strm") or "strm").strip().lower()
        if mode != "strm":
            return None, "Alist 来源仅支持 strm 模式"
        target = str(pick("target_path", "") or "").strip()
        if not target:
            return None, "Alist 来源必须填写目标路径"
        if not target.startswith("/"):
            return None, "目标路径必须是绝对路径"
        target = "/" + "/".join(p for p in target.split("/") if p)
        emby = str(pick("emby_path", "") or "").strip() or target
        if not emby.startswith("/"):
            return None, "Emby 路径必须是绝对路径"
        emby = "/" + "/".join(p for p in emby.split("/") if p)
    else:
        try:
            root = LocalDirectorySourceAdapter().normalize_root(root)
        except ValueError as exc:
            return None, str(exc)
        mode = str(pick("target_mode", "direct") or "direct").strip().lower()
        if mode == "mirror":
            return None, "mirror 模式首期未实现，请使用 direct"
        if mode != "direct":
            return None, "本地来源首期仅支持 direct 模式"
        target = str(pick("target_path", "") or "").strip()
        if target:
            if not _is_abs_path(target):
                return None, "目标路径必须是绝对路径"
            target = os.path.normpath(target) if not target.startswith("/") else target
        else:
            target = root
        emby = str(pick("emby_path", "") or "").strip()
        if not emby:
            return None, "本地来源必须填写 Emby 路径（Emby 容器内看到的路径）"
        emby = emby.replace("\\", "/")
        if not _is_abs_path(emby):
            return None, "Emby 路径必须是绝对路径（如 /media/movies）"
        emby = emby.rstrip("/") or "/"
    name = str(pick("name", "") or "").strip()
    if not name:
        return None, "来源名称不能为空"
    library = str(pick("library", "") or "").strip()
    if not existing and not library:
        return None, "请选择或填写媒体库/媒体类型"
    try:
        iv = int(pick("interval_min", 120) or 120)
    except (TypeError, ValueError):
        return None, "同步间隔必须是整数分钟"
    if not 5 <= iv <= 1440:
        return None, "间隔范围 5–1440 分钟"
    try:
        priority = int(pick("priority", 0) or 0)
    except (TypeError, ValueError):
        priority = 0
    enabled = 1 if _truthy(pick("enabled", True)) else 0
    follow = 1 if (src_type == "local" and _truthy(pick("follow_symlinks", False))) else 0
    write_nfo = 1 if _truthy(pick("write_nfo", True)) else 0
    include_ext = str(pick("include_ext", "") or "").strip()
    exclude = str(pick("exclude_patterns", "") or "").strip()
    return {
        "name": name, "source_type": src_type, "source_root": root,
        "target_mode": mode if src_type == "alist" else "direct",
        "target_path": target, "emby_path": emby, "library": library,
        "enabled": enabled, "interval_min": iv, "include_ext": include_ext,
        "exclude_patterns": exclude, "follow_symlinks": follow,
        "write_nfo": write_nfo, "priority": priority,
    }, None


def save_source(db_path, body, sid=None):
    conn = _db(db_path)
    try:
        existing = None
        if sid:
            row = conn.execute("SELECT * FROM media_sources WHERE id=?", (sid,)).fetchone()
            if not row:
                return {"ok": False, "msg": "来源不存在", "status": 404}
            existing = dict(row)
        fields, err = prepare_source(body, existing)
        if err:
            return {"ok": False, "msg": err, "status": 400}
        dup = _find_duplicate_source(conn, fields, exclude_id=(existing or {}).get("id"))
        if dup:
            return {"ok": False, "msg": "该来源路径已存在（#%s）" % dup.get("id"), "status": 409}
        if existing:
            keys = [k for k in fields if k != "source_type"]
            fields["updated_at"] = now()
            conn.execute("UPDATE media_sources SET %s WHERE id=?"
                         % ",".join(k + "=?" for k in keys + ["updated_at"]),
                         (*[fields[k] for k in keys], fields["updated_at"], sid))
            conn.commit()
            return {"ok": True, "id": int(sid)}
        fields["created_at"] = now()
        fields["updated_at"] = now()
        nid = _insert_media_source(conn, fields)
        conn.commit()
        return {"ok": True, "id": int(nid)}
    finally:
        conn.close()


def delete_source(db_path, sid):
    conn = _db(db_path)
    try:
        row = conn.execute("SELECT * FROM media_sources WHERE id=?", (sid,)).fetchone()
        if not row:
            return {"ok": False, "msg": "来源不存在", "status": 404}
        row = dict(row)
        conn.execute("DELETE FROM media_sources WHERE id=?", (sid,))
        conn.execute("DELETE FROM media_source_snapshots WHERE source_id=?", (sid,))
        conn.execute("DELETE FROM media_source_logs WHERE source_id=?", (sid,))
        conn.execute("DELETE FROM media_source_artifacts WHERE source_id=?", (sid,))
        if row.get("legacy_folder_id"):
            lf = row["legacy_folder_id"]
            conn.execute("DELETE FROM folders WHERE id=?", (lf,))
            conn.execute("DELETE FROM folder_snapshots WHERE folder_id=?", (lf,))
            conn.execute("DELETE FROM folder_logs WHERE folder_id=?", (lf,))
        conn.commit()
        return {"ok": True, "msg": "已删除来源配置（媒体文件保留）"}
    finally:
        conn.close()


def _source_public(conn, row):
    r = dict(row)
    r["next_sync"] = ""
    if r.get("last_sync"):
        try:
            lt = datetime.strptime(r["last_sync"], "%Y-%m-%d %H:%M:%S")
            r["next_sync"] = (lt + timedelta(minutes=int(r.get("interval_min") or 120))
                              ).strftime("%m-%d %H:%M")
        except ValueError:
            pass
    lg = conn.execute("SELECT * FROM media_source_logs WHERE source_id=? ORDER BY id DESC LIMIT 1",
                      (r["id"],)).fetchone()
    if lg:
        lg = dict(lg)
        r["last_total"] = int(lg.get("total_count") or 0)
        r["last_changed"] = int(lg.get("changed_count") or 0)
        r["last_skipped"] = int(lg.get("skipped_count") or 0)
        r["last_errors"] = int(lg.get("error_count") or 0)
        r["last_incomplete"] = int(lg.get("incomplete_count") or 0)
        r["last_complete"] = not bool(lg.get("incomplete_count"))
        r["last_finished"] = lg.get("finished_at") or ""
        try:
            r["last_details"] = json.loads(lg.get("details") or "[]")
        except Exception:
            r["last_details"] = []
    else:
        r["last_total"] = 0
        r["last_changed"] = 0
        r["last_skipped"] = 0
        r["last_errors"] = 0
        r["last_incomplete"] = 0
        r["last_complete"] = None
        r["last_finished"] = ""
        r["last_details"] = []
    # 旧 folders 迁移来源可能没有 last_status：用最近一次日志状态回退，避免界面一直显示“未同步”
    if not r.get("last_status") and lg and lg.get("status") != "running":
        r["last_status"] = lg.get("status")
    # 旧字段别名（兼容旧前端/客户端）
    r["alist_path"] = r.get("source_root", "")
    r["skip_count"] = r["last_skipped"]
    return r


def list_sources(db_path):
    conn = _db(db_path)
    try:
        rows = [_source_public(conn, r) for r in conn.execute(
            "SELECT * FROM media_sources ORDER BY COALESCE(priority,0) DESC, id").fetchall()]
    finally:
        conn.close()
    return {"sources": rows, "running": bool(_active_fids)}


def list_source_conflicts(db_path):
    """跨来源路径重叠/疑似重复报告（只提示，不自动删除任何文件）。"""
    conn = _db(db_path)
    try:
        rows = [dict(r) for r in conn.execute("SELECT * FROM media_sources ORDER BY id").fetchall()]
    finally:
        conn.close()

    def _paths(r):
        out = []
        for key in ("source_root", "target_path", "emby_path"):
            p = str(r.get(key) or "").strip()
            if not p:
                continue
            norm = os.path.normpath(p).replace("\\", "/").rstrip("/") or "/"
            if os.name == "nt":
                norm = norm.lower()
            if norm not in out:
                out.append(norm)
        return out

    conflicts = []
    for i in range(len(rows)):
        for j in range(i + 1, len(rows)):
            a, b = rows[i], rows[j]
            overlaps = []
            for pa in _paths(a):
                for pb in _paths(b):
                    if pa == pb or pa.startswith(pb + "/") or pb.startswith(pa + "/"):
                        overlaps.append([pa, pb])
            if overlaps:
                conflicts.append({
                    "type": "path_overlap",
                    "a": {"id": a["id"], "name": a["name"], "source_type": a["source_type"]},
                    "b": {"id": b["id"], "name": b["name"], "source_type": b["source_type"]},
                    "overlaps": overlaps[:4],
                    "msg": "来源路径存在重叠，请确认不会互相覆盖同一目标目录；任务将按路径互斥执行，不会自动删除任何文件",
                })
    return {"ok": True, "conflicts": conflicts, "count": len(conflicts)}


def _emby_lib_for_paths(libs, path):
    best, best_len = None, -1
    for lib in libs or []:
        for pi in (lib.get("LibraryOptions") or {}).get("PathInfos") or []:
            p = (pi.get("Path") or "").rstrip("/")
            if p and (path == p or path.startswith(p + "/")) and len(p) > best_len:
                best, best_len = lib.get("ItemId"), len(p)
    return best


def _emby_refresh_batch(emby_root, dirs_rel, is_movie=True):
    """按来源批量刷新 Emby：一次请求合并目录；未映射/连接失败明确返回错误。"""
    res = {"ok": False, "msg": "", "updated": 0, "unmapped": [], "dirs": [], "library": None}
    emby_root = str(emby_root or "").strip().replace("\\", "/").rstrip("/")
    if not emby_root:
        res["msg"] = "未配置 Emby 路径，无法通知 Emby 扫描"
        return res
    dirs = []
    for rel in dirs_rel or []:
        rel = str(rel or "").strip("/")
        p = emby_root + ("/" + rel if rel else "")
        if p not in dirs:
            dirs.append(p)
    res["dirs"] = dirs
    if not dirs:
        res["ok"] = True
        res["msg"] = "没有需要刷新的目录"
        return res
    try:
        libs = Emby().api("/Library/VirtualFolders") or []
    except Exception as exc:
        res["msg"] = "连接 Emby 失败: %s" % exc
        return res
    covered = []
    for d in dirs:
        lib = _emby_lib_for_paths(libs, d)
        if not lib:
            res["unmapped"].append(d)
        else:
            covered.append(d)
            res["library"] = lib
    if not covered:
        res["msg"] = "Emby 路径未匹配到任何媒体库: %s" % ", ".join(dirs[:3])
        return res
    updates = [{"Path": d, "UpdateType": "Created"} for d in covered]
    try:
        e = Emby()
        for i in range(0, len(updates), 100):
            e.api("/Library/Media/Updated", method="POST",
                  data={"Updates": updates[i:i + 100]}, retry=False, timeout=30)
        res["updated"] = len(covered)
        res["ok"] = not res["unmapped"]
        if res["unmapped"]:
            res["msg"] = "部分目录未匹配到 Emby 媒体库: %s" % ", ".join(res["unmapped"][:3])
        else:
            res["msg"] = "已通知 Emby 扫描 %d 个目录" % len(covered)
    except Exception as exc:
        res["ok"] = False
        res["msg"] = "Emby 刷新失败: %s" % exc
    return res


def _emby_check_path(path):
    path = str(path or "").strip().replace("\\", "/").rstrip("/")
    if not path:
        return {"ok": False, "msg": "未配置 Emby 路径"}
    try:
        libs = Emby().api("/Library/VirtualFolders") or []
    except Exception as exc:
        return {"ok": False, "msg": "连接 Emby 失败: %s" % exc}
    lib = _emby_lib_for_paths(libs, path)
    if not lib:
        return {"ok": False, "msg": "Emby 路径未匹配到任何媒体库: %s" % path}
    return {"ok": True, "library": lib, "msg": "Emby 可访问，路径属于媒体库"}


def test_source_config(config, existing=None):
    """测试来源（不写入、不改快照）：Alist 检查连接与列目录；Local 检查目录与写权限。"""
    cfg = dict(config or {})
    if existing:
        merged = dict(existing)
        merged.update({k: v for k, v in cfg.items() if v is not None})
        cfg = merged
    st = str(cfg.get("source_type") or "alist").strip().lower()
    if st == "alist":
        res = AlistSourceAdapter_for_test().validate(cfg)
    elif st == "local":
        res = LocalDirectorySourceAdapter().validate(cfg)
    else:
        return {"ok": False, "msg": "未知来源类型: %s" % st, "source_type": st}
    emby_path = str(cfg.get("emby_path") or "").strip()
    res["emby"] = _emby_check_path(emby_path) if emby_path else {"ok": False, "msg": "未配置 Emby 路径"}
    return res


def AlistSourceAdapter_for_test():
    from sources import AlistSourceAdapter
    return AlistSourceAdapter(client_factory=lambda: Alist())


def preview_source(db_path, sid, scan_kwargs=None):
    """执行前预扫描/试运行：只读扫描 + 解析，不写任何文件、不更新快照。"""
    conn = _db(db_path)
    try:
        source = _resolve_source(conn, sid)
        if not source:
            return {"ok": False, "msg": "来源不存在", "status": 404}
        adapter = _adapter_for(source)
        is_movie = _library_is_movie(source.get("library"))
        try:
            scan = adapter.scan(source)
        except Exception as exc:
            return {"ok": False, "msg": "扫描失败: %s" % exc}
        files = list(scan.files)
        _is_local = source.get("source_type") == "local"
        _root_name = ""
        if _is_local:
            try:
                _root_name = os.path.basename(
                    LocalDirectorySourceAdapter().normalize_root(source.get("source_root")))
            except Exception:
                _root_name = os.path.basename(str(source.get("source_root") or "").rstrip("/"))
        entries, dupes, unresolved = _parse_files(
            files, is_movie, local_layout=_is_local, root_name=_root_name)
        if source.get("source_type") == "local":
            old_map = _snapshot_local(conn, source)
            cur = {}
            for mf in files:
                if hasattr(mf, "relative_path"):
                    cur[mf.relative_path] = adapter.get_identity(source, mf)
                else:
                    rel = str(mf[0] if not isinstance(mf, (str, bytes)) else mf)
                    cur[rel] = str(mf)
            new_rels = [r for r in cur if r not in old_map]
            changed_rels = [r for r in cur if r in old_map and old_map[r] != cur[r]]
            missing_rels = [r for r in old_map if r not in cur]
        else:
            old_keys = _snapshot(conn, source["id"])
            new_rels = []
            changed_rels = []
            missing_rels = []
            new_entry_keys = [k for k in entries if k not in old_keys]
        unmatched = []
        if is_movie:
            for _k, it in entries.items():
                s = it.get("show") or ""
                if s and not _tmdb_ok(s) and s not in unmatched:
                    unmatched.append(s)
        nfo_plan = []
        if source.get("source_type") == "local":
            if int(source.get("write_nfo") or 0):
                seen_plan = set()
                unmatched_set = set(unmatched)
                for _k, it in entries.items():
                    if is_movie:
                        if str(it.get("show") or "") in unmatched_set:
                            continue
                        d = LocalDirectWriter._movie_dir_rel(it)
                        plan_rel = (d + "/movie.nfo") if d else "movie.nfo"
                        if plan_rel not in seen_plan:
                            seen_plan.add(plan_rel)
                            nfo_plan.append(plan_rel)
                    else:
                        show_rel, season_rel = LocalDirectWriter._tv_dirs(it)
                        plan_rel = (show_rel + "/tvshow.nfo") if show_rel else "tvshow.nfo"
                        if plan_rel not in seen_plan:
                            seen_plan.add(plan_rel)
                            nfo_plan.append(plan_rel)
                        if season_rel:
                            sp = season_rel + "/season.nfo"
                            if sp not in seen_plan:
                                seen_plan.add(sp)
                                nfo_plan.append(sp)
            strm_plan = 0
        else:
            nfo_plan = []
            strm_plan = len(new_entry_keys)
        return {
            "ok": True,
            "source": {"id": source["id"], "name": source["name"],
                       "source_type": source["source_type"], "source_root": source["source_root"],
                       "target_mode": source["target_mode"], "target_path": source.get("target_path"),
                       "emby_path": source.get("emby_path")},
            "scan": scan.to_dict(),
            "complete": bool(scan.complete),
            "total": len(files),
            "entries": len(entries),
            "unresolved": unresolved,
            "duplicates": dupes,
            "new": len(new_rels) if source.get("source_type") == "local" else len(new_entry_keys),
            "changed": len(changed_rels),
            "missing": len(missing_rels),
            "unmatched": unmatched[:50],
            "unmatched_count": len(unmatched),
            "will_generate_strm": strm_plan,
            "will_generate_nfo": len(nfo_plan),
            "nfo_plan_sample": nfo_plan[:20],
            "never_delete": True,
            "warn": "预览不会写入/覆盖/删除任何文件，也不会更新快照",
        }
    finally:
        conn.close()


_VARIANT_RE = re.compile(
    r"(?i)^(4k|8k|1080|2160|720|480|576|hdr|hdr10|sdr|dv|dolby|hevc|h\.?26[45]|avc|web|webrip|"
    r"web-dl|bluray|blu-ray|remux|uhd|60fps|120fps|hq|高码|中字|国语|粤语|原版|无字|内封|外挂|"
    r"字幕|修复|导剪|加长|导演剪辑|cd\s*\d{1,2}|disc\s*\d{1,2}|disk\s*\d{1,2}|"
    r"part\s*\d{1,2}|pt\s*\d{1,2})")


def _movie_show(parts, counts, subdirs, stems, local_layout=False):
    """电影名：跳过画质/版本子目录，兼容「合集目录/电影目录/版本目录/文件」多层结构。

    local_layout=True 时，本地来源目录层级更自由：默认取文件所在目录名（上一级目录），
    兼容“分类/电影名/版本/文件”多层与单电影根目录。
    """
    names = parts[:-1]
    if not names:
        return nm.clean_show_name(nm.strip_media_ext(parts[-1]))
    for i, name in enumerate(names):
        if _VARIANT_RE.match(name):
            if i > 0:
                return nm.clean_show_name(names[i - 1])
            break
    if len(names) == 1:
        parent = names[0]
        vids = stems.get(parent, [])
        if counts.get(parent, 0) > 3 and vids and not all(_looks_variant(v) for v in vids):
            stem = nm.clean_show_name(nm.strip_media_ext(parts[-1]))
            if not _VARIANT_RE.match(stem) and len(stem) > 3:
                return stem
        return nm.clean_show_name(parent)
    if local_layout:
        return nm.clean_show_name(names[-1])
    if len(subdirs.get(names[0], ())) > 10:
        return nm.clean_show_name(names[1])
    return nm.clean_show_name(names[-2])


def _extra_type(stem):
    """识别花絮类文件：预告/花絮/幕后/彩蛋/特典/特辑/片花/删减。返回 Emby 类型后缀，非花絮返回空。"""
    for kw, t in (("预告片", "trailer"), ("预告", "trailer"), ("花絮", "behindthescenes"),
                  ("幕后", "behindthescenes"), ("删减片段", "deleted"), ("删减", "deleted"),
                  ("制作特辑", "featurette"), ("特辑", "featurette"), ("彩蛋", "featurette"),
                  ("片花", "featurette")):
        if kw in stem:
            return t
    return ""


def _looks_variant(name):
    return bool(_VARIANT_RE.match(name)) or ("上集" in name) or ("下集" in name)


def _stem(name):
    base = name.rsplit(".", 1)[0] if "." in name else name
    return base


def _normalize_media_files(files):
    """把 MediaFile / (rel,size) 统一成 [(rel, size, media_file_or_None)]。"""
    out = []
    for f in files or []:
        if isinstance(f, MediaFile) or hasattr(f, "relative_path"):
            out.append((str(f.relative_path), int(getattr(f, "size", 0) or 0), f))
        else:
            try:
                rel = str(f[0])
                size = int(f[1] or 0) if len(f) > 1 else 0
            except Exception:
                continue
            out.append((rel, size, None))
    return out


def _entry_meta(mf, source_rel, media_type, **extra):
    d = {
        "source_rel": source_rel,
        "locator": getattr(mf, "locator", source_rel) if mf is not None else source_rel,
        "locator_type": getattr(mf, "locator_type", "") if mf is not None else "",
        "media_type": media_type,
        "size": int(getattr(mf, "size", 0) or 0) if mf is not None else 0,
        "mtime_ns": getattr(mf, "mtime_ns", None) if mf is not None else None,
    }
    d.update(extra)
    return d


def _parse_files(files, is_movie, local_layout=False, root_name=""):
    """[MediaFile 或 (rel,size)] -> ({key: entry}, dupes, unresolved)

    统一解析入口：Alist 与本地来源共用同一套命名/季集/花絮规则，不依赖 Alist 专属字段。
    返回 entry 同时保留旧字段 rel/url_rel/show/season/ep/title 以兼容 STRM 写入，
    并补充 source_rel/locator/locator_type/media_type 供来源无关写入与本地 NFO 使用。
    """
    entries, dupes, unresolved = {}, 0, 0
    norm = _normalize_media_files(files)
    counts, subdirs, stems = {}, {}, {}
    extra_counts = {}
    for rel, _size, _mf in norm:
        parts = [p for p in rel.split("/") if p]
        if len(parts) >= 2:
            parent = "/".join(parts[:-1])
            counts[parent] = counts.get(parent, 0) + 1
            stems.setdefault(parent, []).append(_stem(parts[-1]))
        if len(parts) >= 3:
            subdirs.setdefault(parts[0], set()).add(parts[1])
    for rel, _size, mf in norm:
        parts = [p for p in rel.split("/") if p]
        if not parts:
            continue
        fname = parts[-1]
        lower = fname.lower()
        if not lower.endswith(_VIDEO_SUFFIXES):
            continue
        if is_movie:
            _sib = stems.get("/".join(parts[:-1]), [])
            if len(_sib) > 8 and sum(1 for _x in _sib if _x.isdigit()) >= len(_sib) * 0.6:
                continue  # 电影库里混进来的剧集（01.mkv…），跳过
            show = _movie_show(parts, counts, subdirs, stems, local_layout=local_layout)
            _stem_s = _stem(fname)
            etype = _extra_type(_stem_s) if not _looks_variant(_stem_s) else ""
            if etype:
                used = extra_counts.setdefault(show, set())
                lab = nm.sanitize(_stem_s) or etype
                base_lab = lab
                i = 2
                while lab in used:
                    lab = "%s-%d" % (base_lab, i)
                    i += 1
                used.add(lab)
                top_dir = nm.movie_relpath(show).split("/")[0]
                rel_out = "%s/extras/%s.strm" % (top_dir, lab)
                key = "X|%s|%s|%s" % (show, etype, lab)
                entries[key] = _entry_meta(
                    mf, rel, "extra", rel=rel_out, url_rel=rel, show=show,
                    season=0, ep=0, title=etype, _score=1000, _spec="extra", extra=True)
                continue
            try:
                sc, spec, label = quality.best_of([fname])
            except Exception:
                sc, spec, label = 0, "", ""
            if show and nm.clean_show_name(_stem_s) and (
                    show in nm.clean_show_name(_stem_s) or nm.clean_show_name(_stem_s) in show):
                sc += 500  # 文件名与目录名同名的优先当作正片
            key = "M|%s" % show
            cur = entries.get(key)
            if cur is not None and sc <= cur.get("_score", 0):
                dupes += 1
                continue
            if cur is not None:
                dupes += 1
            rel_out = nm.movie_relpath(show)
            entries[key] = _entry_meta(
                mf, rel, "movie", rel=rel_out, url_rel=rel, show=show,
                season=0, ep=0, title="", _score=sc, _spec=spec)
            continue
        if local_layout:
            dirs = parts[:-1]
            if not dirs:
                show_raw, season_dir = (root_name or ""), ""
            elif LocalDirectWriter._is_season_dir(dirs[-1]):
                show_raw = dirs[-2] if len(dirs) >= 2 else (root_name or "")
                season_dir = dirs[-1]
            else:
                show_raw, season_dir = dirs[-1], ""
            if not show_raw:
                unresolved += 1
                continue
        else:
            if len(parts) < 2:
                continue
            show_raw = parts[0]
            season_dir = parts[-2] if len(parts) >= 3 else ""
        info = nm.parse_source(show_raw, season_dir, fname)
        if not info.get("episode"):
            unresolved += 1
            continue
        show = info["show"]
        season, ep = info["season"], info["episode"]
        title = info.get("title") or f"第{ep:02d}集"
        key = "S|%s|%d|%d" % (show, season, ep)
        if key in entries:
            dupes += 1
            continue
        entries[key] = _entry_meta(
            mf, rel, "episode", rel=nm.tv_relpath(show, season, ep, title),
            url_rel=rel, show=show, season=season, ep=ep, title=title)
    return entries, dupes, unresolved


def _stream_url(rel, alist_path=""):
    import core
    base = (core.STREAM_BASE or "").rstrip("/")
    parts = [p for p in alist_path.strip("/").split("/") if p] + rel.split("/")
    return base + "/" + "/".join(_q(p) for p in parts)


def _q(p):
    from urllib.parse import quote
    return quote(p, safe="")


def _write(target_base, items, show_log=None, alist_path=""):
    """items: [(key, {rel,url_rel})] -> (ok_keys, skip_keys, errors, samples)"""
    ok, skip, errs, samples = [], [], 0, []
    lines, meta = [], []

    def flush():
        nonlocal errs
        if not meta:
            return
        del lines[:]
        for i, (key, item) in enumerate(meta):
            path = target_base.rstrip("/") + "/" + item["rel"]
            d = os.path.dirname(path)
            url = _stream_url(item["url_rel"], alist_path)
            script = ("mkdir -p %s 2>/dev/null; "
                      "if [ -e %s ]; then echo SKIP%d; "
                      "elif printf '%%s\\n' %s > %s; then echo OK%d; else echo ERR%d; fi"
                      % (_SQ(d), _SQ(path), i, _SQ(url), _SQ(path), i, i))
            lines.append(script)
        _code, out, _err = exec_script("\n".join(lines), timeout=300)
        for i, (key, item) in enumerate(meta):
            if ("OK%d" % i) in out:
                ok.append(key)
            elif ("SKIP%d" % i) in out:
                skip.append(key)
            else:
                errs += 1
                if len(samples) < 5:
                    samples.append(item["rel"][:100])
        del meta[:]

    for key, item in items:
        meta.append((key, item))
        if len(meta) >= 100 or sum(len(m[1]["rel"]) for m in meta) > 12000:
            flush()
    flush()
    return ok, skip, errs, samples


def _SQ(s):
    # 统一用标准库做 shell 转义
    return shlex.quote(str(s))


def _emby_lib_for(target_path):
    """按目标目录找覆盖它的 Emby 库（取路径前缀最长的那个）。"""
    try:
        libs = Emby().api("/Library/VirtualFolders") or []
        best, best_len = None, -1
        for lib in libs:
            for pi in (lib.get("LibraryOptions") or {}).get("PathInfos") or []:
                p = (pi.get("Path") or "").rstrip("/")
                if p and (target_path == p or target_path.startswith(p + "/")) and len(p) > best_len:
                    best, best_len = lib.get("ItemId"), len(p)
        return best
    except Exception:
        return None


_url_index = {}
_url_index_lock = threading.Lock()
URL_INDEX_TTL = 60


def _invalidate_url_index(target_base=None):
    with _url_index_lock:
        if target_base is None:
            _url_index.clear()
        else:
            _url_index.pop(target_base.rstrip("/"), None)


def _scan_urls(target_base, timeout=300, refresh=False):
    """扫描目标目录里所有 strm，返回 {url: [rel, ...]}（rel 相对 target_base）。

    结果做短 TTL 进程内缓存，避免同一轮同步/去重/待处理恢复反复全量 find；
    任何写入完成后立即失效对应目录缓存，保证去重判断不会用到过期索引。
    """
    key = target_base.rstrip("/")
    now_ts = time.time()
    if not refresh:
        with _url_index_lock:
            hit = _url_index.get(key)
            if hit and now_ts - hit[0] < URL_INDEX_TTL:
                return {u: list(rels) for u, rels in hit[1].items()}
    t = _SQ(target_base.rstrip("/"))
    script = ("find %s -name '*.strm' -type f 2>/dev/null | while IFS= read -r f; do "
              "printf '%%s\\t' \"$f\"; tr -d '\\r\\n' < \"$f\"; printf '\\n'; done"
              % t)
    _code, out, _err = exec_script(script, timeout=timeout)
    urls = {}
    base = target_base.rstrip("/") + "/"
    for line in (out or "").splitlines():
        if "\t" not in line:
            continue
        path, url = line.split("\t", 1)
        url = (url or "").strip()
        if not url or not path:
            continue
        rel = path[len(base):] if path.startswith(base) else path
        urls.setdefault(url, []).append(rel)
    with _url_index_lock:
        _url_index[key] = (time.time(), {u: list(r) for u, r in urls.items()})
    return urls


def _name_score(rel):
    """干净度评分：目录名/文件名越短越干净，含版本/画质/字幕等词扣分。"""
    top = rel.split("/")[0] if rel else ""
    base = rel.split("/")[-1] if rel else ""
    score = len(top) * 10 + len(base)
    for bad in ("4K", "4k", "2160", "1080", "720", "REMUX", "remux", "原盘", "中字",
                "字幕", "国语", "粤语", "台配", "加长", "完整版", "修复版", "重制",
                "特价", "[", "【", "(", "·", "丨"):
        if bad in top:
            score += 150
        if bad in base:
            score += 15
    return score


def dedupe_target(target_base, dry_run=True, same_title_only=True):
    """同 URL 多目录去重：保留名字最干净的一份，删掉其余目录（含空目录清理 + Emby 删除通知）。
    dry_run=True 只列出将被删除的目录。"""
    target_base = target_base.rstrip("/")
    urls = _scan_urls(target_base)
    groups = {u: rels for u, rels in urls.items() if len(rels) > 1}
    result = {"dry_run": dry_run, "groups": [], "removed": [], "errors": []}
    deleted_dirs = []
    for url, rels in groups.items():
        rels = sorted(set(rels), key=_name_score)
        if same_title_only:
            tops = {stage.clean_dir_name(r.split("/")[0]) for r in rels}
            if len(tops) != 1:
                result.setdefault("cross", []).append(rels)
                continue
        keeper, losers = rels[0], rels[1:]
        if not losers:
            continue
        result["groups"].append({"keeper": keeper, "losers": losers})
        if dry_run:
            continue
        for rel in losers:
            path = target_base + "/" + rel
            parent = os.path.dirname(path)
            code, out, err = exec_script(
                "rm -f %s; rmdir -p %s 2>/dev/null; [ -e %s ] && echo RC-1 || echo RC-0"
                % (_SQ(path), _SQ(parent), _SQ(path)), timeout=60)
            if "RC-0" in (out or ""):
                result["removed"].append(rel)
            else:
                result["errors"].append([rel, (err or out or "")[:200]])
            top = target_base + "/" + rel.split("/")[0]
            if top not in deleted_dirs:
                deleted_dirs.append(top)
    if not dry_run and deleted_dirs:
        try:
            emby = Emby()
            emby.api("/Library/Media/Updated", method="POST",
                     data={"Updates": [{"Path": p, "UpdateType": "Deleted"} for p in deleted_dirs]},
                     retry=False, timeout=30)
        except Exception as exc:
            result["errors"].append(["emby-delete", str(exc)])
    return result


def _allow_overwrite_setting():
    try:
        import settings
        return settings.get_bool("NFO_OVERWRITE")
    except Exception:
        return False


def _write_direct(target_base, items, is_movie, alist_path="", existing=None,
                  artifact_sink=None):
    """Alist 直接写媒体库（委托 AlistStrmWriter；输出路径/URL/去重语义保持不变）。

    返回 (ok, skip, errs, samples, dirs, dedup)。
    """
    writer = AlistStrmWriter(
        target_base, alist_path=alist_path, existing=existing,
        exec_fn=lambda script, timeout=600: exec_script(script, timeout=timeout),
        stream_url_fn=lambda rel: _stream_url(rel, alist_path),
        allow_overwrite_fn=_allow_overwrite_setting,
        clean_fn=lambda top: stage.clean_dir_name(top),
        nfo_fn=lambda *a, **k: stage.nfo_files(*a, **k),
        artifact_sink=artifact_sink,
    )
    return writer.write(items, is_movie)


def _after_write(target_path, dirs, is_movie):
    """入库后：显式触发 Emby 扫描 -> 轮询新条目 -> 补海报/简介/评分。"""
    if isinstance(target_path, dict):  # 任务中心 payload
        p = target_path
        target_path, dirs, is_movie = (p.get("target_path") or "", p.get("dirs") or [],
                                       bool(p.get("is_movie")))
    if not dirs:
        return
    try:
        lib_id = _emby_lib_for(target_path)
        if not lib_id:
            print("[folder] 找不到 Emby 库:", target_path, flush=True)
            return
        e = Emby()
        for d in dirs[:300]:
            try:
                e.api("/Library/Media/Updated", "POST",
                      {"Updates": [{"Path": d, "UpdateType": "Created"}]})
            except Exception:
                pass
        import enrich
        import metadata as M
        token, uid = enrich.login()
        if not token:
            return
        meta = M.EmbyMeta(token=token, uid=uid)
        kind = "Movie" if is_movie else "Series"
        want = set(dirs)
        done_ids, covered = set(), set()
        deadline = time.time() + 900
        polls = 0
        while time.time() < deadline and covered != want:
            polls += 1
            time.sleep(8)
            if polls % 4 == 0:
                todo = [w for w in want if w not in covered]
                try:
                    for w in todo[:20]:
                        e.api("/Library/Media/Updated", "POST",
                              {"Updates": [{"Path": w, "UpdateType": "Created"}]})
                except Exception:
                    pass
            try:
                d = meta.get_json(
                    "/emby/Users/%s/Items?ParentId=%s&Recursive=true&IncludeItemTypes=%s"
                    "&SortBy=DateCreated&SortOrder=Descending&Limit=100"
                    "&Fields=Path,Overview,ProductionYear,ProviderIds,ImageTags,Name,RecursiveItemCount"
                    % (uid, lib_id, kind)) or {}
            except Exception:
                continue
            for it in d.get("Items") or []:
                p = it.get("Path") or ""
                hit = None
                for w in want:
                    if p == w or p.startswith(w + "/"):
                        hit = w
                        break
                if not hit:
                    continue
                if hit not in covered:
                    covered.add(hit)
                iid = it.get("Id")
                if iid in done_ids:
                    continue
                done_ids.add(iid)
                if not is_movie and (it.get("RecursiveItemCount") or 0) == 0:
                    try:
                        meta.raw("/emby/Items/%s/Refresh?Recursive=true"
                                 "&MetadataRefreshMode=Default&ImageRefreshMode=Default" % iid, "POST")
                    except Exception:
                        pass
                try:
                    if is_movie:
                        enrich.enrich_movie(meta, uid, it)
                    else:
                        enrich.enrich_one(meta, uid, it, with_episodes=True)
                except Exception as exc:
                    print("[folder] enrich 失败:", (it.get("Name") or "")[:40], exc, flush=True)
    except Exception as exc:
        print("[folder] after_write 出错:", exc, flush=True)


def _job_progress(job_id, **kw):
    if not job_id:
        return
    try:
        import task_manager
        task_manager.update_progress(job_id, **kw)
    except Exception:
        pass


def _job_check_cancel(job_id):
    if not job_id:
        return
    try:
        import task_manager
        task_manager.check_cancel(job_id)
    except ImportError:
        pass


def _local_item_dirs(item, is_movie):
    if is_movie:
        return [LocalDirectWriter._movie_dir_rel(item)]
    show_rel, season_rel = LocalDirectWriter._tv_dirs(item)
    out = [show_rel]
    if season_rel and season_rel not in out:
        out.append(season_rel)
    return out


def _local_nfo_missing(root_real, item, is_movie):
    """判断条目应存在的 sidecar NFO 是否缺失（只查文件是否存在，不访问网络）。"""
    show = str(item.get("show") or "").strip()
    if not show or not root_real:
        return False
    if is_movie:
        d = LocalDirectWriter._movie_dir_rel(item)
        parts = [p for p in d.split("/") if p] + ["movie.nfo"]
        return not os.path.isfile(os.path.join(root_real, *parts))
    show_rel, season_rel = LocalDirectWriter._tv_dirs(item)
    parts = [p for p in show_rel.split("/") if p] + ["tvshow.nfo"]
    if not os.path.isfile(os.path.join(root_real, *parts)):
        return True
    if season_rel:
        parts = [p for p in season_rel.split("/") if p] + ["season.nfo"]
        if not os.path.isfile(os.path.join(root_real, *parts)):
            return True
    return False


def run_folder(db_path, fid, forced=False, job_id=None):
    """兼容旧入口：fid 可以是旧 folders.id 或新 media_sources.id。"""
    conn = _db(db_path)
    try:
        source = _resolve_source_for_folder(conn, fid)
    finally:
        conn.close()
    if not source:
        return {"ok": False, "msg": "目录不存在", "status": "missing"}
    return run_source(db_path, source["id"], forced=forced, job_id=job_id)


def run_source(db_path, sid, forced=False, job_id=None):
    """同步一个媒体来源（按 source_id 互斥；不同来源受控并发由任务中心调度）。"""
    if not _claim_fid(sid):
        return {"ok": False, "msg": "该来源已有同步在跑"}
    with _active_guard:
        _state["running"] = True
        _state["current"] = str(sid)
    try:
        return _run_source(db_path, sid, forced=forced, job_id=job_id)
    finally:
        _release_fid(sid)


def _run_alist_pipeline(conn, source, entries, is_movie, job_id, res, snap, scan_complete):
    """Alist/STRM 写入流水线（保持原有输出路径、URL、未匹配隔离、同 URL 去重）。"""
    sid = source["id"]
    source_root = source["source_root"]
    new_items = [(k, v) for k, v in entries.items() if k not in snap]
    res["total"] = len(entries)
    dirs = []
    ok, skip, errs, samples = [], [], 0, []
    if stage.STAGE_ENABLED:  # 旧暂存模式（默认关闭，兜底用）
        base = stage.stage_base(source.get("legacy_folder_id") or sid)
        stage.reset(base)
        ok, skip, errs, samples = stage.write_local(
            base, new_items, lambda rel: _stream_url(rel, source_root))
        if ok:
            moved, pfailed = stage.promote(source, entries, ok, base)
            if pfailed:
                errs += len(pfailed)
                res["details"].append(f"! {len(pfailed)} 个文件搬运失败，保留在暂存区")
            ok = [k for k in ok if k in moved]
    else:
        if is_movie:
            keep_items, unmatched = [], []
            _cache = {}
            for k, v in new_items:
                s = v.get("show") or ""
                if s not in _cache:
                    _cache[s] = _tmdb_ok(s)
                (keep_items if _cache[s] else unmatched).append((k, v))
            if unmatched:
                _write_direct(PENDING_LIB, unmatched, True, source_root)
                _grp = {}
                for k, v in unmatched:
                    _grp.setdefault(v["show"], []).append(v)
                for s, vs in _grp.items():
                    _files = [{"rel": x["rel"], "url_rel": x["url_rel"]} for x in vs]
                    conn.execute(
                        "INSERT INTO pending_movies(name,kind,alist_path,files,note,created_at,updated_at,target)"
                        " VALUES(?,?,?,?,?,?,?,?)",
                        (s, "unmatched", source_root, json.dumps(_files, ensure_ascii=False),
                         "auto", now(), now(), source["target_path"]))
                conn.commit()
                res["details"].append("未匹配 %d 部：已移入未匹配区，不加入 Emby" % len(_grp))
            new_items = keep_items
        existing = _scan_urls(source["target_path"])

        def _sink(kind, dst):
            try:
                ArtifactManifest(conn, sid).record(dst, kind=kind)
            except Exception:
                pass

        ok, skip, errs, samples, dirs, dedup = _write_direct(
            source["target_path"], new_items, is_movie, source_root,
            existing=existing, artifact_sink=_sink)
        _invalidate_url_index(source["target_path"])
        if dedup:
            res["details"].append(f"同 URL 去重 {dedup} 个文件")
    res["new"], res["errors"] = len(ok), errs
    res["skipped"] = len(entries) - len(ok)
    if samples:
        res["details"].append("写入失败示例: " + "; ".join(samples))
    if res.get("unresolved"):
        res["details"].append(f"! {res['unresolved']} 个文件无法识别集数，已跳过")
    added = {}
    for k in ok:
        s = entries[k]["show"]
        added[s] = added.get(s, 0) + 1
    for s, c in sorted(added.items(), key=lambda x: (-x[1], x[0]))[:100]:
        res["details"].append(f"+ {s} ({c})")
    if scan_complete:
        kept = (snap & set(entries)) | set(ok) | set(skip)
        _save_source_snapshot(conn, source, sorted(kept), 1)
        status = "completed" if errs == 0 else "completed_with_errors"
    else:
        status = "partial"
        res["details"].append("! 本次扫描不完整，未更新快照")
    if res["new"] > 0 or (dirs and not scan_complete):
        if dirs:
            _spawn_bg("emby_after_write", _after_write,
                      {"target_path": source["target_path"], "dirs": dirs,
                       "is_movie": is_movie},
                      dedup_key="emby_after_write:%s" % source["target_path"],
                      paths=[source["target_path"]])
        else:
            _spawn_bg("emby_refresh", _refresh, {"names": sorted(added)[:40]},
                      dedup_key="emby_refresh:%d" % sid)
    return status


def _run_local_pipeline(conn, source, scan, entries, is_movie, forced, job_id, res,
                        old_map, adapter):
    """本地目录 direct 流水线：原视频不动，只写 sidecar NFO 并通知 Emby。"""
    files = list(scan.files)
    cur_map = {}
    for mf in files:
        if hasattr(mf, "relative_path"):
            cur_map[mf.relative_path] = adapter.get_identity(source, mf)
        else:
            rel = str(mf[0] if not isinstance(mf, str) else mf)
            size = int(mf[1] or 0) if (not isinstance(mf, str) and len(mf) > 1) else 0
            cur_map[rel] = "%s|%d|0" % (rel, size)
    scan_complete = bool(getattr(scan, "complete", False))
    new_rels = [r for r in cur_map if r not in old_map]
    changed_rels = [r for r in cur_map if r in old_map and old_map[r] != cur_map[r]]
    missing_rels = [r for r in old_map if r not in cur_map] if scan_complete else []
    res["total"] = len(files)
    res["new"] = len(new_rels)
    res["changed"] = len(changed_rels)
    res["skipped"] = max(0, len(cur_map) - len(new_rels) - len(changed_rels))
    res["details"].append("增量: 新增 %d / 变更 %d / 未变 %d / 缺失 %d"
                          % (len(new_rels), len(changed_rels), res["skipped"], len(missing_rels)))
    if missing_rels:
        res["details"].append(
            "上次存在、本次未找到 %d 个文件（仅标记 missing，不删除任何原视频）: %s"
            % (len(missing_rels), ", ".join(missing_rels[:5])))

    if forced or not old_map:
        todo_items = list(entries.items())
    else:
        changed_set = set(new_rels) | set(changed_rels)
        todo_items = [(k, v) for k, v in entries.items()
                      if str(v.get("source_rel") or v.get("url_rel") or "") in changed_set]

    write_nfo = bool(int(source.get("write_nfo") if source.get("write_nfo") is not None else 1))
    unmatched_rels = set()
    _tmdb_cache = {}

    def _movie_ok(show):
        if show not in _tmdb_cache:
            _tmdb_cache[show] = _tmdb_ok(show)
        return _tmdb_cache[show]

    if is_movie and todo_items:
        keep_items, unmatched_shows = [], {}
        for k, v in todo_items:
            s = v.get("show") or ""
            if _movie_ok(s):
                keep_items.append((k, v))
            else:
                unmatched_shows[s] = unmatched_shows.get(s, 0) + 1
                unmatched_rels.add(str(v.get("source_rel") or v.get("url_rel") or ""))
        if unmatched_shows:
            res["details"].append(
                "未匹配 %d 部：保留原视频、不写 NFO，下次完整扫描会重试: %s"
                % (len(unmatched_shows), ", ".join(list(unmatched_shows)[:5])))
            res["unmatched_shows"] = sorted(unmatched_shows)
        todo_items = keep_items

    emby_dirs = set()
    failed_rels = set()
    root_real = ""
    writer_items = list(todo_items)
    if write_nfo and (todo_items or entries):
        try:
            root_real = LocalDirectorySourceAdapter().normalize_root(source["source_root"])
        except Exception as exc:
            res["errors"] = max(1, res.get("errors") or 0)
            res["details"].append("失败: 本地来源路径无效: %s" % exc)
            return "failed"
        # 增量模式下补写“快照中已有但 NFO 缺失”的条目（如上次关闭写 NFO / NFO 被删 / 设置刚开启）
        if not (forced or not old_map):
            in_todo = {str(v.get("source_rel") or v.get("url_rel") or "") for _k, v in todo_items}
            repaired = 0
            for k, v in entries.items():
                rel = str(v.get("source_rel") or v.get("url_rel") or "")
                if rel in in_todo or rel in unmatched_rels:
                    continue
                if not _local_nfo_missing(root_real, v, is_movie):
                    continue
                if is_movie:
                    s = v.get("show") or ""
                    if not _movie_ok(s):
                        unmatched_rels.add(rel)
                        continue
                writer_items.append((k, v))
                repaired += 1
            if repaired:
                res["details"].append("补写缺失 NFO: %d 个条目" % repaired)

    if write_nfo and writer_items:
        writer = LocalDirectWriter(
            source, root_real, conn=conn, source_id=source["id"],
            overwrite_fn=_allow_overwrite_setting,
            nfo_fn=lambda *a, **k: stage.nfo_files(*a, **k),
            clean_fn=lambda s: stage.clean_dir_name(s))
        w = writer.write(writer_items, is_movie)
        res["details"].append(
            "NFO: 新建 %d / 更新 %d / 跳过 %d / 保护用户文件 %d / 失败 %d"
            % (len(w["written"]), len(w["updated"]), len(w["skipped"]),
               len(w["protected"]), len(w["errors"])))
        if w["protected"]:
            try:
                sample = [os.path.relpath(p, root_real) for p in w["protected"][:5]]
            except Exception:
                sample = w["protected"][:5]
            res["details"].append("保留用户已有 NFO（未覆盖）: " + ", ".join(sample))
        if w["errors"]:
            res["errors"] = max(res.get("errors") or 0, len(w["errors"]))
            res["details"].append("NFO 写入失败示例: " + "; ".join(
                "%s: %s" % (str(a)[:60], str(b)[:100]) for a, b in w["errors"][:5]))
            failed_rels.update(w.get("failed_source_rels") or set())
        emby_dirs.update(w.get("changed_dirs") or [])
    elif not write_nfo:
        res["details"].append("NFO 生成已关闭：仅扫描与 Emby 刷新")

    # 真实视频新增/变更所在目录也要通知 Emby（direct 模式 Emby 直接读取原视频）
    for k, v in todo_items:
        emby_dirs.update(_local_item_dirs(v, is_movie))
    for rel in new_rels + changed_rels:
        if rel in unmatched_rels:
            continue
        emby_dirs.update(_local_item_dirs({"source_rel": rel}, is_movie))

    emby_res = None
    if emby_dirs:
        emby_root = str(source.get("emby_path") or "").strip()
        emby_res = _emby_refresh_batch(emby_root, sorted(emby_dirs), is_movie=is_movie)
        res["emby"] = emby_res
        res["details"].append("[emby] " + (emby_res.get("msg") or ("ok" if emby_res.get("ok") else "失败")))
        if not emby_res.get("ok"):
            res["emby_error"] = emby_res.get("msg") or "Emby 刷新失败"

    if scan_complete:
        # 完整扫描：推进快照；写入失败/未匹配的文件排除，等待下次重试
        exclude = set(failed_rels) | set(unmatched_rels)
        snap_map = {rel: ident for rel, ident in cur_map.items() if rel not in exclude}
        _save_source_snapshot(conn, source, snap_map, 2)
        status = "completed" if (res.get("errors") or 0) == 0 else "completed_with_errors"
    else:
        status = "partial"
        res["details"].append("! 本次扫描不完整，未更新快照")
    if emby_res is not None and not emby_res.get("ok") and status.startswith("completed"):
        status = "completed_with_errors"
    return status


def _run_source(db_path, sid, forced=False, job_id=None):
    """来源同步主体：统一扫描契约 + 通用解析 + 按来源 writer + 隔离日志/快照。"""
    conn = None
    log_id = None
    legacy_log_id = None
    source = None
    scan_complete = False
    problems = []
    res = {"new": 0, "changed": 0, "skipped": 0, "errors": 0, "unresolved": 0,
           "total": 0, "details": []}
    status = "failed"
    cancelled_exc = None
    try:
        try:
            conn = _db(db_path)
            conn.execute("PRAGMA busy_timeout=10000")
            source = _resolve_source(conn, sid)
            if not source:
                res["msg"] = "来源不存在"
                status = "missing"
                return {"ok": False, "msg": "来源不存在", "status": "missing"}
            sid = source["id"]
            source_type = source.get("source_type") or "alist"
            now_ts = now()
            conn.execute("UPDATE media_sources SET last_sync=? WHERE id=?", (now_ts, sid))
            if source.get("legacy_folder_id"):
                conn.execute("UPDATE folders SET last_sync=? WHERE id=?",
                             (now_ts, source["legacy_folder_id"]))
            cur = conn.execute(
                "INSERT INTO media_source_logs(source_id,source_type,source_name,started_at,status) "
                "VALUES(?,?,?,?, 'running')",
                (sid, source_type, source.get("name") or "", now_ts))
            log_id = cur.lastrowid
            if source.get("legacy_folder_id"):
                cur2 = conn.execute(
                    "INSERT INTO folder_logs(folder_id,alist_path,started_at,status) "
                    "VALUES(?,?,?, 'running')",
                    (source["legacy_folder_id"], source.get("source_root") or "", now_ts))
                legacy_log_id = cur2.lastrowid
            conn.commit()
            _job_check_cancel(job_id)
            _job_progress(job_id, message="扫描来源 %s" % (source.get("name") or source.get("source_root")),
                          stage="scan")
            adapter = _adapter_for(source)
            scan = adapter.scan(source, job_id=job_id,
                                on_log=lambda m: print("[source]", m, flush=True))
            if scan is None:
                raise RuntimeError("来源扫描未返回结果")
            files = list(scan.files)
            scan_complete = bool(getattr(scan, "complete", False))
            if getattr(scan, "truncated", False):
                problems.append("达到扫描文件上限（已读 %d 个）" % len(files))
            failed_dirs = list(getattr(scan, "failed_dirs", None) or [])
            if failed_dirs:
                problems.append("%d 个目录读取失败（如 %s）"
                                % (len(failed_dirs), str(failed_dirs[0])[:80]))
            scan_errors = list(getattr(scan, "errors", None) or [])
            if getattr(scan, "error", ""):
                scan_errors.insert(0, str(scan.error))
            if scan_errors:
                problems.append("; ".join(str(x) for x in scan_errors[:3])[:300])
            res["details"].append(
                "扫描: 目录 %s 个 / 文件 %s 个 / 耗时 %ss / 完整=%s"
                % (getattr(scan, "scanned_dirs", "-"),
                   getattr(scan, "scanned_files", len(files)),
                   getattr(scan, "elapsed_seconds", "-"), scan_complete))
            if problems:
                res["details"].append("! 本次扫描不完整，保留上次完整快照: " + "；".join(problems))
            _job_check_cancel(job_id)
            _job_progress(job_id, message="解析并处理 %d 个文件" % len(files),
                          current=0, total=len(files), stage="write")

            is_movie = _library_is_movie(source.get("library"))

            if not files:
                if not scan_complete:
                    status = "partial"
                    res["errors"] = max(1, res["errors"])
                    res["details"].append("! 本次扫描不完整，未更新快照")
                else:
                    status = "empty"
                    res["details"].append("源目录为空（来源中不存在或没有视频）")
            else:
                _is_local = source_type == "local"
                _root_name = ""
                if _is_local:
                    try:
                        _root_name = os.path.basename(
                            LocalDirectorySourceAdapter().normalize_root(source.get("source_root")))
                    except Exception:
                        _root_name = os.path.basename(
                            str(source.get("source_root") or "").rstrip("/"))
                entries, dupes, unresolved = _parse_files(
                    files, is_movie, local_layout=_is_local, root_name=_root_name)
                res["unresolved"] = unresolved
                if unresolved:
                    res["details"].append(f"! {unresolved} 个文件无法识别集数，已跳过")
                if dupes:
                    res["details"].append(f"同来源重复文件 {dupes} 个（保留更优版本）")
                _job_check_cancel(job_id)
                if source_type == "local":
                    old_map = _snapshot_local(conn, source)
                    status = _run_local_pipeline(
                        conn, source, scan, entries, is_movie, forced, job_id, res,
                        old_map, adapter)
                else:
                    snap = _snapshot(conn, sid)
                    status = _run_alist_pipeline(
                        conn, source, entries, is_movie, job_id, res, snap, scan_complete)
        except Exception as exc:
            if type(exc).__name__ == "TaskCancelled":
                status = "cancelled"
                res["details"].append("已取消")
                cancelled_exc = exc
            else:
                status = "failed"
                res["errors"] = max(1, res["errors"])
                res["details"].append("失败: %s" % exc)
                print("[source] error:", exc, flush=True)
                print(traceback.format_exc(), flush=True)
        if conn is not None and log_id is not None and source is not None:
            try:
                details_json = json.dumps(res["details"], ensure_ascii=False)[:4000]
                incomplete = 0 if scan_complete else 1
                conn.execute(
                    "UPDATE media_source_logs SET finished_at=?,status=?,total_count=?,new_count=?,"
                    "changed_count=?,skipped_count=?,error_count=?,incomplete_count=?,details=? "
                    "WHERE id=?",
                    (now(), status, int(res.get("total") or 0), int(res.get("new") or 0),
                     int(res.get("changed") or 0), int(res.get("skipped") or 0),
                     int(res.get("errors") or 0), incomplete, details_json, log_id))
                if legacy_log_id is not None:
                    conn.execute(
                        "UPDATE folder_logs SET finished_at=?,status=?,new_count=?,skip_count=?,"
                        "error_count=?,details=? WHERE id=?",
                        (now(), status, int(res.get("new") or 0), int(res.get("skipped") or 0),
                         int(res.get("errors") or 0), details_json, legacy_log_id))
                if status.startswith("completed") or status == "empty":
                    if status == "empty":
                        last_msg = "源目录为空"
                    else:
                        last_msg = "完成: +%d 新增" % int(res.get("new") or 0)
                        if res.get("changed"):
                            last_msg += ", %d 变更" % int(res.get("changed") or 0)
                        if res.get("skipped"):
                            last_msg += ", %d 跳过" % int(res.get("skipped") or 0)
                        if res.get("errors"):
                            last_msg += ", %d 错误" % int(res.get("errors") or 0)
                    if res.get("emby_error"):
                        last_msg += " / Emby: " + str(res["emby_error"])[:100]
                elif status == "partial":
                    last_msg = "扫描不完整，未更新快照" + ((": " + problems[0][:160]) if problems else "")
                    if res.get("emby_error"):
                        last_msg += " / Emby: " + str(res["emby_error"])[:80]
                elif status == "cancelled":
                    last_msg = "已取消"
                else:
                    last_msg = (res["details"][-1] if res["details"] else status)
                conn.execute(
                    "UPDATE media_sources SET last_sync=?, last_status=?, last_msg=?, last_new=? "
                    "WHERE id=?",
                    (now(), status, last_msg[:300], int(res.get("new") or 0), source["id"]))
                if source.get("legacy_folder_id"):
                    conn.execute(
                        "UPDATE folders SET last_sync=?, last_msg=?, last_new=? WHERE id=?",
                        (now(), last_msg[:300], int(res.get("new") or 0),
                         source["legacy_folder_id"]))
                conn.commit()
            except Exception as exc:
                print("[source] 写任务状态失败:", exc, flush=True)
    finally:
        try:
            if conn is not None:
                conn.close()
        except Exception:
            pass
    if cancelled_exc is not None:
        raise cancelled_exc
    res["status"] = status
    return res


def _refresh(names):
    if isinstance(names, dict):
        names = names.get("names") or []
    try:
        emby = Emby()
        for name in names:
            try:
                s = emby.find_series(name)
                if s:
                    emby.refresh_series(s["Id"])
            except Exception:
                pass
    except Exception:
        pass


def _spawn_bg(kind, fn, payload, dedup_key="", paths=None):
    """后台子任务统一进入任务中心；没有任务中心（独立调用/测试）时降级为守护线程。"""
    try:
        import task_manager
        tm = task_manager.get()
        if tm is not None:
            got = tm.submit(kind, payload=payload, dedup_key=dedup_key, paths=paths)
            if got:
                return got
    except Exception as exc:
        print("[folder] 提交任务中心失败，降级为直接线程:", exc, flush=True)
    t = threading.Thread(target=fn, args=(payload,), daemon=True)
    t.start()
    return None


def register_tasks(tm):
    """把媒体来源同步相关处理器注册到任务中心。"""
    def _wrap(out):
        st = out.get("status") if isinstance(out, dict) else None
        return {"ok": bool(out.get("ok", True)) and st not in ("failed", "missing"),
                "msg": st or out.get("msg") or "", "data": out}

    def _source_job(p, j):
        return _wrap(run_source(p.get("db_path"), int(p.get("sid")),
                                bool(p.get("forced")), job_id=j.get("id")))

    def _folder_job(p, j):
        return _wrap(run_folder(p.get("db_path"), int(p.get("fid")),
                                bool(p.get("forced")), job_id=j.get("id")))

    tm.register("source_sync", _source_job)
    tm.register("folder_sync", _folder_job)
    tm.register("emby_after_write", lambda p, j: _after_write(p) or {"ok": True})
    tm.register("emby_refresh", lambda p, j: _refresh(p) or {"ok": True})


def submit_source(db_path, sid, forced=False):
    """提交一个媒体来源同步任务到任务中心；未初始化时返回 None。"""
    try:
        import task_manager
        tm = task_manager.get()
        if tm is None:
            return None
        return tm.submit("source_sync", {"db_path": db_path, "sid": int(sid),
                                         "forced": bool(forced)},
                         dedup_key="source:%d" % int(sid),
                         paths=source_paths(db_path, sid))
    except Exception:
        return None


def submit_folder(db_path, fid, forced=False):
    """兼容旧入口：提交旧 folder 对应的来源同步任务。"""
    conn = None
    try:
        conn = _db(db_path)
        source = _resolve_source_for_folder(conn, fid)
    except Exception:
        source = None
    finally:
        if conn is not None:
            conn.close()
    if not source:
        return None
    return submit_source(db_path, source["id"], forced=forced)


def scheduler_loop(db_path):
    while True:
        time.sleep(60)
        try:
            conn = _db(db_path)
            rows = conn.execute(
                "SELECT id,last_sync,interval_min FROM media_sources WHERE enabled=1").fetchall()
            conn.close()
            if not rows:
                continue
            # 到点的来源都提交到任务中心（同一 source dedup，不会重复入队）
            now_dt = datetime.now(CN_TZ).replace(tzinfo=None)
            for r in rows:
                due = True
                if r["last_sync"]:
                    try:
                        lt = datetime.strptime(r["last_sync"], "%Y-%m-%d %H:%M:%S")
                        due = (now_dt - lt) >= timedelta(minutes=int(r["interval_min"] or 120))
                    except ValueError:
                        due = True
                if not due:
                    continue
                got = submit_source(db_path, r["id"])
                if got is None:
                    run_source(db_path, r["id"])
        except Exception:
            time.sleep(120)

"""追剧助手：把网盘分享挂到 Alist，生成 strm 交给 Emby，并支持 PanSou 网盘搜索。"""
import base64
import json
import os
import re
import shlex
import sqlite3
import threading
import time
import traceback
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone

CN_TZ = timezone(timedelta(hours=8))

from flask import Flask, Response, jsonify, request, render_template

import auth
import db_backup
import enrich
import folders
import naming
import quark
import metadata
import tidy
import quality
import settings
import task_manager
from core import (Alist, Emby, LIB_PATH, LIB_ROOT, MOUNT_ROOT, SHARE_ROOT,
                  STREAM_BASE, detect_platform, exec_script, pansou_search,
                  parse_share_url, share_url)

DB_PATH = os.environ.get("DB_PATH", "/data/chase.db")
SYNC_INTERVAL = int(os.environ.get("SYNC_INTERVAL", "600"))

# 主题 ID 长期持久化在 UI_THEME，旧值必须保持可用。
THEMES = {
    "classic": "index.html",
    "editorial": "theme-editorial.html",
    "cards": "theme-cards.html",
    "midnight": "theme-editorial.html",
    "atelier": "theme-cards.html",
}
THEME_LABELS = {
    "classic": "Cinema Noir · 影院黑金",
    "editorial": "Nordic Editorial · 北欧编辑室",
    "cards": "Aurora · 极光卡片",
    "midnight": "Midnight Ops · 深海控制台",
    "atelier": "Film Atelier · 电影典藏馆",
}


def _theme():
    t = (settings.get("UI_THEME") or "classic").strip().lower()
    return t if t in THEMES else "classic"

app = Flask(__name__)
_lock = threading.Lock()
_state = {"running": False, "current": "", "progress": "", "last": ""}
_db_lock = threading.Lock()
_show_lock = threading.Lock()

alist = Alist()
emby = Emby()


def _reload_runtime():
    """设置保存后，把配置同步到 core/app 模块的全局变量（立即生效）。"""
    settings.apply()
    import core
    global LIB_PATH, LIB_ROOT, STREAM_BASE, MOUNT_ROOT, SHARE_ROOT
    LIB_PATH = core.LIB_PATH
    LIB_ROOT = core.LIB_ROOT
    STREAM_BASE = core.STREAM_BASE
    # 修：这两个是 app.py 导入时的快照，原来热更新没同步，改路径后仍用旧值
    MOUNT_ROOT = getattr(core, "MOUNT_ROOT", MOUNT_ROOT)
    SHARE_ROOT = getattr(core, "SHARE_ROOT", SHARE_ROOT)


def _settings_payload():
    vals = settings.resolved()
    stored = settings.stored()
    groups = []
    for g in settings.GROUPS:
        fields = []
        for f in g["fields"]:
            key = f["key"]
            if f.get("hidden"):
                continue
            env_name = f.get("env", key)
            if key in stored:
                src = "database"
            elif os.environ.get(env_name):
                src = "env"
            else:
                src = "default"
            item = {"key": key, "label": f["label"], "type": f.get("type", "text"),
                    "value": vals.get(key, ""), "source": src,
                    "placeholder": f.get("placeholder", ""),
                    "hint": f.get("hint", "")}
            if f.get("secret"):
                item["secret"] = True
                item["has_value"] = bool(vals.get(key))
                item["value"] = ""
            for opt in ("options", "min", "max", "default"):
                if opt in f:
                    item[opt] = f[opt]
            fields.append(item)
        groups.append({"id": g["id"], "title": g["title"],
                       "desc": g.get("desc", ""), "test": g.get("test", ""),
                       "fields": fields})
    return groups


# ---------------------------------------------------------------- DB
def get_db():
    conn = sqlite3.connect(DB_PATH, timeout=30)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("PRAGMA busy_timeout=10000")
    except sqlite3.Error:
        pass
    return conn


SCHEMA_VERSION = 3


def backup_db(keep=None):
    """备份数据库（委托 db_backup 模块，保留最近 keep 份；keep 默认读设置 BACKUP_KEEP）。"""
    import db_backup
    if keep is None:
        try:
            keep = settings.get_int("BACKUP_KEEP") or 5
        except Exception:
            keep = 5
    return db_backup.backup_db(DB_PATH, keep=keep)


def backup_loop():
    """定时备份：启动已备份一次，之后按 BACKUP_INTERVAL_HOURS 补充，避免长期不重启没有新备份。"""
    while True:
        try:
            hours = max(1, settings.get_int("BACKUP_INTERVAL_HOURS") or 24)
            files = db_backup.list_backups(DB_PATH)
            latest = 0
            for f in files:
                if os.path.basename(f["name"]).startswith("chase-"):
                    try:
                        latest = max(latest, os.path.getmtime(f["path"]))
                    except OSError:
                        pass
            if latest == 0 or (time.time() - latest) >= hours * 3600:
                out = backup_db()
                if out:
                    log("定时数据库备份完成: %s" % os.path.basename(out), "INFO")
        except Exception as exc:
            try:
                log("定时备份失败: %s" % exc, "WARN")
            except Exception:
                pass
        time.sleep(300)


def _column_exists(conn, table, col):
    return col in {r[1] for r in conn.execute("PRAGMA table_info(%s)" % table)}


def _migrate(conn):
    """版本化迁移：每一步都幂等，重复执行安全。"""
    conn.execute("CREATE TABLE IF NOT EXISTS schema_migrations ("
                 "version INTEGER PRIMARY KEY, applied_at TEXT, note TEXT)")
    done = {r[0] for r in conn.execute("SELECT version FROM schema_migrations")}

    def _apply(version, note, fn):
        if version in done:
            return
        fn()
        conn.execute("INSERT OR REPLACE INTO schema_migrations(version,applied_at,note) "
                     "VALUES(?,?,?)", (version, now(), note))

    def _v1():
        # 追剧表历史增量列（旧库补列，新库无操作）
        for col, ddl in (
                ("interval_min", "INTEGER DEFAULT 10"), ("tidy", "INTEGER DEFAULT 1"),
                ("mode", "TEXT DEFAULT 'share'"), ("dest_fid", "TEXT"),
                ("auto", "INTEGER DEFAULT 0"), ("search_kw", "TEXT"),
                ("last_opt", "TEXT"), ("spec", "TEXT"),
                ("score", "INTEGER DEFAULT 0"), ("needs_rebuild", "INTEGER DEFAULT 0"),
                ("tmdb_id", "INTEGER"), ("tmdb_name", "TEXT")):
            if not _column_exists(conn, "shows", col):
                conn.execute("ALTER TABLE shows ADD COLUMN %s %s" % (col, ddl))

    def _v2():
        # 统一任务中心表 + 常用查询索引
        conn.executescript("""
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
        CREATE INDEX IF NOT EXISTS idx_shows_enabled ON shows(enabled, id);
        """)

    def _v3():
        # 任务生命周期字段（取消/进度/重试关联）与备份配置
        for col, ddl in (("cancel_requested", "INTEGER DEFAULT 0"),
                         ("progress", "TEXT DEFAULT ''"),
                         ("parent_id", "INTEGER DEFAULT 0")):
            if not _column_exists(conn, "task_jobs", col):
                conn.execute("ALTER TABLE task_jobs ADD COLUMN %s %s" % (col, ddl))

    def _v4():
        # 追剧是否转存到自己网盘（仅夸克分享）
        if not _column_exists(conn, "shows", "save_cloud"):
            conn.execute("ALTER TABLE shows ADD COLUMN save_cloud INTEGER DEFAULT 0")

    def _v5():
        # 手动匹配 TMDB 时选择的季；NULL 表示不限定季（全剧）。
        if not _column_exists(conn, "shows", "tmdb_season"):
            conn.execute("ALTER TABLE shows ADD COLUMN tmdb_season INTEGER")

    def _v6():
        # 多季 / 指定集数选择；JSON 存储，旧版 tmdb_season 保留兼容。
        for col, ddl in (("tmdb_seasons", "TEXT"), ("tmdb_episodes", "TEXT")):
            if not _column_exists(conn, "shows", col):
                conn.execute("ALTER TABLE shows ADD COLUMN %s %s" % (col, ddl))

    _apply(1, "shows columns", _v1)
    _apply(2, "task_jobs and indexes", _v2)
    _apply(3, "task lifecycle columns", _v3)
    _apply(4, "show save_cloud option", _v4)
    _apply(5, "show tmdb season", _v5)
    _apply(6, "show tmdb multi season selection", _v6)


def init_db():
    conn = get_db()
    conn.executescript("""
    CREATE TABLE IF NOT EXISTS health_reports (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        ts TEXT, shows INTEGER DEFAULT 0, issues INTEGER DEFAULT 0,
        fixed INTEGER DEFAULT 0, detail TEXT DEFAULT ''
    );
    CREATE TABLE IF NOT EXISTS shows (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        name TEXT NOT NULL,
        platform TEXT,
        share_id TEXT,
        share_pwd TEXT,
        mount_path TEXT,
        storage_id INTEGER,
        emby_id TEXT,
        kind TEXT DEFAULT 'tv',
        enabled INTEGER DEFAULT 1,
        created_at TEXT,
        last_sync TEXT,
        last_msg TEXT,
        ep_count INTEGER DEFAULT 0,
        files TEXT DEFAULT '[]',
        auto INTEGER DEFAULT 0,
        search_kw TEXT,
        save_cloud INTEGER DEFAULT 0,
        tmdb_id INTEGER,
        tmdb_name TEXT,
        tmdb_season INTEGER,
        tmdb_seasons TEXT,
        tmdb_episodes TEXT
    );
    CREATE TABLE IF NOT EXISTS logs (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        ts TEXT,
        show_id INTEGER,
        level TEXT,
        message TEXT
    );
    CREATE TABLE IF NOT EXISTS show_sources (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        show_id INTEGER,
        platform TEXT,
        share_id TEXT,
        share_pwd TEXT,
        mount_path TEXT,
        storage_id INTEGER,
        note TEXT,
        created_at TEXT
    );
    CREATE TABLE IF NOT EXISTS episode_map (
        show_id INTEGER NOT NULL,
        rel TEXT NOT NULL,
        season INTEGER NOT NULL,
        episode INTEGER NOT NULL,
        updated_at TEXT,
        PRIMARY KEY (show_id, rel)
    );
    CREATE TABLE IF NOT EXISTS pending_movies (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        name TEXT,
        kind TEXT,
        alist_path TEXT,
        files TEXT,
        note TEXT,
        created_at TEXT,
        updated_at TEXT,
        target TEXT
    );
    CREATE INDEX IF NOT EXISTS idx_logs_ts ON logs(ts DESC);
    CREATE INDEX IF NOT EXISTS idx_logs_show ON logs(show_id, id DESC);
    CREATE INDEX IF NOT EXISTS idx_show_sources_sid ON show_sources(show_id);
    CREATE INDEX IF NOT EXISTS idx_episode_map_sid ON episode_map(show_id);
    """)
    # WAL + busy_timeout：并发任务读写时减少 database is locked
    try:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.execute("PRAGMA busy_timeout=10000")
    except sqlite3.Error:
        pass
    _migrate(conn)
    conn.commit()
    conn.close()
    folders.init_tables(DB_PATH)


def log(msg, level="INFO", show_id=None):
    ts = now()
    try:
        conn = get_db()
        conn.execute("INSERT INTO logs (ts, show_id, level, message) VALUES (?,?,?,?)",
                     (ts, show_id, level, str(msg)[:2000]))
        conn.commit()
        conn.close()
    except sqlite3.Error:
        pass
    print(f"[{ts}] {level} {msg}", flush=True)


def now():
    return datetime.now(CN_TZ).strftime("%Y-%m-%d %H:%M:%S")


def _int_arg(name, default, low, high):
    """把 query 参数安全地转成有界整数，避免 ?page=abc 直接 500。"""
    try:
        v = int(request.args.get(name, default))
    except (TypeError, ValueError):
        return default
    return max(low, min(high, v))


# ---------------------------------------------------------------- 同步核心
def write_strm(items, show_id=None, overwrite=False):
    """items: [(target_relpath, url)] 或 [(target_relpath, url, True)]。

    第三项为 True 表示这一条强制覆盖（用于清晰度更高版本的自动替换）；
    返回写入条数。overwrite=True 时整批强制覆盖。
    """
    forced = [(it[0], it[1]) for it in items if len(it) > 2 and it[2]]
    normal = [(it[0], it[1]) for it in items if not (len(it) > 2 and it[2])]
    written = 0
    if forced:
        written += _write_strm_batch(forced, show_id, True)
    if normal:
        written += _write_strm_batch(normal, show_id, overwrite)
    return written


def _write_strm_batch(items, show_id=None, overwrite=False):
    if not items:
        return 0
    written = 0
    chunk, size = [], 0
    chunks = []
    for rel, url in items:
        dst = q(LIB_ROOT + '/' + rel)
        tmp = q(LIB_ROOT + '/' + rel + '.chase_tmp')
        mkdir = q(LIB_ROOT + '/' + rel.rsplit('/', 1)[0])
        # 临时文件 + mv 原子替换，避免写入中途失败留下空/半截 strm
        write = (f"if printf '%s\\n' {q(url)} > {tmp} && mv -f {tmp} {dst}; "
                 f"then echo OK; else rm -f {tmp}; echo ERR; fi")
        if overwrite:
            line = f"mkdir -p {mkdir} && {write}"
        else:
            line = (f"mkdir -p {mkdir} && "
                    f"if [ -e {dst} ]; then echo SKIP; else {write}; fi")
        if len(line.encode()) > 4000:
            line = ("mkdir -p %s && printf '%%s\\n' %s > %s") % (
                mkdir, q(url), dst)
        if chunk and (size + len(line.encode()) > 12000 or len(chunk) >= 30):
            chunks.append(chunk)
            chunk, size = [], 0
        chunk.append(line)
        size += len(line.encode())
    if chunk:
        chunks.append(chunk)
    for i, chunk in enumerate(chunks):
        script = "\n".join(chunk)
        code, out, err = exec_script(script, timeout=300)
        if code != 0:
            log(f"写入批次 {i + 1} 失败(exit {code}): {err[:300]}", "ERROR", show_id)
            continue
        written += out.count("OK")
        if out.count("SKIP"):
            log(f"批次 {i + 1}: {out.count('SKIP')} 条已存在", "INFO", show_id)
    return written


def q(text):
    return shlex.quote(str(text))


def cleanup_stale(show_name, keep_rels, show_id=None):
    """把不在本次清单里的旧 .strm 移入 .trash（可恢复），且清理量异常时放弃删除。

    源被换成覆盖更少的分享（例如主源从整季换成只剩 1-3 季）时，直接删会丢内容，
    这里先做「删除量太大」保护，再挪到隐藏的 .trash 目录而不是 rm。
    """
    show_dir = f"{LIB_ROOT}/{naming.sanitize(show_name)}"
    code, out, err = exec_script(
        f"find {q(show_dir)} -path {q(show_dir + '/.trash')} -prune -o "
        f"-name '*.strm' -print", timeout=120)
    if code not in (0, 1):
        log(f"清理残留失败: {err[:200]}", "WARN", show_id)
        return 0
    if not keep_rels:
        return 0
    keep = {f"{LIB_ROOT}/{rel}" for rel in keep_rels}
    stale = [p.strip() for p in out.splitlines() if p.strip() and p.strip() not in keep]
    if not stale:
        return 0
    if len(stale) >= 10 and len(stale) >= 0.15 * max(len(keep), 1):
        log(f"清理保护：本次要删 {len(stale)} 个（保留 {len(keep)} 个），疑似源覆盖不全，"
            f"已跳过删除（如需强删可手动清理）", "WARN", show_id)
        return 0
    stamp = time.strftime("%Y%m%d-%H%M%S")
    trash = f"{show_dir}/.trash/{stamp}"
    cmds = [f"mkdir -p {q(trash)}"]
    moved = 0
    for p in stale:
        name = p[len(show_dir) + 1:].replace("/", "_")
        cmds.append(f"mv -f {q(p)} {q(trash + '/' + name)}")
        moved += 1
    exec_script("\n".join(cmds), timeout=180)
    log(f"清理残留 strm {moved} 个（已移入 .trash/{stamp}，可恢复）", "INFO", show_id)
    return moved


def _probe_dead_sources(show, show_id):
    """同步前逐个探测补充源分享；失效的立即尝试自动换源。"""
    for row in _show_sources(show_id):
        if (row.get("platform") or "quark") != "quark":
            continue
        try:
            ok, _t, _c, reason = quark.probe_share(row["share_id"], row.get("share_pwd") or "")
        except Exception:
            continue
        if ok:
            continue
        # 分享页探测可能因限流/网络抖动误判，再用真实遍历确认一次
        try:
            _st, _tt, _rows = quark.share_walk(row["share_id"], row["share_pwd"] or "")
            if _st == 0 and _rows:
                continue
        except Exception:
            pass
        log(f"补充源 {row['share_id']} 已失效（{reason or '打不开'}），尝试自动换源", "WARN", show_id)
        try:
            _auto_replace_source(show, show_id, row, {row["share_id"]})
        except Exception as exc:
            log(f"自动换源失败: {str(exc)[:80]}", "WARN", show_id)


def _heal_missing_seasons(show, show_id, missing, guide, tried):
    """源覆盖缺季时，从网盘搜索结果里补一个含该季年份文件的源。"""
    name = show.get("name") or ""
    years = set()
    for s, rows in (guide or {}).items():
        if s in missing:
            for row in rows or []:
                d = (row[2] if len(row) > 2 else "") or ""
                if len(d) >= 4:
                    years.add(d[:4])
    if not years:
        return None
    try:
        data = pansou_search(_netdisk_search_kw(show))
    except Exception as exc:
        log(f"缺季换源：搜索失败 {str(exc)[:60]}", "WARN", show_id)
        return None
    for it in ((data.get("results") or {}).get("quark") or [])[:12]:
        _p, sid, pwd = parse_share_url(it.get("url") or "", "")
        if not sid or sid in tried:
            continue
        try:
            _st, _t, rows = quark.share_walk(sid, pwd)
        except Exception:
            continue
        hit = sum(1 for x in rows if x.get("size") and any(y in x["path"] for y in years))
        if hit < 2:
            continue
        try:
            src = attach_source(show_id, "quark", sid, pwd, f"缺季换源（{name}）")
            _ensure_source_storage(src)
            log(f"缺季换源：接入 {sid}（命中 {hit} 个 {'/'.join(sorted(years))} 年文件）",
                "INFO", show_id)
            return src
        except Exception as exc:
            log(f"缺季换源接入失败 {sid}: {str(exc)[:60]}", "WARN", show_id)
    return None




_NFO_DATE_PREFIX = re.compile(r"^(\d{4})\s*[.\-—_ ]\s*(\d{1,2})\s*[.\-—_ ]\s*(\d{1,2})\s*[.\-—_ ]*")


def _episode_title_from_rel(rel):
    """从「剧名 - S04E19 - 20261212-第10期上 音乐…」里取可读集名。"""
    stem = rel.rsplit("/", 1)[-1].rsplit(".", 1)[0]
    return naming.episode_title(stem) or None


def _fix_placeholder_episode_names(show_id, emby_id, items):
    """TMDB 还没收录的集（Emby 显示「第 19 集」）用文件里的真实名称补 .nfo 并刷新。

    只处理名称为空或「第 N 集」的条目，已正常同步的名称不动。
    """
    try:
        users = emby.api("/Users") or []
        uid = users[0]["Id"] if isinstance(users, list) and users else ""
        data = emby.api(f"/Items?UserId={uid}&ParentId={emby_id}&Recursive=true"
                        "&IncludeItemTypes=Episode&Limit=2000")
        eps = {(i.get("ParentIndexNumber"), i.get("IndexNumber")): i
               for i in (data or {}).get("Items") or []}
    except Exception as exc:
        log(f"读取 Emby 集列表失败: {exc}", "WARN", show_id)
        return 0
    fixed = 0
    for it in items:
        rel = it[0]
        m = re.search(r"S(\d{2,3})E(\d{1,4})", rel, re.I)
        if not m:
            continue
        season, ep = int(m.group(1)), int(m.group(2))
        row = eps.get((season, ep))
        if not row:
            continue
        cur = (row.get("Name") or "").strip()
        if cur and not re.fullmatch(r"第\s*\d+\s*集", cur):
            continue
        title = _episode_title_from_rel(rel)
        if not title:
            continue
        nfo_path = LIB_ROOT + "/" + rel[: -len(".strm")] + ".nfo"
        nfo = ('<?xml version="1.0" encoding="utf-8" standalone="yes"?>\n'
               "<episodedetails>\n  <title>%s</title>\n  <season>%d</season>\n"
               "  <episode>%d</episode>\n</episodedetails>\n"
               % (title.replace("&", "&amp;").replace("<", "&lt;"), season, ep))
        b = base64.b64encode(nfo.encode("utf-8")).decode()
        code, out, err = exec_script(
            "mkdir -p %s && printf '%%s' %s | base64 -d > %s"
            % (q(os.path.dirname(nfo_path)), q(b), q(nfo_path)), timeout=60)
        if code != 0:
            log(f"写集 nfo 失败 {rel}: {(err or '')[:120]}", "WARN", show_id)
            continue
        try:
            emby.api(f"/Items/{row['Id']}/Refresh?MetadataRefreshMode=FullRefresh",
                     method="POST")
            fixed += 1
        except Exception as exc:
            log(f"刷新集信息失败 {rel}: {exc}", "WARN", show_id)
    if fixed:
        log(f"已按文件名补全 {fixed} 个 TMDB 未收录的集名称", "INFO", show_id)
    return fixed


def _clearer_version(new_rel, new_size, old_url, old_size):
    """新文件是否比旧文件更清晰：先看文件大小（用户偏好大的），大小相差 <10% 再看画质。"""
    if old_size:
        if new_size > old_size * 1.1:
            return True
        if new_size < old_size * 0.9:
            return False
    try:
        new_score = quality.score(quality.parse(new_rel))
        old_name = urllib.parse.unquote(os.path.basename(old_url or ""))
        old_score = quality.score(quality.parse(old_name))
    except Exception:
        new_score = old_score = 0
    if new_score > old_score + 50:
        return True
    if old_score > new_score + 50:
        return False
    return bool(old_size) and new_size > old_size * 1.02


_URL_OK_CACHE = {}


def _url_alive(url, timeout=8):
    """抽查旧 strm 里的链接是否还能出视频（alist 失败时会返回 200 + JSON 错误体）。"""
    if not url:
        return False
    if url in _URL_OK_CACHE:
        return _URL_OK_CACHE[url]
    ok = False
    try:
        req = urllib.request.Request(url, headers={"Range": "bytes=0-63",
                                                   "User-Agent": "Mozilla/5.0"})
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            if resp.status in (200, 206):
                body = resp.read(64)
                ok = bool(body) and not body.lstrip().startswith(b"{")
    except Exception:
        ok = False
    _URL_OK_CACHE[url] = ok
    return ok


def make_url(mount_path, rel):
    parts = [p for p in (mount_path + "/" + rel).split("/") if p]
    return STREAM_BASE + "/" + "/".join(urllib.parse.quote(p, safe="") for p in parts)


def prepare(show):
    """挂载分享并返回 storage_id。"""
    platform = show["platform"]
    creds = alist.credentials()
    mount_path = show["mount_path"]
    existing = alist.find_storage(mount_path)
    if existing:
        return existing.get("id")
    if platform == "quark":
        addition = {"cookie": creds["quark_cookie"], "share_id": show["share_id"],
                    "share_pwd": show["share_pwd"] or "", "root_folder_id": "0",
                    "order_by": "name", "order_direction": "asc"}
        driver = "QuarkShare"
    elif platform == "aliyun":
        addition = {"share_id": show["share_id"], "share_pwd": show["share_pwd"] or "",
                    "ShareToken": "", "root_folder_id": "root", "order_by": "name",
                    "order_direction": "asc"}
        driver = "AliyundriveShare2Open"
    elif platform == "115":
        addition = {"cookie": creds["115_cookie"], "qrcode_token": "", "qrcode_source": "",
                    "page_size": 1200, "limit_rate": 24, "share_code": show["share_id"],
                    "receive_code": show["share_pwd"] or "", "root_folder_id": "0"}
        driver = "115 Share"
    else:
        raise RuntimeError(f"暂不支持该网盘: {platform}")
    sid = alist.create_storage(mount_path, driver, addition)
    for _ in range(10):
        time.sleep(2)
        try:
            alist.list_dir(mount_path, per_page=1)
            break
        except Exception:
            continue
    return sid


def _dest_refs(dest_fid, exclude_id=None):
    """统计还有多少条追剧引用同一个夸克转存目录。"""
    if not dest_fid:
        return 0
    conn = get_db()
    rows = conn.execute("SELECT id FROM shows WHERE dest_fid=?", (dest_fid,)).fetchall()
    conn.close()
    ex = int(exclude_id or 0)
    return sum(1 for r in rows if int(r["id"]) != ex)


def _find_transfer_dest(show):
    """同一平台同一分享已转存过时，复用已有 dest_fid，避免重复转存占网盘空间。"""
    if not show.get("share_id"):
        return None
    conn = get_db()
    row = conn.execute(
        "SELECT dest_fid FROM shows WHERE id!=? AND platform=? AND share_id=? "
        "AND mode='transfer' AND dest_fid IS NOT NULL AND dest_fid!='' "
        "ORDER BY id LIMIT 1",
        (show.get("id") or 0, show.get("platform"), show.get("share_id"))).fetchone()
    conn.close()
    return row["dest_fid"] if row else None


def _purge_transfer_dest(dest_fid, mount_path, sid=None, label="网盘转存目录"):
    """清理自有网盘里的转存目录内容，并把目录本身移入回收站。返回清理到的项数。"""
    removed = 0
    if mount_path:
        try:
            if alist.find_storage(mount_path):
                removed = max(removed, alist.remove_contents(mount_path) or 0)
        except Exception as exc:
            log(f"清理{label}失败: {str(exc)[:120]}", "WARN", sid)
    cookie = (alist.credentials() or {}).get("quark_cookie") if dest_fid else None
    if dest_fid and cookie:
        try:
            if quark.delete_files(cookie, [dest_fid]):
                return max(removed, 1)
        except Exception as exc:
            log(f"删除{label}文件夹失败: {str(exc)[:120]}", "WARN", sid)
        try:
            children = [i.get("fid") for i in quark.list_files(cookie, dest_fid)
                        if i.get("fid")]
            if children and quark.delete_files(cookie, children):
                removed = max(removed, len(children))
        except Exception as exc:
            log(f"清理{label}子项失败: {str(exc)[:120]}", "WARN", sid)
    return removed


def switch_to_transfer(show):
    """把夸克分享转存到自有网盘，并把挂载换成 Quark（自有网盘）驱动。返回新 storage_id。"""
    creds = alist.credentials()
    cookie = creds.get("quark_cookie")
    if not cookie:
        raise RuntimeError("没有可用的夸克网盘 cookie，无法转存")
    old = alist.find_storage(show["mount_path"])
    dest_fid = show.get("dest_fid") or _find_transfer_dest(show)
    if dest_fid:
        log("复用已转存的网盘目录，避免同一影视重复转存", "INFO", show.get("id"))
    dest, files, title = quark.transfer_share(
        cookie, show["share_id"], show["name"],
        on_log=lambda m: log(m, "INFO", show.get("id")),
        dest_fid=dest_fid, passcode=show.get("share_pwd") or "")
    if old:
        try:
            alist.delete_storage(old["id"])
        except Exception:
            pass
        for _ in range(5):
            time.sleep(1)
            if not alist.find_storage(show["mount_path"]):
                break
        else:
            # alist 的 delete 接口在某些版本上不认 JSON id，退化为把旧挂载改名挪走
            alist.update_storage_field(old["id"], mount_path=f"/追剧/_old_{old['id']}",
                                       remark="已失效的分享挂载")
    addition = {"cookie": cookie, "root_folder_id": dest,
                "order_by": "name", "order_direction": "asc"}
    try:
        sid = alist.create_storage(show["mount_path"], "Quark", addition)
    except Exception:
        # 服务端可能已经建好但响应丢失（重试就会撞 UNIQUE），回查一次
        again = alist.find_storage(show["mount_path"])
        if again and str(again.get("driver")) == "Quark":
            sid = again["id"]
        else:
            raise
    conn = get_db()
    conn.execute("UPDATE shows SET storage_id=?, mode='transfer', dest_fid=? WHERE id=?",
                 (sid, dest, show["id"]))
    conn.commit()
    conn.close()
    return sid



def _ensure_storage(show):
    """确保 Alist 挂载存在。g-box 容器重启会清掉自定义挂载，这里按需重建。"""
    mp = show.get("mount_path") or ""
    st = alist.find_storage(mp)
    if st and st.get("status") == "work":
        sid = st.get("id")
        if str(show.get("storage_id")) != str(sid):
            conn = get_db()
            conn.execute("UPDATE shows SET storage_id=? WHERE id=?", (sid, show["id"]))
            conn.commit()
            conn.close()
        return sid
    mode = show.get("mode") or "share"
    dest = None
    if mode == "transfer":
        cookie = alist.credentials().get("quark_cookie") or ""
        dest = show.get("dest_fid") or (quark.find_folder(cookie, show["name"]) if cookie else None)
        if dest:
            addition = {"cookie": cookie, "root_folder_id": dest,
                        "order_by": "name", "order_direction": "asc"}
            try:
                sid = alist.create_storage(mp, "Quark", addition)
            except Exception:
                again = alist.find_storage(mp)
                if not again:
                    raise
                sid = again["id"]
            log(f"已重建挂载 {mp}（转存目录 {dest}）", "WARN", show.get("id"))
        else:
            sid = prepare(show)
    else:
        sid = prepare(show)
        log(f"已重建挂载 {mp}", "WARN", show.get("id"))
    conn = get_db()
    if dest:
        conn.execute("UPDATE shows SET storage_id=?, dest_fid=? WHERE id=?", (sid, dest, show["id"]))
    else:
        conn.execute("UPDATE shows SET storage_id=? WHERE id=?", (sid, show["id"]))
    conn.commit()
    conn.close()
    return sid


WASH_TARGET_SCORE = int(os.environ.get("WASH_TARGET_SCORE", "1200"))
AUTO_PLATFORMS = ("quark", "aliyun", "115")


def _strip_book(name):
    return (name or "").strip().strip("《》「」")


def _show_sources(show_id):
    conn = get_db()
    rows = [dict(r) for r in conn.execute(
        "SELECT * FROM show_sources WHERE show_id=? ORDER BY id", (show_id,)).fetchall()]
    conn.close()
    return rows


def _ensure_source_storage(src, force=False):
    """确保某个补充源的 Alist 挂载存在，返回 storage_id。force 时重建挂载。"""
    mp = src.get("mount_path") or ""
    st = alist.find_storage(mp)
    if st and not force and (st.get("status") == "work"
                             or str(src.get("storage_id")) == str(st.get("id"))):
        return st.get("id")
    if st:
        try:
            alist.delete_storage(st["id"])
        except Exception:
            pass
    creds = alist.credentials()
    if src.get("platform") == "quark":
        addition = {"cookie": creds["quark_cookie"], "share_id": src["share_id"],
                    "share_pwd": src.get("share_pwd") or "", "root_folder_id": "0",
                    "order_by": "name", "order_direction": "asc"}
        driver = "QuarkShare"
    else:
        raise RuntimeError(f"暂不支持补充源平台: {src.get('platform')}")
    sid = alist.create_storage(mp, driver, addition)
    ok = False
    for _ in range(10):
        time.sleep(2)
        try:
            alist.list_dir(mp, per_page=1)
            ok = True
            break
        except Exception:
            continue
    conn = get_db()
    conn.execute("UPDATE show_sources SET storage_id=? WHERE id=?", (sid, src["id"]))
    conn.commit()
    conn.close()
    if not ok:
        raise RuntimeError(f"挂载 {mp} 初始化后仍无法列出目录（分享失效或网盘限流）")
    return sid


def attach_source(show_id, platform, share_id, pwd, note=""):
    conn = get_db()
    row = conn.execute("SELECT * FROM show_sources WHERE show_id=? AND share_id=?",
                       (show_id, share_id)).fetchone()
    if row:
        conn.close()
        return dict(row)
    show = dict(conn.execute("SELECT * FROM shows WHERE id=?", (show_id,)).fetchone())
    conn.close()
    mp = f"/追剧/{naming.sanitize(show['name'])}/S_{share_id[:6]}"
    conn = get_db()
    cur = conn.execute("INSERT INTO show_sources (show_id, platform, share_id, share_pwd, mount_path, note, created_at) "
                       "VALUES (?,?,?,?,?,?,?)",
                       (show_id, platform, share_id, pwd or "", mp, note, now()))
    conn.commit()
    conn.close()
    return {"id": cur.lastrowid, "show_id": show_id, "platform": platform,
            "share_id": share_id, "share_pwd": pwd or "", "mount_path": mp, "note": note}


def _auto_replace_source(show, show_id, dead_row, tried):
    """补充源失效时，从网盘搜索结果里换一个可用的夸克分享接上。

    tried：本次同步已经试过的 share_id，避免反复试同一个。
    """
    name = show.get("name") or ""
    existing = {r["share_id"] for r in _show_sources(show_id)} | tried | {show.get("share_id")}
    try:
        data = pansou_search(_netdisk_search_kw(show))
    except Exception as exc:
        log(f"自动换源：搜索失败 {str(exc)[:80]}", "WARN", show_id)
        return None
    cands = []
    for it in ((data.get("results") or {}).get("quark") or []):
        _p, sid, pwd = parse_share_url(it.get("url") or "", it.get("password") or "")
        if not sid or sid in existing:
            continue
        cands.append((sid, pwd, (it.get("note") or "").strip()[:24]))
    for sid, pwd, note in cands[:6]:
        tried.add(sid)
        src = None
        try:
            _st, _ti, out = quark.share_walk(sid, pwd)
            if not any(d["path"].lower().endswith(e) for d in out for e in naming.VIDEO_EXT):
                continue
            src = attach_source(show_id, "quark", sid, pwd,
                                "自动换源" + (f"（{note}）" if note else ""))
            _ensure_source_storage(src)
        except Exception as exc:
            log(f"自动换源候选 {sid} 不可用: {str(exc)[:80]}", "WARN", show_id)
            try:
                mp = (src or {}).get("mount_path") or f"/追剧/{naming.sanitize(name)}/S_{sid[:6]}"
                st = alist.find_storage(mp)
                if st:
                    alist.delete_storage(st["id"])
            except Exception:
                pass
            conn = get_db()
            conn.execute("DELETE FROM show_sources WHERE show_id=? AND share_id=?", (show_id, sid))
            conn.commit()
            conn.close()
            continue
        # 新源接上了，回收失效的旧源
        try:
            old_st = alist.find_storage(dead_row.get("mount_path") or "")
            if old_st:
                alist.delete_storage(old_st["id"])
        except Exception:
            pass
        conn = get_db()
        conn.execute("DELETE FROM show_sources WHERE id=?", (dead_row["id"],))
        conn.commit()
        conn.close()
        log(f"补充源 {dead_row['share_id']} 失效，已自动更换为 {sid}"
            + (f"（{note}）" if note else ""), "OK", show_id)
        return src
    log(f"自动换源：没有找到可用的替代分享（本次已试 {len(tried)} 个）", "WARN", show_id)
    return None


def _season_coverage(name, share_id, pwd="", guide=None):
    """用 TMDB 指南评估一个分享覆盖哪些季。返回 (dist, total)。"""
    import collections as _c
    try:
        if guide is None:
            hit = metadata.search_series(name, kind="tv")
            guide = metadata.tv_guide(hit["id"]) if hit else {}
        _st, _ti, out = quark.share_walk(share_id, pwd)
        vids = [(d["path"], d["size"]) for d in out
                if any(d["path"].lower().endswith(e) for e in naming.VIDEO_EXT)]
        parsed = naming.parse_files(name, vids)
        if guide:
            parsed, _mk, _dt = naming.remap_with_guide(name, parsed, guide)
        return dict(_c.Counter(p[0] for p in parsed)), len(vids)
    except Exception:
        return None, 0


def discover_sources(show_id):
    """按 TMDB 季清单，从网盘搜索结果里把「当前源没覆盖到的季」作为补充源挂上。"""
    conn = get_db()
    show = dict(conn.execute("SELECT * FROM shows WHERE id=?", (show_id,)).fetchone())
    conn.close()
    name = show.get("name") or ""
    guide = _show_full_guide(show)
    if not guide:
        return {"ok": True, "attached": [], "reason": "TMDB 未收录"}
    seasons = _target_tmdb_seasons(show, guide)
    cur = _season_coverage(name, show.get("share_id") or "",
                           show.get("share_pwd") or "", guide)[0] or {}
    covered = set(k for k in seasons if cur.get(k, 0) >= 3)
    for r in _show_sources(show_id):
        d, _n = _season_coverage(name, r["share_id"], r.get("share_pwd") or "", guide)
        for k in seasons:
            if (d or {}).get(k, 0) >= 3:
                covered.add(k)
    missing = [k for k in seasons if k not in covered]
    if not missing:
        return {"ok": True, "attached": [], "covered": sorted(covered), "missing": []}
    data = pansou_search(name)
    attached = []
    existing = {r["share_id"] for r in _show_sources(show_id)}
    for it in (data.get("results") or {}).get("quark") or []:
        _p, sid, pwd = parse_share_url(it.get("url") or "", it.get("password") or "")
        if not sid or sid in existing or sid == show.get("share_id"):
            continue
        d, n = _season_coverage(name, sid, pwd, guide)
        add = [k for k in missing if (d or {}).get(k, 0) >= 3]
        if add:
            attach_source(show_id, "quark", sid, pwd, f"补季 {','.join('S%d'%k for k in add)}")
            attached.append({"share_id": sid, "seasons": add, "note": (it.get("note") or "")[:20]})
            for k in add:
                missing.remove(k)
        if not missing:
            break
    return {"ok": True, "attached": attached, "covered": sorted(covered), "missing": missing}


def _supplementary_items(show, show_id, have, old_urls=None, existing=None):
    """把 show_sources 里补充源合并进来，返回 (items, videos, new_count)。

    have: {(season,ep): (size, target_rel)} 已由主源覆盖的集。补充源单独用 TMDB 指南把
    「第4季」这类按日期定位的集归到正确季；同一集两源都有时，取文件更大者
    （更大则强制覆盖到主源同一文件名，否则跳过），体现「最新 + 文件最大」规则。
    """
    rows = _show_sources(show_id)
    if not rows:
        return None
    guide = _show_full_guide(show)
    out_items, out_videos, added = [], [], 0

    def _source_videos(src):
        """列出补充源里的视频；失败会抛出带原因的异常。"""
        _ensure_source_storage(src)
        files = alist.walk(src["mount_path"], deadline=45,
                           on_log=lambda m: log(m, "WARN", show_id))
        vids = [(rel, sz) for rel, sz in files
                if any(rel.lower().endswith(e) for e in naming.VIDEO_EXT)]
        if not vids:
            raise RuntimeError("挂载未返回任何视频文件")
        return vids

    tried = set()
    i = 0
    while i < len(rows):
        r = rows[i]
        i += 1
        try:
            try:
                vids = _source_videos(r)
            except Exception as exc:
                log(f"补充源 {r['share_id']} 读取失败: {exc}；自动重建挂载后重试", "WARN", show_id)
                try:
                    _ensure_source_storage(r, force=True)
                    vids = _source_videos(r)
                except Exception as exc2:
                    log(f"补充源 {r['share_id']} 仍不可用（{str(exc2)[:80]}），自动更换下一级源", "WARN", show_id)
                    newr = _auto_replace_source(show, show_id, r, tried)
                    if newr:
                        rows.append(newr)
                    else:
                        log(f"补充源 {r['share_id']} 已跳过（没有可用的替代源）", "ERROR", show_id)
                    continue
            parsed = naming.parse_files(show["name"], vids)
            if guide:
                parsed, _mk, _dt = naming.remap_with_guide(show["name"], parsed, guide)
            parsed = _filter_parsed_tmdb(parsed, show)
            for season, ep, title, rel, size in parsed:
                k = (season, ep)
                if k not in have:
                    _target = (existing or {}).get(k) or naming.tv_relpath(show["name"], season, ep, title)
                    have[k] = (size, _target)
                    out_items.append((have[k][1], make_url(r["mount_path"], rel)))
                    out_videos.append((rel, size))
                    added += 1
                elif size and size > (have[k][0] or 0) * 1.1:
                    _new_url = make_url(r["mount_path"], rel)
                    if old_urls and old_urls.get(k) == _new_url:
                        continue  # 磁盘上已经是这个更清晰的版本，不必再覆盖写一遍
                    have[k] = (size, have[k][1])
                    out_items.append((have[k][1], _new_url, True))
                    out_videos.append((rel, size))
        except Exception as exc:
            log(f"补充源 {r['share_id']} 不可用（{str(exc)[:100]}），本次跳过", "ERROR", show_id)
    return (out_items, out_videos, added) if out_items else None


def _probe_media_ok(mount_path: str, rel: str):
    """抽查新源里的文件是否真是可播视频：拒绝 PNG 头假 MP4、HTML 错误页、非 206 响应。"""
    url = ("http://127.0.0.1:5678/d/" + urllib.parse.quote(mount_path.strip("/"))
           + "/" + urllib.parse.quote(str(rel).strip("/")))
    req = urllib.request.Request(url, headers={"Range": "bytes=0-63"})
    try:
        with urllib.request.urlopen(req, timeout=25) as resp:
            if resp.status not in (200, 206):
                return False, f"HTTP {resp.status}"
            head = resp.read(64)
    except Exception as exc:
        return False, f"{type(exc).__name__}: {exc}"[:100]
    low = head[:64].lower()
    if (head.startswith(b"\x89PNG") or low.startswith(b"<!doctype") or low.startswith(b"<html")
            or head.startswith(b"{") or b'"code":' in head[:64] or b"failed" in low):
        return False, "文件头不是视频（图片/错误页）"
    if not head:
        return False, "空响应"
    return True, ""


def _switch_source(show, platform, share_id, pwd, show_id=None):
    """把这条追剧的分享源换成新的：先保留旧挂载 → 建新 → 验证 → 再回收旧内容。

    旧挂载先改名到 /追剧/_old_<id> 占位，新源验证失败会自动还原，
    避免洗版中途失败导致旧版本直接丢失。"""
    old_mode = show.get("mode") or "share"
    # 转存模式不依赖 QuarkShare 直挂：部分分享的子目录在 Alist 中列目录会超时，
    # 直接把新分享增量转存到原 dest_fid，保留现有个人网盘挂载与已转存内容。
    if old_mode == "transfer" and platform == "quark" and show.get("dest_fid"):
        cookie = (alist.credentials() or {}).get("quark_cookie") or ""
        if not cookie:
            raise RuntimeError("没有可用的夸克网盘 cookie，无法换源")
        quark.transfer_share(
            cookie, share_id, show["name"],
            on_log=lambda m: log(m, "INFO", show_id),
            dest_fid=show["dest_fid"], passcode=pwd or "")
        conn = get_db()
        conn.execute("UPDATE shows SET platform=?, share_id=?, share_pwd=? WHERE id=?",
                     (platform, share_id, pwd or "", show["id"]))
        conn.commit()
        conn.close()
        show["platform"], show["share_id"], show["share_pwd"] = platform, share_id, pwd or ""
        try:
            alist.refresh(show["mount_path"])
        except Exception as exc:
            log(f"换源后刷新挂载缓存失败（跳过）: {exc}", "WARN", show_id)
        log(f"自动订阅：已切换源 {platform} {share_id}（已转存到原有网盘目录）", "OK", show_id)
        return show
    old = alist.find_storage(show["mount_path"])
    old_tmp = None
    if old:
        old_tmp = f"{MOUNT_ROOT}/_old_{old['id']}"
        try:
            alist.update_storage_field(old["id"], mount_path=old_tmp)
        except Exception as exc:
            log(f"旧挂载暂存失败: {exc}", "WARN", show_id)
            old_tmp = None
    new_sid = None
    old_platform, old_share, old_pwd = show.get("platform"), show.get("share_id"), show.get("share_pwd") or ""
    try:
        conn = get_db()
        conn.execute("UPDATE shows SET platform=?, share_id=?, share_pwd=? WHERE id=?",
                     (platform, share_id, pwd or "", show["id"]))
        conn.commit()
        conn.close()
        show["platform"], show["share_id"], show["share_pwd"] = platform, share_id, pwd or ""
        if platform == "quark":
            ok, title, count, err = quark.probe_share(share_id, pwd or "")
            if not (ok and count):
                raise ShareEmpty(err or "分享里没有文件")
        new_sid = prepare(show)
        show["storage_id"] = new_sid
        files = alist.walk(show["mount_path"], deadline=120)
        exts = tuple(naming.VIDEO_EXT)
        videos = [f for f in files if str(f[0]).lower().endswith(exts)]
        if not videos:
            raise ShareEmpty("挂载后没有视频文件")
        ok, why = _probe_media_ok(show["mount_path"], videos[0][0])
        if not ok:
            ok2, why2 = _probe_media_ok(show["mount_path"], videos[min(5, len(videos) - 1)][0])
            if not ok2:
                raise ShareEmpty(f"该源文件不可播（{why or why2}），已跳过")
    except Exception:
        # 回滚：DB 记录、新挂载、旧挂载全部还原
        try:
            conn = get_db()
            conn.execute("UPDATE shows SET platform=?, share_id=?, share_pwd=? WHERE id=?",
                         (old_platform, old_share, old_pwd, show["id"]))
            conn.commit()
            conn.close()
        except sqlite3.Error:
            pass
        cur = alist.find_storage(show["mount_path"])
        if cur and cur.get("id") != (old or {}).get("id"):
            try:
                alist.delete_storage(cur["id"])
            except Exception:
                pass
        if old and old_tmp:
            try:
                alist.update_storage_field(old["id"], mount_path=show["mount_path"])
            except Exception as exc:
                log(f"旧挂载还原失败: {exc}", "ERROR", show_id)
        raise
    # 新源已验证，回收旧版本
    if old:
        old_dest = show.get("dest_fid")
        if old_mode == "transfer" and old_dest:
            if _dest_refs(old_dest, show.get("id")):
                log("洗版回收：旧转存目录仍被其他追剧项使用，跳过清理", "INFO", show_id)
            else:
                try:
                    n = _purge_transfer_dest(old_dest, old_tmp if old_tmp else None,
                                             show_id, "洗版转存目录")
                    log(f"洗版回收：旧转存目录已清除 {n} 项（网盘回收站）", "INFO", show_id)
                except Exception as exc:
                    log(f"洗版回收失败（跳过）: {exc}", "WARN", show_id)
        try:
            alist.delete_storage(old["id"])
        except Exception as exc:
            log(f"旧挂载删除失败: {exc}", "WARN", show_id)
    conn = get_db()
    conn.execute("UPDATE shows SET storage_id=?, mode='share', dest_fid=NULL, needs_rebuild=1 WHERE id=?",
                 (new_sid, show["id"]))
    conn.commit()
    conn.close()
    q_spec = show.get("spec") or ""
    log(f"自动订阅：已切换源 {platform} {share_id}（{len(videos)} 个视频，{q_spec or '规格待同步'}）", "OK", show_id)
    return show


def _guide_mode(show=None):
    """TMDB 集数对齐开关：显式 env/文件优先；已绑定 TMDB 的剧默认 auto。"""
    v = (os.environ.get("TMDB_GUIDE") or "").strip().lower()
    if not v:
        try:
            with open("/app/guide_mode") as f:
                v = (f.read() or "").strip().lower()
        except OSError:
            v = ""
    if v in ("off", "auto", "on"):
        return v
    return "auto" if show and show.get("tmdb_id") else "off"


def _netdisk_search_kw(show):
    """网盘搜索名称：优先 search_kw，未填写时回退 TMDB 名称，再回退展示名。"""
    return ((show.get("search_kw") or "").strip()
            or (show.get("tmdb_name") or "").strip()
            or (show.get("name") or "").strip())


def _parse_tmdb_season(raw):
    """解析手动选择的 TMDB 季号；空值表示不限定季，0 表示特别篇。"""
    if raw is None or raw == "":
        return None
    try:
        season = int(raw)
    except (TypeError, ValueError):
        raise ValueError("TMDB 季号必须是整数")
    if season < 0 or season > 99:
        raise ValueError("TMDB 季号需在 0-99 之间")
    return season


def _parse_tmdb_seasons(raw):
    """解析多选季列表（JSON 数组或 Python list）。空值表示不限定季。"""
    if raw is None or raw == "":
        return []
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except (TypeError, ValueError):
            raise ValueError("TMDB 季列表格式不正确")
    if not isinstance(raw, (list, tuple, set)):
        raise ValueError("TMDB 季列表格式不正确")
    out = set()
    for value in raw:
        if value is None or value == "":
            continue
        season = _parse_tmdb_season(value)
        if season is not None:
            out.add(season)
    return sorted(out)


def _parse_tmdb_episodes(raw):
    """解析按季选择的集数：{季号: [集号, ...]}。"""
    if raw is None or raw == "":
        return {}
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except (TypeError, ValueError):
            raise ValueError("TMDB 集数格式不正确")
    if not isinstance(raw, dict):
        raise ValueError("TMDB 集数格式不正确")
    out = {}
    for key, values in raw.items():
        if key is None or key == "":
            continue
        season = _parse_tmdb_season(key)
        if season is None:
            continue
        if not isinstance(values, (list, tuple, set)):
            raise ValueError("TMDB 集数格式不正确")
        eps = set()
        for value in values:
            if value is None or value == "":
                continue
            try:
                ep = int(value)
            except (TypeError, ValueError):
                raise ValueError("TMDB 集数必须是整数")
            if ep < 1 or ep > 9999:
                raise ValueError("TMDB 集数需在 1-9999 之间")
            eps.add(ep)
        if eps:
            out[season] = sorted(eps)
    return out


def _normalize_tmdb_selection(seasons, episodes):
    seasons = sorted(set(int(x) for x in (seasons or [])))
    full = set(seasons)
    episodes = {int(k): sorted(set(int(x) for x in v))
                for k, v in (episodes or {}).items()
                if int(k) not in full and v}
    legacy = seasons[0] if len(seasons) == 1 and not episodes else None
    return legacy, seasons, episodes


def _tmdb_selection(show):
    """读取订阅的选择：全项目 / 全季 / 指定集数。旧 tmdb_season 自动兼容。"""
    try:
        seasons = _parse_tmdb_seasons(show.get("tmdb_seasons"))
        episodes = _parse_tmdb_episodes(show.get("tmdb_episodes"))
    except ValueError:
        seasons, episodes = [], {}
    if not seasons and not episodes:
        try:
            legacy = _parse_tmdb_season(show.get("tmdb_season"))
        except ValueError:
            legacy = None
        if legacy is not None:
            seasons = [legacy]
    full = set(seasons)
    episodes = {k: v for k, v in episodes.items() if k not in full and v}
    return {"all": not seasons and not episodes,
            "seasons": sorted(seasons), "episodes": episodes}


def _tmdb_selection_columns(seasons, episodes):
    legacy, seasons, episodes = _normalize_tmdb_selection(seasons, episodes)
    return (legacy,
            json.dumps(seasons, ensure_ascii=False) if seasons else None,
            json.dumps(episodes, ensure_ascii=False) if episodes else None)


def _filter_parsed_tmdb(parsed, show):
    sel = _tmdb_selection(show)
    if sel["all"] or not parsed:
        return parsed
    full = set(sel["seasons"])
    episodes = sel["episodes"]
    out = []
    for item in parsed:
        try:
            season, ep = int(item[0]), int(item[1])
        except (TypeError, ValueError, IndexError):
            continue
        if season in full or ep in episodes.get(season, ()):
            out.append(item)
    return out


def _filter_guide_tmdb(guide, show):
    sel = _tmdb_selection(show)
    if sel["all"] or not guide:
        return guide
    full = set(sel["seasons"])
    episodes = sel["episodes"]
    out = {}
    for season in sorted(full | set(episodes)):
        if season not in guide:
            continue
        if season in full:
            out[season] = guide[season]
            continue
        allowed = set(episodes.get(season, ()))
        rows = [row for row in guide[season]
                if row and int(row[0]) in allowed]
        if rows:
            out[season] = rows
    return out


def _target_tmdb_seasons(show, guide):
    """当前选择涉及的季（特别篇 0 不参与缺季补源）。"""
    sel = _tmdb_selection(show)
    if sel["all"]:
        return sorted(k for k in (guide or {}) if k != 0)
    return sorted({s for s in sel["seasons"] if s != 0}
                  | {s for s in sel["episodes"] if s != 0})


def _show_full_guide(show):
    """读取当前订阅的完整 TMDB 指南（不做用户选择过滤）。"""
    if (show.get("kind") or "tv") == "movie":
        return {}
    tid = show.get("tmdb_id")
    if not tid:
        try:
            hit = metadata.search_series(
                (show.get("tmdb_name") or show.get("name") or "").strip(), kind="tv")
            tid = hit.get("id") if hit else None
        except Exception:
            tid = None
    if not tid:
        return {}
    try:
        guide = metadata.tv_guide(int(tid))
    except Exception:
        return {}
    return guide


def _show_guide(show):
    """读取当前订阅的 TMDB 指南，并按全剧 / 季 / 集数选择过滤。"""
    return _filter_guide_tmdb(_show_full_guide(show), show)


def resolve_auto(show, show_id=None):
    """自动订阅：使用独立网盘搜索名称搜索 PanSou，取最新可用源。"""
    custom_kw = (show.get("search_kw") or "").strip()
    tmdb_name = (show.get("tmdb_name") or "").strip() or (show.get("name") or "").strip()
    # TMDB 只负责元数据补全，不覆盖用户单独填写的网盘搜索名称。
    try:
        _hit = metadata.search_series(tmdb_name, kind="tv")
        if _hit and (_hit.get("name") or "").strip():
            _tn = _hit["name"].strip()
            if not show.get("tmdb_id") and _hit.get("id") and show_id:
                try:
                    conn = get_db()
                    conn.execute("UPDATE shows SET tmdb_id=?, tmdb_name=? WHERE id=?",
                                 (_hit.get("id"), _tn, show_id))
                    conn.commit()
                    conn.close()
                except Exception:
                    pass
            tmdb_name = _tn or tmdb_name
            log(f"自动订阅：TMDB 命中「{_tn}」", "INFO", show_id)
        if not _hit:
            log("自动订阅：TMDB 未收录，继续按网盘搜索名称搜索", "INFO", show_id)
    except Exception:
        pass
    kw = _strip_book(custom_kw or tmdb_name)
    data = {}
    log(f"自动订阅：搜索「{kw}」", "INFO", show_id)
    try:
        data = pansou_search(kw)
    except Exception:
        data = {}
    cands = []
    for platform, items in (data.get("results") or {}).items():
        for it in items or []:
            cands.append(((it.get("datetime") or ""), platform, it))
    cands.sort(key=lambda x: x[0], reverse=True)
    if not cands:
        raise ShareEmpty(f"自动订阅：没搜到「{kw}」的网盘资源")
    tried = 0
    for dt, platform, it in cands:
        if platform not in AUTO_PLATFORMS:
            continue
        if show.get("save_cloud") and platform != "quark":
            continue
        p, sid, pwd = parse_share_url(it.get("url") or "", it.get("password") or "")
        if not sid:
            continue
        tried += 1
        if tried > 8:
            break
        note = (it.get("note") or "")[:30]
        log(f"  候选[{tried}] {platform} {sid} {dt[:10]} {note}", "INFO", show_id)
        try:
            return _switch_source(show, p, sid, pwd, show_id)
        except Exception as exc:
            log(f"  跳过该源: {exc}", "WARN", show_id)
    raise ShareEmpty(f"自动订阅：搜到 {len(cands)} 条，但没有可用的源")


class ShareEmpty(RuntimeError):
    """分享里读不到任何文件（已失效/内容被删/链接不对）。"""


def _try_transfer(show, show_id):
    """尝试转存；失败时把底层原因带出来，而不是笼统的「分享里没有找到视频文件」。"""
    try:
        switch_to_transfer(show)
    except ShareEmpty:
        raise
    except Exception as exc:
        ok, title, count, err = quark.probe_share(show["share_id"], show.get("share_pwd") or "")
        if not ok:
            raise ShareEmpty(err) from exc
        if count == 0:
            raise ShareEmpty("分享里没有文件（夸克返回 0 项），可能已失效或内容被删") from exc
        raise RuntimeError(f"转存失败：{exc}") from exc


def _cand_info(show_name, platform, share_id, pwd):
    """探测候选源：{eps: 可解析集数, ts: 最新文件时间(ms)}；非夸克或不可用返回 None。"""
    if platform != "quark":
        return None
    try:
        stoken, title, videos = quark.share_walk(share_id, pwd)
    except Exception:
        return None
    if not videos:
        return None
    rows = [(v.get("path") or "", int(v.get("size") or 0)) for v in videos]
    try:
        parsed = naming.parse_files(show_name, rows) or []
        eps = len(parsed)
    except Exception:
        parsed, eps = [], 0
    ts = max(int(v.get("ts") or 0) for v in videos)
    sc, _sp, lab = quality.best_of([p for p, _s in rows])
    _sizes = sorted(int(it[4]) for it in parsed if len(it) > 4) or [s for _p, s in rows if s]
    med = _sizes[len(_sizes) // 2] if _sizes else 0
    return {"eps": eps, "ts": ts, "score": sc, "spec": lab, "med": med}


def _fmt_ts(ts):
    if not ts:
        return "未知"
    return datetime.fromtimestamp(ts / 1000, CN_TZ).strftime("%m-%d %H:%M")


def optimize_auto(show, show_id=None, force=False):
    """自动选优：按各候选源里“最新文件时间”排序，集数作为约束，明显更新才切换。"""
    kw = _strip_book(_netdisk_search_kw(show))
    try:
        data = pansou_search(kw)
    except Exception as exc:
        log(f"选优搜索失败: {exc}", "WARN", show_id)
        return False
    cands = []
    for platform, items in (data.get("results") or {}).items():
        for it in items or []:
            cands.append(((it.get("datetime") or ""), platform, it))
    cands.sort(key=lambda x: x[0], reverse=True)
    name = show.get("name") or ""
    found = []
    seen = set()
    for dt, platform, it in cands[:8]:
        if platform not in AUTO_PLATFORMS:
            continue
        p, sid, pwd = parse_share_url(it.get("url") or "", it.get("password") or "")
        if not sid or (p, sid) in seen:
            continue
        seen.add((p, sid))
        info = _cand_info(name, p, sid, pwd)
        if not info or info["eps"] <= 0:
            continue
        found.append({"platform": p, "share_id": sid, "pwd": pwd, **info})
        if len(found) >= 6:
            break
    conn = get_db()
    conn.execute("UPDATE shows SET last_opt=? WHERE id=?", (now(), show["id"]))
    conn.commit()
    conn.close()
    if not found:
        log("选优：没有可用的候选源", "WARN", show_id)
        return False
    def _eff(c):
        """标注画质 + 实测体积：标注 4K 但单集中位体积 <0.8G 的当作假高清扣分。"""
        sc = c.get("score") or 0
        med = c.get("med") or 0
        if (c.get("eps") or 0) >= 5 and med and med < 0.8 * 1024 ** 3:
            sc -= 200
        return sc
    # 时间优先：先比最新分享时间，再比画质/体积
    best = max(found, key=lambda c: (c["ts"], _eff(c), c.get("med") or 0))
    name = show.get("name") or ""
    cur = _cand_info(name, show.get("platform"), show.get("share_id") or "", "")
    cur_ts = (cur or {}).get("ts") or 0
    cur_score = (cur or {}).get("score") or int(show.get("score") or 0)
    cur_spec = (cur or {}).get("spec") or show.get("spec") or "未知"
    cur_eps = (cur or {}).get("eps") or int(show.get("ep_count") or 0)
    best_score = best.get("score") or 0
    cur_med = (cur or {}).get("med") or 0
    best_med = best.get("med") or 0
    same = (best["platform"] == show.get("platform") and best["share_id"] == show.get("share_id"))
    if same:
        log(f"选优：当前源最优/最新（{cur_spec}，{_fmt_ts(best['ts'])}）", "INFO", show_id)
        return False
    reason = ""
    if force:
        reason = "手动换源"
    else:
        cur_eff = _eff({"score": cur_score, "med": cur_med, "eps": cur_eps})
        best_eff = _eff(best)
        newer = best["ts"] > cur_ts + 600
        if newer:
            # 时间优先：更新的分享优先切换；体积只做提示，不再否决
            reason = "追新"
            if cur_med and best_med and best_med < cur_med * 0.6:
                log(f"选优：新源明显偏小（{best_med / 1024 ** 3:.1f}G/集 vs {cur_med / 1024 ** 3:.1f}G/集），按时间优先仍切换", "INFO", show_id)
        elif abs(best["ts"] - cur_ts) <= 600 and best_eff >= cur_eff + 120:
            if cur_score >= WASH_TARGET_SCORE:
                log(f"选优：当前已达洗版目标档位（{cur_spec} ≥ {WASH_TARGET_SCORE}），不再升级", "INFO", show_id)
                return False
            reason = "画质升级（同时间档）"
    if not reason:
        log(f"选优：候选 {best['share_id']}（{best.get('spec')}，最新 {_fmt_ts(best['ts'])}）"
            f" 不比当前（{cur_spec}，{_fmt_ts(cur_ts)}）更优，保持不动", "INFO", show_id)
        return False
    log(f"选优[{reason}]：{show.get('share_id')}（{cur_spec} / {cur_med / 1024 ** 3:.1f}G/集 / 最新 {_fmt_ts(cur_ts)}）"
        f" -> {best['share_id']}（{best.get('spec')} / {best_med / 1024 ** 3:.1f}G/集 / 最新 {_fmt_ts(best['ts'])}）", "OK", show_id)
    _switch_source(show, best["platform"], best["share_id"], best["pwd"], show_id)
    try:
        conn = get_db()
        conn.execute("UPDATE shows SET spec=?, score=? WHERE id=?",
                     (best.get("spec"), best_score, show["id"]))
        conn.commit()
        conn.close()
    except sqlite3.Error:
        pass
    return True


def optimize_loop():
    """每个自动订阅每小时选优一次。"""
    while True:
        try:
            conn = get_db()
            rows = [dict(r) for r in conn.execute(
                "SELECT * FROM shows WHERE auto=1 AND enabled=1").fetchall()]
            conn.close()
            for show in rows:
                last = show.get("last_opt") or ""
                if last and _hours_since(last) < 1:
                    continue
                if _state.get("running"):
                    continue
                try:
                    if optimize_auto(show, show["id"]):
                        submit_sync(show["id"])
                except Exception as exc:
                    log(f"选优异常: {exc}", "WARN", show["id"])
        except Exception:
            pass
        time.sleep(300)


def _hours_since(ts):
    try:
        t = datetime.strptime(ts[:19], "%Y-%m-%d %H:%M:%S")
        return (datetime.now() - t).total_seconds() / 3600.0
    except Exception:
        return 999


def _save_season_labels(show_id, pmap):
    """把「并行目录 → 季」的目录名记下来，Emby 的季名就用这个（而不是默认的 第 N 季）。"""
    conn = get_db()
    conn.execute("CREATE TABLE IF NOT EXISTS season_labels (show_id INTEGER, season INTEGER,"
                 " label TEXT, PRIMARY KEY (show_id, season))")
    conn.execute("DELETE FROM season_labels WHERE show_id=?", (show_id,))
    seen = {}
    for d, season in (pmap or {}).items():
        label = d.rsplit("/", 1)[-1].strip() if d else ""
        if label:
            seen[int(season)] = label
    for season, label in seen.items():
        conn.execute("INSERT OR REPLACE INTO season_labels (show_id, season, label) VALUES (?,?,?)",
                     (show_id, season, label))
    conn.commit()
    conn.close()


def _apply_season_labels(show_id, series_id, retries=4):
    conn = get_db()
    rows = conn.execute("SELECT season, label FROM season_labels WHERE show_id=?", (show_id,)).fetchall()
    conn.close()
    labels = {int(r["season"]): r["label"] for r in rows}
    if not labels or not series_id:
        return 0
    token, uid = enrich.login()
    em = metadata.EmbyMeta(token=token, uid=uid)
    n = 0
    for _ in range(retries):
        d = em.get_json(f"/emby/Shows/{series_id}/Seasons?Fields=Name,IndexNumber") or {}
        items = d.get("Items") or []
        hit = 0
        for s in items:
            idx = int(s.get("IndexNumber") or 0)
            want = labels.get(idx)
            if not want or s.get("Name") == want:
                continue
            cur = em.get_json(f"/emby/Users/{uid}/Items/{s['Id']}") or {}
            if not cur:
                continue
            cur["Id"] = s["Id"]
            cur["Name"] = want
            cur["SortName"] = want
            if em.update_item(s["Id"], cur):
                n += 1
                hit += 1
        if hit == 0 and all(s.get("Name") == labels.get(int(s.get("IndexNumber") or 0)) for s in items):
            break
        time.sleep(8)
    return n


def _labels_bg(show_id, series_id):
    try:
        time.sleep(12)
        _apply_season_labels(show_id, series_id)
    except Exception as exc:
        log(f"季名写入失败: {exc}", "WARN", show_id)


def _archive_bg(show_id, name, spec_label, spec_score, kind="tv"):
    """写 tvshow.nfo 与 .version.json，记录 TMDB 信息与当前画质规格。"""
    try:
        import html as _html
        tmdb_id = overview = year = genres = None
        if kind != "movie":
            hit = None
            try:
                hit = metadata.search_series(name)
            except Exception:
                hit = None
            if hit:
                tmdb_id = hit.get("id")
                overview = hit.get("overview")
                y = (hit.get("first_air_date") or "")[:4]
                year = int(y) if y.isdigit() else None
                genres = [g.get("name") for g in hit.get("genres") or [] if g.get("name")]
        show_dir = f"{LIB_ROOT}/{naming.sanitize(name)}"
        esc = lambda x: _html.escape(str(x or ""), quote=False)
        nfo = '<?xml version="1.0" encoding="utf-8" standalone="yes"?>\n<tvshow>\n'
        nfo += f'  <title>{esc(name)}</title>\n'
        if year:
            nfo += f'  <year>{year}</year>\n'
        if overview:
            nfo += f'  <plot>{esc(overview)}</plot>\n'
        if tmdb_id:
            nfo += f'  <uniqueid type="tmdb">{tmdb_id}</uniqueid>\n'
        if genres:
            nfo += f'  <genre>{esc("/".join(genres))}</genre>\n'
        nfo += '</tvshow>\n'
        ver = json.dumps({"name": name, "spec": spec_label, "score": spec_score,
                          "updated": now(), "tmdb": tmdb_id}, ensure_ascii=False)
        script = (f"mkdir -p {q(show_dir)} && "
                  f"printf '%s\\n' {q(nfo)} > {q(show_dir + '/tvshow.nfo')} && "
                  f"printf '%s\\n' {q(ver)} > {q(show_dir + '/.version.json')}")
        exec_script(script, timeout=60)
    except Exception as exc:
        log(f"归档信息写入失败: {exc}", "WARN", show_id)


def _ensure_emby_series(show, show_id=None, wait=40):
    """strm 写完后，若 Emby 里还没有这部剧：触发库扫描并等它出现，实现绑定后自动入库。"""
    name = show.get("name") or ""
    target = f"{LIB_PATH.rstrip('/')}/{naming.sanitize(name)}"
    try:
        emby.ensure_library("追剧", "tvshows")
    except Exception as exc:
        log(f"Emby 媒体库检查失败: {exc}", "WARN", show_id)
    try:
        emby.api("/Library/Media/Updated", "POST",
                 {"Updates": [{"Path": target, "UpdateType": "Created"}]})
    except Exception:
        pass
    try:
        emby.api("/Library/Refresh", "POST")
        log("已触发 Emby 媒体库扫描，等待收录新剧…", "INFO", show_id)
    except Exception as exc:
        log(f"触发 Emby 扫描失败: {exc}", "WARN", show_id)
    deadline = time.time() + max(5, int(wait))
    while time.time() < deadline:
        try:
            s = emby.find_series(name)
        except Exception:
            s = None
        if s:
            log(f"Emby 已收录「{name}」（{s.get('Id')}）", "OK", show_id)
            return s
        time.sleep(3)
    return None


def _sync_show_inner(show_id, manual=False, _renewed=False):
    conn = get_db()
    show = conn.execute("SELECT * FROM shows WHERE id=?", (show_id,)).fetchone()
    conn.close()
    if not show:
        return {"ok": False, "msg": "不存在"}
    show = dict(show)
    rebuild = bool(show.get("needs_rebuild"))
    with _db_lock:
        pass
    try:
        if show.get("auto") and not show.get("share_id"):
            resolve_auto(show, show_id)
            show = dict(show)
        if show.get("save_cloud"):
            if (show.get("platform") or "") != "quark":
                raise RuntimeError("已勾选转存到自己网盘，但目前仅支持夸克分享转存")
            if (show.get("mode") or "share") != "transfer" or not show.get("dest_fid"):
                switch_to_transfer(show)
                conn = get_db()
                row = conn.execute("SELECT * FROM shows WHERE id=?", (show_id,)).fetchone()
                conn.close()
                if row:
                    show = dict(row)
        show["storage_id"] = _ensure_storage(show)
        try:
            _probe_dead_sources(show, show_id)
        except Exception as exc:
            log(f"源健康检查失败: {str(exc)[:80]}", "WARN", show_id)
        # 转存模式：同步前先增量转存分享里新上传的剧集（否则分享更新后永远停在旧集数）
        if ((show.get("mode") or "").lower() == "transfer" and show.get("platform") == "quark"
                and show.get("share_id") and show.get("dest_fid")):
            try:
                _ck = (alist.credentials() or {}).get("quark_cookie")
                if _ck:
                    quark.transfer_share(_ck, show["share_id"], show["name"],
                                         dest_fid=show["dest_fid"],
                                         passcode=show.get("share_pwd") or "",
                                         on_log=lambda m: log(m, "INFO", show_id))
                    alist.refresh(show["mount_path"])
            except Exception as exc:
                log(f"增量转存失败（继续用已有文件）: {exc}", "WARN", show_id)
        log(f"开始扫描 {show['mount_path']}", "INFO", show_id)
        mode = show.get("mode") or "share"
        try:
            files = alist.walk(show["mount_path"], deadline=240 if mode == "share" else 420)
        except Exception as exc:
            if mode == "share" and show.get("platform") == "quark":
                log(f"分享直挂扫描失败（{exc}），改为转存到自己网盘", "WARN", show_id)
                _try_transfer(show, show_id)
                files = alist.walk(show["mount_path"])
            else:
                raise
        def _videos(rows):
            return [(rel, size) for rel, size in rows
                    if any(rel.lower().endswith(ext) for ext in naming.VIDEO_EXT)]

        videos = _videos(files)
        if not videos and mode == "share" and show.get("platform") == "quark":
            # 夸克分享直挂（QuarkShare 驱动）在部分分享上列目录会超时/返回空，
            # 此时自动改为转存到自己网盘再用 Quark 驱动挂载。
            log("直挂未读到视频文件，改为转存到自己网盘", "WARN", show_id)
            _try_transfer(show, show_id)
            files = alist.walk(show["mount_path"])
            videos = _videos(files)
        if not videos:
            raise ShareEmpty("分享里没有视频文件：夸克返回 0 个文件，可能已失效、内容被删或链接不是这个分享")
        kind = show.get("kind") or "tv"
        items = []
        _replaced = []
        _guide = {}
        _skip_cleanup = False
        if kind == "movie" or len(videos) == 1:
            videos.sort(key=lambda x: x[1], reverse=True)
            year = None
            try:
                year, _ov = metadata.movie_info(show["name"])
            except Exception:
                pass
            rel = naming.movie_relpath(show["name"], videos[0][0], year)
            items.append((rel, make_url(show["mount_path"], videos[0][0])))
            ep_count = 1
            kind = "movie"
        else:
            parsed = naming.parse_files(show["name"], videos)
            if not parsed:
                raise RuntimeError("无法识别集数")
            # 同一视频只保留一集：不同文件名（4k/点分日期等写法）指向同一 URL 时去重
            _seen_urls = set()
            _uniq = []
            for _it in parsed:
                _u = make_url(show["mount_path"], _it[3])
                if _u in _seen_urls:
                    continue
                _seen_urls.add(_u)
                _uniq.append(_it)
            if len(_uniq) != len(parsed):
                log(f"同源视频去重：{len(parsed)} -> {len(_uniq)}", "INFO", show_id)
            parsed = _uniq
            # 手动集数绑定：用户显式映射的文件直接采用，其余文件再走自动对齐
            _manual = {}
            try:
                _mc = get_db()
                for _r in _mc.execute("SELECT rel, season, episode FROM episode_map WHERE show_id=?",
                                      (show_id,)).fetchall():
                    _manual[_r[0]] = (int(_r[1]), int(_r[2]))
                _mc.close()
            except Exception:
                _manual = {}
            _mapped_items = []
            if _manual:
                _rest = []
                for _it in parsed:
                    if _it[3] in _manual:
                        _mapped_items.append((_manual[_it[3]][0], _manual[_it[3]][1],
                                              _it[2], _it[3], _it[4]))
                    else:
                        _rest.append(_it)
                parsed = _rest
            # TMDB 集数对齐（可选开关 TMDB_GUIDE=off|auto|on；off 时完全沿用原文件名解析）
            _gm = _guide_mode(show)
            if _gm in ("auto", "on") and kind == "tv":
                try:
                    _guide = _show_full_guide(show)
                    if _guide:
                        _new, _mk, _dated = naming.remap_with_guide(show["name"], parsed, _guide)
                        _ok = _gm == "on" or (_dated >= 5 and _mk >= max(5, int(_dated * 0.4)))
                        if _ok:
                            parsed = _new
                            _ss = ",".join("S%d" % s for s in sorted({p[0] for p in parsed}))
                            log(f"TMDB 集数对齐：命中 {_mk}/{_dated} 个带日期文件，采用（{_ss}）", "INFO", show_id)
                        else:
                            log(f"TMDB 集数对齐：仅命中 {_mk}/{_dated}，保持原文件名解析", "INFO", show_id)
                    else:
                        log("TMDB 集数对齐：暂无剧集指南，保持原文件名解析", "INFO", show_id)
                except Exception as _e:
                    log(f"TMDB 集数对齐失败（按原逻辑）: {_e}", "WARN", show_id)
            if _mapped_items:
                _best = {(p[0], p[1]): p for p in parsed}
                for p in _mapped_items:
                    _best[(p[0], p[1])] = p
                parsed = list(_best.values())
                log(f"手动集数绑定：{len(_mapped_items)} 个文件按手动映射写入", "INFO", show_id)
            _before_filter = len(parsed)
            parsed = _filter_parsed_tmdb(parsed, show)
            _sel = _tmdb_selection(show)
            if not _sel["all"] and len(parsed) != _before_filter:
                log(f"TMDB 选择过滤：保留 {len(parsed)}/{_before_filter} 集", "INFO", show_id)
            # 沿用磁盘上已有文件路径（tidy 改成 TMDB 标题后，避免下次同步又写回源文件名）；
            # 同时记下每个旧 strm 当前指向的 URL、以及本次网盘清单的大小，用于清晰度替换判断。
            existing = {}
            old_urls = {}
            try:
                if rebuild:
                    raise RuntimeError("source changed, rebuild paths")
                _root = f"{LIB_ROOT}/{naming.sanitize(show['name'])}"
                _code, _out, _err = exec_script(
                    "find " + q(_root) + " -path " + q(_root + "/.trash") +
                    " -prune -o -name '*.strm' -print0 2>/dev/null | "
                    "while IFS= read -r -d '' f; do printf '%s|%s\\n' \"$f\" \"$(head -n 1 \"$f\" 2>/dev/null)\"; done | head -5000",
                    timeout=120)
                for _line in (_out or "").splitlines():
                    if "|" not in _line:
                        continue
                    _p, _u = _line.split("|", 1)
                    _m = re.search(r"S(\d{2,3})E(\d{1,4})", _p, re.I)
                    if _m and _p.startswith(LIB_ROOT + "/"):
                        _key = (int(_m.group(1)), int(_m.group(2)))
                        existing.setdefault(_key, _p[len(LIB_ROOT) + 1:])
                        old_urls.setdefault(_key, _u.strip())
            except Exception:
                existing = {}
                old_urls = {}
            _url_size = {make_url(show["mount_path"], _rel): _sz for _rel, _sz in videos}
            _replaced = []
            _dead = []
            _target_map = {}
            for season, ep, title, rel, _size in parsed:
                _target = existing.get((season, ep)) or naming.tv_relpath(show["name"], season, ep, title)
                _target_map[(season, ep)] = _target
                _new_url = make_url(show["mount_path"], rel)
                _old_url = old_urls.get((season, ep))
                if _old_url and _old_url != _new_url:
                    _old_size = _url_size.get(_old_url)
                    if _clearer_version(rel, _size, _old_url, _old_size):
                        items.append((_target, _new_url, True))
                        _replaced.append((season, ep, title, _old_size, _size))
                        continue
                    if not _url_alive(_old_url):
                        # 旧链接已经打不开（分享内目录改名/失效），改用当前源
                        _dead.append((season, ep, title))
                        items.append((_target, _new_url, True))
                        continue
                    items.append((_target, _old_url))  # 旧版更清晰，保持原样
                    continue
                items.append((_target, _new_url))
            ep_count = len(parsed)
            if _dead:
                log(f"修复失效旧链接 {len(_dead)} 集：" + "；".join(
                    f"S{s:02d}E{e:02d} {t[:16]}" for s, e, t in _dead[:6]), "INFO", show_id)
            if _replaced:
                log(f"替换更清晰版本 {len(_replaced)} 集："
                    + "；".join(f"S{s:02d}E{e:02d} {t[:18]} "
                                f"{(o or 0) / 1024 ** 3:.1f}G→{n / 1024 ** 3:.1f}G"
                                for s, e, t, o, n in _replaced[:5]),
                    "INFO", show_id)
            _save_season_labels(show_id, naming._parallel_season_map(videos))
        if kind == "tv":
            _have = {(s, e): (sz, _target_map.get((s, e)) or naming.tv_relpath(show["name"], s, e, t))
                     for s, e, t, _r, sz in parsed}
            _base_items = list(items)
            _sup = _supplementary_items(show, show_id, _have, old_urls, existing)
            if _sup:
                items.extend(_sup[0])
                videos.extend(_sup[1])
                ep_count = len(parsed) + _sup[2]
                _forced = sum(1 for _it in _sup[0] if len(_it) > 2 and _it[2])
                log(f"多源合并：补充源覆盖 {_sup[2]} 集，替换更清晰 {_forced} 集（共 {ep_count} 集）",
                    "INFO", show_id)
            # 缺季保护：磁盘上整季存在、但当前各源都覆盖不到时，尝试自动补源；
            # 补不到就保留旧文件（本轮跳过 cleanup），避免主源换小导致内容被清空。
            _items_seasons = {}
            for _it in items:
                _mm = re.search(r"S(\d{2,3})E\d{1,4}", _it[0])
                if _mm:
                    _sn = int(_mm.group(1))
                    _items_seasons[_sn] = _items_seasons.get(_sn, 0) + 1
            _disk_seasons = {}
            for _k in existing:
                _disk_seasons[_k[0]] = _disk_seasons.get(_k[0], 0) + 1
            _target_seasons = set(_target_tmdb_seasons(show, _guide))
            _missing = sorted(s for s, n in _disk_seasons.items()
                              if n >= 3 and _items_seasons.get(s, 0) == 0
                              and (_sel["all"] or s in _target_seasons))
            if _missing:
                _skip_cleanup = True
                log(f"检测到缺季 {_missing}（磁盘有、当前源都没有），尝试自动补源", "WARN", show_id)
                _healed = _heal_missing_seasons(show, show_id, set(_missing), _guide,
                                                {s.get("share_id") for s in _show_sources(show_id)}
                                                | {show.get("share_id")})
                if _healed:
                    _sup = _supplementary_items(show, show_id, _have, old_urls, existing)
                    items = list(_base_items) + (_sup[0] if _sup else [])
                    videos = videos + (_sup[1] if _sup else [])
                    ep_count = len(parsed) + (_sup[2] if _sup else 0)
                    log(f"缺季补源后共 {ep_count} 集", "INFO", show_id)
                else:
                    log("缺季补源未命中：保留现有文件，本轮不清理", "WARN", show_id)
        written = write_strm(items, show_id, overwrite=rebuild)
        # 追更模式：日常同步只做增量（新增/换更清晰版），不清理旧 strm，
        # 避免补充源偶尔列目录不全时把已写入的集误删再重建。仅在重建时清理。
        if rebuild and not _skip_cleanup:
            cleanup_stale(show["name"], [it[0] for it in items], show_id)
        elif rebuild:
            log("重建时检测到缺季，跳过残留清理（文件已保留）", "WARN", show_id)
        try:
            alist.refresh_deep(show["mount_path"])
        except Exception as exc:
            log(f"刷新网盘缓存失败: {exc}", "WARN", show_id)
        emby_id = show.get("emby_id")
        series = None
        try:
            series = emby.find_series(show["name"])
        except Exception as exc:
            log(f"Emby 查询失败: {exc}", "WARN", show_id)
        if not series:
            log("Emby 中还没有这部剧，触发媒体库扫描自动收录…", "INFO", show_id)
            series = _ensure_emby_series(show, show_id)
        if series:
            emby_id = series["Id"]
            try:
                emby.refresh_series(emby_id)
            except Exception as exc:
                log(f"Emby 刷新失败: {exc}", "WARN", show_id)
            try:
                _fix_placeholder_episode_names(show_id, emby_id, items)
            except Exception as exc:
                log(f"集名称补全失败: {exc}", "WARN", show_id)
            _submit_job("enrich_after", {"emby_id": emby_id, "name": show["name"],
                                         "tmdb_id": show.get("tmdb_id"),
                                         "tmdb_season": show.get("tmdb_season"),
                                         "tmdb_seasons": show.get("tmdb_seasons"),
                                         "tmdb_episodes": show.get("tmdb_episodes")},
                        dedup_key="enrich_after:%s" % emby_id,
                        paths=[os.path.join(LIB_ROOT, naming.sanitize(show["name"]))])
            _submit_job("labels", {"show_id": show_id, "emby_id": emby_id},
                        dedup_key="labels:%s:%s" % (show_id, emby_id))
        spec_score, _spec_obj, spec_label = quality.best_of([rel for rel, _s in videos])
        _repl_txt = f"，替换更清晰版本 {len(_replaced)} 集" if _replaced else ""
        _max_gb = max([_sz for _, _sz in videos], default=0) / 1024 ** 3
        msg = f"共 {ep_count} 集，本次新写入 {written}{_repl_txt}（{spec_label}，最大 {_max_gb:.1f}GB）"
        conn = get_db()
        conn.execute("UPDATE shows SET last_sync=?, last_msg=?, ep_count=?, emby_id=?, kind=?, "
                     "spec=?, score=?, files=?, needs_rebuild=0 WHERE id=?",
                     (now(), msg, ep_count, emby_id, kind, spec_label, spec_score,
                      json.dumps([i[0] for i in items], ensure_ascii=False)[:200000], show_id))
        conn.commit()
        conn.close()
        log(f"{show['name']}: {msg}", "OK", show_id)
        _submit_job("archive", {"show_id": show_id, "name": show["name"],
                                "spec_label": spec_label, "spec_score": spec_score,
                                "kind": kind},
                    dedup_key="archive:%d" % show_id,
                    paths=[os.path.join(LIB_ROOT, naming.sanitize(show["name"]))])
        if show.get("tidy"):
            # 同步后总是整理：即使本轮 0 新增，也能把历史遗留的不规范命名统一
            if not _submit_job("tidy", {"show_id": show_id},
                               dedup_key="tidy:%d" % show_id,
                               paths=[os.path.join(LIB_ROOT, naming.sanitize(show["name"]))]):
                threading.Thread(target=_tidy_bg, args=(show_id,), daemon=True).start()
        return {"ok": True, "msg": msg, "count": ep_count, "written": written}
    except Exception as exc:
        log(f"{show['name']} 同步失败: {exc}", "ERROR", show_id)
        log(traceback.format_exc(), "ERROR", show_id)
        auto_fail = isinstance(exc, ShareEmpty) and str(exc).startswith("自动订阅")
        if show.get("auto") and not _renewed and not auto_fail:
            try:
                log(f"同步失败，自动订阅尝试换源：{exc}", "WARN", show_id)
                resolve_auto(dict(show), show_id)
                return _sync_show_inner(show_id, manual, _renewed=True)
            except Exception as exc2:
                log(f"换源仍失败：{exc2}", "ERROR", show_id)
        disabled = isinstance(exc, ShareEmpty) or str(exc).startswith("分享")
        conn = get_db()
        if disabled:
            conn.execute("UPDATE shows SET last_sync=?, last_msg=?, enabled=0 WHERE id=?",
                         (now(), f"失败: {exc}（已暂停，修正链接后手动启用）"[:500], show_id))
        else:
            conn.execute("UPDATE shows SET last_sync=?, last_msg=? WHERE id=?",
                         (now(), f"失败: {exc}"[:500], show_id))
        conn.commit()
        conn.close()
        if disabled:
            log("该分享无法读取，已暂停这条追剧（修正链接后重新启用即可）", "WARN", show_id)
        return {"ok": False, "msg": str(exc)}


_sync_active = set()
_sync_active_lock = threading.Lock()


def _show_paths(show_id):
    """该剧需要占用的互斥路径：媒体库目标目录 + Alist 挂载目录。"""
    conn = None
    try:
        conn = get_db()
        row = conn.execute("SELECT name, mount_path FROM shows WHERE id=?", (show_id,)).fetchone()
        if not row:
            return []
        ps = []
        if row["name"]:
            ps.append(os.path.join(LIB_ROOT, naming.sanitize(row["name"])))
        if row["mount_path"]:
            ps.append(row["mount_path"])
        return ps
    except Exception:
        return []
    finally:
        if conn is not None:
            conn.close()


def _task_center_state():
    tm = task_manager.get()
    if tm is not None:
        return {"enabled": True, "running": bool(getattr(tm, "_started", False)
                                                and not getattr(tm, "_stopped", False)),
                "error": ""}
    if _state.get("task_center_error"):
        return {"enabled": False, "running": False, "error": _state["task_center_error"]}
    return {"enabled": False, "running": False,
            "error": "" if not _state.get("bootstrap_done") else "任务中心未初始化"}


def _submit_job(kind, payload, dedup_key="", paths=None, message=""):
    tm = task_manager.get()
    if tm is None:
        # 正式启动（bootstrap 已执行）后任务中心不可用：明确拒绝，不再静默降级为无队列线程
        if _state.get("bootstrap_done"):
            return {"id": None, "dedup": False, "status": "unavailable", "rejected": True,
                    "msg": "任务中心不可用: %s" % (_state.get("task_center_error") or "未初始化")}
        return None
    return tm.submit(kind, payload=payload, dedup_key=dedup_key, paths=paths, message=message)


def submit_sync(show_id, manual=False):
    """把一部剧的同步提交到统一任务中心；同一 show_id 自动去重。"""
    show_id = int(show_id)
    got = _submit_job("sync_show", {"show_id": show_id, "manual": bool(manual)},
                      dedup_key="show:%d" % show_id, paths=_show_paths(show_id),
                      message="同步 #%d" % show_id)
    if got is None:  # 测试/独立脚本（bootstrap 未执行）：保持旧行为
        threading.Thread(target=sync_show, args=(show_id, manual), daemon=True).start()
        return {"id": None, "dedup": False, "status": "queued"}
    if got.get("rejected"):
        return got
    return got


def sync_show(show_id, manual=False):
    """单部剧同步入口：同一 show_id 互斥，不同剧可并发（路径冲突由任务中心拦截）。"""
    key = str(show_id)
    with _sync_active_lock:
        if key in _sync_active:
            return {"ok": False, "msg": "已有同步在跑"}
        _sync_active.add(key)
    try:
        _state["running"] = True
        _state["current"] = str(show_id)
        conn = get_db()
        conn.execute("UPDATE shows SET last_sync=? WHERE id=?", (now(), show_id))
        conn.commit()
        conn.close()
        return _sync_show_inner(show_id, manual)
    finally:
        with _sync_active_lock:
            _sync_active.discard(key)
            _state["running"] = bool(_sync_active)
            if not _sync_active:
                _state["current"] = ""


def run_all():
    """批量同步：只入队，不阻塞；由任务中心按并发度与路径锁调度。"""
    conn = get_db()
    rows = conn.execute("SELECT id, name, mount_path FROM shows WHERE enabled=1 ORDER BY id").fetchall()
    conn.close()
    queued, deduped, rejected = 0, 0, 0
    for row in rows:
        paths = []
        if row["name"]:
            paths.append(os.path.join(LIB_ROOT, naming.sanitize(row["name"])))
        if row["mount_path"]:
            paths.append(row["mount_path"])
        got = _submit_job("sync_show", {"show_id": row["id"], "manual": False},
                          dedup_key="show:%d" % row["id"], paths=paths,
                          message="批量同步 #%d" % row["id"])
        if got is None:
            sync_show(row["id"])
            queued += 1
        elif got.get("rejected"):
            rejected += 1
        elif got.get("dedup"):
            deduped += 1
        else:
            queued += 1
    _state["last"] = now()
    out = {"ok": rejected == 0, "count": len(rows), "queued": queued, "deduped": deduped}
    if rejected:
        out["rejected"] = rejected
        out["msg"] = "任务中心不可用，%d 个任务未能入队" % rejected
    return out


def scheduler_loop():
    """定时调度器：只负责把到点的任务提交到任务中心，不再自己创建线程。"""
    while True:
        time.sleep(30)
        try:
            conn = get_db()
            rows = conn.execute("SELECT id,last_sync,interval_min FROM shows WHERE enabled=1").fetchall()
            conn.close()
            if not rows:
                continue
            now_dt = datetime.now(CN_TZ).replace(tzinfo=None)
            due = []
            for r in rows:
                iv = int(r["interval_min"] or 10)
                if not r["last_sync"]:
                    due.append(r["id"])
                    continue
                try:
                    last = datetime.strptime(r["last_sync"], "%Y-%m-%d %H:%M:%S")
                except ValueError:
                    last = None
                if last is None or (now_dt - last) >= timedelta(minutes=iv):
                    due.append(r["id"])
            for sid in due:
                got = _submit_job("sync_show", {"show_id": sid, "manual": False},
                                  dedup_key="show:%d" % sid, paths=_show_paths(sid),
                                  message="定时同步 #%d" % sid)
                if got is None and not _state["running"]:
                    submit_sync(sid)
                    break
        except Exception:
            time.sleep(30)


# ---------------------------------------------------------------- 路由
@app.route("/")
def index():
    # 现有 classic 主题模板原样保留，只按配置决定渲染哪一套
    return render_template(THEMES[_theme()], theme=_theme(),
                           theme_labels=THEME_LABELS, themes=THEMES)


@app.route("/api/shows", methods=["GET"])
def api_shows():
    conn = get_db()
    rows = [dict(r) for r in conn.execute("SELECT * FROM shows ORDER BY id DESC").fetchall()]
    conn.close()
    for r in rows:
        r.pop("files", None)
        r["share_url"] = share_url(r.get("platform"), r.get("share_id"), r.get("share_pwd"))
        r["tmdb_selection"] = _tmdb_selection(r)
    return jsonify({"shows": rows, "state": _state})


@app.route("/api/shows", methods=["POST"])
def api_add():
    data = request.get_json(silent=True) or {}
    # TMDB 名称必填；网盘搜索名称可选，留空时回退到最终的 TMDB 名称。
    tmdb_name = (data.get("tmdb_name") or data.get("name") or "").strip()
    name = tmdb_name
    search_kw_raw = (data.get("search_kw") or "").strip()
    try:
        tmdb_id = int(data.get("tmdb_id") or 0) or None
    except (TypeError, ValueError):
        tmdb_id = None
    if tmdb_name and not tmdb_id:
        try:
            hit = metadata.search_series(tmdb_name, kind="movie" if data.get("kind") == "movie" else "tv")
            if hit and hit.get("id"):
                tmdb_id = int(hit["id"])
                tmdb_name = (hit.get("name") or hit.get("title") or tmdb_name).strip()
                name = tmdb_name
        except Exception:
            pass
    search_kw = search_kw_raw or name
    url = (data.get("url") or "").strip()
    pwd = (data.get("pwd") or "").strip()
    kind = data.get("kind") or "tv"
    try:
        if kind == "movie":
            tmdb_season, tmdb_seasons, tmdb_episodes = None, [], {}
        elif "tmdb_seasons" in data or "tmdb_episodes" in data:
            tmdb_season, tmdb_seasons, tmdb_episodes = _normalize_tmdb_selection(
                _parse_tmdb_seasons(data.get("tmdb_seasons")),
                _parse_tmdb_episodes(data.get("tmdb_episodes")))
        else:
            tmdb_season = _parse_tmdb_season(data.get("tmdb_season"))
            tmdb_seasons, tmdb_episodes = (
                [tmdb_season] if tmdb_season is not None else []), {}
    except ValueError as exc:
        return jsonify({"ok": False, "msg": str(exc)}), 400
    tmdb_season_col, tmdb_seasons_col, tmdb_episodes_col = _tmdb_selection_columns(
        tmdb_seasons, tmdb_episodes)
    try:
        interval = max(1, min(1440, int(data.get("interval_min") or 10)))
    except (TypeError, ValueError):
        interval = 10
    auto = bool(data.get("auto"))
    save_cloud = bool(data.get("save_cloud"))
    if not name:
        return jsonify({"ok": False, "msg": "TMDB 名称不能为空"}), 400
    if not _tmdb_selection({"tmdb_season": tmdb_season_col,
                            "tmdb_seasons": tmdb_seasons_col,
                            "tmdb_episodes": tmdb_episodes_col})["all"] and not tmdb_id:
        return jsonify({"ok": False, "msg": "请先匹配 TMDB 剧集，再选择季或集数"}), 400
    if not auto and not url:
        return jsonify({"ok": False, "msg": "TMDB 名称和分享链接都要填"}), 400
    if save_cloud:
        conn = get_db()
        dup = conn.execute(
            "SELECT name FROM shows WHERE save_cloud=1 AND name=? LIMIT 1", (name,)).fetchone()
        conn.close()
        if dup:
            return jsonify({"ok": False, "msg": "已经有一条同名追剧在转存网盘，不会重复转存占空间"}), 400
    if auto:
        if save_cloud and not (alist.credentials() or {}).get("quark_cookie"):
            return jsonify({"ok": False, "msg": "没有配置夸克网盘 Cookie，无法转存到自己网盘"}), 400
        conn = get_db()
        cur = conn.execute(
            "INSERT INTO shows (name, platform, share_id, share_pwd, mount_path, kind, "
            "enabled, interval_min, created_at, auto, search_kw, tidy, save_cloud, tmdb_id, tmdb_name, "
            "tmdb_season, tmdb_seasons, tmdb_episodes) "
            "VALUES (?,?,?,?,?,?,1,?,?,1,?,1,?,?,?,?,?,?)",
            (name, "", "", "", f"{SHARE_ROOT}/{naming.sanitize(name)}", kind, interval,
             now(), search_kw or name, 1 if save_cloud else 0, tmdb_id, tmdb_name or None,
             tmdb_season_col, tmdb_seasons_col, tmdb_episodes_col))
        sid = cur.lastrowid
        conn.commit()
        conn.close()
        log(f"新增自动订阅「{name}」（按名称搜索网盘资源{'，转存到自己网盘' if save_cloud else ''}）", "INFO", sid)
        submit_sync(sid)
        return jsonify({"ok": True, "id": sid})
    platform, share_id, pwd2 = parse_share_url(url, pwd)
    if not share_id:
        return jsonify({"ok": False, "msg": "无法识别分享链接"}), 400
    if save_cloud and platform != "quark":
        return jsonify({"ok": False, "msg": "目前仅支持夸克分享转存到自己网盘"}), 400
    if save_cloud and not (alist.credentials() or {}).get("quark_cookie"):
        return jsonify({"ok": False, "msg": "没有配置夸克网盘 Cookie，无法转存到自己网盘"}), 400
    if save_cloud:
        conn = get_db()
        dup = conn.execute(
            "SELECT name FROM shows WHERE platform=? AND share_id=? AND share_id!='' "
            "AND (mode='transfer' OR save_cloud=1) LIMIT 1",
            (platform, share_id)).fetchone()
        conn.close()
        if dup:
            return jsonify({"ok": False, "msg": "这个分享已经转存或正在转存（追剧「%s」），不会重复转存" % dup["name"]}), 400
    if platform == "quark":
        ok, title, count, err = quark.probe_share(share_id, pwd or pwd2)
        if not ok:
            return jsonify({"ok": False, "msg": err}), 400
        if count == 0:
            return jsonify({"ok": False, "msg": "这个分享里没有文件（可能已失效、内容被删或链接不对），请确认后重试"}), 400
    mount_path = f"{SHARE_ROOT}/{naming.sanitize(name)}"
    conn = get_db()
    cur = conn.execute(
        "INSERT INTO shows (name, platform, share_id, share_pwd, mount_path, kind, "
        "enabled, interval_min, created_at, tidy, save_cloud, search_kw, tmdb_id, tmdb_name, "
        "tmdb_season, tmdb_seasons, tmdb_episodes) VALUES (?,?,?,?,?,?,1,?,?,1,?,?,?,?,?,?,?)",
        (name, platform, share_id, pwd or pwd2, mount_path, kind, interval, now(),
         1 if save_cloud else 0, search_kw or None, tmdb_id, tmdb_name or None,
         tmdb_season_col, tmdb_seasons_col, tmdb_episodes_col))
    sid = cur.lastrowid
    conn.commit()
    conn.close()
    log(f"新增追剧「{name}」({platform}) {url}{' [转存网盘]' if save_cloud else ''}", "INFO", sid)
    submit_sync(sid)
    return jsonify({"ok": True, "id": sid})


@app.route("/api/tmdb/candidates")
def api_tmdb_candidates():
    """按用户输入返回 TMDB 候选；只推荐，不在未确认前写入订阅。"""
    kw = (request.args.get("kw") or "").strip()
    kind = "movie" if (request.args.get("kind") or "tv") == "movie" else "tv"
    if not kw:
        return jsonify({"ok": False, "msg": "请输入剧名后再匹配"}), 400
    if not metadata.tmdb_configured():
        return jsonify({"ok": False, "msg": "尚未配置 TMDB API Key，请先到设置 → TMDB 元数据填写"}), 503
    try:
        items = metadata.search_tv_list(kw, kind, 8)
    except Exception as exc:
        return jsonify({"ok": False, "msg": f"TMDB 搜索失败：{exc}"}), 502
    norm = metadata._norm(kw)
    for item in items:
        titles = [metadata._norm(item.get("name") or ""), metadata._norm(item.get("original") or "")]
        item["match"] = "exact" if norm in titles else ("close" if norm and any(norm in title or title in norm for title in titles if title) else "candidate")
    return jsonify({"ok": True, "items": items, "recommended": next((x for x in items if x["match"] == "exact"), items[0] if items else None)})


@app.route("/api/tmdb/series/<int:tid>")
def api_tmdb_series(tid):
    """返回 TMDB 剧集详情和可选择的季，供匹配弹层展开选择。"""
    if not metadata.tmdb_configured():
        return jsonify({"ok": False, "msg": "尚未配置 TMDB API Key，请先到设置 → TMDB 元数据填写"}), 503
    try:
        item = metadata.series_detail(tid)
    except Exception as exc:
        return jsonify({"ok": False, "msg": f"TMDB 详情获取失败：{exc}"}), 502
    if not item:
        return jsonify({"ok": False, "msg": "TMDB 中未找到该剧集"}), 404
    return jsonify({"ok": True, "item": item})


@app.route("/api/tmdb/series/<int:tid>/season/<int:season>")
def api_tmdb_season(tid, season):
    """返回某一季的分集清单，供前端展开勾选具体集数。"""
    if not metadata.tmdb_configured():
        return jsonify({"ok": False, "msg": "尚未配置 TMDB API Key，请先到设置 → TMDB 元数据填写"}), 503
    if season < 0 or season > 99:
        return jsonify({"ok": False, "msg": "季号不合法"}), 400
    try:
        data = metadata.season_full(tid, season)
    except Exception as exc:
        return jsonify({"ok": False, "msg": f"TMDB 分集获取失败：{exc}"}), 502
    if not data:
        return jsonify({"ok": False, "msg": "TMDB 中未找到该季"}), 404
    episodes = []
    for item in data.get("episodes") or []:
        try:
            num = int(item.get("episode_number") or 0)
        except (TypeError, ValueError):
            continue
        if num < 1:
            continue
        episodes.append({
            "episode_number": num,
            "name": item.get("name") or "",
            "air_date": item.get("air_date") or "",
            "overview": item.get("overview") or "",
        })
    episodes.sort(key=lambda x: x["episode_number"])
    return jsonify({"ok": True, "season": season,
                    "name": data.get("name") or "",
                    "episodes": episodes})


@app.route("/api/shows/<int:sid>/interval", methods=["POST"])
def api_interval(sid):
    data = request.get_json(silent=True) or {}
    try:
        interval = max(1, min(1440, int(data.get("interval_min") or 10)))
    except (TypeError, ValueError):
        return jsonify({"ok": False, "msg": "间隔需为整数分钟"}), 400
    conn = get_db()
    cur = conn.execute("UPDATE shows SET interval_min=? WHERE id=?", (interval, sid))
    conn.commit()
    conn.close()
    if cur.rowcount == 0:
        return jsonify({"ok": False, "msg": "没有这部剧"}), 404
    log(f"同步间隔改为 {interval} 分钟", "INFO", sid)
    return jsonify({"ok": True, "interval_min": interval})


@app.route("/api/shows/<int:sid>/sync", methods=["POST"])
def api_sync_one(sid):
    got = submit_sync(sid)
    if got.get("rejected"):
        return jsonify({"ok": False, "msg": got.get("msg") or "任务中心不可用"}), 503
    return jsonify({"ok": True, "job": got})


@app.route("/api/shows/<int:sid>/bind/candidates")
def api_bind_candidates(sid):
    """手动绑定：返回可选的 TMDB 剧集列表或网盘资源列表（type=tmdb|resource）。"""
    typ = (request.args.get("type") or "tmdb").lower()
    conn = get_db()
    show = conn.execute("SELECT * FROM shows WHERE id=?", (sid,)).fetchone()
    conn.close()
    if not show:
        return jsonify({"ok": False, "msg": "没有这部剧"}), 404
    show = dict(show)
    kw = (request.args.get("kw") or "").strip()
    if typ == "tmdb":
        kw = kw or (show.get("tmdb_name") or show.get("name") or "")
        kind = "movie" if (show.get("kind") or "tv") == "movie" else "tv"
        try:
            items = metadata.search_tv_list(kw, kind, 10)
        except Exception as exc:
            return jsonify({"ok": False, "msg": f"TMDB 搜索失败：{exc}"}), 502
        return jsonify({"ok": True, "items": items})
    kw = kw or _netdisk_search_kw(show)
    types = request.args.get("types") or "quark,aliyun,115"
    try:
        data = pansou_search(kw, types)
    except Exception as exc:
        return jsonify({"ok": False, "msg": f"网盘搜索失败：{exc}"}), 502
    items = []
    for platform, arr in (data.get("results") or {}).items():
        for it in arr or []:
            p, share_id, pwd = parse_share_url(it.get("url") or "", it.get("password") or "")
            if not share_id:
                continue
            items.append({"platform": p, "share_id": share_id, "password": pwd,
                          "url": it.get("url") or "", "note": it.get("note") or "",
                          "datetime": it.get("datetime") or "",
                          "source": it.get("source") or ""})
    items.sort(key=lambda x: x.get("datetime") or "", reverse=True)
    return jsonify({"ok": True, "items": items[:50], "sources": data.get("sources") or []})


@app.route("/api/shows/<int:sid>/bind", methods=["POST"])
def api_bind(sid):
    """手动绑定：保存 TMDB 剧集 + 选中的网盘资源，换源后重新同步并自动收录进 Emby。"""
    data = request.get_json(silent=True) or {}
    url = (data.get("url") or "").strip()
    pwd = (data.get("password") or "").strip()
    tmdb = data.get("tmdb") or {}
    platform, share_id, pwd2 = parse_share_url(url, pwd)
    if not share_id:
        return jsonify({"ok": False, "msg": "无法识别这个网盘链接"}), 400
    conn = get_db()
    show = conn.execute("SELECT * FROM shows WHERE id=?", (sid,)).fetchone()
    if not show:
        conn.close()
        return jsonify({"ok": False, "msg": "没有这部剧"}), 404
    show = dict(show)
    old_storage = show.get("storage_id")
    old_mode = show.get("mode") or "share"
    old_fid = show.get("dest_fid")
    tid = int(tmdb.get("id") or 0) or None
    try:
        if (show.get("kind") or "tv") == "movie":
            tmdb_season, tmdb_seasons, tmdb_episodes = None, [], {}
        elif "tmdb_seasons" in tmdb or "tmdb_episodes" in tmdb:
            tmdb_season, tmdb_seasons, tmdb_episodes = _normalize_tmdb_selection(
                _parse_tmdb_seasons(tmdb.get("tmdb_seasons")),
                _parse_tmdb_episodes(tmdb.get("tmdb_episodes")))
        elif "tmdb_seasons" in data or "tmdb_episodes" in data:
            tmdb_season, tmdb_seasons, tmdb_episodes = _normalize_tmdb_selection(
                _parse_tmdb_seasons(data.get("tmdb_seasons")),
                _parse_tmdb_episodes(data.get("tmdb_episodes")))
        else:
            season_val = tmdb.get("season_number")
            if season_val is None:
                season_val = tmdb.get("tmdb_season")
            if season_val is None:
                season_val = data.get("tmdb_season")
            tmdb_season = _parse_tmdb_season(season_val)
            tmdb_seasons = [tmdb_season] if tmdb_season is not None else []
            tmdb_episodes = {}
    except ValueError as exc:
        return jsonify({"ok": False, "msg": str(exc)}), 400
    tmdb_season_col, tmdb_seasons_col, tmdb_episodes_col = _tmdb_selection_columns(
        tmdb_seasons, tmdb_episodes)
    if not _tmdb_selection({"tmdb_season": tmdb_season_col,
                            "tmdb_seasons": tmdb_seasons_col,
                            "tmdb_episodes": tmdb_episodes_col})["all"] and not tid:
        return jsonify({"ok": False, "msg": "请先匹配 TMDB 剧集，再选择季或集数"}), 400
    defer = bool(data.get("defer"))
    conn.execute("DELETE FROM episode_map WHERE show_id=?", (sid,))
    conn.execute(
        "UPDATE shows SET platform=?, share_id=?, share_pwd=?, enabled=1, "
        "needs_rebuild=1, mode='share', storage_id=NULL, dest_fid=NULL, "
        "tmdb_id=?, tmdb_name=?, tmdb_season=?, tmdb_seasons=?, tmdb_episodes=? WHERE id=?",
        (platform, share_id, pwd or pwd2, tid,
         (tmdb.get("name") or "").strip() or None, tmdb_season_col,
         tmdb_seasons_col, tmdb_episodes_col, sid))
    conn.commit()
    conn.close()
    if old_mode == "transfer" and old_fid:
        if _dest_refs(old_fid, sid):
            log("手动绑定：旧转存目录仍被其他追剧项使用，跳过清理", "INFO", sid)
        else:
            try:
                old_path = show.get("mount_path") or ""
                n = _purge_transfer_dest(old_fid, old_path, sid, "手动绑定旧转存目录")
                log(f"手动绑定：已清理旧转存目录 {n} 项", "INFO", sid)
            except Exception as exc:
                log(f"手动绑定：清理旧转存目录失败: {str(exc)[:120]}", "WARN", sid)
    try:
        if old_storage:
            alist.delete_storage(old_storage)
    except Exception as exc:
        log(f"旧挂载删除失败（继续绑定）: {exc}", "WARN", sid)
    log(f"手动绑定：{platform} {share_id}，TMDB「{tmdb.get('name') or (tid or '-')}」", "OK", sid)
    if defer:
        return jsonify({"ok": True, "msg": "已保存，请设置集数映射"})
    submit_sync(sid)
    return jsonify({"ok": True, "msg": "已绑定，正在生成 strm 并同步到 Emby"})


def _episode_plan(show):
    """扫描当前挂载，给出网盘文件、TMDB 集数与自动识别结果，供手动集数绑定。"""
    files = alist.walk(show["mount_path"], deadline=240)
    videos = [(rel, size) for rel, size in files
              if any(rel.lower().endswith(ext) for ext in naming.VIDEO_EXT)]
    parsed = naming.parse_files(show["name"], videos) or []
    seen, uniq = set(), []
    for it in parsed:
        u = make_url(show["mount_path"], it[3])
        if u in seen:
            continue
        seen.add(u)
        uniq.append(it)
    parsed = uniq
    full_guide = _show_full_guide(show) if _guide_mode(show) != "off" else {}
    if full_guide:
        parsed, _mk, _dated = naming.remap_with_guide(show["name"], parsed, full_guide)
    parsed = _filter_parsed_tmdb(parsed, show)
    guide = _filter_guide_tmdb(full_guide, show)
    auto = {}
    for p in parsed:
        auto[p[3]] = [int(p[0]), int(p[1])]
    manual = {}
    conn = get_db()
    for r in conn.execute("SELECT rel, season, episode FROM episode_map WHERE show_id=?",
                          (show["id"],)).fetchall():
        manual[r[0]] = [int(r[1]), int(r[2])]
    conn.close()
    eps = []
    if guide:
        for sn in sorted(guide):
            for ep, name, air in guide[sn]:
                eps.append({"season": int(sn), "episode": int(ep),
                            "name": name or "", "air": air or ""})
    else:
        for s_, e_ in sorted(auto.values()):
            eps.append({"season": s_, "episode": e_, "name": "", "air": ""})
    items = [{"rel": rel, "name": rel.rsplit("/", 1)[-1], "size": size,
              "auto": auto.get(rel), "map": manual.get(rel)} for rel, size in videos]
    return items, eps, manual


@app.route("/api/shows/<int:sid>/bind/episodes", methods=["GET"])
def api_bind_episodes_get(sid):
    """手动绑定第二步：列出网盘文件与 TMDB 全部集数（含特别篇），供逐集绑定。"""
    conn = get_db()
    show = conn.execute("SELECT * FROM shows WHERE id=?", (sid,)).fetchone()
    conn.close()
    if not show:
        return jsonify({"ok": False, "msg": "没有这部剧"}), 404
    show = dict(show)
    if not show.get("share_id"):
        return jsonify({"ok": False, "msg": "先选择网盘资源"}), 400
    try:
        _ensure_storage(show)
        items, eps, manual = _episode_plan(show)
    except Exception as exc:
        return jsonify({"ok": False, "msg": "扫描网盘失败：%s" % exc}), 502
    return jsonify({"ok": True, "items": items, "episodes": eps, "count": len(manual)})


@app.route("/api/shows/<int:sid>/bind/episodes", methods=["POST"])
def api_bind_episodes_save(sid):
    """保存逐集映射并触发同步。body: {mappings: [{rel, season, episode}, ...]}"""
    data = request.get_json(silent=True) or {}
    rows = data.get("mappings") or []
    if not isinstance(rows, list):
        return jsonify({"ok": False, "msg": "格式不对"}), 400
    clean = []
    for r in rows:
        rel = str((r or {}).get("rel") or "")
        try:
            sn, ep = int(r.get("season")), int(r.get("episode"))
        except (TypeError, ValueError):
            continue
        if not rel or sn < 0 or sn > 99 or ep < 1 or ep > 9999:
            continue
        clean.append((rel, sn, ep, now()))
    conn = get_db()
    conn.execute("DELETE FROM episode_map WHERE show_id=?", (sid,))
    conn.executemany("INSERT OR REPLACE INTO episode_map (show_id, rel, season, episode, updated_at) "
                     "VALUES (?,?,?,?,?)", [(sid, *c) for c in clean])
    conn.execute("UPDATE shows SET needs_rebuild=1 WHERE id=?", (sid,))
    conn.commit()
    conn.close()
    log(f"手动集数绑定：保存 {len(clean)} 条映射，开始重新同步", "OK", sid)
    submit_sync(sid)
    return jsonify({"ok": True, "msg": "已保存 %d 条映射，正在同步到 Emby" % len(clean)})


@app.route("/api/tmdb/poster")
def api_tmdb_poster():
    """代理 TMDB 海报，前端无需暴露 API Key、也不依赖浏览器直连 TMDB。"""
    p = (request.args.get("p") or "").strip()
    if not p.startswith("/") or ".." in p:
        return "", 404
    try:
        data = metadata.image_bytes(p, "w200")
    except Exception:
        return "", 502
    if not data:
        return "", 404
    resp = Response(data, mimetype="image/jpeg")
    resp.headers["Cache-Control"] = "public, max-age=86400"
    return resp


@app.route("/api/shows/<int:sid>/sources", methods=["GET"])
def api_sources(sid):
    return jsonify({"ok": True, "sources": _show_sources(sid)})


@app.route("/api/shows/<int:sid>/sources/discover", methods=["POST"])
def api_sources_discover(sid):
    return jsonify(discover_sources(sid))


@app.route("/api/shows/<int:sid>/sources/<int:srcid>", methods=["DELETE"])
def api_sources_del(sid, srcid):
    conn = get_db()
    row = conn.execute("SELECT * FROM show_sources WHERE id=? AND show_id=?",
                       (srcid, sid)).fetchone()
    if row:
        try:
            alist.delete_storage(row["storage_id"])
        except Exception:
            pass
        conn.execute("DELETE FROM show_sources WHERE id=?", (srcid,))
        conn.commit()
    conn.close()
    return jsonify({"ok": True})


@app.route("/api/shows/<int:sid>", methods=["DELETE"])
def api_del(sid):
    """默认只移除订阅配置；外部资源清理必须由调用方显式请求。"""
    body = request.get_json(silent=True) or {}
    cleanup_resources = body.get("cleanup_resources") is True
    conn = get_db()
    show = conn.execute("SELECT * FROM shows WHERE id=?", (sid,)).fetchone()
    conn.close()
    if not show:
        return jsonify({"ok": False, "msg": "不存在"}), 404
    show = dict(show)
    name = show.get("name") or ""
    if not cleanup_resources:
        conn = get_db()
        conn.execute("DELETE FROM shows WHERE id=?", (sid,))
        conn.commit()
        conn.close()
        log(f"已移除追剧配置「{name}」，外部媒体与网盘资源保持不变", "INFO", sid)
        return jsonify({"ok": True, "removed": ["订阅配置"], "preserved": ["Emby 媒体", "STRM 目录", "Alist 挂载", "网盘转存"]})
    target = f"{LIB_ROOT}/{naming.sanitize(name)}"
    done = []
    # 1) Emby 条目：删除条目时 Emby 会连带删掉该剧目录下的 strm/nfo
    eid = show.get("emby_id")
    if not eid:
        try:
            found = emby.find_series(name)
            eid = (found or {}).get("Id")
        except Exception:
            eid = None
    if eid:
        try:
            emby.delete_item(eid)
            done.append("Emby 剧集")
        except Exception as exc:
            log(f"删除 Emby 条目 {eid} 失败: {exc}", "WARN", sid)
    # 2) 兜底清掉残留目录（Emby 没索引到、或条目已不存在时）
    try:
        exec_script(f"rm -rf {q(target)}; [ -e {q(target)} ] && echo LEFT || echo GONE",
                    timeout=120)
        done.append("strm 目录")
    except Exception as exc:
        log(f"删除目录 {target} 失败: {exc}", "WARN", sid)
    # 2.5) 自己网盘的转存目录（没有其他追剧项共用时才清理）
    dest_fid = show.get("dest_fid")
    if dest_fid:
        if _dest_refs(dest_fid, sid):
            log("删除追剧：转存目录仍被其他追剧项使用，未清理网盘文件", "INFO", sid)
        else:
            try:
                n = _purge_transfer_dest(dest_fid, show.get("mount_path"), sid)
                if n:
                    done.append("网盘转存")
                log(f"删除追剧：已清理网盘转存目录（{n} 项）", "INFO", sid)
            except Exception as exc:
                log(f"删除追剧：清理网盘转存目录失败: {str(exc)[:120]}", "WARN", sid)
    # 3) Alist 挂载
    if show.get("storage_id"):
        try:
            alist.delete_storage(show["storage_id"])
            done.append("Alist 挂载")
        except Exception as exc:
            log(f"删除挂载 {show['storage_id']} 失败: {exc}", "WARN", sid)
    # 4) 记录
    conn = get_db()
    conn.execute("DELETE FROM shows WHERE id=?", (sid,))
    conn.commit()
    conn.close()
    log(f"已彻底删除追剧「{name}」({'+'.join(done) or '无外部资源'})", "INFO", sid)
    return jsonify({"ok": True, "removed": done})


@app.route("/api/shows/<int:sid>/renew", methods=["POST"])
def api_renew(sid):
    conn = get_db()
    show = conn.execute("SELECT * FROM shows WHERE id=?", (sid,)).fetchone()
    conn.close()
    if not show:
        return jsonify({"ok": False, "msg": "不存在"}), 404
    show = dict(show)
    try:
        if not show.get("share_id"):
            resolve_auto(show, sid)
        else:
            changed = optimize_auto(show, sid, force=True)
            if not changed and not show.get("share_id"):
                resolve_auto(show, sid)
    except Exception as exc:
        return jsonify({"ok": False, "msg": str(exc)}), 400
    submit_sync(sid)
    return jsonify({"ok": True, "platform": show["platform"], "share_id": show["share_id"]})


def _tidy_bg(show_id):
    try:
        conn = get_db()
        row = conn.execute("SELECT * FROM shows WHERE id=?", (show_id,)).fetchone()
        conn.close()
        if not row:
            return
        st = tidy.tidy_show(dict(row), LIB_ROOT, log=lambda m: log(m, "INFO", show_id))
        log(f"名称整理完成：重命名 {st.get('renamed', 0)} / 跳过 {st.get('skipped', 0)}", "OK", show_id)
    except Exception as exc:
        log(f"名称整理失败: {exc}", "WARN", show_id)


@app.route("/api/shows/<int:sid>/tidy", methods=["POST"])
def api_tidy(sid):
    conn = get_db()
    row = conn.execute("SELECT * FROM shows WHERE id=?", (sid,)).fetchone()
    conn.close()
    if not row:
        return jsonify({"ok": False, "error": "不存在"}), 404
    log("开始整理每集名称（TMDB + 目录结构）…", "INFO", sid)
    if not _submit_job("tidy", {"show_id": sid}, dedup_key="tidy:%d" % sid):
        threading.Thread(target=_tidy_bg, args=(sid,), daemon=True).start()
    return jsonify({"ok": True})


@app.route("/api/shows/<int:sid>/edit", methods=["POST"])
def api_edit(sid):
    """编辑：名称/自动订阅/分享链接/间隔。"""
    body = request.get_json(silent=True) or {}
    conn = get_db()
    row = conn.execute("SELECT * FROM shows WHERE id=?", (sid,)).fetchone()
    if not row:
        conn.close()
        return jsonify({"ok": False, "error": "不存在"}), 404
    show = dict(row)
    conn.close()
    old_name = show.get("name")
    # TMDB 名称用于页面展示和匹配；网盘搜索名称独立保存，留空时回退到 TMDB 名称。
    tmdb_name = (body.get("tmdb_name") or body.get("name") or "").strip()
    name = tmdb_name
    if ("tmdb_name" in body or "name" in body) and not tmdb_name:
        return jsonify({"ok": False, "error": "TMDB 名称不能为空"}), 400
    search_kw_supplied = "search_kw" in body
    search_kw_raw = (body.get("search_kw") or "").strip() if search_kw_supplied else ""
    try:
        tmdb_id = int(body.get("tmdb_id") or 0) or None
    except (TypeError, ValueError):
        tmdb_id = None
    selection_supplied = "tmdb_seasons" in body or "tmdb_episodes" in body
    season_supplied = "tmdb_season" in body
    new_selection = None
    try:
        if (show.get("kind") or "tv") == "movie":
            if selection_supplied or season_supplied:
                new_selection = _normalize_tmdb_selection([], {})
        elif selection_supplied:
            new_selection = _normalize_tmdb_selection(
                _parse_tmdb_seasons(body.get("tmdb_seasons")),
                _parse_tmdb_episodes(body.get("tmdb_episodes")))
        elif season_supplied:
            old_season = _parse_tmdb_season(body.get("tmdb_season"))
            new_selection = _normalize_tmdb_selection(
                [old_season] if old_season is not None else [], {})
    except ValueError as exc:
        return jsonify({"ok": False, "error": str(exc)}), 400
    auto_on = bool(body.get("auto")) if body.get("auto") is not None else bool(show.get("auto"))
    url = (body.get("url") or "").strip()
    pwd = (body.get("pwd") or "").strip()
    updates = {}
    if body.get("interval_min") is not None:
        try:
            iv = int(body.get("interval_min"))
        except Exception:
            return jsonify({"ok": False, "error": "间隔必须是数字"}), 400
        if not 1 <= iv <= 1440:
            return jsonify({"ok": False, "error": "间隔需在 1-1440 分钟"}), 400
        updates["interval_min"] = iv
    if body.get("auto") is not None:
        updates["auto"] = 1 if auto_on else 0
    if body.get("tidy") is not None:
        updates["tidy"] = 1 if body.get("tidy") else 0
    if tmdb_name:
        if tmdb_name != show.get("name"):
            updates["name"] = tmdb_name
        if tmdb_name != (show.get("tmdb_name") or ""):
            updates["tmdb_name"] = tmdb_name
        if search_kw_supplied:
            updates["search_kw"] = search_kw_raw or tmdb_name
        elif not (show.get("search_kw") or "").strip():
            updates["search_kw"] = tmdb_name
    if tmdb_name and "tmdb_id" in body:
        updates["tmdb_id"] = tmdb_id
    if tmdb_name and tmdb_id is None and (
            "tmdb_id" in body or tmdb_name != old_name
            or tmdb_name != (show.get("tmdb_name") or "")):
        try:
            hit = metadata.search_series(tmdb_name, kind="movie" if show.get("kind") == "movie" else "tv")
            if hit and hit.get("id"):
                updates["tmdb_id"] = int(hit["id"])
        except Exception:
            pass
    effective_tid = updates.get("tmdb_id", show.get("tmdb_id"))
    if new_selection is not None:
        sel_cols = _tmdb_selection_columns(new_selection[1], new_selection[2])
        next_sel = _tmdb_selection({"tmdb_season": sel_cols[0],
                                    "tmdb_seasons": sel_cols[1],
                                    "tmdb_episodes": sel_cols[2]})
        if not next_sel["all"] and not effective_tid:
            return jsonify({"ok": False, "error": "请先匹配 TMDB 剧集，再选择季或集数"}), 400
        if next_sel != _tmdb_selection(show):
            updates["needs_rebuild"] = 1
        updates["tmdb_season"] = sel_cols[0]
        updates["tmdb_seasons"] = sel_cols[1]
        updates["tmdb_episodes"] = sel_cols[2]
    elif "tmdb_id" in body and (tmdb_id or None) != (show.get("tmdb_id") or None):
        updates["tmdb_season"] = None
        updates["tmdb_seasons"] = None
        updates["tmdb_episodes"] = None
    if updates:
        sets = ",".join(f"{k}=?" for k in updates)
        conn = get_db()
        conn.execute(f"UPDATE shows SET {sets} WHERE id=?", list(updates.values()) + [sid])
        conn.commit()
        conn.close()
    log(f"已保存修改：{'、'.join(f'{k}={v}' for k, v in updates.items()) or '无变化'}", "INFO", sid)
    conn = get_db()
    show = dict(conn.execute("SELECT * FROM shows WHERE id=?", (sid,)).fetchone())
    conn.close()
    got = _submit_job("edit_apply", {"sid": sid, "show": show, "url": url or "",
                                     "pwd": pwd or "", "auto_on": bool(auto_on),
                                     "old_name": old_name or ""},
                      dedup_key="edit:%d" % sid,
                      paths=[os.path.join(LIB_ROOT, naming.sanitize(show["name"]))])
    if got is None:
        threading.Thread(target=_edit_apply, args=(sid, show, url, pwd, auto_on, old_name),
                         daemon=True).start()
    return jsonify({"ok": True, "auto": auto_on})


def _migrate_show_dir(old_name, new_name, sid):
    """改名时把旧媒体目录迁到新名字，避免同一部剧留下两份目录/两个 Emby 条目。"""
    old_dir = f"{LIB_ROOT}/{naming.sanitize(old_name)}"
    new_dir = f"{LIB_ROOT}/{naming.sanitize(new_name)}"
    if old_dir == new_dir:
        return None
    script = (
        "if [ -d {old} ]; then "
        " if [ -e {new} ]; then cp -a {old}/. {new}/ && rm -rf {old} && echo MERGED; "
        " else mv {old} {new} && echo MOVED; fi; "
        "else echo NO_OLD; fi"
    ).format(old=q(old_dir), new=q(new_dir))
    code, out, err = exec_script(script, timeout=180)
    tag = ((out or "").strip().splitlines() or [""])[-1]
    if tag in ("MOVED", "MERGED"):
        log(f"改名迁移目录：{old_name} → {new_name}（{tag}）", "INFO", sid)
        return tag
    if tag == "NO_OLD":
        return None
    log(f"改名迁移目录失败(exit {code}): {(err or out or '')[:200]}", "WARN", sid)
    return None


def _emby_migrate_path(old_rel, new_rel, name, sid):
    """改名迁移后让 Emby 跟着换目录：通知更新、扫描追剧库、按目录找到新剧并刷新。"""
    root = LIB_PATH.rstrip("/")
    old_emby = f"{root}/{old_rel}"
    new_emby = f"{root}/{new_rel}"
    try:
        emby.api("/Library/Media/Updated", "POST", {"Updates": [
            {"Path": old_emby, "UpdateType": "Deleted"},
            {"Path": new_emby, "UpdateType": "Created"}]})
    except Exception as exc:
        log(f"通知 Emby 媒体更新失败: {exc}", "WARN", sid)
    lib_id = None
    try:
        for f in emby.api("/Library/VirtualFolders"):
            locs = [str(x).rstrip("/") for x in (f.get("Locations") or [])]
            if root in locs:
                lib_id = f.get("ItemId")
                break
        if lib_id:
            emby.api(f"/Items/{lib_id}/Refresh?Recursive=true"
                     f"&MetadataRefreshMode=Default&ImageRefreshMode=Default", "POST")
    except Exception as exc:
        log(f"触发 Emby 追剧库扫描失败: {exc}", "WARN", sid)
    target = new_emby.rstrip("/")
    deadline = time.time() + 90
    while time.time() < deadline:
        series = None
        try:
            if lib_id:
                res = emby.api(f"/Items?ParentId={lib_id}&Recursive=true"
                               f"&IncludeItemTypes=Series&Fields=Path&Limit=300")
                for it in res.get("Items", []):
                    if (it.get("Path") or "").rstrip("/") == target:
                        series = it
                        break
        except Exception:
            series = None
        if series:
            try:
                emby.refresh_series(series["Id"])
            except Exception as exc:
                log(f"Emby 刷新失败: {exc}", "WARN", sid)
            conn = get_db()
            conn.execute("UPDATE shows SET emby_id=? WHERE id=?", (series["Id"], sid))
            conn.commit()
            conn.close()
            log(f"Emby 已切到新目录 {new_rel}", "INFO", sid)
            return series
        time.sleep(3)
    log("Emby 尚未扫到新目录，库扫描完成后会自动修正", "WARN", sid)
    return None


def _edit_apply(sid, show, url, pwd, auto_on, old_name=None):
    try:
        renamed = bool(old_name) and naming.sanitize(old_name) != naming.sanitize(show["name"])
        if renamed and _migrate_show_dir(old_name, show["name"], sid):
            conn = get_db()
            conn.execute("UPDATE shows SET needs_rebuild=1 WHERE id=?", (sid,))
            conn.commit()
            row = conn.execute("SELECT spec,score,kind FROM shows WHERE id=?", (sid,)).fetchone()
            conn.close()
            # 先按新名字重写 tvshow.nfo/.version.json，Emby 扫描时才会建出正确名字的剧
            _archive_bg(sid, show["name"], (row["spec"] if row else "未知") or "未知",
                        (row["score"] if row else 0) or 0, (row["kind"] if row else "tv") or "tv")
            _emby_migrate_path(naming.sanitize(old_name), naming.sanitize(show["name"]),
                               show["name"], sid)
        if url:
            p, s_, pw = parse_share_url(url, pwd)
            if not s_:
                raise RuntimeError("链接格式不对")
            _switch_source(show, p, s_, pw or pwd, sid)
            log(f"编辑：已切换分享 {s_}", "INFO", sid)
        elif auto_on and not show.get("share_id"):
            resolve_auto(show, sid)
        submit_sync(sid)
    except Exception as exc:
        log(f"编辑后同步失败: {exc}", "WARN", sid)


@app.route("/api/shows/<int:sid>/toggle", methods=["POST"])
def api_toggle(sid):
    conn = get_db()
    conn.execute("UPDATE shows SET enabled = 1 - enabled WHERE id=?", (sid,))
    conn.commit()
    row = conn.execute("SELECT enabled FROM shows WHERE id=?", (sid,)).fetchone()
    conn.close()
    return jsonify({"ok": True, "enabled": row["enabled"] if row else 0})


@app.route("/api/sync", methods=["POST"])
def api_sync_all():
    # 只入队，立即返回；实际并发由任务中心按 SYNC_MAX_WORKERS 控制
    if task_manager.get() is None and _state.get("bootstrap_done"):
        st = _task_center_state()
        return jsonify({"ok": False, "msg": "任务中心不可用: %s" % (st.get("error") or "未初始化")}), 503
    got = run_all()
    status = 200 if got.get("ok") else 503
    return jsonify(got), status


@app.route("/api/settings", methods=["GET"])
def api_settings_get():
    return jsonify({"ok": True, "groups": _settings_payload()})


@app.route("/api/settings", methods=["POST"])
def api_settings_save():
    body = request.get_json(silent=True) or {}
    values = body.get("values") or {}
    before = (settings.get("UI_THEME") or "classic").strip().lower()
    ok, msg = settings.save(values)
    if not ok:
        return jsonify({"ok": False, "msg": msg}), 400
    _reload_runtime()
    try:
        tm = task_manager.get()
        if tm is not None:
            tm.set_max_workers(settings.get_int("SYNC_MAX_WORKERS") or 2)
    except Exception:
        pass
    after = (settings.get("UI_THEME") or "classic").strip().lower()
    return jsonify({"ok": True, "reload": before != after})


@app.route("/api/settings/test", methods=["POST"])
def api_settings_test():
    body = request.get_json(silent=True) or {}
    target = body.get("target") or "all"
    results = settings.test(target, body.get("values") or {})
    return jsonify({"ok": True, "results": results})


@app.route("/api/search")
def api_search():
    kw = (request.args.get("kw") or "").strip()
    if not kw:
        return jsonify({"ok": False, "msg": "请输入关键词"}), 400
    types = request.args.get("types") or "quark,aliyun,115"
    try:
        data = pansou_search(kw, types)
    except Exception as exc:
        return jsonify({"ok": False, "msg": str(exc)}), 502
    out = {}
    for cloud, items in data["results"].items():
        out[cloud] = [{
            "url": it.get("url"), "note": it.get("note") or "",
            "password": it.get("password") or "",
            "datetime": (it.get("datetime") or "")[:10],
            "source": it.get("source") or "",
            "boost": bool(it.get("_boost")),
        } for it in items]
    return jsonify({"ok": True, "total": data["total"], "results": out,
                    "sources": data.get("sources") or [],
                    "hidden": data.get("hidden", 0)})


@app.route("/api/logs")
def api_logs():
    conn = get_db()
    rows = [dict(r) for r in conn.execute(
        "SELECT * FROM logs ORDER BY id DESC LIMIT 200").fetchall()]
    conn.close()
    return jsonify({"logs": rows})


@app.route("/api/status")
def api_status():
    conn = get_db()
    total = conn.execute("SELECT COUNT(*) c FROM shows").fetchone()["c"]
    enabled = conn.execute("SELECT COUNT(*) c FROM shows WHERE enabled=1").fetchone()["c"]
    conn.close()
    try:
        import core as _core
        _srcs = _core._pansou_sources()
    except Exception:
        _srcs = []
    cfg = settings.resolved()
    job_counts = {}
    recent_jobs = []
    try:
        tm = task_manager.get()
        if tm is not None:
            job_counts = tm.counts()
            recent_jobs = tm.list(limit=8)
    except Exception:
        pass
    return jsonify({"total": total, "enabled": enabled, "state": _state,
                    "time": now(), "pansou_sources": len(_srcs),
                    "chase_enabled": cfg.get("CHASE_ENABLED", "1"),
                    "write_mode": cfg.get("WRITE_MODE", ""),
                    "theme": cfg.get("UI_THEME", "classic"),
                    "max_workers": task_manager.clamp_workers(
                        cfg.get("SYNC_MAX_WORKERS") or 2),
                    "jobs": job_counts, "recent_jobs": recent_jobs,
                    "task_center": _task_center_state()})


@app.route("/api/jobs")
def api_jobs():
    tm = task_manager.get()
    if tm is None:
        return jsonify({"ok": True, "jobs": [], "counts": {}, "enabled": False})
    try:
        limit = int(request.args.get("limit") or 50)
    except (TypeError, ValueError):
        limit = 50
    status = (request.args.get("status") or "").strip().lower() or None
    if status and status not in task_manager.STATUSES:
        return jsonify({"ok": False, "msg": "未知任务状态"}), 400
    return jsonify({"ok": True, "jobs": tm.list(limit=limit, status=status),
                    "counts": tm.counts(), "enabled": True,
                    "max_workers": tm._target_workers})


@app.route("/api/jobs/<int:jid>")
def api_job_detail(jid):
    tm = task_manager.get()
    if tm is None:
        return jsonify({"ok": False, "msg": "任务中心未启用"}), 404
    job = tm.get(jid)
    if not job:
        return jsonify({"ok": False, "msg": "任务不存在"}), 404
    return jsonify({"ok": True, "job": job})


@app.route("/api/jobs/<int:jid>/cancel", methods=["POST"])
def api_job_cancel(jid):
    tm = task_manager.get()
    if tm is None:
        return jsonify({"ok": False, "msg": "任务中心未启用"}), 404
    r = tm.cancel(jid)
    return jsonify(r), (200 if r.get("ok") else 400)


@app.route("/api/jobs/<int:jid>/retry", methods=["POST"])
def api_job_retry(jid):
    tm = task_manager.get()
    if tm is None:
        return jsonify({"ok": False, "msg": "任务中心未启用"}), 404
    r = tm.retry(jid)
    if not r.get("ok"):
        return jsonify(r), 400
    return jsonify(r)


@app.route("/api/backups")
def api_backups():
    rows = db_backup.list_backups(DB_PATH)
    return jsonify({"ok": True, "backups": rows, "dir": db_backup.backup_dir(DB_PATH),
                    "interval_hours": settings.get_int("BACKUP_INTERVAL_HOURS") or 24,
                    "keep": settings.get_int("BACKUP_KEEP") or 5})


@app.route("/api/backups/verify", methods=["POST"])
def api_backup_verify():
    body = request.get_json(silent=True) or {}
    name = os.path.basename(str(body.get("name") or ""))
    if not name:
        return jsonify({"ok": False, "msg": "缺少备份文件名"}), 400
    path = os.path.join(db_backup.backup_dir(DB_PATH), name)
    if not os.path.isfile(path):
        return jsonify({"ok": False, "msg": "备份不存在"}), 404
    r = db_backup.verify_db(path)
    return jsonify({"ok": True, "result": r}), (200 if r.get("ok") else 200)



def _enrich_after(emby_id, name, tmdb_id=None, tmdb_season=None,
                  tmdb_seasons=None, tmdb_episodes=None):
    """新剧入库后补 TMDB 元数据（后台、best-effort）。"""
    sel = _tmdb_selection({"tmdb_season": tmdb_season,
                           "tmdb_seasons": tmdb_seasons,
                           "tmdb_episodes": tmdb_episodes})
    seasons_arg = None if sel["all"] else sel["seasons"]
    episodes_arg = None if sel["all"] else sel["episodes"]
    try:
        token, uid = enrich.login()
        if not token:
            return
        meta = enrich.M.EmbyMeta(token=token, uid=uid)
        s = meta.get_json(f"/emby/Users/{uid}/Items/{emby_id}", timeout=60) or {}
        s.setdefault("Name", name)
        enrich.enrich_one(meta, uid, s, with_episodes=True, tmdb_id=tmdb_id,
                          season=tmdb_season, seasons=seasons_arg,
                          episodes=episodes_arg)
        log(f"元数据已补全: {name}", "INFO")
    except Exception as exc:
        log(f"补元数据失败 {name}: {exc}", "WARN")


@app.route("/api/enrich", methods=["POST"])
def api_enrich():
    body = request.get_json(silent=True) or {}
    libs = body.get("libs") or ["5530033", "539213"]
    try:
        limit = max(0, int(body.get("limit") or 0))
    except (TypeError, ValueError):
        return jsonify({"ok": False, "msg": "limit 必须是整数"}), 400
    with_eps = bool(body.get("episodes", False))
    if _state.get("running"):
        return jsonify({"ok": False, "msg": "同步进行中，稍后再试"}), 409
    got = _submit_job("enrich_library",
                      {"libs": libs, "limit": limit, "episodes": with_eps},
                      dedup_key="enrich_library",
                      paths=["/__emby_metadata_enrich__"],
                      message="补全元数据（%d 个库）" % len(libs))
    if got is None:  # 未执行 bootstrap 的测试/独立脚本
        threading.Thread(target=enrich.enrich_library,
                         kwargs={"lib_ids": libs, "limit": limit, "with_episodes": with_eps},
                         daemon=True).start()
        return jsonify({"ok": True, "msg": "已在后台补元数据"})
    if got.get("rejected"):
        return jsonify({"ok": False, "msg": got.get("msg") or "任务中心不可用"}), 503
    if got.get("dedup"):
        return jsonify({"ok": False, "msg": "补元数据任务正在进行中",
                        "job": got}), 409
    return jsonify({"ok": True, "msg": "已提交补元数据任务", "job": got})

# ---------------------------------------------------------------- 媒体来源管理
def _source_or_404(sid):
    conn = get_db()
    row = conn.execute("SELECT * FROM media_sources WHERE id=?", (sid,)).fetchone()
    conn.close()
    return dict(row) if row else None


def _source_job_response(got):
    if got is None:
        return None
    if got.get("rejected"):
        return jsonify({"ok": False, "msg": got.get("msg") or "任务中心不可用"}), 503
    return jsonify({"ok": True, "job": got, "dedup": bool(got.get("dedup"))})


@app.route("/api/sources", methods=["GET"])
def api_media_sources():
    data = folders.list_sources(DB_PATH)
    try:
        data["conflicts"] = folders.list_source_conflicts(DB_PATH).get("conflicts", [])
    except Exception:
        data["conflicts"] = []
    return jsonify(data)


@app.route("/api/sources/create", methods=["POST"])
def api_media_source_create():
    body = request.get_json(silent=True) or {}
    r = folders.save_source(DB_PATH, body)
    if not r.get("ok"):
        return jsonify(r), r.get("status", 400)
    conn = get_db()
    row = conn.execute("SELECT * FROM media_sources WHERE id=?", (r["id"],)).fetchone()
    out = folders._source_public(conn, row) if row else None
    conn.close()
    return jsonify({"ok": True, "id": r["id"], "source": out})


@app.route("/api/sources/<int:sid>", methods=["POST"])
def api_media_source_update(sid):
    body = request.get_json(silent=True) or {}
    r = folders.save_source(DB_PATH, body, sid=sid)
    if not r.get("ok"):
        return jsonify(r), r.get("status", 400)
    conn = get_db()
    row = conn.execute("SELECT * FROM media_sources WHERE id=?", (sid,)).fetchone()
    out = folders._source_public(conn, row) if row else None
    conn.close()
    return jsonify({"ok": True, "source": out})


@app.route("/api/sources/<int:sid>/toggle", methods=["POST"])
def api_media_source_toggle(sid):
    body = request.get_json(silent=True) or {}
    val = 1 if body.get("enabled", True) else 0
    conn = get_db()
    cur = conn.execute("UPDATE media_sources SET enabled=?, updated_at=? WHERE id=?",
                       (val, now(), sid))
    conn.commit()
    conn.close()
    if not cur.rowcount:
        return jsonify({"ok": False, "msg": "来源不存在"}), 404
    return jsonify({"ok": True, "enabled": val})


@app.route("/api/sources/<int:sid>/interval", methods=["POST"])
def api_media_source_interval(sid):
    body = request.get_json(silent=True) or {}
    try:
        val = int(body.get("interval_min"))
    except (TypeError, ValueError):
        return jsonify({"ok": False, "msg": "间隔必须是整数分钟"}), 400
    if not 5 <= val <= 1440:
        return jsonify({"ok": False, "msg": "间隔范围 5–1440 分钟"}), 400
    conn = get_db()
    cur = conn.execute("UPDATE media_sources SET interval_min=?, updated_at=? WHERE id=?",
                       (val, now(), sid))
    conn.commit()
    conn.close()
    if not cur.rowcount:
        return jsonify({"ok": False, "msg": "来源不存在"}), 404
    return jsonify({"ok": True, "interval_min": val})


@app.route("/api/sources/<int:sid>/delete", methods=["POST"])
def api_media_source_delete(sid):
    r = folders.delete_source(DB_PATH, sid)
    if not r.get("ok"):
        return jsonify(r), r.get("status", 400)
    return jsonify(r)


@app.route("/api/sources/<int:sid>/sync", methods=["POST"])
def api_media_source_sync(sid):
    if not _source_or_404(sid):
        return jsonify({"ok": False, "msg": "来源不存在"}), 404
    body = request.get_json(silent=True) or {}
    got = folders.submit_source(DB_PATH, sid, forced=bool(body.get("forced")))
    if got is None:  # 未执行 bootstrap 的测试/独立脚本：保持旧行为
        if _state.get("bootstrap_done"):
            st = _task_center_state()
            return jsonify({"ok": False, "msg": "任务中心不可用: %s" % (st.get("error") or "未初始化")}), 503
        threading.Thread(target=folders.run_source, args=(DB_PATH, sid), daemon=True).start()
        return jsonify({"ok": True})
    return _source_job_response(got)


@app.route("/api/sources/sync", methods=["POST"])
def api_media_sources_sync():
    conn = get_db()
    ids = [r["id"] for r in conn.execute(
        "SELECT id FROM media_sources WHERE enabled=1 ORDER BY id").fetchall()]
    conn.close()
    if task_manager.get() is None and _state.get("bootstrap_done"):
        st = _task_center_state()
        return jsonify({"ok": False, "msg": "任务中心不可用: %s" % (st.get("error") or "未初始化")}), 503
    results = []
    rejected = 0
    for sid in ids:
        got = folders.submit_source(DB_PATH, sid)
        if got is None:
            folders.run_source(DB_PATH, sid)
        elif got.get("rejected"):
            rejected += 1
        else:
            results.append(got)
    if rejected:
        return jsonify({"ok": False, "msg": "任务中心不可用，%d 个来源任务未入队" % rejected,
                        "jobs": results}), 503
    return jsonify({"ok": True, "count": len(ids), "jobs": results})


@app.route("/api/sources/test", methods=["POST"])
def api_media_source_test_new():
    body = request.get_json(silent=True) or {}
    cfg = body.get("source") if isinstance(body.get("source"), dict) else body
    return jsonify(folders.test_source_config(cfg))


@app.route("/api/sources/<int:sid>/test", methods=["POST"])
def api_media_source_test(sid):
    row = _source_or_404(sid)
    if not row:
        return jsonify({"ok": False, "msg": "来源不存在"}), 404
    body = request.get_json(silent=True) or {}
    cfg = dict(row)
    if body:
        cfg.update(body)
    return jsonify(folders.test_source_config(cfg))


@app.route("/api/sources/<int:sid>/preview", methods=["POST"])
def api_media_source_preview(sid):
    rid = int(sid)
    if not _source_or_404(rid):
        return jsonify({"ok": False, "msg": "来源不存在"}), 404
    out = folders.preview_source(DB_PATH, rid)
    if not out.get("ok"):
        return jsonify(out), out.get("status", 400)
    return jsonify(out)


@app.route("/api/sources/conflicts", methods=["GET"])
def api_media_source_conflicts():
    return jsonify(folders.list_source_conflicts(DB_PATH))


@app.route("/api/source-logs", methods=["GET"])
@app.route("/api/sources/logs", methods=["GET"])
def api_media_source_logs():
    limit = _int_arg("limit", 50, 1, 200)
    sid_arg = (request.args.get("source_id") or "").strip()
    conn = get_db()
    try:
        if sid_arg:
            try:
                sid = int(sid_arg)
            except ValueError:
                return jsonify({"ok": False, "msg": "source_id 必须是整数"}), 400
            rows = [dict(r) for r in conn.execute(
                "SELECT * FROM media_source_logs WHERE source_id=? ORDER BY id DESC LIMIT ?",
                (sid, limit)).fetchall()]
        else:
            rows = [dict(r) for r in conn.execute(
                "SELECT * FROM media_source_logs ORDER BY id DESC LIMIT ?", (limit,)).fetchall()]
    finally:
        conn.close()
    for r in rows:
        try:
            r["details"] = json.loads(r.get("details") or "[]")
        except Exception:
            r["details"] = []
    return jsonify({"logs": rows})


# ---------- 旧 /api/folders 兼容层（字段映射到 Alist 类型 media_sources） ----------
def _resolve_legacy_folder(conn, fid):
    row = conn.execute("SELECT * FROM media_sources WHERE legacy_folder_id=?", (fid,)).fetchone()
    if row:
        return dict(row)
    row = conn.execute("SELECT * FROM media_sources WHERE id=? AND source_type='alist'",
                       (fid,)).fetchone()
    if row:
        return dict(row)
    return folders._resolve_source_for_folder(conn, fid)


def _legacy_folder_row(conn, row):
    r = folders._source_public(conn, row)
    return {
        "id": r.get("legacy_folder_id") or r["id"],
        "source_id": r["id"],
        "alist_path": r.get("source_root") or "",
        "target_path": r.get("target_path") or "",
        "library": r.get("library") or "",
        "enabled": r.get("enabled"),
        "interval_min": r.get("interval_min"),
        "last_sync": r.get("last_sync") or "",
        "last_msg": r.get("last_msg") or "",
        "last_new": r.get("last_new") or 0,
        "next_sync": r.get("next_sync") or "",
        "created_at": r.get("created_at") or "",
    }


@app.route("/api/folders", methods=["GET"])
def api_folders():
    conn = get_db()
    rows = []
    for row in conn.execute(
            "SELECT * FROM media_sources WHERE source_type='alist' ORDER BY id").fetchall():
        rows.append(_legacy_folder_row(conn, row))
    conn.close()
    return jsonify({"folders": rows, "running": folders._state["running"]})


@app.route("/api/folders/<int:fid>/sync", methods=["POST"])
def api_folder_sync(fid):
    conn = get_db()
    src = _resolve_legacy_folder(conn, fid)
    conn.close()
    if not src:
        return jsonify({"ok": False, "msg": "目录不存在"}), 404
    got = folders.submit_source(DB_PATH, src["id"])
    if got is None:
        if _state.get("bootstrap_done"):
            st = _task_center_state()
            return jsonify({"ok": False, "msg": "任务中心不可用: %s" % (st.get("error") or "未初始化")}), 503
        threading.Thread(target=folders.run_source, args=(DB_PATH, src["id"]), daemon=True).start()
        return jsonify({"ok": True})
    return _source_job_response(got)


@app.route("/api/folders/sync", methods=["POST"])
def api_folders_sync():
    conn = get_db()
    ids = [r["id"] for r in conn.execute(
        "SELECT id FROM media_sources WHERE enabled=1 AND source_type='alist' ORDER BY id").fetchall()]
    conn.close()
    if task_manager.get() is None and _state.get("bootstrap_done"):
        st = _task_center_state()
        return jsonify({"ok": False, "msg": "任务中心不可用: %s" % (st.get("error") or "未初始化")}), 503
    results = []
    rejected = 0
    for sid in ids:
        got = folders.submit_source(DB_PATH, sid)
        if got is None:
            folders.run_source(DB_PATH, sid)
        elif got.get("rejected"):
            rejected += 1
        else:
            results.append(got)
    if rejected:
        return jsonify({"ok": False, "msg": "任务中心不可用，%d 个目录任务未入队" % rejected,
                        "jobs": results}), 503
    return jsonify({"ok": True, "count": len(ids), "jobs": results})


@app.route("/api/folders/<int:fid>/toggle", methods=["POST"])
def api_folder_toggle(fid):
    body = request.get_json(silent=True) or {}
    val = 1 if body.get("enabled", True) else 0
    conn = get_db()
    src = _resolve_legacy_folder(conn, fid)
    if not src:
        conn.close()
        return jsonify({"ok": False, "msg": "目录不存在"}), 404
    conn.execute("UPDATE media_sources SET enabled=?, updated_at=? WHERE id=?",
                 (val, now(), src["id"]))
    conn.commit()
    conn.close()
    return jsonify({"ok": True, "enabled": val})


@app.route("/api/folders/<int:fid>", methods=["POST"])
def api_folder_update(fid):
    """旧编辑接口：alist_path 映射为 source_type=alist + source_root。"""
    body = request.get_json(silent=True) or {}
    conn = get_db()
    src = _resolve_legacy_folder(conn, fid)
    conn.close()
    if not src:
        return jsonify({"ok": False, "msg": "目录不存在"}), 404
    update = {}
    if "alist_path" in body:
        ap = (body.get("alist_path") or "").strip()
        if ap and not ap.startswith("/"):
            return jsonify({"ok": False, "msg": "Alist 目录要以 / 开头"}), 400
        if ap:
            update["source_root"] = ap
    for k in ("target_path", "library", "enabled", "interval_min"):
        if k in body:
            update[k] = body.get(k)
    if "target_path" in update:
        tp = str(update["target_path"] or "").strip()
        if tp and not tp.startswith("/"):
            return jsonify({"ok": False, "msg": "目标目录要绝对路径"}), 400
        update["target_path"] = tp
    r = folders.save_source(DB_PATH, update, sid=src["id"])
    if not r.get("ok"):
        return jsonify(r), r.get("status", 400)
    return jsonify({"ok": True})


@app.route("/api/folders/<int:fid>/delete", methods=["POST"])
def api_folder_delete(fid):
    conn = get_db()
    src = _resolve_legacy_folder(conn, fid)
    conn.close()
    if not src:
        return jsonify({"ok": False, "msg": "目录不存在"}), 404
    r = folders.delete_source(DB_PATH, src["id"])
    return jsonify(r if r.get("ok") else {"ok": False, "msg": r.get("msg") or "删除失败"})


@app.route("/api/folders/create", methods=["POST"])
def api_folder_create():
    """旧新增接口：请求里的 alist_path 映射为 Alist 类型来源。"""
    body = request.get_json(silent=True) or {}
    ap = (body.get("alist_path") or "").strip()
    tp = (body.get("target_path") or "").strip()
    if not ap.startswith("/") or not tp.startswith("/"):
        return jsonify({"ok": False, "msg": "Alist 目录和目标目录都要绝对路径"}), 400
    new_body = {
        "name": ap,
        "source_type": "alist",
        "source_root": ap,
        "target_mode": "strm",
        "target_path": tp,
        "emby_path": (body.get("emby_path") or tp),
        "library": (body.get("library") or "").strip() or "未指定",
        "enabled": body.get("enabled", True),
        "interval_min": body.get("interval_min") or 120,
        "write_nfo": 1,
    }
    r = folders.save_source(DB_PATH, new_body)
    if not r.get("ok"):
        return jsonify(r), r.get("status", 400)
    return jsonify({"ok": True, "id": r["id"]})


@app.route("/api/folders/<int:fid>/interval", methods=["POST"])
def api_folder_interval(fid):
    body = request.get_json(silent=True) or {}
    try:
        val = int(body.get("interval_min"))
    except (TypeError, ValueError):
        return jsonify({"ok": False, "msg": "间隔必须是整数分钟"}), 400
    if not 5 <= val <= 1440:
        return jsonify({"ok": False, "msg": "间隔范围 5–1440 分钟"}), 400
    conn = get_db()
    src = _resolve_legacy_folder(conn, fid)
    if not src:
        conn.close()
        return jsonify({"ok": False, "msg": "目录不存在"}), 404
    conn.execute("UPDATE media_sources SET interval_min=?, updated_at=? WHERE id=?",
                 (val, now(), src["id"]))
    conn.commit()
    conn.close()
    return jsonify({"ok": True, "interval_min": val})


@app.route("/api/folders/logs", methods=["GET"])
def api_folder_logs():
    limit = _int_arg("limit", 50, 1, 200)
    conn = get_db()
    rows = [dict(r) for r in conn.execute(
        "SELECT l.*, m.legacy_folder_id FROM media_source_logs l "
        "JOIN media_sources m ON m.id=l.source_id "
        "WHERE l.source_type='alist' ORDER BY l.id DESC LIMIT ?", (limit,)).fetchall()]
    conn.close()
    for r in rows:
        r["folder_id"] = r.get("legacy_folder_id") or r.get("source_id")
        r["alist_path"] = r.get("source_name") or ""
        r["skip_count"] = r.get("skipped_count") or 0
        try:
            r["details"] = json.loads(r.get("details") or "[]")
        except Exception:
            r["details"] = []
    return jsonify({"logs": rows})


@app.route("/pending")
def pending_page():
    return render_template("pending.html", theme=_theme())


@app.route("/api/pending")
def api_pending():
    page = _int_arg("page", 1, 1, 100000)
    size = _int_arg("size", 30, 5, 100)
    conn = get_db()
    try:
        data = folders.pending_rows(conn, page, size)
    finally:
        conn.close()
    return jsonify(data)


@app.route("/api/pending/rename", methods=["POST"])
def api_pending_rename():
    data = request.get_json(silent=True) or {}
    try:
        pid = int(data.get("id") or 0)
    except Exception:
        pid = 0
    name = (data.get("name") or "").strip()
    if not pid or not name:
        return jsonify({"ok": False, "msg": "参数不完整"}), 400
    try:
        return jsonify(folders.restore_pending(DB_PATH, pid, name))
    except Exception as exc:
        log(f"未匹配改名同步失败: {exc}", "WARN")
        return jsonify({"ok": False, "msg": str(exc)}), 500


@app.route("/health")
def health():
    tc = _task_center_state()
    ok = tc.get("running") or not _state.get("bootstrap_done")
    body = {"status": "ok" if ok else "degraded", "time": now(),
            "running": _state["running"], "task_center": tc}
    if not ok:
        return jsonify(body), 503
    return jsonify(body)


def _notify(text):
    """体检通知：企业微信机器人 / Server酱 / 通用 JSON。"""
    try:
        # 修：原来写成 settings.resolved("advanced", "notify_url")，
        # 但 resolved() 不接受任何参数，必然抛 TypeError 让体检流程末尾崩溃。
        url = (settings.get("NOTIFY_URL") or "").strip()
        if not url:
            return
        p = urllib.parse.urlsplit(url)
        if p.scheme not in ("http", "https") or not p.hostname or p.username or p.password:
            log("体检通知地址不合法，已跳过", "WARN")
            return
        if "sctapi.ftqq.com" in url or "serverchan" in url:
            payload = {"title": "追剧助手体检", "desp": text}
        elif "qyapi.weixin.qq.com" in url:
            payload = {"msgtype": "text", "text": {"content": "追剧助手体检\n" + text}}
        else:
            payload = {"text": "追剧助手体检\n" + text}
        req = urllib.request.Request(url, data=json.dumps(payload).encode(),
                                     headers={"Content-Type": "application/json"})
        urllib.request.urlopen(req, timeout=10).read(65536)
    except Exception as exc:
        log(f"体检通知发送失败: {str(exc)[:120]}", "WARN")


def _sample_strm_urls(show_dir, limit=8):
    """从剧目录里抽几条 strm，取第一条链接做存活检查。"""
    code, out, _err = exec_script(
        f'find {q(show_dir)} -path {q(show_dir + "/.trash")} -prune -o '
        f'-name "*.strm" -print | head -300', timeout=60)
    paths = [p.strip() for p in out.splitlines() if p.strip()]
    if not paths:
        return []
    n = len(paths)
    idx = sorted(set([0, n // 3, n // 2, 2 * n // 3, n - 1,
                      max(0, n // 5), max(0, 4 * n // 5)]))[:limit]
    return [paths[i] for i in idx if 0 <= i < n]


def _health_check():
    """每日体检：抽样检查 strm 链接与补充源，异常剧自动同步修复。"""
    conn = get_db()
    shows = [dict(r) for r in conn.execute(
        "SELECT * FROM shows WHERE enabled=1 AND kind='tv' ORDER BY id").fetchall()]
    conn.close()
    bad, fixed = [], 0
    for sh in shows:
        sid = sh["id"]
        issues = []
        for row in _show_sources(sid):
            if (row.get("platform") or "quark") != "quark":
                continue
            try:
                ok, _t, _c, reason = quark.probe_share(row["share_id"], row.get("share_pwd") or "")
                if not ok:
                    issues.append(f"补充源 {row['share_id']} 失效（{reason or '打不开'}）")
            except Exception:
                pass
        dead, dead_names = 0, []
        try:
            for p in _sample_strm_urls(f"{LIB_ROOT}/{naming.sanitize(sh['name'])}"):
                _c, u, _e = exec_script(f"cat {q(p)}", timeout=30)
                u = (u or "").strip().splitlines()
                if u and not _url_alive(u[0], timeout=8):
                    dead += 1
                    if len(dead_names) < 2:
                        dead_names.append(p.rsplit("/", 1)[-1].rsplit(".", 1)[0])
            if dead:
                issues.append(f"抽样 {dead} 个链接失效（如 {'、'.join(dead_names)}）")
        except Exception as exc:
            issues.append(f"链接检查失败: {str(exc)[:80]}")
        if issues:
            item = {"id": sid, "name": sh["name"], "issues": list(issues)}
            bad.append(item)
            try:
                sync_show(sid, manual=False)
                fixed += 1
            except Exception as exc:
                log(f"体检后自动修复失败[{sh['name']}]: {str(exc)[:120]}", "WARN", sid)
            # 修复后复检：确认死链是不是真的消失了
            try:
                still = 0
                for p in _sample_strm_urls(f"{LIB_ROOT}/{naming.sanitize(sh['name'])}"):
                    _c, u, _e = exec_script(f"cat {q(p)}", timeout=30)
                    u = (u or "").strip().splitlines()
                    if u and not _url_alive(u[0], timeout=8):
                        still += 1
                if still:
                    item["still_dead"] = still
                    item["issues"].append(f"修复后仍失效 {still} 个")
            except Exception:
                pass
    remain = sum(1 for b in bad if b.get("still_dead"))
    detail = "；".join(f"{b['name']}: {'，'.join(b['issues'])}" for b in bad) or "全部正常"
    summary = (f"体检完成：{len(shows)} 部剧，异常 {len(bad)} 部，已触发修复 {fixed} 部"
               + (f"，修复后仍异常 {remain} 部" if remain else ""))
    log(summary + ("｜" + detail if bad else ""), "WARN" if bad else "OK")
    try:
        conn = get_db()
        conn.execute("INSERT INTO health_reports(ts, shows, issues, fixed, detail) VALUES(?,?,?,?,?)",
                     (now(), len(shows), len(bad), fixed, detail))
        conn.commit()
        conn.close()
    except Exception:
        pass
    if bad:
        _notify(summary + "\n" + detail)


def _health_loop():
    while True:
        try:
            t = time.localtime()
            target = time.mktime((t.tm_year, t.tm_mon, t.tm_mday, 4, 10, 0, 0, 0, -1))
            if target <= time.time():
                target += 86400
            time.sleep(max(120, target - time.time()))
            _health_check()
        except Exception as exc:
            log(f"体检失败: {str(exc)[:120]}", "WARN")


def alist_patch_loop():
    """每 5 分钟确保 g-box 的 njs 补丁还在（tvbox 会定期重新生成 emby.js）。"""
    import alist_patch
    while True:
        try:
            res = alist_patch.apply()
            if res.get("applied"):
                log("已重新应用 alist 播放地址补丁（按访问域名/IP 生成）", "WARN")
        except Exception as exc:
            log(f"alist 补丁检查失败: {exc}", "WARN")
        time.sleep(300)


def bootstrap():
    try:
        settings.init(DB_PATH)
        _reload_runtime()
    except Exception as exc:
        log(f"设置初始化失败（继续用默认/环境变量）: {exc}", "WARN")
    try:
        bpath = backup_db()
        if bpath:
            log(f"数据库已备份: {os.path.basename(bpath)}", "INFO")
    except Exception as exc:
        log(f"数据库备份失败（继续启动）: {exc}", "WARN")
    init_db()
    try:
        conn = get_db()
        conn.execute("UPDATE folder_logs SET status='failed', finished_at=?, "
                     "details='[]' WHERE status='running'", (now(),))
        conn.execute("UPDATE media_source_logs SET status='failed', finished_at=? "
                     "WHERE status='running'", (now(),))
        conn.commit()
        conn.close()
    except Exception:
        pass
    # 统一任务中心：固定 worker + 持久化队列 + show/路径去重
    try:
        tm = task_manager.init(DB_PATH,
                               max_workers=settings.get_int("SYNC_MAX_WORKERS") or 2,
                               logger=log)
        tm.register("sync_show", lambda p, j: sync_show(p.get("show_id"),
                                                       bool(p.get("manual"))))
        tm.register("tidy", lambda p, j: _tidy_bg(int(p.get("show_id"))))
        tm.register("archive", lambda p, j: _archive_bg(
            p.get("show_id"), p.get("name"), p.get("spec_label") or "",
            p.get("spec_score") or 0, p.get("kind") or "tv"))
        tm.register("edit_apply", lambda p, j: _edit_apply(
            p.get("sid"), p.get("show") or {}, p.get("url") or "", p.get("pwd") or "",
            bool(p.get("auto_on")), p.get("old_name") or None))
        tm.register("enrich_after", lambda p, j: _enrich_after(
            p.get("emby_id"), p.get("name") or "", p.get("tmdb_id"),
            p.get("tmdb_season")))
        tm.register("labels", lambda p, j: _labels_bg(p.get("show_id"), p.get("emby_id")))
        tm.register("health_check", lambda p, j: _health_check())

        def _enrich_job(p, j):
            st = enrich.enrich_library(lib_ids=p.get("libs") or [],
                                       limit=int(p.get("limit") or 0),
                                       with_episodes=bool(p.get("episodes")))
            if st.get("busy"):
                return {"ok": False, "msg": "已有元数据补全在跑", "stat": st}
            if st.get("error"):
                return {"ok": False, "msg": st["error"], "stat": st}
            return {"ok": True, "msg": "元数据补全完成: %s" % json.dumps(st, ensure_ascii=False),
                    "stat": st}
        tm.register("enrich_library", _enrich_job)
        folders.register_tasks(tm)
        tm.start()
        log("任务中心就绪，并发上限 %d" % task_manager.clamp_workers(
            settings.get_int("SYNC_MAX_WORKERS") or 2), "INFO")
    except Exception as exc:
        _state["task_center_error"] = str(exc)
        log(f"任务中心启动失败（任务接口将返回 503，不再静默降级）: {exc}", "ERROR")
    try:
        import core as _core
        _root = getattr(_core, "LIB_ROOT", LIB_ROOT)
        # 修：local 模式原来也走 docker exec，没挂 socket 时必然失败刷 WARN
        if getattr(_core, "WRITE_MODE", "local") == "local":
            os.makedirs(_root, exist_ok=True)
        else:
            exec_script(f"mkdir -p {q(_root)}", timeout=60)
    except Exception as exc:
        log(f"创建目录失败: {exc}", "WARN")
    try:
        emby.ensure_library("追剧", "tvshows")
        log("Emby 库「追剧」就绪", "INFO")
    except Exception as exc:
        log(f"Emby 库检查失败: {exc}", "WARN")
    threading.Thread(target=scheduler_loop, daemon=True).start()
    threading.Thread(target=_health_loop, daemon=True).start()
    try:
        import alist_patch  # noqa: F401  可选模块（仅 g-box 播放补丁）
        threading.Thread(target=alist_patch_loop, daemon=True).start()
    except Exception:
        pass
    threading.Thread(target=optimize_loop, daemon=True).start()
    threading.Thread(target=folders.scheduler_loop, args=(DB_PATH,), daemon=True).start()
    threading.Thread(target=enrich.enrich_missing_loop, args=(app,), daemon=True).start()
    threading.Thread(target=backup_loop, daemon=True).start()
    _state["bootstrap_done"] = True
    log(f"追剧助手启动，库路径 {LIB_PATH}")


@app.post("/api/health/check")
def api_health_check():
    if not _state.get("health_running"):
        got = _submit_job("health_check", {}, dedup_key="health_check")
        if got is not None:
            if got.get("rejected"):
                return jsonify({"ok": False, "msg": got.get("msg") or "任务中心不可用"}), 503
            if got.get("dedup"):
                return jsonify({"ok": False, "msg": "体检正在进行中"}), 409
            return jsonify({"ok": True, "running": True, "job": got})
        _state["health_running"] = True

        def _run():
            try:
                _health_check()
            finally:
                _state["health_running"] = False
        threading.Thread(target=_run, daemon=True).start()
    return jsonify({"ok": True, "running": True})


@app.get("/api/health/last")
def api_health_last():
    conn = get_db()
    row = conn.execute("SELECT * FROM health_reports ORDER BY id DESC LIMIT 1").fetchone()
    conn.close()
    return jsonify({"ok": True, "report": dict(row) if row else None})


@app.post("/api/theme")
def api_theme():
    """切换界面主题（写入 settings 表，刷新页面后生效）。"""
    body = request.get_json(silent=True) or {}
    t = str(body.get("theme") or "").strip().lower()
    if t not in THEMES:
        return jsonify({"ok": False, "msg": "未知主题"}), 400
    settings.save({"UI_THEME": t})
    return jsonify({"ok": True, "theme": t})


# ---------------------------------------------------------------- 启动
# 模块级初始化：兼容 gunicorn / waitress 等 WSGI 启动（不会执行 bootstrap）
try:
    settings.init(DB_PATH)
    _reload_runtime()
except Exception as exc:
    print(f"[warn] 运行时配置初始化失败: {exc}", flush=True)
auth.init_app(app)


def shutdown_gracefully(timeout=10.0):
    """优雅停机：停止接收新任务，等待运行中任务到安全检查点/完成，再退出进程。"""
    _state["shutting_down"] = True
    tm = task_manager.get()
    if tm is not None:
        try:
            tm.stop(timeout=timeout)
        except Exception:
            pass
    try:
        conn = get_db()
        conn.execute("UPDATE folder_logs SET status='failed', finished_at=? "
                     "WHERE status='running'", (now(),))
        conn.execute("UPDATE media_source_logs SET status='failed', finished_at=? "
                     "WHERE status='running'", (now(),))
        conn.commit()
        conn.close()
    except Exception:
        pass


if __name__ == "__main__":
    import signal
    import sys

    bootstrap()

    def _on_signal(signum, _frame):
        try:
            log("收到退出信号，开始优雅停机…", "INFO")
            shutdown_gracefully(timeout=10.0)
        finally:
            sys.exit(0)

    for _sig in (signal.SIGTERM, signal.SIGINT):
        try:
            signal.signal(_sig, _on_signal)
        except (ValueError, OSError):
            pass
    app.run(host=os.environ.get("HOST", "0.0.0.0"),
            port=int(os.environ.get("PORT", "5152")),
            debug=False, threaded=True)

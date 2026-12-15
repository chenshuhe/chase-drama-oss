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

import naming_lib as nm
import quality
import stage
from core import Alist, Emby, exec_script

CN_TZ = timezone(timedelta(hours=8))

PENDING_LIB = "/volume_img/xiaoya/_未匹配电影"
PENDING_CF = "/volume_img/xiaoya/_冲突电影"
SYNC_MOVIE = "/volume_img/xiaoya/电影/中国/云盘同步"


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


def folder_paths(db_path, fid):
    """该目录任务需要占用的互斥路径：目标媒体目录 + Alist 挂载目录。"""
    conn = None
    try:
        conn = _db(db_path)
        row = conn.execute("SELECT target_path, alist_path FROM folders WHERE id=?",
                           (fid,)).fetchone()
        if not row:
            return []
        return [p for p in (row["target_path"], row["alist_path"]) if p]
    except Exception:
        return []
    finally:
        if conn is not None:
            conn.close()


def now():
    return datetime.now(CN_TZ).strftime("%Y-%m-%d %H:%M:%S")


def _db(path):
    conn = sqlite3.connect(path, timeout=30)
    conn.row_factory = sqlite3.Row
    return conn


def init_tables(db_path):
    conn = _db(db_path)
    conn.executescript("""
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
    """)
    conn.commit()
    # 首次启动：从旧 strm-sync 的 sync.db 导入目录配置与历史快照
    try:
        if conn.execute("SELECT COUNT(*) FROM folders").fetchone()[0] == 0 and os.path.exists(MIGRATE_DB):
            import_db(conn, MIGRATE_DB)
    finally:
        conn.execute("UPDATE folders SET last_sync=? WHERE last_sync IS NULL OR last_sync=''", (now(),))
        conn.commit()
        conn.close()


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


# ---------------------------------------------------------------- 引擎
def _snapshot(conn, fid):
    row = conn.execute("SELECT value FROM folder_snapshots WHERE folder_id=?", (fid,)).fetchone()
    if not row or not row["value"]:
        return set()
    try:
        return set(json.loads(row["value"]))
    except Exception:
        return set()


_VARIANT_RE = re.compile(
    r"(?i)^(4k|8k|1080|2160|720|480|576|hdr|hdr10|sdr|dv|dolby|hevc|h\.?26[45]|avc|web|webrip|"
    r"web-dl|bluray|blu-ray|remux|uhd|60fps|120fps|hq|高码|中字|国语|粤语|原版|无字|内封|外挂|"
    r"字幕|修复|导剪|加长|导演剪辑)")


def _movie_show(parts, counts, subdirs, stems):
    """电影名：跳过画质/版本子目录，兼容「合集目录/电影目录/版本目录/文件」多层结构。"""
    names = parts[:-1]
    if not names:
        return nm.clean_show_name(nm.strip_media_ext(parts[-1]))
    for i, name in enumerate(names):
        if _VARIANT_RE.match(name):
            if i > 0:
                return nm.clean_show_name(names[i - 1])
            break
    if len(names) >= 2 and len(subdirs.get(names[0], ())) > 10:
        return nm.clean_show_name(names[1])
    if len(names) == 1:
        parent = names[0]
        vids = stems.get(parent, [])
        if counts.get(parent, 0) > 3 and vids and not all(_looks_variant(v) for v in vids):
            stem = nm.clean_show_name(nm.strip_media_ext(parts[-1]))
            if not _VARIANT_RE.match(stem) and len(stem) > 3:
                return stem
        return nm.clean_show_name(parent)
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


def _parse_files(files, is_movie):
    """[(rel,size)] -> {key: {rel,url_rel,show,season,ep,title}}, dupes, unresolved"""
    entries, dupes, unresolved = {}, 0, 0
    counts, subdirs, stems = {}, {}, {}
    extra_counts = {}
    for rel, _size in files:
        parts = [p for p in rel.split("/") if p]
        if len(parts) >= 2:
            parent = "/".join(parts[:-1])
            counts[parent] = counts.get(parent, 0) + 1
            stems.setdefault(parent, []).append(_stem(parts[-1]))
        if len(parts) >= 3:
            subdirs.setdefault(parts[0], set()).add(parts[1])
    for rel, _size in files:
        parts = [p for p in rel.split("/") if p]
        if not parts:
            continue
        fname = parts[-1]
        lower = fname.lower()
        if not lower.endswith((".mp4", ".mkv", ".avi", ".ts", ".m2ts", ".mov", ".wmv", ".flv", ".rmvb", ".webm", ".strm")):
            continue
        if is_movie:
            _sib = stems.get("/".join(parts[:-1]), [])
            if len(_sib) > 8 and sum(1 for _x in _sib if _x.isdigit()) >= len(_sib) * 0.6:
                continue  # 电影库里混进来的剧集（01.mkv…），跳过
            show = _movie_show(parts, counts, subdirs, stems)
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
                entries[key] = {"rel": rel_out, "url_rel": rel, "show": show,
                                "season": 0, "ep": 0, "title": etype, "_score": 1000,
                                "_spec": "extra", "extra": True}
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
            entries[key] = {"rel": rel_out, "url_rel": rel, "show": show,
                            "season": 0, "ep": 0, "title": "", "_score": sc, "_spec": spec}
            continue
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
        entries[key] = {"rel": nm.tv_relpath(show, season, ep, title), "url_rel": rel,
                        "show": show, "season": season, "ep": ep, "title": title}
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


def _write_direct(target_base, items, is_movie, alist_path="", existing=None):
    """直接写媒体库：清洗目录名 + nfo + strm（nfo 先写，避免 Emby 先扫到 strm 建条目）。
    existing: {url: [rel,...]}，用于同 URL 去重（多个目录指向同一个文件时只写一份）。

    返回 (ok, skip, errs, samples, dirs, dedup)。
    """
    ok, skip, errs, samples = [], [], 0, []
    seen = {}
    for u, rels in (existing or {}).items():
        for r in rels:
            seen.setdefault(u, r)
    dedup = 0
    by_top = {}
    for key, item in items:
        parts = [p for p in item["rel"].split("/") if p]
        if not parts:
            continue
        by_top.setdefault(parts[0], []).append((key, item))
    dirs = []
    for top in list(by_top):
        kept = []
        for key, item in by_top[top]:
            url = _stream_url(item["url_rel"], alist_path)
            if url in seen:
                dedup += 1
                continue
            seen[url] = item["rel"]
            kept.append((key, item))
        if not kept:
            dirs.append(target_base.rstrip("/") + "/" + stage.clean_dir_name(top))
            by_top.pop(top)
        else:
            by_top[top] = kept

    def _allow_overwrite():
        try:
            import settings
            return settings.get_bool("NFO_OVERWRITE")
        except Exception:
            return False

    def flush(batch):
        """写入一批 nfo/strm。

        默认（NFO_OVERWRITE=0）保持原有语义：已存在就 SKIP。
        开启后改为「内容比较后再写」：用 base64 + cmp 精确比较现有文件与期望内容，
        相同则 SAME（不动），不同则覆盖（UPD），这样 STREAM_BASE 变更、TMDB 元数据
        补齐都会收敛到新内容。所有路径仍经 realpath 前缀校验与 shlex.quote 转义。
        """
        nonlocal errs
        if not batch:
            return
        import base64
        lines = []
        skipped = set()
        root_real = os.path.realpath(target_base)
        allow_update = _allow_overwrite()
        for i, (kind, dst, data, _key) in enumerate(batch):
            dst_real = os.path.realpath(dst)
            # 修：所有写入目标必须落在目标媒体库内，阻断 ../ 路径穿越
            if dst_real != root_real and not dst_real.startswith(root_real + os.sep):
                errs += 1
                skipped.add(i)
                if len(samples) < 5:
                    samples.append("越界路径已拒绝: " + dst[:100])
                continue
            d = _SQ(os.path.dirname(dst))
            p = _SQ(dst)
            tp = _SQ(dst + ".chase_tmp")
            b64 = _SQ(base64.b64encode(data.encode("utf-8")).decode())
            # 临时文件 + 原子替换：写入中途失败不会留下半截 nfo/strm
            write = ("if printf '%%s' %s | base64 -d > %s && mv -f %s %s; "
                     "then echo OK%d; else rm -f %s; echo ERR%d; fi"
                     % (b64, tp, tp, p, i, tp, i))
            if allow_update:
                branch = ("if printf '%%s' %s | base64 -d > %s && mv -f %s %s; "
                          "then echo UPD%d; else rm -f %s; echo ERR%d; fi"
                          % (b64, tp, tp, p, i, tp, i))
            else:
                branch = "echo SKIP%d" % i
            lines.append(
                "mkdir -p %s; "
                "if [ ! -e %s ]; then %s; "
                "elif printf '%%s' %s | base64 -d | cmp -s - %s; then echo SAME%d; "
                "else %s; fi"
                % (d, p, write, b64, p, i, branch))
        if not lines:
            return
        _code, out, _err = exec_script("\n".join(lines), timeout=600)
        for i, (kind, dst, _data, key) in enumerate(batch):
            if i in skipped:
                continue
            done = ("OK%d" % i) in out or ("UPD%d" % i) in out
            unchanged = ("SAME%d" % i) in out or ("SKIP%d" % i) in out
            if done:
                if kind == "strm":
                    ok.append(key)
            elif unchanged:
                if kind == "strm":
                    skip.append(key)
            else:
                errs += 1
                if len(samples) < 5:
                    samples.append(dst[:100])

    for top, its in by_top.items():
        clean = stage.clean_dir_name(top)
        if not clean:
            errs += len(its)
            if len(samples) < 5:
                samples.append(("目录名清洗失败: " + top)[:100])
            continue
        base = target_base.rstrip("/") + "/" + clean
        dirs.append(base)
        seasons = sorted({int(it.get("season") or 0) for _k, it in its} - {0})
        todo = []
        for rel, text in stage.nfo_files(clean, is_movie, seasons, target_base=base):
            todo.append(("nfo", os.path.join(base, *rel.split("/")), text, None))
        for key, item in its:
            parts = [p for p in item["rel"].split("/") if p]
            todo.append(("strm", os.path.join(base, *parts[1:]),
                         _stream_url(item["url_rel"], alist_path) + "\n", key))
        batch, size = [], 0
        for entry in todo:
            batch.append(entry)
            size += len(entry[2]) + 120
            if len(batch) >= 120 or size > 60000:
                flush(batch)
                batch, size = [], 0
        flush(batch)
    return ok, skip, errs, samples, dirs, dedup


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


def run_folder(db_path, fid, forced=False, job_id=None):
    """同步一个影视目录（按 fid 互斥；不同目录可并发，由任务中心控制并发度）。"""
    if not _claim_fid(fid):
        return {"ok": False, "msg": "该目录已有同步在跑"}
    with _active_guard:
        _state["running"] = True
        _state["current"] = str(fid)
    try:
        return _run_folder(db_path, fid, forced, job_id=job_id)
    finally:
        _release_fid(fid)


def _run_folder(db_path, fid, forced=False, job_id=None):
    """目录同步主体。

    安全性约定：
    - 最外层 try/finally：无论成功/失败/提前返回，数据库连接只关闭一次、任务状态必定落盘；
    - 部分扫描（文件上限截断 / 子目录失败 / 分页异常 / 超时）绝不覆盖已有完整快照；
    - 只有确认写入成功或确认已存在的条目才进入快照；
    - 根目录读取失败 / 超时由 walk 抛异常，进入 failed 分支，不会误判为「源目录为空」。
    """
    conn = None
    log_id = None
    res = {"new": 0, "skipped": 0, "errors": 0, "unresolved": 0, "total": 0, "details": []}
    status = "failed"
    cancelled_exc = None
    try:
        try:
            conn = _db(db_path)
            conn.execute("PRAGMA busy_timeout=10000")
            f = conn.execute("SELECT * FROM folders WHERE id=?", (fid,)).fetchone()
            if not f:
                res["msg"] = "目录不存在"
                status = "missing"
                return {"ok": False, "msg": "目录不存在"}
            f = dict(f)
            conn.execute("UPDATE folders SET last_sync=? WHERE id=?", (now(), fid))
            conn.commit()
            cur = conn.execute("INSERT INTO folder_logs(folder_id,alist_path,started_at,status) "
                               "VALUES(?,?,?, 'running')", (fid, f["alist_path"], now()))
            log_id = cur.lastrowid
            conn.commit()
            _job_check_cancel(job_id)
            _job_progress(job_id, message="扫描源目录 %s" % f["alist_path"], stage="scan")
            client = Alist()
            scan = None
            last_exc = None
            for attempt in range(2):
                try:
                    scan = client.walk(f["alist_path"],
                                       on_log=lambda m: print("[folder]", m, flush=True))
                    break
                except Exception as exc:  # alist 偶发列目录失败，等 20s 重试一次
                    last_exc = exc
                    if attempt == 0:
                        time.sleep(20)
                        client = Alist()
            if scan is None:
                raise last_exc
            files = list(scan)
            scan_complete = bool(getattr(scan, "complete", True))
            problems = []
            if getattr(scan, "truncated", False):
                problems.append("达到扫描文件上限（已读 %d 个）" % len(files))
            failed_dirs = getattr(scan, "failed_dirs", None) or []
            if failed_dirs:
                problems.append("%d 个目录读取失败（如 %s）"
                                % (len(failed_dirs), str(failed_dirs[0])[:80]))
            if getattr(scan, "error", ""):
                problems.append(str(scan.error)[:160])
            res["details"].append(
                "扫描: 目录 %s 个 / 文件 %s 个 / 耗时 %ss / 完整=%s"
                % (getattr(scan, "scanned_dirs", "-"),
                   getattr(scan, "scanned_files", len(files)),
                   getattr(scan, "elapsed_seconds", "-"), scan_complete))
            if problems:
                res["details"].append("! 本次扫描不完整，保留上次完整快照: " + "；".join(problems))
            _job_check_cancel(job_id)
            _job_progress(job_id, message="解析并写入 %d 个文件" % len(files),
                          current=0, total=len(files), stage="write")

            if not files:
                if not scan_complete:
                    status = "partial"
                    res["errors"] = max(1, res["errors"])
                else:
                    status = "empty"
                    res["details"].append("源目录为空（Alist 中不存在或没有视频）")
            else:
                is_movie = "电影" in f["library"]
                entries, dupes, unresolved = _parse_files(files, is_movie)
                snap = _snapshot(conn, fid)
                res.update(total=len(entries), unresolved=unresolved)
                new_items = [(k, v) for k, v in entries.items() if k not in snap]
                dirs = []
                ok, skip, errs = [], [], 0
                if stage.STAGE_ENABLED:  # 旧暂存模式（默认关闭，兜底用）
                    base = stage.stage_base(fid)
                    stage.reset(base)
                    ok, skip, errs, samples = stage.write_local(
                        base, new_items, lambda rel: _stream_url(rel, f["alist_path"]))
                    if ok:
                        moved, pfailed = stage.promote(f, entries, ok, base)
                        if pfailed:
                            errs += len(pfailed)
                            res["details"].append(f"! {len(pfailed)} 个文件搬运失败，保留在暂存区")
                        ok = [k for k in ok if k in moved]
                else:  # 直接写库：清洗名 + nfo + strm（existing 用于同 URL 去重）
                    if is_movie:
                        keep_items, unmatched = [], []
                        _cache = {}
                        for k, v in new_items:
                            s = v.get("show") or ""
                            if s not in _cache:
                                _cache[s] = _tmdb_ok(s)
                            (keep_items if _cache[s] else unmatched).append((k, v))
                        if unmatched:
                            _write_direct(PENDING_LIB, unmatched, True, f["alist_path"])
                            _grp = {}
                            for k, v in unmatched:
                                _grp.setdefault(v["show"], []).append(v)
                            for s, vs in _grp.items():
                                _files = [{"rel": x["rel"], "url_rel": x["url_rel"]} for x in vs]
                                conn.execute(
                                    "INSERT INTO pending_movies(name,kind,alist_path,files,note,created_at,updated_at,target)"
                                    " VALUES(?,?,?,?,?,?,?,?)",
                                    (s, "unmatched", f["alist_path"], json.dumps(_files, ensure_ascii=False),
                                     "auto", now(), now(), f["target_path"]))
                            conn.commit()
                            res["details"].append("未匹配 %d 部：已移入未匹配区，不加入 Emby" % len(_grp))
                        new_items = keep_items
                    existing = _scan_urls(f["target_path"])
                    ok, skip, errs, samples, dirs, dedup = _write_direct(
                        f["target_path"], new_items, is_movie, f["alist_path"],
                        existing=existing)
                    _invalidate_url_index(f["target_path"])
                    if dedup:
                        res["details"].append(f"同 URL 去重 {dedup} 个文件")
                res["new"], res["errors"] = len(ok), errs
                res["skipped"] = len(entries) - len(ok)
                if samples:
                    res["details"].append("写入失败示例: " + "; ".join(samples))
                if unresolved:
                    res["details"].append(f"! {unresolved} 个文件无法识别集数，已跳过")
                added = {}
                for k in ok:
                    s = entries[k]["show"]
                    added[s] = added.get(s, 0) + 1
                for s, c in sorted(added.items(), key=lambda x: (-x[1], x[0]))[:100]:
                    res["details"].append(f"+ {s} ({c})")
                if scan_complete:
                    # 仅完整扫描才允许推进全量快照
                    kept = (snap & set(entries)) | set(ok) | set(skip)
                    conn.execute("INSERT OR REPLACE INTO folder_snapshots(folder_id,value) VALUES(?,?)",
                                 (fid, json.dumps(sorted(kept))))
                    status = "completed" if errs == 0 else "completed_with_errors"
                else:
                    # 部分扫描：写入已确认的新文件，但保留旧快照，等待下次完整扫描
                    status = "completed_with_errors" if errs else "partial"
                if res["new"] > 0 or (dirs and not scan_complete):
                    if dirs:
                        _spawn_bg("emby_after_write", _after_write,
                                  {"target_path": f["target_path"], "dirs": dirs,
                                   "is_movie": is_movie},
                                  dedup_key="emby_after_write:%s" % f["target_path"],
                                  paths=[f["target_path"]])
                    else:
                        _spawn_bg("emby_refresh", _refresh, {"names": sorted(added)[:40]},
                                  dedup_key="emby_refresh:%d" % fid)
        except Exception as exc:
            if type(exc).__name__ == "TaskCancelled":
                status = "cancelled"
                res["details"].append("已取消")
                cancelled_exc = exc
            else:
                status = "failed"
                res["errors"] = max(1, res["errors"])
                res["details"].append("失败: %s" % exc)
                print("[folder] error:", exc, flush=True)
                print(traceback.format_exc(), flush=True)
        if conn is not None and log_id is not None:
            try:
                conn.execute("UPDATE folder_logs SET finished_at=?,status=?,new_count=?,skip_count=?,"
                             "error_count=?,details=? WHERE id=?",
                             (now(), status, res["new"], res["skipped"], res["errors"],
                              json.dumps(res["details"], ensure_ascii=False)[:4000], log_id))
                if status.startswith("completed"):
                    last_msg = "完成: +%d 新增, %d 跳过" % (res["new"], res["skipped"])
                else:
                    last_msg = (res["details"][-1] if res["details"] else status)
                conn.execute("UPDATE folders SET last_sync=?, last_msg=?, last_new=? WHERE id=?",
                             (now(), last_msg[:300], res["new"], fid))
                conn.commit()
            except Exception as exc:
                print("[folder] 写任务状态失败:", exc, flush=True)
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
    """把影视同步相关处理器注册到任务中心。"""
    def _folder_job(p, j):
        out = run_folder(p.get("db_path"), int(p.get("fid")), bool(p.get("forced")),
                         job_id=j.get("id"))
        st = out.get("status") if isinstance(out, dict) else None
        return {"ok": bool(out.get("ok", True)) and st not in ("failed", "missing"),
                "msg": st or out.get("msg") or "", "data": out}

    tm.register("folder_sync", _folder_job)
    tm.register("emby_after_write", lambda p, j: _after_write(p) or {"ok": True})
    tm.register("emby_refresh", lambda p, j: _refresh(p) or {"ok": True})


def submit_folder(db_path, fid, forced=False):
    """提交一个目录同步任务到任务中心；未初始化时返回 None。"""
    try:
        import task_manager
        tm = task_manager.get()
        if tm is None:
            return None
        return tm.submit("folder_sync", {"db_path": db_path, "fid": int(fid),
                                         "forced": bool(forced)},
                         dedup_key="folder:%d" % int(fid),
                         paths=folder_paths(db_path, fid))
    except Exception:
        return None


def scheduler_loop(db_path):
    while True:
        time.sleep(60)
        try:
            conn = _db(db_path)
            rows = conn.execute("SELECT id,last_sync,interval_min FROM folders WHERE enabled=1").fetchall()
            conn.close()
            if not rows:
                continue
            # 到点的目录都提交到任务中心（同一目录 dedup，不会重复入队）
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
                got = submit_folder(db_path, r["id"])
                if got is None:
                    run_folder(db_path, r["id"])
        except Exception:
            time.sleep(120)

# -*- coding: utf-8 -*-
"""数据库备份、校验与离线恢复工具。

- 备份使用 SQLite 在线 backup API（WAL 下也能得到一致副本），默认保留最近 N 份。
- 校验会执行 PRAGMA quick_check 并核对关键表是否存在。
- 恢复必须在服务停止（无进程写库）后执行：先校验备份，再把当前库另存为
  pre-restore-*.db，最后原子替换并做完整性检查。

命令行：
    python db_backup.py --list
    python db_backup.py --backup [--keep 5]
    python db_backup.py --verify backups/chase-xxx.db
    python db_backup.py --restore backups/chase-xxx.db --yes
"""
import argparse
import os
import shutil
import sqlite3
import sys
from datetime import datetime, timedelta, timezone

CN_TZ = timezone(timedelta(hours=8))
DEFAULT_DB = os.environ.get("DB_PATH", "/data/chase.db")
REQUIRED_TABLES = ("shows", "folders", "settings")


def _now_tag():
    return datetime.now(CN_TZ).strftime("%Y%m%d-%H%M%S")


def backup_dir(db_path):
    return os.path.join(os.path.dirname(os.path.abspath(db_path)), "backups")


def backup_db(db_path, keep=5, prefix="chase"):
    """在线备份数据库，返回备份文件路径；数据库不存在/为空时返回 None。"""
    if not db_path or not os.path.exists(db_path) or os.path.getsize(db_path) == 0:
        return None
    d = backup_dir(db_path)
    os.makedirs(d, exist_ok=True)
    dst = os.path.join(d, "%s-%s.db" % (prefix, _now_tag()))
    # 同秒内多次备份时追加序号，避免覆盖
    n = 2
    while os.path.exists(dst):
        dst = os.path.join(d, "%s-%s-%d.db" % (prefix, _now_tag(), n))
        n += 1
    src = sqlite3.connect(db_path, timeout=30)
    out = sqlite3.connect(dst)
    try:
        src.backup(out)
    finally:
        out.close()
        src.close()
    try:
        keep = max(1, int(keep))
    except (TypeError, ValueError):
        keep = 5
    files = sorted(f for f in os.listdir(d)
                   if f.startswith(prefix + "-") and f.endswith(".db")
                   and not f.startswith("pre-restore-"))
    for old in files[:-keep]:
        try:
            os.remove(os.path.join(d, old))
        except OSError:
            pass
    return dst


def list_backups(db_path, prefix="chase"):
    d = backup_dir(db_path)
    if not os.path.isdir(d):
        return []
    out = []
    for f in os.listdir(d):
        if not f.endswith(".db"):
            continue
        p = os.path.join(d, f)
        try:
            st = os.stat(p)
        except OSError:
            continue
        out.append({
            "name": f,
            "path": p,
            "size": st.st_size,
            "mtime": datetime.fromtimestamp(st.st_mtime, CN_TZ).strftime("%Y-%m-%d %H:%M:%S"),
            "_ts": st.st_mtime,
        })
    out.sort(key=lambda x: x["_ts"], reverse=True)
    for x in out:
        x.pop("_ts", None)
    return out


def verify_db(path, required_tables=REQUIRED_TABLES):
    """校验 SQLite 文件可打开、通过 quick_check 且包含关键表。"""
    res = {"ok": False, "path": path, "size": 0, "detail": "", "tables": []}
    if not path or not os.path.isfile(path):
        res["detail"] = "文件不存在"
        return res
    res["size"] = os.path.getsize(path)
    if res["size"] == 0:
        res["detail"] = "文件为空"
        return res
    try:
        conn = sqlite3.connect("file:%s?mode=ro" % path.replace("?", "%3f"), uri=True, timeout=10)
        try:
            chk = conn.execute("PRAGMA quick_check").fetchone()
            tables = [r[0] for r in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'")]
            res["tables"] = sorted(tables)
            missing = [t for t in required_tables if t not in tables]
            if not chk or str(chk[0]).lower() != "ok":
                res["detail"] = "quick_check 失败: %s" % (chk[0] if chk else "无结果")
            elif missing:
                res["detail"] = "缺少关键表: %s" % ", ".join(missing)
            else:
                res["ok"] = True
                res["detail"] = "ok"
        finally:
            conn.close()
    except Exception as exc:
        res["detail"] = "打开/检查失败: %s" % exc
    return res


def restore_db(db_path, backup_path, yes=False):
    """离线恢复：校验备份 → 留存当前库现场副本 → 原子替换 → 完整性检查。

    需要调用方保证没有进程正在写 db_path（例如先停容器）。
    """
    if not yes:
        return {"ok": False, "detail": "恢复会覆盖当前数据库，需要显式 --yes 确认"}
    v = verify_db(backup_path)
    if not v.get("ok"):
        return {"ok": False, "detail": "备份校验失败: %s" % v.get("detail")}
    if os.path.abspath(backup_path) == os.path.abspath(db_path):
        return {"ok": False, "detail": "备份文件与目标数据库相同"}
    pre = None
    if os.path.exists(db_path) and os.path.getsize(db_path) > 0:
        pre = backup_db(db_path, keep=1, prefix="pre-restore")
    d = os.path.dirname(os.path.abspath(db_path))
    os.makedirs(d, exist_ok=True)
    tmp = db_path + ".restore_tmp"
    shutil.copyfile(backup_path, tmp)
    # 删除可能残留的 WAL/SHM，避免旧日志叠加到恢复后的主库
    for suffix in ("-wal", "-shm"):
        try:
            os.remove(db_path + suffix)
        except OSError:
            pass
    os.replace(tmp, db_path)
    after = verify_db(db_path)
    return {"ok": bool(after.get("ok")), "detail": after.get("detail"),
            "backup": backup_path, "pre_restore": pre, "db": db_path}


def main(argv=None):
    ap = argparse.ArgumentParser(description="Chase-Drama 数据库备份 / 校验 / 恢复")
    ap.add_argument("--db", default=DEFAULT_DB, help="数据库路径（默认 $DB_PATH）")
    ap.add_argument("--list", action="store_true", help="列出备份")
    ap.add_argument("--backup", action="store_true", help="立即备份")
    ap.add_argument("--keep", type=int, default=5, help="保留最近几份备份")
    ap.add_argument("--verify", metavar="FILE", help="校验指定备份文件")
    ap.add_argument("--restore", metavar="FILE", help="用指定备份恢复（需 --yes，先停服务）")
    ap.add_argument("--yes", action="store_true", help="确认执行恢复")
    args = ap.parse_args(argv)
    if args.list:
        rows = list_backups(args.db)
        if not rows:
            print("没有备份")
        for r in rows:
            print("%s  %8.1f KB  %s" % (r["name"], r["size"] / 1024.0, r["mtime"]))
        return 0
    if args.backup:
        out = backup_db(args.db, keep=args.keep)
        print("已备份: %s" % out if out else "数据库不存在或为空")
        return 0 if out else 1
    if args.verify:
        r = verify_db(args.verify)
        print(("OK: " if r["ok"] else "FAIL: ") + r["detail"])
        return 0 if r["ok"] else 1
    if args.restore:
        r = restore_db(args.db, args.restore, yes=args.yes)
        print(("恢复成功: " if r["ok"] else "恢复失败: ") + str(r.get("detail")))
        if r.get("pre_restore"):
            print("恢复前现场副本: %s" % r["pre_restore"])
        return 0 if r["ok"] else 1
    ap.print_help()
    return 0


if __name__ == "__main__":
    sys.exit(main())

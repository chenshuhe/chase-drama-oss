# -*- coding: utf-8 -*-
"""目标写入器：Alist（STRM+NFO）与本地目录 direct（仅 sidecar NFO）。

- AlistStrmWriter：保持原有 Alist 输出路径、文件名、URL 格式与去重语义不变。
- LocalDirectWriter：只写 movie.nfo / tvshow.nfo / season.nfo，绝不复制、移动、
  重命名、删除或改写原视频，也绝不生成 .strm。
- 所有本地写入都经过 realpath 前缀校验与临时文件原子替换；默认不覆盖用户已有 NFO，
  开启覆盖时也只覆盖 manifest 证明由本程序生成的文件。
"""
import base64
import os
import posixpath
import re

import stage
from sources.base import now_str


def _within(root_real, path_real):
    try:
        return os.path.commonpath([root_real, path_real]) == root_real
    except (ValueError, OSError):
        return False


def _norm_abs(path):
    return os.path.normpath(os.path.abspath(path))


class ArtifactManifest:
    """记录本程序生成的 NFO/STRM，仅用于保护用户已有文件。"""

    def __init__(self, conn, source_id):
        self.conn = conn
        self.source_id = int(source_id or 0)

    def is_generated(self, artifact_path):
        if self.conn is None:
            return False
        try:
            row = self.conn.execute(
                "SELECT 1 FROM media_source_artifacts WHERE source_id=? AND artifact_path=?",
                (self.source_id, _norm_abs(artifact_path))).fetchone()
            return bool(row)
        except Exception:
            return False

    def record(self, artifact_path, kind="nfo", source_path=""):
        if self.conn is None:
            return
        try:
            ts = now_str()
            self.conn.execute(
                "INSERT INTO media_source_artifacts(source_id,artifact_path,source_path,kind,"
                "created_at,updated_at) VALUES(?,?,?,?,?,?) "
                "ON CONFLICT(source_id, artifact_path) DO UPDATE SET "
                "source_path=excluded.source_path, kind=excluded.kind, updated_at=excluded.updated_at",
                (self.source_id, _norm_abs(artifact_path), str(source_path or ""), kind, ts, ts))
        except Exception:
            pass


def atomic_write_text(root_real, dst, text):
    """在 root_real 内原子写入文本（临时文件 + os.replace），返回 (ok, err)。"""
    dst_abs = _norm_abs(dst)
    parent = os.path.dirname(dst_abs)
    if not os.path.isdir(parent):
        return False, "目标目录不存在: %s" % parent
    parent_real = os.path.realpath(parent)
    if not _within(root_real, parent_real):
        return False, "越界路径已拒绝: %s" % dst
    if os.path.lexists(dst_abs):
        dst_real = os.path.realpath(dst_abs)
        if not _within(root_real, dst_real):
            return False, "越界路径已拒绝: %s" % dst
        if not os.path.isfile(dst_abs):
            return False, "目标不是普通文件: %s" % dst
    tmp = dst_abs + ".chase_tmp"
    try:
        with open(tmp, "w", encoding="utf-8", newline="\n") as f:
            f.write(text)
            f.flush()
        os.replace(tmp, dst_abs)
        return True, ""
    except Exception as exc:
        try:
            if os.path.exists(tmp):
                os.remove(tmp)
        except OSError:
            pass
        return False, str(exc)


class AlistStrmWriter:
    """Alist → STRM + NFO 写入器（逻辑与旧 _write_direct 完全一致，参数化依赖以便测试）。"""

    def __init__(self, target_base, alist_path="", existing=None, exec_fn=None,
                 stream_url_fn=None, allow_overwrite_fn=None, clean_fn=None,
                 nfo_fn=None, artifact_sink=None):
        self.target_base = target_base
        self.alist_path = alist_path or ""
        self.existing = existing
        self.exec_fn = exec_fn or (lambda script, timeout=600: (1, "", "exec unavailable"))
        self.stream_url_fn = stream_url_fn or (lambda rel: rel)
        self.clean_fn = clean_fn or stage.clean_dir_name
        self.nfo_fn = nfo_fn or stage.nfo_files
        self.allow_overwrite_fn = allow_overwrite_fn or (lambda: False)
        self.artifact_sink = artifact_sink

    def write(self, items, is_movie):
        """返回 (ok, skip, errs, samples, dirs, dedup)。"""
        ok, skip, errs, samples = [], [], 0, []
        target_base = self.target_base
        seen = {}
        for u, rels in (self.existing or {}).items():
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
                url = self.stream_url_fn(item["url_rel"])
                if url in seen:
                    dedup += 1
                    continue
                seen[url] = item["rel"]
                kept.append((key, item))
            if not kept:
                dirs.append(target_base.rstrip("/") + "/" + self.clean_fn(top))
                by_top.pop(top)
            else:
                by_top[top] = kept

        def flush(batch):
            nonlocal errs
            if not batch:
                return
            lines = []
            skipped = set()
            root_real = os.path.realpath(target_base)
            allow_update = bool(self.allow_overwrite_fn())
            for i, (kind, dst, data, _key) in enumerate(batch):
                dst_real = os.path.realpath(dst)
                if dst_real != root_real and not dst_real.startswith(root_real + os.sep):
                    errs += 1
                    skipped.add(i)
                    if len(samples) < 5:
                        samples.append("越界路径已拒绝: " + dst[:100])
                    continue
                d = _sq(os.path.dirname(dst))
                p = _sq(dst)
                tp = _sq(dst + ".chase_tmp")
                b64 = _sq(base64.b64encode(data.encode("utf-8")).decode())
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
            _code, out, _err = self.exec_fn("\n".join(lines), timeout=600)
            for i, (kind, dst, _data, key) in enumerate(batch):
                if i in skipped:
                    continue
                done = ("OK%d" % i) in out or ("UPD%d" % i) in out
                unchanged = ("SAME%d" % i) in out or ("SKIP%d" % i) in out
                if done:
                    if kind == "strm":
                        ok.append(key)
                    if self.artifact_sink:
                        try:
                            self.artifact_sink(kind, dst)
                        except Exception:
                            pass
                elif unchanged:
                    if kind == "strm":
                        skip.append(key)
                else:
                    errs += 1
                    if len(samples) < 5:
                        samples.append(dst[:100])

        for top, its in by_top.items():
            clean = self.clean_fn(top)
            if not clean:
                errs += len(its)
                if len(samples) < 5:
                    samples.append(("目录名清洗失败: " + top)[:100])
                continue
            base = target_base.rstrip("/") + "/" + clean
            dirs.append(base)
            seasons = sorted({int(it.get("season") or 0) for _k, it in its} - {0})
            todo = []
            for rel, text in self.nfo_fn(clean, is_movie, seasons, target_base=base):
                todo.append(("nfo", os.path.join(base, *rel.split("/")), text, None))
            for key, item in its:
                parts = [p for p in item["rel"].split("/") if p]
                todo.append(("strm", os.path.join(base, *parts[1:]),
                             self.stream_url_fn(item["url_rel"]) + "\n", key))
            batch, size = [], 0
            for entry in todo:
                batch.append(entry)
                size += len(entry[2]) + 120
                if len(batch) >= 120 or size > 60000:
                    flush(batch)
                    batch, size = [], 0
            flush(batch)
        return ok, skip, errs, samples, dirs, dedup


def _sq(s):
    import shlex
    return shlex.quote(str(s))


_SEASON_DIR_RE = re.compile(r"(?i)^(?:season\s*\d{1,2}|s\d{1,2}|第\s*\d{1,2}\s*季|全\s*\d{1,2}\s*季)$")
_SEASON_NO_RE = re.compile(r"(?i)(?:season\s*(\d{1,2})|s(\d{1,2})|第\s*(\d{1,2})\s*季)")


def _season_number_from_rel(rel):
    m = _SEASON_NO_RE.search(rel or "")
    if not m:
        return None
    for g in m.groups():
        if g is not None:
            try:
                return int(g)
            except ValueError:
                return None
    return None


class LocalDirectWriter:
    """本地目录 direct 模式：原视频不动，只按配置写 sidecar NFO。"""

    def __init__(self, source_config, root_real, conn=None, source_id=0,
                 overwrite_fn=None, nfo_fn=None, clean_fn=None):
        self.config = dict(source_config or {})
        self.root_real = os.path.realpath(root_real)
        self.source_id = int(source_id or self.config.get("id") or 0)
        self.conn = conn
        self.manifest = ArtifactManifest(conn, self.source_id)
        if overwrite_fn is None:
            def _overwrite():
                try:
                    import settings
                    return settings.get_bool("NFO_OVERWRITE")
                except Exception:
                    return False
            overwrite_fn = _overwrite
        self.overwrite_fn = overwrite_fn
        self.nfo_fn = nfo_fn or stage.nfo_files
        self.clean_fn = clean_fn or stage.clean_dir_name

    # ------------------------------------------------------------ 目录推导
    @staticmethod
    def _movie_dir_rel(item):
        rel = str(item.get("source_rel") or item.get("url_rel") or "").replace("\\", "/")
        d = posixpath.dirname(rel)
        return d

    @staticmethod
    def _is_season_dir(name):
        return bool(_SEASON_DIR_RE.match(str(name or "")))

    @staticmethod
    def _tv_dirs(item):
        """从真实文件相对路径推导 (show_rel, season_rel)。"""
        rel = str(item.get("source_rel") or item.get("url_rel") or "").replace("\\", "/")
        ep_dir = posixpath.dirname(rel)
        base = posixpath.basename(ep_dir)
        if base and _SEASON_DIR_RE.match(base):
            show_rel = posixpath.dirname(ep_dir)
            return show_rel, ep_dir
        return ep_dir, ""

    def _abs(self, rel):
        return os.path.join(self.root_real, *[p for p in rel.split("/") if p])

    def _write_one(self, rel, text, kind, item_rels, state):
        dst = self._abs(rel)
        try:
            dst_real_parent = os.path.realpath(os.path.dirname(dst))
        except Exception:
            dst_real_parent = ""
        if not _within(self.root_real, dst_real_parent) or not os.path.isdir(os.path.dirname(dst)):
            state["errors"].append((rel, "目标目录不在来源根目录内或不存在"))
            return False
        new_bytes = text.encode("utf-8")
        if os.path.lexists(dst):
            try:
                if os.path.isfile(dst):
                    with open(dst, "rb") as f:
                        old = f.read()
                else:
                    old = None
            except OSError as exc:
                state["errors"].append((rel, "读取已有 NFO 失败: %s" % exc))
                return False
            if old == new_bytes:
                state["skipped"].append(dst)
                return True
            if not self.overwrite_fn():
                state["skipped"].append(dst)
                return True
            if old is None or not self.manifest.is_generated(dst):
                state["protected"].append(dst)
                return True
            ok, err = atomic_write_text(self.root_real, dst, text)
            if ok:
                self.manifest.record(dst, kind="nfo", source_path=(item_rels[0] if item_rels else ""))
                state["updated"].append(dst)
                return True
            state["errors"].append((rel, err))
            return False
        ok, err = atomic_write_text(self.root_real, dst, text)
        if ok:
            self.manifest.record(dst, kind="nfo", source_path=(item_rels[0] if item_rels else ""))
            state["written"].append(dst)
            return True
        state["errors"].append((rel, err))
        return False

    # ------------------------------------------------------------ 主入口
    def write(self, items, is_movie):
        """items: [(key, entry_dict)]；返回写入统计 dict（不移动/删除任何原视频）。"""
        state = {
            "written": [], "updated": [], "skipped": [], "protected": [],
            "errors": [], "dirs": set(), "changed_dirs": set(),
            "failed_source_rels": set(),
        }
        if not items:
            return state
        # 按 show 分组（同一剧一次性生成 tvshow/season nfo）
        groups = {}
        order = []
        for key, item in items:
            show = str(item.get("show") or "").strip()
            if not show:
                continue
            if is_movie:
                gkey = ("movie", show, self._movie_dir_rel(item))
            else:
                show_rel, _season_rel = self._tv_dirs(item)
                gkey = ("tv", show, show_rel)
            if gkey not in groups:
                groups[gkey] = []
                order.append(gkey)
            groups[gkey].append((key, item))

        root_movie_groups = sum(1 for g in order if g[0] == "movie" and g[2] == "")
        for gkey in order:
            its = groups[gkey]
            show = gkey[1]
            clean = self.clean_fn(show) or stage.clean_dir_name(show) or show
            src_rels = [str(it.get("source_rel") or it.get("url_rel") or "") for _k, it in its]
            try:
                if is_movie:
                    dir_rel = self._movie_dir_rel(its[0][1])
                    if not dir_rel:
                        if root_movie_groups > 1:
                            state["errors"].append((
                                "", "来源根目录下存在多部电影，请将每部电影放入独立目录后再同步: %s"
                                % src_rels[0]))
                            state["failed_source_rels"].update(src_rels)
                            continue
                    target_base = self._abs(dir_rel) if dir_rel else self.root_real
                    nfo_list = self.nfo_fn(clean, True, [], target_base=target_base)
                    dirs_for_emby = {dir_rel}
                else:
                    dir_pairs = [self._tv_dirs(it) for _k, it in its]
                    show_rel = dir_pairs[0][0]
                    seasons = sorted({int(it.get("season") or 0) for _k, it in its} - {0})
                    target_base = self._abs(show_rel) if show_rel else self.root_real
                    nfo_list = self.nfo_fn(clean, False, seasons, target_base=target_base)
                    season_by_no = {}
                    for (show_rel_i, season_rel_i), (_k, it) in zip(dir_pairs, its):
                        sn = int(it.get("season") or 0)
                        if season_rel_i:
                            season_by_no.setdefault(sn, season_rel_i)
                    dirs_for_emby = {show_rel} | {s for s in season_by_no.values()}
                wrote_before = len(state["written"]) + len(state["updated"])
                grp_ok = True
                for nrel, text in nfo_list:
                    nrel = str(nrel).replace("\\", "/")
                    if nrel == "movie.nfo":
                        out_rel = posixpath.join(gkey[2], "movie.nfo") if is_movie else nrel
                    elif nrel == "tvshow.nfo":
                        out_rel = posixpath.join(show_rel, "tvshow.nfo")
                    elif nrel.endswith("season.nfo"):
                        sn = _season_number_from_rel(nrel)
                        season_rel = season_by_no.get(sn) if sn is not None else None
                        if not season_rel:
                            # 没有独立季目录时不写 season.nfo，避免污染剧根目录
                            state["skipped"].append(self._abs(posixpath.join(show_rel, "season.nfo")))
                            continue
                        out_rel = posixpath.join(season_rel, "season.nfo")
                    elif is_movie:
                        out_rel = posixpath.join(gkey[2], posixpath.basename(nrel))
                    else:
                        out_rel = posixpath.join(show_rel, nrel)
                    ok = self._write_one(out_rel, text, "nfo", src_rels, state)
                    if not ok:
                        grp_ok = False
                if not grp_ok:
                    state["failed_source_rels"].update(src_rels)
                else:
                    state["dirs"].update(dirs_for_emby)
                    if len(state["written"]) + len(state["updated"]) > wrote_before:
                        state["changed_dirs"].update(dirs_for_emby)
            except Exception as exc:
                state["errors"].append((show, str(exc)))
                state["failed_source_rels"].update(src_rels)
        state["dirs"] = sorted(state["dirs"])
        state["changed_dirs"] = sorted(state["changed_dirs"])
        return state

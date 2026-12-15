# -*- coding: utf-8 -*-
"""影视同步的暂存/清洗/补信息/入库阶段。

暂存区在宿主机 /home/csh/dsh/strm-staging（容器内挂载为 /staging）：
  1) folders.run_folder 把新增 strm 直接写进 <STAGE_ROOT>/<folder_id>/<剧名>/...
  2) stage.promote()：清洗文件夹名 -> 生成 nfo（TMDB 标题/年份/简介/id）->
     打包 tar 经 Docker API 解到 Emby 的媒体目录（同名目录自动合并）-> 删暂存
  3) 后台给新条目补 TMDB 主页/简介/海报（Emby API 直写）
"""
import base64
import os
import re
import shlex
import shutil
import tarfile
import threading
import urllib.parse

import naming_lib as nm
from core import exec_script, put_archive

STAGE_ROOT = os.environ.get("STAGE_ROOT", "/staging")
# 默认关闭：直接写媒体库（见 folders._write_direct）；确需暂存模式时设 STAGE_ENABLED=1
STAGE_ENABLED = os.environ.get("STAGE_ENABLED", "0").strip().lower() in ("1", "true", "yes", "on")


def sq(x):
    # 统一用标准库做 shell 转义，避免自写引号规则出现遗漏
    return shlex.quote(str(x))


def reset(base):
    shutil.rmtree(base, ignore_errors=True)


def stage_base(fid):
    return os.path.join(STAGE_ROOT, str(fid))


_SEASON_RANGE = re.compile(
    r"\s*[（(]?\s*(?:第\s*)?\d{1,3}\s*(?:[-~—－至]\s*\d{1,3}\s*)?季\s*[)）]?\s*$"
    r"|\s*[（(]?\s*全\s*\d{1,3}\s*季\s*[)）]?\s*$"
    r"|\s*S\d{1,2}\s*[-~—]\s*S?\d{1,2}\s*$"
    r"|\s*[（(]?\s*Season\s*\d{1,2}\s*[)）]?\s*$", re.I)


def _initial(ch):
    """返回汉字的拼音首字母（大写），失败返回空串。"""
    try:  # 容器内已 vendored pypinyin；缺失时降级为不剥离
        from pypinyin import lazy_pinyin, Style
        r = lazy_pinyin(ch, style=Style.FIRST_LETTER)
        return (r[0][:1] or "").upper() if r else ""
    except Exception:
        return ""


def _strip_sort_letter(n):
    """开头的排序字母与后一个汉字的拼音首字母一致时才剥离（M明天→M=ming 剥；X战警→X≠zhan 不剥）。"""
    m = re.match(r"^([A-Za-z])[.\s·_-]*([\u3400-\u9fff])", n)
    if m and _initial(m.group(2)) == m.group(1).upper():
        return n[len(m.group(1)):].lstrip(".·_- \u3000")
    return n


def base_title(n):
    """去掉「1-10季」「全12季」「S01-S03」这类多季后缀，得到基础名。"""
    t = _SEASON_RANGE.sub("", n).strip()
    return t or n


def clean_dir_name(name):
    n = nm.clean_show_name(name or "")
    n = nm.clean_title(n).strip()
    n = _strip_sort_letter(n)
    n = base_title(n)
    n = re.sub(r"\s{2,}", " ", n).strip(" ._-")
    # 修：原来在清洗结果为空时兜底返回「未经过滤的原值」，
    # 使 name='..' 之类的输入可经 /api/pending/rename 写出媒体库（路径穿越）。
    return n


def _xml(t):
    return (str(t or "").replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;"))


def write_local(base, items, url_of):
    """把 items 写成 <base>/<rel> 的 strm 文件（本地文件系统）。"""
    ok, skip, errs, samples = [], [], 0, []
    os.makedirs(base, exist_ok=True)
    for key, item in items:
        rel = item["rel"]
        path = os.path.join(base, rel)
        try:
            if os.path.exists(path):
                skip.append(key)
                continue
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, "w", encoding="utf-8") as f:
                f.write(url_of(item["url_rel"]) + "\n")
            ok.append(key)
        except Exception as exc:
            errs += 1
            if len(samples) < 5:
                samples.append(f"{rel}: {exc}")
    return ok, skip, errs, samples


def _nfo_text(tag, title, year="", plot="", tmdb_id=None, season=None):
    parts = ['<?xml version="1.0" encoding="utf-8" standalone="yes"?>', f"<{tag}>"]
    if season is not None:
        parts.append(f"  <seasonnumber>{season}</seasonnumber>")
    if title:
        parts.append(f"  <title>{_xml(title)}</title>")
    if year:
        parts.append(f"  <year>{year}</year>")
    if plot:
        parts.append(f"  <plot>{_xml(plot)}</plot>")
    if tmdb_id:
        parts.append(f'  <uniqueid type="tmdb" default="true">{tmdb_id}</uniqueid>')
    parts.append(f"</{tag}>")
    return "\n".join(parts) + "\n"


def _nfo_settled(target_base, rel, require_tmdb=True):
    """目标 nfo 已就位且（按要求）含 tmdb id，且未开启覆盖更新时，无需再查 TMDB。"""
    if not target_base:
        return False
    try:
        import settings
        if settings.get_bool("NFO_OVERWRITE"):
            return False
    except Exception:
        pass
    try:
        with open(os.path.join(target_base, *rel.split("/")), encoding="utf-8") as f:
            head = f.read(8192)
    except Exception:
        return False
    return ("<uniqueid" in head) if require_tmdb else True


def _read_tmdb_id(target_base, rel):
    """从已存在的 tvshow.nfo 里读出 tmdb id，避免为了查季信息再搜一次剧名。"""
    try:
        with open(os.path.join(target_base, *rel.split("/")), encoding="utf-8") as f:
            m = re.search(r"<uniqueid[^>]*>\s*(\d+)\s*</uniqueid>", f.read(8192))
        return int(m.group(1)) if m else None
    except Exception:
        return None


def nfo_files(clean, is_movie, seasons=(), target_base=None):
    """生成 nfo 内容 [(相对路径, 文本)]；TMDB 拿不到时仍写基础 nfo。

    target_base：直接写库时传入目标剧集目录，用于短路——已存在且完整的 nfo
    不再重复查 TMDB（开启 NFO_OVERWRITE 时仍全量生成，交由内容比较决定是否更新）。
    暂存模式（write_nfo）不传，保持原行为。
    """
    import metadata as M
    files = []
    title = base_title(clean) if not is_movie else clean
    if is_movie:
        if _nfo_settled(target_base, "movie.nfo"):
            return files
        try:
            hit = M.search_series(title, kind="movie") or {}
        except Exception:
            hit = {}
        files.append(("movie.nfo", _nfo_text(
            "movie", title, (hit.get("release_date") or "")[:4],
            hit.get("overview") or "", hit.get("id"))))
        return files
    tv_rel = "tvshow.nfo"
    tid = None
    if _nfo_settled(target_base, tv_rel):
        tid = _read_tmdb_id(target_base, tv_rel)
    else:
        try:
            hit = M.search_series(title, kind="tv") or {}
        except Exception:
            hit = {}
        tid = hit.get("id")
        files.append((tv_rel, _nfo_text(
            "tvshow", title, (hit.get("first_air_date") or "")[:4],
            hit.get("overview") or "", tid)))
    if tid:
        for sn in sorted({int(s) for s in seasons if s and str(s).isdigit()}):
            srel = f"Season {sn:02d}/season.nfo"
            if _nfo_settled(target_base, srel, require_tmdb=False):
                continue
            try:
                data = M.season_full(tid, sn) or {}
            except Exception:
                continue
            if data.get("overview") or data.get("name"):
                files.append((srel, _nfo_text("season", data.get("name") or "", "",
                                              data.get("overview") or "", None, sn)))
    return files


def _season_dirs(src_dir):
    out = []
    try:
        for d in os.listdir(src_dir):
            m = re.match(r"^Season\s+(\d{1,2})$", d)
            if m:
                out.append(int(m.group(1)))
    except Exception:
        pass
    return out


def write_nfo(src_dir, clean, is_movie):
    """（暂存模式兼容）在 src_dir 里写 nfo。"""
    for rel, text in nfo_files(clean, is_movie, _season_dirs(src_dir)):
        path = os.path.join(src_dir, rel)
        try:
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, "w", encoding="utf-8") as f:
                f.write(text)
        except Exception:
            continue


def _upload_dir(src_dir, dst_dir, clean, timeout=600):
    """逐文件 base64 写入 Emby 容器（tar/archive API 对 loop 挂载不可用）。"""
    lines, size = [], 0
    for root, _dirs, files in os.walk(src_dir):
        for fn in files:
            full = os.path.join(root, fn)
            rel = os.path.relpath(full, src_dir)
            target = os.path.join(dst_dir, clean, rel)
            with open(full, "rb") as f:
                b64 = base64.b64encode(f.read()).decode()
            line = (f"mkdir -p {sq(os.path.dirname(target))}; "
                    f"printf '%s' '{b64}' | base64 -d > {sq(target)}")
            lines.append(line)
            size += len(line) + 1
            if size > 50000:
                code, _o, err = exec_script("\n".join(lines), timeout=timeout)
                if code != 0:
                    return False, err
                lines, size = [], 0
    if lines:
        code, _o, err = exec_script("\n".join(lines), timeout=timeout)
        if code != 0:
            return False, err
    return True, ""


def _enrich_moved(names, is_movie):
    """搬到 Emby 目录后补元数据/海报。"""
    import enrich
    import metadata as M
    try:
        token, uid = enrich.login()
        if not token:
            return
        meta = M.EmbyMeta(token=token, uid=uid)
        for name in names:
            try:
                kind = "Movie" if is_movie else "Series"
                q = urllib.parse.quote(name)
                d = meta.get_json(f"/emby/Users/{uid}/Items?Recursive=true&SearchTerm={q}"
                                  f"&IncludeItemTypes={kind}"
                                  f"&Fields=Overview,ProductionYear,ImageTags,Path&Limit=10") or {}
                items = [i for i in d.get("Items") or []
                         if (i.get("Name") or "").strip() == name.strip()]
                if not items:
                    continue
                it = items[0]
                if is_movie:
                    # 用完整 DTO 合并写回（Emby 不接受局部字段，update_item 会 400）
                    enrich.enrich_movie(meta, uid, it)
                else:
                    enrich.enrich_one(meta, uid, it, with_episodes=True)
            except Exception:
                pass
    except Exception:
        pass


def promote(f, entries, ok_keys, base):
    """暂存 -> 清洗名称 + 生成 nfo -> 解包进 Emby 媒体目录；返回 (moved, failed)。"""
    is_movie = "电影" in f["library"]
    by_top = {}
    for k in ok_keys:
        by_top.setdefault(entries[k]["rel"].split("/")[0], []).append(k)
    moved, failed = set(), []
    for top, keys in by_top.items():
        src = os.path.join(base, top)
        clean = clean_dir_name(top)
        if not clean:
            failed.extend(keys)
            shutil.rmtree(src, ignore_errors=True)
            continue
        write_nfo(src, clean, is_movie)
        dst = f["target_path"]
        try:
            okmove, errmsg = _upload_dir(src, dst, clean)
        except Exception as exc:
            okmove, errmsg = False, str(exc)
        if okmove:
            moved.update(keys)
        else:
            failed.extend(keys)
            print("[stage] promote fail:", top, str(errmsg)[:200], flush=True)
        shutil.rmtree(src, ignore_errors=True)
    try:
        os.rmdir(base)
    except OSError:
        pass
    if moved:
        names = sorted({entries[k]["show"] for k in moved})
        threading.Thread(target=_enrich_moved, args=(names, is_movie), daemon=True).start()
    return moved, failed

# -*- coding: utf-8 -*-
"""按 TMDB + 目录结构整理每集名称：重命名 strm，并更新 Emby 分集标题/简介。"""
import os
import re
import threading
import time

import core
import enrich
import metadata as M
import naming
import naming_lib

_lock = threading.Lock()
_EP_RE = re.compile(r"^[Ss](\d{1,2})[\s._-]*[Ee](\d{1,4})$")
_EP_ANY = re.compile(r"[Ss](\d{1,2})[\s._-]*[Ee](\d{1,4})")
_NORM = re.compile(r"[^0-9A-Za-z\u4e00-\u9fff]+")
_DATE_PREFIX = re.compile(r"^(?:\d{8}|\d{4}[\s._-]\d{1,2}[\s._-]\d{1,2})[\s._-]*")
_QUALITY = re.compile(r"[\s._-]*(?:4K|1080P|2160P|60FPS|HDR|SDR)[\s._-]*$", re.I)
_PH_NAME = re.compile(r"^第\s*\d+\s*集$")


def _planame(name):
    return bool(_PH_NAME.match((name or "").strip()))


def _q(s):
    return "'" + str(s).replace("'", "'\\''") + "'"


def _apply_display_names(em, series_id, mapping=None):
    """把 Emby 分集 Name 改成只有标题（不带「剧名 - SxxEyy - 」前缀）。

    直接按分集 Path 里的文件名推导，避免索引号对不上时漏改。
    """
    if not em.uid:
        return 0
    n = 0
    for ep in em.episodes(series_id):
        # 已被 TMDB 补过简介、且名字不是占位「第 N 集」的分集保留 TMDB 标题
        if ep.get("Overview") and not _planame(ep.get("Name")):
            continue
        path = ep.get("Path") or ""
        base = os.path.basename(path)
        stem = naming.strip_ext(base) if base else ""
        want = naming.episode_title(stem) if stem else None
        if not want:
            want = mapping.get((int(ep.get("ParentIndexNumber") or 0),
                                int(ep.get("IndexNumber") or 0))) if mapping else None
        if want:
            want = naming.clean_text(want) or want
        if not want or want == ep.get("Name"):
            continue
        cur = em.get_json(f"/emby/Users/{em.uid}/Items/{ep['Id']}") or {}
        if not cur:
            continue
        cur["Id"] = ep["Id"]
        cur["Name"] = want
        if em.update_item(ep["Id"], cur):
            n += 1
    return n


def _chunks(lines, max_bytes=12000, max_lines=40):
    cur, size = [], 0
    for ln in lines:
        b = len(ln.encode()) + 1
        if cur and (size + b > max_bytes or len(cur) >= max_lines):
            yield cur
            cur, size = [], 0
        cur.append(ln)
        size += b
    if cur:
        yield cur


_DATE_FULL = re.compile(r"^(\d{4})[\s._-]?(\d{1,2})[\s._-]?(\d{1,2})(?!\d)(.*)$")
_CN_NUM = re.compile(r"第([一二三四五六七八九十百]+)(?=[期集话回])")
_CN_DIGIT = {"一": 1, "二": 2, "三": 3, "四": 4, "五": 5, "六": 6, "七": 7, "八": 8, "九": 9}


def cn2int(s):
    if not s:
        return None
    if s == "十":
        return 10
    total, section = 0, 0
    for ch in s:
        if ch == "百":
            total += (section or 1) * 100
            section = 0
        elif ch == "十":
            total += (section or 1) * 10
            section = 0
        elif ch in _CN_DIGIT:
            section = _CN_DIGIT[ch]
        else:
            return None
    return total + section


def _clean_src_title(t):
    t = (t or "").strip()
    t = _QUALITY.sub("", t).strip(" -_.")
    # 日期统一成 YYYYMMDD- 开头：2026 10 10 第一期上 → 20261010-第一期上
    m = _DATE_FULL.match(t)
    if m:
        y, mo, d, rest = m.group(1), int(m.group(2)), int(m.group(3)), m.group(4)
        if 1 <= mo <= 12 and 1 <= d <= 31:
            rest = rest.strip(" -_.")
            t = f"{y}{mo:02d}{d:02d}" + (f"-{rest}" if rest else "")
    else:
        t = re.sub(r"[\s._-]+", " ", t).strip()
    # 中文期数统一成阿拉伯数字：第一期上 → 第1期上
    def _repl(mm):
        n = cn2int(mm.group(1))
        return f"第{n}" if n else mm.group(0)
    t = _CN_NUM.sub(_repl, t)
    return t


def _norm_key(t):
    return _NORM.sub("", (t or "").lower())


def _split_ep(fname):
    """从文件名解析 (season, ep, 原标题)。优先用文件名里显式的 SxxExx。"""
    stem = naming.strip_ext(fname)
    segs = [s.strip() for s in stem.split(" - ")]
    for i, seg in enumerate(segs):
        m = _EP_RE.match(seg)
        if m:
            title = " - ".join(segs[i + 1:]) or " - ".join(segs[:i]) or stem
            return int(m.group(1)), int(m.group(2)), title
    m = _EP_ANY.search(stem)
    if m:
        return int(m.group(1)), int(m.group(2)), stem
    return None, None, stem


def _series_tmdb(em, uid, sid, name):
    if sid:
        it = em.get_json(f"/emby/Users/{uid}/Items/{sid}?Fields=ProviderIds,Name,Path") or {}
        tid = (it.get("ProviderIds") or {}).get("Tmdb")
        if tid:
            return str(tid)
    try:
        tv = M.search_series(naming.clean_text(naming_lib.clean_show_name(name)))
    except Exception:
        tv = None
    return str(tv.get("id")) if tv else None


def tidy_show(show, root, log=print):
    if not _lock.acquire(blocking=False):
        log("名称整理正在进行中，跳过")
        return {"renamed": 0, "skipped": 0, "busy": True}
    try:
        name = show["name"]
        show_dir = f"{root}/{naming.sanitize(name)}"
        rc, out, err = core.exec_script(
            f"find {_q(show_dir)} -path {_q(show_dir + '/.trash')} -prune -o "
            f"-name '*.strm' -print", timeout=120)
        if rc != 0:
            raise RuntimeError(f"读取目录失败: {(err or out)[:200]}")
        files = [ln for ln in out.splitlines() if ln.strip().endswith(".strm")]
        if not files:
            return {"renamed": 0, "skipped": 0}

        token, uid = enrich.login()
        em = M.EmbyMeta(token=token, uid=uid)
        sid = show.get("emby_id")
        tv_id = _series_tmdb(em, uid, sid, name)

        items = []
        for path in files:
            rel = path[len(show_dir) + 1:]
            parts = rel.split("/")
            season_dir = parts[-2] if len(parts) >= 2 else ""
            sn, ep, title = _split_ep(parts[-1])
            if ep is None:
                info = naming_lib.parse_existing(parts[0] if len(parts) > 1 else name, season_dir, parts[-1])
                sn, ep, title = int(info.get("season") or 1), info.get("episode"), info.get("title")
            if ep is None:
                continue
            items.append({"path": path, "dir": os.path.dirname(path), "sn": int(sn), "ep": int(ep),
                          "title": title or f"第{ep:02d}集"})

        by_season = {}
        for it in items:
            by_season.setdefault(it["sn"], []).append(it)
        tmdb_eps = {}
        if tv_id:
            for sn in by_season:
                if sn <= 0:
                    continue
                try:
                    sd = M.season_full(tv_id, sn)
                except Exception:
                    sd = {}
                tmdb_eps[sn] = {int(e.get("episode_number") or 0): e for e in (sd.get("episodes") or [])}

        moves, skipped = [], 0
        for it in items:
            sn, ep = it["sn"], it["ep"]
            tm = tmdb_eps.get(sn) or {}
            # TMDB 该季集数与本地数量一致时才采用 TMDB 标题（避免综艺期数错配）
            use_tmdb = len(tm) == len(by_season.get(sn) or [])
            src = tm.get(ep) if use_tmdb else None
            if src and src.get("name") and not _planame(src["name"]):
                title = src["name"]
            else:
                title = _clean_src_title(it["title"])
            title = naming.clean_text(title) or f"第{ep:02d}集"
            if not title.isdigit():
                it["display"] = title
            else:
                it["display"] = f"第{int(title):02d}集"
            new_fname = f"{name} - S{sn:02d}E{ep:02d} - {naming.sanitize(title)[:60]}.strm"
            target = os.path.join(it["dir"], new_fname)
            if target == it["path"]:
                skipped += 1
                it["final"] = it["path"]
                continue
            moves.append((it["path"], target))
            it["final"] = target

        renamed = 0
        lines = []
        for i, (src, tgt) in enumerate(moves):
            lines.append(f"if [ -e {_q(tgt)} ]; then echo SKIP{i}; "
                         f"elif mv -- {_q(src)} {_q(tgt)}; then echo OK{i}; else echo ERR{i}; fi")
            # 同集的 .nfo（TMDB 未收录时按文件名补的名称）跟着一起改名
            lines.append(f"if [ -e {_q(src + '.nfo')} ] && [ -e {_q(tgt)} ]; "
                         f"then mv -- {_q(src + '.nfo')} {_q(tgt + '.nfo')}; fi")
        for chunk in _chunks(lines):
            rc, out, err = core.exec_script("\n".join(chunk), timeout=120)
            if rc != 0:
                log(f"重命名批次失败: {(err or out)[:150]}")
                continue
            renamed += out.count("OK")

        # 去重：同季同集且标题规范化相同，才认为重复（保留 TMDB 标题那个）
        groups = {}
        for it in items:
            groups.setdefault((it["sn"], it["ep"], _norm_key(it["title"])), []).append(it)
        # 去重移除的文件放到库目录外的隐藏目录，避免被 Emby 扫成重复剧集
        trash_root = f"{os.path.dirname(root)}/.tidy_trash_{time.strftime('%Y%m%d_%H%M')}/{os.path.basename(root)}"
        drop_lines, dropped = [], 0
        for key, lst in groups.items():
            if len(lst) < 2:
                continue
            lst.sort(key=lambda x: (len(os.path.basename(x["final"])), x["final"]))
            for it in lst[1:]:
                rel = it["final"][len(root) + 1:]
                drop_lines.append(f"mkdir -p {_q(os.path.join(trash_root, os.path.dirname(rel)))} && "
                                  f"mv -- {_q(it['final'])} {_q(os.path.join(trash_root, rel))}")
                dropped += 1
        for chunk in _chunks(drop_lines, max_lines=10):
            rc2, out2, err2 = core.exec_script("\n".join(chunk), timeout=120)
            if rc2 != 0:
                log(f"去重批次失败: {(err2 or out2)[:150]}")

        if (renamed or dropped) and sid:
            try:
                # core.Emby 构造函数不接受任何参数，token 由 api() 内部登录取得
                core.Emby().refresh_series(sid)
            except Exception as exc:
                log(f"刷新 Emby 剧集失败: {exc}")
        if tv_id and sid:
            for sn in tmdb_eps:
                try:
                    M.apply_episode_metadata(em, sid, tv_id, sn)
                except Exception:
                    pass
        # Emby 里不要显示「剧名 - S01E01 - 」这种重复前缀，只留每集标题
        if sid:
            try:
                _apply_display_names(em, sid, {(it["sn"], it["ep"]): it.get("display") or it["title"]
                                               for it in items})
            except Exception as exc:
                log(f"分集名称写入失败: {exc}")
        log(f"名称整理：重命名 {renamed}，跳过 {skipped}，去重 {dropped}（共 {len(files)} 集）")
        return {"renamed": renamed, "skipped": skipped, "dropped": dropped, "total": len(files)}
    finally:
        _lock.release()

"""Naming & parsing rules for strm-sync (v2).

Pure functions only, so they can be unit-tested and reused by repair.py.

统一命名层：路径生成（tv_relpath / movie_relpath）以 naming.py 为单一真源，
本模块只做薄适配，保留原有接口签名供 folders.py 调用。
解析类函数（parse_source / parse_existing / clean_show_name 等）是影视同步链路
特有的能力（排序前缀、年份归一、历史 S01E01 错位修复），行为保持不变；
它们依赖的 sanitize() 也保持原实现，不要用 naming.sanitize 替换。
"""
import os
import re

import naming  # 单一真源：路径模板与季集路径生成

MEDIA_EXTS = {
    "mp4", "mkv", "avi", "mov", "wmv", "flv", "webm", "ts", "m4v",
    "rmvb", "rm", "iso", "mpg", "mpeg", "strm",
}

_SORT_PREFIX = re.compile(r"^[A-Za-z][\s\u3000]+")
_TAG = re.compile(r"【[^】]*】")
_CTRL = re.compile(r"[\x00-\x1f\x7f\u200b-\u200f\u2028\u2029\ufeff]")
_ZW = re.compile(r"[\u200b-\u200f\u2028\u2029\ufeff]")
_BAD_FS = re.compile(r'[<>:"/\\|?*]')

_CN_DIGIT = {"零": 0, "〇": 0, "一": 1, "二": 2, "两": 2, "三": 3, "四": 4,
             "五": 5, "六": 6, "七": 7, "八": 8, "九": 9}


def cn_to_int(s: str):
    """Convert a small Chinese numeral (up to 99) to int; None if not a number."""
    s = s.strip()
    if not s:
        return None
    if s.isdigit():
        return int(s)
    if s == "十":
        return 10
    total, cur = 0, 0
    for ch in s:
        if ch in _CN_DIGIT:
            cur = _CN_DIGIT[ch]
        elif ch == "十":
            total += (cur or 1) * 10
            cur = 0
        elif ch == "百":
            total += (cur or 1) * 100
            cur = 0
        else:
            return None
    return total + cur


def strip_media_ext(name: str) -> str:
    """'E01.mkv.strm' -> 'E01'; '第7集.mp4' -> '第7集'."""
    base = (name or "").strip()
    while True:
        root, ext = os.path.splitext(base)
        if ext and ext.lower().lstrip(".") in MEDIA_EXTS:
            base = root
        else:
            break
    return base.strip()


def clean_show_name(name: str) -> str:
    """Strip xiaoya's leading sort prefix: 'S 申医生' -> '申医生'.

    Only strips when a latin letter is followed by whitespace, so real titles
    such as 'X战警' / 'M明天也要上班' are left untouched.
    """
    s = (name or "").strip()
    m = _SORT_PREFIX.match(s)
    if m:
        s = s[m.end():].strip()
    return s or name.strip()


def clean_title(text: str) -> str:
    """Remove media extensions, 【source tags】 and normalize separators."""
    s = strip_media_ext(text)
    s = _TAG.sub(" ", s)
    s = s.replace("_", " ")
    s = re.sub(r"\s+", " ", s)
    s = s.strip(" ._-·|")
    return s


_YEAR_SUFFIX = re.compile(r"[\s\u3000]*[\(（]\s*(?:19|20)\d{2}\s*[\)）]\s*$")
_SPACES = re.compile(r"[\s\u3000]+")


def norm_show_name(name: str) -> str:
    """Comparison key for a show title (ignores sort prefix, year suffix, spaces).

    Source folders get renamed over time ('X 现在就出发 (2023)' -> 'X 现在就出发'),
    but they are the same show; this key lets the sync reuse the existing folder
    instead of creating a second one.
    """
    s = clean_show_name(name)
    s = _YEAR_SUFFIX.sub("", s)
    s = _SPACES.sub("", s)
    return s.strip().lower()


def sanitize(part: str) -> str:
    """解析链路用的清洗（删除非法字符、兜底 unknown），行为刻意保持不变。

    路径生成请用 naming.tv_relpath / naming.movie_relpath，它们走 naming.sanitize
    （替换非法字符为空格、按 UTF-8 字节截断），两条链路因此得到一致的路径。
    """
    s = _BAD_FS.sub("", part or "")
    s = _CTRL.sub("", s)
    s = re.sub(r"\s+", " ", s)
    return s.strip(" .") or "unknown"


def _truncate_bytes(s: str, limit: int) -> str:
    """兼容保留：统一命名层后路径生成不再使用它（改由 naming.sanitize 控制长度）。"""
    if len(s.encode("utf-8")) <= limit:
        return s
    out, n = [], 0
    for ch in s:
        b = len(ch.encode("utf-8"))
        if n + b > limit:
            break
        out.append(ch)
        n += b
    return "".join(out)


def _parse_season_token(text: str):
    """Return season number found in text or None."""
    m = re.search(r"第\s*([0-9]{1,2}|[一二三四五六七八九十两]{1,3})\s*季", text)
    if m:
        v = cn_to_int(m.group(1))
        if v and 0 < v <= 50:
            return v
    m = re.search(r"(?i)\bseason\s*([0-9]{1,2})\b", text)
    if m:
        v = int(m.group(1))
        if 0 < v <= 50:
            return v
    m = re.search(r"(?i)(?:^|[^a-z0-9])s(\d{1,2})(?:[^0-9]|$)", text)
    if m:
        v = int(m.group(1))
        if 0 < v <= 50:
            return v
    return None


def _parse_episode(text: str):
    """Return (episode:int|None, matched_token:str|None).

    Order matters: explicit SxxExx wins, then 第N集/话/期, then E/EP numbers,
    then a leading number.
    """
    s = strip_media_ext(text)
    s = _ZW.sub("", s)

    m = re.search(r"(?i)[Ss](\d{1,2})\s*[._\- ]?\s*[Ee](\d{1,4})", s)
    if m:
        return int(m.group(2)), m.group(0)

    m = re.search(r"第\s*([0-9]{1,4}|[一二三四五六七八九十两]{1,4})\s*[集话回期]", s)
    if m:
        v = cn_to_int(m.group(1))
        if v is not None:
            return v, m.group(0)

    m = re.search(r"(?i)(?:^|[^a-z0-9])e[p]?\s*[._\-]?\s*(\d{1,4})(?!\d)", s)
    if m:
        return int(m.group(1)), m.group(0)

    m = re.search(r"(?i)\bepisode\s*(\d{1,4})", s)
    if m:
        return int(m.group(1)), m.group(0)

    m = re.search(r"^\s*(\d{1,3})(?=\s*(?:[.、:：_\- ]|$))", s)
    if m:
        return int(m.group(1)), m.group(0)

    m = re.search(r"[\[(（]\s*(\d{1,3})\s*[\])）]\s*$", s)
    if m:
        return int(m.group(1)), m.group(0)

    return None, None


def parse_source(show_raw: str, season_dir: str, fname: str) -> dict:
    """Parse one scanned video entry into Emby naming parts.

    Returns {show, season, episode, title, collection}.
    episode is None when it cannot be determined (caller decides fallback).
    """
    # A file already named "Show - S01E02 - title.mkv" must not be re-parsed as
    # S01E01; reuse the existing-naming logic.
    if re.search(r"(?i)\bs\d{1,2}\s*e\d{1,4}\b", fname or ""):
        existing = parse_existing(show_raw, season_dir, fname)
        if existing.get("episode") is not None:
            existing["collection"] = False
            return existing

    show = clean_show_name(show_raw or "")
    season = _parse_season_token(show) or _parse_season_token(season_dir or "") or 1
    # strip season marker from the show title so the series name stays stable
    show = re.sub(r"第\s*([0-9]{1,2}|[一二三四五六七八九十两]{1,3})\s*季", "", show).strip()
    show = sanitize(show)

    stem = strip_media_ext(fname)
    title = clean_title(stem)
    ep, token = _parse_episode(stem)

    collection = bool(re.search(r"(合集|全集|完整版|打包)", stem)) and ep is None

    # If the title is nothing but the episode token ("E07", "07", "第7集"),
    # use a human friendly title instead.
    if ep is not None and token:
        rest = clean_title(stem.replace(token, " ", 1))
        if not rest:
            title = f"第{ep:02d}集"

    if ep is None:
        title = title or "未命名"

    return {
        "show": show,
        "season": season,
        "episode": ep,
        "title": sanitize(title) or "未命名",
        "collection": collection,
    }


def tv_relpath(show: str, season: int, episode: int, title: str, template=None) -> str:
    """统一到 naming.tv_relpath（含 NAME_TEMPLATE、season 0 特辑、字节级截断）。

    settings.apply() 会把设置页的 NAME_TEMPLATE 写回 naming.DEFAULT_TV_TEMPLATE，
    因此本转发自动获得热更新能力，影视同步链路不再使用硬编码路径。
    """
    return naming.tv_relpath(show, season, episode, title, template)


def movie_relpath(show: str, fname: str = "", year=None) -> str:
    """统一到 naming.movie_relpath；保留 fname 位置参数兼容 folders.py 调用。"""
    return naming.movie_relpath(show, fname, year)


_EMBY_EP = re.compile(r"(?i)^S(\d{2})E(\d{1,4})$")


def parse_existing(show_dir: str, season_dir: str, fname: str) -> dict:
    """Re-derive naming parts for a strm file that already uses Emby naming.

    Handles the historical bug where every episode was written as S01E01 but
    the real episode stayed in the title part (`... - S01E01 - 【tag】E07.strm`).
    """
    show = clean_show_name(show_dir)
    season = _parse_season_token(season_dir or "") or 1
    stem = strip_media_ext(fname)
    episodes = []
    m = re.search(r"Season (\d{1,2})", season_dir or "")
    if m:
        season = int(m.group(1))

    segs = stem.split(" - ")
    title_text = stem
    for i, seg in enumerate(segs):
        em = _EMBY_EP.match(seg.strip())
        if em:
            season = int(em.group(1))
            episodes.append(int(em.group(2)))
            title_text = " - ".join(segs[i + 1:]) or " - ".join(segs[:i + 1])
            break

    ep, token = _parse_episode(title_text)
    if ep is None and episodes:
        ep = episodes[0]
    if ep is None:
        ep, token = _parse_episode(stem)
    if episodes and ep is not None and ep == episodes[0]:
        title_text = title_text
    title = clean_title(title_text)
    if token:
        rest = clean_title(title_text.replace(token, " ", 1))
        # "58..", ".." 之类只剩标点的标题没有信息量，统一成"第NN集"
        if not rest or not re.sub(r"[^0-9A-Za-z\u4e00-\u9fff]+", "", rest):
            title = f"第{ep:02d}集" if ep else (title or "未命名")
    return {
        "show": sanitize(show),
        "season": season if 0 < season <= 50 else 1,
        "episode": ep,
        "title": sanitize(title) or f"第{ep:02d}集" if ep else sanitize(title) or "未命名",
    }

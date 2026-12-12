"""剧集命名解析：把网盘里的文件名解析成 (剧名, 季, 集, 标题)。"""
import os
import re
import unicodedata

VIDEO_EXT = {".mp4", ".mkv", ".avi", ".ts", ".m2ts", ".mov", ".wmv", ".flv", ".webm", ".rmvb", ".rm", ".m4v"}
_CTRL = re.compile(r"[\x00-\x1f\x7f\u200b-\u200f\u2028\u2029\ufeff]")
_TAG = re.compile(r"【[^】]*】|\[[^\]]*\]")
_JUNK = re.compile(
    r"防和谐|加群|广告|更多高清|更多剧|www\.|防走丢|资源群|群号", re.I)

# 花絮/加更/彩蛋这类不算正片，归到 Season 00（特辑）里，不混进正片集号
_SPECIAL = re.compile(r"纯享|加更|彩蛋|花絮|先导|特辑|预告|回顾", re.I)
_DUP_SUFFIX = re.compile(r"[\s._-]*[\(（]\d{1,2}[\)）]\s*$")
# 分辨率后缀：同一集不同清晰度（4k/8k/2160p…）不应算成两集
_RES_TAG = re.compile(r"[\s._-]*(?:4k|8k|2160p|1080p|720p|2160P|1080P)\s*$", re.I)
_CN = {"零": 0, "一": 1, "二": 2, "两": 2, "三": 3, "四": 4, "五": 5,
       "六": 6, "七": 7, "八": 8, "九": 9, "十": 10}


def cn_to_int(text: str):
    """把「十二」「二十一」这类中文数字转成 int，失败返回 None。"""
    if not text:
        return None
    if text.isdigit():
        return int(text)
    total, num = 0, 0
    for ch in text:
        if ch in _CN:
            v = _CN[ch]
            if v == 10:
                total += (num or 1) * 10
                num = 0
            else:
                num = num * 10 + v if num and v >= 10 else v
        else:
            return None
    return total + num


def strip_ext(name: str) -> str:
    base, ext = os.path.splitext(name)
    while ext.lower() in VIDEO_EXT or ext.lower() in {".strm", ".nfo", ".srt", ".ass", ".torrent"}:
        name = base
        base, ext = os.path.splitext(name)
    return name


def clean_text(text: str) -> str:
    text = unicodedata.normalize("NFKC", text or "")
    text = _CTRL.sub("", text)
    text = _TAG.sub(" ", text)
    text = text.replace("_", " ").replace(".", " ")
    text = re.sub(r"\s+", " ", text).strip(" -—·|")
    return text


def sanitize(part: str, limit: int = 200) -> str:
    part = _CTRL.sub("", part or "")
    part = re.sub(r'[<>:"/\\|?*\x00-\x1f]', " ", part)
    part = re.sub(r"\s+", " ", part).strip(" .")
    raw = part
    while len(part.encode("utf-8")) > limit and part:
        part = part[:-1]
    return part or raw[:40] or "未命名"


def is_junk(name: str) -> bool:
    return bool(_JUNK.search(strip_ext(name)))


def _dup_norm(name: str) -> str:
    """去掉网盘转存产生的「 (1)/(2)」重复后缀。"""
    return _DUP_SUFFIX.sub("", strip_ext(name)).strip()


def _special_key(title: str) -> str:
    """特辑去重用的键：忽略空格/点/横线等标点差异与分辨率后缀。"""
    key = re.sub(r"[^0-9A-Za-z\u4e00-\u9fff]+", "", title or "").lower()
    return re.sub(r"(?:4k|8k|2160p|1080p|720p)$", "", key)


def _episode_of(text: str):
    """从文本里解析集号，返回 (ep, 标题片段) 或 None。"""
    t = strip_ext(text)
    # SxxExx
    m = re.search(r"[Ss](\d{1,2})\s*[-_. ]?\s*[Ee][Pp]?(\d{1,4})", t)
    if m:
        return int(m.group(2)), t[:m.start()].strip(" -_.")
    # 第N期/上/下
    m = re.search(r"第\s*([0-9]{1,3}|[零一二两三四五六七八九十]{1,4})\s*[期]\s*([上下])?", t)
    if m:
        n = cn_to_int(m.group(1))
        if n:
            ep = (n - 1) * 2 + 1 + (1 if m.group(2) == "下" else 0)
            return ep, t[m.end():].strip(" -_.:：")
    # 第N集/话/回/课
    m = re.search(r"第\s*([0-9]{1,4}|[零一二两三四五六七八九十]{1,4})\s*[集话回期课]", t)
    if m:
        n = cn_to_int(m.group(1))
        if n:
            return n, t[m.end():].strip(" -_.:：")
    # EP01 / E01
    m = re.search(r"(?<![A-Za-z])(?:EP|E)[.\s_-]?(\d{1,4})(?![0-9])", t, re.I)
    if m:
        return int(m.group(1)), t[m.end():].strip(" -_.:：")
    # Episode 3
    m = re.search(r"Episode\s*(\d{1,4})", t, re.I)
    if m:
        return int(m.group(1)), t[m.end():].strip(" -_.:：")
    # 纯数字文件名：01.mkv / 12-4K.mkv（限 1-3 位，避免把年份当集号）
    m = re.match(r"^(\d{1,3})(?:[\s._-]|$)", t)
    if m:
        return int(m.group(1)), t[m.end():].strip(" -_.:：")
    return None


def parse_episode(name: str):
    got = _episode_of(name)
    if got:
        return got
    # 文件名里没有集号时，尝试任何「01」「12」这种两位以上数字
    m = re.search(r"(?<!\d)(\d{2,4})(?!\d)", strip_ext(name))
    if m:
        return int(m.group(1)), strip_ext(name)[m.end():].strip(" -_.:：")
    return None


def parse_season(name: str, parent: str = "") -> int:
    for text in (name, parent):
        m = re.search(r"第\s*([0-9]{1,2}|[一二两三四五六七八九十]{1,3})\s*季", text or "")
        if m:
            n = cn_to_int(m.group(1))
            if n:
                return n
        m = re.search(r"[Ss]eason\s*(\d{1,2})", text or "", re.I)
        if m:
            return int(m.group(1))
    return 1


_DATE_PREFIX = re.compile(r"^(\d{4})\s*[.\-—_ ]\s*(\d{1,2})\s*[.\-—_ ]\s*(\d{1,2})\s*[.\-—_ ]+")


def _compact_date(text: str) -> str:
    """把开头「2026.12.12 / 2026-12-12 / 2026 12 12」统一成「20261212-」。"""
    m = _DATE_PREFIX.match(text)
    if m and 1 <= int(m.group(2)) <= 12 and 1 <= int(m.group(3)) <= 31:
        return "%s%02d%02d-%s" % (m.group(1), int(m.group(2)), int(m.group(3)), text[m.end():])
    return text


_EP_STEM = re.compile(r"\s-\sS\d{2,3}E\d{1,4}\s-\s(.*)$", re.I)


def episode_title(stem: str) -> str:
    """从「剧名 - S04E19 - 20261212-第10期上 音乐…」取「第10期上：音乐…」。"""
    t = (stem or "").strip()
    m = _EP_STEM.search(t)
    if m:
        t = m.group(1)
    elif " - " in t:
        t = t.rsplit(" - ", 1)[-1]
    t = _compact_date(t.strip())
    t = re.sub(r"^\d{8}-", "", t)
    t = re.sub(r"^(第\s*\d+\s*期\s*[上下])\s+", r"\1：", t)
    return t.strip()


def title_of(name: str) -> str:
    text = clean_text(strip_ext(name))
    stripped = _RES_TAG.sub("", text).strip(" -—·|")
    stripped = _compact_date(stripped)
    return stripped or text or "未命名"


DIR_JUNK = re.compile(r"特辑|花絮|预告|先导|彩蛋|回顾|加更|未删减|纯享", re.I)


_SEASON_RANGE = re.compile(r"(\d{1,2})\s*[-~至]\s*(\d{1,2})\s*季")


def _season_in_dirs(rel: str):
    """目录里最深的「第N季/Season N」；没有则用「1-3季」这种范围目录的结束季。"""
    parts = rel.split("/")[:-1]
    found = None
    rng = None
    for part in parts:
        if not part:
            continue
        m = _SEASON_RANGE.search(part)
        if m:
            rng = int(m.group(2))
            found = rng
        n = parse_season(part)
        if n != 1 or re.search(r"第\s*(?:1|一)\s*季|[Ss]eason\s*0?1\b", part or ""):
            found = n
    return found if found is not None else rng


def _dir_junk(rel: str) -> bool:
    return any(DIR_JUNK.search(p) for p in rel.split("/")[:-1])


def _ep_int(fname):
    got = _episode_of(fname)
    return got[0] if got else None


def _parallel_season_map(files):
    """把「同一部剧的多个并行目录」（例如 4K DV / 4K HDR / 60帧 各一份 26 集）
    当成多季：按目录名自然排序映射为 Season 01..N。目录之间集号重合 ≥80% 才算并行。"""
    by_dir = {}
    for rel, size in files:
        fname = rel.rsplit("/", 1)[-1]
        if is_junk(fname) or _dir_junk(rel):
            continue
        ep = _ep_int(fname)
        if ep is None:
            continue
        d = rel.rsplit("/", 1)[0] if "/" in rel else ""
        by_dir.setdefault(d, set()).add(ep)
    cand = {d: eps for d, eps in by_dir.items() if len(eps) >= 4}
    dirs = list(cand)
    parent = {d: d for d in dirs}

    def find(x):
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    for i in range(len(dirs)):
        for j in range(i + 1, len(dirs)):
            a, b = cand[dirs[i]], cand[dirs[j]]
            inter = len(a & b)
            if inter >= 4 and inter >= 0.8 * min(len(a), len(b)):
                ra, rb = find(dirs[i]), find(dirs[j])
                if ra != rb:
                    parent[ra] = rb
    clusters = {}
    for d in dirs:
        clusters.setdefault(find(d), []).append(d)
    mapping = {}
    for members in clusters.values():
        if len(members) < 2:
            continue
        members.sort(key=natural_key)
        for i, d in enumerate(members, 1):
            mapping[d] = i
    return mapping


def parse_files(show_name: str, files):
    """把文件列表解析成 [(season, ep, title, rel_path, size)]。

    - 正片按「第N期上/下」等映射到集号，同集取最大文件；
    - 花絮/加更/彩蛋/特辑/纯享等归到 Season 00，按名字自然排序编号；
    - 集号解析失败的按季顺延；网盘「 (1)/(2)」重复文件按名字去重。
    """
    default_season = parse_season(show_name) or 1
    pmap = _parallel_season_map(files)
    main, special, unknown = [], [], []
    for rel, size in files:
        fname = rel.rsplit("/", 1)[-1]
        if is_junk(fname) or _dir_junk(rel):
            continue
        stem = strip_ext(fname)
        pdir = rel.rsplit("/", 1)[0] if "/" in rel else ""
        season = pmap.get(pdir)
        if season is None:
            season = _season_in_dirs(rel)
        if season is None:
            season = parse_season(fname, rel.rsplit("/", 1)[0] if "/" in rel else "")
        if (season == 1 and default_season != 1
                and pmap.get(pdir) is None and _season_in_dirs(rel) is None):
            season = default_season
        if _SPECIAL.search(stem):
            title = title_of(_dup_norm(fname))
            special.append((_special_key(title), title, rel, size))
            continue
        got = _episode_of(fname)
        if got:
            main.append((season, got[0], title_of(fname), rel, size))
        else:
            unknown.append((season, rel, size))
    # 特辑：同名去重（画质高优先、画质相近再比大小），按名字自然排序编号
    best_sp = {}
    for norm, title, rel, size in special:
        item = (0, 0, title, rel, size)
        best_sp[norm] = _better_item(best_sp.get(norm), item)
    parsed = list(main)
    for i, (norm, item) in enumerate(
            sorted(best_sp.items(), key=lambda kv: natural_key(_special_key(kv[1][2]))), 1):
        parsed.append((0, i, item[2], item[3], item[4]))
    # 未知集号：按季分组，按名字自然排序接在各季最大集号之后
    unknown.sort(key=lambda x: (x[0], natural_key(x[1])))
    max_ep = {}
    for item in parsed:
        max_ep[item[0]] = max(max_ep.get(item[0], 0), item[1])
    for season, rel, size in unknown:
        max_ep[season] = max_ep.get(season, 0) + 1
        parsed.append((season, max_ep[season],
                       title_of(rel.rsplit("/", 1)[-1]), rel, size))
    # 同季同集去重：优先更高画质（分辨率/编码），画质相近再取更大文件
    best = {}
    for item in parsed:
        key = (item[0], item[1])
        best[key] = _better_item(best.get(key), item)
    return sorted(best.values(), key=lambda x: (x[0], x[1]))


def _better_item(cur, item):
    """同集/同名多个候选比较：文件大 10% 以上优先（用户偏好更大的），
    大小相近时再比画质分。"""
    if cur is None:
        return item
    if item[4] > cur[4] * 1.1:
        return item
    if cur[4] > item[4] * 1.1:
        return cur
    try:
        import quality as _q
        cs, ns = _q.score(_q.parse(cur[3])), _q.score(_q.parse(item[3]))
        if ns > cs + 50:
            return item
        if cs > ns + 50:
            return cur
    except Exception:
        pass
    return item if item[4] > cur[4] else cur


def natural_key(text: str):
    return [int(p) if p.isdigit() else p.lower() for p in re.split(r"(\d+)", text)]


DEFAULT_TV_TEMPLATE = os.environ.get(
    "NAME_TEMPLATE", "{show}/Season {season:02d}/{show} - S{season:02d}E{ep:02d} - {title}.strm")


def tv_relpath(show: str, season: int, ep: int, title: str, template: str = None) -> str:
    """按模板生成剧集路径，默认 Show/Season 01/Show - S01E01 - Title.strm（season 0 = 特辑）。"""
    show_dir = sanitize(show)
    season = season if 0 <= season <= 50 else 1
    title = sanitize(title) if title else ""
    if not title or title == "未命名":
        title = ""
    tpl = template or DEFAULT_TV_TEMPLATE
    try:
        path = tpl.format(show=show_dir, season=season, ep=ep, episode=ep, title=title)
    except Exception:
        base = f"{show_dir} - S{season:02d}E{ep:02d}"
        name = f"{base} - {title}" if title else base
        return f"{show_dir}/Season {season:02d}/{sanitize(name, 230)}.strm"
    path = re.sub(r"\s+-\s+\.strm$", ".strm", path)
    path = re.sub(r"\s{2,}", " ", path)
    if not path.lower().endswith(".strm"):
        path += ".strm"
    return path


def movie_relpath(show: str, fname: str = "", year=None) -> str:
    show_dir = sanitize(show)
    if year:
        return f"{show_dir} ({year})/{show_dir} ({year}).strm"
    return f"{show_dir}/{show_dir}.strm"

# ---- 用 TMDB 剧集指南（季/集/播出日期）对齐网盘文件 ----
_DATE_RE = re.compile(r"(20\d{2})[.\-年](\d{1,2})[.\-月](\d{1,2})|(20\d{2})(\d{2})(\d{2})")
_GUIDE_SEASON = re.compile(r"[Ss](\d{1,2})(?!\d)|第\s*(\d{1,2})\s*季")
_QI_RE = re.compile(r"第\s*(\d{1,3})\s*期\s*([上下])?")


def _file_date(text: str):
    m = _DATE_RE.search(text or "")
    if not m:
        return None
    try:
        if m.group(1) is not None:
            y, mo, d = int(m.group(1)), int(m.group(2)), int(m.group(3))
        else:
            y, mo, d = int(m.group(4)), int(m.group(5)), int(m.group(6))
        return "%04d-%02d-%02d" % (y, mo, d)
    except ValueError:
        return None


def _shift_date(day: str, delta: int):
    import datetime as _dt
    try:
        d = _dt.date.fromisoformat(day) + _dt.timedelta(days=delta)
        return d.isoformat()
    except Exception:
        return None


def _file_season(text: str):
    m = _GUIDE_SEASON.search(text or "")
    if not m:
        return None
    try:
        return int(m.group(1) or m.group(2))
    except Exception:
        return None


# 特别篇类型关键词，按「长词优先」排列，避免「还有加更」被「加更」先吞掉。
_SPECIAL_KW = [
    "超前彩蛋", "还有加更", "加更", "花絮特辑", "花絮", "彩蛋", "特辑",
    "纯享", "先导", "预告", "片花", "直播", "名场面", "番外", "未删减",
    "尝鲜", "体验", "特别", "幕后",
]


def _episode_kind(stem: str):
    """从文件名/标题里抽取 (期号N, 上下half, 特别篇typeword)。

    typeword 非空 → 特别篇；否则 half 非空 → 正片；两者都空但 N 有值 → 正片候选。
    """
    m = _QI_RE.search(stem or "")
    n = int(m.group(1)) if m else None
    half = (m.group(2) or "") if m else ""
    tw = ""
    for kw in _SPECIAL_KW:
        if kw in (stem or ""):
            tw = kw
            break
    return n, half, tw


_HALF_STEM_RE = re.compile(r"([上下])(?=$|[：:·\s.．\-_]|纯享|完整|正片|加更|彩蛋)")


def _stem_half(stem: str):
    """特别篇/正片文件名里的「上/下」：先导片上、先导片下、第1期上纯享。"""
    m = _HALF_STEM_RE.search(stem or "")
    return m.group(1) if m else ""


def _pair_score(stem: str, cand, delta: int) -> int:
    """日期已确定，这里按类型/上下/版本做消歧加分。"""
    cs, _ce, cname = cand
    nm = cname or ""
    n, half, tw = _episode_kind(stem)
    fh = half or _stem_half(stem)
    s = 0
    if tw:
        if tw in nm:
            s += 3
        if n and ("第%d期" % n) in nm:
            s += 1
        if cs == 0:
            s += 1
    else:
        if n and ("第%d期" % n) in nm:
            s += 1
        if cs != 0:
            s += 1
    # 上/下：同一天两条先导片最容易被认成同一集，必须区分
    ch = _stem_half(nm)
    if fh:
        if ch == fh:
            s += 4
        elif ch:
            s -= 4
    # 纯享/加更/彩蛋/花絮：同日期多版本按词区分
    for kw in ("纯享", "加更", "彩蛋", "花絮", "未删减"):
        has_f, has_c = (kw in stem), (kw in nm)
        if has_f and has_c:
            s += 2
        elif has_f != has_c:
            s -= 2
    if delta == 0:
        s += 1
    return s


def remap_with_guide(show_name, parsed, guide):
    """按 TMDB 指南把 [(season, ep, title, rel, size)] 的季/集重映射。

    日期是主键；同一天有多个候选时（先导片上下、纯享、加更等），
    用「上/下、纯享/加更、第N期」消歧；仍同分则按文件顺序与候选顺序
    一一对应（即网盘资源的更新/排列顺序）。
    """
    date_idx, qi_idx = {}, {}
    for sn, rows in (guide or {}).items():
        for ep, name, air in rows:
            if air:
                date_idx.setdefault(air, []).append((sn, ep, name))
            m = _QI_RE.search(name or "")
            if m:
                qi_idx.setdefault((int(m.group(1)), m.group(2) or ""), []).append((sn, ep, name))
    matched, dated = 0, 0
    assigned = {}
    by_date = {}
    for i, item in enumerate(parsed):
        d = _file_date(item[3])
        if d:
            dated += 1
            by_date.setdefault(d, []).append(i)
    # 同一播出日：先 0 天精确匹配，再 ±1 天（跨时区/错峰上传）
    for d, idxs in by_date.items():
        for delta in (0, -1, 1):
            k = _shift_date(d, delta)
            cands = date_idx.get(k) or []
            if not cands:
                continue
            pairs = []
            for i in idxs:
                if i in assigned:
                    continue
                item = parsed[i]
                stem = (item[2] or "") or item[3].rsplit("/", 1)[-1]
                n, half, tw = _episode_kind(stem)
                fh = half or _stem_half(stem)
                floor = 3 if (tw or fh) else 1
                for j, c in enumerate(cands):
                    sc = _pair_score(stem, c, delta)
                    # 候选本身不带「上/下」时（如 TMDB 只写「第19集」），
                    # 文件里的 上/下 不构成硬性门槛，避免漏配
                    ch = _stem_half(c[2] or "")
                    _floor = 3 if (tw or (fh and ch)) else 1
                    if sc >= _floor:
                        pairs.append((sc, -i, -j, i, j))
            # 全局贪心：高分先配，同一天的文件各取不同候选
            pairs.sort(reverse=True)
            used = set()
            for _sc, _ni, _nj, i, j in pairs:
                if i in assigned or j in used:
                    continue
                assigned[i] = (cands[j], delta)
                used.add(j)
    out = []
    for i, item in enumerate(parsed):
        season, ep, title, rel, size = item
        if i in assigned:
            cand, _delta = assigned[i]
            out.append((cand[0], cand[1], title, rel, size))
            matched += 1
            continue
        sn = _file_season(rel.rsplit("/", 1)[0]) or _file_season(rel) or season or 1
        stem = (title or "") or (rel.rsplit("/", 1)[-1] if rel else "")
        n, half, tw = _episode_kind(stem)
        target = None
        want = (n, half) if n else None
        if want:
            _cands = list(qi_idx.get(want) or [])
            if not _cands and not half:
                for (qn, qh), c in qi_idx.items():
                    if qn == n:
                        _cands.extend(c)
            if _cands:
                _same = [c for c in _cands if c[0] == sn]
                target = (_same or _cands)[0]
        if target:
            out.append((target[0], target[1], title, rel, size))
            matched += 1
        else:
            out.append((sn, ep, title, rel, size))
    best = {}
    for item in out:
        k = (item[0], item[1])
        best[k] = _better_item(best.get(k), item)
    return sorted(best.values(), key=lambda x: (x[0], x[1])), matched, dated


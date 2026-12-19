# -*- coding: utf-8 -*-
"""TMDB 元数据补全：通过代理查 TMDB，把标题/简介/年份/类型/海报/背景图直接写入 Emby。

不依赖 Emby 的 TMDB 插件（当前 4.9.0.38 无兼容版本），改用 Emby REST API 直接设置字段并上传图片。
"""
import json
import os
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

TMDB_KEY = os.environ.get("TMDB_API_KEY", "")
TMDB_PROXY = os.environ.get("TMDB_PROXY", "")


def tmdb_configured():
    """Return whether a TMDB API key is available for title search."""
    return bool((TMDB_KEY or "").strip())
LANG = "zh-CN"

_opener = None
# 响应体上限：JSON 8 MB、图片 12 MB，避免异常/恶意响应占满内存
MAX_JSON_BYTES = 8 * 1024 * 1024
MAX_IMAGE_BYTES = 12 * 1024 * 1024


def _op():
    global _opener
    if _opener is None:
        proxy = (TMDB_PROXY or "").strip()
        if proxy:
            p = urllib.parse.urlsplit(proxy)
            if p.scheme not in ("http", "https") or not p.hostname or p.username or p.password:
                raise ValueError("TMDB 代理地址不合法（仅支持 http/https，且不能内嵌凭据）")
            handler = urllib.request.ProxyHandler({"http": proxy, "https": proxy})
            _opener = urllib.request.build_opener(handler)
        else:
            _opener = urllib.request.build_opener()
    return _opener


def _safe_url(url):
    """日志用：去掉 query（可能含 api_key）。"""
    try:
        p = urllib.parse.urlsplit(url)
        return "%s://%s%s" % (p.scheme, p.netloc, p.path)
    except Exception:
        return "(url)"


def _log_http_error(name, url, tries, exc):
    try:
        print("[metadata] %s 请求失败 url=%s tries=%d err=%s"
              % (name, _safe_url(url), tries, str(exc)[:160]), flush=True)
    except Exception:
        pass


def _get(url, timeout=25, tries=3):
    """带重试与响应体上限的 JSON GET：TMDB 走代理偶发 SSL EOF / 连接被重置。"""
    last = None
    for i in range(tries):
        req = urllib.request.Request(url, headers={"User-Agent": "chase-drama/1.0"})
        try:
            with _tmdb_sem:
                with _op().open(req, timeout=timeout) as r:
                    raw = r.read(MAX_JSON_BYTES + 1)
            if len(raw) > MAX_JSON_BYTES:
                raise ValueError("TMDB 响应超过 %d 字节上限" % MAX_JSON_BYTES)
            return json.loads(raw.decode("utf-8", "replace"))
        except Exception as exc:
            last = exc
            if i + 1 < tries:
                time.sleep(1.5 * (i + 1))
    _log_http_error("TMDB", url, tries, last)
    raise last


def tmdb(path, **params):
    if not TMDB_KEY:
        return {}
    params["api_key"] = TMDB_KEY
    params.setdefault("language", LANG)
    q = urllib.parse.urlencode({k: v for k, v in params.items() if v is not None})
    return _get(f"https://api.themoviedb.org/3{path}?{q}")


def image_bytes(path, size="w780", tries=3):
    if not path:
        return None
    url = f"https://image.tmdb.org/t/p/{size}{path}"
    last = None
    for i in range(tries):
        req = urllib.request.Request(url, headers={"User-Agent": "chase-drama/1.0"})
        try:
            with _tmdb_sem:
                with _op().open(req, timeout=40) as r:
                    data = r.read(MAX_IMAGE_BYTES + 1)
            if len(data) > MAX_IMAGE_BYTES:
                raise ValueError("TMDB 图片超过 %d 字节上限" % MAX_IMAGE_BYTES)
            return data
        except Exception as exc:
            last = exc
            if i + 1 < tries:
                time.sleep(1.5 * (i + 1))
    _log_http_error("TMDB-Image", url, tries, last)
    raise last


_YEAR_RE = re.compile(r"[(（]\s*(19|20)\d{2}\s*[)）]")


def strip_decor(name):
    """去掉排序前缀（单个字母/字母+空格）、年份括号，得到用于搜索的名字。"""
    n = (name or "").strip()
    n = re.sub(r"^\s*[【\[（(][^】\]）)]*[】\]）)]\s*", "", n)      # 【综艺】现在就出发
    n = re.sub(r"(?<![A-Za-z0-9])(?:4K|8K|1080P?|2160P?|720P|60FPS|50FPS|10bit|HDR10\+?|HDR|SDR|杜比视界)(?![A-Za-z0-9])",
               "", n, flags=re.I)                              # 4K 10bit 60FPS（支持紧贴中文：宠物坟场4K）
    n = re.sub(r"更\s*\d+\s*期.*$", "", n)                      # …更1128期
    n = re.sub(r"^[A-Za-z][\s\u3000]+", "", n)                 # X 现在就出发
    n = re.sub(r"^[A-Za-z](?=[\u3400-\u9fff])", "", n)          # M萌探奇遇记
    n = re.sub(r"^\d{1,2}[\s\u3000]+(?=[\u3400-\u9fff])", "", n)  # 1 100万个约定
    n = _YEAR_RE.sub("", n)
    # ---- 片名清洗增强：防屏蔽分隔符、书名号、后缀杂物、拼音混写
    n = re.sub(r"^\s*(?:No\.?|no\.?|NO\.?)\s*\d+\s*[｜|丨]\s*", "", n)  # No.12｜猛鬼街1
    n = re.sub(r"^\s*(?:No\.?|no\.?)\s*\d+\s*", "", n)                     # No.12猛鬼街1
    n = re.sub(r"(?<=[\u3400-\u9fff])1$", "", n)                             # 黑暗侵袭1 -> 黑暗侵袭
    n = re.sub(r"[《》「」『』]", "", n)
    n = re.sub(r"[丨｜|/]", "", n)
    n = re.sub(r"[·•・]", "", n)
    n = re.sub(r"[（(][^）)]*[）)]", "", n)          # 去掉（台粤英）（修复版）等括号备注
    for w in ("原盘", "正式版", "正式", "高清", "蓝光", "双语", "国粤英", "台粤英", "国语", "粤语",
              "台配", "中字", "中英", "简繁", "未删减", "加长版", "加长", "完整版", "修复版",
              "重制版", "导演剪辑版", "特价版", "DVD", "HDTV", "WEB", "普通话版", "普通话", "国语版", "台语版"):
        n = n.replace(w, "")
    n = re.sub(r"([\u4e00-\u9fff])(?:19|20)\d{2}(?:版|年|正式)?", r"\1", n)   # 崛起2023正式
    n = re.sub(r"(?<=[\u4e00-\u9fff])[A-Za-z]+(?=[\u4e00-\u9fff])", "", n)  # 藏海hua暗chao
    n = re.sub(r"\s*(?:中国|美国|日本|韩国|俄罗斯|英国|法国|德国|印度|泰国)\s*$", "", n)
    n = re.sub(r"\s+", " ", n).strip()
    return n


def year_of(name):
    m = re.search(r"[(（]\s*((?:19|20)\d{2})\s*[)）]", name or "")
    return int(m.group(1)) if m else None


def _norm(s):
    return re.sub(r"[\s\-_·:：!！?？.,，。'\"“”()（）\[\]【】]", "", (s or "").lower())


_SEASON_SUFFIX_RE = re.compile(r"[\s\u3000]*(?:第\s*[0-9一二三四五六七八九十]+\s*季|Season\s*\d+|S\d{1,2})$", re.I)


def search_candidates(name):
    base = strip_decor(name)
    out = []
    for c in (base, _SEASON_SUFFIX_RE.sub("", base), re.sub(r"\s*\d+$", "", base)):
        c = (c or "").strip()
        if c and c not in out:
            out.append(c)
    return out


# ---- TMDB 查询缓存（进程内 TTL）----
# 同步时 stage.nfo_files 会反复用同一剧名/季号查 TMDB；缓存命中即可省掉外部请求。
# 失败（异常）不写缓存，保证临时故障后下次同步仍能重试。
_lookup_cache = {}
_lookup_lock = threading.Lock()
_inflight = {}                      # key -> Event：同一查询只允许一个线程真正请求 TMDB
LOOKUP_TTL = 6 * 3600
# 独立并发上限：最多 4 个 TMDB 请求同时进行，避免多任务并发时把 TMDB 打限流
_tmdb_sem = threading.BoundedSemaphore(4)


def _cached(key, producer, ttl=LOOKUP_TTL):
    """带 single-flight 的 TTL 缓存：同 key 并发查询只执行一次 producer。"""
    while True:
        with _lookup_lock:
            hit = _lookup_cache.get(key)
            if hit and time.time() - hit[0] < ttl:
                return hit[1]
            ev = _inflight.get(key)
            if ev is None:
                ev = threading.Event()
                _inflight[key] = ev
                owner = True
            else:
                owner = False
        if owner:
            try:
                out = producer()
            except BaseException:
                with _lookup_lock:
                    _inflight.pop(key, None)
                ev.set()
                raise
            with _lookup_lock:
                _lookup_cache[key] = (time.time(), out)
                _inflight.pop(key, None)
            ev.set()
            return out
        # 其他线程正在查同一个 key：等它完成；失败/超时则重新竞争
        ev.wait(timeout=30)
        with _lookup_lock:
            hit = _lookup_cache.get(key)
            if hit and time.time() - hit[0] < ttl:
                return hit[1]


def clear_lookup_cache():
    with _lookup_lock:
        _lookup_cache.clear()


def search_series(name, year=None, kind="tv"):
    """返回最匹配的 TMDB 条目 dict 或 None（6 小时进程内缓存）。"""
    return _cached(("search", kind, name, year),
                   lambda: _search_series_uncached(name, year, kind))


def _search_series_uncached(name, year=None, kind="tv"):
    for query in search_candidates(name):
        hit = _search_one(query, year, kind)
        if hit:
            return hit
    return None


def search_tv_list(name, kind="tv", limit=10):
    """搜索候选列表（供手动绑定选择），返回精简字段。"""
    if not tmdb_configured():
        raise RuntimeError("尚未配置 TMDB API Key，请先到设置 → TMDB 元数据填写")
    kind = "movie" if kind == "movie" else "tv"
    for query in search_candidates(name):
        res = tmdb(f"/search/{kind}", query=query)
        items = res.get("results") or []
        if not items:
            continue
        out = []
        for it in items[:limit]:
            out.append({
                "id": it.get("id"),
                "name": it.get("name") or it.get("title") or "",
                "original": it.get("original_name") or it.get("original_title") or "",
                "year": (it.get("first_air_date") or it.get("release_date") or "")[:4],
                "overview": it.get("overview") or "",
                "poster": it.get("poster_path") or "",
                "score": round(float(it.get("vote_average") or 0), 1),
            })
        if out:
            return out
    return []


def _search_one(query, year=None, kind="tv"):
    if not query:
        return None
    try:
        res = tmdb(f"/search/{kind}", query=query)
    except Exception:
        return None
    results = res.get("results") or []
    if not results:
        return None
    want = _norm(query)

    def score(it):
        s = 0.0
        names = [_norm(it.get("name") or it.get("title") or ""),
                 _norm(it.get("original_name") or it.get("original_title") or "")]
        if want in names:
            s += 100
        elif want and any(want in n or n in want for n in names if n):
            s += 60
        if year:
            d = (it.get("first_air_date") or it.get("release_date") or "")[:4]
            if d.isdigit():
                s += max(0, 30 - abs(int(d) - year) * 6)
        s += min(float(it.get("popularity") or 0) / 50.0, 10)
        if (it.get("original_language") or "") in ("zh", "cn"):
            s += 5
        return s

    results.sort(key=score, reverse=True)
    best = results[0]
    if score(best) < 20:
        return None
    return best


def tv_full(tv_id):
    return tmdb(f"/tv/{tv_id}", append_to_response="credits,external_ids")


def series_detail(tv_id):
    """剧集详情（含可选择的季列表）；用于手动匹配时展开选择具体季。"""
    try:
        tid = int(tv_id)
    except (TypeError, ValueError):
        return {}
    if not tid:
        return {}
    return _cached(("series-detail", tid), lambda: _series_detail_uncached(tid))


def _series_detail_uncached(tv_id):
    d = tmdb(f"/tv/{tv_id}")
    if not d or not d.get("id"):
        return {}
    seasons = []
    for s in d.get("seasons") or []:
        sn = s.get("season_number")
        if sn is None:
            continue
        seasons.append({
            "season_number": int(sn),
            "name": s.get("name") or "",
            "episode_count": int(s.get("episode_count") or 0),
            "air_date": s.get("air_date") or "",
            "poster": s.get("poster_path") or "",
        })
    seasons.sort(key=lambda x: x["season_number"])
    return {
        "id": d.get("id"),
        "name": d.get("name") or "",
        "original": d.get("original_name") or "",
        "year": (d.get("first_air_date") or "")[:4],
        "overview": d.get("overview") or "",
        "poster": d.get("poster_path") or "",
        "score": round(float(d.get("vote_average") or 0), 1),
        "seasons": seasons,
        "number_of_seasons": d.get("number_of_seasons"),
    }


def season_full(tv_id, season):
    try:
        key = ("season", int(tv_id), int(season))
    except (TypeError, ValueError):
        return {}
    return _cached(key, lambda: tmdb(f"/tv/{int(tv_id)}/season/{int(season)}"))


def poster_and_fanart(d):
    poster = image_bytes(d.get("poster_path"), "w780")
    fanart = image_bytes(d.get("backdrop_path"), "w1280")
    return poster, fanart


# ------------------------------------------------------------------ Emby
class EmbyMeta:
    """直接通过 Emby REST API 写元数据/图片（不依赖插件）。"""

    def __init__(self, base=None, token=None, uid=None):
        # 修：原来硬编码 localhost:6908 且所有调用点都不传 base，
        # 导致设置页的 EMBY_URL 对元数据补全完全无效。
        if base is None or token is None:
            try:
                import settings
                base = base or (settings.get("EMBY_URL") or "").rstrip("/")
                token = token or (settings.get("EMBY_API_KEY") or "").strip() or None
            except Exception:
                pass
        self.base = (base or "http://127.0.0.1:8096").rstrip("/")
        self.token = token
        self.uid = uid

    # ---- 底层 HTTP（支持二进制上传）
    def raw(self, path, method="GET", data=None, content_type="application/json", timeout=60):
        body = None
        if data is not None:
            body = data if isinstance(data, (bytes, bytearray)) else json.dumps(data).encode()
        req = urllib.request.Request(self.base + path, data=body, method=method)
        req.add_header("X-Emby-Token", self.token or "")
        req.add_header("Content-Type", content_type)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return r.status, r.read()
        except urllib.error.HTTPError as exc:
            return exc.code, exc.read() or b""
        except Exception:
            return 0, b""

    def get_json(self, path, timeout=60):
        st, body = self.raw(path, timeout=timeout)
        try:
            return json.loads(body) if st == 200 else None
        except Exception:
            return None

    def item(self, item_id):
        return self.get_json(f"/emby/Items/{item_id}")

    def update_item(self, item_id, fields):
        st, _ = self.raw(f"/emby/Items/{item_id}", "POST", fields)
        return st in (200, 204)

    def merge_item(self, item_id, patch):
        """取回完整 DTO 后合并字段再回写（Emby 不接受局部字段）。"""
        cur = {}
        if self.uid:
            cur = self.get_json(f"/emby/Users/{self.uid}/Items/{item_id}") or {}
        cur.update(patch)
        cur["Id"] = item_id
        return self.update_item(item_id, cur)

    def upload_image(self, item_id, kind, data, content_type="image/png"):
        # Emby 的图片接口要求 body 是 base64 文本（直接发二进制会报 invalid Base-64）
        if isinstance(data, (bytes, bytearray)):
            data = __import__("base64").b64encode(bytes(data))
        st, _ = self.raw(f"/emby/Items/{item_id}/Images/{kind}", "POST", data, content_type, timeout=90)
        return st in (200, 204)

    def episodes(self, series_id):
        d = self.get_json(f"/emby/Items?ParentId={series_id}&IncludeItemTypes=Episode"
                          f"&Recursive=true&Fields=Path,ParentIndexNumber,IndexNumber&Limit=5000")
        return (d or {}).get("Items") or []


def apply_series_metadata(em, series_id, tv, poster=None, fanart=None):
    """写剧集级字段 + 海报/背景图，返回是否成功。"""
    fields = {
        "Name": tv.get("name") or tv.get("original_name"),
        "OriginalTitle": tv.get("original_name") or tv.get("name"),
        "Overview": tv.get("overview") or "",
        "ProductionYear": int((tv.get("first_air_date") or "0")[:4] or 0) or None,
        "Genres": [g.get("name") for g in (tv.get("genres") or []) if g.get("name")],
        "CommunityRating": tv.get("vote_average"),
        "OfficialRating": tv.get("official_rating") or None,
        "Taglines": [t.get("name") for t in (tv.get("taglines") or []) if t.get("name")][:1],
        "ProviderIds": {"Tmdb": str(tv.get("id"))},
        "PremiereDate": tv.get("first_air_date") or None,
        "Studios": [{"Name": s.get("name")} for s in (tv.get("production_companies") or [])[:3] if s.get("name")],
        "Tags": [k.get("name") for k in (tv.get("keywords", {}).get("results") or [])[:10]] if isinstance(tv.get("keywords"), dict) else None,
    }
    fields = {k: v for k, v in fields.items() if v not in (None, "", [])}
    if fields.get("Genres"):
        fields["GenreItems"] = [{"Name": g} for g in fields["Genres"]]
    ok = em.merge_item(series_id, fields)
    if poster:
        em.upload_image(series_id, "Primary", poster)
    if fanart:
        em.upload_image(series_id, "Backdrop", fanart)
    return ok


_EP_PLACEHOLDER = re.compile(r"^第\s*\d+\s*集$")


def apply_episode_metadata(em, series_id, tv_id, season, poster_fallback=None, episodes=None):
    """按季拉取 TMDB 分集，写入季内每一集的标题/简介/播出日期（可选上传剧照）。"""
    try:
        sd = season_full(tv_id, season)
    except Exception:
        return 0
    tmd = {int(e.get("episode_number") or 0): e for e in (sd.get("episodes") or [])}
    if not tmd:
        return 0
    allowed = None
    if episodes is not None:
        allowed = set()
        for value in episodes:
            try:
                num = int(value)
            except (TypeError, ValueError):
                continue
            if num >= 1:
                allowed.add(num)
    eps = [e for e in em.episodes(series_id)
           if int(e.get("ParentIndexNumber") or 0) == int(season)
           and (allowed is None or int(e.get("IndexNumber") or 0) in allowed)]
    n = 0
    for ep in eps:
        idx = int(ep.get("IndexNumber") or 0)
        src = tmd.get(idx)
        if not src:
            continue
        if em.uid:
            # Emby 的分集只能用「取回完整 DTO 再整体回写」的方式改，局部字段会 400
            cur = em.get_json(f"/emby/Users/{em.uid}/Items/{ep['Id']}") or {}
        else:
            cur = {}
        cur["Id"] = ep["Id"]
        if src.get("name"):
            _local = (cur.get("Name") or ep.get("Name") or "").strip()
            # TMDB 这一集还没填真正标题（只有「第 19 集」占位）时，别把本地
            # 已按文件名补好的名称盖回去。
            if not (_EP_PLACEHOLDER.match(src["name"]) and _local
                    and not _EP_PLACEHOLDER.match(_local)):
                cur["Name"] = src["name"]
        if src.get("overview"):
            cur["Overview"] = src["overview"]
        if src.get("air_date"):
            cur["PremiereDate"] = src["air_date"]
        if src.get("vote_average"):
            cur["CommunityRating"] = src["vote_average"]
        if cur and em.update_item(ep["Id"], cur):
            n += 1
        still = src.get("still_path")
        if still:
            try:
                img = image_bytes(still, "w300")
                if img:
                    em.upload_image(ep["Id"], "Primary", img)
            except Exception:
                pass
    return n


def enrich_series(em, series_id, name, year=None, seasons=None, with_episodes=True):
    """完整流程：搜索 -> 详情 -> 写剧集字段/海报 -> 写分集字段。返回 dict 摘要。"""
    hit = search_series(name, year or year_of(name))
    if not hit:
        return {"ok": False, "error": "TMDB 未找到"}
    tv = tv_full(hit["id"])
    poster, fanart = poster_and_fanart(tv)
    ok = apply_series_metadata(em, series_id, tv, poster, fanart)
    # 修：原来写成 [(生成器表达式)]，得到只含 generator 的列表，
    # 随后 int(s) 必然抛 TypeError（且此函数当前无调用点）。
    seasons = seasons or [s.get("season_number") for s in (tv.get("seasons") or [])
                          if s.get("season_number")]
    n_eps = 0
    if with_episodes:
        for s in seasons:
            if not s or int(s) <= 0:
                continue
            try:
                n_eps += apply_episode_metadata(em, series_id, tv["id"], s)
            except Exception:
                pass
    return {"ok": ok, "tmdb_id": tv.get("id"), "name": tv.get("name"),
            "seasons": list(seasons) if seasons else None, "episodes": n_eps}


def movie_info(name):
    """返回 (year, overview) ；找不到返回 (None, None)。"""
    try:
        hit = search_series(name, kind="movie")
    except Exception:
        hit = None
    if not hit:
        return None, None
    year = (hit.get("release_date") or "")[:4]
    return (int(year) if year.isdigit() else None), hit.get("overview")


def movie_full(mid):
    return tmdb(f"/movie/{int(mid)}", append_to_response="credits,external_ids")

# ---- 剧集指南（TMDB 季/集），用于把网盘文件按 TMDB 集数对齐 ----
_guide_cache = {}
_guide_lock = threading.Lock()


def tv_guide(tv_id, ttl=86400):
    """{season_number: [(ep, name, air_date), ...]}，进程内缓存（线程安全）。"""
    try:
        tv_id = int(tv_id)  # 强校验：防止把任意字符串拼进 /tmp 缓存路径
    except (TypeError, ValueError):
        return {}
    if not tv_id:
        return {}
    with _guide_lock:
        return _tv_guide_uncached(tv_id, ttl)


def _tv_guide_uncached(tv_id, ttl):
    import time as _t
    hit = _guide_cache.get(tv_id)
    if hit and _t.time() - hit[0] < ttl:
        return hit[1]
    _cf = "/tmp/.tv_guide_%d.json" % tv_id
    try:
        import json as _j
        with open(_cf) as f:
            _d = _j.load(f)
        if _t.time() - _d.get("ts", 0) < ttl:
            out = {int(k): [tuple(r) for r in v] for k, v in (_d.get("guide") or {}).items()}
            _guide_cache[tv_id] = (_t.time(), out)
            return out
    except Exception:
        pass
    data = tmdb(f"/tv/{tv_id}", language=LANG, append_to_response="seasons")
    out = {}
    for s in data.get("seasons") or []:
        sn = s.get("season_number")
        if sn is None:
            continue
        detail = tmdb(f"/tv/{tv_id}/season/{sn}", language=LANG)
        rows = []
        for e in detail.get("episodes") or []:
            rows.append((e.get("episode_number"), e.get("name") or "",
                         e.get("air_date") or ""))
        if rows:
            out[int(sn)] = sorted(rows)
    _guide_cache[tv_id] = (_t.time(), out)
    try:
        import json as _j
        with open(_cf, "w") as f:
            _j.dump({"ts": _t.time(), "guide": {str(k): v for k, v in out.items()}}, f)
    except Exception:
        pass
    return out

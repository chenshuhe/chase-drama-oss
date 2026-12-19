# -*- coding: utf-8 -*-
"""批量给 Emby 已有条目补 TMDB 元数据：中文名去前缀、简介、类型、评分、海报、背景图、分集简介。

用法（容器内）：
    python3 enrich.py --libs 539213 5530033 --limit 0 [--episodes] [--only-missing]
"""
import argparse
import base64
import json
import sys
import threading
import time

import core
import metadata as M

_lock = threading.Lock()


def log(msg):
    print(time.strftime("%H:%M:%S"), msg, flush=True)


def login():
    """统一取 (token, uid)：优先用设置页的 Emby API Key，否则用账号密码登录。"""
    try:
        import settings
        key = (settings.get("EMBY_API_KEY") or "").strip()
        base = (settings.get("EMBY_URL") or "").rstrip("/")
    except Exception:
        key, base = "", ""
    base = base or core.EMBY
    if key:
        try:
            d = core._req(base + "/emby/Users/Query?Limit=1", "GET",
                          headers={"X-Emby-Token": key}, timeout=15)
            items = d.get("Items") or []
            return key, (items[0].get("Id") if items else "")
        except Exception:
            pass  # Key 失效时回落到账号密码
    em = core.Emby()
    if not em.user and not em.password:
        raise RuntimeError("未配置 Emby 凭据：请在「设置 → Emby」填写 API Key 或账号密码")
    res = core._req(base + "/emby/Users/authenticatebyname", "POST",
                    {"Username": em.user, "Pw": em.password},
                    {"X-Emby-Authorization": 'MediaBrowser Client="chase-drama", Device="dsh", '
                                             'DeviceId="chase-drama-1", Version="1.0"'})
    tok = (res.get("AccessToken") or "").strip()
    if not tok:
        raise RuntimeError("Emby 登录失败：请检查设置页的 Emby 地址 / API Key / 账号密码")
    return tok, (res.get("User") or {}).get("Id")


def list_series(meta, uid, lib_ids):
    out = []
    for lib in lib_ids:
        d = meta.get_json(f"/emby/Users/{uid}/Items?ParentId={lib}&IncludeItemTypes=Series"
                          f"&Recursive=true&Limit=5000&Fields=Path,ImageTags,Overview,ProductionYear")
        items = (d or {}).get("Items") or []
        log(f"库 {lib}: {len(items)} 个剧集")
        out.extend(items)
    return out


def clean_name(name):
    return M.strip_decor(name)


def adopt_sibling(meta, uid, sid, want):
    """TMDB 没有该剧时，从 Emby 里同名（去前缀）的其它条目复制简介/类型/海报。"""
    import urllib.parse
    q = urllib.parse.quote(want or "")
    d = meta.get_json(f"/emby/Users/{uid}/Items?Recursive=true&SearchTerm={q}"
                      f"&IncludeItemTypes=Series&Fields=Overview,Genres,ProductionYear,PremiereDate,ImageTags,Path&Limit=30") or {}
    for it in d.get("Items") or []:
        if it.get("Id") == sid:
            continue
        if clean_name(it.get("Name") or "") != want:
            continue
        if not (it.get("ImageTags") or {}).get("Primary"):
            continue
        fields = {"Id": sid,
                  "Overview": it.get("Overview") or "",
                  "Genres": it.get("Genres") or [],
                  "ProductionYear": it.get("ProductionYear"),
                  "PremiereDate": it.get("PremiereDate")}
        fields = {k: v for k, v in fields.items() if v}
        meta.update_item(sid, fields)
        st, img = meta.raw(f"/emby/Items/{it['Id']}/Images/Primary")
        if st == 200 and img:
            meta.upload_image(sid, "Primary", base64.b64encode(img))
        log(f"借用了「{it.get('Name')}」的封面/简介")
        return True
    return False


def enrich_one(meta, uid, s, with_episodes=False, tmdb_id=None, season=None,
               seasons=None, episodes=None):
    """处理单个剧集，返回 (ok, n_eps, tmdb_id, want)。"""
    sid, name = s.get("Id"), s.get("Name") or ""
    want = clean_name(name)
    year = M.year_of(name) or s.get("ProductionYear")
    hit = None
    if tmdb_id:
        try:
            _tv = M.tv_full(int(tmdb_id))
            if _tv and _tv.get("id"):
                hit = {"id": _tv["id"]}
        except Exception:
            hit = None
    if not hit:
        hit = M.search_series(want, year)
    if not hit:
        # 没有 TMDB 匹配：至少去掉显示名里的排序前缀；再从同名条目借封面/简介
        if want and want != name:
            meta.merge_item(sid, {"Id": sid, "Name": want, "SortName": want})
        if adopt_sibling(meta, uid, sid, want):
            return True, 0, None, want
        return False, 0, None, want
    tv = M.tv_full(hit["id"])
    poster, fanart = M.poster_and_fanart(tv)
    fields = {
        "Id": sid,
        "Name": want or tv.get("name"),
        "SortName": (want or tv.get("name") or "") + (f" ({s.get('ProductionYear')})" if s.get("ProductionYear") else ""),
        "Overview": tv.get("overview") or "",
        "Genres": [g["name"] for g in (tv.get("genres") or []) if g.get("name")],
        "GenreItems": [{"Name": g["name"]} for g in (tv.get("genres") or []) if g.get("name")],
        "CommunityRating": tv.get("vote_average"),
        "ProductionYear": int((tv.get("first_air_date") or "0")[:4] or 0) or None,
        "PremiereDate": (tv.get("first_air_date") or None) and tv["first_air_date"] + "T00:00:00.0000000Z",
        "ProviderIds": {"Tmdb": str(tv.get("id"))},
    }
    fields = {k: v for k, v in fields.items() if v not in (None, "", [])}
    ok = meta.merge_item(sid, fields)
    if poster:
        meta.upload_image(sid, "Primary", poster)
    if fanart:
        meta.upload_image(sid, "Backdrop", fanart)
    n = 0
    if with_episodes:
        selected = seasons is not None or episodes is not None
        if selected:
            full = set()
            for value in seasons or []:
                try:
                    full.add(int(value))
                except (TypeError, ValueError):
                    pass
            ep_map = {}
            for key, values in (episodes or {}).items():
                try:
                    sn = int(key)
                except (TypeError, ValueError):
                    continue
                for value in values or []:
                    try:
                        ep = int(value)
                    except (TypeError, ValueError):
                        continue
                    if ep >= 1:
                        ep_map.setdefault(sn, set()).add(ep)
            if full or ep_map:
                target = sorted(full | set(ep_map))
            else:
                # 新的选择字段为空 = 不限定（全剧）；沿用旧的全季清单。
                target = [x.get("season_number") for x in (tv.get("seasons") or [])
                          if x.get("season_number") is not None]
            plan = [(sn, None if sn in full else sorted(ep_map.get(sn, ())))
                    for sn in target]
        elif season is not None:
            try:
                plan = [(int(season), None)]
            except (TypeError, ValueError):
                plan = []
        else:
            plan = [(x.get("season_number"), None) for x in (tv.get("seasons") or [])
                    if x.get("season_number") is not None]
        have = {int(e.get("ParentIndexNumber") or 0) for e in meta.episodes(sid)}
        for sn, only_eps in plan:
            if sn in have:
                try:
                    if only_eps is not None and not only_eps:
                        continue
                    if only_eps is None:
                        n += M.apply_episode_metadata(meta, sid, tv["id"], sn)
                    else:
                        n += M.apply_episode_metadata(meta, sid, tv["id"], sn,
                                                     episodes=only_eps)
                except Exception:
                    pass
    return ok, n, tv.get("id"), want


def enrich_library(lib_ids, limit=0, with_episodes=False, only_missing=True, quiet=False):
    """给若干 Emby 库的剧集补元数据。返回统计 dict。"""
    stat = {"ok": 0, "skip": 0, "fail": 0, "eps": 0, "total": 0}
    if not _lock.acquire(blocking=False):
        return {"busy": True}
    try:
        token, uid = login()
        if not token:
            return {"error": "Emby 登录失败"}
        meta = M.EmbyMeta(token=token, uid=uid)
        series = list_series(meta, uid, lib_ids)
        if only_missing:
            series = [s for s in series
                      if not (s.get("ImageTags") or {}).get("Primary") or not (s.get("Overview") or "")]
        if limit:
            series = series[:limit]
        stat["total"] = len(series)
        for i, s in enumerate(series, 1):
            try:
                ok, n, tmdb_id, want = enrich_one(meta, uid, s, with_episodes)
            except Exception as exc:
                log(f"[{i}/{len(series)}] {s.get('Name')} 异常: {exc}")
                stat["fail"] += 1
                continue
            if not tmdb_id:
                stat["skip"] += 1
                if not quiet:
                    log(f"[{i}/{len(series)}] {s.get('Name')} -> 未匹配")
                continue
            stat["ok" if ok else "fail"] += 1
            stat["eps"] += n
            if not quiet:
                log(f"[{i}/{len(series)}] {s.get('Name')} -> {want} (tmdb {tmdb_id}) 分集{n}")
            time.sleep(0.2)
        log("完成 " + json.dumps(stat, ensure_ascii=False))
        return stat
    finally:
        _lock.release()


def list_movies(meta, uid, lib_ids):
    out = []
    for lib in lib_ids:
        d = meta.get_json(f"/emby/Users/{uid}/Items?ParentId={lib}&IncludeItemTypes=Movie"
                          f"&Recursive=true&Limit=20000&Fields=Path,ImageTags,Overview,ProductionYear")
        items = (d or {}).get("Items") or []
        log(f"库 {lib}: {len(items)} 部电影")
        out.extend(items)
    return out


def enrich_movie(meta, uid, s):
    """处理单部电影，返回 (ok, tmdb_id, want)。"""
    sid, name = s.get("Id"), s.get("Name") or ""
    want = clean_name(name) or name
    year = M.year_of(name) or s.get("ProductionYear")
    hit = M.search_series(want, year, kind="movie")
    if not hit:
        return False, None, want
    mv = M.movie_full(hit["id"])
    poster, fanart = M.poster_and_fanart(mv)
    fields = {
        "Id": sid,
        "Name": want or mv.get("title"),
        "OriginalTitle": mv.get("original_title") or mv.get("title"),
        "SortName": want or mv.get("title"),
        "Overview": mv.get("overview") or "",
        "Genres": [g["name"] for g in (mv.get("genres") or []) if g.get("name")],
        "CommunityRating": mv.get("vote_average"),
        "ProductionYear": int((mv.get("release_date") or "0")[:4] or 0) or None,
        "PremiereDate": (mv.get("release_date") or None) and mv["release_date"] + "T00:00:00.0000000Z",
        "ProviderIds": {"Tmdb": str(mv.get("id"))},
    }
    fields = {k: v for k, v in fields.items() if v not in (None, "", [])}
    ok = meta.merge_item(sid, fields)
    if poster:
        meta.upload_image(sid, "Primary", poster)
    if fanart:
        meta.upload_image(sid, "Backdrop", fanart)
    return ok, mv.get("id"), want


def enrich_movies(lib_ids, limit=0, only_missing=True, quiet=False, item_ids=None):
    """给若干 Emby 库的电影补 TMDB 元数据。返回统计 dict。"""
    stat = {"ok": 0, "skip": 0, "fail": 0, "total": 0}
    if not _lock.acquire(blocking=False):
        return {"busy": True}
    try:
        token, uid = login()
        if not token:
            return {"error": "Emby 登录失败"}
        meta = M.EmbyMeta(token=token, uid=uid)
        if item_ids:
            movies = []
            for i in item_ids:
                it = meta.get_json(f"/emby/Users/{uid}/Items/{i}?Fields=ImageTags,Overview,ProductionYear,Path") or {}
                it.setdefault("Id", i)
                movies.append(it)
        else:
            movies = list_movies(meta, uid, lib_ids)
            if only_missing:
                movies = [s for s in movies
                          if not (s.get("ImageTags") or {}).get("Primary") or not (s.get("Overview") or "")]
        if limit:
            movies = movies[:limit]
        stat["total"] = len(movies)
        for i, s in enumerate(movies, 1):
            try:
                ok, tmdb_id, want = enrich_movie(meta, uid, s)
            except Exception as exc:
                log(f"[{i}/{len(movies)}] {s.get('Name')} 异常: {exc}")
                stat["fail"] += 1
                continue
            if not tmdb_id:
                stat["skip"] += 1
                if not quiet:
                    log(f"[{i}/{len(movies)}] {s.get('Name')} -> 未匹配")
                continue
            stat["ok" if ok else "fail"] += 1
            if not quiet:
                log(f"[{i}/{len(movies)}] {s.get('Name')} -> {want} (tmdb {tmdb_id})")
            time.sleep(0.2)
        log("完成 " + json.dumps(stat, ensure_ascii=False))
        return stat
    finally:
        _lock.release()

def _emby_path(target_path):
    """把应用侧媒体路径映射到 Emby 侧路径（不再硬编码 xiaoya 路径）。"""
    try:
        import settings
        lib_root = (settings.get("LIBRARY_ROOT") or "").rstrip("/")
        mount = (settings.get("EMBY_MOUNT") or "").rstrip("/") or "/media"
    except Exception:
        lib_root, mount = "", "/media"
    tp = (target_path or "").rstrip("/")
    if lib_root and (tp == lib_root or tp.startswith(lib_root + "/")):
        return mount + tp[len(lib_root):]
    return tp


def _library_for_path(meta, target_path):
    libs = meta.get_json("/Library/VirtualFolders", timeout=30) or []
    cands = {(target_path or "").rstrip("/"), _emby_path(target_path)}
    for lib in libs:
        for loc in (lib.get("Locations") or []):
            loc = loc.rstrip("/")
            for tp in cands:
                if tp == loc or tp.startswith(loc + "/"):
                    return lib.get("ItemId"), loc
    return None, None


def enrich_movies_path(target_path, limit=0, quiet=False):
    """影视同步写入新 strm 后，补该目录下缺封面/简介的电影。"""
    with _lock:
        token, uid = login()
        if not token:
            return {"ok": 0, "skip": 0, "fail": 0, "total": 0, "error": "Emby 登录失败"}
        meta = M.EmbyMeta(token=token, uid=uid)
        emby_target = _emby_path(target_path)
        libs = meta.get_json("/Library/VirtualFolders", timeout=30) or []
        cand = []
        for lib in libs:
            if (lib.get("CollectionType") or "") != "movies":
                continue
            for loc in (lib.get("Locations") or []):
                loc = loc.rstrip("/")
                if emby_target == loc or emby_target.startswith(loc + "/"):
                    if lib.get("ItemId") and lib["ItemId"] not in [c[0] for c in cand]:
                        cand.append((lib["ItemId"], loc))
                    break
        if not cand:
            return {"ok": 0, "skip": 0, "fail": 0, "total": 0,
                    "error": "找不到包含 %s 的 Emby 电影库" % target_path}
        all_items = {}
        for lib_id, _loc in cand:
            d = meta.get_json(f"/emby/Users/{uid}/Items?ParentId={lib_id}&IncludeItemTypes=Movie"
                              f"&Recursive=true&Limit=20000&Fields=Path,ImageTags,Overview") or {}
            for i in d.get("Items") or []:
                p = i.get("Path") or ""
                if p.startswith(emby_target + "/"):
                    all_items[i["Id"]] = i
        items = list(all_items.values())
        todo = [i for i in items
                if not (i.get("ImageTags") or {}).get("Primary") and not (i.get("Overview") or "").strip()]
        if limit and limit > 0:
            todo = todo[:limit]
        ok = skip = fail = 0
        for idx, s in enumerate(todo, 1):
            r, tid, name = enrich_movie(meta, uid, s)
            if tid:
                ok += 1
                if not quiet:
                    log(f"[{idx}/{len(todo)}] {name} -> tmdb {tid}")
            elif r:
                skip += 1
            else:
                fail += 1
                if not quiet:
                    log(f"[{idx}/{len(todo)}] {name} -> 未匹配")
            time.sleep(0.2)
        return {"ok": ok, "skip": skip, "fail": fail, "total": len(todo), "items": len(items)}


def _library_ids(meta, collection_type):
    """运行时查 Emby 库 ID，不再硬编码 xiaoya 环境的 ID。"""
    try:
        libs = meta.get_json("/Library/VirtualFolders", timeout=30) or []
        return [str(x["ItemId"]) for x in libs
                if x.get("ItemId") and (x.get("CollectionType") or "") == collection_type]
    except Exception:
        return []


def enrich_missing_loop(app_mod):
    """后台线程：定期给缺封面/简介的剧集补元数据（自动发现 Emby 库，不分集）。"""
    while True:
        time.sleep(1800)
        try:
            token, uid = login()
            if not token:
                continue
            meta = M.EmbyMeta(token=token, uid=uid)
            tv_libs = _library_ids(meta, "tvshows")
            if tv_libs:
                enrich_library(tv_libs, limit=30, with_episodes=False,
                               only_missing=True, quiet=True)
            movie_libs = _library_ids(meta, "movies")
            if movie_libs:
                enrich_movies(movie_libs, limit=30, only_missing=True, quiet=True)
        except Exception as exc:
            log(f"后台补元数据异常: {exc}")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--libs", nargs="+", default=["539213", "5530033"])
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--episodes", action="store_true", default=False)
    ap.add_argument("--only-missing", action="store_true", default=False)
    ap.add_argument("--movies", action="store_true", default=False)
    acc = ap.parse_args()
    if acc.movies:
        r = enrich_movies(acc.libs, acc.limit, only_missing=True)
    else:
        r = enrich_library(acc.libs, acc.limit, acc.episodes, acc.only_missing)
    return 0 if r and "error" not in r else 1


if __name__ == "__main__":
    sys.exit(main())

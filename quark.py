# -*- coding: utf-8 -*-
"""夸克分享转存到自己网盘：绕开 Alist QuarkShare 驱动在某些分享上列目录卡死的问题。

流程：匿名拿 stoken -> 递归列出分享内容 -> 在自己网盘建目录 -> 转存视频文件 -> 返回目录 fid，
之后用 Alist 的 Quark（自有网盘）驱动挂载即可正常列目录/播放。

注意：所有需要打开分享的入口都必须透传 passcode（提取码），否则带码分享
「新增时能探测成功、真正同步时却打不开」。
"""
import json
import time
import urllib.parse
import urllib.request

API = "https://drive-pc.quark.cn/1/clouddrive"
UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) quark-cloud-drive/3.14.2 Chrome/120.0.0.0 Safari/537.36"
VIDEO_EXT = (".mp4", ".mkv", ".avi", ".mov", ".ts", ".m2ts", ".flv", ".wmv", ".rmvb", ".webm", ".m4v")
JUNK_DIR = ("纯享", "花絮", "彩蛋", "预告", "先导", "特辑", "加更", "未删减")


def _http(path, cookie=None, body=None, params=None, method=None, timeout=25):
    pp = {"pr": "ucpro", "fr": "pc"}
    pp.update(params or {})
    url = API + path + "?" + urllib.parse.urlencode(pp)
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, method=method or ("POST" if data is not None else "GET"))
    req.add_header("Content-Type", "application/json")
    req.add_header("User-Agent", UA)
    if cookie:
        req.add_header("Cookie", cookie)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return json.load(r)
    except Exception as exc:
        return {"code": -1, "message": str(exc)}


def share_open(pwd_id, passcode=""):
    """匿名打开分享，返回 (stoken, title, root_fid)。"""
    r = _http("/share/sharepage/token", body={"pwd_id": pwd_id, "passcode": passcode or ""})
    if r.get("code") != 0:
        raise RuntimeError(f"分享打开失败: {r.get('message')}")
    d = r.get("data") or {}
    stoken = d.get("stoken")
    if not stoken:
        raise RuntimeError("分享打不开（可能已失效或需要提取码）")
    return stoken, d.get("title") or "", d.get("first_fid") or "0"


def share_list(pwd_id, stoken, pdir_fid="0", page=1, size=100):
    r = _http("/share/sharepage/detail", params={
        "pwd_id": pwd_id, "stoken": stoken, "pdir_fid": pdir_fid,
        "_page": page, "_size": size, "_fetch_total": 1, "force": 0})
    if r.get("code") != 0:
        raise RuntimeError(f"列目录失败: {r.get('message')}")
    d = r.get("data") or {}
    rows = d.get("list") or []
    total = int((d.get("metadata") or {}).get("_total") or 0) or len(rows)
    return rows, total


def share_walk(pwd_id, passcode=""):
    """递归列出分享里的视频文件（跳过纯享/花絮等目录）。返回 (stoken, title, files)。"""
    stoken, title, root = share_open(pwd_id, passcode)
    out = []
    stack = [(root, "")]
    guard = 0
    while stack and guard < 400:
        fid, prefix = stack.pop()
        page = 1
        while True:
            items, total = share_list(pwd_id, stoken, fid, page=page)
            for it in items:
                name = it.get("file_name") or ""
                if it.get("dir"):
                    if any(j in name for j in JUNK_DIR):
                        continue
                    stack.append((it["fid"], prefix + name + "/"))
                elif name.lower().endswith(VIDEO_EXT):
                    out.append({"name": name, "size": int(it.get("size") or 0),
                                "fid": it["fid"], "token": it.get("share_fid_token"),
                                "pdir": fid,
                                "path": prefix + name,
                                "ts": int(it.get("l_updated_at") or it.get("l_created_at") or 0)})
            if len(items) < 100 or page * 100 >= total:
                break
            page += 1
        guard += 1
    return stoken, title, out


_DUP_SUFFIX = __import__("re").compile(r"[\s._-]*[\(（]\d{1,2}[\)）]\s*$")


def dup_norm(name):
    """去掉转存产生的「 (1)/(2)」后缀，用于判断是否重复。"""
    stem = name or ""
    for ext in VIDEO_EXT:
        if stem.lower().endswith(ext):
            stem = stem[:-len(ext)]
            break
    return _DUP_SUFFIX.sub("", stem).strip().lower()


def list_files(cookie, fid, size=200):
    """列出网盘目录下的全部条目（自动翻页）。"""
    out, page = [], 1
    while True:
        r = _http("/file", cookie=cookie,
                  params={"pdir_fid": fid, "_page": page, "_size": size, "_fetch_total": 1})
        if r.get("code") != 0:
            break
        d = r.get("data") or {}
        items = d.get("list") or []
        out.extend(items)
        # 不同版本接口把总数放在 data.total 或 data.metadata._total
        total = int(d.get("total") or (d.get("metadata") or {}).get("_total") or 0)
        if not items or page * size >= total:
            break
        page += 1
    return out


def delete_files(cookie, fids):
    """把文件移入回收站（可恢复）。"""
    fids = [str(f) for f in fids if f]
    if not fids:
        return True
    r = _http("/file/delete", cookie=cookie,
              body={"action_type": 2, "file_list": fids, "exclude_fids": []})
    return r.get("code") == 0


def find_folder(cookie, name, parent_fid="0"):
    """在自己网盘里按名字找目录，返回 fid 或 None。"""
    r = _http("/file", cookie=cookie, params={"pdir_fid": parent_fid, "_page": 1, "_size": 200, "_fetch_total": 1})
    for it in ((r.get("data") or {}).get("list") or []):
        if it.get("dir") and (it.get("file_name") or "") == name:
            return it.get("fid")
    return None


def mkdir(cookie, name, parent_fid="0"):
    r = _http("/file", cookie=cookie, body={"pdir_fid": parent_fid, "file_name": name,
                                            "dir_path": "", "dir_init_lock": False})
    if r.get("code") != 0:
        raise RuntimeError(f"建目录失败: {r.get('message')}")
    return (r.get("data") or {}).get("fid")


def wait_task(cookie, task_id, timeout=120):
    t0 = time.time()
    while time.time() - t0 < timeout:
        r = _http("/task", cookie=cookie, params={"task_id": task_id, "retry_index": 0})
        st = ((r.get("data") or {}).get("status"))
        if st == 2:
            return True
        if st == 3:
            return False
        time.sleep(2)
    return False


def save_files(cookie, pwd_id, stoken, files, to_fid, src_pdir_fid="0"):
    """把分享里的文件转存到自己网盘目录（按源目录分组，每组分批 40 个）。"""
    groups = {}
    for f in files:
        groups.setdefault(f.get("pdir") or src_pdir_fid, []).append(f)
    n = 0
    for pdir, flist in groups.items():
        for i in range(0, len(flist), 40):
            chunk = flist[i:i + 40]
            r = _http("/share/sharepage/save", cookie=cookie,
                      params={"pwd_id": pwd_id, "stoken": stoken},
                      body={"fid_list": [f["fid"] for f in chunk],
                            "fid_token_list": [f["token"] for f in chunk],
                            "to_pdir_fid": to_fid, "pwd_id": pwd_id, "stoken": stoken,
                            "pdir_fid": pdir, "scene": "link"})
            if r.get("code") != 0:
                raise RuntimeError(f"转存失败: {r.get('message')}")
            tid = (r.get("data") or {}).get("task_id")
            if tid and not wait_task(cookie, tid):
                raise RuntimeError("转存任务失败")
            n += len(chunk)
    return n


def transfer_share(cookie, pwd_id, dest_name, parent_fid="0", on_log=None,
                   dest_fid=None, passcode=""):
    """完整流程：列出分享 -> 建目录（或复用 dest_fid）-> 转存视频（已转存过的跳过）。

    返回 (dest_fid, files, title)。dest_fid 传入即做增量转存。
    passcode 必须与新增时填写的提取码一致，否则带码分享列目录会失败。
    """
    stoken, title, files = share_walk(pwd_id, passcode)
    if not files:
        raise RuntimeError("分享里没有找到视频文件")
    if not dest_fid:
        if on_log:
            on_log(f"分享《{title}》共 {len(files)} 个视频，开始转存到自有网盘")
        dest_fid = find_folder(cookie, dest_name, parent_fid)
        if dest_fid is None:
            dest_fid = mkdir(cookie, dest_name, parent_fid)
    have = {dup_norm(i.get("file_name") or "") for i in list_files(cookie, dest_fid)}
    todo = [f for f in files if dup_norm(f["name"]) not in have]
    if todo:
        n = save_files(cookie, pwd_id, stoken, todo, dest_fid)
        if on_log:
            on_log(f"分享更新：新转存 {n} 个文件（分享共 {len(files)} 个视频）")
    return dest_fid, files, title


def probe_share(pwd_id, passcode=""):
    """快速探测分享是否可用：返回 (ok, title, count, error)。

    ok=False 时 error 为可直接展示给用户的原因（失效/需要提取码/网络错误）。
    """
    last = None
    stoken = title = root = None
    for _attempt in range(3):
        try:
            stoken, title, root = share_open(pwd_id, passcode)
            break
        except Exception as exc:
            last = exc
            time.sleep(1.5)
    if stoken is None:
        exc = last
        msg = str(exc)
        if "message" in msg or "404" in msg:
            return False, "", 0, "分享打不开（可能已失效、被删除或需要提取码）"
        return False, "", 0, f"分享打不开：{msg}"
    try:
        items, total = share_list(pwd_id, stoken, root)
        if total == 0:
            # 有些分享根节点返回空，重新打开一次按 first_fid 再列
            # （修：原来用完全相同的参数重复调用，是无效死代码）
            try:
                stoken2, _title2, root2 = share_open(pwd_id, passcode)
                if root2 and root2 != "0":
                    _i, t2 = share_list(pwd_id, stoken2, root2)
                    total = max(total, t2)
            except Exception:
                pass
    except Exception as exc:
        return False, title, 0, f"分享目录读不出来：{exc}"
    return True, title, total, ""

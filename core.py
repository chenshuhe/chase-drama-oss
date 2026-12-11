"""基础设施客户端：Alist（挂载/列目录）、Emby（建库/刷新）、Docker（写文件）、PanSou（搜索）。"""
import http.client
import json
import os
import re
import socket
import sqlite3
import time
import urllib.parse
import urllib.request

ALIST = os.environ.get("ALIST", "http://127.0.0.1:5234")
ALIST_DB = os.environ.get("ALIST_DB", "/alist_data/data.db")
EMBY = os.environ.get("EMBY", "http://127.0.0.1:6908")
EMBY_CFG = os.environ.get("EMBY_CFG", "/strm-sync/sync.db")
PANSOU = os.environ.get("PANSOU", "http://127.0.0.1:8888")
PANSOU_SOURCES = []   # [{"name": "PanSou-1", "url": "http://..."}]
CUSTOM_RULES = []     # [{"field","mode","match","action","enabled"}]
DOCKER_SOCK = os.environ.get("DOCKER_SOCK", "/var/run/docker.sock")
EMBY_CONTAINER = os.environ.get("EMBY_CONTAINER", "emby")
LIB_ROOT = os.environ.get("LIB_ROOT", "/volume_img/xiaoya/追剧")
LIB_PATH = os.environ.get("LIB_PATH", "/media/追剧")
STREAM_BASE = os.environ.get("STREAM_BASE", "http://127.0.0.1:5244/d")
MOUNT_ROOT = os.environ.get("MOUNT_ROOT", "/追剧")
SHARE_ROOT = os.environ.get("SHARE_ROOT", "/追剧")


def _req(url, method="GET", data=None, headers=None, timeout=60):
    body = None
    h = {"User-Agent": "chase-drama/1.0"}
    if headers:
        h.update(headers)
    if data is not None:
        body = json.dumps(data).encode("utf-8")
        h["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=body, headers=h, method=method)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        raw = resp.read()
    if not raw:
        return {}
    try:
        return json.loads(raw.decode("utf-8"))
    except ValueError:
        return {"raw": raw.decode("utf-8", "replace")}


# ---------------------------------------------------------------- Docker exec
class _UDSConnection(http.client.HTTPConnection):
    def __init__(self, path):
        super().__init__("localhost")
        self._path = path

    def connect(self):
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        sock.settimeout(600)
        sock.connect(self._path)
        self.sock = sock


def docker_api(method, path, payload=None, timeout=600):
    conn = _UDSConnection(DOCKER_SOCK)
    conn.timeout = timeout
    body = json.dumps(payload).encode() if payload is not None else None
    headers = {"Content-Type": "application/json"}
    conn.request(method, path, body=body, headers=headers)
    resp = conn.getresponse()
    data = resp.read()
    conn.close()
    return resp.status, data


def exec_in(container, script, timeout=600):
    """在指定容器里执行 sh -c 脚本，返回 (exit_code, stdout, stderr)。"""
    status, body = docker_api("POST", f"/containers/{container}/exec", {
        "AttachStdout": True, "AttachStderr": True, "Cmd": ["sh", "-c", script]})
    if status != 201:
        raise RuntimeError(f"创建 exec 失败: {status} {body[:200]}")
    exec_id = json.loads(body)["Id"]
    conn = _UDSConnection(DOCKER_SOCK)
    conn.timeout = timeout
    conn.request("POST", f"/exec/{exec_id}/start",
                 body=json.dumps({"Detach": False, "Tty": False}),
                 headers={"Content-Type": "application/json"})
    resp = conn.getresponse()
    raw = resp.read()
    conn.close()
    out, err = [], []
    i = 0
    while i + 8 <= len(raw):
        stream = raw[i]
        size = int.from_bytes(raw[i + 4:i + 8], "big")
        chunk = raw[i + 8:i + 8 + size]
        (out if stream == 1 else err).append(chunk)
        i += 8 + size
    status, body = docker_api("GET", f"/exec/{exec_id}/json")
    code = json.loads(body).get("ExitCode") if status == 200 else None
    return code, b"".join(out).decode("utf-8", "replace"), b"".join(err).decode("utf-8", "replace")


def put_archive(container, path, data, timeout=600):
    """把 tar 数据解到容器内 path（Docker API PUT /containers/{id}/archive）。"""
    conn = _UDSConnection(DOCKER_SOCK)
    conn.timeout = timeout
    q = urllib.parse.urlencode({"path": path})
    conn.request("PUT", f"/containers/{container}/archive?{q}", body=data,
                 headers={"Content-Type": "application/x-tar"})
    resp = conn.getresponse()
    body = resp.read()
    conn.close()
    return resp.status, body


# ---------------------------------------------------------------- Alist
def exec_script(script, timeout=600):
    """在 emby 容器里执行 sh -c 脚本，返回 (exit_code, stdout, stderr)。"""
    return exec_in(EMBY_CONTAINER, script, timeout)


class Alist:
    def __init__(self):
        self._token = None
        self._token_ts = 0

    def token(self, refresh=False):
        if self._token and not refresh and time.time() - self._token_ts < 300:
            return self._token
        # 优先在 g-box 容器内读取（alist 数据卷可能被重建，本地挂载会失效）
        for _ in range(2):
            try:
                import os as _os
                env = _os.environ.get("ALIST_TOKEN")
                if env:
                    self._token, self._token_ts = env.strip(), time.time()
                    return self._token
                _rc, out, _err = exec_in("g-box", "sqlite3 /opt/alist/data/data.db "
                                         "\"select value from x_setting_items where key='token'\"", timeout=20)
                val = (out or "").strip().splitlines()
                if val and val[0].startswith("alist-"):
                    self._token, self._token_ts = val[0], time.time()
                    return self._token
            except Exception:
                pass
            try:
                conn = sqlite3.connect(f"file:{ALIST_DB}?mode=ro", uri=True, timeout=5)
                row = conn.execute("SELECT value FROM x_setting_items WHERE key='token'").fetchone()
                conn.close()
                if row and row[0]:
                    self._token = row[0]
                    self._token_ts = time.time()
                    return self._token
            except sqlite3.Error:
                pass
            time.sleep(1)
        raise RuntimeError("读取 Alist token 失败")

    def api(self, path, data=None, method="POST", auth=True, timeout=120):
        headers = {}
        if auth:
            headers["Authorization"] = self.token()
        url = ALIST + path
        return _req(url, method, data, headers, timeout=timeout)

    def _authed(self, path, data, method="POST"):
        for attempt in range(2):
            res = self.api(path, data, method=method, auth=True)
            if isinstance(res, dict) and res.get("code") in (401, 403) and attempt == 0:
                self.token(refresh=True)
                continue
            return res
        return res

    def list_dir(self, path, page=1, per_page=1000):
        res = self._authed("/api/fs/list", {
            "path": path, "password": "", "page": page,
            "per_page": per_page, "refresh": False})
        if res.get("code") != 200:
            raise RuntimeError(f"列目录失败 {path}: {res.get('message')}")
        return (res.get("data") or {}).get("content") or []


    def remove_contents(self, path):
        """删除挂载目录下的所有条目（进网盘回收站），返回删除数量。"""
        rows = self.list_dir(path)
        names = [r.get("name") for r in rows if r.get("name")]
        if not names:
            return 0
        res = self._authed("/api/fs/remove", {"dir": path, "names": names})
        if res.get("code") != 200:
            raise RuntimeError(f"删除失败 {path}: {res.get('message')}")
        return len(names)

    def refresh(self, path):
        """强制刷新目录缓存，防止网盘文件被替换后仍映射到旧对象。"""
        try:
            self._authed("/api/fs/list", {"path": path, "password": "", "page": 1,
                                          "per_page": 1, "refresh": True})
        except Exception:
            pass

    def refresh_deep(self, root, max_dirs=60):
        """刷新 root 及其一级子目录的缓存（strm 文件通常放在 Season 目录里）。"""
        self.refresh(root)
        try:
            subs = [d["name"] for d in self.list_dir(root) if d.get("is_dir")]
        except Exception:
            return
        for name in subs[:max_dirs]:
            self.refresh(root.rstrip("/") + "/" + name)

    def walk(self, root, max_files=60000, on_log=None, deadline=420):
        """递归列出 root 下所有文件：[(rel_path, size)]。

        单个子目录读取失败（网盘超时等）只跳过该目录；根目录读不到则直接报错。
        """
        import time as _t
        t0 = _t.time()
        files, stack, seen, skipped = [], [root], 0, 0
        root_norm = root.rstrip("/")
        while stack and len(files) < max_files:
            if _t.time() - t0 > deadline:
                raise RuntimeError(f"扫描超时（{deadline}s，已扫到 {len(files)} 个文件），"
                                   "分享可能过大或网盘响应慢")
            cur = stack.pop()
            page = 1
            try:
                while True:
                    items = self.list_dir(cur, page=page)
                    if not items:
                        break
                    for it in items:
                        name = it.get("name") or ""
                        full = cur.rstrip("/") + "/" + name
                        if it.get("is_dir"):
                            stack.append(full)
                        else:
                            rel = full[len(root):].lstrip("/")
                            files.append((rel, int(it.get("size") or 0)))
                    seen += len(items)
                    if len(items) < 1000:
                        break
                    page += 1
            except Exception as exc:
                if cur.rstrip("/") == root_norm:
                    raise RuntimeError(f"无法读取分享根目录: {exc}")
                skipped += 1
                if on_log:
                    on_log(f"跳过读取失败的目录 {cur}: {exc}")
                continue
            if on_log and seen and seen % 5000 < 1000:
                on_log(f"已扫描 {seen} 项…")
        if skipped and on_log:
            on_log(f"共跳过 {skipped} 个目录（读取失败）")
        return files

    def create_storage(self, mount_path, driver, addition):
        res = self._authed("/api/admin/storage/create", {
            "mount_path": mount_path, "driver": driver,
            "addition": json.dumps(addition, ensure_ascii=False),
            "order": 0, "remark": "追剧助手", "web_proxy": False,
            "webdav_policy": "302_redirect", "enable_sign": False})
        if res.get("code") != 200:
            raise RuntimeError(f"创建挂载失败: {res.get('message')}")
        return (res.get("data") or {}).get("id")

    def update_storage_field(self, sid, **fields):
        # alist 的 update 是全量覆盖，缺 driver 会报「driver cannot be changed」
        cur = None
        for it in self.storages():
            if str(it.get("id")) == str(sid):
                cur = it
                break
        body = {"id": int(sid)}
        if cur:
            for k in ("mount_path", "driver", "addition", "order", "remark",
                      "cache_expiration", "web_proxy", "webdav_policy", "enable_sign",
                      "order_by", "order_direction", "extract_folder", "down_proxy_url"):
                body[k] = cur.get(k)
        body.update(fields)
        res = self._authed("/api/admin/storage/update", body)
        if res.get("code") != 200:
            raise RuntimeError(f"更新挂载失败: {res.get('message')}")
        return True

    def delete_storage(self, sid):
        try:
            # 该版本 Alist 的 delete 接口只认 query 参数（JSON body 会 strconv.Atoi 空串报错）
            return self._authed(f"/api/admin/storage/delete?id={int(sid)}", None, method="POST")
        except Exception:
            return None

    def find_storage(self, mount_path):
        res = self._authed("/api/admin/storage/list?page=1&per_page=500", None, method="GET")
        if isinstance(res, dict) and res.get("code") == 200:
            for it in (res.get("data") or {}).get("content") or []:
                if it.get("mount_path") == mount_path:
                    return it
        return None

    def storages(self):
        out, page = [], 1
        while True:
            res = self._authed("/api/admin/storage/list?page=1&per_page=500", None, method="GET")
            if res.get("code") != 200:
                raise RuntimeError(f"列存储失败: {res.get('message')}")

            data = res.get("data") or {}
            items = data.get("content") or []
            out.extend(items)
            if len(items) < int(data.get("total") or 0):
                break
            break
        return out

    def storage_by_driver(self, driver, exclude_mount=None):
        for it in self.storages():
            if it.get("driver") == driver and it.get("mount_path") != exclude_mount:
                try:
                    add = json.loads(it.get("addition") or "{}")
                except ValueError:
                    add = {}
                return it, add
        return None, {}

    def credentials(self):
        """从现有挂载里取出各网盘的登录凭据。"""
        quark_cookie = ""
        item, add = self.storage_by_driver("Quark")
        if add.get("cookie"):
            quark_cookie = add["cookie"]
        aliyun_token = ""
        item2, add2 = self.storage_by_driver("AliyundriveOpen")
        if add2.get("refresh_token"):
            aliyun_token = add2["refresh_token"]
        c115_cookie = ""
        item3, add3 = self.storage_by_driver("115 Cloud")
        if add3.get("cookie"):
            c115_cookie = add3["cookie"]
        return {"quark_cookie": quark_cookie, "aliyun_refresh_token": aliyun_token,
                "115_cookie": c115_cookie}


# ---------------------------------------------------------------- Emby
class Emby:
    def __init__(self):
        self.token = None
        self._read_cfg()

    def _read_cfg(self):
        self.user, self.password = "xiaoya", "1234"
        try:
            conn = sqlite3.connect(f"file:{EMBY_CFG}?mode=ro", uri=True, timeout=5)
            row = conn.execute(
                "SELECT emby_username, emby_password FROM emby_api_config LIMIT 1").fetchone()
            conn.close()
            if row:
                self.user = row[0] or self.user
                self.password = row[1] or self.password
        except sqlite3.Error:
            pass

    def login(self):
        res = _req(EMBY + "/emby/Users/authenticatebyname", "POST",
                   {"Username": self.user, "Pw": self.password},
                   {"X-Emby-Authorization":
                    'MediaBrowser Client="chase-drama", Device="dsh", '
                    'DeviceId="chase-drama-1", Version="1.0"'})
        tok = (res.get("AccessToken") or "").strip()
        if not tok:
            raise RuntimeError("Emby 登录失败")
        self.token = tok
        return tok

    def api(self, path, method="GET", data=None, retry=True, timeout=60):
        if not self.token:
            self.login()
        sep = "&" if "?" in path else "?"
        url = f"{EMBY}/emby{path}{sep}api_key={self.token}"
        try:
            return _req(url, method, data, timeout=timeout)
        except urllib.error.HTTPError as exc:
            if exc.code == 401 and retry:
                self.login()
                return self.api(path, method, data, retry=False, timeout=timeout)
            raise

    def ensure_library(self, name="追剧", kind="tvshows"):
        folders = self.api("/Library/VirtualFolders")
        for f in folders if isinstance(folders, list) else []:
            if f.get("Name") == name:
                return name
        import urllib.parse
        qs = urllib.parse.urlencode({"name": name, "collectionType": kind,
                                     "paths": LIB_PATH, "refreshLibrary": "false"})
        self.api(f"/Library/VirtualFolders?{qs}", "POST")
        return name

    def refresh_series(self, series_id):
        return self.api(f"/Items/{series_id}/Refresh?Recursive=true"
                        f"&MetadataRefreshMode=Default&ImageRefreshMode=Default", "POST")

    def delete_item(self, item_id, timeout=60):
        """删除 Emby 条目（连带删除条目的文件，strm/nfo）。"""
        return self.api(f"/Items/{item_id}", "DELETE", timeout=timeout)

    def find_series(self, name):
        """按名字找 Series；优先返回「追剧」库里同名文件夹那一个（改名后旧目录可能还在）。"""
        import urllib.parse
        import naming
        q = urllib.parse.quote(name)
        res = self.api(f"/Items?Recursive=true&SearchTerm={q}&IncludeItemTypes=Series&Limit=20&Fields=Name,Path")
        want = name.strip()
        hits = [it for it in res.get("Items", []) if (it.get("Name") or "").strip() == want]
        exact = f"{LIB_PATH}/{naming.sanitize(want)}"
        for it in hits:
            path = (it.get("Path") or "").rstrip("/")
            if path == exact or path.startswith(exact + "/"):
                return it
        for it in hits:
            if (it.get("Path") or "").startswith(LIB_PATH):
                return it
        return hits[0] if hits else None


# ---------------------------------------------------------------- PanSou
def _pansou_sources():
    """解析当前生效的搜索源，去重；没配 PANSOU_SOURCES 时回落到旧 PANSOU。"""
    out = []
    for s in PANSOU_SOURCES or []:
        if isinstance(s, dict):
            url = str(s.get("url") or "").strip().rstrip("/")
            name = str(s.get("name") or "").strip() or url
        else:
            url = str(s or "").strip().rstrip("/")
            name = url
        if url:
            out.append({"name": name, "url": url})
    if not out and PANSOU:
        out.append({"name": PANSOU, "url": PANSOU.rstrip("/")})
    seen = set()
    res = []
    for s in out:
        if s["url"] not in seen:
            seen.add(s["url"])
            res.append(s)
    return res


def _rule_hit(rule, item):
    val = str(item.get(rule.get("field") or "note") or "")
    match = str(rule.get("match") or "")
    if not match:
        return False
    if rule.get("mode") == "regex":
        try:
            return re.search(match, val) is not None
        except re.error:
            return False
    return match.lower() in val.lower()


def _apply_custom_rules(items):
    """按自定义规则隐藏/加权排序搜索结果，返回 (新列表, 隐藏条数)。"""
    rules = [r for r in (CUSTOM_RULES or []) if r.get("enabled", True)]
    if not rules:
        return items, 0
    kept = []
    hidden = 0
    for it in items:
        drop = False
        boost = False
        for r in rules:
            if not _rule_hit(r, it):
                continue
            if r.get("action") == "hide":
                drop = True
                break
            boost = True
        if drop:
            hidden += 1
            continue
        if boost:
            it = dict(it)
            it["_boost"] = True
        kept.append(it)
    kept.sort(key=lambda x: 0 if x.get("_boost") else 1)
    return kept, hidden


def pansou_search(kw, cloud_types="quark,aliyun,115", timeout=40):
    """多源搜索：合并去重（按链接），单源失败不影响其它源。"""
    srcs = _pansou_sources()
    if not srcs:
        raise RuntimeError("未配置 PanSou 搜索源（可选组件，可在「设置」里添加）")
    q = urllib.parse.urlencode({"kw": kw, "cloud_types": cloud_types, "res": "merge"})
    merged = {}
    statuses = []
    for s in srcs:
        try:
            res = _req(f"{s['url']}/api/search?{q}", timeout=timeout)
            if res.get("code") != 0:
                statuses.append({**s, "ok": False, "count": 0,
                                 "error": str(res.get("message") or "返回异常")[:120]})
                continue
            data = res.get("data") or {}
            by_type = data.get("merged_by_type") or {}
            n = 0
            for cloud, items in by_type.items():
                bucket = merged.setdefault(cloud, [])
                seen = {x.get("url") for x in bucket if x.get("url")}
                for it in items or []:
                    u = it.get("url")
                    if u and u in seen:
                        continue
                    if u:
                        seen.add(u)
                    bucket.append(it)
                    n += 1
            statuses.append({**s, "ok": True, "count": n})
        except Exception as exc:
            statuses.append({**s, "ok": False, "count": 0, "error": str(exc)[:120]})
    hidden = 0
    for cloud in list(merged):
        kept, hid = _apply_custom_rules(merged[cloud])
        hidden += hid
        merged[cloud] = kept
    total = sum(len(v) for v in merged.values())
    return {"total": total, "results": merged, "sources": statuses, "hidden": hidden}


def detect_platform(url):
    u = (url or "").lower()
    if "pan.quark.cn" in u or "quark" in u:
        return "quark"
    if "aliyundrive" in u or "alipan" in u:
        return "aliyun"
    if "115.com" in u or "115cdn" in u:
        return "115"
    if "pan.baidu" in u:
        return "baidu"
    if "cloud.189" in u:
        return "189"
    return "unknown"


def parse_share_url(url, pwd=""):
    """返回 (platform, share_id, pwd)。"""
    platform = detect_platform(url)
    q = urllib.parse.parse_qs(urllib.parse.urlparse(url).query)
    pwd = pwd or (q.get("pwd") or q.get("password") or [""])[0]
    decoded = urllib.parse.unquote(url or "")
    share_id = ""
    if platform == "quark":
        import re
        m = re.search(r"/s/([0-9a-zA-Z]+)", decoded)
        share_id = m.group(1) if m else ""
        if pwd:
            m2 = re.search(r"pwd=([0-9a-zA-Z]{4})", url or "")
            pwd = pwd or (m2.group(1) if m2 else pwd)
    elif platform == "aliyun":
        import re
        m = re.search(r"/s/([0-9a-zA-Z]+)", decoded)
        share_id = m.group(1) if m else ""
    elif platform == "115":
        import re
        m = re.search(r"/s/([0-9a-zA-Z]+)", decoded)
        share_id = m.group(1) if m else ""
    return platform, share_id, pwd


_PLATFORM_URL = {
    "quark": "https://pan.quark.cn/s/{}",
    "aliyun": "https://www.alipan.com/s/{}",
    "115": "https://115.com/s/{}",
    "baidu": "https://pan.baidu.com/s/{}",
    "189": "https://cloud.189.cn/t/{}",
}


def share_url(platform, share_id, pwd=""):
    """根据平台和分享 id 拼回可点击的网盘链接。"""
    if not share_id:
        return ""
    tpl = _PLATFORM_URL.get(platform or "")
    if not tpl:
        return ""
    url = tpl.format(share_id)
    if pwd:
        url += f"?pwd={pwd}"
    return url

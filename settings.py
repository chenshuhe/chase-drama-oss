# -*- coding: utf-8 -*-
"""运行时配置中心：数据库优先、环境变量兜底，保存后热更新到各模块。

优先级：settings 表 > 环境变量 > 内置默认值。
首次启动沿用 .env / 环境变量；在网页「设置」里保存后写入 settings 表，
之后以数据库为准（删掉对应行即可回落到环境变量）。

注意：DB_PATH、PORT 属于启动参数，不在本模块管理，改动需重启容器。
"""
import json
import os
import sqlite3
import threading
from datetime import datetime, timedelta, timezone

CN_TZ = timezone(timedelta(hours=8))

# ------------------------------------------------------------------ 字段定义
# type: text / url / int / bool / select(secret=True 时按密码处理)
GROUPS = [
    {
        "id": "basic", "title": "基础",
        "desc": "功能开关。个人自用可全部开启；只想做 strm 同步的可以关掉追剧。",
        "fields": [
            {"key": "CHASE_ENABLED", "label": "启用追剧功能", "type": "bool",
             "default": "1",
             "hint": "关闭后隐藏「追剧」页。影视同步、未匹配页不受影响；已配置的追剧仍会按间隔同步。"},
        ],
    },
    {
        "id": "emby", "title": "Emby", "test": "emby",
        "desc": "用于建库、刷新、写入 nfo 与元数据。推荐填 API Key。",
        "fields": [
            {"key": "EMBY_URL", "label": "Emby 地址", "type": "url",
             "default": "http://127.0.0.1:8096", "placeholder": "http://192.168.1.10:8096"},
            {"key": "EMBY_API_KEY", "label": "Emby API Key", "type": "text", "secret": True,
             "default": "",
             "hint": "Emby 后台 → 设置 → API 密钥。留空则用下面的账号密码登录。"},
            {"key": "EMBY_USER", "label": "Emby 用户名", "type": "text", "default": "admin"},
            {"key": "EMBY_PASS", "label": "Emby 密码", "type": "text", "secret": True, "default": ""},
        ],
    },
    {
        "id": "alist", "title": "Alist", "test": "alist",
        "desc": "应用通过 Alist 挂载网盘、列目录，strm 的播放地址也来自 Alist。",
        "fields": [
            {"key": "ALIST_URL", "label": "Alist 地址", "type": "url",
             "default": "http://127.0.0.1:5244", "placeholder": "http://192.168.1.10:5244"},
            {"key": "ALIST_TOKEN", "label": "Alist 后台 Token", "type": "text", "secret": True,
             "default": "",
             "hint": "Alist 后台获取，用于创建/删除存储。留空时尝试从 ALIST_DB 读取。"},
            {"key": "ALIST_DB", "label": "Alist 数据库路径（可选）", "type": "text", "default": "",
             "hint": "旧版 xiaoya 全家桶的 alist.db 路径，一般不用填。"},
        ],
    },
    {
        "id": "paths", "title": "媒体路径与写文件",
        "desc": "决定 strm 写到哪里、里面写什么地址。写错会导致 Emby 有条目但无法播放。",
        "fields": [
            {"key": "LIBRARY_ROOT", "label": "应用侧媒体根目录", "type": "text",
             "default": "/volume_img/xiaoya",
             "hint": "容器内能看到媒体库的路径；WRITE_MODE=local 时需与挂载进容器的路径一致。"},
            {"key": "LIB_PATH", "label": "Emby 侧媒体路径", "type": "text",
             "default": "/media/追剧",
             "hint": "Emby 容器内看到的路径，用于写入元数据、刷新条目。"},
            {"key": "EMBY_MOUNT", "label": "Emby 侧媒体根目录", "type": "text",
             "default": "/media",
             "hint": "用于把应用侧路径映射到 Emby 侧路径，通常是 LIB_PATH 的上级目录。"},
            {"key": "STREAM_BASE", "label": "strm 播放地址前缀", "type": "url", "default": "",
             "placeholder": "留空自动使用 Alist 地址 + /d",
             "hint": "必须是播放端（电视/手机上的 Emby 客户端）能访问的地址。"},
            {"key": "WRITE_MODE", "label": "写文件方式", "type": "select",
             "options": [["auto", "自动（有 docker.sock 就用 docker）"],
                         ["local", "local：容器直接写挂载目录"],
                         ["docker", "docker：通过 docker.sock 在 Emby 容器内写"]],
             "default": "auto"},
            {"key": "EMBY_CONTAINER", "label": "Emby 容器名", "type": "text", "default": "emby",
             "hint": "仅 WRITE_MODE=docker 时需要。"},
            {"key": "DOCKER_SOCK", "label": "Docker Socket", "type": "text",
             "default": "/var/run/docker.sock"},
        ],
    },
    {
        "id": "tmdb", "title": "TMDB 元数据", "test": "tmdb",
        "desc": "可选。用于补全标题、简介、评分、海报；不填则只做文件层同步。",
        "fields": [
            {"key": "TMDB_API_KEY", "label": "TMDB API Key", "type": "text", "secret": True,
             "default": "",
             "hint": "在 themoviedb.org/settings/api 免费申请。"},
            {"key": "TMDB_PROXY", "label": "TMDB 代理", "type": "text", "default": "",
             "placeholder": "http://127.0.0.1:7890",
             "hint": "直连不了 TMDB 时填写。"},
        ],
    },
    {
        "id": "pansou", "title": "网盘搜索（PanSou，可选）", "test": "pansou",
        "desc": "可选组件。用于「搜索」页与追剧的自动订阅/自动换源；可配置多个 PanSou 源，"
                "搜索结果会按链接去重合并，单个源失败不影响其它源。",
        "fields": [
            {"key": "PANSOU_SOURCES", "label": "PanSou 服务地址", "type": "list",
             "default": "[]", "placeholder": "http://192.168.1.10:8888",
             "hint": "可添加多个，例如 http://192.168.1.10:8888 与 http://192.168.1.11:8888。"
                     "本仓库 docker-compose 内置了可选服务：docker compose --profile search up -d。"},
            {"key": "PANSOU", "label": "PanSou 地址（旧字段兼容）", "type": "url", "default": "",
             "hidden": True},
        ],
    },
    {
        "id": "custom", "title": "自定义", "test": "",
        "desc": "高级扩展：追加自定义搜索源、配置搜索结果的过滤/加权规则。保存后即时生效。",
        "fields": [
            {"key": "CUSTOM_SOURCES", "label": "自定义搜索源", "type": "list",
             "default": "[]", "placeholder": "http://192.168.1.10:9000",
             "hint": "与 PanSou 接口兼容的搜索服务（/api/search 与 /api/health），会与上面的 PanSou 源合并使用。"},
            {"key": "CUSTOM_RULES", "label": "自定义规则", "type": "json",
             "default": "[]",
             "hint": "JSON 数组，每条规则：{\"name\":\"去广告\",\"field\":\"note\","
                     "\"mode\":\"keyword\",\"match\":\"广告\",\"action\":\"hide\"}。"
                     "field: note/url/source；mode: keyword/regex；action: hide（隐藏）/ boost（置顶加权）。"
                     "规则同时作用于「搜索」结果与自动订阅候选。"},
        ],
    },
    {
        "id": "advanced", "title": "高级",
        "desc": "通常保持默认即可。",
        "fields": [
            {"key": "NAME_TEMPLATE", "label": "剧集命名模板", "type": "text",
             "default": "{show}/Season {season:02d}/{show} - S{season:02d}E{ep:02d} - {title}.strm"},
            {"key": "WASH_TARGET_SCORE", "label": "自动选优清晰度阈值", "type": "int",
             "default": "1200", "min": 0, "max": 100000,
             "hint": "自动订阅换源时，低于该评分的候选不会被选中。"},
            {"key": "NOTIFY_URL", "label": "体检通知地址", "type": "text", "default": "",
             "hint": "留空则不推送。可填企业微信机器人 Webhook、Server酱地址，或任意接收 JSON {\"text\": ...} 的地址。"},
        ],
    },
]

FIELDS = {}
for _g in GROUPS:
    for _f in _g["fields"]:
        _f.setdefault("env", _f["key"])
        FIELDS[_f["key"]] = _f

_lock = threading.Lock()
_db_path = None


# ------------------------------------------------------------------ 存储
def _connect():
    conn = sqlite3.connect(_db_path, timeout=30)
    conn.row_factory = sqlite3.Row
    return conn


def init(db_path):
    """由 bootstrap 调用；建表并确保可读。"""
    global _db_path
    _db_path = db_path
    conn = _connect()
    conn.execute("""
        CREATE TABLE IF NOT EXISTS settings (
            key TEXT PRIMARY KEY,
            value TEXT,
            updated_at TEXT
        )""")
    conn.commit()
    conn.close()


def _now():
    return datetime.now(CN_TZ).strftime("%Y-%m-%d %H:%M:%S")


def stored():
    if not _db_path:
        return {}
    conn = _connect()
    try:
        return {r["key"]: r["value"] for r in conn.execute("SELECT key, value FROM settings")}
    finally:
        conn.close()


def resolved():
    """DB > 环境变量 > 默认值，返回全部字段的字符串值。"""
    db = stored()
    out = {}
    for key, f in FIELDS.items():
        if key in db:
            out[key] = db[key] if db[key] is not None else ""
        else:
            out[key] = os.environ.get(f.get("env", key), f.get("default", ""))
    # 旧版单地址 PANSOU 兼容：新字段为空时回落到旧值（DB > 环境变量）
    if not _parse_list(out.get("PANSOU_SOURCES")):
        legacy = (db.get("PANSOU") or os.environ.get("PANSOU") or "").strip()
        out["PANSOU_SOURCES"] = json.dumps([legacy]) if legacy else "[]"
    return out


def get(key, default=None):
    v = resolved().get(key)
    return default if v is None else v


def _parse_list(raw):
    """list 类型统一解析成字符串数组。"""
    if isinstance(raw, (list, tuple)):
        arr = raw
    else:
        try:
            arr = json.loads(raw or "[]")
        except (TypeError, ValueError):
            arr = []
    out = []
    for it in arr:
        u = str(it or "").strip()
        if u:
            out.append(u)
    return out


def _parse_rules(raw):
    """json 类型规则：返回清洗后的规则数组；非法条目忽略。"""
    if isinstance(raw, (list, tuple)):
        arr = raw
    else:
        try:
            arr = json.loads(raw or "[]")
        except (TypeError, ValueError):
            arr = []
    out = []
    for it in arr:
        if not isinstance(it, dict):
            continue
        match = str(it.get("match") or "").strip()
        if not match:
            continue
        mode = str(it.get("mode") or "keyword").strip().lower()
        action = str(it.get("action") or "hide").strip().lower()
        field = str(it.get("field") or "note").strip().lower()
        if mode not in ("keyword", "regex") or action not in ("hide", "boost") \
                or field not in ("note", "url", "source"):
            continue
        out.append({"name": str(it.get("name") or "").strip() or match[:24],
                    "enabled": bool(it.get("enabled", True)),
                    "field": field, "mode": mode, "match": match, "action": action})
    return out


def sources_from(mapping):
    """从字符串配置映射里解析出去重后的搜索源列表。"""
    urls = []
    for u in _parse_list(mapping.get("PANSOU_SOURCES")):
        if u not in urls:
            urls.append(u)
    for u in _parse_list(mapping.get("CUSTOM_SOURCES")):
        if u not in urls:
            urls.append(u)
    return urls


def get_bool(key):
    return str(get(key, "")).strip().lower() in ("1", "true", "yes", "on")


def get_int(key):
    try:
        return int(str(get(key, "0")).strip() or 0)
    except (TypeError, ValueError):
        return 0


# ------------------------------------------------------------------ 保存
def _validate_one(key, raw):
    f = FIELDS.get(key)
    if not f:
        return None, f"未知配置项: {key}"
    val = "" if raw is None else str(raw).strip()
    typ = f.get("type")
    if typ == "url" and val:
        if not (val.startswith("http://") or val.startswith("https://")):
            return None, f"{f['label']} 需要以 http:// 或 https:// 开头"
        val = val.rstrip("/")
    if typ == "int" and val != "":
        try:
            num = int(val)
        except ValueError:
            return None, f"{f['label']} 需要填写整数"
        if "min" in f and num < f["min"]:
            return None, f"{f['label']} 不能小于 {f['min']}"
        if "max" in f and num > f["max"]:
            return None, f"{f['label']} 不能大于 {f['max']}"
        val = str(num)
    if typ == "bool":
        val = "1" if val.lower() in ("1", "true", "yes", "on") else "0"
    if typ == "select":
        allowed = [o[0] for o in f.get("options") or []]
        if val not in allowed:
            return None, f"{f['label']} 取值不合法"
    if typ in ("list", "json"):
        try:
            arr = json.loads(val or "[]")
        except ValueError:
            return None, f"{f['label']} 需要是合法的 JSON 数组"
        if not isinstance(arr, list):
            return None, f"{f['label']} 需要是 JSON 数组"
        if typ == "list":
            clean = []
            for it in arr:
                u = str(it or "").strip()
                if not u:
                    continue
                if not (u.startswith("http://") or u.startswith("https://")):
                    return None, f"{f['label']} 里的地址需要以 http:// 或 https:// 开头"
                u = u.rstrip("/")
                if u not in clean:
                    clean.append(u)
            return json.dumps(clean, ensure_ascii=False), None
        # json 规则
        rules = _parse_rules(arr)
        if len(rules) != len(arr):
            # 允许空数组；有条目被忽略说明格式不对
            bad = [it for it in arr if not isinstance(it, dict) or not str(it.get("match") or "").strip()]
            if len(rules) != len(arr) and (bad or len(rules) == 0):
                return None, f"{f['label']} 有规则缺少 match 或 action/mode/field 不合法"
        return json.dumps(rules, ensure_ascii=False), None
    if key in ("EMBY_URL", "ALIST_URL") and not val:
        return None, f"{f['label']} 不能为空"
    return val, None


def save(values):
    """values: {key: 字符串 | None}。None 表示删除覆盖、回落到环境变量。"""
    if not isinstance(values, dict):
        return False, "参数格式错误"
    clean = {}
    for key, raw in values.items():
        if key not in FIELDS:
            continue
        f = FIELDS[key]
        if f.get("type") in ("list", "json") and not isinstance(raw, str):
            raw = json.dumps(raw, ensure_ascii=False)
        # 密钥留空表示「不修改」，避免页面回填时把已存的密钥清空
        if f.get("secret") and raw is not None and str(raw).strip() == "":
            continue
        if raw is None:
            clean[key] = None
            continue
        val, err = _validate_one(key, raw)
        if err:
            return False, err
        clean[key] = val
    with _lock:
        conn = _connect()
        try:
            for key, val in clean.items():
                if val is None:
                    conn.execute("DELETE FROM settings WHERE key=?", (key,))
                else:
                    conn.execute(
                        "INSERT INTO settings(key, value, updated_at) VALUES (?,?,?) "
                        "ON CONFLICT(key) DO UPDATE SET value=excluded.value, "
                        "updated_at=excluded.updated_at", (key, val, _now()))
            conn.commit()
        finally:
            conn.close()
    apply()
    return True, None


# ------------------------------------------------------------------ 生效
def apply():
    """把当前配置写回各模块的全局变量，使已运行进程立即使用新配置。"""
    v = resolved()
    try:
        import core
    except Exception:
        return

    alist = (v.get("ALIST_URL") or "http://127.0.0.1:5244").rstrip("/")
    emby = (v.get("EMBY_URL") or "http://127.0.0.1:8096").rstrip("/")
    lib_root = (v.get("LIBRARY_ROOT") or "/volume_img/xiaoya").rstrip("/")
    lib_path = (v.get("LIB_PATH") or "/media/追剧").rstrip("/")
    stream_base = (v.get("STREAM_BASE") or (alist + "/d")).rstrip("/")
    sock = v.get("DOCKER_SOCK") or "/var/run/docker.sock"
    write_mode = (v.get("WRITE_MODE") or "").strip().lower()
    if write_mode not in ("local", "docker"):
        write_mode = "docker" if os.path.exists(sock) else "local"

    core.ALIST = alist
    core.ALIST_DB = v.get("ALIST_DB") or ""
    core.EMBY = emby
    core.EMBY_API_KEY = (v.get("EMBY_API_KEY") or "").strip()
    core.EMBY_USER = v.get("EMBY_USER") or "admin"
    core.EMBY_PASS = v.get("EMBY_PASS") or ""
    srcs = [{"name": "PanSou-%d" % (i + 1), "url": u} for i, u in enumerate(sources_from(v))]
    core.PANSOU_SOURCES = srcs
    core.CUSTOM_RULES = _parse_rules(v.get("CUSTOM_RULES"))
    core.PANSOU = srcs[0]["url"] if srcs else ""
    core.DOCKER_SOCK = sock
    core.EMBY_CONTAINER = v.get("EMBY_CONTAINER") or "emby"
    core.WRITE_MODE = write_mode
    core.LIBRARY_ROOT = lib_root
    core.LIB_ROOT = lib_root + "/追剧"
    core.LIB_PATH = lib_path
    core.STREAM_BASE = stream_base

    try:
        import folders
        folders.LIBRARY_ROOT = lib_root
        folders.STREAM_BASE = stream_base
        folders.WRITE_MODE = write_mode
        folders._LO = lib_root
        folders.PENDING_LIB = os.environ.get("PENDING_LIB") or (lib_root + "/_未匹配电影")
        folders.PENDING_CF = os.environ.get("PENDING_CF") or (lib_root + "/_冲突电影")
        folders.SYNC_MOVIE = (os.environ.get("SYNC_MOVIE")
                              or (lib_root + "/电影/中国/云盘同步"))
    except Exception:
        pass

    try:
        import metadata
        metadata.TMDB_KEY = (v.get("TMDB_API_KEY") or "").strip()
        metadata.TMDB_PROXY = (v.get("TMDB_PROXY") or "").strip()
        metadata._opener = None
    except Exception:
        pass

    try:
        import enrich
        enrich.EMBY_MOUNT = (v.get("EMBY_MOUNT") or "/media").rstrip("/") or "/media"
    except Exception:
        pass

    try:
        import naming
        tpl = (v.get("NAME_TEMPLATE") or "").strip()
        naming.DEFAULT_TV_TEMPLATE = tpl or FIELDS["NAME_TEMPLATE"]["default"]
    except Exception:
        pass


# ------------------------------------------------------------------ 连接测试
def _http_json(url, timeout=8, opener=None):
    import json
    import urllib.request
    req = urllib.request.Request(url, headers={"User-Agent": "chase-drama/1.0"})
    op = opener or urllib.request.build_opener()
    with op.open(req, timeout=timeout) as resp:
        raw = resp.read(65536)
        status = resp.status
    try:
        return status, json.loads(raw.decode("utf-8", "replace"))
    except ValueError:
        return status, {}


def _err_text(exc):
    import socket
    import urllib.error
    if isinstance(exc, urllib.error.HTTPError):
        return f"HTTP {exc.code}（服务可达但拒绝请求，检查路径/密钥）"
    if isinstance(exc, urllib.error.URLError):
        reason = exc.reason
        if isinstance(reason, socket.timeout):
            return "连接超时（地址或端口不对，或被防火墙拦截）"
        return f"连接失败：{reason}"
    if isinstance(exc, socket.timeout):
        return "连接超时"
    return str(exc)


def test(target, values=None):
    """用「未保存的表单值 + 已存配置」测试连通性，返回 [{target, ok, msg}]。"""
    merged = resolved()
    for k, v in (values or {}).items():
        if k in FIELDS and v is not None and not (FIELDS[k].get("secret") and str(v).strip() == ""):
            merged[k] = str(v).strip()

    alist = (merged.get("ALIST_URL") or "").rstrip("/")
    emby = (merged.get("EMBY_URL") or "").rstrip("/")
    tmdb_key = (merged.get("TMDB_API_KEY") or "").strip()
    proxy = (merged.get("TMDB_PROXY") or "").strip()
    targets = ["alist", "emby", "tmdb", "pansou"] if target in (None, "", "all") else [target]
    out = []

    for t in targets:
        if t == "alist":
            if not alist:
                out.append({"target": t, "ok": False, "msg": "未填写 Alist 地址"})
                continue
            try:
                status, data = _http_json(alist + "/api/public/settings")
                if data.get("code") == 200:
                    out.append({"target": t, "ok": True,
                                "msg": f"Alist 正常（{data.get('data', {}).get('site_title') or '已连接'}）"})
                else:
                    out.append({"target": t, "ok": status < 500,
                                "msg": f"Alist 有响应但返回异常（code={data.get('code')}）"})
            except Exception as exc:
                out.append({"target": t, "ok": False, "msg": _err_text(exc)})
        elif t == "emby":
            if not emby:
                out.append({"target": t, "ok": False, "msg": "未填写 Emby 地址"})
                continue
            try:
                status, data = _http_json(emby + "/System/Info/Public")
                name = data.get("ServerName") or "Emby"
                ver = data.get("Version") or ""
                out.append({"target": t, "ok": True, "msg": f"Emby 正常（{name} {ver}）".strip()})
            except Exception as exc:
                out.append({"target": t, "ok": False, "msg": _err_text(exc)})
        elif t == "tmdb":
            if not tmdb_key:
                out.append({"target": t, "ok": False, "msg": "未填写 TMDB API Key"})
                continue
            try:
                import urllib.parse
                import urllib.request
                opener = None
                if proxy:
                    opener = urllib.request.build_opener(
                        urllib.request.ProxyHandler({"http": proxy, "https": proxy}))
                qs = urllib.parse.urlencode({"api_key": tmdb_key})
                status, data = _http_json(
                    "https://api.themoviedb.org/3/configuration?" + qs, opener=opener)
                if data.get("images"):
                    out.append({"target": t, "ok": True, "msg": "TMDB 正常"})
                else:
                    out.append({"target": t, "ok": False, "msg": "TMDB 返回异常，检查 Key/代理"})
            except Exception as exc:
                out.append({"target": t, "ok": False, "msg": _err_text(exc)})
        elif t == "pansou":
            srcs = sources_from(merged)
            if not srcs:
                out.append({"target": t, "ok": target in (None, "", "all"),
                            "msg": "未配置（可选组件，不影响影视同步）"})
                continue
            details = []
            any_ok = False
            for u in srcs:
                try:
                    status, data = _http_json(u + "/api/health")
                    if data.get("status") == "ok":
                        any_ok = True
                        details.append(f"{u} 正常（插件 {data.get('plugin_count', 0)} 个）")
                    else:
                        details.append(f"{u} 有响应但状态异常")
                except Exception as exc:
                    details.append(f"{u} 失败：{_err_text(exc)}")
            out.append({"target": t, "ok": any_ok, "msg": "；".join(details)})
        else:
            out.append({"target": t, "ok": False, "msg": "未知测试目标"})

    return out

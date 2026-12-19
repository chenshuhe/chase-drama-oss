# -*- coding: utf-8 -*-
"""可选登录鉴权（默认关闭）。

由设置页「安全与登录」分组的 AUTH_ENABLED 开关控制：
  - 关闭（默认）：完全保持原有免登录体验，本模块不做任何拦截。
  - 开启：所有页面 / API 需登录；会话 Cookie HttpOnly + SameSite=Lax（可配 Secure）；
          状态变更请求校验完整 Origin（scheme + hostname + port），服务端不开放 CORS，以此抵御 CSRF。
  - 登录失败限流：同一客户端 IP 在窗口期内连续失败达到上限后暂时锁定，返回 429。

密码用 settings.hash_password 以 PBKDF2 哈希保存，绝不落明文。
未设置密码时鉴权自动不生效，避免把用户锁在门外。
"""
import os
import secrets
import threading
import time
import urllib.parse

from flask import jsonify, redirect, render_template, request, session

import settings

THEME_IDS = {"classic", "editorial", "cards", "midnight", "atelier"}


def _current_theme():
    theme = (settings.get("UI_THEME") or "classic").strip().lower()
    return theme if theme in THEME_IDS else "classic"

PUBLIC_PREFIXES = ("/static/",)
PUBLIC_PATHS = ("/login", "/logout", "/health", "/favicon.ico", "/api/auth/state")

# 登录失败限流参数（可用环境变量覆盖，默认 5 次失败锁 5 分钟）
MAX_FAILS = int(os.environ.get("AUTH_MAX_FAILS", "5") or 5)
FAIL_WINDOW = int(os.environ.get("AUTH_FAIL_WINDOW", "300") or 300)
LOCK_SECONDS = int(os.environ.get("AUTH_LOCK_SECONDS", "300") or 300)

_fails = {}          # client_ip -> [失败时间戳...]
_fail_lock = threading.Lock()


def _enabled():
    return settings.get_bool("AUTH_ENABLED") and bool(settings.get("AUTH_PASS"))


def _logged_in():
    return bool(session.get("auth_ok"))


def _client_ip():
    """客户端 IP：仅在显式信任反向代理时读取 X-Forwarded-For。"""
    if settings.get_bool("AUTH_TRUST_PROXY"):
        xff = request.headers.get("X-Forwarded-For") or ""
        first = xff.split(",")[0].strip()
        if first:
            return first
    return request.remote_addr or "unknown"


def _rate_allowed(ip):
    now = time.time()
    with _fail_lock:
        arr = [t for t in _fails.get(ip, []) if now - t < FAIL_WINDOW]
        if arr:
            _fails[ip] = arr
        else:
            _fails.pop(ip, None)
        if len(arr) >= MAX_FAILS:
            # 锁定到最早一次失败滑出窗口（且不超过 LOCK_SECONDS）
            oldest = arr[0]
            wait = int(min(LOCK_SECONDS, max(1, FAIL_WINDOW - (now - oldest)))) + 1
            return False, wait
    return True, 0


def _record_fail(ip):
    with _fail_lock:
        arr = _fails.setdefault(ip, [])
        arr.append(time.time())
        # 防止大量随机 IP 撑爆内存
        if len(_fails) > 5000:
            cutoff = time.time() - FAIL_WINDOW
            for k in list(_fails):
                if not _fails[k] or _fails[k][-1] < cutoff:
                    _fails.pop(k, None)
        return len(arr)


def _clear_fails(ip):
    with _fail_lock:
        _fails.pop(ip, None)


def _norm_origin(value):
    """把 origin/URL 规范化为 (scheme, hostname, port)；不合法返回 None。"""
    try:
        p = urllib.parse.urlsplit(str(value or "").strip())
    except ValueError:
        return None
    if p.scheme not in ("http", "https") or not p.hostname:
        return None
    if p.username or p.password:
        return None
    scheme = p.scheme.lower()
    try:
        port = p.port
    except ValueError:
        return None
    if port is None:
        port = 443 if scheme == "https" else 80
    return (scheme, p.hostname.lower(), int(port))


def _request_origin():
    scheme = (request.scheme or "http").lower()
    if settings.get_bool("AUTH_TRUST_PROXY"):
        xfp = (request.headers.get("X-Forwarded-Proto") or "").split(",")[0].strip().lower()
        if xfp in ("http", "https"):
            scheme = xfp
    host = (request.host or "").lower()
    return _norm_origin("%s://%s" % (scheme, host))


def _trusted_origins():
    raw = (settings.get("AUTH_TRUSTED_ORIGINS") or "").strip()
    out = set()
    for part in raw.split(","):
        o = _norm_origin(part)
        if o:
            out.add(o)
    return out


def _origin_ok():
    """同源/可信来源校验：完整比较 scheme + hostname + port。

    - 带 Origin：必须等于当前请求 origin 或在 AUTH_TRUSTED_ORIGINS 中。
    - 无 Origin 但有 Referer：用 Referer 做同样校验（兼容旧浏览器/部分表单提交）。
    - 两者都没有：非浏览器客户端（curl / 服务端调用），放行，由 SameSite Cookie 兜底。
    """
    req_origin = _request_origin()
    if req_origin is None:
        return False
    allowed = {req_origin} | _trusted_origins()
    origin = request.headers.get("Origin")
    if origin:
        o = _norm_origin(origin)
        return bool(o) and o in allowed
    ref = request.headers.get("Referer")
    if ref:
        r = _norm_origin(ref)
        return bool(r) and r in allowed
    return True


def init_app(app):
    # 会话签名密钥持久化，容器重启后登录态不失效
    key = (settings.get("SESSION_SECRET") or "").strip()
    if not key:
        key = secrets.token_hex(32)
        settings.save({"SESSION_SECRET": key})
    app.secret_key = key
    app.config.update(
        SESSION_COOKIE_HTTPONLY=True,
        SESSION_COOKIE_SAMESITE="Lax",
        SESSION_COOKIE_NAME="chase_session",
        SESSION_COOKIE_SECURE=bool(settings.get_bool("AUTH_COOKIE_SECURE")),
        MAX_CONTENT_LENGTH=4 * 1024 * 1024,
    )

    @app.before_request
    def _guard():
        # Cookie Secure 可在设置页热更新
        try:
            app.config["SESSION_COOKIE_SECURE"] = bool(settings.get_bool("AUTH_COOKIE_SECURE"))
        except Exception:
            pass
        if not _enabled():
            return None
        path = request.path
        if path in PUBLIC_PATHS or any(path.startswith(p) for p in PUBLIC_PREFIXES):
            return None
        if _logged_in():
            if request.method in ("POST", "PUT", "PATCH", "DELETE") and not _origin_ok():
                return jsonify({"ok": False, "msg": "跨站请求被拒绝"}), 403
            return None
        if path.startswith("/api/") or path == "/":
            return jsonify({"ok": False, "msg": "需要登录", "login": True}), 401
        return redirect("/login?next=" + urllib.parse.quote(path))

    @app.route("/login", methods=["GET", "POST"])
    def login_view():
        if not _enabled():
            return redirect("/")
        err = ""
        if request.method == "POST":
            ip = _client_ip()
            allowed, wait = _rate_allowed(ip)
            if not allowed:
                err = "登录尝试过于频繁，请 %d 秒后再试" % wait
                resp = app.make_response(render_template("login.html", error=err, theme=_current_theme()))
                resp.status_code = 429
                resp.headers["Retry-After"] = str(wait)
                return resp
            form = request.get_json(silent=True) or request.form
            user = str(form.get("username") or "").strip()
            pw = str(form.get("password") or "")
            want_user = (settings.get("AUTH_USER") or "admin").strip()
            want_hash = settings.get("AUTH_PASS") or ""
            if secrets.compare_digest(user, want_user) and settings.verify_password(pw, want_hash):
                _clear_fails(ip)
                session.clear()
                session["auth_ok"] = True
                nxt = request.args.get("next") or "/"
                if not nxt.startswith("/") or nxt.startswith("//"):
                    nxt = "/"
                return redirect(nxt)
            n = _record_fail(ip)
            # 只记录来源与用户名（截断），绝不记录密码内容
            print("[auth] 登录失败 ip=%s user=%s 次数=%d" % (ip, user[:40], n), flush=True)
            err = "用户名或密码不正确"
            if n >= MAX_FAILS:
                _, wait = _rate_allowed(ip)
                err = "登录尝试过于频繁，请 %d 秒后再试" % wait
                resp = app.make_response(render_template("login.html", error=err, theme=_current_theme()))
                resp.status_code = 429
                resp.headers["Retry-After"] = str(wait)
                return resp
        return render_template("login.html", error=err, theme=_current_theme())

    @app.route("/logout")
    def logout_view():
        session.clear()
        return redirect("/login")

    @app.get("/api/auth/state")
    def auth_state():
        return jsonify({"ok": True, "enabled": _enabled(), "logged_in": _logged_in()})

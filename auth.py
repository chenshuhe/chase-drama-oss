# -*- coding: utf-8 -*-
"""可选登录鉴权（默认关闭）。

由设置页「安全与登录」分组的 AUTH_ENABLED 开关控制：
  - 关闭（默认）：完全保持原有免登录体验，本模块不做任何拦截。
  - 开启：所有页面 / API 需登录；会话 Cookie HttpOnly + SameSite=Lax；
          状态变更请求校验 Origin 同源，服务端不开放 CORS，以此抵御 CSRF。

密码用 settings.hash_password 以 PBKDF2 哈希保存，绝不落明文。
未设置密码时鉴权自动不生效，避免把用户锁在门外。
"""
import secrets
import urllib.parse

from flask import jsonify, redirect, render_template, request, session

import settings

PUBLIC_PREFIXES = ("/static/",)
PUBLIC_PATHS = ("/login", "/logout", "/health", "/favicon.ico", "/api/auth/state")


def _enabled():
    return settings.get_bool("AUTH_ENABLED") and bool(settings.get("AUTH_PASS"))


def _logged_in():
    return bool(session.get("auth_ok"))


def _origin_ok():
    """同源校验：带 Origin 时必须与 Host 一致；同源请求通常不带 Origin，
    此时依赖 SameSite=Lax 的 Cookie 策略 + 服务端不开放 CORS。"""
    origin = request.headers.get("Origin")
    if not origin:
        return True
    p = urllib.parse.urlsplit(origin)
    host = (request.host or "").split(":")[0].lower()
    return not p.hostname or p.hostname.lower() == host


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
        MAX_CONTENT_LENGTH=4 * 1024 * 1024,
    )

    @app.before_request
    def _guard():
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
            form = request.get_json(silent=True) or request.form
            user = str(form.get("username") or "").strip()
            pw = str(form.get("password") or "")
            want_user = (settings.get("AUTH_USER") or "admin").strip()
            want_hash = settings.get("AUTH_PASS") or ""
            if secrets.compare_digest(user, want_user) and settings.verify_password(pw, want_hash):
                session.clear()
                session["auth_ok"] = True
                nxt = request.args.get("next") or "/"
                if not nxt.startswith("/") or nxt.startswith("//"):
                    nxt = "/"
                return redirect(nxt)
            err = "用户名或密码不正确"
        return render_template("login.html", error=err)

    @app.route("/logout")
    def logout_view():
        session.clear()
        return redirect("/login")

    @app.get("/api/auth/state")
    def auth_state():
        return jsonify({"ok": True, "enabled": _enabled(), "logged_in": _logged_in()})

# -*- coding: utf-8 -*-
"""认证强化测试：登录失败限流、完整 Origin 校验、可信来源、Secure Cookie。"""
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from flask import Flask

import auth
import settings

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


class AuthHardeningTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.old_db = settings._db_path
        settings.init(os.path.join(self.tmp.name, "auth.db"))
        settings.save({"AUTH_ENABLED": "1", "AUTH_USER": "admin",
                       "AUTH_PASS": "SecretPass123"})
        app = Flask("auth_test", template_folder=os.path.join(ROOT, "templates"))
        app.config["TESTING"] = True
        auth.init_app(app)

        @app.route("/api/ping", methods=["POST"])
        def ping():
            return {"ok": True}

        self.app = app
        self.client = app.test_client()
        auth._clear_fails("127.0.0.1")

    def tearDown(self):
        auth._clear_fails("127.0.0.1")
        settings._db_path = self.old_db
        self.tmp.cleanup()

    def _login(self, pw="SecretPass123"):
        return self.client.post("/login", data={"username": "admin", "password": pw})

    def test_login_rate_limit_and_retry_after(self):
        for i in range(auth.MAX_FAILS):
            r = self.client.post("/login", data={"username": "admin", "password": "bad"})
            if i < auth.MAX_FAILS - 1:
                self.assertEqual(r.status_code, 200)
            else:
                self.assertEqual(r.status_code, 429)
                self.assertIn("Retry-After", r.headers)
        # 锁定期内即使密码正确也被拒
        r = self.client.post("/login", data={"username": "admin", "password": "SecretPass123"})
        self.assertEqual(r.status_code, 429)
        self.assertIn("Retry-After", r.headers)

    def test_success_clears_failures(self):
        for _ in range(auth.MAX_FAILS - 1):
            self.client.post("/login", data={"username": "admin", "password": "bad"})
        r = self.client.post("/login", data={"username": "admin", "password": "SecretPass123"})
        self.assertEqual(r.status_code, 302)
        # 计数已清零：还能再失败 MAX_FAILS-1 次而不被锁
        for _ in range(auth.MAX_FAILS - 1):
            r = self.client.post("/login", data={"username": "admin", "password": "bad"})
            self.assertEqual(r.status_code, 200)

    def test_origin_scheme_and_port_checked(self):
        self.assertEqual(self._login().status_code, 302)
        # 同源 → 允许
        r = self.client.post("/api/ping", headers={"Origin": "http://localhost"})
        self.assertEqual(r.status_code, 200)
        # 端口不同 → 拒绝
        r = self.client.post("/api/ping", headers={"Origin": "http://localhost:9999"})
        self.assertEqual(r.status_code, 403)
        # 协议不同 → 拒绝
        r = self.client.post("/api/ping", headers={"Origin": "https://localhost"})
        self.assertEqual(r.status_code, 403)
        # 域名不同 → 拒绝
        r = self.client.post("/api/ping", headers={"Origin": "http://evil.example"})
        self.assertEqual(r.status_code, 403)
        # Referer 不同源也拒绝
        r = self.client.post("/api/ping", headers={"Referer": "http://evil.example/page"})
        self.assertEqual(r.status_code, 403)

    def test_trusted_origins(self):
        settings.save({"AUTH_TRUSTED_ORIGINS": "https://drama.example.com"})
        self.assertEqual(self._login().status_code, 302)
        r = self.client.post("/api/ping", headers={"Origin": "https://drama.example.com"})
        self.assertEqual(r.status_code, 200)
        r = self.client.post("/api/ping", headers={"Origin": "https://drama.example.com:8443"})
        self.assertEqual(r.status_code, 403)

    def test_trusted_origins_validation(self):
        ok, err = settings.save({"AUTH_TRUSTED_ORIGINS": "ftp://bad.example"})
        self.assertFalse(ok)
        ok, err = settings.save({"AUTH_TRUSTED_ORIGINS": "https://ok.example/path"})
        self.assertFalse(ok)
        ok, err = settings.save({"AUTH_TRUSTED_ORIGINS": "https://ok.example,http://192.168.1.2:5152/"})
        self.assertTrue(ok, err)
        self.assertEqual(settings.get("AUTH_TRUSTED_ORIGINS"),
                         "https://ok.example,http://192.168.1.2:5152")

    def test_secure_cookie_config(self):
        settings.save({"AUTH_COOKIE_SECURE": "1"})
        r = self._login()
        self.assertEqual(r.status_code, 302)
        sc = r.headers.get("Set-Cookie") or ""
        self.assertIn("Secure", sc)
        settings.save({"AUTH_COOKIE_SECURE": "0"})
        r = self.client.post("/login", data={"username": "admin", "password": "SecretPass123"})
        sc = r.headers.get("Set-Cookie") or ""
        self.assertNotIn("Secure", sc)


if __name__ == "__main__":
    unittest.main()

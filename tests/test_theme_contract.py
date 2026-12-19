# -*- coding: utf-8 -*-
"""Theme routing contract: five persisted themes must render every page shell."""
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

os.environ.setdefault("DB_PATH", os.path.join(tempfile.gettempdir(), "chase-theme-contract-import.db"))
import settings

settings.init(os.path.join(tempfile.gettempdir(), "chase-theme-contract-import.db"))
import app as A


class ThemeContractTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.old_db = A.DB_PATH
        self.old_settings_db = settings._db_path
        A.DB_PATH = os.path.join(self.tmp.name, "chase.db")
        settings.init(A.DB_PATH)
        A.init_db()
        self.client = A.app.test_client()

    def tearDown(self):
        try:
            settings.save({"AUTH_ENABLED": "0"})
        except Exception:
            pass
        A.DB_PATH = self.old_db
        settings._db_path = self.old_settings_db
        self.tmp.cleanup()

    def test_five_themes_render_home_pending_and_login(self):
        self.assertEqual(
            set(A.THEMES),
            {"classic", "editorial", "cards", "midnight", "atelier"},
        )
        for theme in A.THEMES:
            with self.subTest(theme=theme):
                resp = self.client.post("/api/theme", json={"theme": theme})
                self.assertEqual(resp.status_code, 200)
                self.assertEqual(resp.get_json()["theme"], theme)

                home = self.client.get("/")
                self.assertEqual(home.status_code, 200)
                html = home.get_data(as_text=True)
                self.assertIn('data-theme="%s"' % theme, html)
                self.assertIn("/static/app-core.js", html)
                for label in A.THEME_LABELS.values():
                    self.assertIn(label, html)

                pending = self.client.get("/pending")
                self.assertEqual(pending.status_code, 200)
                self.assertIn('data-theme="%s"' % theme, pending.get_data(as_text=True))

                settings.save({"AUTH_ENABLED": "1", "AUTH_PASS": "testpass123"})
                login = self.client.get("/login")
                self.assertEqual(login.status_code, 200)
                self.assertIn('data-theme="%s"' % theme, login.get_data(as_text=True))
                settings.save({"AUTH_ENABLED": "0"})

    def test_invalid_theme_is_rejected(self):
        resp = self.client.post("/api/theme", json={"theme": "not-a-theme"})
        self.assertEqual(resp.status_code, 400)
        self.assertFalse(resp.get_json()["ok"])

    def test_theme_layout_overrides_exist_for_new_themes(self):
        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

        def read(name):
            with open(os.path.join(root, "templates", name), encoding="utf-8") as stream:
                return stream.read()

        self.assertIn('body[data-theme="midnight"]', read("index.html"))
        self.assertIn('body[data-theme="midnight"]', read("theme-editorial.html"))
        cards = read("theme-cards.html")
        self.assertIn('body[data-theme="midnight"]', cards)
        self.assertIn('body[data-theme="atelier"]', cards)
        pending = read("pending.html")
        self.assertIn('body[data-theme="midnight"]', pending)
        self.assertIn('body[data-theme="atelier"]', pending)

    def test_new_themes_use_distinct_layout_families(self):
        titles = {}
        document_titles = {}
        for theme in A.THEMES:
            self.client.post("/api/theme", json={"theme": theme})
            html = self.client.get("/").get_data(as_text=True)
            titles[theme] = (
                "editorial" if '<div class="layout">' in html
                else "cards" if '<nav class="tabbar"' in html
                else "classic"
            )
            marker = html.split("<title>", 1)[1].split("</title>", 1)[0] if "<title>" in html else ""
            document_titles[theme] = marker
        self.assertEqual(titles, {
            "classic": "classic",
            "editorial": "editorial",
            "cards": "cards",
            "midnight": "editorial",
            "atelier": "cards",
        })
        self.assertEqual(document_titles["midnight"], "追剧助手 · 深海控制台")
        self.assertEqual(document_titles["atelier"], "追剧助手 · 影像典藏")


if __name__ == "__main__":
    unittest.main()

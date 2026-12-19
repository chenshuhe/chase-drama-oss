# -*- coding: utf-8 -*-
"""Regression checks for unified show names and TMDB candidate search."""
import json
import os
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

os.environ.setdefault("DB_PATH", os.path.join(tempfile.gettempdir(), "chase-tmdb-unified-import.db"))
import settings

settings.init(os.path.join(tempfile.gettempdir(), "chase-tmdb-unified-import.db"))
import app as A
import enrich
import metadata as M


class TmdbMetadataTest(unittest.TestCase):
    def setUp(self):
        M.clear_lookup_cache()
        self.old_key = M.TMDB_KEY
        self.old_proxy = M.TMDB_PROXY

    def tearDown(self):
        M.TMDB_KEY = self.old_key
        M.TMDB_PROXY = self.old_proxy
        M._opener = None
        M.clear_lookup_cache()

    def test_candidate_search_requires_key(self):
        M.TMDB_KEY = ""
        with self.assertRaisesRegex(RuntimeError, "TMDB API Key"):
            M.search_tv_list("喜人奇妙夜")

    def test_candidate_search_propagates_network_error(self):
        M.TMDB_KEY = "test-key"
        with mock.patch.object(M, "tmdb", side_effect=RuntimeError("TMDB 连接失败")):
            with self.assertRaisesRegex(RuntimeError, "TMDB 连接失败"):
                M.search_tv_list("喜人奇妙夜")

    def test_candidate_search_returns_compact_items(self):
        M.TMDB_KEY = "test-key"
        payload = {"results": [{
            "id": 257161, "name": "喜人奇妙夜", "original_name": "喜人奇妙夜",
            "first_air_date": "2024-06-28", "overview": "简介", "poster_path": "/p.jpg",
            "vote_average": 8.1,
        }]}
        with mock.patch.object(M, "tmdb", return_value=payload) as search:
            items = M.search_tv_list("喜人奇妙夜")
        search.assert_called_once()
        self.assertEqual(items[0]["id"], 257161)
        self.assertEqual(items[0]["name"], "喜人奇妙夜")
        self.assertEqual(items[0]["year"], "2024")

    def test_series_detail_returns_sorted_seasons(self):
        M.TMDB_KEY = "test-key"
        payload = {
            "id": 257161, "name": "喜人奇妙夜", "original_name": "喜人奇妙夜",
            "first_air_date": "2024-06-28", "overview": "简介", "poster_path": "/p.jpg",
            "vote_average": 8.1, "number_of_seasons": 2,
            "seasons": [
                {"season_number": 2, "name": "第 2 季", "episode_count": 8, "air_date": "2025-01-01"},
                {"season_number": 0, "name": "特别篇", "episode_count": 1},
                {"season_number": 1, "name": "第 1 季", "episode_count": 10, "air_date": "2024-06-28"},
            ],
        }
        with mock.patch.object(M, "tmdb", return_value=payload):
            detail = M.series_detail(257161)
        self.assertEqual(detail["name"], "喜人奇妙夜")
        self.assertEqual([x["season_number"] for x in detail["seasons"]], [0, 1, 2])
        self.assertEqual(detail["seasons"][-1]["episode_count"], 8)

    def test_guide_mode_defaults_auto_for_tmdb_bound_show(self):
        with mock.patch.dict(os.environ, {"TMDB_GUIDE": ""}):
            with mock.patch("builtins.open", side_effect=OSError):
                self.assertEqual(A._guide_mode({"tmdb_id": 257161}), "auto")
                self.assertEqual(A._guide_mode({}), "off")
        with mock.patch.dict(os.environ, {"TMDB_GUIDE": "off"}):
            self.assertEqual(A._guide_mode({"tmdb_id": 257161}), "off")


class TmdbApiTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.old_db = A.DB_PATH
        self.old_settings_db = settings._db_path
        self.old_key = M.TMDB_KEY
        A.DB_PATH = os.path.join(self.tmp.name, "chase.db")
        settings.init(A.DB_PATH)
        A.init_db()
        self.client = A.app.test_client()

    def tearDown(self):
        A.DB_PATH = self.old_db
        settings._db_path = self.old_settings_db
        M.TMDB_KEY = self.old_key
        M.clear_lookup_cache()
        self.tmp.cleanup()

    def test_candidates_without_key_returns_config_message(self):
        M.TMDB_KEY = ""
        response = self.client.get("/api/tmdb/candidates?kw=喜人奇妙夜&kind=tv")
        self.assertEqual(response.status_code, 503)
        self.assertIn("TMDB API Key", response.get_json()["msg"])

    def test_candidates_upstream_error_is_reported(self):
        M.TMDB_KEY = "test-key"
        with mock.patch.object(A.metadata, "search_tv_list", side_effect=RuntimeError("TMDB 连接失败")):
            response = self.client.get("/api/tmdb/candidates?kw=喜人奇妙夜&kind=tv")
        self.assertEqual(response.status_code, 502)
        self.assertIn("TMDB 连接失败", response.get_json()["msg"])

    def test_candidates_returns_recommended_item(self):
        M.TMDB_KEY = "test-key"
        item = {"id": 257161, "name": "喜人奇妙夜", "original": "喜人奇妙夜", "year": "2024"}
        with mock.patch.object(A.metadata, "search_tv_list", return_value=[item]):
            response = self.client.get("/api/tmdb/candidates?kw=喜人奇妙夜&kind=tv")
        body = response.get_json()
        self.assertEqual(response.status_code, 200)
        self.assertEqual(body["recommended"]["id"], 257161)
        self.assertEqual(body["items"][0]["match"], "exact")

    def test_series_detail_endpoint_returns_seasons(self):
        M.TMDB_KEY = "test-key"
        item = {"id": 257161, "name": "喜人奇妙夜", "seasons": [
            {"season_number": 1, "name": "第 1 季", "episode_count": 10},
            {"season_number": 2, "name": "第 2 季", "episode_count": 8},
        ]}
        with mock.patch.object(A.metadata, "series_detail", return_value=item):
            response = self.client.get("/api/tmdb/series/257161")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json()["item"]["seasons"][1]["season_number"], 2)

    def test_series_detail_endpoint_errors(self):
        M.TMDB_KEY = ""
        response = self.client.get("/api/tmdb/series/257161")
        self.assertEqual(response.status_code, 503)
        M.TMDB_KEY = "test-key"
        with mock.patch.object(A.metadata, "series_detail", return_value={}):
            response = self.client.get("/api/tmdb/series/999999")
        self.assertEqual(response.status_code, 404)

    def test_add_keeps_tmdb_name_and_search_name_separate(self):
        with mock.patch.object(A.metadata, "search_series",
                               return_value={"id": 257161, "name": "喜人奇妙夜"}), \
                mock.patch.object(A, "submit_sync", return_value={}):
            response = self.client.post("/api/shows", json={
                "name": "喜人", "search_kw": "网盘别名", "tmdb_name": "喜人",
                "auto": True, "kind": "tv", "interval_min": 10,
            })
        self.assertEqual(response.status_code, 200)
        conn = A.get_db()
        row = conn.execute("SELECT * FROM shows WHERE id=?", (response.get_json()["id"],)).fetchone()
        conn.close()
        self.assertEqual(row["name"], "喜人奇妙夜")
        self.assertEqual(row["search_kw"], "网盘别名")
        self.assertEqual(row["tmdb_name"], "喜人奇妙夜")
        self.assertEqual(row["tmdb_id"], 257161)

    def test_add_search_name_defaults_to_tmdb_name(self):
        with mock.patch.object(A.metadata, "search_series",
                               return_value={"id": 257161, "name": "喜人奇妙夜"}), \
                mock.patch.object(A, "submit_sync", return_value={}):
            response = self.client.post("/api/shows", json={
                "tmdb_name": "喜人奇妙夜", "search_kw": "",
                "auto": True, "kind": "tv", "interval_min": 10,
            })
        self.assertEqual(response.status_code, 200)
        conn = A.get_db()
        row = conn.execute("SELECT * FROM shows WHERE id=?", (response.get_json()["id"],)).fetchone()
        conn.close()
        self.assertEqual(row["name"], "喜人奇妙夜")
        self.assertEqual(row["tmdb_name"], "喜人奇妙夜")
        self.assertEqual(row["search_kw"], "喜人奇妙夜")

    def test_add_requires_tmdb_name(self):
        response = self.client.post("/api/shows", json={
            "name": "", "search_kw": "只有网盘搜索名", "auto": True,
        })
        self.assertEqual(response.status_code, 400)
        self.assertIn("TMDB 名称", response.get_json()["msg"])
        conn = A.get_db()
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM shows").fetchone()[0], 0)
        conn.close()

    def test_add_persists_selected_tmdb_season(self):
        with mock.patch.object(A, "submit_sync", return_value={}):
            response = self.client.post("/api/shows", json={
                "tmdb_name": "喜人奇妙夜", "tmdb_id": 257161, "tmdb_season": 2,
                "auto": True, "kind": "tv", "interval_min": 10,
            })
        self.assertEqual(response.status_code, 200)
        conn = A.get_db()
        row = conn.execute("SELECT * FROM shows WHERE id=?", (response.get_json()["id"],)).fetchone()
        conn.close()
        self.assertEqual(row["tmdb_season"], 2)

    def test_add_rejects_season_without_tmdb_id(self):
        with mock.patch.object(A.metadata, "search_series", return_value=None):
            response = self.client.post("/api/shows", json={
                "tmdb_name": "未知剧", "tmdb_season": 2,
                "auto": True, "kind": "tv", "interval_min": 10,
            })
        self.assertEqual(response.status_code, 400)
        self.assertIn("请先匹配 TMDB", response.get_json()["msg"])

    def test_auto_search_prefers_explicit_search_name(self):
        show = {"search_kw": "网盘别名", "tmdb_name": "官方剧名", "name": "官方剧名", "kind": "tv"}
        with mock.patch.object(A.metadata, "search_series",
                               return_value={"id": 1, "name": "官方剧名"}), \
                mock.patch.object(A, "pansou_search", return_value={"results": {}}) as search:
            with self.assertRaises(A.ShareEmpty):
                A.resolve_auto(show, show_id=None)
        search.assert_called_once_with("网盘别名")

    def test_auto_search_falls_back_to_tmdb_name(self):
        show = {"search_kw": "", "tmdb_name": "官方剧名", "name": "展示名", "kind": "tv"}
        with mock.patch.object(A.metadata, "search_series",
                               return_value={"id": 1, "name": "官方剧名"}), \
                mock.patch.object(A, "pansou_search", return_value={"results": {}}) as search:
            with self.assertRaises(A.ShareEmpty):
                A.resolve_auto(show, show_id=None)
        search.assert_called_once_with("官方剧名")

    def _insert_show(self):
        conn = A.get_db()
        cur = conn.execute(
            "INSERT INTO shows(name,search_kw,tmdb_name,tmdb_id,kind,enabled,auto,created_at) "
            "VALUES(?,?,?,?,?,?,?,?)",
            ("旧名", "旧搜索名", "旧标题", 999, "tv", 1, 0, "2026-01-01 00:00:00"))
        sid = cur.lastrowid
        conn.commit()
        conn.close()
        return sid

    def test_edit_keeps_tmdb_name_and_search_name_separate(self):
        sid = self._insert_show()
        with mock.patch.object(A, "_submit_job", return_value={"id": 1}):
            response = self.client.post("/api/shows/%s/edit" % sid, json={
                "name": "喜人奇妙夜", "search_kw": "网盘别名", "tmdb_name": "喜人奇妙夜",
                "tmdb_id": 257161, "auto": False, "interval_min": 15,
            })
        self.assertEqual(response.status_code, 200)
        conn = A.get_db()
        row = conn.execute("SELECT * FROM shows WHERE id=?", (sid,)).fetchone()
        conn.close()
        self.assertEqual(row["name"], "喜人奇妙夜")
        self.assertEqual(row["search_kw"], "网盘别名")
        self.assertEqual(row["tmdb_name"], "喜人奇妙夜")
        self.assertEqual(row["tmdb_id"], 257161)

    def test_edit_empty_search_name_defaults_to_tmdb_name(self):
        sid = self._insert_show()
        with mock.patch.object(A, "_submit_job", return_value={"id": 1}):
            response = self.client.post("/api/shows/%s/edit" % sid, json={
                "tmdb_name": "新标题", "search_kw": "", "tmdb_id": 257162,
                "auto": False, "interval_min": 15,
            })
        self.assertEqual(response.status_code, 200)
        conn = A.get_db()
        row = conn.execute("SELECT * FROM shows WHERE id=?", (sid,)).fetchone()
        conn.close()
        self.assertEqual(row["name"], "新标题")
        self.assertEqual(row["tmdb_name"], "新标题")
        self.assertEqual(row["search_kw"], "新标题")

    def test_edit_without_name_fields_preserves_search_name(self):
        sid = self._insert_show()
        with mock.patch.object(A, "_submit_job", return_value={"id": 1}):
            response = self.client.post("/api/shows/%s/edit" % sid, json={"interval_min": 20})
        self.assertEqual(response.status_code, 200)
        conn = A.get_db()
        row = conn.execute("SELECT * FROM shows WHERE id=?", (sid,)).fetchone()
        conn.close()
        self.assertEqual(row["interval_min"], 20)
        self.assertEqual(row["name"], "旧名")
        self.assertEqual(row["search_kw"], "旧搜索名")
        self.assertEqual(row["tmdb_name"], "旧标题")

    def test_edit_requires_tmdb_name_when_supplied_empty(self):
        sid = self._insert_show()
        response = self.client.post("/api/shows/%s/edit" % sid, json={
            "tmdb_name": "", "search_kw": "只有网盘搜索名", "interval_min": 20,
        })
        self.assertEqual(response.status_code, 400)
        self.assertIn("TMDB 名称", response.get_json()["error"])
        conn = A.get_db()
        row = conn.execute("SELECT * FROM shows WHERE id=?", (sid,)).fetchone()
        conn.close()
        self.assertEqual(row["tmdb_name"], "旧标题")
        self.assertEqual(row["search_kw"], "旧搜索名")

    def test_edit_persists_and_clears_tmdb_season(self):
        sid = self._insert_show()
        with mock.patch.object(A, "_submit_job", return_value={"id": 1}):
            response = self.client.post("/api/shows/%s/edit" % sid, json={
                "tmdb_name": "喜人奇妙夜", "tmdb_id": 257161, "tmdb_season": 2,
                "auto": False, "interval_min": 15,
            })
        self.assertEqual(response.status_code, 200)
        conn = A.get_db()
        row = conn.execute("SELECT * FROM shows WHERE id=?", (sid,)).fetchone()
        conn.close()
        self.assertEqual(row["tmdb_season"], 2)
        with mock.patch.object(A, "_submit_job", return_value={"id": 2}):
            response = self.client.post("/api/shows/%s/edit" % sid, json={
                "tmdb_name": "喜人奇妙夜", "tmdb_id": 257161, "tmdb_season": None,
                "auto": False, "interval_min": 15,
            })
        self.assertEqual(response.status_code, 200)
        conn = A.get_db()
        row = conn.execute("SELECT * FROM shows WHERE id=?", (sid,)).fetchone()
        conn.close()
        self.assertIsNone(row["tmdb_season"])

    def test_show_guide_filters_selected_season(self):
        guide = {1: [(1, "第一集", "2024-01-01")], 2: [(1, "第二季第一集", "2025-01-01")]}
        with mock.patch.object(A.metadata, "tv_guide", return_value=guide):
            selected = A._show_guide({"kind": "tv", "tmdb_id": 257161, "tmdb_season": 2})
            all_seasons = A._show_guide({"kind": "tv", "tmdb_id": 257161, "tmdb_season": None})
        self.assertEqual(sorted(selected), [2])
        self.assertEqual(sorted(all_seasons), [1, 2])

    def test_enrich_limits_episodes_to_selected_season(self):
        class FakeMeta:
            def __init__(self):
                self.merged = []
                self.images = []
                self.applied = []
            def merge_item(self, *args):
                self.merged.append(args)
                return True
            def upload_image(self, *args):
                self.images.append(args)
            def episodes(self, sid):
                return [{"ParentIndexNumber": 1}, {"ParentIndexNumber": 2}]
        meta = FakeMeta()
        tv = {"id": 257161, "name": "喜人奇妙夜", "seasons": [
            {"season_number": 1}, {"season_number": 2},
        ]}
        with mock.patch.object(enrich.M, "tv_full", return_value=tv), \
                mock.patch.object(enrich.M, "poster_and_fanart", return_value=(None, None)), \
                mock.patch.object(enrich.M, "apply_episode_metadata", return_value=4) as apply:
            ok, n, tid, want = enrich.enrich_one(
                meta, "uid", {"Id": "s1", "Name": "喜人奇妙夜"},
                with_episodes=True, tmdb_id=257161, season=2)
        self.assertTrue(ok)
        self.assertEqual((n, tid, want), (4, 257161, "喜人奇妙夜"))
        apply.assert_called_once_with(meta, "s1", 257161, 2)

    def test_add_persists_multi_season_and_episode_selection(self):
        with mock.patch.object(A, "submit_sync", return_value={}):
            response = self.client.post("/api/shows", json={
                "tmdb_name": "喜人奇妙夜", "tmdb_id": 257161,
                "tmdb_seasons": [1], "tmdb_episodes": {"2": [1, 3]},
                "auto": True, "kind": "tv", "interval_min": 10,
            })
        self.assertEqual(response.status_code, 200)
        conn = A.get_db()
        row = conn.execute("SELECT * FROM shows WHERE id=?", (response.get_json()["id"],)).fetchone()
        conn.close()
        self.assertIsNone(row["tmdb_season"])
        self.assertEqual(json.loads(row["tmdb_seasons"]), [1])
        self.assertEqual(json.loads(row["tmdb_episodes"]), {"2": [1, 3]})

    def test_add_rejects_invalid_episode_selection(self):
        response = self.client.post("/api/shows", json={
            "tmdb_name": "喜人奇妙夜", "tmdb_id": 257161,
            "tmdb_episodes": {"2": [0]}, "auto": True, "kind": "tv",
        })
        self.assertEqual(response.status_code, 400)
        self.assertIn("集数", response.get_json()["msg"])

    def test_edit_persists_and_clears_multi_selection(self):
        sid = self._insert_show()
        with mock.patch.object(A, "_submit_job", return_value={"id": 1}):
            response = self.client.post("/api/shows/%s/edit" % sid, json={
                "tmdb_name": "喜人奇妙夜", "tmdb_id": 257161,
                "tmdb_seasons": [1, 2], "tmdb_episodes": {}, "interval_min": 15,
            })
        self.assertEqual(response.status_code, 200)
        conn = A.get_db()
        row = conn.execute("SELECT * FROM shows WHERE id=?", (sid,)).fetchone()
        conn.close()
        self.assertEqual(json.loads(row["tmdb_seasons"]), [1, 2])
        with mock.patch.object(A, "_submit_job", return_value={"id": 2}):
            response = self.client.post("/api/shows/%s/edit" % sid, json={
                "tmdb_name": "喜人奇妙夜", "tmdb_id": 257161,
                "tmdb_seasons": [], "tmdb_episodes": {}, "interval_min": 15,
            })
        self.assertEqual(response.status_code, 200)
        conn = A.get_db()
        row = conn.execute("SELECT * FROM shows WHERE id=?", (sid,)).fetchone()
        conn.close()
        self.assertIsNone(row["tmdb_season"])
        self.assertIsNone(row["tmdb_seasons"])
        self.assertIsNone(row["tmdb_episodes"])

    def test_filter_guide_for_multiple_seasons_and_episodes(self):
        guide = {
            1: [(1, "第一季第一集", "2024-01-01")],
            2: [(1, "第二季第一集", "2025-01-01"), (2, "第二季第二集", "2025-01-08")],
            3: [(1, "第三季第一集", "2026-01-01"), (2, "第三季第二集", "2026-01-08")],
        }
        show = {"kind": "tv", "tmdb_id": 257161,
                "tmdb_seasons": "[2]", "tmdb_episodes": '{"3": [2]}'}
        with mock.patch.object(A.metadata, "tv_guide", return_value=guide):
            selected = A._show_guide(show)
        self.assertEqual(sorted(selected), [2, 3])
        self.assertEqual(len(selected[2]), 2)
        self.assertEqual([row[0] for row in selected[3]], [2])

    def test_enrich_multi_season_and_episode_selection(self):
        class FakeMeta:
            def __init__(self):
                self.merged = []
                self.images = []
            def merge_item(self, *args):
                self.merged.append(args)
                return True
            def upload_image(self, *args):
                self.images.append(args)
            def episodes(self, sid):
                return [{"ParentIndexNumber": 2}, {"ParentIndexNumber": 3}]
        meta = FakeMeta()
        tv = {"id": 257161, "name": "喜人奇妙夜", "seasons": [
            {"season_number": 2}, {"season_number": 3}]}
        with mock.patch.object(enrich.M, "tv_full", return_value=tv), \
                mock.patch.object(enrich.M, "poster_and_fanart", return_value=(None, None)), \
                mock.patch.object(enrich.M, "apply_episode_metadata", return_value=4) as apply:
            ok, n, tid, want = enrich.enrich_one(
                meta, "uid", {"Id": "s1", "Name": "喜人奇妙夜"},
                with_episodes=True, tmdb_id=257161,
                seasons=[2], episodes={3: [2]})
        self.assertTrue(ok)
        self.assertEqual((n, tid, want), (8, 257161, "喜人奇妙夜"))
        self.assertEqual(apply.call_args_list, [
            mock.call(meta, "s1", 257161, 2),
            mock.call(meta, "s1", 257161, 3, episodes=[2]),
        ])


class UnifiedFrontendTest(unittest.TestCase):
    def test_templates_have_separate_tmdb_and_search_name_fields(self):
        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        for name in ("index.html", "theme-editorial.html", "theme-cards.html"):
            with open(os.path.join(root, "templates", name), encoding="utf-8") as stream:
                template = stream.read()
            with self.subTest(template=name):
                self.assertEqual(template.count('id="addName"'), 1)
                self.assertEqual(template.count('id="edName"'), 1)
                self.assertEqual(template.count('id="addSearchKw"'), 1)
                self.assertEqual(template.count('id="edSearchKw"'), 1)
                for old_id in ("addTmdbName", "edTmdbName"):
                    self.assertNotIn(old_id, template)
                self.assertIn("TMDB 名称", template)
                self.assertIn("网盘搜索名称", template)
                self.assertIn("必填", template)
                self.assertIn("可选", template)
                self.assertIn("clearTmdbMatch", template)
                self.assertEqual(template.count('id="tmdbMask"'), 1)
                self.assertNotIn("tmdbPickerApplySeason", template)
                self.assertIn("tmdb-picker.js", template)
                self.assertIn("tmdbPickFoot", template)
                self.assertIn("ChaseTmdbPicker.payload", template)
                self.assertIn("tmdb_seasons", template)
                self.assertIn("tmdb_episodes", template)
            with open(os.path.join(root, "static", "tmdb-picker.js"), encoding="utf-8") as stream:
                picker = stream.read()
            self.assertIn("/api/tmdb/series/", picker)
            self.assertIn("data-tp-season-check", picker)
            self.assertIn("data-tp-ep", picker)


if __name__ == "__main__":
    unittest.main()

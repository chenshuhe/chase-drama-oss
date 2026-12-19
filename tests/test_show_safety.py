# -*- coding: utf-8 -*-
"""Regression checks for subscription filtering and non-destructive removal."""
import os
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import settings

settings.init(os.path.join(tempfile.gettempdir(), "chase-show-safety-import.db"))
import app as A


class ShowSafetyTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.old_db = A.DB_PATH
        self.old_settings_db = settings._db_path
        A.DB_PATH = os.path.join(self.tmp.name, "chase.db")
        settings.init(A.DB_PATH)
        A.init_db()
        self.client = A.app.test_client()
        conn = A.get_db()
        cur = conn.execute(
            "INSERT INTO shows(name,platform,mount_path,storage_id,emby_id,enabled,"
            "created_at,last_sync,last_msg,ep_count,auto) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
            ("测试剧", "quark", "/cloud/test", 91, "emby-91", 1, "", "", "", 4, 0))
        self.show_id = cur.lastrowid
        conn.commit()
        conn.close()

    def tearDown(self):
        A.DB_PATH = self.old_db
        settings._db_path = self.old_settings_db
        self.tmp.cleanup()

    def test_delete_only_removes_subscription_by_default(self):
        with mock.patch.object(A.emby, "delete_item") as delete_emby, \
                mock.patch.object(A.alist, "delete_storage") as delete_storage, \
                mock.patch.object(A, "exec_script") as exec_script:
            response = self.client.delete("/api/shows/%s" % self.show_id)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json()["removed"], ["订阅配置"])
        self.assertEqual(response.get_json()["preserved"], ["Emby 媒体", "STRM 目录", "Alist 挂载", "网盘转存"])
        delete_emby.assert_not_called()
        delete_storage.assert_not_called()
        exec_script.assert_not_called()
        conn = A.get_db()
        self.assertIsNone(conn.execute("SELECT id FROM shows WHERE id=?", (self.show_id,)).fetchone())
        conn.close()

    def test_frontend_has_working_show_filter_controls(self):
        root = os.path.dirname(os.path.dirname(__file__))
        for name in ("index.html", "theme-editorial.html", "theme-cards.html"):
            with open(os.path.join(root, "templates", name), encoding="utf-8") as stream:
                template = stream.read()
            with self.subTest(template=name):
                self.assertIn('id="showQuery"', template)
                self.assertIn('id="showFilter"', template)
                self.assertIn('id="showSort"', template)
                self.assertIn("function renderShows()", template)
                self.assertIn("showNoMatch", template)

    def test_switch_source_transfer_mode_reuses_destination_folder(self):
        conn = A.get_db()
        conn.execute(
            "UPDATE shows SET mode='transfer', platform='quark', share_id='oldshare', "
            "dest_fid='dest-91', mount_path='/cloud/test' WHERE id=?",
            (self.show_id,))
        conn.commit()
        show = dict(conn.execute("SELECT * FROM shows WHERE id=?", (self.show_id,)).fetchone())
        conn.close()
        with mock.patch.object(A.alist, "credentials",
                               return_value={"quark_cookie": "cookie"}), \
                mock.patch.object(A.alist, "find_storage",
                                  return_value={"id": 91}) as find_storage, \
                mock.patch.object(A.alist, "update_storage_field") as update_storage, \
                mock.patch.object(A.alist, "delete_storage") as delete_storage, \
                mock.patch.object(A.alist, "refresh") as refresh, \
                mock.patch.object(A, "prepare") as prepare, \
                mock.patch.object(A.quark, "transfer_share",
                                  return_value=("dest-91", [], "新分享")) as transfer:
            A._switch_source(show, "quark", "newshare", "", self.show_id)
        transfer.assert_called_once()
        self.assertEqual(transfer.call_args.kwargs["dest_fid"], "dest-91")
        find_storage.assert_not_called()
        update_storage.assert_not_called()
        delete_storage.assert_not_called()
        prepare.assert_not_called()
        refresh.assert_called_once_with("/cloud/test")
        conn = A.get_db()
        row = conn.execute("SELECT mode, share_id, dest_fid, platform FROM shows WHERE id=?",
                           (self.show_id,)).fetchone()
        conn.close()
        self.assertEqual(row["share_id"], "newshare")
        self.assertEqual(row["mode"], "transfer")
        self.assertEqual(row["dest_fid"], "dest-91")
        self.assertEqual(row["platform"], "quark")

    def test_strm_scans_exclude_trash_directory(self):
        with mock.patch.object(A, "exec_script", return_value=(0, "", "")) as run:
            A.cleanup_stale("测试剧", [], self.show_id)
        self.assertIn("/.trash", run.call_args_list[0].args[0])
        self.assertIn("-prune", run.call_args_list[0].args[0])
        with mock.patch.object(A, "exec_script", return_value=(0, "", "")) as run:
            A._sample_strm_urls("/media/追剧/测试剧")
        self.assertIn("/.trash", run.call_args_list[0].args[0])
        self.assertIn("-prune", run.call_args_list[0].args[0])


if __name__ == "__main__":
    unittest.main()

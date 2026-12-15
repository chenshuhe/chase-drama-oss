# -*- coding: utf-8 -*-
"""命名层契约测试：统一后的两条链路必须遵守同一套规则。

运行：python -m unittest discover -s tests -p "test_*.py"
基准快照由 tests/naming_diff_report.py 采集（tests/naming_baseline.json）。
"""
import json
import os
import sys
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
PROJ = os.path.dirname(HERE)
sys.path.insert(0, PROJ)
sys.path.insert(0, HERE)

import naming  # noqa: E402
import naming_lib as nm  # noqa: E402
from naming_fixtures import RELPATH_CASES, PARSE_SOURCE_CASES, PARSE_EXISTING_CASES  # noqa: E402

BASELINE = os.path.join(HERE, "naming_baseline.json")


def _baseline():
    with open(BASELINE, encoding="utf-8") as f:
        return json.load(f)


class TestUnifiedPathRules(unittest.TestCase):
    """统一后：naming_lib 的路径输出必须与 naming 完全一致。"""

    def test_tv_relpath_unified(self):
        for cid, desc, show, season, ep, title, year in RELPATH_CASES:
            if cid.startswith("movie"):
                continue
            with self.subTest(case=cid, desc=desc):
                self.assertEqual(nm.tv_relpath(show, season, ep, title),
                                 naming.tv_relpath(show, season, ep, title))

    def test_movie_relpath_unified(self):
        for cid, desc, show, season, ep, title, year in RELPATH_CASES:
            if not cid.startswith("movie"):
                continue
            with self.subTest(case=cid, desc=desc):
                self.assertEqual(nm.movie_relpath(show, year=year),
                                 naming.movie_relpath(show, year=year))

    def test_season_zero_is_specials(self):
        """特辑必须落在 Season 00，不能被强制改成第 1 季。"""
        p = nm.tv_relpath("某剧", 0, 1, "幕后特辑")
        self.assertIn("Season 00", p)
        self.assertIn("S00E01", p)

    def test_template_config_applies_to_both(self):
        """NAME_TEMPLATE（由 settings.apply 写回 naming.DEFAULT_TV_TEMPLATE）对两条链路都生效。"""
        old = naming.DEFAULT_TV_TEMPLATE
        try:
            naming.DEFAULT_TV_TEMPLATE = "{show}/S{season:02d}/E{ep:02d}.strm"
            self.assertEqual(nm.tv_relpath("某剧", 1, 7, "标题"),
                             naming.tv_relpath("某剧", 1, 7, "标题"))
            self.assertIn("/S01/E07.strm", nm.tv_relpath("某剧", 1, 7, "标题"))
        finally:
            naming.DEFAULT_TV_TEMPLATE = old


class TestParsingContract(unittest.TestCase):
    """解析类接口签名与行为保持不变（folders.py 调用点无需改动）。"""

    def test_parse_source_baseline(self):
        snap = _baseline()["parse_source"]
        for cid, desc, raw, sdir, fname in PARSE_SOURCE_CASES:
            with self.subTest(case=cid, desc=desc):
                self.assertEqual(nm.parse_source(raw, sdir, fname), snap[cid]["naming_lib"])

    def test_parse_existing_baseline(self):
        snap = _baseline()["parse_existing"]
        for cid, desc, sdir, season_dir, fname in PARSE_EXISTING_CASES:
            with self.subTest(case=cid, desc=desc):
                self.assertEqual(nm.parse_existing(sdir, season_dir, fname), snap[cid]["naming_lib"])

    def test_sanitize_no_illegal_chars(self):
        for bad in '<>:"/\\|?*':
            self.assertNotIn(bad, nm.sanitize("A" + bad + "B"))


if __name__ == "__main__":
    unittest.main(verbosity=2)

# -*- coding: utf-8 -*-
"""命名层基准样本：覆盖两条链路实际会遇到的文件名/路径形态。

只放数据，不放逻辑，便于测试与差异报表共用。
"""

# (id, 说明, show, season, episode, title, movie_year)
RELPATH_CASES = [
    ("basic",       "常规剧集",            "漫长的季节", 1, 1, "起点", None),
    ("season0",     "特辑 / Season 00",   "漫长的季节", 0, 1, "幕后特辑", None),
    ("season51",    "越界季号回落",        "某剧", 51, 2, "再见", None),
    ("no_title",    "无标题集",            "某剧", 1, 7, "", None),
    ("title_unnamed", "占位标题「未命名」", "某剧", 2, 3, "未命名", None),
    ("cn_digits",   "中文数字集名",        "武林外传", 1, 12, "第十二集", None),
    ("special_chr", "含非法文件系统字符",  "A:B/C?D|E", 1, 4, "标题<>\"", None),
    ("long_title",  "超长标题触发截断",    "长剧名" * 12, 1, 5, "很长的分集标题" * 30, None),
    ("movie",       "电影（无年份）",      "流浪地球", 0, 0, "", None),
    ("movie_year",  "电影（带年份）",      "流浪地球", 0, 0, "", 2019),
]

# (id, 说明, show_raw, season_dir, fname)
PARSE_SOURCE_CASES = [
    ("SxxExx",     "已是 Emby 命名",      "某剧", "Season 01", "某剧 - S01E02 - 起点.strm"),
    ("cn_ep",      "中文数字集数",        "武林外传", "Season 01", "第十二集.mp4"),
    ("ep_token",   "E07 形式",            "某剧", "Season 02", "E07 精彩内容.mkv"),
    ("leading_num","纯数字开头",          "某剧", "Season 01", "07.mkv"),
    ("date_loc",   "日期定位（综艺）",     "现在就出发", "Season 01", "2024.08.03 上.mkv"),
    ("half_stem",  "上下半集",            "某综艺", "Season 01", "第3期 上.mp4"),
    ("special",    "纯享/花絮",           "某综艺", "Season 00", "纯享版 第5期.mp4"),
    ("season_dir", "季目录带季号",        "某剧", "第2季", "第8集.mkv"),
    ("season_s",   "S02 季标记",          "某剧", "Season 02", "S02E03.mkv"),
    ("year_show",  "剧名带括号年份",      "X 现在就出发 (2023)", "Season 01", "第1期.mp4"),
    ("variant",    "变体后缀 (1)",        "某剧", "Season 01", "第3集 (1).mkv"),
    ("collection", "合集无集号",          "某剧", "Season 01", "全集打包.mkv"),
]

# (id, 说明, show_dir, season_dir, fname)
PARSE_EXISTING_CASES = [
    ("normal",      "标准已命名 strm",     "某剧", "Season 01", "某剧 - S01E02 - 起点.strm"),
    ("old_bug",     "历史 S01E01 错位",    "某剧", "Season 01", "某剧 - S01E01 - 【tag】E07.strm"),
    ("punct_title", "标题只剩标点",        "某剧", "Season 02", "某剧 - S02E03 - 58...strm"),
]

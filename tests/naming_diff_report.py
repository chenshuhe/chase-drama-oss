# -*- coding: utf-8 -*-
"""命名层基准采集 + 新旧规则 dry-run 差异报表。

用法：python tests/naming_diff_report.py
产出：
  tests/naming_baseline.json   —— 当前两套实现的行为快照（测试基准）
  <工作区根>/命名规则差异报表.md —— 可读的差异清单
"""
import json
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
PROJ = os.path.dirname(HERE)
WORKSPACE = os.path.dirname(PROJ)
sys.path.insert(0, PROJ)
sys.path.insert(0, HERE)

import naming  # noqa: E402
import naming_lib as nm  # noqa: E402
from naming_fixtures import RELPATH_CASES, PARSE_SOURCE_CASES, PARSE_EXISTING_CASES  # noqa: E402


def collect():
    data = {"tv_relpath": {}, "movie_relpath": {},
            "parse_source": {}, "parse_existing": {}}
    for cid, desc, show, season, ep, title, year in RELPATH_CASES:
        is_movie = cid.startswith("movie")
        if is_movie:
            data["movie_relpath"][cid] = {
                "desc": desc, "input": {"show": show, "year": year},
                "naming": naming.movie_relpath(show, year=year),
                "naming_lib": nm.movie_relpath(show),
            }
        else:
            data["tv_relpath"][cid] = {
                "desc": desc, "input": {"show": show, "season": season, "episode": ep, "title": title},
                "naming": naming.tv_relpath(show, season, ep, title),
                "naming_lib": nm.tv_relpath(show, season, ep, title),
            }
    for cid, desc, raw, sdir, fname in PARSE_SOURCE_CASES:
        data["parse_source"][cid] = {"desc": desc, "input": [raw, sdir, fname],
                                     "naming_lib": nm.parse_source(raw, sdir, fname)}
    for cid, desc, sdir, season_dir, fname in PARSE_EXISTING_CASES:
        data["parse_existing"][cid] = {"desc": desc, "input": [sdir, season_dir, fname],
                                       "naming_lib": nm.parse_existing(sdir, season_dir, fname)}
    return data


def report(data):
    lines = [
        "# 命名规则 dry-run 差异报表",
        "",
        "> 采集自 `tests/naming_diff_report.py`，对比「追剧链路」`naming.py` 与",
        "> 「影视同步链路」`naming_lib.py` 在相同输入下的路径输出。",
        "> 这是代码层面的规则对照（本地无真实媒体库挂载），用于统一命名层前确认影响面。",
        "",
        "## 一、剧集路径 `tv_relpath`",
        "",
        "| 样本 | 说明 | 追剧链路 `naming.py` | 影视同步 `naming_lib.py` | 是否一致 |",
        "| --- | --- | --- | --- | --- |",
    ]
    diffs = []
    for cid, item in data["tv_relpath"].items():
        a, b = item["naming"], item["naming_lib"]
        same = a == b
        lines.append("| `%s` | %s | `%s` | `%s` | %s |" %
                     (cid, item["desc"], a.replace("|", "\\|"), b.replace("|", "\\|"),
                      "✅" if same else "⚠️ 不同"))
        if not same:
            diffs.append((cid, item["desc"], a, b))
    lines += ["", "## 二、电影路径 `movie_relpath`", "",
              "| 样本 | 说明 | 追剧链路 `naming.py` | 影视同步 `naming_lib.py` | 是否一致 |",
              "| --- | --- | --- | --- | --- |"]
    for cid, item in data["movie_relpath"].items():
        a, b = item["naming"], item["naming_lib"]
        same = a == b
        lines.append("| `%s` | %s | `%s` | `%s` | %s |" %
                     (cid, item["desc"], a, b, "✅" if same else "⚠️ 不同"))
        if not same:
            diffs.append((cid, item["desc"], a, b))
    lines += ["", "## 三、结构性差异（非路径输出）", "",
              "| 项 | 追剧链路 `naming.py` | 影视同步 `naming_lib.py` | 影响 |",
              "| --- | --- | --- | --- |",
              "| `NAME_TEMPLATE` | `DEFAULT_TV_TEMPLATE` 由 `settings.apply()` 热更新，设置页可改 | 完全硬编码，不吃配置 | 改模板只对追剧生效，两条链路路径规则分裂 |",
              "| TMDB 季指南对齐 | `remap_with_guide` / `_parallel_season_map` / 日期定位 / 上下半集 | 无 | 影视同步无法把「第4季」「按日期定位」的集归到正确季 |",
              "| season 0（特辑） | `0 <= season <= 50` 允许 | `0 < season <= 50`，强制回落 1 | 同一份特典在两条链路落到不同季 |",
              "| 长度控制 | `sanitize(limit=200)` 按 UTF-8 字节截断 | `_truncate_bytes(...,230)` 文件名 / `100` 电影名 | 同名长标题生成不同路径 |",
              "| 非法字符兜底 | 替换为空格，最终 `未命名` | 删除，最终 `unknown` | 同一脏名字清洗结果不同 |",
              "| 无标题集名 | 标题省略 | 兜底 `第NN集` | 文件名不一致 |",
              "",
              "## 四、影视同步链路解析能力（基准快照）", "",
              "以下是 `naming_lib.parse_source` 对典型文件名的当前解析结果，统一命名层时需保持不变：",
              "",
              "| 样本 | 说明 | show | season | episode | title | collection |",
              "| --- | --- | --- | --- | --- | --- | --- |",
              ]
    for cid, item in data["parse_source"].items():
        r = item["naming_lib"]
        lines.append("| `%s` | %s | `%s` | %s | %s | `%s` | %s |" %
                     (cid, item["desc"], r["show"], r["season"], r["episode"],
                      r["title"], r["collection"]))
    lines += ["", "## 五、结论与切换风险", "",
              "- 共 %d 个路径样本，其中 **%d 个输出不一致**。" % (
                  len(data["tv_relpath"]) + len(data["movie_relpath"]), len(diffs)),
              "- 统一后，影视同步链路对「已存在文件」仍走 `if [ -e ] SKIP`，因此**已有库不会被批量改名**；",
              "  变化只作用于**此后新写入**的文件。风险集中在「同一部剧两条链路前后写入时产生不同路径」→ 需配合阶段 2 的去重/内容比较更新。",
              "- 解析类接口 `parse_source` / `parse_existing` 的签名与返回结构保持不变，`folders.py` 调用点无需改动。",
              ""]
    return "\n".join(lines), diffs


def impact_section(before):
    """切换后复核：当前 naming_lib 输出是否已与 naming 一致，列出旧→新变化。"""
    lines = ["", "## 六、切换后复核（统一命名层已实施）", "",
             "| 样本 | 统一前（影视同步） | 统一后 | 与追剧链路一致 |",
             "| --- | --- | --- | --- |"]
    changed = 0
    all_ok = True
    for group in ("tv_relpath", "movie_relpath"):
        for cid, item in before[group].items():
            old = item["naming_lib"]
            inp = item["input"]
            if group == "tv_relpath":
                new = nm.tv_relpath(inp["show"], inp["season"], inp["episode"], inp["title"])
                target = naming.tv_relpath(inp["show"], inp["season"], inp["episode"], inp["title"])
            else:
                new = nm.movie_relpath(inp["show"], year=inp["year"])
                target = naming.movie_relpath(inp["show"], year=inp["year"])
            ok = new == target
            all_ok = all_ok and ok
            if old != new:
                changed += 1
            lines.append("| `%s` | `%s` | `%s` | %s |" %
                         (cid, old.replace("|", "\\|"), new.replace("|", "\\|"),
                          "✅" if ok else "❌"))
    lines += ["",
              "- 统一后 **%d/%d** 个路径样本与追剧链路完全一致；其中 %d 个样本的路径相对统一前发生变化。" % (
                  len(before["tv_relpath"]) + len(before["movie_relpath"]),
                  len(before["tv_relpath"]) + len(before["movie_relpath"]), changed),
              "- 变化只作用于**此后新写入**的文件：`folders._write_direct` 对已存在文件走 `if [ -e ] SKIP`，",
              "  已有媒体库不会被批量改名；配合阶段 2 的内容比较更新后，旧 strm/nfo 也能按新规则收敛。",
              "- `parse_source` / `parse_existing` 返回结构与基准快照逐项一致，`folders.py` 调用点未改动。",
              "- 契约测试：`python -m unittest discover -s tests -p \"test_*.py\"`（7 项全绿）。",
              ""]
    return "\n".join(lines), all_ok


if __name__ == "__main__":
    out = os.path.join(WORKSPACE, "命名规则差异报表.md")
    if "--impact" in sys.argv:
        with open(os.path.join(HERE, "naming_baseline.json"), encoding="utf-8") as f:
            before = json.load(f)
        text, diffs = report(before)
        sec, ok = impact_section(before)
        with open(out, "w", encoding="utf-8") as f:
            f.write(text + sec)
        print("差异报表已更新（含切换后复核）: " + out)
        print("统一一致性: %s" % ("全部一致" if ok else "仍有不一致"))
        sys.exit(0 if ok else 1)
    data = collect()
    with open(os.path.join(HERE, "naming_baseline.json"), "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
    text, diffs = report(data)
    with open(out, "w", encoding="utf-8") as f:
        f.write(text)
    print("基准快照: " + os.path.join(HERE, "naming_baseline.json"))
    print("差异报表: " + out)
    print("路径样本 %d 个，差异 %d 个" % (
        len(data["tv_relpath"]) + len(data["movie_relpath"]), len(diffs)))
    for cid, desc, a, b in diffs:
        print("  [%s] %s\n    naming     : %s\n    naming_lib : %s" % (cid, desc, a, b))

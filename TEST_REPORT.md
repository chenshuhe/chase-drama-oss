# 测试报告

执行环境：Linux，Python 3.11+，Playwright Python 1.61.0 + Chromium（本机缓存）。  
测试日期：2026-12-19。

## 1. 自动化测试总览

命令：

```bash
DB_PATH=/tmp/chase-multi-full.db python3 -m unittest discover -s tests -v
```

结果：**Ran 133 tests — OK**。

| 测试文件 | 数量 | 覆盖重点 |
| --- | ---: | --- |
| `tests/test_auth_hardening.py` | 6 | 登录限流、Origin/端口校验、安全 Cookie、代理与设置校验 |
| `tests/test_backup_and_limits.py` | 9 | JSON 响应上限、备份/校验/恢复、保留策略、代理校验、日志脱敏 |
| `tests/test_db_and_metadata.py` | 7 | 元数据/命名解析、数据库 WAL 初始化、并发缓存与失败不缓存、TMDB 并发上限 |
| `tests/test_media_sources.py` | 39 | Adapter 契约、Alist/local 扫描、安全与符号链接、NFO、增量、迁移/回滚、来源 API、Emby 降级、多源并存 |
| `tests/test_naming_contract.py` | 7 | 电影/剧集命名、季度 0、模板配置一致、路径规范化与非法字符清理 |
| `tests/test_scan_safety.py` | 12 | 扫描完整性、分页、取消检查点、失败写入、根失败、超时与上限 |
| `tests/test_show_safety.py` | 4 | 前端筛选控件、删除订阅不删除媒体、转存模式换源复用原网盘目录、STRM 扫描排除 `.trash` |
| `tests/test_task_manager.py` | 15 | 并发上限、去重、父子路径互斥、失败隔离、取消/重试、恢复、进度 |
| `tests/test_theme_contract.py` | 4 | 五主题渲染、非法主题拒绝、布局族映射、主题覆盖 CSS |
| `tests/test_tmdb_unified.py` | 30 | 未配置 key/上游错误传播、推荐项、TMDB 名称与网盘搜索名称分离、网盘搜索回退、季/集多选校验与保存、绑定季/集回填、指南与 Emby 范围过滤、TMDB 剧集默认采用指南对齐、模板双字段与多选弹层挂载点 |

补充检查：

- `python3 -m compileall -q app.py core.py folders.py metadata.py settings.py sources tests` → OK。
- `node --check static/app-core.js`、`node --check static/tmdb-picker.js` → OK。
- 模板内联脚本语法检查（`templates/index.html`、`theme-editorial.html`、`theme-cards.html`、`pending.html`）→ OK；`login.html` 无内联脚本。

## 2. 五主题视觉烟测

脚本：`tests/e2e_theme_smoke.py`  
截图：`docs/screenshots/`（15 张桌面/平板/手机截图 + `manifest.json`）

最近一次结果：

```json
{"checks": 90, "screenshots": 15, "overflow": 0, "console_errors": 0, "page_errors": 0, "failed_requests": 0}
```

- 覆盖：5 主题 × 6 个导航面板（追剧/来源/搜索/日志/任务/设置）× 3 视口（1440×900、768×1024、390×844）。
- 每个面板均检查横向溢出、控制台错误、页面异常和失败请求；截图使用独立临时数据库与随机本地端口，避免污染真实数据。
- 人工查看了 5 张桌面主题截图，确认五套主题在布局和色彩上可区分；`atelier` 桌面不显示重复的浮动添加按钮。

### 2.1 TMDB 季/集多选交互烟测

脚本：`tests/e2e_tmdb_season.py`  
截图：`docs/screenshots/tmdb-season-*.png`（5 套主题桌面各 1 张、移动端各 1 张，共 10 张）与 `tmdb-season-manifest.json`

最近一次结果：

```json
{"themes": 5, "mobile_themes": 5, "screenshots": 10, "console_errors": 0, "page_errors": 0}
```

- 使用独立临时数据库启动应用，仅在浏览器层 mock TMDB 候选、剧集详情与季集响应。
- 五套主题逐一验证（桌面 1440×900 + 移动 390×844）：打开匹配弹层、显示搜索结果、展开第 2 季、取消全项目并勾选第 1 季整季 + 第 2 季第 1 集；确认 `#addTmdbStatus.dataset` 回填 `tmdbId=257161`、`tmdbSeasons=[1]`、`tmdbEpisodes={"2":[1]}`、`tmdbSeason=""`，底部汇总显示季与具体集；再切换为「全项目（所有季与集）」并确认选择字段被清空。
- 移动端额外断言：弹层与底部操作栏都在视口内、无横向溢出；5 套主题截图均人工抽查。
- 生产容器部署后使用真实 TMDB Key 做了只读联调：`/api/tmdb/candidates?kw=喜人奇妙夜&kind=tv` 可用；`/api/tmdb/series/257161` 返回 4 个季（特别篇、第 1/2/3 季）；`/api/tmdb/series/257161/season/2` 返回 23 集。实际页面在 `atelier` 主题下勾选第 1 季整季 + 第 2 季第 1 集，汇总与回填正确、无控制台/页面错误，关闭弹层未保存，生产订阅数据未改变。

## 3. 已验证的验收问题

1. **旧 Alist 用户无须重新配置**：迁移用例保留旧字段、快照与日志；`test_legacy_api_compat` 验证旧 API；已在生产库备份后执行迁移，`schema_migrations` 版本 6（`show tmdb multi season selection`），`shows` 表保留 `tmdb_season` 并新增 `tmdb_seasons` / `tmdb_episodes`，原有 2 条订阅保留（新选择字段为空，按全项目兼容）。
2. **本地同步真实扫描文件系统**：`LocalFilesystemSource` 使用本地文件系统 API，测试覆盖递归遍历、指纹、截断、排除和权限；不是调用 Alist API。
3. **本地视频不被改动**：direct 模式测试只检查 NFO 写入与不触碰媒体；扫描/写入路径没有视频复制、移动、重命名或删除操作。未在真实大目录上采样校验 inode/哈希。
4. **双容器路径映射**：路径函数与 Emby 不可用降级有 mock 测试；已实际通过 Emby 容器刷新并核对剧集清单，修复后 11 个 episode 对应 11 个 STRM。
5. **五套主题每一页完整**：主题合约测试检查首页/待命页/登录页使用当前主题；所有导航页共用 API 外壳。**12 页面 × 5 主题 × 5 视口的全矩阵未执行**，本次烟测为 6 页 × 3 视口。
6. **共用业务 API/状态**：三套模板都加载 `static/app-core.js`，主题只改变 DOM 外壳与 CSS；模板脚本使用 `Chase` 接口。
7. **异常处理**：任务取消/重试、扫描不完整时保留快照、Emby 超时/不可用降级、上游 TMDB 错误传播均有单测覆盖。
8. **迁移与回滚**：测试覆盖迁移前备份、字段/快照/日志保留、恢复备份、迁移失败自动回滚；多选迁移前已备份数据库与 compose（`chase-pre-multiselect-20261219-103230.db`、`docker-compose.pre-multiselect-20261219-103230.yml`），容器启动时也自动生成一份数据库备份。
9. **截图**：核心五主题 15 张 + 多选弹层桌面/移动 10 张，共 25 张已保存到 `docs/screenshots/`；核心场景为空数据库，多选弹层使用 mock TMDB 数据，生产页面只读联调截图另存临时目录。
10. **测试状态汇总**：133 项单元/契约测试通过；90 项视觉烟测通过；5 主题 × 桌面/移动多选交互烟测通过；真实 Alist 挂载、夸克转存与生产同步已执行，真实 TMDB 只读联调已执行；真实 NAS 权限与大文件下载未联调。
11. **变更文件**：见 `BASELINE_AUDIT.md` 与 `git status`；核心为 `sources/`、`folders.py`、`task_manager.py`、`auth.py`、`db_backup.py`、`metadata.py`、`app.py`、三套模板、共享前端 JS（含 `static/tmdb-picker.js` / `.css`）、测试和本组文档。
12. **回滚方式**：主题可在设置页或 `POST /api/theme` 切回 `classic`；数据库用 `db_backup.py --restore <备份> --yes` 恢复迁移前备份；代码回退到基线提交并使用旧镜像/旧表。
13. **转存模式换源修复**：`app.py::_switch_source` 在 `mode=transfer` 且已有 `dest_fid` 时，不再依赖 QuarkShare 直挂扫描，而是直接把新分享增量转存到原个人网盘目录并保留挂载；修复前旧分享 `4b65842a0434` 已 404，候选 `f7d32286e6b9` 的 Alist 挂载子目录列目录超时导致换源回滚。生产库/compose 备份为 `chase-pre-sourcefix-20261219-105035.db`、`docker-compose.pre-sourcefix-20261219-105035.yml`；修复后手工换源并同步，喜人奇妙夜从 6 集更新为 11 集（新转存 5 个文件）。
14. **季映射与回收站扫描修复**：未显式配置 `TMDB_GUIDE` 时，已绑定 TMDB 的订阅现在默认采用 `auto` 指南对齐，避免新集落到 `S00/S01`；所有 STRM 扫描（同步现有文件、清理残留、采样体检、名称整理）均排除 `.trash`，避免历史备份被误判为“缺季”并触发错误补源。生产库/compose 备份为 `chase-pre-seasonmap-20261219-110513.db`、`docker-compose.pre-seasonmap-20261219-110513.yml`，回收站修复前数据库备份为 `chase-pre-trashfix-20261219-110914.db`；修复后喜人奇妙夜 API/数据库/磁盘/Emby 均为 11 集（特别篇 7 + 第 3 季 4），再次同步新写入 0，旧错季补源已移除。

## 4. 未执行或仅 mock 的项目

- 真实 NAS 权限、真实 Emby 容器路径与大文件下载；真实 Alist 挂载、真实夸克转存/同步、真实 Docker 升级与真实 TMDB 只读请求已执行。
- 大数据量（上万文件/长日志/多任务并发）下的浏览器性能和内存压测。
- 所有弹窗、错误态、空态、长文本、海报图片在五主题 × 五视口下的截图对比；当前只做了核心导航路径烟测和多选弹层的五主题桌面/移动端烟测。
- 未使用截图 diff 基线做像素级回归，视觉检查为人工抽查 + DOM 溢出/错误断言。

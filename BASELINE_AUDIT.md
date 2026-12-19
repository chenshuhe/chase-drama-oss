# 基线与改造盘点

审计时间：2026-12-19；基线提交：`24a9eac`。

## 1. 改造前已有能力

- Alist 文件夹订阅、递归扫描、增量快照和 STRM 生成，Emby 库刷新与 STRM 写入链路已可用。
- 追剧订阅支持夸克/Ali/115 等网盘分享链接、PanSou 自动订阅、定时同步、重试与手工绑定。
- 已有三套主题：`classic`（暖炭放映室）、`editorial`（纸感编排）、`cards`（移动卡片）。
- 已有设置中心、日志页、未匹配页、任务中心和鉴权开关；默认闸门关闭，支持登录限流。

## 2. 本次补齐的缺口

| 方案要求 | 落地位置 | 说明 |
| --- | --- | --- |
| 多源 Adapter 架构 | `sources/base.py`、`sources/registry.py` | 统一 `MediaSourceAdapter.validate/scan/get_identity` 与 `ScanResult` |
| Alist 兼容 | `sources/alist_adapter.py` | 旧 `folders.py` 扫描逻辑保留并接入统一来源接口 |
| 本地文件系统来源 | `sources/local_adapter.py` | 真实遍历本地目录，不经 Alist API；`direct` 模式直接指向真实文件，不复制/移动媒体 |
| 来源数据模型与迁移 | `folders.py` | 新增 `media_sources`、快照、日志、产物和迁移记录表；旧表保留兼容 |
| 本地 NFO | `sources/naming.py`、`folders.py` | direct 模式写入 NFO；已有用户 NFO 保护；可回填缺失 NFO；支持关闭写入 |
| Emby 路径与刷新 | `folders.py` + `sources/emby.py` | 支持容器内路径与 Emby 容器路径映射、刷新失败降级为告警 |
| 统一任务中心 | `task_manager.py`、`folders.py`、`app.py` | 同步/扫描任务入队，支持取消、重试、并发控制、父任务关系、失败隔离和中断恢复 |
| 去重与冲突 | `folders.py` | 按来源内稳定身份与影视身份去重，多来源并存时生成冲突报告，父/子路径互斥 |
| 来源管理 UI | `templates/index.html`、`theme-editorial.html`、`theme-cards.html` | 来源新增/编辑、测试、预览、启停、间隔、删除（仅删配置，不删媒体） |
| 五套主题 | `app.py`、三套模板 + 主题 CSS 覆盖 | `classic` / `editorial` / `cards` / `midnight` / `atelier` |
| 响应式与视觉验收 | `tests/e2e_theme_smoke.py`、`docs/screenshots/` | Playwright 90 项视图检查、15 张截图 |
| 安全与稳定性 | `auth.py`、`app.py`、`settings.py`、`db_backup.py` | CSRF/Origin 校验、登录限流、代理校验、JSON 响应上限、数据库在线备份与恢复 |

## 3. 关键兼容性决定

- **不重写旧表语义**：旧 `folders` 仍保留，迁移期间和新 API 通过 `legacy_folder_id` 关联，旧用户无需重新配置。
- **本地模式不触碰原始视频**：`direct` 模式只读取并写入 NFO（可关闭）/生成供 Emby 使用的元数据，媒体文件复制、移动、重命名、删除均不在扫描路径中。
- **源配置删除不删除文件**：只删除来源配置与快照登记；原始媒体目录、网盘挂载和转存文件保持不变。
- **主题只换表现层**：五套主题共用 `static/app-core.js` 的 API、状态和动作，模板仅提供不同 HTML/CSS 外壳。

## 4. 测试与基线证据

- 全量单元/契约/安全测试：`110 tests OK`（见 `TEST_REPORT.md`）。
- Python 编译检查、`static/app-core.js` 及模板内联 JS 语法检查通过。
- 空数据库下的五主题三视口视觉烟测：90 项检查，0 溢出、0 控制台错误、0 页面错误、0 失败请求。

## 5. 尚未验证的边界

- **未在真实 NAS / Alist / Emby 环境联调**：Emby 刷新和双容器映射仅由 mock 单测与路径函数验证；上线后需在真实容器中点击“测试来源/预览”确认。
- **未做 12 页面 × 5 主题 × 5 视口的全矩阵截图**：自动化烟测只覆盖 6 个导航页面 × 5 主题 × 3 视口，且使用空数据库；有数据时的任务列表、日志长文本、弹窗、海报图片未逐一视觉验收。
- **未验证真实网盘与 TMDB 网络**：测试均用 mock；真实部署需在设置页配置 TMDB_KEY 和代理后验证“自动匹配”。
- **WebDAV / S3 未实现**：Adapter 接口已预留，但本次只交付 Alist 和 Local 两种来源。

# 追剧助手 · Chase-Drama

一个自托管的 **Alist → Emby strm 同步助手**：按目录批量扫描网盘（通过 Alist），自动生成 `.strm` 文件、清洗目录名、写入 `movie.nfo` / `tvshow.nfo` / `season.nfo`，让 Emby 直接收录并刮出海报、简介、评分；未匹配到 TMDB 的影片会被隔离到待处理页，可手动改名后重新同步，做到「可以少，但是不能有错」。

## 功能

### 影视同步（通用）
- 按 Alist 目录定时同步，自动生成 `strm`（电影 / 剧集 / 综艺 / 动漫 / 短剧）
- 目录名智能清洗（去排序前缀、分辨率、语言、片名后缀等）
- 入库前写 `nfo`（TMDB 元数据），Emby 首次扫描即可读到
- 同 URL 跨目录去重，避免同一集出现两份
- 未匹配 TMDB 的影片隔离到「未匹配」页（分页 / 改名重同步）
- 编辑 / 新增 / 删除同步目录，独立同步间隔
- 同步日志、运行日志

### 追剧（可选，面向 xiaoya 全家桶）
- 通过网盘分享链接自动转存、更新到追剧库
- 夸克分享增量转存（每次同步前比对分享目录）
- 剧集命名、特别篇排序、TMDB 元数据补全
- **手动绑定**：自动订阅搜不准、或分享换源时，在「追剧」列表点「手动绑定」，
  左侧选 TMDB 剧集、右侧选网盘资源，确认后自动换源、生成 strm 并触发 Emby 扫描收录；
  绑定的 TMDB 条目会保存下来，后续集数对齐和元数据补全都以它为准

> 追剧功能依赖 xiaoya 风格的环境（Alist 分享库 + Emby + 可选的 docker 写入通道）。不满足时只用「影视同步」即可。

### 网盘搜索（PanSou，完全可选）

[PanSou](https://github.com/fish2018/pansou) 是一个独立的网盘资源搜索服务（Go 实现，自带插件生态），
本项目的「搜索」页和追剧的「自动订阅 / 自动换源」通过它的 HTTP API 获取资源。

它**不是**必需组件：不部署时影视同步、strm 生成、元数据补全都不受影响，只是搜索相关入口会提示未配置。

本项目不把 PanSou 的代码合并进来（它是独立服务、有自己的镜像和更新节奏），而是在 `docker-compose.yml`
里内置了一个带 profile 的可选服务，一条命令即可一起启动：

```bash
docker compose --profile search up -d
```

然后在网页「设置 → 网盘搜索」添加地址 `http://pansou:8888` 并点「测试连接」。
如果你已经有现成的 PanSou 实例，直接添加它的地址即可（例如 `http://192.168.1.10:8888`）。

**多源**：可以在同一分组里添加多个 PanSou 地址，搜索时会并发请求所有源、按链接去重合并；
单个源连不上不影响其它源，「搜索」页会标出失败的是哪个源。旧版单地址 `PANSOU` 变量仍然兼容。

### 自定义（可选）

「设置 → 自定义」分组提供两个扩展点：

- **自定义搜索源**：与 PanSou 接口兼容（`/api/search`、`/api/health`）的其它搜索服务，会与上面的 PanSou 源合并使用。
- **自定义规则**：JSON 数组，按关键词或正则对搜索结果做过滤/加权，规则同时作用于「搜索」页和自动订阅候选：
  ```json
  [
    {"name": "去广告", "field": "note", "mode": "keyword", "match": "广告", "action": "hide"},
    {"name": "夸克加权", "field": "url", "mode": "regex", "match": "pan.quark.cn", "action": "boost"}
  ]
  ```
  `field` 取 `note` / `url` / `source`；`mode` 取 `keyword` / `regex`；`action` 取 `hide`（隐藏）/ `boost`（置顶加权）。
  保存前会做 JSON 与规则字段校验，非法条目会被拒绝。

### 三套界面主题

`UI_THEME` 决定首页渲染哪套模板，三套的**布局与组件形态完全不同**，不只是换配色：

| 值 | 名称 | 形态 |
| --- | --- | --- |
| `classic`（默认） | 经典 · 放映室 | 原有暗色主题，顶部导航 + 卡片列表 + 底部标签栏，保持不动 |
| `editorial` | 编辑 · 亮色排版 | 白底大留白、衬线刊头大标题、左侧竖排导航、数据以表格编排 |
| `cards` | 卡片 · 移动优先 | 大色块渐变、圆角卡片流、底部固定 Tab、底部弹出面板 |

切换方式：网页「设置 → 外观」选择并保存（页面会自动刷新）；两套新主题页脚/设置页也提供一键切换；
也可直接调用 `POST /api/theme {"theme":"editorial"}`。三套主题共用 `static/app-core.js`
作为数据层（只负责取数与动作，不含任何视觉样式），因此功能一致而观感独立。

### 可选登录鉴权（默认关闭）

默认保持原有免登录体验。需要登录时到「设置 → 安全与登录」把 `AUTH_ENABLED` 打开并设置一个
至少 8 位的密码：

- 密码以 **PBKDF2-HMAC-SHA256 + 随机盐**哈希存入 `settings` 表，不落明文；会话签名密钥持久化，重启不掉线。
- 开启后所有页面与 API 需登录，登录页为 `/login`；Cookie 为 `HttpOnly` + `SameSite=Lax`，
  状态变更请求校验 `Origin` 同源（服务端不开放 CORS），用于抵御 CSRF。
- **未设置密码时鉴权自动不生效**，避免误开开关把自己锁在门外。
- 也支持在 `.env` 里用 `AUTH_ENABLED=1` / `AUTH_USER` / `AUTH_PASS` 提供首次启动默认值；
  为了安全，正式使用建议在网页设置页重新保存一次密码，让它转为哈希存储。
- `GET /api/auth/state` 始终公开，只返回 `{enabled, logged_in}`，便于前端判断是否需要显示登录入口。

## 前提

- **Emby**（负责播放；建议 4.x）
- **Alist**（负责挂载网盘、提供 `/d` 直链）
- 可选：**TMDB API Key**（[申请](https://www.themoviedb.org/settings/api)），用于封面/简介/评分补全

## 快速开始

```bash
cp .env.example .env   # 可以先只改端口/数据目录，其余留空
docker compose up -d --build
```

打开 `http://NAS_IP:5152` → 顶部「设置」标签，按分组填写 Emby / Alist / 媒体路径，点「保存设置」后立即生效；
每个分组都有「测试连接」按钮，可以当场确认地址、密钥是否正确。

确认连接正常后，进入「影视同步」页点「新增」添加第一个目录即可。

> `.env` 仍然可用，适合批量部署或首次启动；网页里保存过的值优先级更高，会覆盖 `.env` 同名变量。
>
> **仅建议在可信内网 / 本机使用**：默认不鉴权且约 60 个 API 可直接调用。若必须暴露到公网，
> 请先开启「设置 → 安全与登录」的登录开关，并在外层加反向代理与访问控制；
> 同时不要挂载 `/var/run/docker.sock`（见下方「安全说明」）。

### 两种写文件方式

| 方式 | 说明 | 需要 |
| --- | --- | --- |
| `WRITE_MODE=local` | 应用容器直接写挂载进来的媒体目录 | 把媒体根目录挂到容器（与 `LIBRARY_ROOT` 一致） |
| `WRITE_MODE=docker` | 通过 Docker API 在 Emby 容器内写文件（同 xiaoya 全家桶） | 挂载 `/var/run/docker.sock` |

## 同步写入策略与命名层

**命名层已统一**：路径生成（`tv_relpath` / `movie_relpath`）以 `naming.py` 为单一真源，
`naming_lib.py` 只做薄适配并保留原有接口签名。因此两条链路现在都遵守同一套规则：
`NAME_TEMPLATE` 对追剧与影视同步同时生效、season 0 正确落到 `Season 00`（特辑）、
长度控制与非法字符清洗一致、电影年份目录一致。解析类能力（排序前缀、年份归一、
历史 S01E01 错位修复）仍留在 `naming_lib`，行为不变。
切换前后的逐样本对照见工作区根目录的 `命名规则差异报表.md`。

> 已有媒体库**不会被批量改名**：`if [ -e ]` 判定仍然保留，变化只作用于此后新写入的文件。

**`NFO_OVERWRITE`（默认 `0`）**：关闭时保持原有语义 —— 已存在的 strm/nfo 直接跳过。
开启后改为「内容比较后再写」：用 `base64` + `cmp` 精确比较期望内容与现有文件，
相同则跳过（`SAME`），不同才覆盖（`UPD`）。这样 `STREAM_BASE` 变更、Alist 路径调整后旧 strm
能收敛到新地址，TMDB 首次查询失败写下的「基础 nfo」（无 tmdb id）也会在后续同步被补齐。
所有写入仍经过 `os.path.realpath` 目标库前缀校验与 `shlex.quote` 转义。

**TMDB 查询减量**：`stage.nfo_files` 在目标 nfo 已存在且完整时直接短路，并从已有
`tvshow.nfo` 读出 tmdb id 供季信息查询；`metadata.search_series` / `season_full` 增加
6 小时进程内 TTL 缓存（失败不写缓存，保证可重试）。开启覆盖更新时也不会每次同步全量重查。

## 任务中心与扫描完整性

所有后台同步（追剧同步、影视目录同步、批量同步、整理/归档、Emby 后续刷新、体检等）统一进入
`task_manager.py` 的任务中心，不再各自创建线程：

- **并发可控**：`SYNC_MAX_WORKERS` 默认 `2`，允许 `1–3`；保存设置后即时调整（设置 → 任务与扫描）。
- **去重**：同一 `show_id`（`show:<id>`）、同一影视目录（`folder:<id>`）在 queued/running 期间只保留一个任务。
- **路径互斥**：任务按目标媒体目录 / Alist 挂载目录加锁，规范化后判断「相同路径或父子路径」互斥；
  无冲突的不同任务可并发执行。
- **任务生命周期**：`POST /api/jobs/<id>/cancel` 取消任务（queued 立即变为 `cancelled`；running 置取消标记，
  在扫描/写入前等安全检查点退出）；`POST /api/jobs/<id>/retry` 以新任务记录重试并关联 `parent_id`，不覆盖原记录；
  任务带 `progress` JSON（阶段/当前/总数）与 `message` 步骤进度；任务中心提供优雅停机（停止接收新任务并等待运行中任务到检查点）。
- **统一入口**：追剧同步、影视目录同步、批量同步、整理/归档、编辑应用、Emby 后续处理、体检、**批量元数据补全 `/api/enrich`**
  均通过任务中心提交。正式启动后若任务中心不可用，任务接口返回 503 且 `/health` 标为 `degraded`，不再静默降级为无队列线程。
- **持久化与恢复**：任务状态写入 `task_jobs` 表（`queued / running / succeeded / failed / interrupted / cancelled`），
  启动时把上次残留的 `running` 自动标记为 `interrupted`，队列中未执行的 `queued` 会继续被调度。
  `interrupted` 不会自动重跑（避免重复外部副作用），请在确认结果后使用「重试」或重新同步。
- **可观测**：`/api/status` 附带任务计数与最近任务；`/api/jobs`、`/api/jobs/<id>` 可查询任务列表与详情。
- **扫描完整性**：`Alist.walk` 返回结构化 `ScanResult`（是否完整、是否截断、失败目录数、目录/文件数、耗时）。
  只有 `complete=True` 的完整扫描才允许替换全量快照；文件上限截断（`ALIST_SCAN_MAX_FILES`）、
  子目录读取失败、分页异常、超时等情况都会记录告警并保留上次完整快照，不会把「没扫到」误判成「源文件已删除」。
- **原子写入**：strm/nfo 统一先写 `.chase_tmp` 临时文件再 `mv` 原子替换；仍保持 NFO 先于 STRM、
  写入路径 `realpath` 前缀校验与 `shlex.quote` 转义；写入失败或未确认的条目不会进入快照。
- **数据库**：SQLite 保持单文件，启用 WAL + `busy_timeout`，启动时自动备份到 `DB_PATH` 同级的
  `backups/` 目录（保留最近 `BACKUP_KEEP` 份，默认 5）；后台按 `BACKUP_INTERVAL_HOURS`（默认 24）定时补充备份；
  `GET /api/backups` 列出备份、`POST /api/backups/verify` 校验备份可打开且包含关键表；离线恢复用
  `python db_backup.py --restore backups/chase-xxx.db --yes`（先停服务；自动校验备份、保留 `pre-restore-*.db` 现场副本并做完整性检查）。
- **外部请求**：TMDB 查询增加 TTL 缓存 + single-flight（同一 key 并发只请求一次）与并发上限 4；
  JSON 响应上限 8 MB、图片上限 12 MB，代理地址只允许 http/https 且不能内嵌凭据，错误日志会去掉 query 避免泄露 API Key；`_scan_urls`
  结果做短 TTL 缓存并在写入后失效。

## 安全说明

本项目是**自托管内网工具**，不是面向公网的多租户服务。部署时请注意：

- **默认无鉴权**：`AUTH_ENABLED` 默认 `0`，所有页面与 API 免登录。需要登录请按上文开启开关。
  **不要直接暴露公网**；公网/非可信网络部署必须开启认证，并通过反向代理 HTTPS + 防火墙限制来源。
- **鉴权强化**：登录失败限流（同一 IP 默认 5 次失败锁 5 分钟，返回 429 + `Retry-After`，可用 `AUTH_MAX_FAILS` /
  `AUTH_LOCK_SECONDS` 调整）；状态变更请求按完整 origin（scheme + hostname + port）校验 Origin/Referer，
  可用 `AUTH_TRUSTED_ORIGINS` 配置额外可信来源；`AUTH_COOKIE_SECURE=1` 可给会话 Cookie 加 `Secure`（HTTPS 部署建议开启）；
  仅当显式开启 `AUTH_TRUST_PROXY=1` 时才信任 `X-Forwarded-Proto` / `X-Forwarded-For`。
- **docker.sock 是最高风险项**：`WRITE_MODE=docker` 需要把 `/var/run/docker.sock` 挂进容器，
  这等价于把宿主机 root 权限交给容器内进程。只在完全可信的环境使用；
  `DOCKER_SOCK` 仅允许 `/var/run/` 或 `/run/` 下的路径，`EMBY_CONTAINER` 只接受
  字母、数字、点、下划线、连字符，避免通过配置注入命令。
- **已内置的防护**：所有外发 HTTP 请求（`core._req`、连通性测试、体检通知）限定 `http/https`
  scheme、拒绝内嵌凭据、响应体上限 8 MB；写文件路径统一 `shlex.quote` 转义并做
  `os.path.realpath` 目标库前缀校验，拒绝 `..` 与越界路径；请求体上限 4 MB。
- **密钥**：Emby API Key、Alist Token、TMDB Key 等密钥字段不会回传浏览器（留空表示不修改）；
  登录密码只存 PBKDF2 哈希；会话 Cookie `HttpOnly` + `SameSite=Lax`。
- **端口**：`HOST` 默认 `0.0.0.0`，只在本机用可设为 `127.0.0.1`。

## 可视化配置

所有运行时配置都可以在网页「设置」页修改，保存在 SQLite 的 `settings` 表里，**保存后立即生效**，不用重建容器：

| 分组 | 内容 |
| --- | --- |
| 基础 | 是否启用「追剧」功能 |
| Emby | 地址 / API Key / 账号密码（带连通性测试） |
| Alist | 地址 / 后台 Token / 旧版数据库路径（带连通性测试） |
| 媒体路径与写文件 | `LIBRARY_ROOT`、`LIB_PATH`、`STREAM_BASE`、`WRITE_MODE` 等 |
| TMDB 元数据 | API Key / 代理（带连通性测试） |
| 网盘搜索（可选） | 多个 PanSou 地址，逐个测试；单源失败不影响其它源 |
| 自定义 | 自定义搜索源、过滤/加权规则（JSON，保存时校验） |
| 高级 | 命名模板、自动选优阈值、分享根目录、体检通知地址、是否更新已存在的 strm/nfo |
| 外观 | `UI_THEME`：三套界面主题一键切换（保存后刷新页面） |
| 安全与登录 | `AUTH_ENABLED` 开关、登录用户名、登录密码（PBKDF2 哈希存储） |

密钥类字段（Emby API Key、Alist Token、TMDB Key 等）不会回传到浏览器；留空表示「不修改」。
优先级为 **网页设置 > 环境变量 > 内置默认值**。只想回到 `.env` 的值，点密钥字段下方的「清除已保存值」即可（删除 `settings` 表中对应行等效）。

## 环境变量

> 下面这些变量仍受支持，作为「首次启动默认值」；网页设置里保存过的同名项会覆盖它们。
> `DB_PATH`、`PORT` 属于启动参数，只能通过环境变量修改。

| 变量 | 默认值 | 说明 |
| --- | --- | --- |
| `EMBY_URL` | `http://127.0.0.1:8096` | Emby 地址 |
| `EMBY_API_KEY` | 空 | Emby API 密钥（推荐） |
| `EMBY_USER` / `EMBY_PASS` | `admin` / 空 | 账号密码登录（无 API Key 时使用） |
| `ALIST_URL` | `http://127.0.0.1:5244` | Alist 地址 |
| `ALIST_TOKEN` | 空 | Alist 后台 token |
| `ALIST_DB` | 空 | 可选，旧版 alist 数据库路径 |
| `LIBRARY_ROOT` | `/volume_img/xiaoya` | 应用侧媒体根目录 |
| `LIB_PATH` | `/media/追剧` | Emby 侧媒体路径（用于元数据补全） |
| `EMBY_MOUNT` | `/media` | Emby 侧媒体根目录（用于路径映射） |
| `SHARE_ROOT` | 见 `.env.example` | 追剧分享的挂载根目录（应用侧） |
| `STREAM_BASE` | `<ALIST_URL>/d` | strm 内的播放地址前缀 |
| `WRITE_MODE` | 自动（有 docker.sock 则 docker） | `local` / `docker` |
| `EMBY_CONTAINER` | `emby` | docker 模式下的 Emby 容器名 |
| `DOCKER_SOCK` | `/var/run/docker.sock` | Docker socket 路径（高危，见「安全说明」） |
| `DB_PATH` | `/data/chase.db` | SQLite 数据库位置（启动参数） |
| `PORT` / `HOST` | `5152` / `0.0.0.0` | 监听端口与地址（启动参数） |
| `TMDB_API_KEY` | 空 | TMDB API Key |
| `TMDB_PROXY` | 空 | 访问 TMDB 的代理 |
| `NOTIFY_URL` | 空 | 体检通知 Webhook（企业微信机器人 / Server酱 / 通用 JSON） |
| `NFO_OVERWRITE` | `0` | 设为 `1` 时，已存在的 strm/nfo 内容变化会覆盖更新（见「同步写入策略」） |
| `PANSOU_SOURCES` | 空 | 可选，JSON 数组，多个 PanSou 地址（如 `["http://a:8888","http://b:8888"]`）；旧 `PANSOU` 单地址仍兼容 |
| `CHASE_ENABLED` | `1` | 设为 `0` 隐藏「追剧」页，只保留影视同步 |
| `UI_THEME` | `classic` | `classic` / `editorial` / `cards`，三套界面主题 |
| `AUTH_ENABLED` | `0` | `1` 开启登录鉴权（还需设置 `AUTH_PASS`） |
| `AUTH_USER` / `AUTH_PASS` | `admin` / 空 | 登录用户名与密码；网页设置保存的密码会转 PBKDF2 哈希 |

> `SESSION_SECRET` 由程序在首次启动时自动生成并持久化到 `settings` 表，无需手工配置。

## 目录结构

```
app.py            Flask 入口 / 页面路由 / 追剧同步引擎
task_manager.py   统一任务中心（有界并发 / 去重 / 路径互斥 / 持久化 / 取消重试 / 优雅停机）
db_backup.py      数据库备份 / 校验 / 离线恢复（也可 python db_backup.py --help）
settings.py       运行时配置中心（网页设置 / 热更新 / 连通性测试 / 密码哈希）
auth.py           可选登录鉴权（默认关闭，开关在设置页）
core.py           Alist / Emby / Docker / PanSou 基础设施与 URL 校验
folders.py        影视同步：扫描、清洗、写 strm/nfo、去重、未匹配隔离
stage.py          命名清洗与 nfo 生成
naming.py         剧集/电影文件名解析与季集映射
naming_lib.py     命名规则库
quality.py        资源质量识别与选优
metadata.py       TMDB 客户端与 Emby 元数据写入
enrich.py         批量补全元数据（电影 / 剧集）
tidy.py           追剧文件整理
quark.py          夸克分享转存（含提取码透传）
templates/        index.html（classic）/ theme-editorial.html / theme-cards.html
                  / pending.html / login.html
static/           app-core.js（两套新主题共用的数据层）
tests/            naming_fixtures.py / naming_baseline.json / naming_diff_report.py
                  / test_naming_contract.py（命名层基准与契约测试）
                  / test_task_manager.py（并发 / 去重 / 路径锁 / 恢复）
                  / test_scan_safety.py（扫描完整性 / 快照保护 / 原子写入）
                  / test_db_and_metadata.py（迁移 / 备份 / single-flight）
                  / test_auth_hardening.py（登录限流 / Origin / 可信来源 / Secure Cookie）
                  / test_backup_and_limits.py（备份校验恢复 / TMDB 响应上限）
```

## 常见问题

- **Emby 收不到新集**：确认 `STREAM_BASE` 可访问、目标目录在 Emby 库路径内；`WRITE_MODE=local` 时确认挂载路径与 `LIBRARY_ROOT` 一致。
- **没有海报/简介**：填 `TMDB_API_KEY`；Emby 只会在「创建扫描」或「刷新元数据」时读本地 nfo。
- **未匹配页条目改名后仍搜不到**：试试英文名或带年份（如 `The Matrix 1999`）。
- **改了地址后没生效**：到「设置」页确认保存成功（保存后立即生效，无需重启）；若仍不对，看「日志」页是否有连接报错。
- **不想用追剧，只要 strm 同步**：在「设置 → 基础」关闭「启用追剧功能」，或把 `CHASE_ENABLED` 设为 `0`。
- **没有 PanSou 能用搜索吗**：不能，搜索依赖至少一个 PanSou 源；但影视同步不依赖它。多源时单源故障不影响搜索，页面会标出失败源。
- **开启登录后进不去了**：确认密码至少 8 位且在「设置 → 安全与登录」保存成功；忘记密码可直接删 `settings` 表中 `AUTH_ENABLED` / `AUTH_PASS` 两行（或把 `AUTH_ENABLED` 设为 `0`）后重启。未设置密码时鉴权不会生效。
- **切换主题后页面空白**：确认 `templates/` 下存在 `theme-editorial.html` / `theme-cards.html` 且 `static/app-core.js` 可访问；在设置页把 `UI_THEME` 改回 `classic` 可随时回到原主题。
- **带提取码的夸克分享同步失败**：升级到本版本后，新增探测、同步、补季、自动换源全链路都会透传提取码；若仍失败，看日志页是否为分享失效。
- **改了 `STREAM_BASE` 但旧 strm 还是旧地址 / 一直没海报简介**：默认「已存在就跳过」，到「设置 → 高级」打开「更新已存在的 strm / nfo」（`NFO_OVERWRITE=1`），下次同步会按内容比较覆盖，并补齐此前 TMDB 查询失败写下的基础 nfo。保持关闭则完全维持原有行为。
- **切换命名层后会不会把库里文件改名**：不会。已存在文件仍走跳过判定，只有此后新写入的文件使用统一后的规则；逐样本影响对照见 `命名规则差异报表.md`。

## 本次修复记录

在保持原有架构与目录结构不变的前提下，修复了代码审查确认的确定性缺陷：

- **依赖**：`requirements.txt` 补上实际使用但未声明的 `pypinyin`，并把 `flask` 收敛到 `>=3.0,<4`；`Dockerfile` 增加 `HEALTHCHECK`。
- **提取码丢失**：`quark.share_walk` / `transfer_share` / `probe_share` 与 `app.py` 的探测、同步、补季、自动换源调用点全链路透传 `passcode`，带提取码的分享不再「新增能探测、同步必失败」。
- **Emby 配置失效**：`EMBY_API_KEY` / `EMBY_USER` / `EMBY_PASS` 真正接入，API 调用改用 `X-Emby-Token` 头而非 URL query；`enrich.py` 与 `metadata.EmbyMeta` 不再使用硬编码地址、库 ID 和 `xiaoya/1234` 凭据，改为运行时从设置读取。
- **确定性 Bug**：`_notify` 的 `settings.resolved(...) TypeError`、`enrich_series` 把生成器当列表用的 `TypeError`、`Alist.storages()` 分页只取第一页、`tidy.py` 里 `core.Emby(token=...)` 参数错误、`_int_arg` 参数校验缺失等。
- **路径与命令注入**：统一改用 `shlex.quote`；`stage.clean_dir_name()` 不再把危险输入原样兜底返回；`folders.restore_pending()` 与 `_write_direct.flush()` 增加 `os.path.realpath` 目标库前缀校验，拒绝 `.`、`..`、绝对路径与越界写入。
- **SSRF / CSRF / 配置注入**：`core._req`、连通性测试、体检通知都限定 `http/https` 并拒绝内嵌凭据，响应体上限 8 MB；`settings.test()` 的表单值先过校验；`DOCKER_SOCK`、`EMBY_CONTAINER` 做白名单校验；开启鉴权时做 `Origin` 同源校验。
- **配置漂移与性能**：`settings.apply()` 同步 `SHARE_ROOT` / `MOUNT_ROOT` 热更新；PanSou 多源改为并发请求；`init_db()` 补齐常用查询索引；`DB_PATH` 默认值与 Dockerfile / compose 对齐到 `/data/chase.db`。
- **新能力**：默认关闭的可开关登录鉴权（`auth.py` + `templates/login.html`）、三套界面主题（`UI_THEME`）与共享数据层 `static/app-core.js`。
- **同步链路优化（第二阶段）**：统一命名层（`naming_lib` 转发 `naming`，10/10 路径样本一致，
  详见 `命名规则差异报表.md`）；`NFO_OVERWRITE` 开关 + 内容比较更新（strm/nfo 变得可更新、
  TMDB 失败的基础 nfo 可补齐）；`stage.nfo_files` 短路 + `metadata` 6h TTL 缓存减少重复 TMDB 请求；
  新增 `tests/` 契约测试与基准采集脚本。

## 本地验证

不依赖 Docker 也能做基础自检（需 Python 3.11+）：

```bash
python -m pip install -r requirements.txt
python -m compileall -q .
python -m unittest discover -s tests -p "test_*.py"      # 契约 / 任务中心 / 扫描安全 / 数据库迁移
python tests/naming_diff_report.py --impact               # 命名规则差异报表 / 切换后复核
python -c "import app; c=app.app.test_client(); print(c.get('/api/status').status_code)"
```

更完整的检查（三套主题渲染、鉴权开关、CSRF/SSRF 拒绝、路径穿越拒绝、nfo/strm 更新策略、
TMDB 短路与缓存等）可用 Flask `test_client` + `unittest.mock` 逐项断言；本项目修复版本已按该方式
完成 64 项端到端验证与 25 项同步链路专项验证；新增 `tests/` 下任务中心、扫描安全、数据库备份恢复、
认证强化、TMDB 响应上限等 mock 测试（不依赖真实 Alist/Emby/TMDB）。

## License

MIT

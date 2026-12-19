# 追剧助手 · Chase-Drama

一个自托管的**多来源 → Emby 媒体同步助手**：既支持 **Alist → Emby strm**，也支持**本地目录 → Emby direct（原地写 NFO，不搬动原视频）**；自动清洗目录名、写入 `movie.nfo` / `tvshow.nfo` / `season.nfo`，让 Emby 直接收录并刮出海报、简介、评分；未匹配到 TMDB 的影片会被隔离或保留待重试，做到「可以少，但是不能有错」。

## 功能

### 媒体来源与影视同步（Alist / 本地目录）
- **多来源统一管理**：每个来源独立配置、独立快照、独立日志（`media_sources` / `media_source_snapshots` / `media_source_logs`），可同时配置多个 Alist 来源与本地目录来源；单来源失败不影响其他来源。
- **Alist 来源（`strm` 模式）**：按 Alist 目录定时同步，自动生成 `strm`（电影 / 剧集 / 综艺 / 动漫 / 短剧），保持原有行为不变。
- **本地目录来源（`direct` 模式）**：
  - **不复制、不移动、不重命名、不删除原视频，也不生成任何 `.strm`**；
  - 只在原视频旁原地写入 sidecar NFO（电影 `movie.nfo`、剧集 `tvshow.nfo` / `season.nfo`），Emby 直接读取本地原视频；
  - 默认不覆盖用户已有的 NFO；开启 `NFO_OVERWRITE=1` 时，仅覆盖由本程序生成（manifest 有登记）且内容变化的 NFO；
  - 增量同步：新增 / 大小或 mtime 变化才写 NFO；删除只记录 `missing`，绝不删除任何原视频。
- **统一解析流水线**：两类来源共用同一套命名清洗、季集识别、花絮识别与 TMDB 元数据逻辑；「影视同步目录」升级为「媒体来源」，旧 `/api/folders*` 接口保留为兼容层。
- **扫描安全**：本地来源只接受容器内绝对路径，拒绝 `..` 与文件系统根目录，可用 `LOCAL_SOURCE_ROOTS` 限定白名单；默认不跟随符号链接并拒绝越界链接；根目录不存在/不可读直接失败，不当作空目录；不完整扫描（子目录失败、超限、超时）不推进快照。
- **Emby 映射与批量刷新**：每个来源可单独配置 `emby_path`（Emby 容器内看到的路径）；写入或新增/变更后按媒体库路径匹配，合并目录后批量调用 `/Library/Media/Updated`（每批 100 条）；路径未映射或连接失败会明确记录 `emby_error`，任务降级为 `completed_with_errors`。
- **预览与测试**：同步前可「预览」（只读扫描 + 解析，不写文件、不更新快照、不触发 Emby），也可「测试来源」（目录可读/可写/视频数量 + Emby 映射 + Alist 可访问）。
- **冲突提示**：跨来源路径重叠/包含关系只提示、不自动删改任何文件；任务按路径互斥执行。
- 同步日志、运行日志；未匹配 TMDB 的影片：Alist 来源隔离到「未匹配」页（分页 / 改名重同步），本地来源保留原视频、不写 NFO，完整扫描后会重试。

### 追剧（可选，面向 xiaoya 全家桶）
- 通过网盘分享链接自动转存、更新到追剧库
- 夸克分享增量转存（每次同步前比对分享目录）
- 剧集命名、特别篇排序、TMDB 元数据补全
- **名称字段分离**：TMDB 名称必填，用于匹配 TMDB；网盘搜索名称可选，用于搜索网盘资源，留空时自动回退到 TMDB 名称
- **TMDB 多选匹配**：匹配 TMDB 时弹出搜索结果，可展开剧集并像文件夹一样勾选「全项目（所有季与集）」、任意多个整季，或展开某季选择具体集数；选择保存为 `tmdb_seasons` / `tmdb_episodes`（兼顾旧 `tmdb_season` 单季字段），并用于同步过滤、集数对齐、自动补充缺失季以及 Emby 分集元数据补全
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

### 五套界面主题

`UI_THEME` 决定首页布局与主题配色，原有三个 ID 保持兼容，并新增两套桌面工作空间：

| 值 | 名称 | 形态 |
| --- | --- | --- |
| `classic`（默认） | Cinema Noir · 影院黑金 | 暖炭色放映室、顶部导航、剧集清单与底部移动导航 |
| `editorial` | Nordic Editorial · 北欧编辑室 | 纸白档案、衬线刊头、左侧导航与表格台账 |
| `cards` | Aurora · 极光卡片 | 渐变刊头、剧集卡片、触屏底部导航；宽屏改为双栏工作区 |
| `midnight` | Midnight Ops · 深海控制台 | 深海蓝底色、左侧控制台导航、青色进度信号与紧凑运维清单 |
| `atelier` | Film Atelier · 电影典藏馆 | 暖纸色典藏台、酒红标记、左侧图标轨与方形档案卡片 |

在「设置 → 界面主题」中可先选择预览卡片，再点击应用；老的设置下拉框和 `POST /api/theme {"theme":"editorial"}` 仍可使用。`midnight` 复用编辑室模板的左侧导航结构并覆盖为深色控制台，`atelier` 复用卡片模板并覆盖为图标轨 + 纸面方形卡片。登录页、未匹配影片页也会读取已选主题。所有主题共用 `static/app-core.js` 的数据与动作接口。订阅列表支持关键词搜索、状态筛选与排序。

移除追剧订阅时默认只删除追剧助手中的订阅配置，保留 Emby 媒体、STRM 目录、Alist 挂载与网盘转存文件。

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

确认连接正常后，进入「媒体来源」（原「影视同步」）页点「新增来源」添加第一个来源即可。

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

## 多来源媒体同步（Alist / 本地目录）

「媒体来源」页支持两种来源类型，同一时间可并存多个来源：

| 来源类型 | 写入模式 | 扫描内容 | 写入物 | 原视频 | 适用场景 |
| --- | --- | --- | --- | --- | --- |
| `alist` | 仅 `strm` | 通过 Alist API 递归列目录 | `.strm` + `.nfo`（写入目标目录） | 不涉及 | 网盘资源经 Alist 挂载，Emby 通过 strm 播放 |
| `local` | 仅 `direct`（首期不支持 `mirror`） | 直接扫描容器内本地目录 | 仅原地写 sidecar NFO（`movie.nfo` / `tvshow.nfo` / `season.nfo`） | **不复制、不移动、不重命名、不删除**，也**不生成 strm** | 已下载到 NAS 本地磁盘的影片/剧集 |

### 本地目录来源的安全约束

- 来源路径必须是**容器内绝对路径**；拒绝 `..` 段与文件系统根目录（`/`、`C:\` 等）。
- 可选白名单 `LOCAL_SOURCE_ROOTS`（逗号/分号分隔，如 `/sources,/mnt/media`）；配置后只允许该目录及其子目录，留空表示允许容器内任意已挂载目录（仍执行上述限制）。
- 扫描使用 `os.scandir` 递归，不拼接 shell 命令；**默认不跟随符号链接**，且无论是否跟随都会拒绝指向来源根目录之外的符号链接；开启「跟随符号链接」时会做 `(st_dev, st_ino)` 循环检测。
- 根目录不存在/不是目录/不可读 → 任务直接失败并保留上次快照；**绝不当作空目录**。子目录读取失败、文件数达到 `ALIST_SCAN_MAX_FILES`、扫描超时 → `complete=False`，状态记为 `partial`，**不推进/不清空快照**。
- 「写入 NFO」开启时来源目录需可写；只读挂载请关闭「生成 NFO」（仍可扫描并触发 Emby 刷新，但无 NFO 可写）。

### Docker 双容器挂载示例

Chase-Drama 与 Emby 需要**各自**以容器内路径访问同一份媒体文件（路径可以不同，通过来源的「Emby 路径」映射）：

```yaml
services:
  chase-drama:
    volumes:
      - ./data:/data
      # 本地来源目录：需要原地写 NFO 时用读写挂载
      - /mnt/nas/media/movies:/sources/movies
      - /mnt/nas/media/tv:/sources/tv
    environment:
      LOCAL_SOURCE_ROOTS: /sources          # 可选：限制可配置的本地来源范围

  emby:
    volumes:
      # Emby 只需只读即可读取原视频与 NFO；容器内路径可以与上面不同
      - /mnt/nas/media/movies:/media/movies:ro
      - /mnt/nas/media/tv:/media/tv:ro
```

对应在「媒体来源」里新增本地来源时填写：

- 来源路径：`/sources/movies`（Chase-Drama 容器内）
- Emby 路径：`/media/movies`（Emby 容器内，用于刷新 `/Library/Media/Updated` 与媒体库匹配）
- 媒体库：`电影`（剧集填 `电视剧`，决定按电影还是剧集解析与生成 NFO）

> 不需要挂载 Docker Socket；`WRITE_MODE` 仅影响追剧的写入通道，本地来源 direct 模式不依赖它。
> 若把来源目录以 `:ro` 挂载，请关闭该来源的「生成 NFO」，否则测试来源会提示不可写。

### Emby 路径映射与刷新

- 同步写入后，Chase-Drama 按来源的 `emby_path` 拼出实际目录，调用 Emby `/Library/VirtualFolders` 匹配所属媒体库的路径；匹配不到任何库会记录「Emby 路径未匹配到任何媒体库」并将任务降级为 `completed_with_errors`。
- 匹配成功的目录会合并为一次 `/Library/Media/Updated` 请求（每批最多 100 条），而不是逐个目录通知；没有新增/变更时不会重复请求 Emby。
- 测试来源时也会校验 `emby_path` 是否能连上 Emby 并落到某个媒体库路径内。
- `emby_path` 必须是 Emby 进程/容器内能看到的绝对路径（Linux 风格 `/media/...`）；Chase-Drama 与 Emby 的挂载路径不同时，务必分别填写来源路径与 Emby 路径。

### 未匹配影视的处理

- Alist 来源保持原有逻辑：电影未匹配 TMDB 时移入未匹配区（`PENDING_LIB` / 待处理页），不加入 Emby。
- 本地来源：电影未匹配 TMDB 时**保留原视频、不写 NFO**，记录 `unmatched_shows` 并排除出快照，下次完整扫描会自动重试；不会因此删除或移动任何文件。

> Alist 多来源与「设置 → 网盘搜索」里的 PanSou 多来源是两回事：前者是同步的媒体来源，后者只影响「搜索」页与自动订阅/换源。

### 数据库升级、备份与回滚

- 启动或首次调用 `folders.init_tables` 时自动建新表：`media_sources`、`media_source_snapshots`、`media_source_logs`、`media_source_artifacts`（程序生成的 NFO 清单）、`media_migrations`。
- 若存在旧 `folders` / `folder_snapshots` / `folder_logs` 数据且尚未迁移：
  1. 先在 `DB_PATH` 同级 `backups/` 目录生成 `pre-migration-*.db` 备份；
  2. 逐条迁移旧目录为 `source_type='alist'`、`target_mode='strm'` 的来源（保留 `legacy_folder_id`、启用状态、间隔、上次同步/消息/新增数及快照/日志）；
  3. 逐字段/快照/日志校验并查重，任何一项失败立即 `ROLLBACK`（旧表保持原样并抛错，修复后可安全重试）；
  4. 校验通过后记录 `media_migrations(name='folders_to_media_sources_v1')`，重复执行幂等，不会重复插入。
- 旧 `/api/folders*` 接口全部保留为兼容层（读写均落到 `media_sources`，`alist_path` 映射 `source_root`），旧页面/脚本可继续使用。
- **回滚**：停止服务后执行 `python db_backup.py --restore backups/pre-migration-xxxx.db --yes`，即可恢复到迁移前的旧表结构（恢复前会自动校验备份、保留 `pre-restore-*.db` 现场副本并做完整性检查）。
- 删除来源只删除配置、快照、日志与 artifact 登记，**不删除任何媒体文件**。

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
- **去重**：同一 `show_id`（`show:<id>`）、同一媒体来源（`source:<id>`，兼容旧 `folder:<id>`）在 queued/running 期间只保留一个任务。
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
| 外观 | `UI_THEME`：五套界面主题一键切换（保存后刷新页面） |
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
| `NFO_OVERWRITE` | `0` | 设为 `1` 时，已存在的 strm/nfo 内容变化会覆盖更新（见「同步写入策略」）；本地来源仅覆盖由本程序生成（manifest 登记）的 NFO，用户已有 NFO 始终保留 |
| `LOCAL_SOURCE_ROOTS` | 空 | 可选，本地来源根目录白名单（逗号/分号分隔的容器内路径，如 `/sources,/mnt/media`）；留空允许任意已挂载目录（仍拒绝根目录与 `..`） |
| `PANSOU_SOURCES` | 空 | 可选，JSON 数组，多个 PanSou 地址（如 `["http://a:8888","http://b:8888"]`）；旧 `PANSOU` 单地址仍兼容 |
| `CHASE_ENABLED` | `1` | 设为 `0` 隐藏「追剧」页，只保留影视同步 |
| `UI_THEME` | `classic` | `classic` / `editorial` / `cards` / `midnight` / `atelier`，五套界面主题 |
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
sources/          多来源适配器与写入器
  base.py          统一 MediaFile / ScanResult / MediaEntry / MediaSourceAdapter
  alist_adapter.py  Alist 来源适配器（包装 core.Alist.walk）
  local_adapter.py  本地目录来源适配器（安全扫描、路径约束、身份指纹）
  writers.py        AlistStrmWriter / LocalDirectWriter / ArtifactManifest / 原子写入
folders.py        多来源同步引擎：迁移、扫描、解析、来源/目标写入、Emby 刷新、日志与快照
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
                  / test_media_sources.py（适配器契约 / 本地 direct / 多源并存 / 迁移回滚 / 来源 API）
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
- **Local 来源提示目录不可写**：容器内以 `:ro` 挂载了来源目录，需要原地写 NFO 时改为读写挂载；或编辑来源关闭「生成 NFO」。
- **Local 来源提示不在允许的根目录内**：检查 `.env` / 设置页的 `LOCAL_SOURCE_ROOTS` 是否包含该容器内路径（留空则不限制）。
- **本地来源一直 `completed_with_errors` 且提示 Emby 路径未匹配**：确认来源的「Emby 路径」填的是 **Emby 容器内**能看到的绝对路径，且该路径位于 Emby 某个媒体库的路径之下（类型在「测试来源」里可直接看到 Emby 检查结果）。
- **本地来源没有生成 strm**：direct 模式按设计**不生成 strm**，只写 sidecar NFO，Emby 直接读取原视频；需要 strm 请使用 Alist 来源。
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
- **新能力**：默认关闭的可开关登录鉴权（`auth.py` + `templates/login.html`）、五套界面主题（`UI_THEME`）与共享数据层 `static/app-core.js`。
- **同步链路优化（第二阶段）**：统一命名层（`naming_lib` 转发 `naming`，10/10 路径样本一致，
  详见 `命名规则差异报表.md`）；`NFO_OVERWRITE` 开关 + 内容比较更新（strm/nfo 变得可更新、
  TMDB 失败的基础 nfo 可补齐）；`stage.nfo_files` 短路 + `metadata` 6h TTL 缓存减少重复 TMDB 请求；
  新增 `tests/` 契约测试与基准采集脚本。

- **多来源同步升级**：新增 `sources/`（统一 `MediaSourceAdapter` / `MediaFile` / `ScanResult` / `Destination Writer`），
  支持 Alist（strm）与本地目录（direct：原视频不动、不生成 strm、原地写 sidecar NFO）并存；
  新增 `media_sources` / `media_source_snapshots` / `media_source_logs` / `media_source_artifacts` / `media_migrations`
  与旧 `folders` 自动迁移（迁移前 `pre-migration-*` 备份、字段/快照/日志校验、失败回滚、幂等）；
  `/api/sources*` 新来源 API 与旧 `/api/folders*` 兼容层；三套布局主题统一支持五种配色及「媒体来源」管理（类型/路径/Emby 路径/预览/测试/冲突提示）；
  批量 Emby 刷新与明确错误、本地扫描安全约束与不完整扫描保留快照。

## 本地验证

不依赖 Docker 也能做基础自检（需 Python 3.11+）：

```bash
python -m pip install -r requirements.txt
python -m compileall -q .
python -m unittest discover -s tests -v
python -m unittest discover -s tests -p "test_*.py"      # 契约 / 任务中心 / 扫描安全 / 数据库迁移
python tests/naming_diff_report.py --impact               # 命名规则差异报表 / 切换后复核
python -c "import app; c=app.app.test_client(); print(c.get('/api/status').status_code)"
```

更完整的检查（五种主题渲染、鉴权开关、CSRF/SSRF 拒绝、路径穿越拒绝、nfo/strm 更新策略、
TMDB 短路与缓存等）可用 Flask `test_client` + `unittest.mock` 逐项断言；当前 `tests/` 下共有
**130 项**自动化测试通过，覆盖任务中心、扫描安全、数据库备份恢复、认证强化、TMDB 响应上限、多源媒体同步
（适配器契约 / 本地 direct / 多源并存 / 迁移回滚 / 来源 API）、TMDB 季/集多选与五主题合约。

五主题响应式烟测：

```bash
python -m pip install playwright && python -m playwright install chromium  # 首次需浏览器
python tests/e2e_theme_smoke.py
python tests/e2e_tmdb_season.py   # 五主题 TMDB 季/集多选交互烟测（桌面 + 移动）
```

烟测覆盖 5 主题 × 6 个导航面板 × 3 视口，共 90 项溢出/错误检查，并把 15 张截图写到
`docs/screenshots/`；`e2e_tmdb_season.py` 另生成 5 张桌面 + 5 张移动端截图并验证季/集选择回填。
> 说明：以上为静态检查与 mock 单元/烟测结果；本项目未在真实 NAS / Emby 环境完成端到端联调，实际部署后请先用「测试来源」「预览」确认路径与权限。

## 项目文档

- [基线与改造盘点](BASELINE_AUDIT.md)
- [前端 DOM / API / 事件合约](UI_CONTRACT.md)
- [多源同步设计](MULTI_SOURCE_DESIGN.md)
- [UI 设计系统与主题规范](UI_DESIGN_SYSTEM.md)
- [数据库迁移、备份与回滚](MIGRATION.md)
- [测试报告](TEST_REPORT.md)

## License

MIT

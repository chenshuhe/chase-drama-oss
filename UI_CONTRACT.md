# 前端 DOM / API / 事件合约

## 1. 主题选择合约

- 合法主题 ID：`classic`、`editorial`、`cards`、`midnight`、`atelier`。
- `body[data-theme]` 始终等于当前主题 ID；模板映射：
  - `classic` → `templates/index.html`
  - `editorial` / `midnight` → `templates/theme-editorial.html`
  - `cards` / `atelier` → `templates/theme-cards.html`
- 主题持久化：`POST /api/theme`，请求体 `{"theme":"<id>"}`；设置页的下拉框和主题卡片均可写入同一设置。
- 主题只改变 HTML 外壳、CSS token 和布局类；业务接口、状态对象和动作函数保持不变。

## 2. 稳定 DOM 挂载点

主题模板（以及兼容的旧页面）应保留以下挂载点或等价行为：

| 选择器 / id | 用途 |
| --- | --- |
| `#showRows` | 追剧订阅列表容器 |
| `#folderRows` / `#sourceRows` | 媒体来源列表 |
| `#logRows` | 运行日志 |
| `#taskRows` / `#jobRows` | 任务中心列表 |
| `#searchResults` | 网盘搜索结果 |
| `#settingsGroups` | 设置分组 |
| `[data-theme-card]`、`[data-apply-theme]` | 主题预览卡片与应用按钮 |
| `body[data-theme]` | 当前主题标识 |
| `#addName`、`#edName` | 新增/编辑界面的 TMDB 名称输入（必填，用于匹配 TMDB） |
| `#addSearchKw`、`#edSearchKw` | 网盘搜索名称输入（可选，留空时使用 TMDB 名称） |
| `#addTmdbStatus`、`#edTmdbStatus` | TMDB 匹配状态提示；`dataset.tmdbId` 保存选中剧集 ID，`dataset.tmdbSeasons` 保存整季 JSON 数组，`dataset.tmdbEpisodes` 保存 `{季号:[集号...]}` JSON，`dataset.tmdbSeason` 仅保留单季兼容值；字段全空表示全项目 |
| `#tmdbMask`、`#tmdbPickKw`、`#tmdbPickBody`、`#tmdbPickFoot` | TMDB 搜索、季/集树选择弹层、关键词输入、结果容器与固定底部操作栏；树节点使用 `data-tp-all`、`data-tp-season-check`、`data-tp-expand`、`data-tp-ep` 委托事件 |

## 3. 共享前端 API（`window.Chase`）

核心数据/刷新：

```js
Chase.api(path, options)          // fetch + JSON 解析 + 统一错误抛出
Chase.json(body)                  // 返回 JSON 请求头/序列化配置
Chase.refresh(what)               // status | shows | folders | logs | settings | health | jobs | auth
Chase.all()                       // 刷新全部数据
Chase.on(event, handler)          // 订阅事件
Chase.data                        // 最近一次加载的数据快照
```

动作（节选）：

```js
Chase.addShow(body)               // POST /api/shows
Chase.toggleShow(id, enabled)     // 启停追剧订阅
Chase.editShow(id, body)          // 编辑（TMDB 名称与网盘搜索名称分开保存）
Chase.delShow(id)                 // 默认仅删除订阅配置
Chase.saveSource(body, id)        // 新增/保存媒体来源
Chase.deleteSource(id)            // 删除来源配置（媒体文件保留）
Chase.testSource(idOrBody, body)  // 测试来源
Chase.previewSource(id)           // 扫描预览
Chase.syncSource(id, forced)      // 触发同步
Chase.search(kw, types)           // 网盘搜索
Chase.switchTheme(theme)          // 切换并持久化主题
Chase.cancelJob(id) / Chase.retryJob(id)
```

兼容别名保留：`Chase.syncFolder`、`syncFolders`、`toggleFolder`、`setFolderInterval`、`saveFolder`、`deleteFolder`。追剧内嵌资源使用独立的 `showSources` / `discoverShowSources` / `deleteShowSource`，避免与来源配置删除混淆。

事件名：`status`、`shows`、`sources`、`folders`（与 sources 同数据）、`logs`、`settings`、`health`、`jobs`、`auth`、`search`、`tick`（每秒一次）。

## 4. HTTP API（主要）

### 追剧

- `GET/POST /api/shows`、`GET /api/shows/<id>/sources`、`POST /api/shows/<id>/sources/discover`、`DELETE /api/shows/<id>/sources/<sid>`。
- `POST /api/shows/<id>/toggle`、`/interval`、`/edit`、`/delete`、`/sync`。
- `GET /api/tmdb/candidates?kw=<q>&kind=movie|tv`：未配置 key 返回 503 JSON；上游/网络失败返回 502；成功返回 `{"ok":true,"items":[...],"recommended":...}`。匹配 TMDB 只使用 TMDB 名称；网盘搜索使用独立的 `search_kw`，未填写或为空时回退到 TMDB 名称。新增时 `tmdb_name` 必填；编辑时若传入空 `tmdb_name` 返回 400，若完全不传名称相关字段则保留原值。
- `GET /api/tmdb/series/<tid>`：返回 `{"ok":true,"item":{...,"seasons":[{"season_number":0,...}]}}`；未配置 key 返回 503，上游失败返回 502，TMDB 无此剧返回 404。
- 新增/编辑/绑定接受 `tmdb_seasons`（季号数组，`0` 为特别篇、`1-99` 为普通季）与 `tmdb_episodes`（`{季号:[集号...]}`，集号 `1-9999`），同时兼容旧 `tmdb_season` 单季字段；所有选择字段为空表示全项目，电影忽略选择。选具体季或集数前必须有 `tmdb_id`，否则返回 400；编辑时若更换 `tmdb_id` 且未传选择字段，则清空旧选择。
- `GET /api/tmdb/series/<tid>/season/<season>`：返回指定季 `{"ok":true,"season":N,"episodes":[{"episode_number":1,"name":...,"air_date":...,"overview":...}]}`，用于多选弹层展开具体集数；未配置 key 返回 503，上游失败返回 502，无此季返回 404。

### 多源

- `GET /api/sources`、`POST /api/sources/create`、`POST /api/sources/<id>/test`、`POST /api/sources/test`。
- `POST /api/sources/<id>/preview`、`/sync`、`/toggle`、`/interval`、`/delete`。
- `POST /api/sources/sync`：同步全部启用来源。
- 返回结构保留旧 `/api/folders` 字段，并对 `source_type`、`target_mode`、`status`、`preview` 等扩展字段兼容。

### 任务与运维

- `GET /api/jobs`、`POST /api/jobs/<id>/cancel`、`POST /api/jobs/<id>/retry`。
- `GET /api/status`、`/api/logs`、`/api/health`、`/api/auth`、`/api/settings`。
- `POST /api/settings`、`/api/settings/test`、`/api/theme`。
- 写操作经过 CSRF/Origin 校验（取决于鉴权与配置）；默认本地模式关闭登录闸门，但 Origin 校验仍生效。

## 5. 行为不变量

1. 五套主题共用同一套 API 和状态逻辑，主题不得复制或改写业务数据。
2. 删除追剧订阅或删除来源配置不会删除媒体文件、STRM 文件、Alist 挂载或网盘转存文件。
3. 本地 `direct` 来源扫描不得复制、移动、重命名或删除视频；NFO 写入可通过配置关闭，且不覆盖用户已有 NFO。
4. TMDB 搜索未配置 key 或上游失败必须返回可读错误，不能静默伪装成“无匹配”。
5. 不完整扫描不能推进全量快照或认定源文件消失。
6. 剧集选定具体季后，集数指南、缺季发现、自动补源与 Emby 分集补全只处理该季；季号 `0` 不能被误当作空值，编辑选择「全剧」必须把已保存季号清空。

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

### 两种写文件方式

| 方式 | 说明 | 需要 |
| --- | --- | --- |
| `WRITE_MODE=local` | 应用容器直接写挂载进来的媒体目录 | 把媒体根目录挂到容器（与 `LIBRARY_ROOT` 一致） |
| `WRITE_MODE=docker` | 通过 Docker API 在 Emby 容器内写文件（同 xiaoya 全家桶） | 挂载 `/var/run/docker.sock` |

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
| 高级 | 命名模板、自动选优阈值 |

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
| `EMBY_MOUNT` | `/media` | Emby 侧媒体根目录（用于路径映射） |
| `STREAM_BASE` | `<ALIST_URL>/d` | strm 内的播放地址前缀 |
| `WRITE_MODE` | 自动（有 docker.sock 则 docker） | `local` / `docker` |
| `EMBY_CONTAINER` | `emby` | docker 模式下的 Emby 容器名 |
| `DOCKER_SOCK` | `/var/run/docker.sock` | Docker socket 路径 |
| `DB_PATH` | `/data/chase.db` | SQLite 数据库位置 |
| `TMDB_API_KEY` | 空 | TMDB API Key |
| `TMDB_PROXY` | 空 | 访问 TMDB 的代理 |
| `PANSOU_SOURCES` | 空 | 可选，JSON 数组，多个 PanSou 地址（如 `["http://a:8888","http://b:8888"]`）；旧 `PANSOU` 单地址仍兼容 |
| `CHASE_ENABLED` | `1` | 设为 `0` 隐藏「追剧」页，只保留影视同步 |

## 目录结构

```
app.py          Flask 入口 / 页面路由
settings.py     运行时配置中心（网页设置 / 热更新 / 连通性测试）
core.py         Alist / Emby / Docker 基础设施
folders.py      影视同步：扫描、清洗、写 strm/nfo、去重、未匹配隔离
stage.py        命名清洗与 nfo 生成
metadata.py     TMDB 客户端与 Emby 元数据写入
enrich.py       批量补全元数据（电影 / 剧集）
tidy.py         追剧文件整理
quark.py        夸克分享转存
templates/      index.html / pending.html
```

## 常见问题

- **Emby 收不到新集**：确认 `STREAM_BASE` 可访问、目标目录在 Emby 库路径内；`WRITE_MODE=local` 时确认挂载路径与 `LIBRARY_ROOT` 一致。
- **没有海报/简介**：填 `TMDB_API_KEY`；Emby 只会在「创建扫描」或「刷新元数据」时读本地 nfo。
- **未匹配页条目改名后仍搜不到**：试试英文名或带年份（如 `The Matrix 1999`）。
- **改了地址后没生效**：到「设置」页确认保存成功（保存后立即生效，无需重启）；若仍不对，看「日志」页是否有连接报错。
- **不想用追剧，只要 strm 同步**：在「设置 → 基础」关闭「启用追剧功能」，或把 `CHASE_ENABLED` 设为 `0`。
- **没有 PanSou 能用搜索吗**：不能，搜索依赖至少一个 PanSou 源；但影视同步不依赖它。多源时单源故障不影响搜索，页面会标出失败源。

## License

MIT

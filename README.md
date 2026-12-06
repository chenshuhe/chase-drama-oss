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

> 追剧功能依赖 xiaoya 风格的环境（Alist 分享库 + Emby + 可选的 docker 写入通道）。不满足时只用「影视同步」即可。

## 前提

- **Emby**（负责播放；建议 4.x）
- **Alist**（负责挂载网盘、提供 `/d` 直链）
- 可选：**TMDB API Key**（[申请](https://www.themoviedb.org/settings/api)），用于封面/简介/评分补全

## 快速开始

```bash
cp .env.example .env   # 按注释填写 Emby / Alist 地址
docker compose up -d --build
```

打开 `http://NAS_IP:5152`，进入「影视同步」页，点「新增」添加第一个目录即可。

### 两种写文件方式

| 方式 | 说明 | 需要 |
| --- | --- | --- |
| `WRITE_MODE=local` | 应用容器直接写挂载进来的媒体目录 | 把媒体根目录挂到容器（与 `LIBRARY_ROOT` 一致） |
| `WRITE_MODE=docker` | 通过 Docker API 在 Emby 容器内写文件（同 xiaoya 全家桶） | 挂载 `/var/run/docker.sock` |

## 环境变量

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
| `PANSOU` | 空 | 可选，网盘搜索接口地址 |

## 目录结构

```
app.py          Flask 入口 / 页面路由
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

## License

MIT

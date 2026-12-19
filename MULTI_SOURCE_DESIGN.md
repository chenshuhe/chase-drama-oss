# 多源影视同步设计

## 1. 来源抽象

`sources/base.py` 定义统一数据模型与适配器接口：

```python
SOURCE_TYPES = ("alist", "local")
TARGET_MODES = ("strm", "direct", "mirror")
LOCATOR_TYPES = ("alist_path", "local_path")

class MediaSourceAdapter:
    def validate(self, source_config): ...
    def scan(self, source_config, job_id=None, **kwargs): ...
    def get_identity(self, source_config, media_file): ...
```

- `MediaFile`：来源无关的媒体文件描述，包含 `relative_path`、`locator`、`locator_type`、大小、mtime、etag 和稳定身份字段。
- `ScanResult`：所有适配器必须返回的统一扫描结果；只有 `complete=True` 才能推进全量快照或判断旧文件消失。`truncated`、`failed_dirs`、`errors` 会保留为不完整扫描证据。
- `MediaEntry`：解析后的电影/剧集/花絮条目，包含 `media_type`、季、集、显示名、年份和来源身份。

## 2. 适配器

### AlistSource

- 复用 `folders.py` 中原有 Alist 递归扫描逻辑，保留 offset/total 分页、超时、最大文件数、目录失败记录。
- 输出 `locator_type="alist_path"`，配合 `strm` 或现有 Emby 路径映射生成 STRM。
- 根目录不可用、部分子目录失败、截断和超时都会显式标记不完整，不把失败扫描误判为“文件已消失”。

### LocalFilesystemSource

- 使用本地文件系统遍历（`os.scandir`/`os.walk` 风格），不调用 Alist API。
- `validate()` 检查根目录存在、可读、可写（按配置），并统计媒体文件数量。
- 安全约束：拒绝根目录缺失、路径穿越、符号链接逃逸；默认不跟随符号链接，检测到符号链接循环时标记不完整；支持排除模式和扩展名白名单。
- 支持在扫描过程中按取消检查点中止。
- `target_mode="direct"` 时媒体 `locator` 指向真实本地文件，不复制、移动、重命名或删除视频。

## 3. 写入与 Emby 路径

- STRM 路径和 Emby 媒体相对路径由 `sources/naming.py` 统一生成（电影与剧集命名规则共用同一套规范化逻辑）。
- Emby 双容器路径映射：来源路径按配置的容器根映射到 Emby 可见根；映射失败时记录告警并跳过刷新，不阻塞媒体入库。
- 刷新 Emby 失败不会回滚已成功写入的 STRM/NFO；任务结果保留失败原因供任务中心重试。
- 本地 NFO：direct 模式下可写 NFO；用户已有 NFO 受保护，生成 NFO 与用户 NFO 区分；关闭 `write_nfo` 时不写；开启后可增量回填缺失 NFO。

## 4. 去重与冲突

- 身份策略：优先使用来源内稳定身份（来源 id + locator/relative_path/mtime/etag 组合），影视身份使用解析后的影视/季/集键。
- 同一来源重复扫描按稳定身份增量更新，不重复生成条目。
- 多个来源指向同一影视时保留来源隔离的快照和日志，检测到冲突时写入冲突报告，不做静默覆盖。
- 父目录与子目录同时被扫描时使用路径互斥，避免重复产物。
- 只有完整扫描才更新全量快照；不完整扫描保留上一份有效快照，并在任务中心显示不完整原因。

## 5. 任务中心

- 任务类型覆盖来源同步、扫描、追剧更新、Emby 刷新等；任务表记录状态、进度、父任务、错误信息和取消/重试语义。
- 并发 worker 数量有上限保护；同一来源/同一父路径通过去重锁避免重复任务。
- 取消：排队任务立即取消；运行中任务在检查点协作取消并等待结束。
- 重试：保留失败任务记录，创建新任务并记录 parent_job，拒绝重试活跃/不存在任务。
- 启动恢复：服务异常退出后，将遗留运行中任务标记为可恢复/失败状态，避免永久占用队列。
- 失败隔离：单个任务异常不影响 worker 存活和其他任务。

## 6. 数据库

新增表（`folders.py`）：

- `media_sources`：来源配置、类型、根、目标路径、Emby 路径、库、启用、间隔、排除/扩展名、写 NFO、跟随符号链接、优先级、旧文件夹 id。
- `media_source_snapshots`：每个来源的最新完整快照。
- `media_source_logs`：每次扫描/同步结果、计数、错误详情与旧日志关联。
- `media_source_artifacts`：来源已生成产物路径和类型，按 `(source_id, artifact_path)` 唯一。
- `media_migrations`：迁移名称、应用时间、详情（含迁移前备份路径）。

旧表 `folders`、`folder_snapshots`、`folder_logs` 保留只读/兼容映射，确保旧 Alist 用户升级后无须重新配置。迁移与回滚详见 `MIGRATION.md`。

## 7. 明确不在本期范围

- WebDAV、S3、对象存储适配器未实现，接口已预留。
- 本地 `mirror` 模式仅存在于枚举中，本期不提供完整镜像复制实现和验收。
- 真实 Emby 媒体库扫描/播放验证未执行，需要目标环境联调。

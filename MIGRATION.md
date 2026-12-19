# 数据库迁移、备份与回滚

## 1. 迁移内容

应用启动/数据库初始化时，在原有表结构初始化后追加幂等迁移 `folders_to_media_sources_v1`：

- 创建 `media_sources`、`media_source_snapshots`、`media_source_logs`、`media_source_artifacts`、`media_migrations`。
- 将旧 `folders` 每条记录迁移为 `media_sources`：来源类型固定为 `alist`、目标模式固定为 `strm`；保留 `alist_path` 到 `source_root`、`target_path`（同时写入 `emby_path`）、`library`、`enabled`、`interval_min`、`last_sync`、`last_msg`、`last_new`。迁移记录的 `include_ext`/`exclude_patterns` 为空，`follow_symlinks=0`、`write_nfo=1`。
- 旧快照复制到 `media_source_snapshots`，旧日志按 `folder_id` 复制并保留旧日志 ID 关联，通过 `legacy_folder_id` 保留与旧表的可追踪关系。
- 迁移按 `legacy_folder_id` 检查未迁移记录，重复启动不会重复插入；迁移完成在 `media_migrations` 记录 `folders_to_media_sources_v1`。

迁移前会调用 `db_backup.backup_db(db_path, keep=10, prefix="pre-migration")` 生成 SQLite 在线备份（WAL 下一致），备份位于数据库同目录的 `backups/`。

## 2. 启动时自动迁移

默认数据库路径由 `DB_PATH` 决定（Docker 示例为 `/data/chase.db`）。应用启动调用数据库初始化时自动执行迁移；生产升级前建议先执行一次手工备份：

```bash
# 仓库示例 compose 的容器名是 chase-drama；请按实际容器名替换
docker exec chase-drama python db_backup.py --backup --keep 10
# 容器内直接执行：python /app/db_backup.py --backup --keep 10
```

## 3. 回滚方式

### 3.1 应用版本回滚

保留旧版本镜像/源码后，先停止应用容器，再用旧镜像启动；旧表未被删除，旧代码仍可读取 `folders`。新表数据在旧版本下被忽略，但不会丢失数据。

### 3.2 数据库回滚（推荐用于迁移失败）

1. 停止应用容器，确认没有进程写库。
2. 列出备份并校验：

```bash
docker exec chase-drama python db_backup.py --list
docker exec chase-drama python db_backup.py --verify /data/backups/pre-migration-YYYYMMDD-HHMMSS.db
```

3. 恢复（恢复前工具会自动把当前库另存为 `pre-restore-*.db`，再原子替换并做完整性检查）：

```bash
docker exec chase-drama python db_backup.py --restore /data/backups/pre-migration-YYYYMMDD-HHMMSS.db --yes
```

4. 重新启动应用。若恢复的是迁移前备份，`media_sources` 等表不存在，应用会在下一次启动重新尝试迁移。

### 3.3 UI 主题回滚

主题切换不影响数据库结构和业务数据。设置页或接口切回原主题即可：

```bash
curl -X POST http://127.0.0.1:5153/api/theme \
  -H 'Content-Type: application/json' \
  -d '{"theme":"classic"}'
```

若误删主题模板，可将 `UI_THEME=classic` 或数据库中 `settings` 的 `ui_theme` 改回 `classic`（默认主题）。

## 4. 已验证与未验证

- 已通过自动化测试：字段/快照/日志保留、备份生成、用备份恢复、迁移失败自动回滚并保留旧数据、旧 API 兼容。
- 生产 Docker 环境的真实迁移只应通过备份 + “测试来源/预览”做灰度验证；本次未在真实生产数据上执行迁移测试。

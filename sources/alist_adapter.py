# -*- coding: utf-8 -*-
"""Alist 来源适配器：包装现有 core.Alist.walk，输出统一 ScanResult/MediaFile。"""
import os
import time

from sources.base import MediaFile, MediaSourceAdapter, ScanResult, now_str


class AlistSourceAdapter(MediaSourceAdapter):
    source_type = "alist"

    def __init__(self, client_factory=None):
        # 允许注入 client（测试/替换）；默认每次新建 core.Alist
        self._client_factory = client_factory

    def _client(self):
        if self._client_factory is not None:
            return self._client_factory()
        from core import Alist
        return Alist()

    def validate(self, source_config):
        root = str(source_config.get("source_root") or "").strip()
        if not root.startswith("/"):
            return {"ok": False, "source_type": "alist",
                    "msg": "Alist 来源路径必须以 / 开头"}
        try:
            client = self._client()
            items, total = client.list_dir_meta(root.rstrip("/") or "/", page=1, per_page=1)
            return {"ok": True, "source_type": "alist", "path": root,
                    "total": total, "items": len(items or []),
                    "msg": "Alist 目录可访问"}
        except Exception as exc:
            return {"ok": False, "source_type": "alist", "path": root,
                    "msg": "Alist 目录测试失败: %s" % exc}

    def scan(self, source_config, job_id=None, on_log=None, **kwargs):
        started = now_str()
        t0 = time.time()
        root = str(source_config.get("source_root") or "").strip()
        source_id = int(source_config.get("id") or 0)
        files = []
        raw = None
        last_exc = None
        # Alist 偶发列目录失败，保持旧行为：等 20s 重试一次
        for attempt in range(2):
            if job_id and attempt == 0:
                _check_cancel(job_id)
            try:
                client = self._client()
                raw = client.walk(root, on_log=on_log)
                break
            except Exception as exc:
                if type(exc).__name__ == "TaskCancelled":
                    raise
                last_exc = exc
                if attempt == 0:
                    if job_id:
                        _check_cancel(job_id)
                    time.sleep(20)
        if raw is None:
            raise last_exc
        if job_id:
            _check_cancel(job_id)

        for it in list(raw):
            if isinstance(it, MediaFile):
                mf = it
                if not mf.source_id:
                    mf.source_id = source_id
                if not mf.locator_type:
                    mf.locator_type = "alist_path"
            else:
                rel, size = it[0], it[1] if len(it) > 1 else 0
                name = str(rel).rsplit("/", 1)[-1]
                mf = MediaFile(
                    source_id=source_id,
                    relative_path=str(rel),
                    name=name,
                    extension=os.path.splitext(name)[1].lower(),
                    size=int(size or 0),
                    mtime=None,
                    locator=str(rel),
                    locator_type="alist_path",
                )
            files.append(mf)
        failed_dirs = list(getattr(raw, "failed_dirs", None) or [])
        errors = []
        raw_error = getattr(raw, "error", "") or ""
        if raw_error:
            errors.append(str(raw_error))
        if failed_dirs:
            errors.append("%d 个目录读取失败（如 %s）" % (len(failed_dirs), str(failed_dirs[0])[:120]))
        res = ScanResult(
            files=files,
            complete=bool(getattr(raw, "complete", False)),
            scanned_count=len(files),
            failed_dirs=failed_dirs,
            errors=errors,
            started_at=started,
            finished_at=now_str(),
            truncated=bool(getattr(raw, "truncated", False)),
            scanned_dirs=int(getattr(raw, "scanned_dirs", 0) or 0),
            elapsed_seconds=round(time.time() - t0, 2),
            error=raw_error,
        )
        return res

    def get_identity(self, source_config, media_file):
        root = str(source_config.get("source_root") or "").rstrip("/")
        rel = str(media_file.relative_path or "").lstrip("/")
        return "alist:%s/%s" % (root, rel)


def _check_cancel(job_id):
    try:
        import task_manager
        task_manager.check_cancel(job_id)
    except ImportError:
        pass

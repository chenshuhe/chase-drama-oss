# -*- coding: utf-8 -*-
"""本地目录来源适配器。

安全约束：
- 只接受绝对路径，拒绝 `..` 段与文件系统根目录；
- 使用 os.scandir 递归，不拼接 shell 命令；
- 默认不跟随符号链接；即使不跟随，也会检测指向来源根目录之外的符号链接并拒绝；
- 任何目录读取失败/权限不足/超时/达到上限/越界链接都会令 complete=False；
- 根目录不存在或不可读直接抛异常，绝不当作空目录。
"""
import fnmatch
import os
import re
import time

import naming
from sources.base import MediaFile, MediaSourceAdapter, ScanResult, now_str


def _allowed_roots():
    raw = ""
    try:
        import settings
        raw = settings.get("LOCAL_SOURCE_ROOTS") or ""
    except Exception:
        raw = ""
    raw = raw or os.environ.get("LOCAL_SOURCE_ROOTS", "")
    if not raw.strip():
        return []
    sep = r"[,;\n]+" + (r"|:" if os.name != "nt" else "")
    out = []
    for part in re.split(sep, raw):
        p = part.strip().strip('"').strip("'")
        if not p:
            continue
        try:
            out.append(os.path.realpath(p))
        except Exception:
            continue
    return out


def _within(root_real, path_real):
    try:
        return os.path.commonpath([root_real, path_real]) == root_real
    except (ValueError, OSError):
        return False


def _truthy(v):
    if isinstance(v, bool):
        return v
    return str(v or "").strip().lower() in ("1", "true", "yes", "on")


class LocalDirectorySourceAdapter(MediaSourceAdapter):
    source_type = "local"

    # ------------------------------------------------------------ 路径校验
    def normalize_root(self, source_root):
        root = str(source_root or "").strip()
        if not root:
            raise ValueError("本地来源路径不能为空")
        if "\x00" in root:
            raise ValueError("本地来源路径包含非法字符")
        if not os.path.isabs(root):
            raise ValueError("本地来源路径必须是绝对路径（容器内路径）")
        parts = [p for p in root.replace("\\", "/").split("/") if p]
        if ".." in parts:
            raise ValueError("本地来源路径不允许包含 ..")
        real = os.path.realpath(os.path.normpath(root))
        # 拒绝文件系统根目录 / 盘符根
        if os.path.dirname(real) == real or re.fullmatch(r"[A-Za-z]:[\\/]?", real):
            raise ValueError("不允许把文件系统根目录配置为本地来源")
        allowed = _allowed_roots()
        if allowed and not any(_within(a, real) for a in allowed):
            raise ValueError("本地来源路径不在允许的根目录内（LOCAL_SOURCE_ROOTS）")
        return real

    def _ext_set(self, config):
        raw = str(config.get("include_ext") or "").strip()
        if raw:
            exts = set()
            for part in re.split(r"[,;\s]+", raw):
                p = part.strip().lower()
                if not p:
                    continue
                if not p.startswith("."):
                    p = "." + p
                exts.add(p)
            if exts:
                return exts
        return {e.lower() for e in naming.VIDEO_EXT}

    @staticmethod
    def _exclude_patterns(config):
        raw = str(config.get("exclude_patterns") or "")
        pats = []
        for p in re.split(r"[,;\n]+", raw):
            p = p.strip()
            if p:
                pats.append(p.lower())
        return pats

    @staticmethod
    def _excluded(rel, name, patterns):
        if not patterns:
            return False
        low_name = name.lower()
        low_rel = rel.lower()
        for pat in patterns:
            if fnmatch.fnmatch(low_name, pat) or fnmatch.fnmatch(low_rel, pat):
                return True
        return False

    # ------------------------------------------------------------ validate/test
    def validate(self, source_config):
        """检查目录存在/可读/可写，并统计真实视频数量与失败目录。"""
        raw = str(source_config.get("source_root") or "").strip()
        base = {"ok": False, "source_type": "local", "path": raw,
                "exists": False, "readable": False, "writable": False,
                "video_count": 0, "failed_dirs": [], "errors": [], "complete": False}
        try:
            root = self.normalize_root(raw)
        except ValueError as exc:
            base["msg"] = str(exc)
            base["errors"] = [str(exc)]
            return base
        base["path"] = root
        if not os.path.exists(root):
            base["msg"] = "本地来源根目录不存在: %s" % root
            base["errors"] = [base["msg"]]
            return base
        if not os.path.isdir(root):
            base["msg"] = "本地来源路径不是目录: %s" % root
            base["errors"] = [base["msg"]]
            return base
        base["exists"] = True
        base["readable"] = os.access(root, os.R_OK | os.X_OK)
        if not base["readable"]:
            base["msg"] = "本地来源根目录不可读（权限不足）: %s" % root
            base["errors"] = [base["msg"]]
            return base
        try:
            with os.scandir(root) as it:
                next(it, None)
        except OSError as exc:
            base["msg"] = "无法读取本地来源根目录: %s" % exc
            base["errors"] = [base["msg"]]
            return base
        write_nfo = _truthy(source_config.get("write_nfo", 1))
        base["writable"] = os.access(root, os.W_OK)
        if write_nfo and not base["writable"]:
            base["msg"] = "本地来源目录不可写，无法原地生成 NFO（可将 write_nfo 关闭或改为读写挂载）"
            base["errors"] = [base["msg"]]
            return base
        # 统计真实视频数量与失败目录（最多扫 20000 个/20 秒，避免测试来源过慢）
        try:
            scan = self.scan(source_config, max_files=20000, deadline=20)
            base["video_count"] = len(scan.files)
            base["failed_dirs"] = list(scan.failed_dirs)
            base["errors"] = list(scan.errors)
            base["complete"] = bool(scan.complete)
            if not scan.complete:
                base["msg"] = "来源可访问，但测试扫描不完整: %s" % (
                    "; ".join(scan.errors[:2]) or "部分目录读取失败/达到上限")
                base["ok"] = True
            else:
                base["msg"] = "本地目录可访问，发现 %d 个视频文件" % len(scan.files)
                base["ok"] = True
        except Exception as exc:
            base["msg"] = "本地目录测试失败: %s" % exc
            base["errors"] = [base["msg"]]
            base["ok"] = False
        return base

    # ------------------------------------------------------------ scan
    def scan(self, source_config, job_id=None, on_log=None, max_files=None,
             deadline=None, cancel_check=None, **kwargs):
        started = now_str()
        t0 = time.time()
        source_id = int(source_config.get("id") or 0)
        root = self.normalize_root(source_config.get("source_root"))
        if not os.path.exists(root):
            raise RuntimeError("本地来源根目录不存在: %s" % root)
        if not os.path.isdir(root):
            raise RuntimeError("本地来源路径不是目录: %s" % root)

        if max_files is None or deadline is None:
            try:
                from core import scan_limits
                _mf, _dl = scan_limits()
            except Exception:
                _mf, _dl = 60000, 420
            max_files = _mf if max_files is None else max_files
            deadline = _dl if deadline is None else deadline
        max_files = max(1, int(max_files))
        deadline = max(1e-6, float(deadline))

        follow = _truthy(source_config.get("follow_symlinks", 0))
        exts = self._ext_set(source_config)
        excludes = self._exclude_patterns(source_config)

        res = ScanResult(started_at=started)

        def _check_cancel():
            if cancel_check is not None:
                cancel_check()
                return
            if job_id:
                try:
                    import task_manager
                    task_manager.check_cancel(job_id)
                except ImportError:
                    pass

        def _finish():
            res.scanned_count = len(res.files)
            res.elapsed_seconds = round(time.time() - t0, 2)
            res.finished_at = now_str()
            res.complete = (not res.truncated) and (not res.failed_dirs) and (not res.errors)
            if res.errors and not res.error:
                res.error = str(res.errors[0])
            res.files.sort(key=lambda f: f.relative_path)
            if on_log:
                try:
                    on_log("扫描完成: 目录 %d 个 / 文件 %d 个 / 耗时 %ss / 完整=%s"
                           % (res.scanned_dirs, len(res.files), res.elapsed_seconds, res.complete))
                except Exception:
                    pass
            return res

        try:
            with os.scandir(root) as it:
                next(it, None)
        except OSError as exc:
            raise RuntimeError("无法读取本地来源根目录: %s (%s)" % (root, exc)) from exc

        stack = [(root, "")]
        seen_dirs = set()
        try:
            st_root = os.stat(root)
            seen_dirs.add((getattr(st_root, "st_dev", 0), getattr(st_root, "st_ino", 0)))
        except OSError:
            pass
        seen_entries = 0
        while stack:
            _check_cancel()
            if time.time() - t0 > deadline:
                res.error = "扫描超时（%ss，已扫到 %d 个文件）" % (deadline, len(res.files))
                res.errors.append(res.error)
                raise RuntimeError(res.error)
            if len(res.files) >= max_files:
                res.truncated = True
                if on_log:
                    on_log("达到扫描文件上限 %d，结果不完整" % max_files)
                return _finish()
            cur_path, cur_rel = stack.pop()
            try:
                with os.scandir(cur_path) as it:
                    entries = list(it)
            except OSError as exc:
                if not cur_rel:
                    raise RuntimeError("无法读取本地来源根目录: %s (%s)" % (cur_path, exc)) from exc
                res.failed_dirs.append(cur_rel)
                res.errors.append("目录读取失败 %s: %s" % (cur_rel, exc))
                if on_log:
                    on_log("跳过读取失败的目录 %s: %s" % (cur_rel, exc))
                continue
            res.scanned_dirs += 1
            for entry in entries:
                seen_entries += 1
                if seen_entries % 200 == 0:
                    _check_cancel()
                name = entry.name
                rel = (cur_rel + "/" + name) if cur_rel else name
                try:
                    is_link = entry.is_symlink()
                    if is_link:
                        target_real = os.path.realpath(entry.path)
                        if not _within(root, target_real):
                            res.errors.append("拒绝越界符号链接: %s -> %s" % (rel, target_real))
                            if on_log:
                                on_log("拒绝越界符号链接: %s" % rel)
                            continue
                        if not follow:
                            continue
                        try:
                            st = entry.stat(follow_symlinks=True)
                        except OSError as exc:
                            res.errors.append("读取符号链接目标失败 %s: %s" % (rel, exc))
                            continue
                        if os.path.isdir(target_real):
                            key = (getattr(st, "st_dev", 0), getattr(st, "st_ino", 0))
                            if key in seen_dirs:
                                res.errors.append("检测到符号链接循环: %s" % rel)
                                continue
                            seen_dirs.add(key)
                            if self._excluded(rel, name, excludes):
                                continue
                            stack.append((target_real, rel))
                            continue
                        if not os.path.isfile(target_real):
                            continue
                        if self._excluded(rel, name, excludes):
                            continue
                        ext = os.path.splitext(name)[1].lower()
                        if ext not in exts:
                            continue
                        if len(res.files) >= max_files:
                            res.truncated = True
                            return _finish()
                        res.files.append(self._media_file(
                            source_id, rel, name, st, target_real))
                        continue

                    if entry.is_dir(follow_symlinks=False):
                        if self._excluded(rel, name, excludes):
                            continue
                        try:
                            st = entry.stat(follow_symlinks=False)
                            key = (getattr(st, "st_dev", 0), getattr(st, "st_ino", 0))
                        except OSError:
                            key = None
                        if key is not None:
                            if key in seen_dirs:
                                continue
                            seen_dirs.add(key)
                        stack.append((entry.path, rel))
                        continue
                    if not entry.is_file(follow_symlinks=False):
                        continue
                    if self._excluded(rel, name, excludes):
                        continue
                    ext = os.path.splitext(name)[1].lower()
                    if ext not in exts:
                        continue
                    try:
                        st = entry.stat(follow_symlinks=False)
                    except OSError as exc:
                        res.errors.append("读取文件信息失败 %s: %s" % (rel, exc))
                        continue
                    if len(res.files) >= max_files:
                        res.truncated = True
                        if on_log:
                            on_log("达到扫描文件上限 %d，结果不完整" % max_files)
                        return _finish()
                    res.files.append(self._media_file(source_id, rel, name, st, entry.path))
                except OSError as exc:
                    res.errors.append("扫描条目失败 %s: %s" % (rel, exc))
            if on_log and len(res.files) and len(res.files) % 2000 < 50:
                on_log("已扫描 %d 个视频文件…" % len(res.files))
            _check_cancel()
        return _finish()

    @staticmethod
    def _media_file(source_id, rel, name, st, locator):
        mtime_ns = getattr(st, "st_mtime_ns", None)
        if mtime_ns is None:
            mtime_ns = int(float(getattr(st, "st_mtime", 0) or 0) * 1e9)
        return MediaFile(
            source_id=source_id,
            relative_path=rel,
            name=name,
            extension=os.path.splitext(name)[1].lower(),
            size=int(getattr(st, "st_size", 0) or 0),
            mtime=float(getattr(st, "st_mtime", 0) or 0),
            locator=locator,
            locator_type="local_path",
            mtime_ns=int(mtime_ns),
        )

    def get_identity(self, source_config, media_file):
        fp = media_file.mtime_ns
        if fp is None:
            fp = int(float(media_file.mtime or 0) * 1e9)
        return "%s|%d|%d" % (media_file.relative_path, int(media_file.size or 0), int(fp))

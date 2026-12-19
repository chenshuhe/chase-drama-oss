# -*- coding: utf-8 -*-
"""媒体来源统一数据模型与接口。

本模块只放纯数据结构与抽象接口，不依赖 folders/app，避免循环导入。
"""
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone

CN_TZ = timezone(timedelta(hours=8))

SOURCE_TYPES = ("alist", "local")
TARGET_MODES = ("strm", "direct", "mirror")
LOCATOR_TYPES = ("alist_path", "local_path")


def now_str():
    return datetime.now(CN_TZ).strftime("%Y-%m-%d %H:%M:%S")


@dataclass
class MediaFile:
    """来源无关的媒体文件描述。

    relative_path 用于目录结构识别；locator 用于确定真实媒体位置；
    locator_type 决定写入策略（alist_path -> STRM；local_path -> 真实文件）。
    """

    source_id: int = 0
    relative_path: str = ""
    name: str = ""
    extension: str = ""
    size: int = 0
    mtime: float | None = None
    locator: str = ""
    locator_type: str = "alist_path"
    etag: str | None = None
    mtime_ns: int | None = None

    def as_pair(self):
        """兼容旧解析器的 (rel, size) 形态。"""
        return (self.relative_path, self.size)


@dataclass
class ScanResult:
    """统一扫描结果（Alist / Local 都必须返回本结构）。

    complete=True 才允许推进全量快照或认定源文件消失；任何目录读取失败、
    超时、达到上限、权限异常、越界符号链接都会令 complete=False。
    同时保留迭代/len/下标兼容旧调用方。
    """

    files: list = field(default_factory=list)
    complete: bool = False
    scanned_count: int = 0
    failed_dirs: list = field(default_factory=list)
    errors: list = field(default_factory=list)
    started_at: str = ""
    finished_at: str = ""
    truncated: bool = False
    scanned_dirs: int = 0
    elapsed_seconds: float = 0.0
    error: str = ""

    def __post_init__(self):
        if not self.scanned_count:
            self.scanned_count = len(self.files)
        if self.errors and not self.error:
            self.error = str(self.errors[0])

    @property
    def scanned_files(self):
        return len(self.files)

    def __iter__(self):
        return iter(self.files)

    def __len__(self):
        return len(self.files)

    def __bool__(self):
        return bool(self.files)

    def __getitem__(self, idx):
        return self.files[idx]

    def to_dict(self):
        return {
            "count": len(self.files),
            "complete": bool(self.complete),
            "truncated": bool(self.truncated),
            "failed_dirs": list(self.failed_dirs),
            "errors": list(self.errors),
            "scanned_dirs": self.scanned_dirs,
            "scanned_count": self.scanned_count,
            "elapsed_seconds": self.elapsed_seconds,
            "started_at": self.started_at,
            "finished_at": self.finished_at,
            "error": self.error,
        }


@dataclass
class MediaEntry:
    """解析后的通用媒体条目（电影/剧集/花絮）。"""

    identity: str
    source_id: int
    relative_path: str
    display_name: str
    media_type: str  # movie / episode / extra / unknown
    show_name: str | None = None
    year: int | None = None
    season: int | None = None
    episode: int | None = None
    locator: str = ""
    locator_type: str = ""


class MediaSourceAdapter:
    """媒体来源适配器接口，后续 WebDAV/S3 等只需实现本接口。"""

    source_type = ""

    def validate(self, source_config):
        """检查配置、访问权限与来源是否可用；返回 {ok, msg, ...}。"""
        raise NotImplementedError

    def scan(self, source_config, job_id=None, **kwargs):
        """返回统一 ScanResult（含 complete 与 errors）。"""
        raise NotImplementedError

    def get_identity(self, source_config, media_file):
        """生成来源内稳定身份，用于增量同步/快照。"""
        raise NotImplementedError

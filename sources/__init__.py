# -*- coding: utf-8 -*-
"""媒体来源统一接口与适配器导出。"""
from sources.base import (  # noqa: F401
    CN_TZ, LOCATOR_TYPES, SOURCE_TYPES, TARGET_MODES,
    MediaEntry, MediaFile, MediaSourceAdapter, ScanResult, now_str,
)
from sources.alist_adapter import AlistSourceAdapter  # noqa: F401
from sources.local_adapter import LocalDirectorySourceAdapter  # noqa: F401


def get_adapter(source_type, client_factory=None):
    st = str(source_type or "").strip().lower()
    if st == "alist":
        return AlistSourceAdapter(client_factory=client_factory)
    if st == "local":
        return LocalDirectorySourceAdapter()
    raise ValueError("不支持的媒体来源类型: %s" % source_type)

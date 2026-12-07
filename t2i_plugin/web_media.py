"""面板接口共用的「把渲染结果内联成 data URL」工具。

字体预览、出图样张、模板预览三个接口都要做同一件事：读渲染产物 → base64 →
以 data URL 回给页面。这段逻辑原本在三处各写了一份（读文件、限大小、报错文案），
改一处漏两处只是时间问题，因此收到这里统一维护。
"""

from __future__ import annotations

import base64
from pathlib import Path

from astrbot.api import logger

# 内联图上限：整张图会以 base64 常驻前端内存（编码后还要再涨 1/3）。3 倍清晰度
# 的整页 PNG 能到十几 MB，直接塞进页面既慢又容易把标签页拖死，所以超过就回
# 一句可操作的提示，而不是硬传。
MAX_INLINE_IMAGE_BYTES = 8 * 1024 * 1024


def too_large_reason(path: str | Path, label: str = "预览图") -> str:
    """超过内联上限时返回给用户看的原因，否则返回空串。

    Args:
        path: 渲染产物路径。
        label: 出现在提示里的名词（「样张」「预览图」）。
    """
    try:
        size = Path(path).stat().st_size
    except OSError as exc:
        logger.warning(f"[t2i] 读取{label}大小失败：{exc}")
        return ""
    if size <= MAX_INLINE_IMAGE_BYTES:
        return ""
    limit_mb = MAX_INLINE_IMAGE_BYTES // (1024 * 1024)
    return (
        f"{label}太大（{size / 1024 / 1024:.1f} MB，上限 {limit_mb} MB），"
        "把清晰度或整页截图调低一些再试"
    )


def read_b64(path: str | Path) -> str:
    """读文件并 base64 编码；失败记日志并返回空串，由调用方按「读取失败」处理。"""
    try:
        return base64.b64encode(Path(path).read_bytes()).decode("ascii")
    except OSError as exc:
        logger.warning(f"[t2i] 读取内联图片失败 {path}：{exc}")
        return ""

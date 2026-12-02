"""agy 身份认领标记。后续模型调用的 hook 可只加载这个模块。"""
from __future__ import annotations

import re
from pathlib import Path

from ..config import wake_dir


def conversation_id(value: object) -> str | None:
    # 对话 ID 直接用作文件名，不把不同 ID 改写成同一个路径。
    return value if isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9_-]{1,100}", value) else None


def claimed_path(thread: str) -> Path:
    return wake_dir() / f"agy-{thread}.claimed"


def claim_pending(value: object) -> bool:
    thread = conversation_id(value)
    return thread is not None and claimed_path(thread).is_file()


def mark_claimed(value: object) -> None:
    thread = conversation_id(value)
    if thread is None:
        return
    marker = claimed_path(thread)
    try:
        marker.parent.mkdir(parents=True, exist_ok=True)
        marker.touch()
    except OSError:
        pass  # 写标记失败时，下一轮的 hook 还能启动 relay。

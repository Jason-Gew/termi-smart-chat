"""终端宽字符裁剪及通用格式化兼容重导出。"""

from rich.cells import cell_len

from termi_smart_chat.model import constant
from termi_smart_chat.ui.formatting import (
    badge,
    clean_text,
    format_date,
    format_local,
    format_size,
    format_time,
    relative_ago,
    system_text,
    truncate_text,
)


def clip_text(text: str, width: int) -> str:
    """压成一行，按终端显示列宽截断并在末尾加省略号。"""
    text = " ".join(clean_text(text).split())
    if width <= 0 or not text:
        return ""
    if cell_len(text) <= width:
        return text
    if width == 1:
        return constant.SYMBOL_ELLIPSIS
    kept = ""
    for char in text:
        if cell_len(kept + char) > width - 1:
            break
        kept += char
    return kept + constant.SYMBOL_ELLIPSIS


__all__ = [
    "badge",
    "clean_text",
    "clip_text",
    "format_date",
    "format_local",
    "format_size",
    "format_time",
    "relative_ago",
    "system_text",
    "truncate_text",
]

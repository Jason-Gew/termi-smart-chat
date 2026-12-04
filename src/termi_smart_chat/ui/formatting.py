"""框架无关的文本、时间、文件大小与系统消息格式化工具。"""

from __future__ import annotations

import json
import re
from datetime import datetime

from termi_smart_chat.i18n import t
from termi_smart_chat.model import constant
from termi_smart_chat.util.time import to_local, utc_now

_CONTROL = re.compile(r"[\x00-\x08\x0b-\x1f\x7f-\x9f]")


def clean_text(text: str) -> str:
    """过滤 C0/C1 控制字符，保留换行和制表符。"""
    return _CONTROL.sub("", text)


def badge(count: int) -> str:
    return f"({min(count, 99)}{'+' if count > 99 else ''})" if count else ""


def format_size(size: int) -> str:
    value = float(size)
    last_unit = constant.SIZE_UNITS[-1]
    for unit in constant.SIZE_UNITS:
        if value < 1024 or unit == last_unit:
            return f"{value:.0f} {unit}" if unit == constant.SIZE_UNITS[0] else f"{value:.1f} {unit}"
        value /= 1024
    return f"{size} {constant.SIZE_UNITS[0]}"


def format_time(value: datetime) -> str:
    return to_local(value).strftime(constant.TIME_FORMAT)


def format_date(value: datetime) -> str:
    return to_local(value).strftime(constant.DATE_FORMAT)


def format_local(value: datetime) -> str:
    return to_local(value).strftime(constant.DATETIME_FORMAT)


def truncate_text(text: str, max_chars: int) -> str:
    """压成单行并按字符数截断（不依赖终端宽字符库，适合 GUI/通用展示）。"""
    normalized = " ".join(clean_text(text).split())
    if max_chars <= 0 or not normalized:
        return ""
    if len(normalized) <= max_chars:
        return normalized
    if max_chars == 1:
        return constant.SYMBOL_ELLIPSIS
    return normalized[: max_chars - 1] + constant.SYMBOL_ELLIPSIS


def relative_ago(value: datetime) -> str:
    seconds = max(0, int((utc_now() - value).total_seconds()))
    if seconds < 3600:
        return t("presence.minutes_ago", n=seconds // 60)
    if seconds < 86400:
        return t("presence.hours_ago", n=seconds // 3600)
    return t("presence.days_ago", n=seconds // 86400)


def system_text(content: str) -> str:
    try:
        data = json.loads(content)
        return t(data["key"], **data.get("params", {}))
    except (ValueError, KeyError, TypeError):
        return clean_text(content)

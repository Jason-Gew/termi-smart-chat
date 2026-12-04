"""AI 私聊与群聊斜杠命令解析（UI 框架无关）。"""

from __future__ import annotations

import re
from dataclasses import dataclass

from termi_smart_chat.ai.bot_service import group_compact_target, group_reset_target

_AI_COMPACT_RE = re.compile(r"^/compact(?:\s+(.+))?$", re.IGNORECASE | re.DOTALL)


@dataclass(frozen=True)
class CompactCommand:
    instruction: str | None = None


def parse_ai_command(text: str) -> CompactCommand | None:
    """解析 AI 私聊中的本地斜杠命令（如 /compact [聚焦保留说明]）。"""
    stripped = text.strip()
    match = _AI_COMPACT_RE.fullmatch(stripped)
    if not match:
        return None
    instruction = match.group(1).strip() if match.group(1) else None
    return CompactCommand(instruction=instruction or None)


__all__ = [
    "CompactCommand",
    "group_compact_target",
    "group_reset_target",
    "parse_ai_command",
]

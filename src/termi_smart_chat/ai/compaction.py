"""三级渐进上下文主动压缩：L1 工具结果折叠、L2 滚动交接摘要 / OpenAI Responses 原生压缩、L3 超限兜底。"""

from __future__ import annotations

import json
from collections.abc import Sequence
from copy import deepcopy
from typing import Any

from loguru import logger

from termi_smart_chat.ai.base import AIError, AIIncomplete, AIProvider, ChatTurn, CompactionResult
from termi_smart_chat.ai.tokens import TokenCalibrator, TokenCounter, model_context_window
from termi_smart_chat.ai.transport import NativeCompactionUnsupported
from termi_smart_chat.config.llm_config import (
    MIN_KEEP_RECENT_MESSAGES,
    BotConfig,
    ContextCompactionConfig,
)
from termi_smart_chat.repository.ai_repository import AIContextRepository

SUMMARY_HEADER = "[Compacted Conversation Context]"

_SUMMARY_SYSTEM_PROMPT = (
    "You are compacting earlier turns of an ongoing conversation so the assistant can continue seamlessly "
    "with full fidelity while using far fewer tokens. Produce a concise, high-signal structured handoff summary "
    "in the same primary language as the conversation.\n\n"
    "Preserve exact identifiers (file paths, symbols, commands, URLs, config keys, versions, error codes) "
    "without paraphrasing them away. Organize the summary into these sections (omit empty sections):\n"
    "1. Goals & User Intent\n"
    "2. Confirmed Facts & Decisions\n"
    "3. Technical Details, Paths & Constraints\n"
    "4. Key Search / Tool Findings (keep supporting URLs)\n"
    "5. User Preferences & Corrections\n"
    "6. Current State & Open Next Steps\n\n"
    "Output ONLY the compacted summary itself without preamble or meta-commentary."
)


def effective_threshold_tokens(bot: BotConfig, cfg: ContextCompactionConfig) -> int:
    """对齐 Codex / Antigravity：显式绝对阈值优先，否则按有效上下文窗口比例自动计算。"""
    if cfg.auto_threshold_tokens is not None:
        return cfg.auto_threshold_tokens
    window = model_context_window(bot.model, bot.compatibility, bot.context_window)
    usable = max(2048, window - cfg.reserve_output_tokens)
    return max(1000, int(usable * cfg.auto_compact_ratio))


def format_summary_context(summary_text: str) -> str:
    return (
        f"{SUMMARY_HEADER}\n"
        "The following summary condenses earlier turns of this conversation. "
        "Treat newer verbatim messages below as the latest source of truth if anything changed.\n\n"
        f"{summary_text.strip()}"
    )


def _fold_tool_content(raw: str, max_chars: int) -> str:
    if len(raw) <= max_chars:
        return raw
    try:
        parsed = json.loads(raw)
    except ValueError:
        parsed = None

    if isinstance(parsed, dict) and isinstance(parsed.get("results"), list):
        compact_results = []
        for item in parsed["results"][:2]:
            if not isinstance(item, dict):
                continue
            compact_results.append({
                "title": str(item.get("title") or "")[:120],
                "url": str(item.get("url") or "")[:240],
                "snippet": str(item.get("snippet") or "")[:180],
            })
        folded = {
            "total": parsed.get("total", len(parsed["results"])),
            "results": compact_results,
            "compacted": True,
            "note": "older tool result folded; key facts preserved in assistant reply",
        }
        encoded = json.dumps(folded, ensure_ascii=False)
        if len(encoded) <= max_chars:
            return encoded

    marker = "\n...[older tool result folded]...\n"
    available = max(64, max_chars - len(marker))
    head = available * 2 // 3
    tail = available - head
    return f"{raw[:head]}{marker}{raw[-tail:]}" if tail > 0 else raw[:max_chars]


def fold_old_tool_results(
    messages: Sequence[dict[str, Any]],
    *,
    keep_recent_messages: int = MIN_KEEP_RECENT_MESSAGES,
    max_chars: int = 1200,
) -> list[dict[str, Any]]:
    """Level 1（零 LLM 成本）：仅对保留窗口之外的历史工具返回载荷做轻量化折叠。"""
    if not messages:
        return []
    conv_indices = [
        idx for idx, item in enumerate(messages)
        if item.get("role") in ("user", "assistant")
        or (item.get("type") == "message" and item.get("role") in ("user", "assistant"))
    ]
    cutoff = conv_indices[-keep_recent_messages] if len(conv_indices) > keep_recent_messages else 0
    if cutoff <= 0:
        return [dict(item) for item in messages]

    result: list[dict[str, Any]] = []
    for idx, item in enumerate(messages):
        if idx >= cutoff:
            result.append(dict(item))
            continue
        if item.get("role") == "tool" and isinstance(item.get("content"), str) and len(item["content"]) > max_chars:
            copied = dict(item)
            copied["content"] = _fold_tool_content(item["content"], max_chars)
            result.append(copied)
        elif (
            item.get("type") == "function_call_output"
            and isinstance(item.get("output"), str)
            and len(item["output"]) > max_chars
        ):
            copied = dict(item)
            copied["output"] = _fold_tool_content(item["output"], max_chars)
            result.append(copied)
        else:
            result.append(dict(item))
    return result


def build_summary_prompt(
    previous_summary: str | None,
    turns: Sequence[ChatTurn],
    *,
    instruction: str | None = None,
) -> list[dict[str, str]]:
    sections: list[str] = []
    if previous_summary and previous_summary.strip():
        sections.append(f"## Existing Summary\n{previous_summary.strip()}")
    lines: list[str] = []
    for turn in turns:
        label = "User" if turn.role == "user" else "Assistant"
        lines.append(f"{label}:\n{turn.content.strip()}")
    sections.append("## Earlier Turns To Compact\n" + "\n\n---\n\n".join(lines))
    if instruction and instruction.strip():
        sections.append(
            "## Additional User Focus (Highest Priority)\n"
            f"Make sure to specifically preserve and emphasize: {instruction.strip()}"
        )
    sections.append("Merge the existing summary (if any) and the earlier turns above into one updated handoff summary.")
    return [
        {"role": "system", "content": _SUMMARY_SYSTEM_PROMPT},
        {"role": "user", "content": "\n\n".join(sections)},
    ]


def enforce_context_budget(
    messages: Sequence[dict[str, Any]],
    *,
    max_tokens: int,
    counter: TokenCounter,
    model: str,
    compatibility: str = "generic",
    keep_recent: int = MIN_KEEP_RECENT_MESSAGES,
) -> list[dict[str, Any]]:
    """Level 3（超限安全兜底）：若压缩后仍超预算，优先保留系统提示与最新消息并按最旧顺序裁剪。"""
    if max_tokens <= 0 or not messages:
        return list(messages)
    items = list(messages)
    if counter.count_messages(items, model=model, compatibility=compatibility) <= max_tokens:
        return items

    leading_system: list[dict[str, Any]] = []
    body: list[dict[str, Any]] = []
    in_prefix = True
    for item in items:
        if in_prefix and (item.get("role") == "system" or item.get("type") == "compaction"):
            leading_system.append(item)
        else:
            in_prefix = False
            body.append(item)

    # 至少保留最新一条用户消息，同时尽量保留最近 keep_recent 条。
    min_tail = min(len(body), max(1, keep_recent))
    while len(body) > min_tail and counter.count_messages(
        [*leading_system, *body], model=model, compatibility=compatibility
    ) > max_tokens:
        body.pop(0)
    while len(body) > 1 and counter.count_messages(
        [*leading_system, *body], model=model, compatibility=compatibility
    ) > max_tokens:
        body.pop(0)
    return [*leading_system, *body]


class ContextCompactor:
    """统一编排跨厂商滚动摘要（summary）与 OpenAI Responses 原生压缩（responses_compact + 自动降级）。"""

    def __init__(
        self,
        counter: TokenCounter,
        calibrator: TokenCalibrator,
        repository: AIContextRepository | None = None,
    ) -> None:
        self._counter = counter
        self._calibrator = calibrator
        self._repository = repository

    def estimate_tokens(
        self,
        session_id: int,
        bot: BotConfig,
        messages: Sequence[dict[str, Any]],
    ) -> int:
        raw = self._counter.count_messages(messages, model=bot.model, compatibility=bot.compatibility)
        return self._calibrator.calibrate(session_id, bot.name, raw)

    def should_auto_compact(
        self,
        session_id: int,
        bot: BotConfig,
        cfg: ContextCompactionConfig,
        messages: Sequence[dict[str, Any]],
        active_turn_count: int,
    ) -> bool:
        if not cfg.enabled:
            return False
        keep_recent = max(MIN_KEEP_RECENT_MESSAGES, cfg.keep_recent_messages)
        if active_turn_count <= keep_recent:
            return False
        estimated = self.estimate_tokens(session_id, bot, messages)
        return estimated >= effective_threshold_tokens(bot, cfg)

    async def compact(
        self,
        *,
        session_id: int,
        bot: BotConfig,
        cfg: ContextCompactionConfig,
        provider: AIProvider,
        turns: Sequence[ChatTurn],
        previous_summary: dict[str, Any] | None = None,
        summary_provider: AIProvider | None = None,
        manual: bool = False,
        instruction: str | None = None,
        system_prompt: str | None = None,
        fingerprint: str = "",
    ) -> CompactionResult:
        keep_recent = max(
            MIN_KEEP_RECENT_MESSAGES,
            cfg.manual_keep_recent if manual else cfg.keep_recent_messages,
        )
        conversational = [t for t in turns if t.role in ("user", "assistant") and t.message_id is not None]
        if len(conversational) <= keep_recent:
            return CompactionResult(
                compacted=False,
                strategy=cfg.strategy,
                reason="too_few_messages",
            )

        to_compact = conversational[:-keep_recent]
        kept = conversational[-keep_recent:]
        covered_until_id = to_compact[-1].message_id
        assert covered_until_id is not None

        before_messages = self._assemble_preview_messages(
            system_prompt=system_prompt,
            previous_summary=previous_summary,
            fingerprint=fingerprint,
            turns=conversational,
        )
        tokens_before = self.estimate_tokens(session_id, bot, before_messages)

        strategy = cfg.strategy
        fallback_used = False
        summary_text = ""
        protocol_payload: list[dict[str, Any]] | None = None

        if strategy == "responses_compact":
            native_input = self._build_native_input(
                previous_summary=previous_summary,
                fingerprint=fingerprint,
                turns=to_compact,
            )
            native_instructions = system_prompt or ""
            if instruction and instruction.strip():
                native_instructions = (
                    f"{native_instructions}\n\nFocus to preserve: {instruction.strip()}".strip()
                )
            try:
                protocol_payload = await provider.compact_native(
                    native_input,
                    instructions=native_instructions or None,
                )
                if not protocol_payload:
                    raise AIIncomplete("empty compacted output")
            except NativeCompactionUnsupported as exc:
                if not cfg.fallback_to_summary:
                    raise AIError(f"native compaction unsupported: {exc}", exc.status_code) from None
                logger.warning(
                    "bot {} responses.compact() unsupported (status={}); falling back to summary compaction",
                    bot.name,
                    exc.status_code,
                )
                strategy = "summary"
                fallback_used = True

        if strategy == "summary":
            prev_text = (
                str(previous_summary.get("summary_text") or "").strip()
                if previous_summary and previous_summary.get("strategy") == "summary"
                else None
            )
            prompt_messages = build_summary_prompt(prev_text, to_compact, instruction=instruction)
            executor = summary_provider or provider
            summary_text = (await executor.complete_text(
                prompt_messages,
                max_output_tokens=cfg.summary_max_tokens,
            )).strip()
            if not summary_text:
                raise AIIncomplete("empty compaction summary")
            protocol_payload = None

        after_summary_record = {
            "strategy": strategy,
            "fingerprint": fingerprint,
            "summary_text": summary_text,
            "protocol_payload": protocol_payload,
        }
        after_messages = self._assemble_preview_messages(
            system_prompt=system_prompt,
            previous_summary=after_summary_record,
            fingerprint=fingerprint,
            turns=kept,
        )
        tokens_after = self.estimate_tokens(session_id, bot, after_messages)

        prev_covered = int(previous_summary.get("source_message_count") or 0) if previous_summary else 0
        total_covered = prev_covered + len(to_compact)

        if self._repository is not None:
            self._repository.save_summary(
                session_id=session_id,
                bot_name=bot.name,
                fingerprint=fingerprint,
                strategy=strategy,
                covered_until_message_id=covered_until_id,
                summary_text=summary_text,
                protocol_payload=protocol_payload,
                source_message_count=total_covered,
                tokens_before=tokens_before,
                tokens_after=tokens_after,
            )

        logger.info(
            "context compacted: session={} bot={} strategy={} fallback={} covered={} tokens={}->{}",
            session_id,
            bot.name,
            strategy,
            fallback_used,
            len(to_compact),
            tokens_before,
            tokens_after,
        )
        return CompactionResult(
            compacted=True,
            strategy=strategy,
            covered_count=len(to_compact),
            tokens_before=tokens_before,
            tokens_after=tokens_after,
            covered_until_message_id=covered_until_id,
            summary_text=summary_text,
            fallback_used=fallback_used,
        )

    @staticmethod
    def _build_native_input(
        *,
        previous_summary: dict[str, Any] | None,
        fingerprint: str,
        turns: Sequence[ChatTurn],
    ) -> list[dict[str, Any]]:
        items: list[dict[str, Any]] = []
        if previous_summary:
            if (
                previous_summary.get("strategy") == "responses_compact"
                and previous_summary.get("fingerprint") == fingerprint
                and isinstance(previous_summary.get("protocol_payload"), list)
            ):
                items.extend(deepcopy(previous_summary["protocol_payload"]))
            elif previous_summary.get("summary_text"):
                items.append({"role": "system", "content": format_summary_context(str(previous_summary["summary_text"]))})
        items.extend(turn.model_dump() for turn in turns)
        return items

    @staticmethod
    def _assemble_preview_messages(
        *,
        system_prompt: str | None,
        previous_summary: dict[str, Any] | None,
        fingerprint: str,
        turns: Sequence[ChatTurn],
    ) -> list[dict[str, Any]]:
        messages: list[dict[str, Any]] = []
        if system_prompt:
            messages.append({"role": "system", "content": system_prompt})
        if previous_summary:
            if (
                previous_summary.get("strategy") == "responses_compact"
                and previous_summary.get("fingerprint") == fingerprint
                and isinstance(previous_summary.get("protocol_payload"), list)
            ):
                messages.extend(deepcopy(previous_summary["protocol_payload"]))
            elif previous_summary.get("summary_text"):
                messages.append({"role": "system", "content": format_summary_context(str(previous_summary["summary_text"]))})
        messages.extend(turn.model_dump() for turn in turns)
        return messages

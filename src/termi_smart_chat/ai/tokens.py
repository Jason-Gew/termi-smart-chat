"""基于 tiktoken 的 Token 计量器、模型上下文窗口映射与 API usage 动态校准。"""

from __future__ import annotations

import base64
import hashlib
import json
import threading
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import tiktoken
from loguru import logger

from termi_smart_chat.ai.tools import ToolDefinition

DEFAULT_CONTEXT_WINDOW = 128_000
_MIN_CALIBRATION_RATIO = 0.5
_MAX_CALIBRATION_RATIO = 2.0
_PER_MESSAGE_OVERHEAD = 4
_REPLY_PRIMER_TOKENS = 3

# 保守模型上下文窗口映射（与 reasoning.py 兼容列表对齐；未知模型统一回退至 128k）
_MODEL_CONTEXT_WINDOWS: tuple[tuple[str, int], ...] = (
    ("gpt-6", 200_000),
    ("gpt-5", 200_000),
    ("gpt-4.1", 1_000_000),
    ("gpt-4o", 128_000),
    ("deepseek-", 128_000),
    ("glm-5", 128_000),
    ("glm-4", 128_000),
    ("qwen4", 128_000),
    ("qwen3", 128_000),
    ("qwen-", 128_000),
)


@dataclass(frozen=True)
class _EncodingSpec:
    name: str
    url: str
    expected_hash: str
    pat_str: str
    special_tokens: dict[str, int]


_O200K_PAT = "|".join([
    r"""[^\r\n\p{L}\p{N}]?[\p{Lu}\p{Lt}\p{Lm}\p{Lo}\p{M}]*[\p{Ll}\p{Lm}\p{Lo}\p{M}]+(?i:'s|'t|'re|'ve|'m|'ll|'d)?""",
    r"""[^\r\n\p{L}\p{N}]?[\p{Lu}\p{Lt}\p{Lm}\p{Lo}\p{M}]+[\p{Ll}\p{Lm}\p{Lo}\p{M}]*(?i:'s|'t|'re|'ve|'m|'ll|'d)?""",
    r"""\p{N}{1,3}""",
    r""" ?[^\s\p{L}\p{N}]+[\r\n/]*""",
    r"""\s*[\r\n]+""",
    r"""\s+(?!\S)""",
    r"""\s+""",
])
_CL100K_PAT = (
    r"""'(?i:[sdmt]|ll|ve|re)|[^\r\n\p{L}\p{N}]?+\p{L}++|\p{N}{1,3}+|"""
    r""" ?[^\s\p{L}\p{N}]++[\r\n]*+|\s++$|\s*[\r\n]|\s+(?!\S)|\s"""
)

_ENCODING_SPECS: dict[str, _EncodingSpec] = {
    "o200k_base": _EncodingSpec(
        name="o200k_base",
        url="https://openaipublic.blob.core.windows.net/encodings/o200k_base.tiktoken",
        expected_hash="446a9538cb6c348e3516120d7c08b09f57c36495e2acfffe59a5bf8b0cfb1a2d",
        pat_str=_O200K_PAT,
        special_tokens={"<|endoftext|>": 199999, "<|endofprompt|>": 200018},
    ),
    "cl100k_base": _EncodingSpec(
        name="cl100k_base",
        url="https://openaipublic.blob.core.windows.net/encodings/cl100k_base.tiktoken",
        expected_hash="223921b76ee99bde995b7ff738513eef100fb51d18c93597a113bcffe865b2a7",
        pat_str=_CL100K_PAT,
        special_tokens={
            "<|endoftext|>": 100257,
            "<|fim_prefix|>": 100258,
            "<|fim_middle|>": 100259,
            "<|fim_suffix|>": 100260,
            "<|endofprompt|>": 100276,
        },
    ),
}


def model_context_window(model: str, compatibility: str = "generic", explicit_window: int | None = None) -> int:
    if explicit_window is not None and explicit_window > 0:
        return explicit_window
    normalized = model.strip().lower()
    if compatibility == "glm":
        normalized = normalized.removeprefix("z-ai/")
    for prefix, window in _MODEL_CONTEXT_WINDOWS:
        if normalized.startswith(prefix):
            return window
    return DEFAULT_CONTEXT_WINDOW


def encoding_name_for_model(model: str, compatibility: str = "generic") -> str:
    normalized = model.strip().lower()
    if compatibility == "openai" and (
        normalized.startswith("gpt-3.5")
        or (normalized.startswith("gpt-4") and not normalized.startswith(("gpt-4o", "gpt-4.1")))
    ):
        return "cl100k_base"
    return "o200k_base"


def heuristic_tokens(text: str) -> int:
    """离线回退估算：CJK/非 ASCII 按 ~1.5 字符/token，ASCII 按 ~4 字符/token。"""
    if not text:
        return 0
    non_ascii = sum(1 for ch in text if ord(ch) > 127)
    ascii_chars = len(text) - non_ascii
    return max(1, int((non_ascii / 1.5) + (ascii_chars / 4.0) + 0.99))


def _parse_tiktoken_bpe_bytes(contents: bytes) -> dict[bytes, int]:
    ranks: dict[bytes, int] = {}
    for line in contents.splitlines():
        if not line:
            continue
        token, rank = line.split()
        ranks[base64.b64decode(token)] = int(rank)
    return ranks


def _load_encoding_from_dir(spec: _EncodingSpec, cache_dir: Path) -> tiktoken.Encoding | None:
    cache_key = hashlib.sha1(spec.url.encode("utf-8")).hexdigest()
    for candidate in (cache_dir / cache_key, cache_dir / f"{spec.name}.tiktoken"):
        if not candidate.is_file():
            continue
        raw = candidate.read_bytes()
        if hashlib.sha256(raw).hexdigest() != spec.expected_hash:
            continue
        return tiktoken.Encoding(
            name=spec.name,
            pat_str=spec.pat_str,
            mergeable_ranks=_parse_tiktoken_bpe_bytes(raw),
            special_tokens=spec.special_tokens,
        )
    return None


class TokenCounter:
    """线程安全的 Token 计数器；优先使用 tiktoken，离线且无词表缓存时优雅降级启发式估算。"""

    def __init__(self, cache_dir: Path | None = None, *, allow_download: bool = True) -> None:
        self._cache_dir = cache_dir
        self._allow_download = allow_download
        self._lock = threading.Lock()
        self._encodings: dict[str, tiktoken.Encoding | None] = {}
        self._warned: set[str] = set()

    def _get_encoding(self, name: str) -> tiktoken.Encoding | None:
        with self._lock:
            if name in self._encodings:
                return self._encodings[name]
        encoding = self._load_encoding(name)
        with self._lock:
            self._encodings[name] = encoding
        return encoding

    def _load_encoding(self, name: str) -> tiktoken.Encoding | None:
        spec = _ENCODING_SPECS.get(name)
        if spec is not None and self._cache_dir is not None:
            try:
                loaded = _load_encoding_from_dir(spec, self._cache_dir)
                if loaded is not None:
                    return loaded
            except Exception as exc:  # noqa: BLE001 - corrupt local cache falls through safely
                logger.warning("failed reading local tiktoken cache {}: {}", name, type(exc).__name__)
        if not self._allow_download:
            return None
        try:
            return tiktoken.get_encoding(name)
        except Exception as exc:  # noqa: BLE001 - offline/firewall fallback
            with self._lock:
                first_warn = name not in self._warned
                self._warned.add(name)
            if first_warn:
                logger.warning(
                    "tiktoken encoding {} unavailable offline ({}); falling back to heuristic token estimation",
                    name,
                    type(exc).__name__,
                )
            return None

    def using_tiktoken(self, model: str, compatibility: str = "generic") -> bool:
        return self._get_encoding(encoding_name_for_model(model, compatibility)) is not None

    def count_text(self, text: str, *, model: str, compatibility: str = "generic") -> int:
        if not text:
            return 0
        enc = self._get_encoding(encoding_name_for_model(model, compatibility))
        if enc is None:
            return heuristic_tokens(text)
        return len(enc.encode(text, disallowed_special=()))

    def _count_value(self, value: object, *, model: str, compatibility: str) -> int:
        if value is None:
            return 0
        if isinstance(value, str):
            return self.count_text(value, model=model, compatibility=compatibility)
        return self.count_text(json.dumps(value, ensure_ascii=False, separators=(",", ":")),
                               model=model, compatibility=compatibility)

    def count_message(self, message: Mapping[str, Any], *, model: str, compatibility: str = "generic") -> int:
        total = _PER_MESSAGE_OVERHEAD
        msg_type = message.get("type")
        if msg_type == "compaction":
            # OpenAI Responses 原生 compaction item 内部密文不可按明文字符直算，按合理常数估算。
            return total + 512
        for key in ("role", "name", "content", "refusal", "output", "arguments", "reasoning_content"):
            if key in message and message[key] is not None:
                total += self._count_value(message[key], model=model, compatibility=compatibility)
        if "tool_calls" in message and message["tool_calls"]:
            total += self._count_value(message["tool_calls"], model=model, compatibility=compatibility)
        return total

    def count_messages(
        self,
        messages: Sequence[Mapping[str, Any]],
        *,
        model: str,
        compatibility: str = "generic",
        tools: Sequence[ToolDefinition] = (),
    ) -> int:
        total = _REPLY_PRIMER_TOKENS
        for message in messages:
            total += self.count_message(message, model=model, compatibility=compatibility)
        if tools:
            payload = [tool.model_dump() for tool in tools]
            total += self._count_value(payload, model=model, compatibility=compatibility)
        return total


class TokenCalibrator:
    """用最近一次 API 返回的真实 usage.input_tokens 动态校准非 OpenAI 模型的估算偏差。"""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._ratios: dict[tuple[int, str], float] = {}

    def record(self, session_id: int, bot_name: str, *, estimated_tokens: int, actual_input_tokens: int) -> None:
        if estimated_tokens <= 0 or actual_input_tokens <= 0:
            return
        sample = max(_MIN_CALIBRATION_RATIO, min(_MAX_CALIBRATION_RATIO, actual_input_tokens / estimated_tokens))
        key = (session_id, bot_name)
        with self._lock:
            prev = self._ratios.get(key)
            self._ratios[key] = sample if prev is None else (prev * 0.4 + sample * 0.6)

    def ratio(self, session_id: int, bot_name: str) -> float:
        with self._lock:
            return self._ratios.get((session_id, bot_name), 1.0)

    def calibrate(self, session_id: int, bot_name: str, estimated_tokens: int) -> int:
        if estimated_tokens <= 0:
            return 0
        return max(1, int(round(estimated_tokens * self.ratio(session_id, bot_name))))

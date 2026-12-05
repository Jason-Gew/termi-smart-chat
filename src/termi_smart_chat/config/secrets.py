"""KeyStore 引用协议与配置敏感凭据解析、暂存及迁移工具。"""

from __future__ import annotations

import hashlib
import re
from collections.abc import Iterable, Mapping
from copy import deepcopy
from typing import TYPE_CHECKING, Any

from pydantic import SecretStr

from termi_smart_chat.config.bootstrap import REQUIRED_INPUT

if TYPE_CHECKING:
    from termi_smart_chat.config.app_config import AppConfig
    from termi_smart_chat.service.base import KeyStore

KEYSTORE_PREFIX = "keystore:"
TAVILY_SECRET_SLOT = "web_search.tavily.api_key"
TURN_SECRET_SLOT = "file_transfer.turn.password"
_SAFE_SLUG_RE = re.compile(r"[^a-zA-Z0-9._-]+")


def is_keystore_ref(value: str | None) -> bool:
    return parse_keystore_ref(value) is not None


def parse_keystore_ref(value: str | None) -> str | None:
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text.startswith(KEYSTORE_PREFIX):
        return None
    slot = text[len(KEYSTORE_PREFIX):].strip()
    return slot or None


def make_keystore_ref(slot: str) -> str:
    cleaned = slot.strip()
    if not cleaned:
        raise ValueError("keystore secret slot must not be empty")
    return f"{KEYSTORE_PREFIX}{cleaned}"


def _is_plaintext_secret(value: object) -> bool:
    if not isinstance(value, str):
        return False
    stripped = value.strip()
    return bool(stripped) and REQUIRED_INPUT not in stripped and not is_keystore_ref(stripped)


def _slug(name: str, fallback: str) -> str:
    raw = name.strip()
    cleaned = _SAFE_SLUG_RE.sub("_", raw).strip("._-").lower()
    if not cleaned:
        digest = hashlib.sha256(raw.encode("utf-8")).hexdigest()[:8] if raw else "default"
        return f"{fallback}_{digest}"
    if cleaned != raw.lower() and any(ord(ch) > 127 for ch in raw):
        digest = hashlib.sha256(raw.encode("utf-8")).hexdigest()[:6]
        return f"{cleaned}_{digest}"
    return cleaned


def _allocate_slot(
    prefix: str,
    name: str,
    suffix: str,
    *,
    used: set[str],
    existing_ref: str | None = None,
) -> str:
    reused = parse_keystore_ref(existing_ref)
    if reused and reused not in used:
        used.add(reused)
        return reused
    base = f"{prefix}.{_slug(name, prefix)}.{suffix}"
    candidate = base
    seq = 2
    while candidate in used:
        candidate = f"{prefix}.{_slug(name, prefix)}_{seq}.{suffix}"
        seq += 1
    used.add(candidate)
    return candidate


def _collect_raw_slots(raw_config: Mapping[str, Any] | None) -> set[str]:
    if not isinstance(raw_config, Mapping):
        return set()
    slots: set[str] = set()
    for broker in raw_config.get("brokers") or ():
        if isinstance(broker, Mapping):
            for field_name in ("password", "client_key_password"):
                slot = parse_keystore_ref(broker.get(field_name))
                if slot:
                    slots.add(slot)
    ai_section = raw_config.get("ai")
    if isinstance(ai_section, Mapping):
        for bot in ai_section.get("bots") or ():
            if isinstance(bot, Mapping):
                slot = parse_keystore_ref(bot.get("api_key"))
                if slot:
                    slots.add(slot)
    ws = raw_config.get("web_search")
    if isinstance(ws, Mapping):
        tavily = ws.get("tavily")
        if isinstance(tavily, Mapping):
            for key_name in ("api_key", "apikey"):
                slot = parse_keystore_ref(tavily.get(key_name))
                if slot:
                    slots.add(slot)
    ft = raw_config.get("file_transfer")
    if isinstance(ft, Mapping):
        turn = ft.get("turn")
        if isinstance(turn, Mapping):
            slot = parse_keystore_ref(turn.get("password"))
            if slot:
                slots.add(slot)
    return slots


def _existing_item_refs(raw_config: Mapping[str, Any] | None) -> tuple[dict[str, str], dict[str, str], str | None, str | None]:
    broker_refs: dict[str, str] = {}
    bot_refs: dict[str, str] = {}
    tavily_ref: str | None = None
    turn_ref: str | None = None
    if not isinstance(raw_config, Mapping):
        return broker_refs, bot_refs, tavily_ref, turn_ref
    for broker in raw_config.get("brokers") or ():
        if isinstance(broker, Mapping):
            name = str(broker.get("name") or "").strip()
            pwd = broker.get("password")
            if name and is_keystore_ref(pwd):
                broker_refs[name] = str(pwd).strip()
    ai_section = raw_config.get("ai")
    if isinstance(ai_section, Mapping):
        for bot in ai_section.get("bots") or ():
            if isinstance(bot, Mapping):
                name = str(bot.get("name") or "").strip()
                key = bot.get("api_key")
                if name and is_keystore_ref(key):
                    bot_refs[name] = str(key).strip()
    ws = raw_config.get("web_search")
    if isinstance(ws, Mapping):
        tavily = ws.get("tavily")
        if isinstance(tavily, Mapping):
            for key_name in ("api_key", "apikey"):
                val = tavily.get(key_name)
                if is_keystore_ref(val):
                    tavily_ref = str(val).strip()
                    break
    ft = raw_config.get("file_transfer")
    if isinstance(ft, Mapping):
        turn = ft.get("turn")
        if isinstance(turn, Mapping):
            val = turn.get("password")
            if is_keystore_ref(val):
                turn_ref = str(val).strip()
    return broker_refs, bot_refs, tavily_ref, turn_ref


class PendingSecretStash:
    """首次向导或登录前暂存待写入 KeyStore 的凭据，仅驻留内存。"""

    def __init__(self, initial: Mapping[str, str] | None = None) -> None:
        self._items: dict[str, str] = {}
        if initial:
            self.stage(initial)

    def stage(self, updates: Mapping[str, str]) -> None:
        for slot, secret in updates.items():
            cleaned = slot.strip()
            if cleaned and secret:
                self._items[cleaned] = secret

    def is_empty(self) -> bool:
        return not self._items

    def snapshot(self) -> dict[str, str]:
        return dict(self._items)

    def flush_to(self, keystore: KeyStore) -> int:
        if not self._items:
            return 0
        count = len(self._items)
        keystore.update_secrets(self._items)
        self._items.clear()
        return count

    def clear(self) -> None:
        self._items.clear()


def count_plaintext_secrets(raw_config: Mapping[str, Any] | None) -> int:
    if not isinstance(raw_config, Mapping):
        return 0
    count = 0
    for broker in raw_config.get("brokers") or ():
        if isinstance(broker, Mapping):
            for field_name in ("password", "client_key_password"):
                if _is_plaintext_secret(broker.get(field_name)):
                    count += 1
    ai_section = raw_config.get("ai")
    if isinstance(ai_section, Mapping):
        for bot in ai_section.get("bots") or ():
            if isinstance(bot, Mapping) and _is_plaintext_secret(bot.get("api_key")):
                count += 1
    ws = raw_config.get("web_search")
    if isinstance(ws, Mapping):
        tavily = ws.get("tavily")
        if isinstance(tavily, Mapping):
            raw_key = tavily.get("api_key") if "api_key" in tavily else tavily.get("apikey")
            if _is_plaintext_secret(raw_key):
                count += 1
    ft = raw_config.get("file_transfer")
    if isinstance(ft, Mapping):
        turn = ft.get("turn")
        if isinstance(turn, Mapping) and _is_plaintext_secret(turn.get("password")):
            count += 1
    return count


def extract_secrets_for_keystore(
    raw_config: Mapping[str, Any],
    *,
    existing_raw: Mapping[str, Any] | None = None,
) -> tuple[dict[str, Any], dict[str, str], list[str]]:
    """将配置字典中的明文凭据替换为 keystore:<slot> 引用，返回 (脱敏配置, 待入库密钥, 需清理的废弃槽位)。"""
    sanitized = deepcopy(dict(raw_config))
    old_slots = _collect_raw_slots(existing_raw)
    existing_broker_refs, existing_bot_refs, existing_tavily_ref, existing_turn_ref = _existing_item_refs(existing_raw)
    used_slots: set[str] = set()
    to_store: dict[str, str] = {}

    for broker in sanitized.get("brokers") or ():
        if not isinstance(broker, dict):
            continue
        name = str(broker.get("name") or "broker")
        for field_name in ("password", "client_key_password"):
            pwd = broker.get(field_name)
            existing_slot = parse_keystore_ref(pwd)
            if existing_slot:
                used_slots.add(existing_slot)
                continue
            if _is_plaintext_secret(pwd):
                ref_hint = existing_broker_refs.get(name.strip()) if field_name == "password" else None
                slot = _allocate_slot("broker", name, field_name, used=used_slots, existing_ref=ref_hint)
                to_store[slot] = str(pwd)
                broker[field_name] = make_keystore_ref(slot)

    ai_section = sanitized.get("ai")
    if isinstance(ai_section, dict):
        for bot in ai_section.get("bots") or ():
            if not isinstance(bot, dict):
                continue
            api_key = bot.get("api_key")
            existing_slot = parse_keystore_ref(api_key)
            if existing_slot:
                used_slots.add(existing_slot)
                continue
            if _is_plaintext_secret(api_key):
                name = str(bot.get("name") or "bot")
                slot = _allocate_slot(
                    "ai.bot", name, "api_key",
                    used=used_slots, existing_ref=existing_bot_refs.get(name.strip()),
                )
                to_store[slot] = str(api_key).strip()
                bot["api_key"] = make_keystore_ref(slot)

    ws = sanitized.get("web_search")
    if isinstance(ws, dict):
        tavily = ws.get("tavily")
        if isinstance(tavily, dict):
            key_field = "api_key" if "api_key" in tavily or "apikey" not in tavily else "apikey"
            raw_key = tavily.get(key_field)
            existing_slot = parse_keystore_ref(raw_key)
            if existing_slot:
                used_slots.add(existing_slot)
            elif _is_plaintext_secret(raw_key):
                reused = parse_keystore_ref(existing_tavily_ref)
                slot = reused if reused and reused not in used_slots else TAVILY_SECRET_SLOT
                used_slots.add(slot)
                to_store[slot] = str(raw_key).strip()
                tavily[key_field] = make_keystore_ref(slot)

    ft = sanitized.get("file_transfer")
    if isinstance(ft, dict):
        turn = ft.get("turn")
        if isinstance(turn, dict):
            raw_pwd = turn.get("password")
            existing_slot = parse_keystore_ref(raw_pwd)
            if existing_slot:
                used_slots.add(existing_slot)
            elif _is_plaintext_secret(raw_pwd):
                reused = parse_keystore_ref(existing_turn_ref)
                slot = reused if reused and reused not in used_slots else TURN_SECRET_SLOT
                used_slots.add(slot)
                to_store[slot] = str(raw_pwd)
                turn["password"] = make_keystore_ref(slot)

    removed_slots = sorted(old_slots - used_slots)
    return sanitized, to_store, removed_slots


def migrate_plaintext_secrets(raw_config: Mapping[str, Any], keystore: KeyStore) -> tuple[dict[str, Any], int]:
    """将配置中的明文密钥加密写入已解锁的 KeyStore，返回 (更新后的配置, 迁移条目数)。"""
    sanitized, to_store, _removed = extract_secrets_for_keystore(raw_config, existing_raw=raw_config)
    if to_store:
        keystore.update_secrets(to_store)
    return sanitized, len(to_store)


def collect_config_secrets(config: AppConfig) -> tuple[str, ...]:
    """收集用于日志脱敏的真实明文凭据，忽略空值与 keystore:<ref> 引用。"""
    values: list[str] = []
    for bot in config.ai.bots:
        raw = bot.api_key.get_secret_value()
        if raw and not is_keystore_ref(raw):
            values.append(raw)
    tavily_key = config.web_search.tavily.api_key.get_secret_value()
    if tavily_key and not is_keystore_ref(tavily_key):
        values.append(tavily_key)
    for broker in config.brokers:
        for secret_val in (broker.password, broker.client_key_password):
            if secret_val is not None:
                raw = secret_val.get_secret_value()
                if raw and not is_keystore_ref(raw):
                    values.append(raw)
    turn_cfg = config.file_transfer.turn
    if turn_cfg is not None and turn_cfg.password is not None:
        raw = turn_cfg.password.get_secret_value()
        if raw and not is_keystore_ref(raw):
            values.append(raw)
    return tuple(dict.fromkeys(values))


def resolve_config_secrets(config: AppConfig, keystore: KeyStore) -> tuple[AppConfig, list[str]]:
    """从已解锁的 KeyStore 解析所有 keystore:<slot> 引用，返回仅驻留内存的配置副本和缺失引用列表。"""
    missing: list[str] = []
    has_any_ref = False

    resolved_brokers = []
    for broker in config.brokers:
        updates: dict[str, SecretStr] = {}
        for field_name in ("password", "client_key_password"):
            secret_field = getattr(broker, field_name)
            if secret_field is None:
                continue
            slot = parse_keystore_ref(secret_field.get_secret_value())
            if slot is None:
                continue
            has_any_ref = True
            secret = keystore.get_secret(slot)
            if secret is None:
                missing.append(make_keystore_ref(slot))
            else:
                updates[field_name] = SecretStr(secret)
        resolved_brokers.append(broker.model_copy(update=updates) if updates else broker.model_copy())

    resolved_bots = []
    for bot in config.ai.bots:
        slot = parse_keystore_ref(bot.api_key.get_secret_value())
        if slot is not None:
            has_any_ref = True
            secret = keystore.get_secret(slot)
            if secret is None:
                missing.append(make_keystore_ref(slot))
                resolved_bots.append(bot.model_copy())
            else:
                resolved_bots.append(bot.model_copy(update={"api_key": SecretStr(secret)}))
            continue
        resolved_bots.append(bot.model_copy())

    tavily_cfg = config.web_search.tavily
    tavily_slot = parse_keystore_ref(tavily_cfg.api_key.get_secret_value())
    if tavily_slot is not None:
        has_any_ref = True
        secret = keystore.get_secret(tavily_slot)
        if secret is None:
            missing.append(make_keystore_ref(tavily_slot))
            resolved_ws = config.web_search.model_copy()
        else:
            resolved_ws = config.web_search.model_copy(
                update={"tavily": tavily_cfg.model_copy(update={"api_key": SecretStr(secret)})}
            )
    else:
        resolved_ws = config.web_search.model_copy()

    turn_cfg = config.file_transfer.turn
    if turn_cfg is not None and turn_cfg.password is not None:
        turn_slot = parse_keystore_ref(turn_cfg.password.get_secret_value())
        if turn_slot is not None:
            has_any_ref = True
            secret = keystore.get_secret(turn_slot)
            if secret is None:
                missing.append(make_keystore_ref(turn_slot))
                resolved_ft = config.file_transfer.model_copy()
            else:
                resolved_ft = config.file_transfer.model_copy(
                    update={"turn": turn_cfg.model_copy(update={"password": SecretStr(secret)})}
                )
        else:
            resolved_ft = config.file_transfer.model_copy()
    else:
        resolved_ft = config.file_transfer.model_copy()

    if not has_any_ref:
        return config, []

    resolved_ai = config.ai.model_copy(update={"bots": resolved_bots})
    resolved_config = config.model_copy(
        update={
            "brokers": resolved_brokers,
            "ai": resolved_ai,
            "web_search": resolved_ws,
            "file_transfer": resolved_ft,
        }
    )
    return resolved_config, list(dict.fromkeys(missing))


def apply_keystore_updates(
    keystore: KeyStore,
    to_store: Mapping[str, str],
    removed_slots: Iterable[str] = (),
) -> None:
    """一次性写入新增/更新的密钥并清理已删除的槽位。"""
    updates: dict[str, str | None] = {slot: None for slot in removed_slots}
    updates.update(to_store)
    if updates:
        keystore.update_secrets(updates)

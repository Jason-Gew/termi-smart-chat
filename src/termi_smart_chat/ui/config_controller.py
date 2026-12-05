"""框架无关的配置编辑、表单校验与 KeyStore 密钥托管控制器（供 TUI 与未来 PySide6 复用）。"""

from __future__ import annotations

from copy import deepcopy
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from termi_smart_chat.config.app_config import AppConfig
from termi_smart_chat.config.bootstrap import REQUIRED_INPUT, load_raw_config, save_raw_config
from termi_smart_chat.config.secrets import (
    apply_keystore_updates,
    count_plaintext_secrets,
    extract_secrets_for_keystore,
    migrate_plaintext_secrets,
)
from termi_smart_chat.i18n import t
from termi_smart_chat.model import constant
from termi_smart_chat.service.base import KeyStore

STANDARD_MQTT_PORTS = frozenset({"1883", "8883", "8083", "8084"})


def clean_placeholder(value: Any) -> str:
    text = "" if value is None else str(value)
    return "" if REQUIRED_INPUT in text else text


def clean_path_input(raw: str) -> str | None:
    cleaned = raw.strip().strip('"').strip("'").strip()
    return cleaned or None


def format_picked_path(picked: Path, root: Path | None) -> str:
    if root is not None:
        try:
            return str(picked.resolve().relative_to(root.resolve()))
        except ValueError:
            pass
    return str(picked)


def default_port(transport: str, tls: bool) -> int:
    if transport == "websockets":
        return 8084 if tls else 8083
    return 8883 if tls else 1883


def coerce_qos(value: Any) -> int:
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        return 1
    return parsed if parsed in (1, 2) else 1


def build_broker_payload(
    *,
    base: dict[str, Any] | None,
    raw_name: str,
    raw_host: str,
    raw_port: str,
    transport: str,
    raw_ws_path: str,
    tls: bool,
    raw_ca_certs: str,
    raw_username: str,
    raw_password: str,
    raw_client_id: str,
    raw_qos: Any,
    fallback_name: str | None = None,
) -> dict[str, Any]:
    """统一校验并构建 Broker 配置字典，供 TUI 与未来 PySide6 配置界面复用。"""
    name = raw_name.strip() or (fallback_name or "")
    if not name:
        raise ValueError(t("setup.broker_name_required"))
    host = raw_host.strip()
    if not host:
        raise ValueError(t("setup.broker_host_required"))
    port_text = raw_port.strip()
    try:
        port = int(port_text)
    except ValueError:
        raise ValueError(t("setup.broker_port_invalid", port=port_text)) from None
    if not 1 <= port <= 65535:
        raise ValueError(t("setup.broker_port_invalid", port=port_text))

    username = raw_username.strip() or None
    password = raw_password or None
    if (username is None) != (password is None):
        raise ValueError(t("setup.broker_auth_pair"))

    source = base or {}
    result = deepcopy(source)
    result.update({
        "name": name,
        "enabled": bool(source.get("enabled", True)),
        "host": host,
        "port": port,
        "transport": transport if transport in ("tcp", "websockets") else "tcp",
        "ws_path": raw_ws_path.strip() or str(source.get("ws_path") or "/mqtt"),
        "tls": bool(tls),
        "ca_certs": clean_path_input(raw_ca_certs) if tls else None,
        "username": username,
        "password": password,
        "client_id": raw_client_id.strip() or None,
        "topic_prefix": str(source.get("topic_prefix") or "tsc"),
        "qos": coerce_qos(raw_qos),
        "keepalive_seconds": int(source.get("keepalive_seconds") or 30),
        "session_expiry_hours": int(source.get("session_expiry_hours") or 168),
    })
    return result


def build_bot_payload(
    *,
    base: dict[str, Any] | None,
    raw_name: str,
    bot_type: str,
    compatibility: str,
    raw_base_url: str,
    raw_model: str,
    raw_api_key: str,
) -> dict[str, Any]:
    """统一构建 AI Bot 配置字典，保留原有高级字段（如 compaction / reasoning_effort / web_search）。"""
    source = base or {}
    result = deepcopy(source)
    result.update({
        "name": raw_name.strip(),
        "type": bot_type,
        "compatibility": compatibility,
        "web_search": bool(source.get("web_search", False)),
        "base_url": raw_base_url.strip(),
        "model": raw_model.strip(),
        "api_key": raw_api_key.strip(),
        "system_prompt": source.get("system_prompt"),
    })
    return result


@dataclass(frozen=True)
class SavedSettingsOutcome:
    restart_required: bool
    notification_mode: constant.NotificationMode
    max_file_mb: int
    enable_keystore: bool


class ConfigEditorController:
    """应用内配置编辑器控制器，封装配置读写、差量判断与 KeyStore 加密落盘/迁移。"""

    def __init__(self, config_file: Path, *, keystore: KeyStore | None = None) -> None:
        self.config_file = config_file
        self.keystore = keystore
        self.raw_data: dict[str, Any] = load_raw_config(config_file)
        app_section = self.raw_data.get("app") or {}
        self.enable_keystore: bool = bool(app_section.get("enable_keystore", False))
        self.original_brokers: list[dict[str, Any]] = deepcopy(self.raw_data.get("brokers") or [])
        self.original_bots: list[dict[str, Any]] = deepcopy(self.raw_data.get("ai", {}).get("bots") or [])
        self.brokers: list[dict[str, Any]] = deepcopy(self.original_brokers)
        self.bots: list[dict[str, Any]] = deepcopy(self.original_bots)
        self.migrated_any: bool = False

    @property
    def app_section(self) -> dict[str, Any]:
        section = self.raw_data.get("app")
        return section if isinstance(section, dict) else {}

    def plaintext_secret_count(self) -> int:
        return count_plaintext_secrets(self.raw_data)

    def can_migrate(self) -> bool:
        return self.keystore is not None and self.keystore.is_unlocked() and self.plaintext_secret_count() > 0

    def migrate_plaintext_to_keystore(self) -> int:
        if self.keystore is None or not self.keystore.is_unlocked():
            return 0
        payload = deepcopy(self.raw_data)
        payload.setdefault("app", {})
        payload["app"]["enable_keystore"] = True
        payload["brokers"] = self.brokers
        payload.setdefault("ai", {})
        payload["ai"]["bots"] = self.bots
        migrated, count = migrate_plaintext_secrets(payload, self.keystore)
        save_raw_config(self.config_file, migrated)
        self.raw_data = migrated
        self.brokers = deepcopy(migrated.get("brokers") or [])
        self.bots = deepcopy(migrated.get("ai", {}).get("bots") or [])
        self.enable_keystore = True
        self.migrated_any = True
        return count

    def save(
        self,
        *,
        raw_notify_mode: str,
        raw_max_file_mb: str,
        enable_keystore: bool,
    ) -> SavedSettingsOutcome:
        try:
            max_file = int(raw_max_file_mb.strip())
        except ValueError:
            raise ValueError("max_file_mb must be an integer") from None
        if not 1 <= max_file <= 1024:
            raise ValueError("max_file_mb must be between 1 and 1024")
        notify_mode = constant.NOTIFICATION_MODES.get(raw_notify_mode, constant.NOTIFY_MODE_BELL)
        payload = deepcopy(self.raw_data)
        payload.setdefault("app", {})
        payload["app"]["notification_mode"] = notify_mode
        payload["app"]["max_file_mb"] = max_file
        payload["app"]["enable_keystore"] = enable_keystore
        payload["brokers"] = self.brokers
        payload.setdefault("ai", {})
        payload["ai"]["bots"] = self.bots

        stored_count = 0
        if enable_keystore and self.keystore is not None and self.keystore.is_unlocked():
            sanitized, to_store, removed_slots = extract_secrets_for_keystore(
                payload, existing_raw=self.raw_data
            )
            AppConfig.model_validate(sanitized)
            apply_keystore_updates(self.keystore, to_store, removed_slots)
            save_raw_config(self.config_file, sanitized)
            stored_count = len(to_store)
        else:
            save_raw_config(self.config_file, payload)

        self.enable_keystore = enable_keystore
        restart_required = (
            (self.brokers != self.original_brokers)
            or (self.bots != self.original_bots)
            or bool(stored_count)
            or self.migrated_any
        )
        return SavedSettingsOutcome(
            restart_required=restart_required,
            notification_mode=notify_mode,
            max_file_mb=max_file,
            enable_keystore=enable_keystore,
        )


def save_setup_wizard_config(
    config_file: Path,
    payload: dict[str, Any],
    *,
    existing_raw: dict[str, Any] | None = None,
    enable_keystore: bool,
) -> dict[str, str]:
    """保存首次启动向导配置；开启 KeyStore 时返回内存暂存密钥，磁盘不落明文。"""
    staged_secrets: dict[str, str] = {}
    to_save = payload
    if enable_keystore:
        to_save, staged_secrets, _removed = extract_secrets_for_keystore(payload, existing_raw=existing_raw)
    save_raw_config(config_file, to_save)
    return staged_secrets

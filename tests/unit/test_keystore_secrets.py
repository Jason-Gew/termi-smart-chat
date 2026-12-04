"""M1: KeyStore 配置密钥加密存储、引用解析、暂存落盘、迁移与日志脱敏测试。"""

from types import SimpleNamespace

import pytest
from yaml import safe_load

from termi_smart_chat.config.app_config import load_app_config
from termi_smart_chat.config.bootstrap import save_raw_config
from termi_smart_chat.config.secrets import (
    PendingSecretStash,
    collect_config_secrets,
    count_plaintext_secrets,
    extract_secrets_for_keystore,
    is_keystore_ref,
    make_keystore_ref,
    migrate_plaintext_secrets,
    parse_keystore_ref,
    resolve_config_secrets,
)
from termi_smart_chat.main import build_context, build_services
from termi_smart_chat.model.events import Notice
from termi_smart_chat.model.exception import AuthError
from termi_smart_chat.service.encryption import FileKeyStore, KeyStoreData
from termi_smart_chat.tui.ui_logging import UiLogBuffer
from termi_smart_chat.util.time import utc_now
from tests.support import CollectSink


def test_keystore_secrets_crud_password_change_and_legacy_compat(tmp_path):
    store = FileKeyStore(tmp_path)
    assert not store.is_unlocked()
    with pytest.raises(AuthError):
        store.get_secret("ai.bot.demo.api_key")

    store.create("user-1", "pass-old")
    assert store.is_unlocked()
    store.set_secret("ai.bot.demo.api_key", "sk-live-secret-123")
    store.update_secrets({
        "broker.emqx.password": "mqtt-pass-456",
        "web_search.tavily.api_key": "tvly-key-789",
    })
    assert store.get_secret("ai.bot.demo.api_key") == "sk-live-secret-123"
    assert store.list_secret_keys() == (
        "ai.bot.demo.api_key",
        "broker.emqx.password",
        "web_search.tavily.api_key",
    )

    # Disk ciphertext never leaks plaintext secrets.
    raw_disk = (tmp_path / "user-1" / "keystore.enc").read_bytes()
    for leaked in (b"sk-live-secret-123", b"mqtt-pass-456", b"tvly-key-789"):
        assert leaked not in raw_disk

    # Reveal verifies login password.
    with pytest.raises(AuthError):
        store.reveal_secret("ai.bot.demo.api_key", "wrong-pass")
    assert store.reveal_secret("ai.bot.demo.api_key", "pass-old") == "sk-live-secret-123"

    # Password change re-encrypts all secrets automatically.
    store.change_password("pass-old", "pass-new")
    reopened = FileKeyStore(tmp_path)
    with pytest.raises(AuthError):
        reopened.unlock("user-1", "pass-old")
    reopened.unlock("user-1", "pass-new")
    assert reopened.get_secret("ai.bot.demo.api_key") == "sk-live-secret-123"
    assert reopened.get_secret("broker.emqx.password") == "mqtt-pass-456"
    assert reopened.reveal_secret("web_search.tavily.api_key", "pass-new") == "tvly-key-789"

    # Deleting a secret persists cleanly.
    reopened.set_secret("broker.emqx.password", None)
    reopened2 = FileKeyStore(tmp_path)
    reopened2.unlock("user-1", "pass-new")
    assert reopened2.get_secret("broker.emqx.password") is None
    assert reopened2.get_secret("ai.bot.demo.api_key") == "sk-live-secret-123"

    # Legacy KeyStoreData without "secrets" field deserializes cleanly.
    import base64

    legacy = KeyStoreData.model_validate({
        "ed25519_private": base64.b64encode(b"\x00" * 32).decode("ascii"),
        "x25519_private": base64.b64encode(b"\x01" * 32).decode("ascii"),
    })
    assert legacy.secrets == {}


def test_extract_resolve_migrate_and_missing_secret_handling(tmp_path):
    raw = {
        "app": {"enable_keystore": True},
        "brokers": [{
            "name": "主Broker",
            "host": "127.0.0.1",
            "port": 1883,
            "tls": False,
            "username": "alice",
            "password": "broker-secret-pwd",
        }],
        "ai": {
            "bots": [{
                "name": "深度求索",
                "type": "openai_chat",
                "base_url": "http://127.0.0.1:9/v1",
                "model": "fake",
                "api_key": "sk-chinese-bot-key",
            }],
        },
        "web_search": {
            "enabled": True,
            "provider": "tavily",
            "tavily": {"api_key": "tvly-secret-999"},
        },
    }
    assert count_plaintext_secrets(raw) == 3

    sanitized, to_store, removed = extract_secrets_for_keystore(raw)
    assert removed == []
    assert len(to_store) == 3
    assert count_plaintext_secrets(sanitized) == 0
    assert is_keystore_ref(sanitized["brokers"][0]["password"])
    assert is_keystore_ref(sanitized["ai"]["bots"][0]["api_key"])
    assert is_keystore_ref(sanitized["web_search"]["tavily"]["api_key"])

    cfg_file = tmp_path / "config" / "config.yaml"
    save_raw_config(cfg_file, sanitized)
    disk_text = cfg_file.read_text(encoding="utf-8")
    for plain in ("broker-secret-pwd", "sk-chinese-bot-key", "tvly-secret-999"):
        assert plain not in disk_text

    # Before login, config loads cleanly with keystore refs.
    ctx = build_context(tmp_path)
    assert ctx.config.app.enable_keystore is True
    assert collect_config_secrets(ctx.config) == ()

    # Flush PendingSecretStash right after account registration.
    stash = PendingSecretStash(to_store)
    me = ctx.auth.register("alice", "login-pass-1")
    assert stash.flush_to(ctx.keystore) == 3
    assert stash.is_empty()

    # build_services resolves secrets into runtime active_config without mutating ctx.config.
    sink = CollectSink()
    svc = build_services(ctx, me, sink)
    assert svc.missing_secrets == []
    assert svc.active_config.brokers[0].password.get_secret_value() == "broker-secret-pwd"
    assert svc.active_config.ai.bots[0].api_key.get_secret_value() == "sk-chinese-bot-key"
    assert svc.active_config.web_search.tavily.api_key.get_secret_value() == "tvly-secret-999"
    # Pre-login template remains sanitized.
    assert is_keystore_ref(ctx.config.ai.bots[0].api_key.get_secret_value())

    # UiLogBuffer redacts secrets added after login unlock.
    buf = UiLogBuffer(secrets=collect_config_secrets(ctx.config))
    buf.add_secrets(collect_config_secrets(svc.active_config))
    buf.sink(SimpleNamespace(record={
        "name": "termi_smart_chat.test",
        "time": utc_now(),
        "level": SimpleNamespace(no=20, name="INFO"),
        "message": "oops broker-secret-pwd and sk-chinese-bot-key and tvly-secret-999",
    }))
    logged = buf.read(0)[0].text
    for plain in ("broker-secret-pwd", "sk-chinese-bot-key", "tvly-secret-999"):
        assert plain not in logged

    # Missing secret reference is reported gracefully instead of crashing.
    bot_slot = parse_keystore_ref(sanitized["ai"]["bots"][0]["api_key"])
    assert bot_slot is not None
    ctx.keystore.set_secret(bot_slot, None)
    resolved_missing, missing = resolve_config_secrets(ctx.config, ctx.keystore)
    assert make_keystore_ref(bot_slot) in missing
    assert is_keystore_ref(resolved_missing.ai.bots[0].api_key.get_secret_value())

    # Removing an item returns its orphaned slot for cleanup.
    without_bot = {**sanitized, "ai": {"bots": []}}
    _san2, _store2, removed_slots = extract_secrets_for_keystore(without_bot, existing_raw=sanitized)
    assert removed_slots == [bot_slot]

    # One-click migration of legacy plaintext config works when keystore is unlocked.
    migrated, count = migrate_plaintext_secrets(raw, ctx.keystore)
    assert count == 3
    assert count_plaintext_secrets(migrated) == 0
    ctx.users._engine.dispose()


def test_plaintext_mode_preserved_when_enable_keystore_false(tmp_path):
    cfg_file = tmp_path / "config" / "config.yaml"
    save_raw_config(cfg_file, {
        "app": {"enable_keystore": False},
        "brokers": [],
        "ai": {
            "bots": [{
                "name": "Plain Bot",
                "type": "openai_chat",
                "base_url": "http://127.0.0.1:9/v1",
                "model": "fake",
                "api_key": "sk-plain-kept",
            }],
        },
    })
    loaded = load_app_config(tmp_path)
    assert loaded.app.enable_keystore is False
    assert loaded.ai.bots[0].api_key.get_secret_value() == "sk-plain-kept"
    assert safe_load(cfg_file.read_text(encoding="utf-8"))["ai"]["bots"][0]["api_key"] == "sk-plain-kept"
    assert collect_config_secrets(loaded) == ("sk-plain-kept",)


async def test_services_start_emits_warning_notice_on_missing_keystore_ref(tmp_path):
    cfg_file = tmp_path / "config" / "config.yaml"
    save_raw_config(cfg_file, {
        "app": {"enable_keystore": True},
        "brokers": [],
        "ai": {
            "bots": [{
                "name": "Missing Bot",
                "type": "openai_chat",
                "base_url": "http://127.0.0.1:9/v1",
                "model": "fake",
                "api_key": "keystore:ai.bot.missing.api_key",
            }],
        },
    })
    ctx = build_context(tmp_path)
    me = ctx.auth.register("alice", "secret-pass")
    sink = CollectSink()
    svc = build_services(ctx, me, sink)
    await svc.start()
    try:
        warnings = [e for e in sink.events if isinstance(e, Notice) and e.key == "error.keystore_secret_missing"]
        assert len(warnings) == 1
        assert "keystore:ai.bot.missing.api_key" in warnings[0].params["refs"]
    finally:
        await svc.stop()
        ctx.users._engine.dispose()

"""P0-1 ~ P0-6 与 P1-1 TUI 交互测试。"""

from datetime import timedelta
from pathlib import Path

from textual.widgets import Button, Checkbox, Input, Label, OptionList, Select
from textual.widgets._toast import Toast, ToastRack

from termi_smart_chat import i18n
from termi_smart_chat.config.app_config import load_app_config
from termi_smart_chat.config.secrets import is_keystore_ref
from termi_smart_chat.i18n import t
from termi_smart_chat.main import build_context, build_services
from termi_smart_chat.model.events import MessageChanged
from termi_smart_chat.model.file_transfer import FileTransfer, TransferDirection, TransferStatus
from termi_smart_chat.model.message import Message, MessageStatus, MessageType
from termi_smart_chat.model.sessions import NotifyMode, SessionType
from termi_smart_chat.model.user_meta import User, UserType
from termi_smart_chat.tui.app import TermiChatApp
from termi_smart_chat.tui.screens.dialogs import (
    ConfirmDialog, FilePickerDialog, PskVerifyCardDialog, SelectDialog, SizedDirectoryTree,
)
from termi_smart_chat.tui.screens.login import LoginScreen
from termi_smart_chat.tui.screens.setup import BrokerEditDialog, ConfigSettingsDialog, SetupScreen
from termi_smart_chat.tui.widgets.chat_view import ChatMarkdown, Composer, CopyableMarkdownFence, FileCard, MessageView
from termi_smart_chat.tui.widgets.session_list import SessionEntry
from termi_smart_chat.util.id_generator import new_message_uuid, new_uuid4
from termi_smart_chat.util.time import utc_now
from tests.ai.helpers import config_with_bots
from tests.tui.test_upgrade import OfflineApp, message, setup


def setup_live(tmp_path):
    """使用真实 AppEventSink 连接服务与界面，验证完整端到端事件流。"""
    home = tmp_path / "alice"
    (home / "config").mkdir(parents=True)
    (home / "config" / "config.yaml").write_text(
        config_with_bots("http://127.0.0.1:9/v1", {"Test Bot": "fake"}), encoding="utf-8"
    )
    ctx = build_context(home)
    me = ctx.auth.register("alice", "secret-alice")
    app = OfflineApp(ctx, lambda *_: None)
    svc = build_services(ctx, me, app.sink)
    app.services = svc
    return app, svc


async def test_setup_wizard_pure_ai_and_config_dialog(tmp_path):
    app = TermiChatApp(
        None,
        setup_root=tmp_path,
        context_builder=build_context,
        services_builder=build_services,
    )
    async with app.run_test(size=(120, 40)) as pilot:
        await pilot.pause()
        assert isinstance(app.screen, SetupScreen)
        # Step 1: language selection is shown first (not directly jumping to Chinese form).
        assert app.screen.step == "lang"
        assert app.screen.query_one("#lang-en", Button).region.height > 0
        assert app.screen.query_one("#lang-zh", Button).region.height > 0
        await pilot.click("#lang-zh")
        await pilot.pause(0.2)

        # Step 2: mode selection in Chinese.
        assert app.screen.step == "mode"
        assert i18n.current() == "zh_CN"
        await pilot.click("#mode-pure-ai")
        await pilot.pause(0.2)

        # Step 3: Pure AI form fields must be rendered with real visible height (> 0).
        assert app.screen.step == "form"
        assert app.screen.query_one("#setup-ai-section").region.height > 0
        assert app.screen.query_one("#setup-bot-name", Input).region.height > 0
        app.screen.query_one("#setup-bot-name", Input).value = "My Local AI"
        app.screen.query_one("#setup-bot-url", Input).value = "http://127.0.0.1:9999/v1"
        app.screen.query_one("#setup-bot-model", Input).value = "demo-model"
        app.screen.query_one("#setup-bot-key", Input).value = "sk-demo-123"
        assert app.screen.query_one("#setup-enable-keystore", Checkbox).value is True
        app.screen.query_one("#setup-save").scroll_visible(animate=False)
        await pilot.pause()
        await pilot.click("#setup-save")
        await pilot.pause(0.3)
        assert isinstance(app.screen, LoginScreen)
        cfg = load_app_config(tmp_path)
        assert cfg.app.language == "zh_CN"
        assert cfg.app.enable_keystore is True
        assert cfg.enabled_brokers() == []
        assert cfg.ai.bots[0].name == "My Local AI"
        assert is_keystore_ref(cfg.ai.bots[0].api_key.get_secret_value())
        assert "sk-demo-123" not in (tmp_path / "config" / "config.yaml").read_text(encoding="utf-8")

        # Complete registration so staged secrets flush into encrypted KeyStore.
        app.screen.query_one("#login-name", Input).value = "alice"
        app.screen.query_one("#login-password", Input).value = "secret-alice"
        app.screen.query_one("#login-confirm", Input).value = "secret-alice"
        await pilot.click("#login-submit")
        await pilot.pause(0.4)
        assert app.services is not None
        assert app.services.active_config.ai.bots[0].api_key.get_secret_value() == "sk-demo-123"
        await app.services.stop()

    # ConfigSettingsDialog saves notification_mode and updates live app config.
    app2, svc = setup(tmp_path / "cfg")
    async with app2.run_test(size=(120, 40)) as pilot:
        await pilot.pause()
        main = app2.main_screen
        main.open_config_settings("general")
        await pilot.pause()
        assert isinstance(app2.screen, ConfigSettingsDialog)
        app2.screen.query_one("#cfg-max-file-mb", Input).value = "25"
        await pilot.click("#cfg-save")
        await pilot.pause(0.2)
        assert svc.ctx.config.app.max_file_mb == 25


async def test_setup_wizard_language_and_mqtt_broker_full_flow(tmp_path):
    """首次启动先选英文，进入 AI+MQTT 模式完整配置 Broker（含 ca_certs/32位 client_id/qos）且跳过 AI。"""
    ca_file = tmp_path / "config" / "ca.pem"
    ca_file.parent.mkdir(parents=True, exist_ok=True)
    ca_file.write_text("-----BEGIN CERTIFICATE-----\nDEMO\n-----END CERTIFICATE-----\n", encoding="utf-8")

    app = TermiChatApp(
        None,
        setup_root=tmp_path,
        context_builder=build_context,
        services_builder=build_services,
    )
    async with app.run_test(size=(120, 40)) as pilot:
        await pilot.pause()
        assert isinstance(app.screen, SetupScreen)
        assert app.screen.step == "lang"

        # Choose English first.
        await pilot.click("#lang-en")
        await pilot.pause(0.2)
        assert app.screen.step == "mode"
        assert i18n.current() == "en_US"

        # Choose AI + MQTT Encrypted Chat.
        await pilot.click("#mode-full")
        await pilot.pause(0.2)
        assert app.screen.step == "form"

        # Guard against 0-height Vertical-inside-VerticalScroll collapse regression.
        assert app.screen.query_one("#setup-broker-section").region.height > 0
        for widget_id in (
            "#setup-broker-name",
            "#setup-broker-host",
            "#setup-broker-port",
            "#setup-broker-ca-certs",
            "#setup-broker-client-id",
            "#setup-broker-qos",
        ):
            assert app.screen.query_one(widget_id).region.height > 0, f"{widget_id} collapsed"

        # Defaults: tcp, port 8883, tls=True (CA visible, ws_path hidden), qos=1, AI collapsed.
        assert app.screen.query_one("#setup-broker-transport", Select).value == "tcp"
        assert app.screen.query_one("#setup-broker-port", Input).value == "8883"
        assert app.screen.query_one("#setup-broker-tls", Checkbox).value is True
        assert not app.screen.query_one("#setup-broker-ca-group").has_class("-hidden")
        assert app.screen.query_one("#setup-broker-ws-group").has_class("-hidden")
        assert app.screen.query_one("#setup-broker-qos", Select).value == 1
        assert app.screen.query_one("#setup-include-ai", Checkbox).value is False
        assert app.screen.query_one("#setup-ai-section").has_class("-hidden")

        # Auto-generated 32-char random client_id + regenerate button.
        cid_input = app.screen.query_one("#setup-broker-client-id", Input)
        initial_cid = cid_input.value
        assert len(initial_cid) == 32 and all(c in "0123456789abcdef" for c in initial_cid)
        app.screen.query_one("#setup-broker-client-id-gen").scroll_visible(animate=False)
        await pilot.pause()
        await pilot.click("#setup-broker-client-id-gen")
        await pilot.pause()
        regenerated_cid = cid_input.value
        assert len(regenerated_cid) == 32 and regenerated_cid != initial_cid

        # Conditional fields & smart default port transitions.
        tls_cb = app.screen.query_one("#setup-broker-tls", Checkbox)
        transport_sel = app.screen.query_one("#setup-broker-transport", Select)
        port_input = app.screen.query_one("#setup-broker-port", Input)

        tls_cb.value = False
        await pilot.pause()
        assert app.screen.query_one("#setup-broker-ca-group").has_class("-hidden")
        assert port_input.value == "1883"

        transport_sel.value = "websockets"
        await pilot.pause()
        assert not app.screen.query_one("#setup-broker-ws-group").has_class("-hidden")
        assert port_input.value == "8083"

        tls_cb.value = True
        await pilot.pause()
        assert not app.screen.query_one("#setup-broker-ca-group").has_class("-hidden")
        assert port_input.value == "8084"

        transport_sel.value = "tcp"
        await pilot.pause()
        assert app.screen.query_one("#setup-broker-ws-group").has_class("-hidden")
        assert port_input.value == "8883"

        # Fill broker settings; verify username-without-password is rejected cleanly.
        app.screen.query_one("#setup-broker-name", Input).value = "corp-mqtt"
        app.screen.query_one("#setup-broker-host", Input).value = "mqtt.corp.local"
        port_input.value = "9883"
        app.screen.query_one("#setup-broker-ca-certs", Input).value = "config/ca.pem"
        app.screen.query_one("#setup-broker-username", Input).value = "alice"
        app.screen.query_one("#setup-broker-qos", Select).value = 2

        app.screen.query_one("#setup-save").scroll_visible(animate=False)
        await pilot.pause()
        await pilot.click("#setup-save")
        await pilot.pause(0.25)
        assert isinstance(app.screen, SetupScreen)
        assert str(app.screen.query_one("#setup-error", Label).render()) != ""

        # Supply password and save with AI skipped (enable_keystore defaults to True).
        app.screen.query_one("#setup-broker-password", Input).value = "s3cr3t"
        app.screen.query_one("#setup-save").scroll_visible(animate=False)
        await pilot.pause()
        await pilot.click("#setup-save")
        await pilot.pause(0.3)

        assert isinstance(app.screen, LoginScreen)
        assert i18n.current() == "en_US"
        cfg = load_app_config(tmp_path)
        assert cfg.app.language == "en_US"
        assert cfg.app.enable_keystore is True
        assert cfg.ai.bots == []
        assert len(cfg.brokers) == 1
        broker = cfg.brokers[0]
        assert broker.name == "corp-mqtt"
        assert broker.host == "mqtt.corp.local"
        assert broker.port == 9883
        assert broker.transport.value == "tcp"
        assert broker.tls is True
        assert broker.ca_certs is not None and Path(broker.ca_certs).resolve() == ca_file.resolve()
        assert broker.username == "alice"
        assert broker.password is not None and is_keystore_ref(broker.password.get_secret_value())
        assert "s3cr3t" not in (tmp_path / "config" / "config.yaml").read_text(encoding="utf-8")
        assert broker.client_id == regenerated_cid
        assert broker.qos == 2
        assert list(app.pending_secrets.snapshot().values()) == ["s3cr3t"]


async def test_setup_wizard_manual_yaml_template_and_broker_edit_dialog(tmp_path):
    """验证方案 C 的手动编辑 config.yaml 逃生口，以及应用内 BrokerEditDialog 完整字段。"""
    manual_root = tmp_path / "manual"
    app = TermiChatApp(
        None,
        setup_root=manual_root,
        context_builder=build_context,
        services_builder=build_services,
    )
    async with app.run_test(size=(120, 40)) as pilot:
        await pilot.pause()
        await pilot.click("#lang-en")
        await pilot.pause(0.2)
        await pilot.click("#setup-manual-yaml")
        await pilot.pause(0.2)

    cfg_file = manual_root / "config" / "config.yaml"
    assert cfg_file.is_file()
    assert "language: en_US" in cfg_file.read_text(encoding="utf-8")
    assert app.setup_exit_message is not None and str(cfg_file) in app.setup_exit_message

    # Verify BrokerEditDialog for both new broker (auto 32-char client_id) and editing existing broker.
    app2, _svc = setup(tmp_path / "edit_broker")
    results: list[dict | None] = []
    async with app2.run_test(size=(120, 44)) as pilot:
        await pilot.pause()
        app2.push_screen(BrokerEditDialog("Add Broker", None, root=tmp_path), results.append)
        await pilot.pause(0.2)
        dlg = app2.screen
        assert isinstance(dlg, BrokerEditDialog)
        auto_cid = dlg.query_one("#broker-client-id", Input).value
        assert len(auto_cid) == 32
        dlg.query_one("#broker-name", Input).value = "ws-broker"
        dlg.query_one("#broker-host", Input).value = "ws.example.com"
        dlg.query_one("#broker-transport", Select).value = "websockets"
        await pilot.pause()
        assert not dlg.query_one("#broker-ws-group").has_class("-hidden")
        assert dlg.query_one("#broker-port", Input).value == "8084"
        dlg.query_one("#broker-ws-path", Input).value = "/custom-ws"
        dlg.query_one("#broker-ca-certs", Input).value = "config/lab-ca.pem"
        dlg.query_one("#broker-qos", Select).value = 2
        dlg.query_one("#ok").scroll_visible(animate=False)
        await pilot.pause()
        await pilot.click("#ok")
        await pilot.pause(0.2)

        assert len(results) == 1 and results[0] is not None
        created = results[0]
        assert created["name"] == "ws-broker"
        assert created["transport"] == "websockets"
        assert created["ws_path"] == "/custom-ws"
        assert created["ca_certs"] == "config/lab-ca.pem"
        assert created["client_id"] == auto_cid
        assert created["qos"] == 2

        # Editing preserves existing client_id.
        app2.push_screen(BrokerEditDialog("Edit Broker", created, root=tmp_path), results.append)
        await pilot.pause(0.2)
        dlg2 = app2.screen
        assert isinstance(dlg2, BrokerEditDialog)
        assert dlg2.query_one("#broker-client-id", Input).value == auto_cid
        dlg2.query_one("#ok").scroll_visible(animate=False)
        await pilot.pause()
        await pilot.click("#ok")
        await pilot.pause(0.2)
        assert results[1] is not None and results[1]["client_id"] == auto_cid


async def test_code_copy_external_link_confirm_quote_reply_and_local_delete(tmp_path, monkeypatch):
    app, svc = setup_live(tmp_path)
    opened: list[str] = []
    monkeypatch.setattr("termi_smart_chat.tui.screens.main.open_url", lambda url: opened.append(url))

    async with app.run_test(size=(160, 44)) as pilot:
        await pilot.pause()
        main = app.main_screen
        session = svc.bots.open_private("Test Bot")
        m1 = message(svc, session, "Check [docs](https://example.com/doc)\n\n```python\nprint(42)\n```")
        m2 = message(svc, session, "Second message")
        await main.open_session(session)
        await pilot.pause(0.2)

        # Code block copy button copies raw code.
        fence = main.chat_view.query_one(CopyableMarkdownFence)
        await pilot.click(fence.query_one(".code-copy", Button))
        await pilot.pause()
        assert app.clipboard.strip() == "print(42)"

        # External http/https link prompts confirmation before opening; unsafe scheme rejected.
        main.chat_view.post_message(main.chat_view.LinkRequested("javascript:alert(1)"))
        await pilot.pause()
        assert not isinstance(app.screen, ConfirmDialog)
        assert opened == []

        main.chat_view.post_message(main.chat_view.LinkRequested("https://example.com/doc"))
        await pilot.pause()
        assert isinstance(app.screen, ConfirmDialog)
        await pilot.click("#ok")
        await pilot.pause()
        assert opened == ["https://example.com/doc"]

        # Reply action sets reply bar; sending attaches reply_to_uuid and renders clickable quote.
        main.chat_view.post_message(main.chat_view.MessageAction(m1.id, "reply"))
        await pilot.pause()
        assert not main.query_one("#reply-bar").has_class("-hidden")
        assert main.chat_view.reply_target.id == m1.id

        # Reply in a local AI group to verify full send + quote rendering + jump + local delete.
        group = await svc.groups.create(None, "AI Squad", None)
        gm1 = message(svc, group, "Anchor message", sender=svc.me.id)
        await main.open_session(group)
        await pilot.pause()
        main.chat_view.post_message(main.chat_view.MessageAction(gm1.id, "reply"))
        await pilot.pause()
        composer = main.query_one(Composer)
        composer.focus()
        composer.insert("Following up")
        await pilot.press("enter")
        await pilot.pause(0.3)
        views = list(main.chat_view.query(MessageView))
        replied_view = next(v for v in views if v.message.content == "Following up")
        assert replied_view.message.reply_to_uuid == gm1.uuid
        quote_btn = replied_view.query_one(".reply-quote", Button)
        await pilot.click(quote_btn)
        await pilot.pause()
        anchor_view = next(v for v in main.chat_view.query(MessageView) if v.message.id == gm1.id)
        assert anchor_view.has_class("-highlight-jump")

        # Delete local message with confirmation.
        main.chat_view.post_message(main.chat_view.MessageAction(replied_view.message.id, "delete"))
        await pilot.pause()
        assert isinstance(app.screen, ConfirmDialog)
        await pilot.click("#ok")
        await pilot.pause(0.2)
        assert svc.ctx.messages.get(replied_view.message.id) is None
        assert not any(v.message.id == replied_view.message.id for v in main.chat_view.query(MessageView))


async def test_psk_guide_card_three_states_and_verify_card(tmp_path):
    app, svc = setup_live(tmp_path)
    async with app.run_test(size=(150, 44)) as pilot:
        await pilot.pause()
        main = app.main_screen
        now = utc_now()
        peer = svc.ctx.users.save(User(
            id=svc.ctx.ids.next_id(), uuid=new_uuid4(), type=UserType.CONTACT, name="Bob",
            broker="local", inbox_topic="tsc/u/bob/inbox", x25519_public=b"\x01" * 32,
            ed25519_public=b"\x02" * 32, created_at=now, updated_at=now,
        ))
        direct = svc.chat.get_or_create_direct(peer)
        await main.open_session(direct)
        await pilot.pause()

        # State 1: PSK unset -> guide card & status bar visible.
        assert not main.query_one("#psk-guide-card").has_class("-hidden")
        assert main.query_one("#psk-status-bar").has_class("-unset")

        # Quick generate copies key, saves PSK, hides guide card, enters waiting-handshake state.
        await pilot.click("#btn-psk-quick-gen")
        await pilot.pause(0.3)
        assert len(app.clipboard) == 64
        assert main.query_one("#psk-guide-card").has_class("-hidden")
        assert main.query_one("#psk-status-bar").has_class("-wait")
        assert not main.query_one("#btn-psk-verify").has_class("-hidden")

        # Verify card opens without QR.
        await pilot.click("#btn-psk-verify")
        await pilot.pause()
        assert isinstance(app.screen, PskVerifyCardDialog)
        await pilot.press("escape")
        await pilot.pause()

        # State 3: confirmed -> status bar hidden, header verified.
        svc.ctx.keystore.set_psk_confirmed(direct.uuid, True)
        await main._refresh_current()
        await pilot.pause()
        assert main.query_one("#psk-status-bar").has_class("-hidden")
        assert main.header.query_one("#e2ee-status").has_class("-verified")


async def test_sidebar_recent_sorting_pin_mention_and_notify_modes(tmp_path, monkeypatch):
    app, svc = setup(tmp_path)
    alerts: list[tuple[str, str]] = []
    monkeypatch.setattr("termi_smart_chat.tui.screens.main.notify_terminal",
                        lambda _app, mode, _title, body: alerts.append((mode, body)))

    async with app.run_test(size=(150, 44)) as pilot:
        await pilot.pause()
        main = app.main_screen
        g1 = await svc.groups.create(None, "Older Group", None)
        g2 = await svc.groups.create(None, "Active Group", None)
        now = utc_now()
        message(svc, g1, "old msg", sender=svc.me.id, at=now - timedelta(hours=2))
        other_user = svc.ctx.users.save(User(
            id=svc.ctx.ids.next_id(), uuid=new_uuid4(), type=UserType.PEER, name="Carol",
            created_at=now, updated_at=now,
        ))
        mention_msg = Message(
            id=svc.ctx.ids.next_id(), uuid=new_message_uuid(), session_id=g2.id,
            sender_user_id=other_user.id, type=MessageType.TEXT, content="@alice ping",
            mentions=[svc.me.uuid], status=MessageStatus.RECEIVED,
            sent_at=now, received_at=now, created_at=now, updated_at=now,
        )
        svc.ctx.messages.add(mention_msg)
        await main.refresh_lists()
        await pilot.pause()

        recent = list(main.query_one("#recent-list").query(SessionEntry))
        group_refs = [e.data.ref for e in recent if e.data.kind == "group"]
        assert group_refs == [str(g2.id), str(g1.id)]
        g2_entry = next(e for e in recent if e.data.ref == str(g2.id))
        assert g2_entry.data.has_mention and g2_entry.query(".mention-badge")

        # Pin g1 -> jumps above g2.
        svc.chat.set_pinned(g1.id, True)
        await main.refresh_lists()
        await pilot.pause()
        recent_after = [e.data.ref for e in main.query_one("#recent-list").query(SessionEntry) if e.data.kind == "group"]
        assert recent_after == [str(g1.id), str(g2.id)]

        # Group set to MENTIONS mode: plain message silent, @me triggers alert.
        svc.chat.set_notify_mode(g2.id, NotifyMode.MENTIONS)
        plain = Message(
            id=svc.ctx.ids.next_id(), uuid=new_message_uuid(), session_id=g2.id,
            sender_user_id=other_user.id, type=MessageType.TEXT, content="plain",
            status=MessageStatus.RECEIVED, sent_at=utc_now(), received_at=utc_now(),
            created_at=utc_now(), updated_at=utc_now(),
        )
        svc.ctx.messages.add(plain)
        await main.handle_event(MessageChanged(message=plain, is_new=True))
        assert g2.id not in main._notice_counts

        mention2 = plain.model_copy(update={"id": svc.ctx.ids.next_id(), "uuid": new_message_uuid(),
                                            "mentions": [svc.me.uuid]})
        svc.ctx.messages.add(mention2)
        await main.handle_event(MessageChanged(message=mention2, is_new=True))
        assert g2.id in main._notice_counts
        main._notify_messages(g2.id)
        assert alerts and alerts[-1][0] == "bell"


async def test_file_picker_clipboard_cancel_and_hidden_group_files(tmp_path, monkeypatch):
    app, svc = setup(tmp_path)
    sent_files: list[Path] = []

    async def fake_send_file(_session_id: int, path: Path):
        sent_files.append(path)

    monkeypatch.setattr(svc.files, "send_file", fake_send_file)
    sample = tmp_path / "clip.png"
    sample.write_bytes(b"fake-png")
    monkeypatch.setattr("termi_smart_chat.tui.screens.main.grab_clipboard_upload", lambda _tmp: sample)
    monkeypatch.setattr("termi_smart_chat.tui.screens.dialogs.grab_clipboard_upload", lambda _tmp: sample)

    async with app.run_test(size=(150, 44)) as pilot:
        await pilot.pause()
        main = app.main_screen

        # Group hides file button & omits Shared Files in InfoPanel.
        group = await svc.groups.create(None, "No Group Files", None)
        await main.open_session(group)
        await pilot.pause()
        assert main.query_one("#btn-file").has_class("-hidden")
        info_labels = [str(lbl.render()) for lbl in main.info_panel.query(Label)]
        assert not any("共享文件" in text or "Shared Files" in text for text in info_labels)

        # Direct session with PSK: clipboard paste shortcut + FilePickerDialog + active transfer cancel button.
        now = utc_now()
        peer = svc.ctx.users.save(User(
            id=svc.ctx.ids.next_id(), uuid=new_uuid4(), type=UserType.CONTACT, name="Dave",
            broker="local", inbox_topic="tsc/u/dave/inbox", x25519_public=b"\x01" * 32,
            ed25519_public=b"\x02" * 32, created_at=now, updated_at=now,
        ))
        direct = svc.chat.get_or_create_direct(peer)
        svc.ctx.keystore.set_psk(direct.uuid, b"\x22" * 32)
        direct.psk_enabled = True
        svc.ctx.sessions.save(direct)

        # Active transfer renders cancel button in FileCard.
        fmsg = Message(
            id=svc.ctx.ids.next_id(), uuid=new_message_uuid(), session_id=direct.id,
            sender_user_id=svc.me.id, type=MessageType.FILE, content="sending.bin",
            status=MessageStatus.SENDING, sent_at=now, created_at=now, updated_at=now,
        )
        svc.ctx.messages.add(fmsg)
        svc.ctx.transfers.save(FileTransfer(
            id=svc.ctx.ids.next_id(), uuid=new_uuid4(), message_id=fmsg.id,
            direction=TransferDirection.SEND, file_name="sending.bin", size_bytes=1024, sha256="ab",
            chunk_size=512, chunk_count=2, done_chunks=1, local_path=str(sample),
            status=TransferStatus.SENDING, created_at=now, updated_at=now,
        ))
        await main.open_session(direct)
        await pilot.pause()
        assert not main.query_one("#btn-file").has_class("-hidden")
        card = main.chat_view.query_one(FileCard)
        assert not card.query_one(".file-cancel", Button).has_class("-hidden")

        # Clipboard paste shortcut prompts & sends.
        await pilot.press("alt+v")
        await pilot.pause()
        assert isinstance(app.screen, ConfirmDialog)
        await pilot.click("#ok")
        await pilot.pause()
        assert sent_files == [sample]

        # Upload button opens FilePickerDialog and clipboard button picks file.
        await pilot.click("#btn-file")
        await pilot.pause()
        assert isinstance(app.screen, FilePickerDialog)
        await pilot.click("#picker-paste-img")
        await pilot.pause()
        assert sent_files == [sample, sample]


async def test_login_populates_sidebar_immediately_without_manual_refresh(tmp_path):
    """登录后无需手动刷新或切换语言，侧栏消息/联系人/群组/机器人列表应立即展示。"""
    home = tmp_path / "login_init"
    (home / "config").mkdir(parents=True)
    (home / "config" / "config.yaml").write_text(
        config_with_bots("http://127.0.0.1:9/v1", {"Test Bot": "fake"}), encoding="utf-8"
    )
    ctx = build_context(home)
    me = ctx.auth.register("alice", "secret-alice")
    now = utc_now()
    peer = ctx.users.save(User(
        id=ctx.ids.next_id(), uuid=new_uuid4(), type=UserType.CONTACT, name="Bob",
        broker="local", inbox_topic="tsc/u/bob/inbox", x25519_public=b"\x01" * 32,
        ed25519_public=b"\x02" * 32, created_at=now, updated_at=now,
    ))
    seed_svc = build_services(ctx, me, type("NullSink", (), {"emit": lambda self, _e: None})())
    direct = seed_svc.chat.get_or_create_direct(peer)
    message(seed_svc, direct, "hi alice", sender=peer.id, at=now)
    await seed_svc.groups.create(None, "Alpha Group", None)

    def make_factory(user, sink):
        svc = build_services(ctx, user, sink)

        async def noop_start() -> None:
            return None

        svc.start = noop_start
        return svc

    app = TermiChatApp(ctx, make_factory)
    async with app.run_test(size=(150, 44)) as pilot:
        await pilot.pause()
        assert isinstance(app.screen, LoginScreen)
        app.screen.query_one("#login-password", Input).value = "secret-alice"
        await pilot.click("#login-submit")
        await pilot.pause(0.3)

        main = app.main_screen
        assert main is not None and app.screen is main
        recent_names = {e.data.name for e in main.query_one("#recent-list").query(SessionEntry)}
        assert recent_names == {"Bob", "Alpha Group", "Test Bot"}
        assert len(list(main.query_one("#contact-list").query(SessionEntry))) == 1
        assert len(list(main.query_one("#group-list").query(SessionEntry))) == 1
        assert len(list(main.query_one("#bot-list").query(SessionEntry))) == 1
        assert "1" in str(main.query_one("#contacts-title", Label).render())
        assert "1" in str(main.query_one("#groups-title", Label).render())
        assert "1" in str(main.query_one("#bots-title", Label).render())
        assert str(main.header.query_one("#total-unread", Label).render()) == "(1)"


async def test_sidebar_dividers_chat_tail_spacing_and_top_left_settings_menu(tmp_path):
    """校验消息 Tab 分割线间隔、AI/单聊底部留白以及左上角标题旁 ⬇ 设置菜单入口。"""
    app, svc = setup_live(tmp_path)
    now = utc_now()
    peer = svc.ctx.users.save(User(
        id=svc.ctx.ids.next_id(), uuid=new_uuid4(), type=UserType.CONTACT, name="Eve",
        broker="local", inbox_topic="tsc/u/eve/inbox", x25519_public=b"\x01" * 32,
        ed25519_public=b"\x02" * 32, created_at=now, updated_at=now,
    ))
    direct = svc.chat.get_or_create_direct(peer)
    await svc.groups.create(None, "Design Group", None)

    async with app.run_test(size=(150, 36), notifications=True) as pilot:
        await pilot.pause(0.2)
        main = app.main_screen

        # 1. 左侧消息 Tab 每条会话带底部分割线（高度 >= 2），项与项之间清晰隔开。
        recent_entries = list(main.query_one("#recent-list").query(SessionEntry))
        assert len(recent_entries) >= 2
        assert all(entry.region.height >= 2 for entry in recent_entries)
        assert recent_entries[1].region.y >= recent_entries[0].region.y + 2

        # 2. AI Bot 与单聊滚动到底部时，末条消息与输入框之间保留底部留白（>= 2 行）。
        ai_session = svc.bots.open_private("Test Bot")
        for idx in range(20):
            message(svc, ai_session, f"AI line {idx}")
        await main.open_session(ai_session)
        await pilot.pause(0.3)
        composer_row = main.query_one("#composer-row")
        last_ai_view = main.query_one("#message-list").query(MessageView).last()
        assert composer_row.region.y - last_ai_view.region.bottom >= 2

        for idx in range(20):
            message(svc, direct, f"Direct line {idx}", sender=peer.id)
        await main.open_session(direct)
        await pilot.pause(0.3)
        last_direct_view = main.query_one("#message-list").query(MessageView).last()
        assert composer_row.region.y - last_direct_view.region.bottom >= 2

        # 3. 终端设置菜单是左上角统一的 [Termi Smart Chat ▼] 按钮，点击整体即可弹出设置菜单。
        menu_btn = main.header.query_one("#user-menu", Button)
        mqtt_btn = main.header.query_one("#mqtt-status", Button)
        theme_sel = main.header.query_one("#theme-select")
        assert str(menu_btn.label) == f"{t('app.title')} ▼"
        assert menu_btn.region.x <= 2
        assert menu_btn.region.right <= mqtt_btn.region.x < theme_sel.region.x

        await pilot.click("#user-menu")
        await pilot.pause()
        assert isinstance(app.screen, SelectDialog)
        await pilot.press("escape")
        await pilot.pause()

        # 4. 弹出新消息 Toast 紧贴屏幕右侧、保留原始方框高度且中文内容完整无残缺。
        notice_text = "测试联系人张三：3 条新消息"
        app.notify(notice_text)
        await pilot.pause(0.15)
        rack = app.screen.get_child_by_type(ToastRack)
        toasts = [child for holder in rack.children for child in holder.children if isinstance(child, Toast)]
        assert toasts
        toast = toasts[-1]
        assert 36 <= toast.region.width <= 44 and toast.region.height >= 3
        assert toast.region.right == app.size.width
        strips = list(app.screen._compositor.render_strips())
        rendered_toast = "\n".join(
            "".join(seg.text for seg in strips[y])
            for y in range(toast.region.y, toast.region.bottom)
        )
        assert notice_text in rendered_toast

        # 窄屏下按钮紧凑折叠为 ▼，依然保留在左上角且可点击。
        await pilot.resize_terminal(80, 24)
        await pilot.pause()
        assert str(menu_btn.label) == "▼"
        assert menu_btn.region.right <= mqtt_btn.region.x < theme_sel.region.x


async def test_file_picker_os_drive_selector_and_file_sizes(tmp_path):
    """Windows 下提供磁盘切换器，Linux/macOS 维持现状；目录树仅为文件显示大小（非文件夹）。"""
    drive_a = tmp_path / "drive_a"
    drive_b = tmp_path / "drive_b"
    sub_dir = drive_a / "docs"
    sub_dir.mkdir(parents=True)
    drive_b.mkdir(parents=True)
    sample_file = drive_a / "report.bin"
    sample_file.write_bytes(b"x" * 2048)

    app, _svc = setup(tmp_path / "app_win")
    async with app.run_test(size=(130, 40)) as pilot:
        await pilot.pause()

        # Windows 模式：展示磁盘下拉选择框并可切换根目录，同时目录树仅为文件呈现大小。
        win_dialog = FilePickerDialog(drive_a, tmp_path, platform_name="win32", drives=[drive_a, drive_b])
        app.push_screen(win_dialog)
        await pilot.pause(0.3)
        drive_sel = win_dialog.query_one("#picker-drive", Select)
        expected_initial = drive_a.anchor or str(drive_a)
        assert drive_sel.value == expected_initial

        tree = win_dialog.query_one("#picker-tree", SizedDirectoryTree)
        file_node = next(c for c in tree.root.children if c.data and c.data.path == sample_file)
        dir_node = next(c for c in tree.root.children if c.data and c.data.path == sub_dir)
        file_label = tree.render_label(file_node, tree.rich_style, tree.rich_style).plain
        dir_label = tree.render_label(dir_node, tree.rich_style, tree.rich_style).plain
        assert "2.0 KB" in file_label
        assert "KB" not in dir_label and "B)" not in dir_label

        # 切换磁盘后树根目录和当前路径提示同步更新。
        drive_sel.value = str(drive_b)
        await pilot.pause(0.2)
        assert win_dialog.current_dir == drive_b
        assert str(win_dialog.query_one("#picker-dir-label", Label).render()) == str(drive_b)

        # 输入框直接输入目录并回车，自动进入该目录。
        path_input = win_dialog.query_one("#picker-path", Input)
        path_input.value = str(sub_dir)
        await pilot.press("enter")
        await pilot.pause(0.2)
        assert win_dialog.current_dir == sub_dir
        await pilot.press("escape")
        await pilot.pause()

        # Linux / macOS 模式：不显示 Windows 磁盘下拉框。
        for posix_os in ("linux", "darwin"):
            posix_dialog = FilePickerDialog(drive_a, tmp_path, platform_name=posix_os)
            app.push_screen(posix_dialog)
            await pilot.pause(0.2)
            assert not list(posix_dialog.query("#picker-drive"))
            await pilot.press("escape")
            await pilot.pause()


async def test_tui_delete_contact_and_readonly_direct_actions(tmp_path, monkeypatch):
    """校验单聊右侧删除联系人、被删后的只读展示以及手动清除本地只读会话流程。"""
    app, svc = setup_live(tmp_path)
    deleted_ids: list[int] = []

    async def fake_delete_contact(user_id: int) -> None:
        deleted_ids.append(user_id)
        user = svc.ctx.users.get(user_id)
        session = svc.ctx.sessions.get_by_uuid(
            direct_session_uuid(svc.me.uuid, user.uuid)
        )
        if session is not None:
            svc.ctx.sessions.delete(session.id)
        user.type = UserType.PEER
        svc.ctx.users.save(user)

    from termi_smart_chat.model.sessions import SessionStatus
    from termi_smart_chat.util.topics import direct_session_uuid

    monkeypatch.setattr(svc.contacts, "delete_contact", fake_delete_contact)

    now = utc_now()
    peer_active = svc.ctx.users.save(User(
        id=svc.ctx.ids.next_id(), uuid=new_uuid4(), type=UserType.CONTACT, name="Frank",
        broker="local", inbox_topic="tsc/u/frank/inbox", x25519_public=b"\x01" * 32,
        ed25519_public=b"\x02" * 32, created_at=now, updated_at=now,
    ))
    active_sess = svc.chat.get_or_create_direct(peer_active)
    message(svc, active_sess, "hi frank", sender=peer_active.id)

    peer_removed = svc.ctx.users.save(User(
        id=svc.ctx.ids.next_id(), uuid=new_uuid4(), type=UserType.PEER, name="Grace",
        broker="local", inbox_topic="tsc/u/grace/inbox", x25519_public=b"\x03" * 32,
        ed25519_public=b"\x04" * 32, created_at=now, updated_at=now,
    ))
    readonly_sess = svc.chat.get_or_create_direct(peer_removed)
    readonly_sess.status = SessionStatus.LEFT
    svc.ctx.sessions.save(readonly_sess)
    svc.chat.add_system_message(readonly_sess.id, "system.contact_deleted_by_peer", name="Grace")

    async with app.run_test(size=(150, 44)) as pilot:
        await pilot.pause(0.2)
        main = app.main_screen

        # 1. 主动删除联系人：点击右侧「删除联系人」并确认后，移出侧栏并清空当前视图。
        await main.open_session(active_sess)
        await pilot.pause(0.2)
        assert main.info_panel.query("#btn-delete-contact")
        await pilot.click("#btn-delete-contact")
        await pilot.pause()
        assert isinstance(app.screen, ConfirmDialog)
        await pilot.click("#ok")
        await pilot.pause(0.2)
        assert deleted_ids == [peer_active.id]
        assert main.current is None
        assert not any(e.data.name == "Frank" for e in main.query_one("#recent-list").query(SessionEntry))
        assert not any(e.data.name == "Frank" for e in main.query_one("#contact-list").query(SessionEntry))

        # 2. 被动方只读会话：不出现在通讯录，出现在「消息」Tab 并标明只读；右侧提供重加与删除本地会话。
        assert not any(e.data.name == "Grace" for e in main.query_one("#contact-list").query(SessionEntry))
        grace_entry = next(e for e in main.query_one("#recent-list").query(SessionEntry) if e.data.name == "Grace")
        assert t("chat.readonly") in grace_entry.data.extra

        await main.open_session(readonly_sess)
        await pilot.pause(0.2)
        assert main.query_one(Composer).read_only is True
        assert main.info_panel.query("#btn-readd-contact")
        assert main.info_panel.query("#btn-delete-direct-session")
        assert not main.info_panel.query("#btn-psk")

        await pilot.click("#btn-delete-direct-session")
        await pilot.pause()
        assert isinstance(app.screen, ConfirmDialog)
        await pilot.click("#ok")
        await pilot.pause(0.2)
        assert svc.ctx.sessions.get(readonly_sess.id) is None
        assert main.current is None
        assert not any(e.data.name == "Grace" for e in main.query_one("#recent-list").query(SessionEntry))

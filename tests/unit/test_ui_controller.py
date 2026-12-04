"""M3: 框架无关 ui/ 层纯无头单元测试（零 Textual 依赖，直接验证 PySide6 可复用性）。"""

from yaml import safe_load

from termi_smart_chat.config.bootstrap import save_raw_config
from termi_smart_chat.config.secrets import is_keystore_ref
from termi_smart_chat.main import build_context, build_services
from termi_smart_chat.model.events import AIProgressChanged, MessageChanged, Notice, PendingRequestsChanged
from termi_smart_chat.model.message import Message, MessageStatus, MessageType
from termi_smart_chat.model.user_meta import User, UserType
from termi_smart_chat.ui.commands import CompactCommand, parse_ai_command
from termi_smart_chat.ui.config_controller import ConfigEditorController, build_bot_payload, build_broker_payload
from termi_smart_chat.ui.controller import WorkspaceController
from termi_smart_chat.ui.formatting import badge, format_size, truncate_text
from termi_smart_chat.ui.lifecycle import AppSessionLifecycle
from termi_smart_chat.ui.viewmodels import AISessionView, DirectSessionView, GroupSessionView
from termi_smart_chat.util.id_generator import new_message_uuid, new_uuid4
from termi_smart_chat.util.time import utc_now
from tests.ai.helpers import config_with_bots, make_services
from tests.support import CollectSink


def test_parse_ai_command_and_formatting():
    assert parse_ai_command("/compact") == CompactCommand(instruction=None)
    assert parse_ai_command("  /COMPACT   keep DB schema  ") == CompactCommand(instruction="keep DB schema")
    assert parse_ai_command("please /compact") is None
    assert parse_ai_command("/compact_other") is None
    assert badge(0) == "" and badge(5) == "(5)" and badge(120) == "(99+)"
    assert format_size(512) == "512 B" and format_size(2048) == "2.0 KB"
    assert truncate_text("hello   world\nagain", 10) == "hello wor…"


async def test_workspace_controller_viewmodels_and_event_effects(tmp_path):
    svc = make_services(tmp_path, "http://127.0.0.1:9/v1", {"Headless Bot": "fake"})
    try:
        ctrl = WorkspaceController(svc, svc.bots)
        sidebar = ctrl.build_sidebar_state()
        assert len(sidebar.bots) == 1 and sidebar.bots[0].name == "Headless Bot"

        ai_session = ctrl.resolve_entry_session(sidebar.bots[0])
        assert ai_session is not None
        ctrl.select_session(ai_session)
        ai_view = ctrl.build_session_view(ai_session)
        assert isinstance(ai_view, AISessionView)
        assert ai_view.bot_name == "Headless Bot"
        assert ai_view.context_stats is not None

        # Event routing returns declarative UiEffects without touching any UI toolkit.
        eff_phase = ctrl.process_event(
            AIProgressChanged(session_id=ai_session.id, phase="compacting"),
            viewing_current_bottom=True,
        )
        assert eff_phase.ai_phase_changed is True
        assert ctrl.ai_phase() == "compacting"

        # Direct & Group ViewModels work completely headlessly.
        now = utc_now()
        peer = svc.ctx.users.save(User(
            id=svc.ctx.ids.next_id(), uuid=new_uuid4(), type=UserType.CONTACT, name="Bob",
            broker="local", inbox_topic="tsc/u/bob/inbox", x25519_public=b"\x01" * 32,
            ed25519_public=b"\x02" * 32, created_at=now, updated_at=now,
        ))
        direct = svc.chat.get_or_create_direct(peer)
        direct_view = ctrl.build_session_view(direct)
        assert isinstance(direct_view, DirectSessionView)
        assert direct_view.psk.state == "unset" and direct_view.readonly is True

        group = await svc.groups.create(None, "Headless Group", "desc")
        group_view = ctrl.build_session_view(group)
        assert isinstance(group_view, GroupSessionView)
        assert group_view.is_local_ai_group is True and group_view.readonly is False

        # Group AI progress tracks concurrent bots and prioritizes tool-calling phases cleanly.
        ctrl.select_session(group)
        eff_g1 = ctrl.process_event(
            AIProgressChanged(session_id=group.id, phase="thinking", bot_name="BotA"),
            viewing_current_bottom=True,
        )
        assert eff_g1.ai_phase_changed is True
        assert ctrl.ai_phase() == "thinking"
        assert ctrl.ai_progress_detail() == ("thinking", "BotA")

        ctrl.process_event(
            AIProgressChanged(session_id=group.id, phase="searching", bot_name="BotB"),
            viewing_current_bottom=True,
        )
        assert ctrl.ai_progress_detail() == ("searching", "BotB")

        # When BotB finishes, BotA's active phase remains visible until BotA also becomes idle.
        ctrl.process_event(
            AIProgressChanged(session_id=group.id, phase="idle", bot_name="BotB"),
            viewing_current_bottom=True,
        )
        assert ctrl.ai_progress_detail() == ("thinking", "BotA")

        ctrl.process_event(
            AIProgressChanged(session_id=group.id, phase="idle", bot_name="BotA"),
            viewing_current_bottom=True,
        )
        assert ctrl.ai_progress_detail() == ("idle", None)
        ctrl.select_session(ai_session)

        # Background unread message triggers notice scheduling when not viewing that session.
        incoming = Message(
            id=svc.ctx.ids.next_id(), uuid=new_message_uuid(), session_id=direct.id,
            sender_user_id=peer.id, type=MessageType.TEXT, content="ping",
            status=MessageStatus.RECEIVED, sent_at=now, received_at=now, created_at=now, updated_at=now,
        )
        svc.ctx.messages.add(incoming)
        eff_msg = ctrl.process_event(MessageChanged(message=incoming, is_new=True), viewing_current_bottom=True)
        assert eff_msg.refresh_lists is True
        assert eff_msg.schedule_notice_session_id == direct.id
        drained = ctrl.drain_message_notice(direct.id)
        assert drained is not None and "Bob" in drained[0]

        eff_notice = ctrl.process_event(Notice(key="notice.copied"), viewing_current_bottom=True)
        assert len(eff_notice.notices) == 1
        eff_req = ctrl.process_event(PendingRequestsChanged(requests=[]), viewing_current_bottom=True)
        assert eff_req.pending_count == 0
    finally:
        await svc.bots.close()
        await svc.journal.close()
        svc.ctx.users._engine.dispose()


async def test_config_editor_controller_and_lifecycle_headless(tmp_path):
    cfg_file = tmp_path / "config" / "config.yaml"
    save_raw_config(cfg_file, {
        "app": {"enable_keystore": False, "max_file_mb": 20},
        "brokers": [],
        "ai": {
            "bots": [build_bot_payload(
                base=None,
                raw_name="Plain Bot",
                bot_type="openai_chat",
                compatibility="generic",
                raw_base_url="http://127.0.0.1:9/v1",
                raw_model="fake",
                raw_api_key="sk-plain-123",
            )],
        },
    })
    ctx = build_context(tmp_path)
    me = ctx.auth.register("alice", "secret-pass")

    # Headless lifecycle resolves secrets and invokes redaction callback cleanly.
    resolved_secrets: list[tuple[str, ...]] = []
    lifecycle = AppSessionLifecycle(ctx)
    lifecycle.stage_secrets({"ai.bot.extra.api_key": "sk-staged-999"})
    sink = CollectSink()
    services = lifecycle.complete_login(
        me,
        lambda user, s: build_services(ctx, user, s),
        sink,
        on_secrets_resolved=resolved_secrets.append,
    )
    assert ctx.keystore.get_secret("ai.bot.extra.api_key") == "sk-staged-999"
    assert resolved_secrets and "sk-plain-123" in resolved_secrets[0]

    # Headless ConfigEditorController migrates plaintext secrets into KeyStore and validates broker payloads.
    editor = ConfigEditorController(cfg_file, keystore=ctx.keystore)
    assert editor.can_migrate() is True
    assert editor.migrate_plaintext_to_keystore() == 1
    assert editor.plaintext_secret_count() == 0
    saved_yaml = safe_load(cfg_file.read_text(encoding="utf-8"))
    assert saved_yaml["app"]["enable_keystore"] is True
    assert is_keystore_ref(saved_yaml["ai"]["bots"][0]["api_key"])
    assert "sk-plain-123" not in cfg_file.read_text(encoding="utf-8")

    broker_item = build_broker_payload(
        base=None,
        raw_name="b1",
        raw_host="mqtt.example.com",
        raw_port="8883",
        transport="tcp",
        raw_ws_path="/mqtt",
        tls=True,
        raw_ca_certs="",
        raw_username="u1",
        raw_password="p1",
        raw_client_id="",
        raw_qos=1,
    )
    editor.brokers.append(broker_item)
    outcome = editor.save(raw_notify_mode="osc", raw_max_file_mb="30", enable_keystore=True)
    assert outcome.restart_required is True
    assert outcome.max_file_mb == 30
    assert outcome.enable_keystore is True
    assert "p1" not in cfg_file.read_text(encoding="utf-8")

    await lifecycle.shutdown()
    ctx.users._engine.dispose()

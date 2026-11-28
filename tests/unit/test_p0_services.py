"""P0-1 ~ P0-6 与 P1-1 领域服务、迁移及工具模块单元测试。"""

from contextlib import closing
from datetime import timedelta
import sqlite3

import pytest

from termi_smart_chat.model.events import MessageDeleted
from termi_smart_chat.model.exception import DomainError
from termi_smart_chat.model.message import Message, MessageStatus, MessageType
from termi_smart_chat.model.sessions import BotPermission, NotifyMode, SessionType
from termi_smart_chat.repository.sqlite_repository import SqliteMessageRepository, SqliteSessionRepository, create_sqlite_engine
from termi_smart_chat.tui.sidebar_builder import should_notify_message, sort_recent_entries
from termi_smart_chat.tui.widgets.session_list import EntryData
from termi_smart_chat.util.clipboard_image import parse_dropped_paths
from termi_smart_chat.util.id_generator import new_message_uuid, new_uuid4
from termi_smart_chat.util.open_path import validate_external_url
from termi_smart_chat.util.terminal_notify import build_osc9, notify_terminal
from termi_smart_chat.util.time import utc_now
from tests.ai.fake_llm import FakeLLM
from tests.ai.helpers import config_with_bots, make_services
from tests.support import make_client


PURE_AI_CONFIG = """
brokers: []
ai:
  context_messages: 20
  timeout_seconds: 5
  bots:
    - name: Local Bot
      type: openai_chat
      base_url: {base_url}
      model: fast
      api_key: sk-test-key
"""


async def test_local_ai_group_works_without_broker_and_upgrades(tmp_path):
    with FakeLLM() as llm:
        svc = make_client(tmp_path, "alice", PURE_AI_CONFIG.format(base_url=llm.base_url))
        group = await svc.groups.create(None, "AI Brainstorm", "Local only")
        assert group.is_local_ai_group
        assert group.broker is None
        assert not group.psk_enabled

        # Local AI group refuses human invite until bound to a broker.
        with pytest.raises(DomainError) as exc:
            svc.groups.export_invite(group.id)
        assert exc.value.error_code == "error.group_requires_broker"

        # Add local bot and converse without PSK or broker.
        bot_user = await svc.groups.request_bot_join(group.id, "Local Bot")
        await svc.groups.set_bot(group.id, bot_user.id, BotPermission(read_history=True, allowed_members=[svc.me.uuid]))
        sent = await svc.chat.send_text(group.id, "@Local Bot hi", mentions=[bot_user.uuid])
        assert sent.status == MessageStatus.SENT

        # Wait briefly for LocalBotService group task to deliver locally.
        import asyncio
        for _ in range(40):
            msgs = svc.chat.list_messages(group.id)
            if any(m.sender_user_id == bot_user.id and m.status == MessageStatus.RECEIVED for m in msgs):
                break
            await asyncio.sleep(0.05)
        msgs = svc.chat.list_messages(group.id)
        bot_reply = next(m for m in msgs if m.sender_user_id == bot_user.id)
        assert bot_reply.reply_to_uuid == sent.uuid
        assert bot_reply.status == MessageStatus.RECEIVED

    # With a broker configured, bind_broker upgrades the local AI group to E2EE + mandatory PSK.
    svc2 = make_services(tmp_path / "with-broker", "http://127.0.0.1:9/v1", {"Test Bot": "fake"})
    local_group = await svc2.groups.create(None, "Upgradeable", None)
    upgraded = await svc2.groups.bind_broker(local_group.id, "local")
    assert not upgraded.is_local_ai_group
    assert upgraded.broker == "local"
    assert upgraded.key_version == 1
    assert not upgraded.psk_enabled
    with pytest.raises(DomainError) as exc2:
        await svc2.chat.send_text(upgraded.id, "blocked until psk")
    assert exc2.value.error_code == "error.psk_required"


def test_v2_to_v3_migration_and_session_activity_and_local_delete(tmp_path):
    db_file = tmp_path / "chat.db"
    engine = create_sqlite_engine(db_file)
    with engine.begin() as conn:
        conn.exec_driver_sql("INSERT INTO app_user (id, uuid, type, name) VALUES (1, 'me-uuid', 'local', 'Me')")
        conn.exec_driver_sql("INSERT INTO app_user (id, uuid, type, name) VALUES (2, 'bob-uuid', 'contact', 'Bob')")
        conn.exec_driver_sql("INSERT INTO session (id, uuid, type, status, owner_user_id, name) "
                             "VALUES (10, 'g1', 'group', 'active', 1, 'Team')")
        conn.exec_driver_sql("ALTER TABLE session DROP COLUMN pinned")
        conn.exec_driver_sql("ALTER TABLE session DROP COLUMN notify_mode")
        conn.exec_driver_sql("PRAGMA user_version=2")
    engine.dispose()

    upgraded = create_sqlite_engine(db_file)
    try:
        sessions = SqliteSessionRepository(upgraded)
        messages = SqliteMessageRepository(upgraded)
        group = sessions.get(10)
        assert group is not None and group.pinned is False and group.notify_mode == NotifyMode.ALL

        t1 = utc_now() - timedelta(minutes=5)
        t2 = utc_now()
        m1 = Message(id=101, uuid=new_message_uuid(), session_id=10, sender_user_id=2, type=MessageType.TEXT,
                     content="first", status=MessageStatus.RECEIVED, sent_at=t1, received_at=t1, created_at=t1, updated_at=t1)
        m2 = Message(id=102, uuid=new_message_uuid(), session_id=10, sender_user_id=2, type=MessageType.TEXT,
                     content="@Me check", mentions=["me-uuid"], status=MessageStatus.RECEIVED,
                     sent_at=t2, received_at=t2, created_at=t2, updated_at=t2)
        messages.add(m1)
        messages.add(m2)

        summary = messages.session_activity(1, "me-uuid")
        assert summary[10].unread_count == 2
        assert summary[10].unread_mentions == 1
        assert summary[10].last_message_at == t2

        assert messages.delete(102) is True
        assert messages.get(102) is None
        summary2 = messages.session_activity(1, "me-uuid")
        assert summary2[10].unread_count == 1
        assert summary2[10].unread_mentions == 0
        assert summary2[10].last_message_at == t1

        # list_until retrieves window containing target id.
        window = messages.list_until(10, 101, min_limit=1)
        assert [m.id for m in window] == [101]
    finally:
        upgraded.dispose()

    backups = list((tmp_path / "backups").glob("chat-*.db"))
    assert len(backups) == 1
    with closing(sqlite3.connect(backups[0])) as copy:
        assert copy.execute("PRAGMA user_version").fetchone() == (2,)


def test_pin_notify_rules_and_sorting(tmp_path):
    svc = make_services(tmp_path, "http://127.0.0.1:9/v1", {"Test Bot": "fake"})
    session = svc.bots.open_private("Test Bot")
    svc.chat.set_pinned(session.id, True)
    svc.chat.set_notify_mode(session.id, NotifyMode.MUTE)
    reloaded = svc.ctx.sessions.get(session.id)
    assert reloaded.pinned is True and reloaded.notify_mode == NotifyMode.MUTE

    now = utc_now()
    m = Message(id=svc.ctx.ids.next_id(), uuid=new_message_uuid(), session_id=session.id,
                sender_user_id=svc.me.id, type=MessageType.TEXT, content="delete me",
                status=MessageStatus.SENT, sent_at=now, created_at=now, updated_at=now)
    svc.ctx.messages.add(m)
    svc.chat.delete_local_message(m.id)
    assert any(isinstance(ev, MessageDeleted) and ev.message_id == m.id for ev in svc.sink.events)

    # Group notify modes: ALL / MENTIONS / MUTE.
    group = reloaded.model_copy(update={"type": SessionType.GROUP, "notify_mode": NotifyMode.MENTIONS})
    plain = m.model_copy(update={"sender_user_id": 999, "mentions": []})
    mention = m.model_copy(update={"sender_user_id": 999, "mentions": [svc.me.uuid]})
    assert should_notify_message(group, plain, svc.me.id, svc.me.uuid) == (False, False)
    assert should_notify_message(group, mention, svc.me.id, svc.me.uuid) == (True, True)
    muted = group.model_copy(update={"notify_mode": NotifyMode.MUTE})
    assert should_notify_message(muted, mention, svc.me.id, svc.me.uuid) == (False, True)

    older = EntryData("group", "1", "Older Pinned", pinned=True, last_activity=now - timedelta(hours=2))
    newer = EntryData("group", "2", "Newer Normal", pinned=False, last_activity=now)
    oldest = EntryData("group", "3", "Oldest Normal", pinned=False, last_activity=now - timedelta(hours=5))
    assert [e.ref for e in sort_recent_entries([oldest, newer, older])] == ["1", "2", "3"]


def test_url_validation_drop_parser_and_terminal_notify(tmp_path):
    assert validate_external_url("https://example.com/docs?a=1") == "https://example.com/docs?a=1"
    assert validate_external_url("http://localhost:8080/x") == "http://localhost:8080/x"
    for bad in ("javascript:alert(1)", "file:///etc/passwd", "ftp://example.com", "https://bad\nurl.com", ""):
        assert validate_external_url(bad) is None

    f1 = tmp_path / "photo 1.png"
    f1.write_bytes(b"png")
    assert parse_dropped_paths(f'"{f1}"') == [f1.resolve()]
    assert parse_dropped_paths(f"& '{f1}'") == [f1.resolve()]
    assert parse_dropped_paths("just normal text") == []
    assert parse_dropped_paths("https://example.com/a.png") == []

    seq = build_osc9("Termi;App", "Alice\x07\nmentioned you")
    assert seq.startswith("\x1b]9;") and seq.endswith("\x07")
    assert "\n" not in seq and seq.count(";") == 1

    calls: list[str] = []

    class FakeDriver:
        def write(self, data: str) -> None:
            calls.append(f"osc:{data}")

    class FakeApp:
        _driver = FakeDriver()

        def bell(self) -> None:
            calls.append("bell")

    notify_terminal(FakeApp(), "none", "t", "b")
    assert calls == []
    notify_terminal(FakeApp(), "both", "t", "b")
    assert calls[0] == "bell" and calls[1].startswith("osc:\x1b]9;")


def test_filesystem_helpers(tmp_path):
    from termi_smart_chat.util.filesystem import is_windows_platform, list_windows_drives, safe_file_size

    assert is_windows_platform("win32") is True
    assert is_windows_platform("linux") is False
    assert is_windows_platform("darwin") is False

    sample = tmp_path / "demo.dat"
    sample.write_bytes(b"12345")
    assert safe_file_size(sample) == 5
    assert safe_file_size(tmp_path) is None
    assert safe_file_size(tmp_path / "missing.dat") is None

    if is_windows_platform():
        drives = list_windows_drives()
        assert drives and all(d.is_dir() for d in drives)

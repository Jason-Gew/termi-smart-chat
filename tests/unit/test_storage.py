"""用户、会话、消息和接收日志的存储与查询。"""
import base64
import sqlite3
from contextlib import closing
from datetime import datetime, timedelta
from pathlib import Path

import pytest

from termi_smart_chat.model.exception import AuthError, DomainError
from termi_smart_chat.model.journal import JournalState, JournalStateType
from termi_smart_chat.model.message import IncomingMessage, Message, MessageStatus, MessageType
from termi_smart_chat.model.sessions import Session, SessionStatus, SessionType
from termi_smart_chat.model.user_meta import User, UserType
from termi_smart_chat.repository.sqlite_repository import SqliteMessageRepository, SqliteSessionRepository, \
    SqliteUserRepository, create_sqlite_engine
from termi_smart_chat.service.auth_service import LocalAuthService
from termi_smart_chat.service.encryption import FileKeyStore
from termi_smart_chat.service.receive_journal import JournalFullError, SqliteReceiveJournal, _record_line
from termi_smart_chat.util.id_generator import Snowflake, new_message_uuid, new_uuid4
from termi_smart_chat.util.time import format_utc, utc_now

from tests.support import make_client

ROOT = Path(__file__).resolve().parents[2]


def _table_schema(conn, table):
    def normalize(sql):
        return "".join((sql or "").split()).strip("()").replace('"', '')

    # INTEGER PRIMARY KEY is non-null in practice even when NOT NULL is omitted.
    columns = [(r[1], r[2], bool(r[3] or r[5]), normalize(r[4]), r[5])
               for r in conn.execute(f"PRAGMA table_info({table})")]
    foreign_keys = sorted(r[2:] for r in conn.execute(f"PRAGMA foreign_key_list({table})"))
    indexes = []
    for index in conn.execute(f"PRAGMA index_list({table})"):
        name = index[1]
        columns_in_index = tuple(r[2] for r in conn.execute(f"PRAGMA index_info('{name}')"))
        sql = conn.execute("SELECT sql FROM sqlite_master WHERE type='index' AND name=?", (name,)).fetchone()[0]
        indexes.append((index[2], columns_in_index, normalize(sql)))
    return columns, foreign_keys, sorted(indexes)


def _ddl_schema(sql):
    with closing(sqlite3.connect(":memory:")) as conn:
        conn.executescript(sql)
        tables = [r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")]
        return {t: _table_schema(conn, t) for t in tables}


def test_tables_match_ddl(tmp_path):
    engine = create_sqlite_engine(tmp_path / "chat.db")
    expected = _ddl_schema((ROOT / "doc" / "tables.sql").read_text(encoding="utf-8"))
    conn = sqlite3.connect(tmp_path / "chat.db")
    from termi_smart_chat.repository.journal_tables import create_journal_engine
    journal = create_journal_engine(tmp_path / "journal.db")
    journal_conn = sqlite3.connect(tmp_path / "journal.db")
    chat_tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    journal_tables = {r[0] for r in journal_conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    assert chat_tables == expected.keys() - {"receive_journal"}
    assert journal_tables == {"receive_journal"}
    actual = {t: _table_schema(journal_conn if t == "receive_journal" else conn, t) for t in expected}
    assert actual == expected
    assert conn.execute("PRAGMA user_version").fetchone() == (3,)
    assert journal_conn.execute("PRAGMA user_version").fetchone() == (1,)
    assert not (tmp_path / "backups").exists()
    conn.close()
    journal_conn.close()
    journal.dispose()
    engine.dispose()


def test_repository_and_auth(tmp_path):
    engine = create_sqlite_engine(tmp_path / "chat.db")
    users = SqliteUserRepository(engine)
    ks = FileKeyStore(tmp_path / "key")
    auth = LocalAuthService(users, ks, Snowflake(0))
    with pytest.raises(AuthError):
        auth.register("alice", "12345")
    with pytest.raises(AuthError):
        auth.register("alice", "secret1", "secret1")
    with pytest.raises(AuthError):
        auth.register("alice", "secret1", "x" * 65)
    assert users.get_local() is None
    user = auth.register("alice", "secret1", "  pet name  ")
    assert users.get_local().uuid == user.uuid
    assert users.get_local().password_hint == "pet name"

    auth2 = LocalAuthService(users, FileKeyStore(tmp_path / "key"), Snowflake(0))
    with pytest.raises(AuthError):
        auth2.login("wrong-pass")
    assert auth2.login("secret1").uuid == user.uuid
    auth2.change_password("secret1", "secret2")
    with pytest.raises(AuthError):
        LocalAuthService(users, FileKeyStore(tmp_path / "key"), Snowflake(0)).login("secret1")
    LocalAuthService(users, FileKeyStore(tmp_path / "key"), Snowflake(0)).login("secret2")

    for path in list((tmp_path / "key").rglob("*")) + [tmp_path / "chat.db"]:
        if path.is_file():
            assert b"secret" not in path.read_bytes()

    messages = SqliteMessageRepository(engine)
    sessions = SqliteSessionRepository(engine)
    now = utc_now()
    s = sessions.save(Session(id=1, uuid="s1", type=SessionType.AI, status=SessionStatus.ACTIVE,
                              owner_user_id=user.id, created_at=now, updated_at=now))
    m = Message(id=2, uuid=new_message_uuid(), session_id=s.id, sender_user_id=user.id, type=MessageType.TEXT,
                content="hi", status=MessageStatus.SENT, sent_at=now, created_at=now, updated_at=now)
    assert messages.add(m) is True
    assert messages.add(m.model_copy(update={"id": 3})) is False
    assert messages.list_recent(s.id, 10)[0].content == "hi"
    messages.delete_by_session(s.id)
    assert messages.list_recent(s.id, 10) == []
    with pytest.raises(Exception):
        messages.add(m.model_copy(update={"id": 4, "uuid": new_message_uuid(), "sent_at": datetime.now()}))
    engine.dispose()


def test_remark_and_unread_repository(tmp_path):
    svc = make_client(tmp_path, "alice")
    now = utc_now()
    user = User(id=svc.ctx.ids.next_id(), uuid=new_uuid4(), type=UserType.CONTACT, name="bob",
                created_at=now, updated_at=now)
    svc.ctx.users.save(user)
    svc.contacts.set_remark(user.id, "  同事  ")
    assert svc.ctx.users.get(user.id).display_name == "同事"
    for invalid in ["x\ny", "x\x00", "x" * 65]:
        with pytest.raises(DomainError):
            svc.contacts.set_remark(user.id, invalid)
    svc.contacts.set_remark(user.id, " ")
    assert svc.ctx.users.get(user.id).display_name == user.name

    session = svc.chat.get_or_create_direct(user)
    for sender_id, message_type in [(svc.me.id, MessageType.TEXT), (user.id, MessageType.SYSTEM),
                                    (user.id, MessageType.TEXT)]:
        message = Message(id=svc.ctx.ids.next_id(), uuid=new_message_uuid(), session_id=session.id,
                          sender_user_id=sender_id, type=message_type, content="hello", status=MessageStatus.RECEIVED,
                          sent_at=now, received_at=now, created_at=now, updated_at=now)
        svc.ctx.messages.add(message)
    assert svc.chat.unread_count(session.id) == 1
    svc.chat.mark_read(session.id, message.id)
    assert svc.chat.unread_count(session.id) == 0


def _incoming(payload: bytes = b"{}", received_at=None) -> IncomingMessage:
    return IncomingMessage(broker="b", endpoint="h:1", generation=1, mid=5, qos=1, topic="t", payload=payload,
                           retain=False, received_at=received_at or utc_now())


def _journal(tmp_path: Path, user: str = "u1", retention: timedelta = timedelta(days=7),
             max_total_bytes: int = 1024 * 1024 * 1024) -> SqliteReceiveJournal:
    return SqliteReceiveJournal(tmp_path / "journal.db", tmp_path / "tmp", user, retention, max_total_bytes)


async def test_journal_write_recover(tmp_path):
    j = _journal(tmp_path)
    inc = _incoming()
    jid = await j.append_received(inc)
    jid2 = await j.append_received(inc)
    assert jid != jid2 and jid.isdigit() and jid2.isdigit()
    await j.append_state(jid2, JournalState(type=JournalStateType.COMPLETED))
    await j.close()
    with closing(sqlite3.connect(tmp_path / "journal.db")) as conn:
        conn.execute("PRAGMA user_version=0")

    j2 = _journal(tmp_path)
    entries = [e async for e in j2.recover()]
    assert [e.journal_id for e in entries] == [jid]
    assert entries[0].incoming.recovered and entries[0].incoming.payload == b"{}"
    backup, = (tmp_path / "backups").glob("journal-*.db")
    with closing(sqlite3.connect(backup)) as conn:
        assert conn.execute("PRAGMA user_version").fetchone() == (0,)
        assert conn.execute("SELECT payload FROM receive_journal WHERE id=?", (jid,)).fetchone() == (b"{}",)
    await j2.append_state(jid, JournalState(type=JournalStateType.WAITING_KEY, group_uuid="g", key_version=2))
    await j2.close()
    j3 = _journal(tmp_path)
    entries = [e async for e in j3.recover()]
    assert entries[0].state.type == JournalStateType.WAITING_KEY
    assert entries[0].state.group_uuid == "g" and entries[0].state.key_version == 2
    await j3.close()

    with sqlite3.connect(tmp_path / "journal.db") as conn:
        conn.execute("UPDATE receive_journal SET payload_sha256=? WHERE id=?", ("0" * 64, jid))
    j4 = _journal(tmp_path)
    assert [e async for e in j4.recover()] == []
    await j4.close()


async def test_journal_full_and_cleanup(tmp_path):
    tiny = SqliteReceiveJournal(tmp_path / "full.db", tmp_path / "tmp", "u1", timedelta(days=7), max_total_bytes=4)
    with pytest.raises(JournalFullError):
        await tiny.append_received(_incoming(b"12345"))
    await tiny.close()

    j = _journal(tmp_path)
    old = await j.append_received(_incoming(b"old", utc_now() - timedelta(days=30)))
    keep = await j.append_received(_incoming(b"new"))
    waiting = await j.append_received(_incoming(b"wait", utc_now() - timedelta(days=30)))
    await j.append_state(old, JournalState(type=JournalStateType.COMPLETED))
    await j.append_state(keep, JournalState(type=JournalStateType.REJECTED, reason="no"))
    await j.close()
    stale = format_utc(utc_now() - timedelta(days=30))
    with sqlite3.connect(tmp_path / "journal.db") as conn:
        conn.execute("UPDATE receive_journal SET received_at=?, state_at=? WHERE id=?", (stale, stale, old))
    j2 = _journal(tmp_path)
    await j2.cleanup()
    with sqlite3.connect(tmp_path / "journal.db") as conn:
        left = {row[0] for row in conn.execute("SELECT id FROM receive_journal")}
    assert left == {keep, waiting}
    await j2.close()


def _legacy_line(no: int, record_type: str, data: dict) -> bytes:
    return _record_line(no, record_type, data)


async def test_journal_imports_legacy_logs(tmp_path):
    received = utc_now() - timedelta(hours=1)
    day = tmp_path / "tmp" / "20261121"
    day.mkdir(parents=True)
    payload = base64.b64encode(b"cipher").decode("ascii")
    received_data = {
        "user_uuid": "u1", "broker": "b", "endpoint": "h:1", "topic": "t",
        "received_at": format_utc(received), "qos": 1, "retain": False, "payload": payload,
    }
    waiting = JournalState(type=JournalStateType.WAITING_KEY, group_uuid="g", key_version=3, reason="key_missing")
    good = day / "message-1.log"
    good.write_bytes(_legacy_line(1, JournalStateType.RECEIVED, received_data) + _legacy_line(
        2, waiting.type, waiting.model_dump(mode="json", exclude_none=True)) + b'{"partial":')
    other = dict(received_data, user_uuid="u2")
    (day / "message-2.log").write_bytes(_legacy_line(1, JournalStateType.RECEIVED, other))
    (day / "message-3.log").write_bytes(b"not-json\n")
    broken = _legacy_line(1, JournalStateType.RECEIVED, received_data)
    (day / "message-4.log").write_bytes(broken + b'{"v":1,"no":2}\n' + broken)

    j = _journal(tmp_path)
    entries = [e async for e in j.recover()]
    await j.close()
    assert [e.journal_id for e in entries] == ["20261121/message-1"]
    assert entries[0].incoming.payload == b"cipher"
    assert entries[0].state.type == JournalStateType.WAITING_KEY and entries[0].state.key_version == 3
    assert not good.exists() and not (day / "message-2.log").exists()
    assert (day / "message-3.bad").is_file() and (day / "message-4.bad").is_file()
    with sqlite3.connect(tmp_path / "journal.db") as conn:
        users = {row[0] for row in conn.execute("SELECT user_uuid FROM receive_journal")}
    assert users == {"u1", "u2"}

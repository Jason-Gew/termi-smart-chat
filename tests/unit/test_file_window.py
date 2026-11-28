"""点对点文件窗口、群文件拒绝和断点续传。"""
import asyncio
import sqlite3
from contextlib import closing
from types import SimpleNamespace

import pytest

from termi_smart_chat.config.mqtt_config import BrokerConfig
from termi_smart_chat.model.exception import DomainError
from termi_smart_chat.model.file_transfer import TransferDirection, TransferStatus
from termi_smart_chat.model.journal import JournalStateType
from termi_smart_chat.model.message import GROUP_TYPES, Envelope, EnvelopeType, FileAckPayload, FileChunkPayload, \
    FileCompletePayload, FilePayload, IncomingMessage, Message, MessageStatus, MessageType
from termi_smart_chat.model.sessions import Session, SessionStatus, SessionType
from termi_smart_chat.model.user_meta import User, UserType
from termi_smart_chat.repository.migrations import SchemaMigrationError
from termi_smart_chat.repository.sqlite_repository import (
    SqliteFileTransferRepository, SqliteMessageRepository, SqliteSessionRepository, SqliteUserRepository,
    create_sqlite_engine,
)
from termi_smart_chat.service.base import InboundContext
from termi_smart_chat.service.file_operation import MqttFileService, pack_chunk_bits, part_path_for, safe_file_name, \
    unpack_chunk_bits
from termi_smart_chat.util.id_generator import Snowflake, new_message_uuid, new_uuid4
from termi_smart_chat.util.time import utc_now


class _Broker:
    def __init__(self, connected: bool = True) -> None:
        self.connected = connected
        self.listeners = []

    def is_connected(self, _broker: str | None) -> bool:
        return self.connected

    def max_packet_size(self, _broker: str) -> int:
        return 1024 * 1024

    def add_connect_listener(self, listener) -> None:
        self.listeners.append(listener)


class _Messenger:
    def __init__(self, files: list) -> None:
        self.sent: list[tuple] = []
        self._files = files

    async def send_direct(self, _peer, envelope_type, payload, **_kwargs) -> None:
        self.sent.append((envelope_type, payload))
        service = self._files[0]
        if service is None or envelope_type not in (EnvelopeType.FILE, EnvelopeType.FILE_CHUNK):
            return
        file_uuid = payload.file_uuid
        if envelope_type == EnvelopeType.FILE:
            await service.handle(_ctx(service, EnvelopeType.FILE_ACK, FileAckPayload(
                file_uuid=file_uuid, received_bits=b"", credit=1), service.peer, service.session))
            return
        indexes = [item.index for kind, item in self.sent if kind == EnvelopeType.FILE_CHUNK]
        await service.handle(_ctx(service, EnvelopeType.FILE_ACK, FileAckPayload(
            file_uuid=file_uuid, received_bits=pack_chunk_bits(set(indexes), payload_count(service)),
            credit=1), service.peer, service.session))
        if len(indexes) == payload_count(service):
            await service.handle(_ctx(service, EnvelopeType.FILE_COMPLETE, FileCompletePayload(
                file_uuid=file_uuid, sha256=service.sha), service.peer, service.session))

    async def send_group(self, *_args, **_kwargs) -> None:
        raise AssertionError("group publish")


def payload_count(service: MqttFileService) -> int:
    return next(iter(service._outgoing.values())).transfer.chunk_count


class _Sink:
    def emit(self, _event) -> None:
        return None


def _ctx(service, kind, payload, sender, session) -> InboundContext:
    envelope = Envelope(
        uuid=new_message_uuid(), type=kind, session_uuid=session.uuid, sender_uuid=sender.uuid,
        sent_at=utc_now(), nonce=b"\x01" * 12, ciphertext=b"\x02", signature=b"\x03" * 64,
    )
    incoming = IncomingMessage(broker="b", endpoint="127.0.0.1:1883", generation=1, mid=1, qos=1, topic="inbox",
                               payload=b"{}", retain=False, received_at=utc_now())
    return InboundContext(journal_id=None, incoming=incoming, envelope=envelope, payload=payload, sender=sender,
                          session=session, first_received_at=utc_now())


def _world(tmp_path, *, receive_maximum: int = 20, group: bool = False):
    engine = create_sqlite_engine(None)
    ids = Snowflake(1)
    now = utc_now()
    users = SqliteUserRepository(engine)
    me = users.save(User(id=ids.next_id(), uuid=new_uuid4(), type=UserType.LOCAL, name="me", broker="b",
                         inbox_topic="tsc/u/me/inbox", created_at=now, updated_at=now))
    peer = users.save(User(id=ids.next_id(), uuid=new_uuid4(), type=UserType.CONTACT, name="peer", broker="b",
                           inbox_topic="tsc/u/peer/inbox", created_at=now, updated_at=now))
    sessions = SqliteSessionRepository(engine)
    session = sessions.save(Session(
        id=ids.next_id(), uuid=new_uuid4(), type=SessionType.GROUP if group else SessionType.DIRECT,
        status=SessionStatus.ACTIVE, broker="b", owner_user_id=me.id, peer_user_id=None if group else peer.id,
        psk_enabled=True, created_at=now, updated_at=now,
    ))
    cfg = BrokerConfig(name="b", host="127.0.0.1", port=1883, tls=False, receive_maximum=receive_maximum)
    config = SimpleNamespace(app=SimpleNamespace(max_file_mb=20), broker=lambda name: cfg if name == "b" else None)
    holder: list = [None]
    messenger = _Messenger(holder)
    files = MqttFileService(me, config, tmp_path / "files", users, sessions, SqliteMessageRepository(engine),
                            SqliteFileTransferRepository(engine), _Broker(), messenger, None, _Sink(), ids)
    holder[0] = files
    files.peer = peer
    files.session = session
    files.sha = ""
    return files, session, peer, messenger


def test_chunk_bits_round_trip():
    bits = pack_chunk_bits({0, 2, 9}, 10)
    assert unpack_chunk_bits(bits, 10) == {0, 2, 9}
    assert unpack_chunk_bits(b"", 4) == set()


def test_received_file_names_fit_windows_and_posix(tmp_path):
    assert safe_file_name("folder/CON.txt") == "_CON.txt"
    assert safe_file_name("folder\\com1.csv") == "_com1.csv"
    assert safe_file_name("COM10.csv") == "COM10.csv"
    name = safe_file_name("文" * 120 + ".txt")
    assert name.endswith(".txt") and set(name.removesuffix(".txt")) == {"文"}
    assert len(part_path_for(tmp_path / name).name.encode("utf-8")) <= 255


def test_launch_file_handles_missing_viewer(tmp_path, monkeypatch):
    path = tmp_path / "report.txt"
    path.touch()
    files, *_ = _world(tmp_path)
    transfer = SimpleNamespace(status=TransferStatus.DONE, local_path=str(path))
    monkeypatch.setattr(files._transfers, "get_by_message", lambda _: transfer)

    def missing_viewer(_path):
        raise FileNotFoundError("viewer unavailable")

    monkeypatch.setattr("termi_smart_chat.service.file_operation.open_path", missing_viewer)
    with pytest.raises(DomainError, match="error.file_open_failed"):
        files.launch_file(1)


def test_group_file_types_are_not_accepted_on_the_group_topic():
    assert EnvelopeType.FILE not in GROUP_TYPES
    assert EnvelopeType.FILE_CHUNK not in GROUP_TYPES
    assert EnvelopeType.FILE_ACK not in GROUP_TYPES


def test_receive_maximum_defaults_to_20():
    cfg = BrokerConfig(name="b", host="127.0.0.1", port=1883, tls=False)
    assert cfg.receive_maximum == 20


async def test_group_send_is_rejected(tmp_path):
    files, session, _peer, messenger = _world(tmp_path, group=True)
    path = tmp_path / "a.bin"
    path.write_bytes(b"abc")
    with pytest.raises(DomainError) as caught:
        await files.send_file(session.id, path)
    assert caught.value.error_code == "error.group_file_unsupported"
    assert messenger.sent == []
    assert files._transfers.list_resumable() == []


async def test_group_offer_does_not_create_a_part_file(tmp_path):
    files, session, peer, _messenger = _world(tmp_path, group=True)
    payload = FilePayload(file_uuid=new_uuid4(), name="a.bin", size_bytes=3, sha256="ab", chunk_size=3, chunk_count=1)
    state = await files.handle(_ctx(files, EnvelopeType.FILE, payload, peer, session))
    assert state.type == JournalStateType.REJECTED
    assert state.reason == "group_file"
    assert list((tmp_path / "files").glob("**/*")) == []


async def test_direct_window_stays_within_credit(tmp_path, monkeypatch):
    monkeypatch.setattr("termi_smart_chat.service.file_operation.chunk_size_for", lambda _max: 30)
    monkeypatch.setattr("termi_smart_chat.service.file_operation.CHUNK_PACE", 0)
    files, session, _peer, messenger = _world(tmp_path, receive_maximum=1)
    path = tmp_path / "note.bin"
    payload = b"a" * 90
    path.write_bytes(payload)
    import hashlib
    files.sha = hashlib.sha256(payload).hexdigest()
    seen: list[int] = []

    original = messenger.send_direct

    async def watch(peer, envelope_type, item, **kwargs):
        if envelope_type == EnvelopeType.FILE_CHUNK:
            state = files._outgoing[item.file_uuid]
            seen.append(len(state.inflight))
        await original(peer, envelope_type, item, **kwargs)

    messenger.send_direct = watch
    message = await files.send_file(session.id, path)
    assert message.status == MessageStatus.SENT
    assert seen
    assert max(seen) == 1
    indexes = [item.index for kind, item in messenger.sent if kind == EnvelopeType.FILE_CHUNK]
    assert indexes == [0, 1, 2]


async def test_duplicate_chunk_does_not_advance_and_refreshes_activity(tmp_path):
    files, session, peer, messenger = _world(tmp_path, receive_maximum=4)
    file_uuid = new_uuid4()
    offer = FilePayload(file_uuid=file_uuid, name="pic.png", mime_type="image/png", size_bytes=4, sha256="zz",
                        chunk_size=2, chunk_count=2)
    await files.handle(_ctx(files, EnvelopeType.FILE, offer, peer, session))
    first = FileChunkPayload(file_uuid=file_uuid, index=0, data=b"ab")
    await files.handle(_ctx(files, EnvelopeType.FILE_CHUNK, first, peer, session))
    transfer = files._transfers.get_by_uuid(file_uuid)
    assert transfer is not None and transfer.done_chunks == 1
    old = transfer.updated_at
    await asyncio.sleep(0.01)
    await files.handle(_ctx(files, EnvelopeType.FILE_CHUNK, first, peer, session))
    again = files._transfers.get_by_uuid(file_uuid)
    assert again.done_chunks == 1
    assert again.updated_at >= old
    assert files._receiving[file_uuid].last_at >= old


async def test_late_chunk_after_stall_is_stored(tmp_path):
    files, session, peer, _messenger = _world(tmp_path)
    data = b"abcd"
    file_uuid = new_uuid4()
    offer = FilePayload(file_uuid=file_uuid, name="doc.pdf", mime_type="application/pdf", size_bytes=4,
                        sha256=__import__("hashlib").sha256(data).hexdigest(), chunk_size=2, chunk_count=2)
    await files.handle(_ctx(files, EnvelopeType.FILE, offer, peer, session))
    await files.handle(_ctx(files, EnvelopeType.FILE_CHUNK, FileChunkPayload(
        file_uuid=file_uuid, index=0, data=b"ab"), peer, session))
    recv = files._receiving[file_uuid]
    recv.last_at = utc_now() - __import__("datetime").timedelta(seconds=121)
    files._mark_stale()
    assert recv.part_path.is_file()
    assert files._transfers.get_by_uuid(file_uuid).status == TransferStatus.STALLED
    await files.handle(_ctx(files, EnvelopeType.FILE_CHUNK, FileChunkPayload(
        file_uuid=file_uuid, index=1, data=b"cd"), peer, session))
    done = files._transfers.get_by_uuid(file_uuid)
    assert done.status == TransferStatus.DONE
    assert done.done_chunks == 2
    from pathlib import Path
    assert Path(done.local_path).read_bytes() == data


async def test_resume_sends_only_missing_chunks(tmp_path, monkeypatch):
    monkeypatch.setattr("termi_smart_chat.service.file_operation.CHUNK_PACE", 0)
    files, session, peer, messenger = _world(tmp_path, receive_maximum=20)
    path = tmp_path / "blob.bin"
    path.write_bytes(b"a" * 90)
    import hashlib
    sha = hashlib.sha256(path.read_bytes()).hexdigest()
    now = utc_now()
    message = Message(id=files._ids.next_id(), uuid=new_message_uuid(), session_id=session.id,
                      sender_user_id=files._me.id, type=MessageType.FILE, content=path.name,
                      status=MessageStatus.SENDING, sent_at=now, created_at=now, updated_at=now)
    files._messages.add(message)
    from termi_smart_chat.model.file_transfer import FileTransfer
    transfer = FileTransfer(id=files._ids.next_id(), uuid=new_uuid4(), message_id=message.id,
                            direction=TransferDirection.SEND, file_name=path.name, size_bytes=90, sha256=sha,
                            chunk_size=30, chunk_count=3, done_chunks=1,
                            received_bits=pack_chunk_bits({0}, 3), local_path=str(path), status=TransferStatus.SENDING,
                            created_at=now, updated_at=now)
    files._transfers.save(transfer)
    state = files._adopt_send(transfer.uuid)
    await files._send_available(state)
    indexes = [item.index for kind, item in messenger.sent if kind == EnvelopeType.FILE_CHUNK]
    assert indexes == [1, 2]


async def test_ack_timeout_fails_the_send(tmp_path, monkeypatch):
    monkeypatch.setattr("termi_smart_chat.service.file_operation.FIRST_ACK_TIMEOUT", 0.05)
    monkeypatch.setattr("termi_smart_chat.service.file_operation.CHUNK_PACE", 0)
    files, session, _peer, messenger = _world(tmp_path)

    async def silent(*_args, **_kwargs):
        messenger.sent.append("offer")

    messenger.send_direct = silent
    path = tmp_path / "a.bin"
    path.write_bytes(b"hello")
    with pytest.raises(DomainError) as caught:
        await files.send_file(session.id, path)
    assert caught.value.error_code == "error.file_ack_timeout"
    stored = files._transfers.list_by_session(session.id)[0]
    assert stored.status == TransferStatus.FAILED


def test_legacy_file_transfer_preserved_when_adding_received_bits(tmp_path):
    path = tmp_path / "old.db"
    engine = create_sqlite_engine(path)
    with engine.begin() as conn:
        conn.exec_driver_sql("INSERT INTO app_user (id, uuid, type, name) VALUES (1, 'u', 'local', 'User')")
        conn.exec_driver_sql("INSERT INTO session (id, uuid, type, status, owner_user_id) "
                             "VALUES (2, 's', 'direct', 'active', 1)")
        conn.exec_driver_sql("INSERT INTO session_message (id, uuid, session_id, sender_user_id, type, content, "
                             "status, sent_at) VALUES (3, 'm', 2, 1, 'file', 'file.txt', 'sending', "
                             "'2026-11-27T00:00:00.000Z')")
        conn.exec_driver_sql("INSERT INTO file_transfer (id, uuid, message_id, direction, file_name, size_bytes, "
                             "sha256, chunk_size, chunk_count, done_chunks, local_path, status) VALUES "
                             "(4, 'f', 3, 'send', 'file.txt', 8, ?, 4, 2, 1, 'file.txt', 'sending')", ("a" * 64,))
        conn.exec_driver_sql("ALTER TABLE file_transfer DROP COLUMN received_bits")
        conn.exec_driver_sql("PRAGMA user_version=0")
    engine.dispose()

    engine = create_sqlite_engine(path)
    transfer = SqliteFileTransferRepository(engine).get_by_message(3)
    assert (transfer.file_name, transfer.done_chunks, transfer.received_bits) == ("file.txt", 1, b"")
    engine.dispose()


def test_unknown_file_transfer_schema_is_rejected(tmp_path):
    path = tmp_path / "unknown.db"
    with closing(sqlite3.connect(path)) as conn:
        conn.execute("CREATE TABLE file_transfer (id INTEGER PRIMARY KEY, status TEXT)")
    with pytest.raises(SchemaMigrationError, match=r"unknown\.db.*missing tables"):
        create_sqlite_engine(path)
    with closing(sqlite3.connect(path)) as conn:
        assert conn.execute("PRAGMA user_version").fetchone() == (0,)
        assert [row[1] for row in conn.execute("PRAGMA table_info(file_transfer)")] == ["id", "status"]


def test_direct_transfer_survives_startup_cleanup(tmp_path):
    engine = create_sqlite_engine(tmp_path / "chat.db")
    ids = Snowflake(2)
    now = utc_now()
    users = SqliteUserRepository(engine)
    me = users.save(User(id=ids.next_id(), uuid=new_uuid4(), type=UserType.LOCAL, name="me", created_at=now,
                         updated_at=now))
    sessions = SqliteSessionRepository(engine)
    direct = sessions.save(Session(id=ids.next_id(), uuid=new_uuid4(), type=SessionType.DIRECT,
                                   status=SessionStatus.ACTIVE, owner_user_id=me.id, created_at=now, updated_at=now))
    group = sessions.save(Session(id=ids.next_id(), uuid=new_uuid4(), type=SessionType.GROUP,
                                  status=SessionStatus.ACTIVE, owner_user_id=me.id, created_at=now, updated_at=now))
    messages = SqliteMessageRepository(engine)
    transfers = SqliteFileTransferRepository(engine)
    from termi_smart_chat.model.file_transfer import FileTransfer

    def add(session, status):
        message = Message(id=ids.next_id(), uuid=new_message_uuid(), session_id=session.id, sender_user_id=me.id,
                          type=MessageType.FILE, content="a.bin", status=MessageStatus.SENDING, sent_at=now,
                          created_at=now, updated_at=now)
        messages.add(message)
        transfers.save(FileTransfer(id=ids.next_id(), uuid=new_uuid4(), message_id=message.id,
                                    direction=TransferDirection.SEND, file_name="a.bin", size_bytes=1, sha256="ab",
                                    chunk_size=1, chunk_count=1, local_path="a.bin", status=status, created_at=now,
                                    updated_at=now))
        return message

    kept = add(direct, TransferStatus.SENDING)
    dropped = add(group, TransferStatus.RECEIVING)
    assert messages.mark_interrupted() == 0
    assert transfers.fail_unfinished() == 1
    assert messages.get(kept.id).status == MessageStatus.SENDING
    assert transfers.get_by_message(kept.id).status == TransferStatus.SENDING
    assert transfers.get_by_message(dropped.id).status == TransferStatus.FAILED
    engine.dispose()


async def test_cancel_receive_and_peer_file_cancel_envelope(tmp_path):
    from termi_smart_chat.model.message import FileCancelPayload

    files, session, peer, messenger = _world(tmp_path)
    file_uuid = new_uuid4()
    offer = FilePayload(file_uuid=file_uuid, name="big.bin", size_bytes=6, sha256="aa", chunk_size=3, chunk_count=2)
    await files.handle(_ctx(files, EnvelopeType.FILE, offer, peer, session))
    transfer = files._transfers.get_by_uuid(file_uuid)
    assert transfer is not None and transfer.status == TransferStatus.RECEIVING
    part = files._receiving[file_uuid].part_path
    assert part.is_file()

    await files.cancel_transfer(transfer.message_id)
    updated = files._transfers.get_by_uuid(file_uuid)
    assert updated.status == TransferStatus.CANCELLED
    assert not part.exists()
    assert any(kind == EnvelopeType.FILE_CANCEL and payload.file_uuid == file_uuid
               for kind, payload in messenger.sent)

    # Peer-initiated FILE_CANCEL aborts an active receive cleanly.
    file_uuid_2 = new_uuid4()
    offer_2 = FilePayload(file_uuid=file_uuid_2, name="big2.bin", size_bytes=6, sha256="bb", chunk_size=3, chunk_count=2)
    await files.handle(_ctx(files, EnvelopeType.FILE, offer_2, peer, session))
    state = await files.handle(_ctx(files, EnvelopeType.FILE_CANCEL, FileCancelPayload(file_uuid=file_uuid_2), peer, session))
    assert state.type == JournalStateType.COMPLETED
    assert files._transfers.get_by_uuid(file_uuid_2).status == TransferStatus.CANCELLED


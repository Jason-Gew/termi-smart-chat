from collections.abc import Callable
from pathlib import Path
from typing import override

from sqlalchemy import (
    Connection,
    Engine,
    MetaData,
    Table,
    create_engine,
    delete,
    event,
    func,
    insert,
    inspect,
    literal,
    select,
    update,
)
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.engine import RowMapping
from sqlalchemy.exc import IntegrityError
from sqlalchemy.sql import Select

from termi_smart_chat.model.file_transfer import FileTransfer, TransferStatus
from termi_smart_chat.model.message import Message, MessageStatus, MessageType
from termi_smart_chat.model.sessions import BotPermission, Session, SessionActivity, SessionMember, SessionType
from termi_smart_chat.model.user_meta import User, UserType
from termi_smart_chat.repository import tables as t
from termi_smart_chat.repository.base import (
    FileTransferRepository, MessageRepository, SessionRepository, UserRepository,
)
from termi_smart_chat.repository.migrations import initialize_schema
from termi_smart_chat.util.time import utc_now

CHAT_SCHEMA_VERSION = 6
_CHAT_CORE_TABLES = ("app_user", "session", "session_member", "session_message", "file_transfer")


def _migrate_v6_file_transfer(conn: Connection) -> None:
    """Rebuild file_transfer from tables.file_transfer to widen size_bytes CHECK to 1024 MiB and add transport."""
    inspector = inspect(conn)
    existing_tables = set(inspector.get_table_names())
    if not set(_CHAT_CORE_TABLES).issubset(existing_tables):
        return
    existing_cols = {col["name"] for col in inspector.get_columns("file_transfer")}
    required_base = {
        "id", "uuid", "message_id", "direction", "file_name", "mime_type",
        "size_bytes", "sha256", "chunk_size", "chunk_count", "done_chunks",
        "local_path", "status", "created_at", "updated_at",
    }
    if not required_base.issubset(existing_cols):
        return

    backup_name = "file_transfer_legacy"
    conn.exec_driver_sql(f"DROP TABLE IF EXISTS {backup_name}")
    conn.exec_driver_sql(f"ALTER TABLE file_transfer RENAME TO {backup_name}")
    t.file_transfer.create(conn)

    legacy_table = Table(backup_name, MetaData(), autoload_with=conn)
    fallback_values: dict[str, bytes | str] = {
        "received_bits": b"",
        "transport": "mqtt",
    }
    copy_columns = [
        col.name for col in t.file_transfer.columns if col.name in legacy_table.c or col.name in fallback_values
    ]
    select_exprs = [
        legacy_table.c[name] if name in legacy_table.c else literal(fallback_values[name])
        for name in copy_columns
    ]
    conn.execute(
        insert(t.file_transfer).from_select(
            copy_columns,
            select(*select_exprs).select_from(legacy_table),
        )
    )
    legacy_table.drop(conn)


_CHAT_MIGRATIONS = {
    6: _migrate_v6_file_transfer,
}


def create_sqlite_engine(db_file: Path | None) -> Engine:
    """db_file 为 None 时使用内存库（测试用）。"""
    if db_file is None:
        url = "sqlite+pysqlite:///:memory:"
    else:
        url = f"sqlite+pysqlite:///{db_file.as_posix()}"
    engine = create_engine(url)

    @event.listens_for(engine, "connect")
    def _pragmas(dbapi_conn, _record) -> None:
        cur = dbapi_conn.cursor()
        cur.execute("PRAGMA foreign_keys=ON")
        cur.execute("PRAGMA busy_timeout=5000")
        cur.close()

    initialize_schema(
        engine,
        db_file,
        t.metadata,
        version=CHAT_SCHEMA_VERSION,
        required_tables=_CHAT_CORE_TABLES,
        migrations=_CHAT_MIGRATIONS,
    )
    return engine


def _upsert(engine: Engine, table: Table, row: dict) -> None:
    with engine.begin() as conn:
        exists = conn.execute(select(table.c.id).where(table.c.id == row["id"])).first()
        if exists:
            conn.execute(update(table).where(table.c.id == row["id"]).values(**row))
        else:
            conn.execute(insert(table).values(**row))


def _select_one[T](engine: Engine, stmt: Select, mapper: Callable[[RowMapping], T]) -> T | None:
    with engine.connect() as conn:
        row = conn.execute(stmt).mappings().first()
    return mapper(row) if row is not None else None


class SqliteUserRepository(UserRepository):

    def __init__(self, engine: Engine) -> None:
        self._engine = engine

    @override
    def get_local(self) -> User | None:
        return _select_one(self._engine, select(t.app_user).where(t.app_user.c.type == UserType.LOCAL),
                           User.model_validate)

    @override
    def get(self, user_id: int) -> User | None:
        return _select_one(self._engine, select(t.app_user).where(t.app_user.c.id == user_id), User.model_validate)

    @override
    def get_by_uuid(self, uuid: str) -> User | None:
        return _select_one(self._engine, select(t.app_user).where(t.app_user.c.uuid == uuid), User.model_validate)

    @override
    def list_by_type(self, user_type: UserType) -> list[User]:
        stmt = select(t.app_user).where(t.app_user.c.type == user_type).order_by(t.app_user.c.name)
        with self._engine.connect() as conn:
            rows = conn.execute(stmt).mappings().all()
        return [User.model_validate(dict(r)) for r in rows]

    @override
    def save(self, user: User) -> User:
        user.updated_at = utc_now()
        _upsert(self._engine, t.app_user, user.model_dump())
        return user


class SqliteSessionRepository(SessionRepository):

    def __init__(self, engine: Engine) -> None:
        self._engine = engine

    @override
    def group_bot_context_start(self, session_id: int, bot_id: int) -> int:
        table = t.group_bot_context
        with self._engine.connect() as conn:
            return conn.execute(select(table.c.after_message_id).where(
                table.c.session_id == session_id, table.c.bot_id == bot_id)).scalar_one_or_none() or 0

    @override
    def reset_group_bot_context(self, session_id: int, bot_id: int, after_message_id: int) -> None:
        table = t.group_bot_context
        stmt = sqlite_insert(table).values(session_id=session_id, bot_id=bot_id, after_message_id=after_message_id)
        with self._engine.begin() as conn:
            conn.execute(stmt.on_conflict_do_update(
                index_elements=[table.c.session_id, table.c.bot_id],
                set_={"after_message_id": func.max(table.c.after_message_id, after_message_id)}))

    @override
    def get(self, session_id: int) -> Session | None:
        return _select_one(self._engine, select(t.session).where(t.session.c.id == session_id), Session.model_validate)

    @override
    def get_by_uuid(self, uuid: str) -> Session | None:
        return _select_one(self._engine, select(t.session).where(t.session.c.uuid == uuid), Session.model_validate)

    @override
    def list_by_type(self, session_type: SessionType) -> list[Session]:
        stmt = select(t.session).where(t.session.c.type == session_type).order_by(t.session.c.id)
        with self._engine.connect() as conn:
            rows = conn.execute(stmt).mappings().all()
        return [Session.model_validate(dict(r)) for r in rows]

    @override
    def save(self, session: Session) -> Session:
        session.updated_at = utc_now()
        _upsert(self._engine, t.session, session.model_dump())
        return session

    @override
    def delete(self, session_id: int) -> None:
        with self._engine.begin() as conn:
            conn.execute(delete(t.session).where(t.session.c.id == session_id))

    @override
    def list_members(self, session_id: int) -> list[SessionMember]:
        stmt = select(t.session_member).where(t.session_member.c.session_id == session_id).order_by(
            t.session_member.c.id)
        with self._engine.connect() as conn:
            rows = conn.execute(stmt).mappings().all()
        result = []
        for r in rows:
            data = dict(r)
            if data["bot_permission"] is not None:
                data["bot_permission"] = BotPermission.model_validate(data["bot_permission"])
            result.append(SessionMember.model_validate(data))
        return result

    @override
    def replace_members(self, session_id: int, members: list[SessionMember]) -> None:
        now = utc_now()
        with self._engine.begin() as conn:
            conn.execute(delete(t.session_member).where(t.session_member.c.session_id == session_id))
            for m in members:
                m.updated_at = now
                row = m.model_dump()
                row["session_id"] = session_id
                conn.execute(insert(t.session_member).values(**row))


class SqliteMessageRepository(MessageRepository):

    def __init__(self, engine: Engine) -> None:
        self._engine = engine

    @staticmethod
    def _model(row) -> Message:
        data = dict(row)
        data["mentions"] = data["mentions"] or []
        return Message.model_validate(data)

    @override
    def add(self, message: Message) -> bool:
        try:
            with self._engine.begin() as conn:
                conn.execute(insert(t.session_message).values(**message.model_dump()))
        except IntegrityError:
            if self.get_by_uuid(message.uuid) is not None:
                return False
            raise
        return True

    @override
    def get(self, message_id: int) -> Message | None:
        return _select_one(self._engine, select(t.session_message).where(t.session_message.c.id == message_id),
                           self._model)

    @override
    def get_by_uuid(self, uuid: str) -> Message | None:
        return _select_one(self._engine, select(t.session_message).where(t.session_message.c.uuid == uuid), self._model)

    @override
    def update(self, message: Message) -> None:
        message.updated_at = utc_now()
        with self._engine.begin() as conn:
            conn.execute(update(t.session_message).where(t.session_message.c.id == message.id)
                         .values(**message.model_dump(exclude={"id"})))

    @override
    def delete(self, message_id: int) -> bool:
        with self._engine.begin() as conn:
            deleted = conn.execute(delete(t.session_message).where(t.session_message.c.id == message_id)).rowcount
        return deleted > 0

    @override
    def delete_by_session(self, session_id: int) -> None:
        with self._engine.begin() as conn:
            conn.execute(delete(t.session_message).where(t.session_message.c.session_id == session_id))

    @override
    def list_recent(self, session_id: int, limit: int, before_id: int | None = None) -> list[Message]:
        stmt = select(t.session_message).where(t.session_message.c.session_id == session_id)
        if before_id is not None:
            stmt = stmt.where(t.session_message.c.id < before_id)
        stmt = stmt.order_by(t.session_message.c.id.desc()).limit(limit)
        with self._engine.connect() as conn:
            rows = conn.execute(stmt).mappings().all()
        return [self._model(r) for r in reversed(rows)]

    @override
    def list_until(self, session_id: int, target_message_id: int, min_limit: int = 50) -> list[Message]:
        c = t.session_message.c
        with self._engine.connect() as conn:
            newer_count = int(conn.execute(
                select(func.count()).select_from(t.session_message)
                .where(c.session_id == session_id, c.id >= target_message_id)
            ).scalar_one())
            limit = max(min_limit, newer_count + 10)
            rows = conn.execute(
                select(t.session_message).where(c.session_id == session_id).order_by(c.id.desc()).limit(limit)
            ).mappings().all()
        return [self._model(r) for r in reversed(rows)]

    @override
    def first_text(self, session_id: int) -> Message | None:
        c = t.session_message.c
        stmt = (select(t.session_message)
                .where(c.session_id == session_id, c.type == MessageType.TEXT, func.length(func.trim(c.content)) > 0)
                .order_by(c.id.asc())
                .limit(1))
        return _select_one(self._engine, stmt, self._model)

    @override
    def count_unread(self, session_id: int, after_id: int | None, local_user_id: int) -> int:
        stmt = select(func.count()).select_from(t.session_message).where(
            t.session_message.c.session_id == session_id,
            t.session_message.c.sender_user_id != local_user_id,
            t.session_message.c.type != MessageType.SYSTEM)
        if after_id is not None:
            stmt = stmt.where(t.session_message.c.id > after_id)
        with self._engine.connect() as conn:
            return int(conn.execute(stmt).scalar_one())

    @override
    def session_activity(self, local_user_id: int, local_user_uuid: str) -> dict[int, SessionActivity]:
        m, s = t.session_message.c, t.session.c
        activity: dict[int, SessionActivity] = {}
        with self._engine.connect() as conn:
            latest_rows = conn.execute(
                select(m.session_id, func.max(m.sent_at).label("last_at"))
                .where(m.type != MessageType.SYSTEM)
                .group_by(m.session_id)
            ).all()
            for session_id, last_at in latest_rows:
                activity[session_id] = SessionActivity(session_id=session_id, last_message_at=last_at)

            unread_stmt = (
                select(m.session_id, m.mentions)
                .join(t.session, s.id == m.session_id)
                .where(
                    m.sender_user_id != local_user_id,
                    m.type != MessageType.SYSTEM,
                    (s.last_read_message_id.is_(None)) | (m.id > s.last_read_message_id),
                )
            )
            for session_id, mentions in conn.execute(unread_stmt).all():
                entry = activity.get(session_id)
                if entry is None:
                    entry = SessionActivity(session_id=session_id)
                    activity[session_id] = entry
                entry.unread_count += 1
                if mentions and local_user_uuid in mentions:
                    entry.unread_mentions += 1
        return activity

    @override
    def mark_interrupted(self) -> int:
        """文本 sending 改为 failed，streaming 改为 incomplete。文件消息留着，供点对点续传。"""
        now = utc_now()
        c = t.session_message.c
        with self._engine.begin() as conn:
            a = conn.execute(
                update(t.session_message)
                .where(c.status == MessageStatus.SENDING, c.type.not_in([MessageType.FILE, MessageType.IMAGE]))
                .values(status=MessageStatus.FAILED, updated_at=now)).rowcount
            b = conn.execute(update(t.session_message).where(c.status == MessageStatus.STREAMING)
                             .values(status=MessageStatus.INCOMPLETE, updated_at=now)).rowcount
        return a + b


class SqliteFileTransferRepository(FileTransferRepository):

    def __init__(self, engine: Engine) -> None:
        self._engine = engine

    @override
    def get_by_uuid(self, uuid: str) -> FileTransfer | None:
        return _select_one(self._engine, select(t.file_transfer).where(t.file_transfer.c.uuid == uuid), _transfer)

    @override
    def get_by_message(self, message_id: int) -> FileTransfer | None:
        return _select_one(self._engine, select(t.file_transfer)
                           .where(t.file_transfer.c.message_id == message_id), _transfer)

    @override
    def list_by_session(self, session_id: int) -> list[FileTransfer]:
        stmt = (select(t.file_transfer).join(t.session_message, t.session_message.c.id == t.file_transfer.c.message_id)
                .where(t.session_message.c.session_id == session_id).order_by(t.file_transfer.c.id.desc()))
        with self._engine.connect() as conn:
            rows = conn.execute(stmt).mappings().all()
        return [_transfer(r) for r in rows]

    @override
    def list_resumable(self) -> list[FileTransfer]:
        stmt = select(t.file_transfer).where(t.file_transfer.c.status.in_([
            TransferStatus.SENDING, TransferStatus.RECEIVING, TransferStatus.STALLED,
        ]))
        with self._engine.connect() as conn:
            rows = conn.execute(stmt).mappings().all()
        return [_transfer(r) for r in rows]

    @override
    def save(self, transfer: FileTransfer) -> FileTransfer:
        transfer.updated_at = utc_now()
        _upsert(self._engine, t.file_transfer, transfer.model_dump())
        return transfer

    @override
    def fail_unfinished(self) -> int:
        """群文件不再续传，待确认的临时 P2P 邀请重启后失效；点对点 sending / receiving / stalled 保留。"""
        now = utc_now()
        transfer, message, session = t.file_transfer, t.session_message, t.session
        open_status = [TransferStatus.SENDING, TransferStatus.RECEIVING, TransferStatus.STALLED,
                       TransferStatus.PENDING_ACCEPT]
        group_messages = (
            select(transfer.c.message_id)
            .join(message, message.c.id == transfer.c.message_id)
            .join(session, session.c.id == message.c.session_id)
            .where(session.c.type == SessionType.GROUP, transfer.c.status.in_(open_status))
        )
        with self._engine.begin() as conn:
            total = 0
            pending_count = conn.execute(
                update(transfer)
                .where(transfer.c.status == TransferStatus.PENDING_ACCEPT)
                .values(status=TransferStatus.FAILED, updated_at=now)
            ).rowcount
            total += pending_count
            message_ids = [row[0] for row in conn.execute(group_messages)]
            if message_ids:
                count = conn.execute(
                    update(transfer)
                    .where(transfer.c.message_id.in_(message_ids), transfer.c.status.in_(open_status))
                    .values(status=TransferStatus.FAILED, updated_at=now)
                ).rowcount
                conn.execute(
                    update(message)
                    .where(message.c.id.in_(message_ids), message.c.status == MessageStatus.SENDING)
                    .values(status=MessageStatus.FAILED, updated_at=now)
                )
                total += count
            return total


def _transfer(row: RowMapping) -> FileTransfer:
    data = dict(row)
    bits = data.get("received_bits")
    if bits is None:
        data["received_bits"] = b""
    elif isinstance(bits, (bytearray, memoryview)):
        data["received_bits"] = bytes(bits)
    return FileTransfer.model_validate(data)

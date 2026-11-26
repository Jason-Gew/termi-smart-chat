from pathlib import Path
from collections.abc import Callable

from sqlalchemy import Engine, Table, create_engine, delete, event, func, insert, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.engine import RowMapping
from sqlalchemy.sql import Select

from termi_smart_chat.model.file_transfer import FileTransfer, TransferStatus
from termi_smart_chat.model.message import Message, MessageStatus, MessageType
from termi_smart_chat.model.sessions import BotPermission, Session, SessionMember, SessionType
from termi_smart_chat.model.user_meta import User, UserType
from termi_smart_chat.repository import tables as t
from termi_smart_chat.repository.base import (
    FileTransferRepository, MessageRepository, SessionRepository, UserRepository,
)
from termi_smart_chat.util.time import utc_now


def create_sqlite_engine(db_file: Path | None) -> Engine:
    """db_file 为 None 时使用内存库（测试用）。"""
    if db_file is None:
        url = "sqlite+pysqlite:///:memory:"
    else:
        db_file.parent.mkdir(parents=True, exist_ok=True)
        url = f"sqlite+pysqlite:///{db_file.as_posix()}"
    engine = create_engine(url)

    @event.listens_for(engine, "connect")
    def _pragmas(dbapi_conn, _record) -> None:
        cur = dbapi_conn.cursor()
        if db_file is not None:
            cur.execute("PRAGMA journal_mode=WAL")
        cur.execute("PRAGMA foreign_keys=ON")
        cur.execute("PRAGMA busy_timeout=5000")
        cur.close()

    t.metadata.create_all(engine)
    # Older databases also made AI peers unique. Replace only that index;
    # session/message rows and their foreign keys remain intact.
    with engine.begin() as conn:
        index_sql = conn.exec_driver_sql(
            "SELECT sql FROM sqlite_master WHERE type='index' AND name='uq_session_peer'"
        ).scalar()
        if index_sql and "type != 'ai'" not in index_sql:
            # SQLite legacy transaction mode does not begin on DDL automatically.
            conn.exec_driver_sql("BEGIN IMMEDIATE")
            index = next(i for i in t.session.indexes if i.name == "uq_session_peer")
            index.drop(conn)
            index.create(conn)
    with engine.begin() as conn:
        columns = {row[1] for row in conn.exec_driver_sql("PRAGMA table_info(session)")}
        if "remark" not in columns:
            conn.exec_driver_sql("ALTER TABLE session ADD COLUMN remark TEXT")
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

    def get_local(self) -> User | None:
        return _select_one(self._engine, select(t.app_user).where(t.app_user.c.type == UserType.LOCAL),
                           User.model_validate)

    def get(self, user_id: int) -> User | None:
        return _select_one(self._engine, select(t.app_user).where(t.app_user.c.id == user_id), User.model_validate)

    def get_by_uuid(self, uuid: str) -> User | None:
        return _select_one(self._engine, select(t.app_user).where(t.app_user.c.uuid == uuid), User.model_validate)

    def list_by_type(self, user_type: UserType) -> list[User]:
        stmt = select(t.app_user).where(t.app_user.c.type == user_type).order_by(t.app_user.c.name)
        with self._engine.connect() as conn:
            rows = conn.execute(stmt).mappings().all()
        return [User.model_validate(dict(r)) for r in rows]

    def save(self, user: User) -> User:
        user.updated_at = utc_now()
        _upsert(self._engine, t.app_user, user.model_dump())
        return user


class SqliteSessionRepository(SessionRepository):

    def __init__(self, engine: Engine) -> None:
        self._engine = engine

    def get(self, session_id: int) -> Session | None:
        return _select_one(self._engine, select(t.session).where(t.session.c.id == session_id), Session.model_validate)

    def get_by_uuid(self, uuid: str) -> Session | None:
        return _select_one(self._engine, select(t.session).where(t.session.c.uuid == uuid), Session.model_validate)

    def list_by_type(self, session_type: SessionType) -> list[Session]:
        stmt = select(t.session).where(t.session.c.type == session_type).order_by(t.session.c.id)
        with self._engine.connect() as conn:
            rows = conn.execute(stmt).mappings().all()
        return [Session.model_validate(dict(r)) for r in rows]

    def save(self, session: Session) -> Session:
        session.updated_at = utc_now()
        _upsert(self._engine, t.session, session.model_dump())
        return session

    def delete(self, session_id: int) -> None:
        with self._engine.begin() as conn:
            conn.execute(delete(t.session).where(t.session.c.id == session_id))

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

    def add(self, message: Message) -> bool:
        try:
            with self._engine.begin() as conn:
                conn.execute(insert(t.session_message).values(**message.model_dump()))
        except IntegrityError:
            if self.get_by_uuid(message.uuid) is not None:
                return False
            raise
        return True

    def get(self, message_id: int) -> Message | None:
        return _select_one(self._engine, select(t.session_message).where(t.session_message.c.id == message_id),
                           self._model)

    def get_by_uuid(self, uuid: str) -> Message | None:
        return _select_one(self._engine, select(t.session_message).where(t.session_message.c.uuid == uuid), self._model)

    def update(self, message: Message) -> None:
        message.updated_at = utc_now()
        with self._engine.begin() as conn:
            conn.execute(update(t.session_message).where(t.session_message.c.id == message.id)
                         .values(**message.model_dump(exclude={"id"})))

    def delete_by_session(self, session_id: int) -> None:
        with self._engine.begin() as conn:
            conn.execute(delete(t.session_message).where(t.session_message.c.session_id == session_id))

    def list_recent(self, session_id: int, limit: int, before_id: int | None = None) -> list[Message]:
        stmt = select(t.session_message).where(t.session_message.c.session_id == session_id)
        if before_id is not None:
            stmt = stmt.where(t.session_message.c.id < before_id)
        stmt = stmt.order_by(t.session_message.c.id.desc()).limit(limit)
        with self._engine.connect() as conn:
            rows = conn.execute(stmt).mappings().all()
        return [self._model(r) for r in reversed(rows)]

    def first_text(self, session_id: int) -> Message | None:
        c = t.session_message.c
        stmt = (select(t.session_message)
                .where(c.session_id == session_id, c.type == MessageType.TEXT, func.length(func.trim(c.content)) > 0)
                .order_by(c.id.asc())
                .limit(1))
        return _select_one(self._engine, stmt, self._model)

    def count_unread(self, session_id: int, after_id: int | None, local_user_id: int) -> int:
        stmt = select(func.count()).select_from(t.session_message).where(
            t.session_message.c.session_id == session_id,
            t.session_message.c.sender_user_id != local_user_id,
            t.session_message.c.type != MessageType.SYSTEM)
        if after_id is not None:
            stmt = stmt.where(t.session_message.c.id > after_id)
        with self._engine.connect() as conn:
            return int(conn.execute(stmt).scalar_one())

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

    def get_by_uuid(self, uuid: str) -> FileTransfer | None:
        return _select_one(self._engine, select(t.file_transfer).where(t.file_transfer.c.uuid == uuid), _transfer)

    def get_by_message(self, message_id: int) -> FileTransfer | None:
        return _select_one(self._engine, select(t.file_transfer).where(t.file_transfer.c.message_id == message_id),
                           _transfer)

    def list_by_session(self, session_id: int) -> list[FileTransfer]:
        stmt = (select(t.file_transfer).join(t.session_message, t.session_message.c.id == t.file_transfer.c.message_id)
                .where(t.session_message.c.session_id == session_id).order_by(t.file_transfer.c.id.desc()))
        with self._engine.connect() as conn:
            rows = conn.execute(stmt).mappings().all()
        return [_transfer(r) for r in rows]

    def list_resumable(self) -> list[FileTransfer]:
        stmt = select(t.file_transfer).where(t.file_transfer.c.status.in_([
            TransferStatus.SENDING, TransferStatus.RECEIVING, TransferStatus.STALLED,
        ]))
        with self._engine.connect() as conn:
            rows = conn.execute(stmt).mappings().all()
        return [_transfer(r) for r in rows]

    def save(self, transfer: FileTransfer) -> FileTransfer:
        transfer.updated_at = utc_now()
        _upsert(self._engine, t.file_transfer, transfer.model_dump())
        return transfer

    def fail_unfinished(self) -> int:
        """群文件不再续传。点对点的 sending / receiving / stalled 保留。"""
        now = utc_now()
        transfer, message, session = t.file_transfer, t.session_message, t.session
        open_status = [TransferStatus.SENDING, TransferStatus.RECEIVING, TransferStatus.STALLED]
        group_messages = (
            select(transfer.c.message_id)
            .join(message, message.c.id == transfer.c.message_id)
            .join(session, session.c.id == message.c.session_id)
            .where(session.c.type == SessionType.GROUP, transfer.c.status.in_(open_status))
        )
        with self._engine.begin() as conn:
            message_ids = [row[0] for row in conn.execute(group_messages)]
            if not message_ids:
                return 0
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
            return count


def _transfer(row: RowMapping) -> FileTransfer:
    data = dict(row)
    bits = data.get("received_bits")
    if bits is None:
        data["received_bits"] = b""
    elif isinstance(bits, (bytearray, memoryview)):
        data["received_bits"] = bytes(bits)
    return FileTransfer.model_validate(data)

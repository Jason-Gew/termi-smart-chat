"""接收 WAL 的表。独立于 chat.db，不进入业务库的 MetaData。"""

from pathlib import Path

from sqlalchemy import BLOB, TEXT, Column, Index, Integer, MetaData, Table, create_engine, event
from sqlalchemy.engine import Engine

from termi_smart_chat.repository.migrations import initialize_schema
from termi_smart_chat.repository.tables import BoolIntType, UtcDateTimeType

JOURNAL_SCHEMA_VERSION = 1

metadata = MetaData()

receive_journal = Table(
    "receive_journal",
    metadata,
    Column("id", TEXT, primary_key=True),
    Column("user_uuid", TEXT, nullable=False),
    Column("broker", TEXT, nullable=False),
    Column("endpoint", TEXT, nullable=False),
    Column("topic", TEXT, nullable=False),
    Column("qos", Integer, nullable=False),
    Column("retain", BoolIntType, nullable=False),
    Column("received_at", UtcDateTimeType, nullable=False),
    Column("payload", BLOB, nullable=False),
    Column("payload_sha256", TEXT, nullable=False),
    Column("state_type", TEXT, nullable=False),
    Column("state_json", TEXT, nullable=False),
    Column("state_at", UtcDateTimeType, nullable=False),
    Index("idx_receive_journal_open", "user_uuid", "state_type", "received_at"),
)


def create_journal_engine(db_file: Path) -> Engine:
    """journal.db：WAL，且 synchronous=FULL，提交返回即表示已刷盘。"""
    engine = create_engine(
        f"sqlite+pysqlite:///{db_file.as_posix()}",
        connect_args={"check_same_thread": False},
    )

    @event.listens_for(engine, "connect")
    def _pragmas(dbapi_conn, _record) -> None:
        cur = dbapi_conn.cursor()
        cur.execute("PRAGMA synchronous=FULL")
        cur.execute("PRAGMA busy_timeout=5000")
        cur.close()

    initialize_schema(
        engine,
        db_file,
        metadata,
        version=JOURNAL_SCHEMA_VERSION,
        required_tables=("receive_journal",),
    )
    return engine

import json
from datetime import datetime

from sqlalchemy import (
    BLOB, TEXT, CheckConstraint, Column, ForeignKey, Index, Integer, MetaData, Table, UniqueConstraint, text,
)
from sqlalchemy.types import TypeDecorator

from termi_smart_chat.util.time import format_utc, parse_utc

UTC_DEFAULT = text("(strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))")


class UtcDateTimeType(TypeDecorator[datetime]):
    impl = TEXT
    cache_ok = True

    def process_bind_param(self, value, dialect):
        return None if value is None else format_utc(value)

    def process_result_value(self, value, dialect):
        return None if value is None else parse_utc(value)


class BoolIntType(TypeDecorator[bool]):
    impl = Integer
    cache_ok = True

    def process_bind_param(self, value, dialect):
        return None if value is None else int(bool(value))

    def process_result_value(self, value, dialect):
        return None if value is None else bool(value)


class JsonTextType(TypeDecorator[object]):
    impl = TEXT
    cache_ok = True

    def process_bind_param(self, value, dialect):
        return None if value is None else json.dumps(value, ensure_ascii=False, separators=(",", ":"))

    def process_result_value(self, value, dialect):
        return None if value is None else json.loads(value)


def _timestamps() -> list[Column]:
    return [
        Column("created_at", UtcDateTimeType, nullable=False, server_default=UTC_DEFAULT),
        Column("updated_at", UtcDateTimeType, nullable=False, server_default=UTC_DEFAULT),
    ]


metadata = MetaData()

app_user = Table(
    "app_user", metadata,
    Column("id", Integer, primary_key=True, autoincrement=False),
    Column("uuid", TEXT, nullable=False, unique=True),
    Column("type", TEXT, nullable=False),
    Column("name", TEXT, nullable=False),
    Column("remark", TEXT),
    Column("broker", TEXT),
    Column("inbox_topic", TEXT),
    Column("x25519_public", BLOB),
    Column("ed25519_public", BLOB),
    Column("fingerprint", TEXT),
    Column("verified", BoolIntType, CheckConstraint("verified IN (0, 1)"), nullable=False, server_default=text("0")),
    Column("host_user_id", Integer, ForeignKey("app_user.id")),
    Column("last_seen_at", UtcDateTimeType),
    Column("language", TEXT),
    Column("theme", TEXT),
    Column("password_hint", TEXT),
    *_timestamps(),
)
Index("uq_app_user_local", app_user.c.type, unique=True, sqlite_where=app_user.c.type == "local")

session = Table(
    "session", metadata,
    Column("id", Integer, primary_key=True, autoincrement=False),
    Column("uuid", TEXT, nullable=False, unique=True),
    Column("type", TEXT, nullable=False),
    Column("status", TEXT, nullable=False),
    Column("name", TEXT),
    Column("remark", TEXT),
    Column("description", TEXT),
    Column("broker", TEXT),
    Column("topic", TEXT),
    Column("owner_user_id", Integer, ForeignKey("app_user.id"), nullable=False),
    Column("peer_user_id", Integer, ForeignKey("app_user.id")),
    Column("key_version", Integer, nullable=False, server_default=text("0")),
    Column("state_version", Integer, nullable=False, server_default=text("0")),
    Column("psk_enabled", BoolIntType, CheckConstraint("psk_enabled IN (0, 1)"), nullable=False,
           server_default=text("0")),
    Column("announcement", TEXT),
    Column("announcement_at", UtcDateTimeType),
    Column("last_read_message_id", Integer),
    Column("pinned", BoolIntType, CheckConstraint("pinned IN (0, 1)"), nullable=False, server_default=text("0")),
    Column("notify_mode", TEXT, nullable=False, server_default=text("'all'")),
    *_timestamps(),
)
Index("uq_session_peer", session.c.type, session.c.peer_user_id, unique=True,
      sqlite_where=session.c.peer_user_id.isnot(None) & (session.c.type != "ai"))

group_bot_context = Table(
    "group_bot_context", metadata,
    Column("session_id", Integer, ForeignKey("session.id", ondelete="CASCADE"), primary_key=True),
    Column("bot_id", Integer, ForeignKey("app_user.id"), primary_key=True),
    Column("after_message_id", Integer, nullable=False),
)

session_member = Table(
    "session_member", metadata,
    Column("id", Integer, primary_key=True, autoincrement=False),
    Column("session_id", Integer, ForeignKey("session.id", ondelete="CASCADE"), nullable=False),
    Column("user_id", Integer, ForeignKey("app_user.id"), nullable=False),
    Column("role", TEXT, nullable=False),
    Column("status", TEXT, nullable=False),
    Column("alias", TEXT),
    Column("bot_permission", JsonTextType),
    *_timestamps(),
    UniqueConstraint("session_id", "user_id"),
)

session_message = Table(
    "session_message", metadata,
    Column("id", Integer, primary_key=True, autoincrement=False),
    Column("uuid", TEXT, nullable=False, unique=True),
    Column("session_id", Integer, ForeignKey("session.id", ondelete="CASCADE"), nullable=False),
    Column("sender_user_id", Integer, ForeignKey("app_user.id"), nullable=False),
    Column("type", TEXT, nullable=False),
    Column("content", TEXT, nullable=False),
    Column("reply_to_uuid", TEXT),
    Column("mentions", JsonTextType),
    Column("status", TEXT, nullable=False),
    Column("sent_at", UtcDateTimeType, nullable=False),
    Column("received_at", UtcDateTimeType),
    *_timestamps(),
)
Index("idx_session_message_timeline", session_message.c.session_id, session_message.c.id)

file_transfer = Table(
    "file_transfer", metadata,
    Column("id", Integer, primary_key=True, autoincrement=False),
    Column("uuid", TEXT, nullable=False, unique=True),
    Column("message_id", Integer, ForeignKey("session_message.id", ondelete="CASCADE"), nullable=False, unique=True),
    Column("direction", TEXT, nullable=False),
    Column("file_name", TEXT, nullable=False),
    Column("mime_type", TEXT),
    Column("size_bytes", Integer, CheckConstraint("size_bytes BETWEEN 0 AND 1073741824"), nullable=False),
    Column("sha256", TEXT, nullable=False),
    Column("chunk_size", Integer, CheckConstraint("chunk_size > 0"), nullable=False),
    Column("chunk_count", Integer, CheckConstraint("chunk_count >= 0"), nullable=False),
    Column("done_chunks", Integer, nullable=False, server_default=text("0")),
    Column("received_bits", BLOB, nullable=False, server_default=text("X''")),
    Column("local_path", TEXT, nullable=False),
    Column("status", TEXT, nullable=False),
    Column("transport", TEXT, nullable=False, server_default=text("'mqtt'")),
    *_timestamps(),
    CheckConstraint("done_chunks BETWEEN 0 AND chunk_count"),
)


ai_invocation = Table(
    "ai_invocation", metadata,
    Column("id", Integer, primary_key=True, autoincrement=False),
    Column("session_id", Integer, ForeignKey("session.id", ondelete="CASCADE"), nullable=False),
    Column("reply_message_id", Integer, ForeignKey("session_message.id", ondelete="CASCADE"), nullable=False),
    Column("bot_name", TEXT, nullable=False),
    Column("fingerprint", TEXT, nullable=False),
    Column("input_ids", JsonTextType, nullable=False),
    Column("status", TEXT, nullable=False, server_default="waiting"),
    *_timestamps(),
)
Index("idx_ai_invocation_history", ai_invocation.c.session_id, ai_invocation.c.bot_name, ai_invocation.c.id)
ai_protocol_message = Table(
    "ai_protocol_message", metadata,
    Column("id", Integer, primary_key=True, autoincrement=False),
    Column("ai_invocation_id", Integer, ForeignKey("ai_invocation.id", ondelete="CASCADE"), nullable=False),
    Column("sequence", Integer, nullable=False),
    Column("payload", JsonTextType, nullable=False),
    UniqueConstraint("ai_invocation_id", "sequence"),
)
ai_function_call = Table(
    "ai_function_call", metadata,
    Column("id", Integer, primary_key=True, autoincrement=False),
    Column("ai_invocation_id", Integer, ForeignKey("ai_invocation.id", ondelete="CASCADE"), nullable=False),
    Column("round_index", Integer, nullable=False), Column("call_index", Integer, nullable=False),
    Column("tool_call_id", TEXT, nullable=False), Column("protocol_item_id", TEXT),
    Column("tool_name", TEXT, nullable=False), Column("arguments_raw", TEXT, nullable=False),
    Column("arguments_json", JsonTextType), Column("result_content", TEXT),
    Column("status", TEXT, nullable=False, server_default="waiting"),
    Column("error_code", TEXT), Column("error_message", TEXT),
    Column("started_at", UtcDateTimeType), Column("finished_at", UtcDateTimeType),
    Column("duration_ms", Integer), *_timestamps(),
    UniqueConstraint("ai_invocation_id", "round_index", "tool_call_id"),
    UniqueConstraint("ai_invocation_id", "round_index", "call_index"),
)
Index("idx_ai_function_call_unfinished", ai_function_call.c.status, ai_function_call.c.created_at,
      sqlite_where=ai_function_call.c.status.in_(["waiting", "running"]))
ai_web_search = Table(
    "ai_web_search", metadata,
    Column("id", Integer, primary_key=True, autoincrement=False),
    Column("function_call_id", Integer, ForeignKey("ai_function_call.id", ondelete="CASCADE"),
           nullable=False, unique=True),
    Column("provider", TEXT, nullable=False), Column("query", TEXT, nullable=False),
    Column("parameters", JsonTextType, nullable=False), Column("results", JsonTextType),
    Column("status", TEXT, nullable=False), Column("error_code", TEXT),
    *_timestamps(),
)
ai_context_summary = Table(
    "ai_context_summary", metadata,
    Column("id", Integer, primary_key=True, autoincrement=False),
    Column("session_id", Integer, ForeignKey("session.id", ondelete="CASCADE"), nullable=False),
    Column("bot_name", TEXT, nullable=False),
    Column("fingerprint", TEXT, nullable=False),
    Column("strategy", TEXT, nullable=False, server_default=text("'summary'")),
    Column("covered_until_message_id", Integer, nullable=False),
    Column("summary_text", TEXT, nullable=False, server_default=text("''")),
    Column("protocol_payload", JsonTextType),
    Column("source_message_count", Integer, nullable=False, server_default=text("0")),
    Column("tokens_before", Integer, nullable=False, server_default=text("0")),
    Column("tokens_after", Integer, nullable=False, server_default=text("0")),
    *_timestamps(),
)
Index("idx_ai_context_summary_lookup", ai_context_summary.c.session_id,
      ai_context_summary.c.bot_name, ai_context_summary.c.id)

import sqlite3
from contextlib import closing

import pytest
from sqlalchemy import (
    TEXT, CheckConstraint, Column, ForeignKey, Index, Integer, MetaData, Table, create_engine, event, insert, select,
    text,
)
from sqlalchemy.exc import IntegrityError

from termi_smart_chat.main import main
from termi_smart_chat.repository import tables as t
from termi_smart_chat.repository.journal_tables import create_journal_engine
from termi_smart_chat.repository.migrations import SchemaMigrationError, initialize_schema
from termi_smart_chat.repository.sqlite_repository import (
    CHAT_SCHEMA_VERSION, SqliteFileTransferRepository, SqliteSessionRepository, SqliteUserRepository,
    create_sqlite_engine,
)
from termi_smart_chat.util.time import utc_now


def test_legacy_peer_index_migration_preserves_data_and_direct_uniqueness(tmp_path):
    path = tmp_path / "legacy.db"
    engine = create_sqlite_engine(path)
    with engine.begin() as conn:
        conn.exec_driver_sql("PRAGMA user_version=0")
        conn.exec_driver_sql("DROP INDEX uq_session_peer")
        conn.exec_driver_sql("CREATE UNIQUE INDEX uq_session_peer ON session(type, peer_user_id) WHERE peer_user_id IS NOT NULL")
        conn.execute(insert(t.app_user).values(id=1, uuid="owner", type="local", name="owner"))
        conn.execute(insert(t.session).values(id=2, uuid="old-chat", type="ai", status="active", owner_user_id=1, peer_user_id=1))
        conn.execute(insert(t.session_message).values(id=20, uuid="message", session_id=2,
            sender_user_id=1, type="text", content="Keep history", status="received", sent_at=utc_now()))
    engine.dispose()

    engine = create_sqlite_engine(path)
    with engine.begin() as conn:
        assert conn.execute(select(t.session_message.c.content)).scalar_one() == "Keep history"
        conn.execute(insert(t.session).values(id=3, uuid="new-chat", type="ai", status="active", owner_user_id=1, peer_user_id=1))
        conn.execute(insert(t.session).values(id=4, uuid="direct", type="direct", status="active", owner_user_id=1, peer_user_id=1))
    with pytest.raises(IntegrityError), engine.begin() as conn:
        conn.execute(insert(t.session).values(id=5, uuid="duplicate-direct", type="direct", status="active", owner_user_id=1, peer_user_id=1))
    engine.dispose()
    # Reopening is idempotent and retains both AI conversations.
    engine = create_sqlite_engine(path)
    with engine.connect() as conn:
        assert list(conn.execute(select(t.session.c.uuid).where(t.session.c.type == "ai").order_by(t.session.c.id)).scalars()) == ["old-chat", "new-chat"]
    engine.dispose()


def test_failed_index_migration_rolls_back_added_columns(tmp_path):
    path = tmp_path / "chat.db"
    engine = create_sqlite_engine(path)
    with engine.begin() as conn:
        conn.exec_driver_sql("DROP INDEX uq_session_peer")
        conn.exec_driver_sql("ALTER TABLE app_user DROP COLUMN password_hint")
        conn.exec_driver_sql("INSERT INTO app_user (id, uuid, type, name) VALUES (1, 'u', 'local', 'User')")
        conn.exec_driver_sql("INSERT INTO session (id, uuid, type, status, owner_user_id, peer_user_id) "
                             "VALUES (1, 's1', 'direct', 'active', 1, 1), (2, 's2', 'direct', 'active', 1, 1)")
        conn.exec_driver_sql("PRAGMA user_version=0")
    engine.dispose()

    with pytest.raises(SchemaMigrationError, match=r"chat\.db.*UNIQUE constraint failed"):
        create_sqlite_engine(path)

    with closing(sqlite3.connect(path)) as conn:
        assert conn.execute("PRAGMA user_version").fetchone() == (0,)
        assert "password_hint" not in {row[1] for row in conn.execute("PRAGMA table_info(app_user)")}
        assert conn.execute("SELECT COUNT(*) FROM session").fetchone() == (2,)
        assert conn.execute("SELECT name FROM sqlite_master WHERE name='uq_session_peer'").fetchone() is None


@pytest.mark.parametrize("create_engine", [create_sqlite_engine, create_journal_engine])
def test_newer_database_is_rejected_without_backup(tmp_path, create_engine):
    path = tmp_path / "newer.db"
    with closing(sqlite3.connect(path)) as conn:
        conn.execute("PRAGMA user_version=42")
    with pytest.raises(SchemaMigrationError, match=r"newer\.db.*unsupported schema version 42"):
        create_engine(path)
    assert not (tmp_path / "backups").exists()
    with closing(sqlite3.connect(path)) as conn:
        assert conn.execute("PRAGMA user_version").fetchone() == (42,)
        assert conn.execute("PRAGMA journal_mode").fetchone() == ("delete",)


def test_startup_checks_journal_schema_while_holding_instance_lock(tmp_path, monkeypatch, capsys):
    config = tmp_path / "config"
    config.mkdir()
    (config / "config.yaml").write_text("brokers:\n- {name: local, host: localhost, port: 1883}\n", encoding="utf-8")
    data = tmp_path / "data"
    data.mkdir()
    path = data / "journal.db"
    with closing(sqlite3.connect(path)) as conn:
        conn.execute("PRAGMA user_version=42")

    def check_lock(db_file):
        assert (data / ".lock").is_file()
        return create_journal_engine(db_file)

    monkeypatch.setattr("termi_smart_chat.main.create_journal_engine", check_lock)
    assert main(["--home", str(tmp_path)]) == 2
    assert f"{path}: unsupported schema version 42" in capsys.readouterr().err
    assert not (data / ".lock").exists()


def _clone_chat_metadata() -> MetaData:
    cloned = MetaData()
    for table in t.metadata.sorted_tables:
        table.to_metadata(cloned)
    return cloned


def _raw_sqlite_engine(db_file):
    engine = create_engine(f"sqlite+pysqlite:///{db_file.as_posix()}")

    @event.listens_for(engine, "connect")
    def _pragmas(dbapi_conn, _record) -> None:
        cur = dbapi_conn.cursor()
        cur.execute("PRAGMA foreign_keys=ON")
        cur.execute("PRAGMA busy_timeout=5000")
        cur.close()

    return engine


def test_fresh_init_uses_latest_schema_without_alter(tmp_path):
    path = tmp_path / "fresh.db"
    engine = _raw_sqlite_engine(path)
    executed_sql: list[str] = []

    @event.listens_for(engine, "before_cursor_execute")
    def _record(_conn, _cursor, statement, _params, _context, _executemany) -> None:
        executed_sql.append(statement)

    try:
        initialize_schema(
            engine,
            path,
            t.metadata,
            version=CHAT_SCHEMA_VERSION,
            required_tables=("app_user", "session", "session_member", "session_message", "file_transfer"),
        )
        assert not any("ALTER TABLE" in sql.upper() for sql in executed_sql)
        assert not (tmp_path / "backups").exists()
        with engine.connect() as conn:
            assert conn.exec_driver_sql("PRAGMA user_version").scalar_one() == CHAT_SCHEMA_VERSION
    finally:
        engine.dispose()


def test_consolidated_v0_to_latest_upgrades_all_legacy_diffs_in_one_pass(tmp_path):
    path = tmp_path / "legacy-all.db"
    engine = create_sqlite_engine(path)
    with engine.begin() as conn:
        conn.exec_driver_sql("INSERT INTO app_user (id, uuid, type, name) VALUES (1, 'u1', 'local', 'Alice')")
        conn.exec_driver_sql("INSERT INTO app_user (id, uuid, type, name) VALUES (2, 'u2', 'contact', 'Bob')")
        conn.exec_driver_sql(
            "INSERT INTO session (id, uuid, type, status, owner_user_id, name) "
            "VALUES (10, 'g1', 'group', 'active', 1, 'Team')"
        )
        conn.exec_driver_sql(
            "INSERT INTO session_member (id, session_id, user_id, role, status) "
            "VALUES (100, 10, 1, 'owner', 'active')"
        )
        conn.exec_driver_sql(
            "INSERT INTO session_message (id, uuid, session_id, sender_user_id, type, content, status, sent_at) "
            "VALUES (200, 'm1', 10, 1, 'file', 'doc.txt', 'sending', '2026-11-27T00:00:00.000Z')"
        )
        conn.exec_driver_sql(
            "INSERT INTO file_transfer (id, uuid, message_id, direction, file_name, size_bytes, sha256, "
            "chunk_size, chunk_count, done_chunks, local_path, status) VALUES "
            "(300, 'f1', 200, 'send', 'doc.txt', 8, ?, 4, 2, 1, 'doc.txt', 'sending')",
            ("a" * 64,),
        )
        for table in (t.ai_web_search, t.ai_protocol_message, t.ai_function_call, t.ai_invocation, t.group_bot_context):
            table.drop(conn)
        conn.exec_driver_sql("ALTER TABLE app_user DROP COLUMN password_hint")
        conn.exec_driver_sql("ALTER TABLE file_transfer DROP COLUMN received_bits")
        conn.exec_driver_sql("ALTER TABLE session DROP COLUMN remark")
        conn.exec_driver_sql("ALTER TABLE session DROP COLUMN pinned")
        conn.exec_driver_sql("ALTER TABLE session DROP COLUMN notify_mode")
        conn.exec_driver_sql("ALTER TABLE session_member DROP COLUMN alias")
        conn.exec_driver_sql("DROP INDEX uq_session_peer")
        conn.exec_driver_sql(
            "CREATE UNIQUE INDEX uq_session_peer ON session (type, peer_user_id) WHERE peer_user_id IS NOT NULL"
        )
        conn.exec_driver_sql("PRAGMA user_version=0")
    # Keep the original connection open so committed legacy data is still in the WAL during backup.
    assert path.with_suffix(".db-wal").is_file()

    upgraded = create_sqlite_engine(path)
    engine.dispose()
    try:
        with upgraded.connect() as conn:
            assert conn.exec_driver_sql("PRAGMA user_version").scalar_one() == CHAT_SCHEMA_VERSION
            assert conn.exec_driver_sql("PRAGMA foreign_key_check").first() is None
            assert conn.execute(select(t.ai_invocation.c.id)).all() == []
        assert SqliteUserRepository(upgraded).get_local().password_hint is None
        repo = SqliteSessionRepository(upgraded)
        group = repo.get(10)
        assert group is not None and group.name == "Team" and group.remark is None
        assert group.pinned is False and group.notify_mode == "all"
        group.remark = "Local alias"
        repo.save(group)
        assert repo.list_members(10)[0].alias is None
        transfer = SqliteFileTransferRepository(upgraded).get_by_message(200)
        assert transfer is not None and transfer.received_bits == b""
        assert repo.group_bot_context_start(10, 2) == 0
    finally:
        upgraded.dispose()

    backup, = (tmp_path / "backups").glob("legacy-all-*.db")
    with closing(sqlite3.connect(backup)) as copy:
        assert copy.execute("PRAGMA user_version").fetchone() == (0,)
        assert copy.execute("SELECT name FROM session").fetchone() == ("Team",)
        assert "password_hint" not in {row[1] for row in copy.execute("PRAGMA table_info(app_user)")}
    reopened = create_sqlite_engine(path)
    try:
        assert SqliteSessionRepository(reopened).get(10).display_name == "Local alias"
    finally:
        reopened.dispose()
    assert list((tmp_path / "backups").glob("legacy-all-*.db")) == [backup]


def test_unknown_schema_missing_core_tables_is_rejected(tmp_path):
    path = tmp_path / "unknown.db"
    with closing(sqlite3.connect(path)) as conn:
        conn.execute("CREATE TABLE file_transfer (id INTEGER PRIMARY KEY, status TEXT)")
    with pytest.raises(SchemaMigrationError, match=r"unknown\.db.*missing tables"):
        create_sqlite_engine(path)
    assert not (tmp_path / "backups").exists()
    with closing(sqlite3.connect(path)) as conn:
        assert conn.execute("PRAGMA user_version").fetchone() == (0,)
        assert [row[1] for row in conn.execute("PRAGMA table_info(file_transfer)")] == ["id", "status"]


@pytest.mark.parametrize("target_version", [CHAT_SCHEMA_VERSION, CHAT_SCHEMA_VERSION + 1])
def test_future_schema_changes_auto_alter_tables_columns_and_indexes(tmp_path, target_version):
    path = tmp_path / "evolve.db"
    engine = create_sqlite_engine(path)
    with engine.begin() as conn:
        conn.execute(insert(t.app_user).values(id=1, uuid="u1", type="local", name="Alice"))
        conn.execute(insert(t.session).values(id=10, uuid="s1", type="group", status="active", owner_user_id=1))
    engine.dispose()

    evolved = _clone_chat_metadata()
    evolved.tables["app_user"].append_column(Column("avatar", TEXT))
    evolved.tables["session"].append_column(
        Column("archived", Integer, CheckConstraint("archived IN (0, 1)"), nullable=False, server_default=text("0"))
    )
    evolved.tables["session"].append_column(
        Column("parent_session_id", Integer, ForeignKey("session.id", ondelete="SET NULL"))
    )
    Table(
        "session_reaction",
        evolved,
        Column("id", Integer, primary_key=True, autoincrement=False),
        Column("session_id", Integer, ForeignKey("session.id", ondelete="CASCADE"), nullable=False),
        Column("emoji", TEXT, nullable=False),
    )
    Index("idx_session_archived", evolved.tables["session"].c.archived)
    # Remove an old named index and modify an existing named index predicate.
    evolved.tables["session_message"].indexes.clear()
    evolved.tables["ai_invocation"].indexes.clear()
    Index(
        "idx_ai_invocation_history",
        evolved.tables["ai_invocation"].c.session_id,
        evolved.tables["ai_invocation"].c.id,
    )

    eng2 = _raw_sqlite_engine(path)
    try:
        initialize_schema(
            eng2,
            path,
            evolved,
            version=target_version,
            required_tables=("app_user", "session", "session_member", "session_message", "file_transfer"),
        )
        with eng2.connect() as conn:
            assert conn.exec_driver_sql("PRAGMA user_version").scalar_one() == target_version
            row = conn.exec_driver_sql("SELECT avatar FROM app_user WHERE id=1").one()
            assert row == (None,)
            sess = conn.exec_driver_sql("SELECT archived, parent_session_id FROM session WHERE id=10").one()
            assert sess == (0, None)
            fks = conn.exec_driver_sql("PRAGMA foreign_key_list(session)").all()
            assert any(fk[2] == "session" and fk[3] == "parent_session_id" and fk[6] == "SET NULL" for fk in fks)
            indexes = {
                name: sql
                for name, sql in conn.exec_driver_sql(
                    "SELECT name, sql FROM sqlite_master WHERE type='index' AND sql IS NOT NULL"
                ).all()
            }
            assert "idx_session_archived" in indexes
            assert "idx_session_message_timeline" not in indexes
            assert "bot_name" not in indexes["idx_ai_invocation_history"]
            # Check constraint and newly created table work as declared.
            conn.exec_driver_sql("INSERT INTO session_reaction (id, session_id, emoji) VALUES (1, 10, '+1')")
        with pytest.raises(IntegrityError), eng2.begin() as conn:
            conn.exec_driver_sql("UPDATE session SET archived=2 WHERE id=10")
    finally:
        eng2.dispose()

    backups = list((tmp_path / "backups").glob("evolve-*.db"))
    assert len(backups) == 1

    # Reopening against the evolved schema is idempotent and creates no extra backup.
    eng3 = _raw_sqlite_engine(path)
    try:
        initialize_schema(
            eng3,
            path,
            evolved,
            version=target_version,
            required_tables=("app_user", "session", "session_member", "session_message", "file_transfer"),
        )
    finally:
        eng3.dispose()
    assert list((tmp_path / "backups").glob("evolve-*.db")) == backups


def test_auto_alter_rejects_unsafe_column_additions_and_unexpected_columns(tmp_path):
    path = tmp_path / "guard.db"
    create_sqlite_engine(path).dispose()

    # 1. NOT NULL column without server_default is rejected without backup or mutation.
    meta_no_default = _clone_chat_metadata()
    meta_no_default.tables["app_user"].append_column(Column("required_code", TEXT, nullable=False))
    eng = _raw_sqlite_engine(path)
    with pytest.raises(SchemaMigrationError, match=r"required_code.*without server_default"):
        initialize_schema(eng, path, meta_no_default, version=CHAT_SCHEMA_VERSION)
    assert not (tmp_path / "backups").exists()

    # 2. Inline UNIQUE column is rejected with guidance to use a named Index.
    meta_unique = _clone_chat_metadata()
    meta_unique.tables["app_user"].append_column(Column("handle", TEXT, unique=True))
    eng = _raw_sqlite_engine(path)
    with pytest.raises(SchemaMigrationError, match=r"handle.*inline UNIQUE"):
        initialize_schema(eng, path, meta_unique, version=CHAT_SCHEMA_VERSION)

    # 3. Existing extra column is rejected rather than silently dropped.
    with closing(sqlite3.connect(path)) as raw:
        raw.execute("ALTER TABLE app_user ADD COLUMN stray_col TEXT")
    eng = _raw_sqlite_engine(path)
    with pytest.raises(SchemaMigrationError, match=r"app_user.*unexpected columns.*stray_col"):
        initialize_schema(eng, path, t.metadata, version=CHAT_SCHEMA_VERSION)
    with closing(sqlite3.connect(path)) as raw:
        assert "stray_col" in {row[1] for row in raw.execute("PRAGMA table_info(app_user)")}


def test_custom_migration_hook_runs_before_auto_alter_and_rolls_back_on_error(tmp_path):
    path = tmp_path / "hook.db"
    engine = create_sqlite_engine(path)
    with engine.begin() as conn:
        conn.execute(insert(t.app_user).values(id=1, uuid="u1", type="local", name="Alice", remark="VIP"))
    engine.dispose()

    evolved = _clone_chat_metadata()
    old_remark = evolved.tables["app_user"].c.remark
    evolved.tables["app_user"]._columns.remove(old_remark)
    evolved.tables["app_user"].append_column(Column("note", TEXT))
    evolved.tables["app_user"].append_column(Column("avatar", TEXT))

    next_version = CHAT_SCHEMA_VERSION + 1

    def fail_next(conn) -> None:
        conn.exec_driver_sql("ALTER TABLE app_user RENAME COLUMN remark TO note")
        raise RuntimeError("boom")

    eng_fail = _raw_sqlite_engine(path)
    with pytest.raises(RuntimeError, match="boom"):
        initialize_schema(eng_fail, path, evolved, version=next_version, migrations={next_version: fail_next})
    eng_fail.dispose()
    with closing(sqlite3.connect(path)) as raw:
        cols = {row[1] for row in raw.execute("PRAGMA table_info(app_user)")}
        assert "remark" in cols and "note" not in cols and "avatar" not in cols
        assert raw.execute("PRAGMA user_version").fetchone() == (CHAT_SCHEMA_VERSION,)

    def rename_next(conn) -> None:
        conn.exec_driver_sql("ALTER TABLE app_user RENAME COLUMN remark TO note")

    eng_ok = _raw_sqlite_engine(path)
    try:
        initialize_schema(eng_ok, path, evolved, version=next_version, migrations={next_version: rename_next})
        with eng_ok.connect() as conn:
            assert conn.exec_driver_sql("PRAGMA user_version").scalar_one() == next_version
            assert conn.exec_driver_sql("SELECT note, avatar FROM app_user WHERE id=1").one() == ("VIP", None)
    finally:
        eng_ok.dispose()

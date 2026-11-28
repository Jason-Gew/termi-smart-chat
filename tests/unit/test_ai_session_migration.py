import sqlite3
from contextlib import closing

import pytest
from sqlalchemy import insert, select
from sqlalchemy.exc import IntegrityError

from termi_smart_chat.main import main
from termi_smart_chat.repository import tables as t
from termi_smart_chat.repository.journal_tables import create_journal_engine
from termi_smart_chat.repository.migrations import SchemaMigrationError
from termi_smart_chat.repository.sqlite_repository import (
    SqliteSessionRepository, SqliteUserRepository, create_sqlite_engine,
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


def test_legacy_columns_and_ai_tables_are_migrated_once(tmp_path):
    path = tmp_path / "legacy-remark.db"
    engine = create_sqlite_engine(path)
    with engine.begin() as conn:
        conn.execute(insert(t.app_user).values(id=1, uuid="u", type="local", name="u"))
        conn.execute(insert(t.session).values(id=2, uuid="g", type="group", status="active", owner_user_id=1, name="Original"))
        conn.exec_driver_sql("ALTER TABLE session DROP COLUMN remark")
        conn.exec_driver_sql("ALTER TABLE app_user DROP COLUMN password_hint")
        for table in (t.ai_web_search, t.ai_protocol_message, t.ai_function_call, t.ai_invocation):
            table.drop(conn)
        conn.exec_driver_sql("PRAGMA user_version=0")
    # Keep the original connection open so the committed legacy data is still in the WAL.
    assert path.with_suffix(".db-wal").is_file()
    upgraded = create_sqlite_engine(path)
    engine.dispose()
    engine = upgraded
    assert SqliteUserRepository(engine).get_local().password_hint is None
    repo = SqliteSessionRepository(engine)
    group = repo.get(2)
    assert group.name == "Original" and group.remark is None
    group.remark = "Local alias"
    repo.save(group)
    with engine.connect() as conn:
        assert conn.exec_driver_sql("PRAGMA user_version").scalar_one() == 2
        assert conn.execute(select(t.ai_invocation.c.id)).all() == []
    engine.dispose()
    backup, = (tmp_path / "backups").glob("legacy-remark-*.db")
    with closing(sqlite3.connect(backup)) as copy:
        assert copy.execute("PRAGMA user_version").fetchone() == (0,)
        assert copy.execute("SELECT name FROM session").fetchone() == ("Original",)
        assert "password_hint" not in {row[1] for row in copy.execute("PRAGMA table_info(app_user)")}
    engine = create_sqlite_engine(path)
    assert SqliteSessionRepository(engine).get(2).display_name == "Local alias"
    assert list((tmp_path / "backups").glob("*.db")) == [backup]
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

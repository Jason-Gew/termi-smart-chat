import pytest
from sqlalchemy import insert, select
from sqlalchemy.exc import IntegrityError

from termi_smart_chat.repository import tables as t
from termi_smart_chat.repository.sqlite_repository import create_sqlite_engine
from termi_smart_chat.util.time import utc_now


def test_legacy_peer_index_migration_preserves_data_and_direct_uniqueness(tmp_path):
    path = tmp_path / "legacy.db"
    engine = create_sqlite_engine(path)
    with engine.begin() as conn:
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


def test_session_remark_migration_is_idempotent(tmp_path):
    from termi_smart_chat.repository.sqlite_repository import SqliteSessionRepository
    path = tmp_path / "legacy-remark.db"
    engine = create_sqlite_engine(path)
    with engine.begin() as conn:
        conn.execute(insert(t.app_user).values(id=1, uuid="u", type="local", name="u"))
        conn.execute(insert(t.session).values(id=2, uuid="g", type="group", status="active", owner_user_id=1, name="Original"))
        conn.exec_driver_sql("ALTER TABLE session DROP COLUMN remark")
    engine.dispose()
    engine = create_sqlite_engine(path)
    repo = SqliteSessionRepository(engine)
    group = repo.get(2)
    assert group.name == "Original" and group.remark is None
    group.remark = "Local alias"
    repo.save(group)
    engine.dispose()
    engine = create_sqlite_engine(path)
    assert SqliteSessionRepository(engine).get(2).display_name == "Local alias"
    engine.dispose()

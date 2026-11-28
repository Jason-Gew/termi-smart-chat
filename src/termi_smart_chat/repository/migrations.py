import os
import sqlite3
from collections.abc import Callable, Sequence
from contextlib import closing
from pathlib import Path
from tempfile import mkstemp

from sqlalchemy import Connection, Engine, MetaData, inspect
from sqlalchemy.exc import DBAPIError, SQLAlchemyError
from sqlalchemy.schema import CreateIndex

from termi_smart_chat.util.time import utc_now


class SchemaMigrationError(RuntimeError):
    pass


def _backup(db_file: Path) -> None:
    directory = db_file.parent / "backups"
    directory.mkdir(exist_ok=True)
    timestamp = utc_now().strftime("%Y%m%d-%H%M%S")
    fd, staging_name = mkstemp(suffix=".tmp", dir=directory)
    os.close(fd)
    staging = Path(staging_name)
    try:
        source_uri = db_file.resolve().as_uri() + "?mode=ro"
        with closing(sqlite3.connect(source_uri, uri=True)) as source, closing(sqlite3.connect(staging)) as copy:
            source.backup(copy)
        staging.replace(directory / f"{db_file.stem}-{timestamp}-{staging.stem}.db")
    finally:
        staging.unlink(missing_ok=True)


def _validate_tables(conn: Connection, metadata: MetaData, added_columns: dict[str, dict[str, str]],
                     optional_tables: Sequence[str]) -> None:
    schema = inspect(conn)
    existing = set(schema.get_table_names())
    unexpected = existing - metadata.tables.keys()
    missing = metadata.tables.keys() - existing - set(optional_tables)
    if unexpected or missing:
        raise SchemaMigrationError(f"unexpected tables: {sorted(unexpected)}; missing tables: {sorted(missing)}")

    for table in metadata.sorted_tables:
        if table.name not in existing:
            continue
        actual = {column["name"]: column for column in schema.get_columns(table.name)}
        expected = set(table.c.keys())
        unexpected = actual.keys() - expected
        missing = expected - actual.keys() - added_columns.get(table.name, {}).keys()
        if unexpected or missing:
            raise SchemaMigrationError(
                f"{table.name}: unexpected columns: {sorted(unexpected)}; missing columns: {sorted(missing)}"
            )
        for name, column in actual.items():
            expected_column = table.c[name]
            if (column["type"].compile(dialect=conn.dialect) != expected_column.type.compile(dialect=conn.dialect)
                    or bool(column["primary_key"]) != expected_column.primary_key):
                raise SchemaMigrationError(f"{table.name}.{name}: unexpected column type or primary key")


def _normalized_sql(sql: str) -> str:
    return "".join(sql.lower().split())


def _sync_indexes(conn: Connection, metadata: MetaData, legacy: dict[str, str] | None = None) -> None:
    index_sql = dict(conn.exec_driver_sql("SELECT name, sql FROM sqlite_master WHERE type = 'index'").all())
    for table in metadata.sorted_tables:
        for index in table.indexes:
            previous = index_sql.get(index.name)
            expected = str(CreateIndex(index).compile(dialect=conn.dialect))
            if previous is not None and _normalized_sql(previous) == _normalized_sql(expected):
                continue
            if legacy is None or (previous is not None and _normalized_sql(previous) != legacy.get(index.name)):
                raise SchemaMigrationError(f"unexpected or missing index: {index.name}")
            if previous is not None:
                index.drop(conn)
            index.create(conn)


def upgrade_v1(conn: Connection, metadata: MetaData, *, added_columns: dict[str, dict[str, str]] | None = None,
               new_tables: Sequence[str] = (), legacy_indexes: dict[str, str] | None = None) -> None:
    additions = added_columns or {}
    tables = inspect(conn).get_table_names()
    if tables:
        _validate_tables(conn, metadata, additions, new_tables)
        schema = inspect(conn)
        for table, definitions in additions.items():
            existing = {column["name"] for column in schema.get_columns(table)}
            for column, definition in definitions.items():
                if column not in existing:
                    conn.exec_driver_sql(f"ALTER TABLE {table} ADD COLUMN {column} {definition}")
    metadata.create_all(conn)
    legacy = {name: _normalized_sql(sql) for name, sql in (legacy_indexes or {}).items()}
    _sync_indexes(conn, metadata, legacy)


def initialize_schema(engine: Engine, db_file: Path | None, metadata: MetaData,
                      migrations: Sequence[Callable[[Connection], None]]) -> None:
    version = len(migrations)
    location = str(db_file) if db_file is not None else ":memory:"
    try:
        if db_file is not None:
            db_file.parent.mkdir(parents=True, exist_ok=True)
        with engine.connect() as conn:
            # sqlite3's legacy transaction mode does not start a transaction for DDL.
            conn.exec_driver_sql("BEGIN IMMEDIATE")
            current = conn.exec_driver_sql("PRAGMA user_version").scalar_one()
            if not 0 <= current <= version:
                raise SchemaMigrationError(f"unsupported schema version {current} (supported: 0–{version})")
            if current < version and db_file is not None and db_file.stat().st_size:
                # Read committed pages, including the WAL, using a separate connection.
                _backup(db_file)
            for migration in migrations[current:]:
                migration(conn)
            _validate_tables(conn, metadata, {}, ())
            _sync_indexes(conn, metadata)
            if current < version:
                violation = conn.exec_driver_sql("PRAGMA foreign_key_check").first()
                if violation is not None:
                    raise SchemaMigrationError(f"foreign key violation in {violation[0]}")
                conn.exec_driver_sql(f"PRAGMA user_version={version}")
            conn.commit()
            if db_file is not None:
                conn.exec_driver_sql("PRAGMA journal_mode=WAL")
    except (OSError, sqlite3.Error, SQLAlchemyError, SchemaMigrationError) as error:
        engine.dispose()
        detail = error.orig if isinstance(error, DBAPIError) else error
        raise SchemaMigrationError(f"{location}: {detail}") from error

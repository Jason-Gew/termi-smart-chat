import os
import sqlite3
from collections.abc import Callable, Mapping, Sequence
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path
from tempfile import mkstemp

from sqlalchemy import Column, Connection, Engine, ForeignKey, Index, Inspector, MetaData, Table, inspect
from sqlalchemy.engine.interfaces import ReflectedColumn
from sqlalchemy.exc import DBAPIError, SQLAlchemyError
from sqlalchemy.schema import CreateColumn, CreateIndex

from termi_smart_chat.util.time import utc_now


class SchemaMigrationError(RuntimeError):
    pass


@dataclass(frozen=True)
class _SchemaPlan:
    missing_tables: tuple[Table, ...]
    added_columns: tuple[tuple[Table, tuple[Column, ...]], ...]
    drop_indexes: tuple[str, ...]
    sync_indexes: tuple[tuple[Index, bool], ...]

    @property
    def has_changes(self) -> bool:
        return bool(self.missing_tables or self.added_columns or self.drop_indexes or self.sync_indexes)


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


def _normalized_sql(sql: str) -> str:
    return "".join(sql.lower().split())


def _column_type(column_type, dialect) -> str:
    return column_type.compile(dialect=dialect).upper()


def _existing_named_indexes(conn: Connection) -> dict[str, tuple[str, str]]:
    rows = conn.exec_driver_sql(
        "SELECT name, tbl_name, sql FROM sqlite_master WHERE type = 'index' AND sql IS NOT NULL"
    ).all()
    return {name: (tbl_name, sql) for name, tbl_name, sql in rows}


def _ensure_auto_addable(table: Table, column: Column) -> None:
    if column.primary_key:
        raise SchemaMigrationError(f"{table.name}.{column.name}: cannot auto-add primary key column")
    if column.unique:
        raise SchemaMigrationError(
            f"{table.name}.{column.name}: cannot auto-add inline UNIQUE column; use a named unique Index instead"
        )
    if not column.nullable and column.server_default is None:
        raise SchemaMigrationError(
            f"{table.name}.{column.name}: cannot auto-add NOT NULL column without server_default"
        )


def _inspector(conn: Connection) -> Inspector:
    inspector = inspect(conn)
    if inspector is None:
        raise SchemaMigrationError("unable to inspect SQLite connection")
    return inspector


def _fk_target(fk: ForeignKey) -> tuple[str, str]:
    target_table, target_col = fk.target_fullname.rsplit(".", 1)
    return target_table, target_col


def _compile_add_column(conn: Connection, column: Column) -> str:
    ddl = str(CreateColumn(column).compile(dialect=conn.dialect))
    preparer = conn.dialect.identifier_preparer
    for fk in sorted(column.foreign_keys, key=_fk_target):
        target_table, target_col = _fk_target(fk)
        clause = f" REFERENCES {preparer.quote(target_table)} ({preparer.quote(target_col)})"
        if fk.onupdate:
            clause += f" ON UPDATE {fk.onupdate}"
        if fk.ondelete:
            clause += f" ON DELETE {fk.ondelete}"
        ddl += clause
    return ddl


def _validate_column_specs(
    conn: Connection,
    schema: Inspector,
    table: Table,
    actual: Mapping[str, ReflectedColumn],
) -> None:
    pk_columns = set(schema.get_pk_constraint(table.name)["constrained_columns"])
    for name, column in actual.items():
        expected_column = table.c[name]
        if (
            _column_type(column["type"], conn.dialect) != _column_type(expected_column.type, conn.dialect)
            or (name in pk_columns) != expected_column.primary_key
        ):
            raise SchemaMigrationError(f"{table.name}.{name}: unexpected column type or primary key")


def _plan_sync(conn: Connection, metadata: MetaData, required_tables: Sequence[str]) -> _SchemaPlan:
    schema = _inspector(conn)
    existing_tables = set(schema.get_table_names())
    unexpected_tables = existing_tables - metadata.tables.keys()
    missing_required = set(required_tables) - existing_tables
    if unexpected_tables or missing_required:
        raise SchemaMigrationError(
            f"unexpected tables: {sorted(unexpected_tables)}; missing tables: {sorted(missing_required)}"
        )

    missing_tables = tuple(table for table in metadata.sorted_tables if table.name not in existing_tables)
    added_columns: list[tuple[Table, tuple[Column, ...]]] = []

    for table in metadata.sorted_tables:
        if table.name not in existing_tables:
            continue
        actual = {column["name"]: column for column in schema.get_columns(table.name)}
        expected = set(table.c.keys())
        unexpected_columns = actual.keys() - expected
        if unexpected_columns:
            raise SchemaMigrationError(
                f"{table.name}: unexpected columns: {sorted(unexpected_columns)}; missing columns: []"
            )
        _validate_column_specs(conn, schema, table, actual)
        missing = tuple(column for column in table.columns if column.name not in actual)
        for column in missing:
            _ensure_auto_addable(table, column)
        if missing:
            added_columns.append((table, missing))

    expected_index_tables: dict[str, str] = {
        index.name: table.name
        for table in metadata.sorted_tables
        for index in table.indexes
        if index.name is not None
    }
    named_indexes = _existing_named_indexes(conn)

    drop_indexes = tuple(
        sorted(
            name
            for name, (tbl_name, _sql) in named_indexes.items()
            if tbl_name in metadata.tables and expected_index_tables.get(name) != tbl_name
        )
    )
    dropped_set = set(drop_indexes)

    sync_indexes: list[tuple[Index, bool]] = []
    for table in metadata.sorted_tables:
        if table.name not in existing_tables:
            continue
        for index in table.indexes:
            if index.name is None:
                continue
            expected_sql = str(CreateIndex(index).compile(dialect=conn.dialect))
            existing = named_indexes.get(index.name)
            if existing is None or index.name in dropped_set:
                sync_indexes.append((index, False))
            elif _normalized_sql(existing[1]) != _normalized_sql(expected_sql):
                sync_indexes.append((index, True))

    return _SchemaPlan(
        missing_tables=missing_tables,
        added_columns=tuple(added_columns),
        drop_indexes=drop_indexes,
        sync_indexes=tuple(sync_indexes),
    )


def _apply_plan(conn: Connection, plan: _SchemaPlan) -> None:
    preparer = conn.dialect.identifier_preparer
    for index_name in plan.drop_indexes:
        conn.exec_driver_sql(f"DROP INDEX {preparer.quote(index_name)}")
    for table in plan.missing_tables:
        table.create(conn)
    for table, columns in plan.added_columns:
        quoted_table = preparer.quote(table.name)
        for column in columns:
            conn.exec_driver_sql(f"ALTER TABLE {quoted_table} ADD COLUMN {_compile_add_column(conn, column)}")
    for index, needs_drop in plan.sync_indexes:
        if needs_drop:
            index.drop(conn)
        index.create(conn)


def _validate_final(conn: Connection, metadata: MetaData) -> None:
    schema = _inspector(conn)
    existing_tables = set(schema.get_table_names())
    unexpected_tables = existing_tables - metadata.tables.keys()
    missing_tables = metadata.tables.keys() - existing_tables
    if unexpected_tables or missing_tables:
        raise SchemaMigrationError(
            f"unexpected tables: {sorted(unexpected_tables)}; missing tables: {sorted(missing_tables)}"
        )

    for table in metadata.sorted_tables:
        actual = {column["name"]: column for column in schema.get_columns(table.name)}
        expected = set(table.c.keys())
        unexpected_columns = actual.keys() - expected
        missing_columns = expected - actual.keys()
        if unexpected_columns or missing_columns:
            raise SchemaMigrationError(
                f"{table.name}: unexpected columns: {sorted(unexpected_columns)}; "
                f"missing columns: {sorted(missing_columns)}"
            )
        _validate_column_specs(conn, schema, table, actual)

    named_indexes = _existing_named_indexes(conn)
    expected_index_names = {
        index.name
        for table in metadata.sorted_tables
        for index in table.indexes
        if index.name is not None
    }
    for name, (tbl_name, _sql) in named_indexes.items():
        if tbl_name in metadata.tables and name not in expected_index_names:
            raise SchemaMigrationError(f"unexpected index: {name}")
    for table in metadata.sorted_tables:
        for index in table.indexes:
            if index.name is None:
                continue
            existing = named_indexes.get(index.name)
            expected_sql = str(CreateIndex(index).compile(dialect=conn.dialect))
            if existing is None or existing[0] != table.name or _normalized_sql(existing[1]) != _normalized_sql(expected_sql):
                raise SchemaMigrationError(f"unexpected or missing index: {index.name}")


def _finalize_sync(conn: Connection, metadata: MetaData, current: int, version: int) -> None:
    _validate_final(conn, metadata)
    violation = conn.exec_driver_sql("PRAGMA foreign_key_check").first()
    if violation is not None:
        raise SchemaMigrationError(f"foreign key violation in {violation[0]}")
    if current < version:
        conn.exec_driver_sql(f"PRAGMA user_version={version}")


def initialize_schema(
    engine: Engine,
    db_file: Path | None,
    metadata: MetaData,
    *,
    version: int,
    required_tables: Sequence[str] = (),
    migrations: Mapping[int, Callable[[Connection], None]] | None = None,
) -> None:
    if version < 0:
        raise ValueError(f"invalid schema version: {version}")
    if migrations and any(ver <= 0 or ver > version for ver in migrations):
        raise ValueError(f"migration versions must be within 1–{version}")

    location = str(db_file) if db_file is not None else ":memory:"
    try:
        if db_file is not None:
            db_file.parent.mkdir(parents=True, exist_ok=True)
        with engine.connect() as conn:
            # sqlite3's legacy transaction mode does not start a transaction for DDL.
            conn.exec_driver_sql("BEGIN IMMEDIATE")
            try:
                current = conn.exec_driver_sql("PRAGMA user_version").scalar_one()
                if not 0 <= current <= version:
                    raise SchemaMigrationError(f"unsupported schema version {current} (supported: 0–{version})")

                existing_tables = _inspector(conn).get_table_names()
                if not existing_tables:
                    metadata.create_all(conn)
                    _validate_final(conn, metadata)
                    if current < version:
                        conn.exec_driver_sql(f"PRAGMA user_version={version}")
                else:
                    pending_hooks = [
                        migrations[ver] for ver in sorted(migrations or ()) if current < ver <= version
                    ]
                    if pending_hooks:
                        missing_required = set(required_tables) - set(existing_tables)
                        if missing_required:
                            raise SchemaMigrationError(
                                f"unexpected tables: []; missing tables: {sorted(missing_required)}"
                            )
                        if db_file is not None and db_file.stat().st_size:
                            # Read committed pages, including the WAL, using a separate connection.
                            _backup(db_file)
                        for hook in pending_hooks:
                            hook(conn)
                        plan = _plan_sync(conn, metadata, required_tables)
                        if plan.has_changes:
                            _apply_plan(conn, plan)
                        _finalize_sync(conn, metadata, current, version)
                    else:
                        plan = _plan_sync(conn, metadata, required_tables)
                        if current < version or plan.has_changes:
                            if db_file is not None and db_file.stat().st_size:
                                _backup(db_file)
                            if plan.has_changes:
                                _apply_plan(conn, plan)
                            _finalize_sync(conn, metadata, current, version)
                conn.commit()
            except BaseException:
                conn.rollback()
                raise
            if db_file is not None:
                conn.exec_driver_sql("PRAGMA journal_mode=WAL")

    except (OSError, sqlite3.Error, SQLAlchemyError, SchemaMigrationError) as error:
        engine.dispose()
        detail = error.orig if isinstance(error, DBAPIError) else error
        raise SchemaMigrationError(f"{location}: {detail}") from error

    except BaseException:
        engine.dispose()
        raise

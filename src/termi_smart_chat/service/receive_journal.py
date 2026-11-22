"""接收 WAL：data/journal.db 一行一条投递。file/tmp 里的旧 message-*.log 只在启动时导入。"""

import asyncio
import base64
import hashlib
import json
import os
import re
from collections.abc import AsyncIterator
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from pathlib import Path

from loguru import logger
from pydantic import ValidationError
from sqlalchemy import delete, func, insert, select, update

from termi_smart_chat.model.journal import TERMINAL_STATES, JournalEntry, JournalState, JournalStateType
from termi_smart_chat.model.message import IncomingMessage, canonical_json
from termi_smart_chat.repository.journal_tables import create_journal_engine, receive_journal
from termi_smart_chat.service.base import ReceiveJournal
from termi_smart_chat.util.time import format_utc, parse_utc, utc_now

RECORD_VERSION = 1
FILE_RE = re.compile(r"^message-(\d+)\.log$")
DATE_RE = re.compile(r"^\d{8}$")
DEFAULT_MAX_TOTAL_BYTES = 1024 * 1024 * 1024
_DELETE_BATCH = 400
_TERMINAL_VALUES = tuple(state.value for state in TERMINAL_STATES)


class JournalFullError(OSError):
    pass


def _checksum(record: dict) -> str:
    body = {k: v for k, v in record.items() if k != "checksum"}
    return hashlib.sha256(canonical_json(body)).hexdigest()


def _payload_sha256(payload: bytes) -> str:
    return hashlib.sha256(payload).hexdigest()


def _state_json(state: JournalState) -> str:
    return json.dumps(state.model_dump(mode="json", exclude_none=True), ensure_ascii=False, separators=(",", ":"))


def _record_line(no: int, record_type: str, data: dict) -> bytes:
    record = {"v": RECORD_VERSION, "no": no, "at": format_utc(utc_now()), "type": str(record_type), "data": data}
    record["checksum"] = _checksum(record)
    return canonical_json(record) + b"\n"


class _ParsedFile:
    def __init__(self, journal_id: str, path: Path) -> None:
        self.journal_id = journal_id
        self.path = path
        self.records: list[dict] = []
        self.valid_bytes = 0
        self.corrupt = False


def _parse_legacy(journal_id: str, path: Path) -> _ParsedFile:
    parsed = _ParsedFile(journal_id, path)
    raw = path.read_bytes()
    offset = 0
    while offset < len(raw):
        end = raw.find(b"\n", offset)
        if end < 0:
            break
        line = raw[offset:end]
        try:
            record = json.loads(line)
            ok = (isinstance(record, dict) and record.get("checksum") == _checksum(record)
                  and record.get("no") == len(parsed.records) + 1)
        except (json.JSONDecodeError, UnicodeDecodeError):
            ok = False
        if not ok:
            if raw.find(b"\n", end + 1) >= 0 or not parsed.records:
                parsed.corrupt = True
            break
        parsed.records.append(record)
        offset = end + 1
    parsed.valid_bytes = offset
    if not parsed.records:
        parsed.corrupt = True
    return parsed


def _legacy_entry(parsed: _ParsedFile) -> JournalEntry | None:
    first = parsed.records[0]
    if first.get("type") != JournalStateType.RECEIVED:
        return None
    data = first["data"]
    try:
        states = [JournalState.model_validate(r["data"]) for r in parsed.records[1:]]
    except ValidationError:
        logger.error("journal {} has invalid state records", parsed.journal_id)
        return None
    received_at = parse_utc(data["received_at"])
    incoming = IncomingMessage(
        broker=data["broker"], endpoint=data["endpoint"], generation=-1, mid=-1, qos=data["qos"],
        topic=data["topic"], payload=base64.b64decode(data["payload"]), retain=data["retain"],
        received_at=received_at, recovered=True,
    )
    last = states[-1] if states else JournalState(type=JournalStateType.RECEIVED)
    return JournalEntry(journal_id=parsed.journal_id, user_uuid=data["user_uuid"], incoming=incoming,
                        state=last, states=states, first_received_at=received_at)


def _scan_legacy(tmp_dir: Path) -> list[tuple[_ParsedFile, JournalEntry | None]]:
    result = []
    if not tmp_dir.exists():
        return result
    for day_dir in sorted(p for p in tmp_dir.iterdir() if p.is_dir() and DATE_RE.match(p.name)):
        files = sorted((int(m.group(1)), p) for p in day_dir.iterdir() if (m := FILE_RE.match(p.name)))
        for seq, path in files:
            journal_id = f"{day_dir.name}/message-{seq}"
            parsed = _parse_legacy(journal_id, path)
            if parsed.corrupt:
                logger.error("journal {} is corrupt, quarantined", journal_id)
                os.replace(path, path.with_suffix(".bad"))
                continue
            if parsed.valid_bytes < path.stat().st_size:
                logger.warning("journal {} has a partial tail, truncated", journal_id)
                with open(path, "r+b") as f:
                    f.truncate(parsed.valid_bytes)
                    f.flush()
                    os.fsync(f.fileno())
            result.append((parsed, _legacy_entry(parsed)))
    return result


def _remove_empty_day_dirs(tmp_dir: Path) -> None:
    if not tmp_dir.exists():
        return
    for day_dir in tmp_dir.iterdir():
        if day_dir.is_dir() and DATE_RE.match(day_dir.name) and not any(day_dir.iterdir()):
            day_dir.rmdir()


def _row_values(journal_id: str, user_uuid: str, incoming: IncomingMessage, state: JournalState,
                state_at) -> dict:
    return {
        "id": journal_id,
        "user_uuid": user_uuid,
        "broker": incoming.broker,
        "endpoint": incoming.endpoint,
        "topic": incoming.topic,
        "qos": incoming.qos,
        "retain": incoming.retain,
        "received_at": incoming.received_at,
        "payload": incoming.payload,
        "payload_sha256": _payload_sha256(incoming.payload),
        "state_type": state.type.value,
        "state_json": _state_json(state),
        "state_at": state_at,
    }


class SqliteReceiveJournal(ReceiveJournal):
    """data/journal.db 的 receive_journal 表。每次投递一行，状态原地更新。"""

    def __init__(self, db_file: Path, tmp_dir: Path, user_uuid: str, retention: timedelta,
                 max_total_bytes: int = DEFAULT_MAX_TOTAL_BYTES) -> None:
        self._db_file = db_file
        self._dir = tmp_dir
        self._user_uuid = user_uuid
        self._retention = retention
        self._max_total = max_total_bytes
        self._executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="wal")
        self._engine = None
        self._next_num: int | None = None
        self._total_bytes: int | None = None
        self._imported = False
        self._closed = False

    async def _run(self, fn, *args):
        return await asyncio.get_running_loop().run_in_executor(self._executor, fn, *args)

    def _ensure(self):
        if self._engine is None:
            self._engine = create_journal_engine(self._db_file)
        if not self._imported:
            self._import_legacy()
            self._imported = True
            self._next_num = None
            self._total_bytes = None
        if self._next_num is None:
            with self._engine.connect() as conn:
                self._load_next_num(conn)
        return self._engine

    def _load_next_num(self, conn) -> None:
        highest = 0
        for journal_id in conn.execute(select(receive_journal.c.id)).scalars():
            if journal_id.isdigit():
                highest = max(highest, int(journal_id))
        self._next_num = highest

    def _alloc_id(self) -> str:
        assert self._next_num is not None
        self._next_num += 1
        return str(self._next_num)

    def _ensure_total(self, conn) -> int:
        if self._total_bytes is None:
            value = conn.execute(
                select(func.coalesce(func.sum(func.length(receive_journal.c.payload)), 0))).scalar_one()
            self._total_bytes = int(value)
        return self._total_bytes

    def _import_legacy(self) -> None:
        imported = 0
        for parsed, entry in _scan_legacy(self._dir):
            if entry is None:
                continue
            with self._engine.begin() as conn:
                exists = conn.execute(
                    select(receive_journal.c.id).where(receive_journal.c.id == entry.journal_id)).first()
                if exists is None:
                    conn.execute(insert(receive_journal).values(**_row_values(
                        entry.journal_id, entry.user_uuid, entry.incoming, entry.state,
                        parse_utc(parsed.records[-1]["at"]))))
            parsed.path.unlink(missing_ok=True)
            imported += 1
        _remove_empty_day_dirs(self._dir)
        if imported:
            logger.info("imported {} legacy journal files", imported)

    async def append_received(self, incoming: IncomingMessage) -> str:
        return await self._run(self._write_received, incoming)

    async def append_state(self, journal_id: str, state: JournalState) -> None:
        await self._run(self._write_state, journal_id, state)

    def _write_received(self, incoming: IncomingMessage) -> str:
        engine = self._ensure()
        journal_id = self._alloc_id()
        state = JournalState(type=JournalStateType.RECEIVED)
        try:
            with engine.begin() as conn:
                if self._ensure_total(conn) + len(incoming.payload) > self._max_total:
                    raise JournalFullError("receive journal is full")
                conn.execute(insert(receive_journal).values(**_row_values(
                    journal_id, self._user_uuid, incoming, state, utc_now())))
        except Exception as exc:
            self._total_bytes = None
            if self._next_num is not None and journal_id == str(self._next_num):
                self._next_num -= 1
            if isinstance(exc, OSError):
                raise
            raise OSError(str(exc)) from exc
        self._total_bytes = (self._total_bytes or 0) + len(incoming.payload)
        return journal_id

    def _write_state(self, journal_id: str, state: JournalState) -> None:
        engine = self._ensure()
        try:
            with engine.begin() as conn:
                result = conn.execute(
                    update(receive_journal).where(receive_journal.c.id == journal_id).values(
                        state_type=state.type.value, state_json=_state_json(state), state_at=utc_now()))
                if result.rowcount == 0:
                    raise OSError(f"journal id not found: {journal_id}")
        except OSError:
            raise
        except Exception as exc:
            raise OSError(str(exc)) from exc

    def _read_open(self) -> list[JournalEntry]:
        engine = self._ensure()
        stmt = (
            select(receive_journal)
            .where(
                receive_journal.c.user_uuid == self._user_uuid,
                receive_journal.c.state_type.not_in(_TERMINAL_VALUES),
            )
            .order_by(receive_journal.c.received_at, receive_journal.c.id)
        )
        with engine.connect() as conn:
            rows = conn.execute(stmt).mappings().all()
        entries: list[JournalEntry] = []
        for row in rows:
            payload = bytes(row["payload"])
            if _payload_sha256(payload) != row["payload_sha256"]:
                logger.error("journal {} payload checksum mismatch, skipped", row["id"])
                continue
            try:
                state = JournalState.model_validate_json(row["state_json"])
            except ValidationError:
                logger.error("journal {} has invalid state records", row["id"])
                continue
            if state.type.value != row["state_type"]:
                logger.error("journal {} state type mismatch, skipped", row["id"])
                continue
            incoming = IncomingMessage(
                broker=row["broker"], endpoint=row["endpoint"], generation=-1, mid=-1, qos=row["qos"],
                topic=row["topic"], payload=payload, retain=row["retain"],
                received_at=row["received_at"], recovered=True,
            )
            states = [] if state.type == JournalStateType.RECEIVED else [state]
            entries.append(JournalEntry(
                journal_id=row["id"], user_uuid=row["user_uuid"], incoming=incoming, state=state,
                states=states, first_received_at=row["received_at"]))
        return entries

    async def recover(self) -> AsyncIterator[JournalEntry]:
        for entry in await self._run(self._read_open):
            yield entry

    async def cleanup(self) -> None:
        await self._run(self._cleanup)

    def _cleanup(self) -> None:
        engine = self._ensure()
        now = utc_now()
        with engine.connect() as conn:
            rows = conn.execute(
                select(receive_journal.c.id, receive_journal.c.received_at, receive_journal.c.state_at)
                .where(receive_journal.c.state_type.in_(_TERMINAL_VALUES))).mappings().all()
        doomed = [
            row["id"] for row in rows
            if now - row["received_at"] >= self._retention and now - row["state_at"] >= timedelta(days=1)
        ]
        if not doomed:
            return
        with engine.begin() as conn:
            for start in range(0, len(doomed), _DELETE_BATCH):
                conn.execute(delete(receive_journal).where(
                    receive_journal.c.id.in_(doomed[start:start + _DELETE_BATCH])))
        self._total_bytes = None
        logger.info("journal cleanup removed {} rows", len(doomed))

    async def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        try:
            await self._run(self._close)
        finally:
            self._executor.shutdown(wait=False, cancel_futures=True)

    def _close(self) -> None:
        if self._engine is not None:
            self._engine.dispose()
            self._engine = None


def journal_retention(session_expiry_hours: int) -> timedelta:
    return max(timedelta(hours=session_expiry_hours) + timedelta(days=1), timedelta(days=7))

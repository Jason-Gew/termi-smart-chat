"""AI protocol, function call and search persistence. No database status enums."""
from abc import ABC, abstractmethod

from sqlalchemy import func, insert, select, update

from termi_smart_chat.repository.tables import (
    ai_context_summary as summaries, ai_function_call as calls, ai_invocation as invocations,
    ai_protocol_message as protocol, ai_web_search as searches,
)
from termi_smart_chat.util.id_generator import Snowflake
from termi_smart_chat.util.time import utc_now


class AIContextRepository(ABC):

    @abstractmethod
    def begin(self, **values) -> int: ...

    @abstractmethod
    def append(self, invocation_id: int, payload: dict) -> None: ...

    @abstractmethod
    def finish(self, invocation_id: int, status: str) -> None: ...

    @abstractmethod
    def history(self, session_id: int, bot_name: str, fingerprint: str, visible_ids: set[int]) -> dict[int, list[dict]]: ...

    @abstractmethod
    def recover(self) -> None: ...

    @abstractmethod
    def latest_summary(self, session_id: int, bot_name: str, *, after_message_id: int = 0) -> dict | None: ...

    @abstractmethod
    def save_summary(self, **values) -> int: ...

    @abstractmethod
    def summary_count(self, session_id: int, bot_name: str, *, after_message_id: int = 0) -> int: ...


class ToolCallRepository(ABC):

    @abstractmethod
    def get_call(self, call_id: int) -> dict: ...

    @abstractmethod
    def create_call(self, **values) -> int: ...

    @abstractmethod
    def start_call(self, call_id: int, arguments: dict | None) -> None: ...

    @abstractmethod
    def finish_call(self, call_id: int, values: dict, search: dict | None) -> None: ...


class WebSearchRepository(ABC):

    @abstractmethod
    def get_search(self, call_id: int) -> dict | None: ...


class SqliteAIRepository(AIContextRepository, ToolCallRepository, WebSearchRepository):
    """One transaction completes the tool and its search detail together."""
    def __init__(self, engine, ids: Snowflake):
        self.engine, self.ids = engine, ids

    def begin(self, **values) -> int:
        identifier = self.ids.next_id()
        with self.engine.begin() as conn:
            conn.execute(insert(invocations).values(id=identifier, status="running", **values))
        return identifier

    def append(self, invocation_id: int, payload: dict) -> None:
        with self.engine.begin() as conn:
            sequence = conn.execute(select(protocol.c.sequence).where(
                protocol.c.ai_invocation_id == invocation_id).order_by(protocol.c.sequence.desc()).limit(1)).scalar()
            conn.execute(insert(protocol).values(id=self.ids.next_id(), ai_invocation_id=invocation_id,
                                                 sequence=0 if sequence is None else sequence + 1, payload=payload))

    def finish(self, invocation_id: int, status: str) -> None:
        with self.engine.begin() as conn:
            conn.execute(update(invocations).where(invocations.c.id == invocation_id).values(
                status=status, updated_at=utc_now()))
            conn.execute(update(calls).where(calls.c.ai_invocation_id == invocation_id,
                                             calls.c.status.in_(["waiting", "running"])).values(
                status="cancelled", error_code="invocation_interrupted", finished_at=utc_now(), updated_at=utc_now()))

    def history(self, session_id: int, bot_name: str, fingerprint: str, visible_ids: set[int]) -> dict[int, list[dict]]:
        result = {}
        with self.engine.connect() as conn:
            rows = conn.execute(select(invocations).where(
                invocations.c.session_id == session_id, invocations.c.bot_name == bot_name,
                invocations.c.fingerprint == fingerprint, invocations.c.status == "succeeded",
                invocations.c.reply_message_id.in_(visible_ids),
            ).order_by(invocations.c.id)).mappings()
            for row in rows:
                if not set(row["input_ids"]).issubset(visible_ids):
                    continue
                result[row["reply_message_id"]] = list(conn.execute(select(protocol.c.payload).where(
                    protocol.c.ai_invocation_id == row["id"]).order_by(protocol.c.sequence)).scalars())
        return result

    def create_call(self, **values) -> int:
        identifier = self.ids.next_id()
        with self.engine.begin() as conn:
            conn.execute(insert(calls).values(id=identifier, **values))
        return identifier

    def get_call(self, call_id: int) -> dict:
        with self.engine.connect() as conn:
            return dict(conn.execute(select(calls).where(calls.c.id == call_id)).mappings().one())

    def start_call(self, call_id: int, arguments: dict | None) -> None:
        with self.engine.begin() as conn:
            conn.execute(update(calls).where(calls.c.id == call_id).values(
                status="running", arguments_json=arguments, started_at=utc_now(), updated_at=utc_now()))

    def finish_call(self, call_id: int, values: dict, search: dict | None) -> None:
        with self.engine.begin() as conn:
            conn.execute(update(calls).where(calls.c.id == call_id).values(
                **values, finished_at=utc_now(), updated_at=utc_now()))
            if search is not None:
                conn.execute(insert(searches).values(id=self.ids.next_id(), function_call_id=call_id, **search))

    def get_search(self, call_id: int) -> dict | None:
        with self.engine.connect() as conn:
            row = conn.execute(select(searches).where(searches.c.function_call_id == call_id)).mappings().first()
            return dict(row) if row else None

    def recover(self) -> None:
        with self.engine.begin() as conn:
            conn.execute(update(invocations).where(invocations.c.status.in_(["waiting", "running"])).values(
                status="cancelled", updated_at=utc_now()))
            conn.execute(update(calls).where(calls.c.status.in_(["waiting", "running"])).values(
                status="cancelled", error_code="process_interrupted", finished_at=utc_now(), updated_at=utc_now()))

    def latest_summary(self, session_id: int, bot_name: str, *, after_message_id: int = 0) -> dict | None:
        with self.engine.connect() as conn:
            row = conn.execute(
                select(summaries)
                .where(
                    summaries.c.session_id == session_id,
                    summaries.c.bot_name == bot_name,
                    summaries.c.covered_until_message_id > after_message_id,
                )
                .order_by(summaries.c.id.desc())
                .limit(1)
            ).mappings().first()
            return dict(row) if row is not None else None

    def save_summary(self, **values) -> int:
        identifier = self.ids.next_id()
        now = utc_now()
        payload = {"id": identifier, "created_at": now, "updated_at": now, **values}
        with self.engine.begin() as conn:
            conn.execute(insert(summaries).values(**payload))
        return identifier

    def summary_count(self, session_id: int, bot_name: str, *, after_message_id: int = 0) -> int:
        with self.engine.connect() as conn:
            count = conn.execute(
                select(func.count())
                .select_from(summaries)
                .where(
                    summaries.c.session_id == session_id,
                    summaries.c.bot_name == bot_name,
                    summaries.c.covered_until_message_id > after_message_id,
                )
            ).scalar_one()
            return int(count)

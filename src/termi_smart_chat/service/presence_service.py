import asyncio
import json
from dataclasses import dataclass
from datetime import datetime, timedelta

from loguru import logger

from termi_smart_chat.config.app_config import AppConfig, PresenceConfig
from termi_smart_chat.model.events import PresenceChanged
from termi_smart_chat.model.exception import DomainError
from termi_smart_chat.model.message import IncomingMessage
from termi_smart_chat.model.sessions import SessionStatus, SessionType
from termi_smart_chat.model.user_meta import Presence, PresenceState, User, UserType
from termi_smart_chat.repository.base import SessionRepository, UserRepository
from termi_smart_chat.service.base import BrokerManager, EventSink, PresenceService
from termi_smart_chat.util.logging import sanitize
from termi_smart_chat.util.time import format_utc, parse_utc, utc_now
from termi_smart_chat.util.topics import presence_topic, presence_topic_of_inbox, user_uuid_of_presence

RECOMPUTE_SECONDS = 30


def presence_state(last_seen_at: datetime | None, exited: bool, interval: int,
                   now: datetime, cfg: PresenceConfig) -> PresenceState:
    if last_seen_at is None or now - last_seen_at >= timedelta(hours=cfg.offline_after_hours):
        return PresenceState.OFFLINE
    if exited or now - last_seen_at >= timedelta(seconds=interval * cfg.inactive_after_missed):
        return PresenceState.INACTIVE
    return PresenceState.ONLINE


@dataclass
class _Track:
    last_seen_at: datetime | None
    exited: bool
    interval: int
    state: PresenceState | None = None
    saved_at: datetime | None = None


class MqttPresenceService(PresenceService):

    def __init__(self, me: User, config: AppConfig, broker: BrokerManager, users: UserRepository,
                 sessions: SessionRepository, sink: EventSink) -> None:
        self._me = me
        self._config = config
        self._cfg = config.presence
        self._broker = broker
        self._users = users
        self._sessions = sessions
        self._sink = sink
        self._tracks: dict[int, _Track] = {}
        broker.add_connect_listener(self._on_connected)

    def _has_active_group_with(self, user_id: int) -> bool:
        for session in self._sessions.list_by_type(SessionType.GROUP):
            if session.status != SessionStatus.ACTIVE:
                continue
            if any(member.user_id == user_id for member in self._sessions.list_members(session.id)):
                return True
        return False

    def _track(self, user: User) -> _Track:
        track = self._tracks.get(user.id)
        if track is None:
            track = _Track(last_seen_at=user.last_seen_at, exited=False, interval=self._cfg.interval_seconds)
            track.state = presence_state(track.last_seen_at, False, track.interval, utc_now(), self._cfg)
            self._tracks[user.id] = track
        return track

    async def watch(self, user: User) -> None:
        if user.type not in (UserType.CONTACT, UserType.PEER) or not user.broker or not user.inbox_topic:
            return
        cfg = self._config.broker(user.broker)
        if cfg is None or not cfg.enabled:
            return
        self._track(user)
        try:
            await self._broker.subscribe(cfg.name, [presence_topic_of_inbox(user.inbox_topic)])
        except DomainError as e:
            logger.error("watch presence failed: {}", e.error_code)

    async def unwatch(self, user: User) -> None:
        if user.type == UserType.CONTACT or self._has_active_group_with(user.id):
            return
        self._tracks.pop(user.id, None)
        if not user.broker or not user.inbox_topic:
            return
        cfg = self._config.broker(user.broker)
        if cfg is None or not cfg.enabled:
            return
        try:
            await self._broker.unsubscribe(cfg.name, [presence_topic_of_inbox(user.inbox_topic)])
        except DomainError as e:
            logger.debug("unwatch presence failed: {}", e.error_code)

    async def watch_all(self) -> None:
        for user in self._users.list_by_type(UserType.CONTACT):
            await self.watch(user)
        for user in self._users.list_by_type(UserType.PEER):
            if self._has_active_group_with(user.id):
                await self.watch(user)

    async def _on_connected(self, broker: str) -> None:
        await self._publish_heartbeat(broker)

    async def _publish_heartbeat(self, broker: str) -> None:
        cfg = self._config.broker(broker)
        if cfg is None or not self._broker.is_connected(broker):
            return
        payload = {"type": "heartbeat", "at": format_utc(utc_now()), "interval": self._cfg.interval_seconds}
        try:
            await self._broker.publish(broker, presence_topic(cfg.topic_prefix, self._me.uuid),
                                       json.dumps(payload).encode(), qos=0, retain=True)
        except DomainError as e:
            logger.debug("heartbeat on {} failed: {}", broker, e.error_code)

    async def run(self) -> None:
        await self.watch_all()
        loop = asyncio.get_running_loop()
        next_beat = loop.time() + self._cfg.interval_seconds
        next_check = loop.time() + RECOMPUTE_SECONDS
        while True:
            await asyncio.sleep(1)
            now = loop.time()
            if now >= next_beat:
                next_beat = now + self._cfg.interval_seconds
                for cfg in self._config.enabled_brokers():
                    await self._publish_heartbeat(cfg.name)
            if now >= next_check:
                next_check = now + RECOMPUTE_SECONDS
                self._recompute_all()

    async def publish_exit(self) -> None:
        payload = json.dumps({"type": "exit", "at": format_utc(utc_now())}).encode()
        for cfg in self._config.enabled_brokers():
            if not self._broker.is_connected(cfg.name):
                continue
            try:
                await asyncio.wait_for(self._broker.publish(
                    cfg.name, presence_topic(cfg.topic_prefix, self._me.uuid), payload, qos=1, retain=True), 5)
            except (DomainError, TimeoutError) as e:
                logger.warning("publish exit on {} failed: {}", cfg.name, sanitize(e) or type(e).__name__)

    def on_presence(self, incoming: IncomingMessage) -> None:
        user_uuid = user_uuid_of_presence(incoming.topic)
        if user_uuid is None or user_uuid == self._me.uuid:
            return
        user = self._users.get_by_uuid(user_uuid)
        if user is None or user.type not in (UserType.CONTACT, UserType.PEER):
            return
        if user.type == UserType.PEER and not self._has_active_group_with(user.id):
            return
        if not incoming.payload:
            return
        try:
            data = json.loads(incoming.payload)
            msg_type = data.get("type")
            at = parse_utc(data["at"]) if isinstance(data.get("at"), str) else None
        except (ValueError, KeyError, AttributeError, TypeError):
            logger.debug("invalid presence payload from {}", user_uuid)
            return
        now = utc_now()
        seen = min(at, now) if (incoming.retain and at is not None) else (None if incoming.retain else now)
        track = self._track(user)
        if msg_type == "heartbeat":
            interval = data.get("interval")
            if isinstance(interval, int) and 10 <= interval <= 600:
                track.interval = interval
            if seen is not None and (track.last_seen_at is None or seen >= track.last_seen_at):
                track.last_seen_at = seen
                track.exited = False
        elif msg_type == "exit":
            if seen is not None and track.last_seen_at is not None and seen < track.last_seen_at:
                return
            if track.last_seen_at is None and at is not None:
                track.last_seen_at = min(at, now)
            track.exited = True
        else:
            return
        self._recompute(user.id, track, now)

    def _recompute(self, user_id: int, track: _Track, now: datetime) -> None:
        state = presence_state(track.last_seen_at, track.exited, track.interval, now, self._cfg)
        if state != track.state:
            track.state = state
            self._persist(user_id, track)
            self._sink.emit(PresenceChanged(user_id=user_id, presence=self._presence(user_id, track)))

    def _recompute_all(self) -> None:
        now = utc_now()
        for user_id, track in list(self._tracks.items()):
            self._recompute(user_id, track, now)

    def _persist(self, user_id: int, track: _Track) -> None:
        if track.last_seen_at is None or track.saved_at == track.last_seen_at:
            return
        user = self._users.get(user_id)
        if user is not None:
            user.last_seen_at = track.last_seen_at
            self._users.save(user)
            track.saved_at = track.last_seen_at

    @staticmethod
    def _presence(user_id: int, track: _Track) -> Presence:
        return Presence(user_id=user_id, state=track.state or PresenceState.OFFLINE,
                        last_seen_at=track.last_seen_at, exited=track.exited)

    def get(self, user_id: int) -> Presence:
        if user_id == self._me.id:
            return Presence(user_id=user_id, state=PresenceState.ONLINE, last_seen_at=utc_now())
        user = self._users.get(user_id)
        if user is None:
            return Presence(user_id=user_id, state=PresenceState.OFFLINE)
        if user.type == UserType.BOT and user.host_user_id is not None:
            host = self.get(user.host_user_id)
            return host.model_copy(update={"user_id": user_id})
        track = self._track(user)
        track.state = presence_state(track.last_seen_at, track.exited, track.interval, utc_now(), self._cfg)
        return self._presence(user_id, track)

    def save_all(self) -> None:
        for user_id, track in self._tracks.items():
            self._persist(user_id, track)

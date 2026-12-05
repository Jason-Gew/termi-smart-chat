import asyncio
import base64
import binascii
import json
import time
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import override

from loguru import logger

from termi_smart_chat.config.app_config import AppConfig, PresenceConfig
from termi_smart_chat.model.events import PresenceChanged
from termi_smart_chat.model.exception import DomainError
from termi_smart_chat.model.message import IncomingMessage, canonical_json
from termi_smart_chat.model.sessions import SessionStatus, SessionType
from termi_smart_chat.model.user_meta import Presence, PresenceState, User, UserType
from termi_smart_chat.repository.base import SessionRepository, UserRepository
from termi_smart_chat.service.base import BrokerManager, CryptoService, EventSink, PresenceService
from termi_smart_chat.util.logging import sanitize
from termi_smart_chat.util.time import format_utc, parse_utc, utc_now
from termi_smart_chat.util.topics import (
    presence_topic,
    presence_topic_of_inbox,
    topic_prefix_of_presence,
    user_uuid_of_presence,
)

RECOMPUTE_SECONDS = 30
PRESENCE_VERSION = 1
PRESENCE_FUTURE_TOLERANCE = timedelta(minutes=10)
PRESENCE_MIN_TTL_SECONDS = 180


def presence_sig_domain(topic_prefix: str) -> bytes:
    """Derive the Ed25519 domain-separation prefix bound to the broker's topic_prefix."""
    return f"{topic_prefix}/presence/v{PRESENCE_VERSION}".encode("utf-8")


def build_presence_payload(
    user_uuid: str,
    msg_type: str,
    *,
    topic_prefix: str,
    gen: int,
    seq: int,
    at: datetime,
    exp: datetime,
    interval: int | None = None,
    lwt: bool = False,
    crypto: CryptoService | None = None,
) -> bytes:
    """Build a canonical (and when crypto is provided, Ed25519-signed) presence payload."""
    body: dict[str, object] = {
        "v": PRESENCE_VERSION,
        "type": msg_type,
        "u": user_uuid,
        "gen": gen,
        "seq": seq,
        "at": format_utc(at),
        "exp": format_utc(exp),
    }
    if interval is not None:
        body["interval"] = interval
    if lwt:
        body["lwt"] = True
    if crypto is not None:
        sig = crypto.sign(presence_sig_domain(topic_prefix) + canonical_json(body))
        body["sig"] = base64.b64encode(sig).decode("ascii")
    return canonical_json(body)


def verify_presence_signature(
    crypto: CryptoService,
    ed25519_public: bytes,
    data: dict[str, object],
    *,
    topic_prefix: str,
) -> bool:
    raw_sig = data.get("sig")
    if not isinstance(raw_sig, str) or not raw_sig:
        return False
    try:
        sig = base64.b64decode(raw_sig, validate=True)
    except (binascii.Error, ValueError):
        return False
    body = {k: v for k, v in data.items() if k != "sig"}
    return crypto.verify(ed25519_public, presence_sig_domain(topic_prefix) + canonical_json(body), sig)


def presence_state(
    last_seen_at: datetime | None,
    exited: bool,
    interval: int,
    now: datetime,
    cfg: PresenceConfig,
) -> PresenceState:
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
    last_gen: int = 0
    last_seq: int = 0
    last_lwt_gen: int = 0


class MqttPresenceService(PresenceService):

    def __init__(
        self,
        me: User,
        config: AppConfig,
        broker: BrokerManager,
        users: UserRepository,
        sessions: SessionRepository,
        sink: EventSink,
        *,
        crypto: CryptoService | None = None,
    ) -> None:
        self._me = me
        self._config = config
        self._cfg = config.presence
        self._broker = broker
        self._users = users
        self._sessions = sessions
        self._sink = sink
        self._crypto = crypto
        self._tracks: dict[int, _Track] = {}
        self._fallback_gens: dict[str, int] = {}
        self._seqs: dict[str, tuple[int, int]] = {}
        broker.add_connect_listener(self._on_connected)

    def _broker_gen(self, broker: str) -> int:
        gen = self._broker.presence_generation(broker)
        if gen > 0:
            return gen
        existing = self._fallback_gens.get(broker)
        if existing is None:
            existing = int(time.time() * 1000)
            self._fallback_gens[broker] = existing
        return existing

    def _next_gen_seq(self, broker: str) -> tuple[int, int]:
        gen = self._broker_gen(broker)
        prev_gen, prev_seq = self._seqs.get(broker, (0, 0))
        seq = (prev_seq + 1) if gen == prev_gen else 1
        self._seqs[broker] = (gen, seq)
        return gen, seq

    def _ttl_seconds(self) -> int:
        return max(self._cfg.interval_seconds * 3, PRESENCE_MIN_TTL_SECONDS)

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

    @override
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

    @override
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
        now = utc_now()
        gen, seq = self._next_gen_seq(broker)
        payload = build_presence_payload(
            self._me.uuid,
            "heartbeat",
            topic_prefix=cfg.topic_prefix,
            gen=gen,
            seq=seq,
            at=now,
            exp=now + timedelta(seconds=self._ttl_seconds()),
            interval=self._cfg.interval_seconds,
            crypto=self._crypto,
        )
        try:
            await self._broker.publish(
                broker,
                presence_topic(cfg.topic_prefix, self._me.uuid),
                payload,
                qos=0,
                retain=True,
            )
        except DomainError as e:
            logger.debug("heartbeat on {} failed: {}", broker, e.error_code)

    @override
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

    @override
    async def publish_exit(self) -> None:
        now = utc_now()
        exp = now + timedelta(seconds=self._ttl_seconds())
        for cfg in self._config.enabled_brokers():
            if not self._broker.is_connected(cfg.name):
                continue
            gen, seq = self._next_gen_seq(cfg.name)
            payload = build_presence_payload(
                self._me.uuid,
                "exit",
                topic_prefix=cfg.topic_prefix,
                gen=gen,
                seq=seq,
                at=now,
                exp=exp,
                crypto=self._crypto,
            )
            try:
                await asyncio.wait_for(
                    self._broker.publish(
                        cfg.name,
                        presence_topic(cfg.topic_prefix, self._me.uuid),
                        payload,
                        qos=1,
                        retain=True,
                    ),
                    5,
                )
            except (DomainError, TimeoutError) as e:
                logger.warning("publish exit on {} failed: {}", cfg.name, sanitize(e) or type(e).__name__)

    @override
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
            if not isinstance(data, dict):
                return
            msg_type = data.get("type")
            at = parse_utc(data["at"]) if isinstance(data.get("at"), str) else None
            exp = parse_utc(data["exp"]) if isinstance(data.get("exp"), str) else None
        except (ValueError, KeyError, AttributeError, TypeError):
            logger.debug("invalid presence payload from {}", user_uuid)
            return

        now = utc_now()
        track = self._track(user)
        expired = False

        if self._crypto is not None and user.ed25519_public:
            if data.get("v") != PRESENCE_VERSION or data.get("u") != user_uuid:
                logger.debug("reject presence with invalid version/subject from {}", user_uuid)
                return
            gen = data.get("gen")
            seq = data.get("seq")
            if (
                not isinstance(gen, int)
                or isinstance(gen, bool)
                or gen <= 0
                or not isinstance(seq, int)
                or isinstance(seq, bool)
                or seq < 0
                or at is None
                or exp is None
                or exp < at
            ):
                logger.debug("reject presence with invalid gen/seq/ttl from {}", user_uuid)
                return
            prefix = topic_prefix_of_presence(incoming.topic)
            if not prefix or not verify_presence_signature(
                self._crypto, user.ed25519_public, data, topic_prefix=prefix
            ):
                logger.warning("reject forged presence from {}", user_uuid)
                return
            if at > now + PRESENCE_FUTURE_TOLERANCE:
                logger.debug("reject future-dated presence from {}", user_uuid)
                return
            is_lwt = data.get("lwt") is True
            if gen < track.last_gen:
                return
            if is_lwt:
                if gen <= track.last_lwt_gen:
                    return
            elif gen == track.last_gen and seq <= track.last_seq:
                return

            expired = now > exp
            if expired and not incoming.retain:
                return

            if is_lwt:
                track.last_gen = max(track.last_gen, gen)
                track.last_lwt_gen = gen
            else:
                if gen > track.last_gen:
                    track.last_gen = gen
                    track.last_seq = seq
                else:
                    track.last_seq = seq

        seen = min(at, now) if (incoming.retain and at is not None) else (None if incoming.retain else now)
        if msg_type == "heartbeat":
            interval = data.get("interval")
            if isinstance(interval, int) and not isinstance(interval, bool) and 10 <= interval <= 600:
                track.interval = interval
            if seen is not None and (track.last_seen_at is None or seen >= track.last_seen_at):
                track.last_seen_at = seen
                track.exited = expired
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
        return Presence(
            user_id=user_id,
            state=track.state or PresenceState.OFFLINE,
            last_seen_at=track.last_seen_at,
            exited=track.exited,
        )

    @override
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

    @override
    def save_all(self) -> None:
        for user_id, track in self._tracks.items():
            self._persist(user_id, track)

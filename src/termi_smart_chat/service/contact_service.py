import base64
import binascii
from datetime import UTC, datetime, timedelta
from pathlib import Path

from loguru import logger
from pydantic import ValidationError

from termi_smart_chat.config.app_config import AppConfig
from termi_smart_chat.model.events import ContactsChanged, Notice, SessionChanged
from termi_smart_chat.model.exception import BrokerUnavailable, DomainError, InviteError
from termi_smart_chat.model.journal import JournalState, JournalStateType, PendingRequest, PendingType
from termi_smart_chat.model.message import ContactPayload, EmptyPayload, EnvelopeType, IncomingMessage, canonical_json
from termi_smart_chat.model.sessions import SessionStatus, SessionType
from termi_smart_chat.model.user_meta import Invite, InviteType, User, UserType
from termi_smart_chat.repository.base import SessionRepository, UserRepository
from termi_smart_chat.service.base import (
    BrokerManager, ChatService, ContactService, CryptoService, EnvelopeHandler, EventSink, FileService,
    InboundContext, KeyStore, Messenger, PresenceService,
)
from termi_smart_chat.util.id_generator import Snowflake
from termi_smart_chat.util.logging import sanitize
from termi_smart_chat.util.qr import read_qr_image
from termi_smart_chat.util.time import format_utc, parse_utc, utc_now
from termi_smart_chat.util.topics import direct_session_uuid, inbox_topic

INVITE_PREFIX = "tsc://invite/"
PENDING_TTL = timedelta(days=7)
_PACK_VERSION = 1
_TYPE_CODE = {InviteType.CONTACT: 0, InviteType.GROUP: 1}
_CODE_TYPE = {code: kind for kind, code in _TYPE_CODE.items()}
_FLAG_GROUP_UUID = 0x01
_FLAG_GROUP_NAME = 0x02
_FLAG_EXPIRES = 0x04
_FLAG_INBOX_PREFIX = 0x08
_KNOWN_FLAGS = _FLAG_GROUP_UUID | _FLAG_GROUP_NAME | _FLAG_EXPIRES | _FLAG_INBOX_PREFIX
_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)


def invite_signing_bytes(invite: Invite) -> bytes:
    return canonical_json(invite.model_dump(mode="json", exclude={"signature"}))


class _Cursor:
    def __init__(self, raw: bytes) -> None:
        self._raw = raw
        self._i = 0

    def take(self, n: int) -> bytes:
        end = self._i + n
        if n < 0 or end > len(self._raw):
            raise ValueError("truncated invite")
        chunk = self._raw[self._i:end]
        self._i = end
        return chunk

    def u8(self) -> int:
        return self.take(1)[0]

    def u16(self) -> int:
        return int.from_bytes(self.take(2), "big")

    def blob(self) -> bytes:
        return self.take(self.u16())

    def text(self) -> str:
        try:
            return self.blob().decode("utf-8")
        except UnicodeDecodeError:
            raise ValueError("invalid utf-8") from None

    def finish(self) -> None:
        if self._i != len(self._raw):
            raise ValueError("trailing invite bytes")


def _u16(buf: bytearray, n: int) -> None:
    if not 0 <= n <= 0xFFFF:
        raise ValueError("length")
    buf += n.to_bytes(2, "big")


def _put_bytes(buf: bytearray, data: bytes) -> None:
    _u16(buf, len(data))
    buf += data


def _put_text(buf: bytearray, text: str) -> None:
    _put_bytes(buf, text.encode("utf-8"))


def _uuid_bytes(value: str) -> bytes:
    if len(value) != 32 or any(c not in "0123456789abcdef" for c in value):
        raise ValueError("uuid")
    return bytes.fromhex(value)


def _inbox_prefix(inbox: str, user_uuid: str) -> str | None:
    """标准 inbox 只保留 topic 前缀，导入时再拼回 `{prefix}/u/{uuid}/inbox`。"""
    marker = f"/u/{user_uuid}/inbox"
    if not inbox.endswith(marker):
        return None
    prefix = inbox[:-len(marker)]
    if not prefix or "/" in prefix or any(c in prefix for c in "+#"):
        return None
    return prefix


def _expires_ms(value: datetime) -> int:
    restored = parse_utc(format_utc(value))
    delta = restored - _EPOCH
    ms = (delta.days * 86400 + delta.seconds) * 1000 + delta.microseconds // 1000
    if ms < 0 or ms > 0xFFFFFFFFFFFFFFFF:
        raise ValueError("expires")
    if format_utc(_ms_to_datetime(ms)) != format_utc(value):
        raise ValueError("expires")
    return ms


def _ms_to_datetime(ms: int) -> datetime:
    return _EPOCH + timedelta(seconds=ms // 1000, milliseconds=ms % 1000)


def _pack_invite(invite: Invite) -> bytes:
    """紧凑二进制：版本、类型、16 字节 UUID、长度前缀字符串、原始公钥和签名。"""
    if invite.type not in _TYPE_CODE or not 0 <= invite.version <= 255 or not 0 <= invite.broker_port <= 65535:
        raise ValueError("invite field")
    prefix = _inbox_prefix(invite.inbox_topic, invite.uuid)
    flags = _FLAG_INBOX_PREFIX if prefix is not None else 0
    if invite.group_uuid is not None:
        flags |= _FLAG_GROUP_UUID
    if invite.group_name is not None:
        flags |= _FLAG_GROUP_NAME
    if invite.expires_at is not None:
        flags |= _FLAG_EXPIRES
    buf = bytearray((_PACK_VERSION, invite.version, _TYPE_CODE[invite.type]))
    buf += _uuid_bytes(invite.uuid)
    _put_text(buf, invite.name)
    _put_text(buf, invite.broker_host)
    buf += invite.broker_port.to_bytes(2, "big")
    buf.append(flags)
    _put_text(buf, prefix if prefix is not None else invite.inbox_topic)
    _put_bytes(buf, invite.x25519_public)
    _put_bytes(buf, invite.ed25519_public)
    if flags & _FLAG_GROUP_UUID:
        buf += _uuid_bytes(invite.group_uuid or "")
    if flags & _FLAG_GROUP_NAME:
        _put_text(buf, invite.group_name or "")
    if flags & _FLAG_EXPIRES:
        assert invite.expires_at is not None
        buf += _expires_ms(invite.expires_at).to_bytes(8, "big")
    _put_bytes(buf, invite.signature)
    return bytes(buf)


def _unpack_invite(raw: bytes) -> Invite:
    cur = _Cursor(raw)
    if cur.u8() != _PACK_VERSION:
        raise ValueError("pack version")
    version = cur.u8()
    type_code = cur.u8()
    if type_code not in _CODE_TYPE:
        raise ValueError("invite type")
    user_uuid = cur.take(16).hex()
    name = cur.text()
    host = cur.text()
    port = cur.u16()
    flags = cur.u8()
    if flags & ~_KNOWN_FLAGS:
        raise ValueError("invite flags")
    inbox_field = cur.text()
    inbox = f"{inbox_field}/u/{user_uuid}/inbox" if flags & _FLAG_INBOX_PREFIX else inbox_field
    x25519 = cur.blob()
    ed25519 = cur.blob()
    group_uuid = cur.take(16).hex() if flags & _FLAG_GROUP_UUID else None
    group_name = cur.text() if flags & _FLAG_GROUP_NAME else None
    expires = _ms_to_datetime(int.from_bytes(cur.take(8), "big")) if flags & _FLAG_EXPIRES else None
    signature = cur.blob()
    cur.finish()
    return Invite(version=version, type=_CODE_TYPE[type_code], uuid=user_uuid, name=name, broker_host=host,
                  broker_port=port, inbox_topic=inbox, x25519_public=x25519, ed25519_public=ed25519,
                  group_uuid=group_uuid, group_name=group_name, expires_at=expires, signature=signature)


def encode_invite(invite: Invite) -> str:
    """`tsc://invite/` 加紧凑二进制的 base64url。无法紧凑表示时退回规范化 JSON。"""
    try:
        raw = _pack_invite(invite)
    except ValueError:
        raw = canonical_json(invite.model_dump(mode="json"))
    return INVITE_PREFIX + base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def decode_invite(text: str) -> Invite:
    text = "".join(text.split())
    if not text.startswith(INVITE_PREFIX):
        raise InviteError("error.invite_invalid")
    body = text[len(INVITE_PREFIX):]
    try:
        raw = base64.urlsafe_b64decode(body + "=" * (-len(body) % 4))
        if raw.startswith(b"{"):
            return Invite.model_validate_json(raw)
        return _unpack_invite(raw)
    except (binascii.Error, ValueError, ValidationError):
        raise InviteError("error.invite_invalid") from None


def upsert_user_from_invite(users: UserRepository, ids: Snowflake, crypto: CryptoService, invite: Invite,
                            broker: str, user_type: UserType) -> User:
    """按邀请写入联系人或群友；公钥与已有记录不同则拒绝。peer 可升级为 contact，反之不降级。"""
    existing = users.get_by_uuid(invite.uuid)
    if existing is not None:
        if existing.type in (UserType.LOCAL, UserType.BOT):
            raise InviteError("error.invite_invalid")
        if existing.x25519_public and (existing.x25519_public != invite.x25519_public
                                       or existing.ed25519_public != invite.ed25519_public):
            raise InviteError("error.key_changed", name=existing.display_name)
        existing.name = invite.name
        existing.broker = broker
        existing.inbox_topic = invite.inbox_topic
        existing.x25519_public = invite.x25519_public
        existing.ed25519_public = invite.ed25519_public
        existing.fingerprint = crypto.fingerprint(invite.ed25519_public, invite.x25519_public)
        if user_type == UserType.CONTACT:
            existing.type = UserType.CONTACT
        return users.save(existing)
    now = utc_now()
    user = User(id=ids.next_id(), uuid=invite.uuid, type=user_type, name=invite.name, broker=broker,
                inbox_topic=invite.inbox_topic, x25519_public=invite.x25519_public,
                ed25519_public=invite.ed25519_public,
                fingerprint=crypto.fingerprint(invite.ed25519_public, invite.x25519_public),
                created_at=now, updated_at=now)
    return users.save(user)


class MqttContactService(ContactService, EnvelopeHandler):

    def __init__(self, me: User, config: AppConfig, users: UserRepository, sessions: SessionRepository,
                 keystore: KeyStore, crypto: CryptoService, broker: BrokerManager, messenger: Messenger,
                 chat: ChatService, presence: PresenceService, files: FileService, sink: EventSink,
                 ids: Snowflake) -> None:
        self._me = me
        self._config = config
        self._users = users
        self._sessions = sessions
        self._keystore = keystore
        self._crypto = crypto
        self._broker = broker
        self._messenger = messenger
        self._chat = chat
        self._presence = presence
        self._files = files
        self._sink = sink
        self._ids = ids

    def set_remark(self, user_id: int, remark: str | None) -> None:
        user = self._users.get(user_id)
        raw = remark or ""
        if user is None or user.type != UserType.CONTACT:
            raise DomainError("upgrade.contact_only")
        if any(not c.isprintable() for c in raw) or len(raw.strip()) > 64:
            raise DomainError("upgrade.remark_invalid")
        user.remark = raw.strip() or None
        user.updated_at = utc_now()
        self._users.save(user)
        self._sink.emit(ContactsChanged())

    # ---------------------------------------------------------------- invites

    def sign_invite(self, invite: Invite) -> Invite:
        return invite.model_copy(update={"signature": self._crypto.sign(invite_signing_bytes(invite))})

    def my_invite(self, broker: str) -> Invite:
        cfg = self._config.broker(broker)
        if cfg is None or not cfg.enabled:
            raise DomainError("error.session_readonly", broker=broker)
        assert self._me.x25519_public and self._me.ed25519_public
        invite = Invite(type=InviteType.CONTACT, uuid=self._me.uuid, name=self._me.name, broker_host=cfg.host,
                        broker_port=cfg.port, inbox_topic=inbox_topic(cfg.topic_prefix, self._me.uuid),
                        x25519_public=self._me.x25519_public, ed25519_public=self._me.ed25519_public)
        return self.sign_invite(invite)

    def export_invite(self, broker: str) -> str:
        return encode_invite(self.my_invite(broker))

    def verify_invite(self, invite: Invite) -> None:
        if not self._crypto.verify(invite.ed25519_public, invite_signing_bytes(invite), invite.signature):
            raise InviteError("error.invite_signature")
        if invite.expires_at is not None and invite.expires_at < utc_now():
            raise InviteError("error.invite_expired")

    def parse_invite(self, source: str | Path) -> Invite:
        if isinstance(source, Path):
            try:
                text = read_qr_image(source)
            except (OSError, ValueError):
                raise InviteError("error.qr_unreadable") from None
        else:
            text = source
        invite = decode_invite(text)
        self.verify_invite(invite)
        if invite.uuid == self._me.uuid:
            raise InviteError("error.invite_self")
        if self._config.broker_by_endpoint(invite.broker_host, invite.broker_port) is None:
            raise InviteError("error.invite_broker_unknown", endpoint=f"{invite.broker_host}:{invite.broker_port}")
        return invite

    def _broker_of(self, invite: Invite) -> str:
        cfg = self._config.broker_by_endpoint(invite.broker_host, invite.broker_port)
        if cfg is None:
            raise InviteError("error.invite_broker_unknown", endpoint=f"{invite.broker_host}:{invite.broker_port}")
        if not cfg.enabled:
            raise DomainError("error.session_readonly", broker=cfg.name)
        return cfg.name

    # ---------------------------------------------------------------- contact flow

    async def _clear_peer_control_best_effort(self, peer: User) -> None:
        try:
            await self._messenger.clear_contact_control(peer)
        except (DomainError, OSError, ValueError) as e:
            logger.debug("clear peer contact control failed: {}", sanitize(e))

    async def _clear_inbound_retain(self, incoming: IncomingMessage) -> None:
        if not self._broker.is_connected(incoming.broker):
            return
        try:
            await self._broker.publish(incoming.broker, incoming.topic, b"", qos=1, retain=True)
        except (DomainError, OSError, ValueError) as e:
            logger.debug("clear inbound contact retain failed: {}", sanitize(e))

    async def request_contact(self, invite: Invite) -> User:
        if invite.type != InviteType.CONTACT:
            raise InviteError("error.invite_invalid")
        broker = self._broker_of(invite)
        user = upsert_user_from_invite(self._users, self._ids, self._crypto, invite, broker, UserType.CONTACT)
        await self._clear_peer_control_best_effort(user)
        self._chat.activate_direct(user)
        await self._presence.watch(user)
        await self._messenger.send_direct(user, EnvelopeType.CONTACT_REQUEST,
                                          ContactPayload(invite=self.my_invite(broker)), with_sender_keys=True)
        self._sink.emit(ContactsChanged())
        logger.info("contact request sent")
        return user

    async def readd_contact(self, user_id: int) -> User:
        user = self._users.get(user_id)
        if user is None or user.type != UserType.PEER or not user.broker or not user.inbox_topic:
            raise DomainError("error.contact_not_found")
        if not user.x25519_public or not user.ed25519_public:
            raise DomainError("error.peer_unreachable", name=user.display_name)
        cfg = self._config.broker(user.broker)
        if cfg is None or not cfg.enabled:
            raise DomainError("error.session_readonly", broker=user.broker)
        if not self._broker.is_connected(cfg.name):
            raise BrokerUnavailable(cfg.name)
        await self._messenger.clear_contact_control(user)
        user.type = UserType.CONTACT
        self._users.save(user)
        self._chat.activate_direct(user)
        await self._presence.watch(user)
        await self._messenger.send_direct(user, EnvelopeType.CONTACT_REQUEST,
                                          ContactPayload(invite=self.my_invite(cfg.name)), with_sender_keys=True)
        self._sink.emit(ContactsChanged())
        logger.info("contact re-add request sent")
        return user

    async def delete_contact(self, user_id: int) -> None:
        user = self._users.get(user_id)
        if user is None or user.type != UserType.CONTACT:
            raise DomainError("error.contact_not_found")
        if not user.broker or not self._broker.is_connected(user.broker):
            raise DomainError("error.delete_contact_offline")
        # 必须先确保 retain 删除通知送达 Broker（收到 PUBACK）后再执行本机清理。
        await self._messenger.send_direct(user, EnvelopeType.CONTACT_DELETE, EmptyPayload())
        display_name = user.display_name
        session_uuid = direct_session_uuid(self._me.uuid, user.uuid)
        session = self._sessions.get_by_uuid(session_uuid)
        if session is not None and session.type == SessionType.DIRECT:
            await self._files.cancel_session_transfers(session.id)
            self._sessions.delete(session.id)
        self._keystore.set_psk(session_uuid, None)
        user.type = UserType.PEER
        user.remark = None
        user.verified = False
        self._users.save(user)
        await self._presence.unwatch(user)
        self._sink.emit(ContactsChanged())
        self._sink.emit(Notice(key="notice.contact_deleted", params={"name": display_name}))
        logger.info("contact deleted and retain notice published")

    def delete_local_direct_session(self, session_id: int) -> None:
        session = self._sessions.get(session_id)
        if session is None or session.type != SessionType.DIRECT or session.status == SessionStatus.ACTIVE:
            raise DomainError("error.session_not_found")
        self._sessions.delete(session.id)
        self._sink.emit(ContactsChanged())

    def handled_types(self) -> frozenset[EnvelopeType]:
        return frozenset({EnvelopeType.CONTACT_REQUEST, EnvelopeType.CONTACT_ACCEPT, EnvelopeType.CONTACT_DELETE})

    def _check_peer_invite(self, ctx: InboundContext) -> Invite:
        invite: Invite = ctx.payload.invite  # type: ignore[attr-defined]
        self.verify_invite(invite)
        env = ctx.envelope
        if invite.type != InviteType.CONTACT or invite.uuid != env.sender_uuid:
            raise InviteError("error.invite_invalid")
        if ctx.sender is not None and ctx.sender.x25519_public:
            x, ed = ctx.sender.x25519_public, ctx.sender.ed25519_public
        elif env.sender_keys is not None:
            x, ed = env.sender_keys.x25519_public, env.sender_keys.ed25519_public
        else:
            raise InviteError("error.invite_invalid")
        if invite.x25519_public != x or invite.ed25519_public != ed:
            raise InviteError("error.key_changed", name=invite.name)
        cfg = self._config.broker_by_endpoint(invite.broker_host, invite.broker_port)
        if cfg is None or cfg.name != ctx.incoming.broker:
            raise InviteError("error.invite_broker_unknown", endpoint=f"{invite.broker_host}:{invite.broker_port}")
        return invite

    async def handle(self, ctx: InboundContext) -> JournalState:
        if ctx.envelope.type == EnvelopeType.CONTACT_DELETE:
            return await self._on_delete(ctx)
        if ctx.envelope.type == EnvelopeType.CONTACT_ACCEPT:
            return await self._on_accept(ctx)
        return await self._on_request(ctx)

    async def _on_delete(self, ctx: InboundContext) -> JournalState:
        await self._clear_inbound_retain(ctx.incoming)
        sender = ctx.sender
        if sender is None or sender.type != UserType.CONTACT:
            return JournalState(type=JournalStateType.COMPLETED, reason="already_removed")
        display_name = sender.display_name
        sender.type = UserType.PEER
        sender.verified = False
        self._users.save(sender)
        self._keystore.set_psk(ctx.envelope.session_uuid, None)
        session = self._sessions.get_by_uuid(ctx.envelope.session_uuid)
        if session is not None and session.type == SessionType.DIRECT:
            await self._files.cancel_session_transfers(session.id)
            session.status = SessionStatus.LEFT
            session.psk_enabled = False
            self._sessions.save(session)
            self._chat.add_system_message(session.id, "system.contact_deleted_by_peer", name=display_name)
            self._sink.emit(SessionChanged(session_id=session.id))
        await self._presence.unwatch(sender)
        self._sink.emit(ContactsChanged())
        self._sink.emit(Notice(level="warning", key="notice.contact_deleted_by_peer", params={"name": display_name}))
        logger.info("peer deleted contact; local direct session marked read-only")
        return JournalState(type=JournalStateType.COMPLETED)

    async def _on_request(self, ctx: InboundContext) -> JournalState:
        invite = self._check_peer_invite(ctx)
        prior = ctx.prior_state
        if prior is not None and prior.type == JournalStateType.DECISION:
            if prior.approved:
                await self._do_accept(invite)
                return JournalState(type=JournalStateType.COMPLETED)
            return JournalState(type=JournalStateType.REJECTED, reason="user_rejected")
        if ctx.sender is not None and ctx.sender.type == UserType.CONTACT:
            # 对方删后未待己方消费即重加时，己方可能仍保留旧 PSK，需重置以便重新协商。
            session = self._sessions.get_by_uuid(ctx.envelope.session_uuid)
            if session is not None and (session.psk_enabled or self._keystore.get_psk(session.uuid) is not None):
                self._keystore.set_psk(session.uuid, None)
                session.psk_enabled = False
                self._sessions.save(session)
                self._chat.add_system_message(session.id, "system.psk_reset_on_readd")
                self._sink.emit(SessionChanged(session_id=session.id))
            await self._do_accept(invite)
            return JournalState(type=JournalStateType.COMPLETED, reason="auto_accept")
        expires = ctx.first_received_at + PENDING_TTL
        request = PendingRequest(
            request_uuid=ctx.envelope.uuid, type=PendingType.CONTACT, journal_id=ctx.journal_id or "",
            from_uuid=invite.uuid, from_name=invite.name,
            fingerprint=self._crypto.fingerprint(invite.ed25519_public, invite.x25519_public),
            received_at=ctx.first_received_at, expires_at=expires,
        )
        self._chat.register_pending(request, ctx)
        return JournalState(type=JournalStateType.PENDING_APPROVAL, request_uuid=request.request_uuid,
                            request_type=PendingType.CONTACT, expires_at=expires)

    async def _do_accept(self, invite: Invite) -> User:
        broker = self._broker_of(invite)
        user = upsert_user_from_invite(self._users, self._ids, self._crypto, invite, broker, UserType.CONTACT)
        await self._clear_peer_control_best_effort(user)
        self._chat.activate_direct(user)
        await self._presence.watch(user)
        await self._messenger.send_direct(user, EnvelopeType.CONTACT_ACCEPT,
                                          ContactPayload(invite=self.my_invite(broker)))
        self._sink.emit(ContactsChanged())
        return user

    async def _on_accept(self, ctx: InboundContext) -> JournalState:
        sender = ctx.sender
        if sender is None or sender.type != UserType.CONTACT:
            return JournalState(type=JournalStateType.REJECTED, reason="unexpected_accept")
        invite = self._check_peer_invite(ctx)
        upsert_user_from_invite(self._users, self._ids, self._crypto, invite, self._broker_of(invite),
                                UserType.CONTACT)
        self._chat.activate_direct(sender)
        self._sink.emit(ContactsChanged())
        self._sink.emit(Notice(key="notice.contact_accepted", params={"name": sender.display_name}))
        return JournalState(type=JournalStateType.COMPLETED)

    async def accept_contact(self, request_uuid: str) -> User:
        item = self._chat.get_pending(request_uuid)
        if item is None or item[0].type != PendingType.CONTACT:
            raise DomainError("error.request_not_found")
        _, ctx = item
        invite = self._check_peer_invite(ctx)
        await self._chat.resolve_pending(request_uuid, JournalState(
            type=JournalStateType.DECISION, request_uuid=request_uuid, approved=True))
        user = await self._do_accept(invite)
        await self._chat.resolve_pending(request_uuid, JournalState(type=JournalStateType.COMPLETED))
        return user

    async def reject_contact(self, request_uuid: str) -> None:
        await self._chat.resolve_pending(request_uuid, JournalState(
            type=JournalStateType.REJECTED, request_uuid=request_uuid, approved=False, reason="user_rejected"))

    def list_contacts(self) -> list[User]:
        return self._users.list_by_type(UserType.CONTACT)

    def mark_verified(self, user_id: int, verified: bool) -> None:
        user = self._users.get(user_id)
        if user is None or user.type != UserType.CONTACT:
            raise DomainError("error.contact_not_found")
        user.verified = verified
        self._users.save(user)
        self._sink.emit(ContactsChanged())

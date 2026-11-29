import os
from datetime import timedelta

from loguru import logger

from termi_smart_chat.config.app_config import AppConfig
from termi_smart_chat.model.events import Notice, PendingRequestsChanged, SessionChanged
from termi_smart_chat.model.exception import DomainError, InviteError
from termi_smart_chat.model.journal import JournalState, JournalStateType, PendingRequest, PendingType
from termi_smart_chat.model.message import (
    AnnouncementPayload, BotAliasProposePayload, BotAliasSyncPayload, BotJoinRequestPayload, BotLeavePayload,
    EmptyPayload, EnvelopeType, GroupInvitePayload, GroupJoinRequestPayload, GroupKeyPayload, GroupRemovedPayload,
    GroupUpdatePayload,
)
from termi_smart_chat.model.sessions import (
    MAX_GROUP_MEMBERS, BotPermission, GroupMemberInfo, GroupState, MemberRole, MemberStatus, Session, SessionMember,
    SessionStatus, SessionType,
)
from termi_smart_chat.model.user_meta import Invite, InviteType, User, UserType
from termi_smart_chat.repository.base import SessionRepository, UserRepository
from termi_smart_chat.service.base import (
    BrokerManager, ChatService, ContactService, CryptoService, EnvelopeHandler, EventSink,
    InboundContext, KeyStore, Messenger, PresenceService, GroupService,
)
from termi_smart_chat.service.contact_service import encode_invite, invite_signing_bytes, upsert_user_from_invite
from termi_smart_chat.util.id_generator import Snowflake, new_uuid4
from termi_smart_chat.util.logging import sanitize
from termi_smart_chat.util.mentions import default_bot_alias, effective_bot_alias, member_handle, normalize_bot_alias
from termi_smart_chat.util.time import utc_now
from termi_smart_chat.util.topics import bot_uuid, group_topic, inbox_topic

GROUP_INVITE_TTL = timedelta(days=7)
PENDING_TTL = timedelta(days=7)


def _done(reason: str | None = None) -> JournalState:
    return JournalState(type=JournalStateType.COMPLETED, reason=reason)


def _rejected(reason: str) -> JournalState:
    return JournalState(type=JournalStateType.REJECTED, reason=reason)


class MqttGroupService(GroupService, EnvelopeHandler):

    def __init__(self, me: User, config: AppConfig, users: UserRepository, sessions: SessionRepository,
                 keystore: KeyStore, crypto: CryptoService, messenger: Messenger, broker: BrokerManager,
                 chat: ChatService, contacts: ContactService, presence: PresenceService, sink: EventSink,
                 ids: Snowflake) -> None:
        self._me = me
        self._config = config
        self._users = users
        self._sessions = sessions
        self._keystore = keystore
        self._crypto = crypto
        self._messenger = messenger
        self._broker = broker
        self._chat = chat
        self._contacts = contacts
        self._presence = presence
        self._sink = sink
        self._ids = ids
        # (group_uuid, sender_uuid, bot_uuid) -> preferred_alias
        self._proposed_aliases: dict[tuple[str, str, str], str] = {}
        # group_uuid -> (sender_uuid, state_version, aliases)
        self._pending_alias_sync: dict[str, tuple[str, int, dict[str, str | None]]] = {}

    # ---------------------------------------------------------------- helpers

    def _require_group(self, session_id: int) -> Session:
        session = self._sessions.get(session_id)
        if session is None or session.type != SessionType.GROUP:
            raise DomainError("error.session_not_found")
        return session

    def _require_owner(self, session: Session) -> None:
        if session.owner_user_id != self._me.id:
            raise DomainError("error.not_owner")
        if session.status != SessionStatus.ACTIVE:
            raise DomainError("error.session_inactive")

    def set_remark(self, session_id: int, remark: str | None) -> None:
        session = self._require_group(session_id)
        if session.owner_user_id != self._me.id and not any(
                member.user_id == self._me.id for member in self._sessions.list_members(session_id)):
            raise DomainError("error.session_not_found")
        raw = remark or ""
        if any(not c.isprintable() for c in raw) or len(raw.strip()) > 64:
            raise DomainError("upgrade.remark_invalid")
        session.remark = raw.strip() or None
        self._sessions.save(session)
        self._sink.emit(SessionChanged(session_id=session_id))

    def members(self, session_id: int) -> list[tuple[User, SessionMember]]:
        result = []
        for member in self._sessions.list_members(session_id):
            user = self._users.get(member.user_id)
            if user is not None:
                result.append((user, member))
        return result

    def suggest_bot_alias(self, session_id: int, bot_name: str, host_user_id: int, *,
                          exclude_bot_user_id: int | None = None) -> str:
        self._require_group(session_id)
        host = self._users.get(host_user_id)
        if host is None:
            raise DomainError("error.member_not_found")
        member_pairs = self.members(session_id)
        users_by_id = {u.id: u for u, _ in member_pairs}
        users_by_id.setdefault(host.id, host)
        return default_bot_alias(bot_name, host, member_pairs, exclude_bot_user_id=exclude_bot_user_id,
                                 users_by_id=users_by_id)

    def _bot_aliases(self, session_id: int) -> dict[str, str | None]:
        return {
            user.uuid: member.alias
            for user, member in self.members(session_id)
            if member.role == MemberRole.BOT
        }

    async def _publish_bot_aliases(self, session: Session) -> None:
        if session.is_local_ai_group:
            return
        aliases = self._bot_aliases(session.id)
        if not aliases:
            return
        await self._messenger.send_group(
            session,
            EnvelopeType.BOT_ALIAS_SYNC,
            BotAliasSyncPayload(group_uuid=session.uuid, state_version=session.state_version, aliases=aliases),
        )

    def _apply_bot_aliases(self, session: Session, aliases: dict[str, str | None]) -> bool:
        members = self._sessions.list_members(session.id)
        changed = False
        for member in members:
            if member.role != MemberRole.BOT:
                continue
            user = self._users.get(member.user_id)
            if user is None or user.uuid not in aliases:
                continue
            try:
                clean = normalize_bot_alias(aliases[user.uuid])
            except DomainError:
                logger.warning("ignore invalid bot alias in sync for {}", user.uuid)
                continue
            if member.alias != clean:
                member.alias = clean
                changed = True
        if changed:
            self._sessions.replace_members(session.id, members)
        return changed

    def _consume_pending_alias_sync(self, session: Session, owner_uuid: str) -> None:
        pending = self._pending_alias_sync.get(session.uuid)
        if pending is None:
            return
        sender_uuid, version, aliases = pending
        if sender_uuid != owner_uuid or version < session.state_version:
            self._pending_alias_sync.pop(session.uuid, None)
            return
        if version == session.state_version:
            self._pending_alias_sync.pop(session.uuid, None)
            self._apply_bot_aliases(session, aliases)

    def _new_member(self, session: Session, user: User, role: MemberRole,
                    permission: BotPermission | None = None) -> SessionMember:
        now = utc_now()
        return SessionMember(id=self._ids.next_id(), session_id=session.id, user_id=user.id, role=role,
                             status=MemberStatus.ACTIVE, bot_permission=permission, created_at=now, updated_at=now)

    def _state(self, session: Session, dissolved: bool = False) -> GroupState:
        infos = []
        for user, member in self.members(session.id):
            if member.role == MemberRole.BOT:
                host = self._users.get(user.host_user_id or 0)
                infos.append(GroupMemberInfo(uuid=user.uuid, name=user.name, role=MemberRole.BOT,
                                             host_uuid=host.uuid if host else None,
                                             bot_permission=member.bot_permission or BotPermission()))
            else:
                infos.append(GroupMemberInfo(uuid=user.uuid, name=user.name, role=member.role,
                                             inbox_topic=user.inbox_topic if user.type != UserType.LOCAL
                                             else self._my_inbox(session),
                                             x25519_public=user.x25519_public, ed25519_public=user.ed25519_public))
        owner = self._users.get(session.owner_user_id)
        assert owner is not None
        return GroupState(group_uuid=session.uuid, name=session.name or "", description=session.description,
                          topic=session.topic or "", owner_uuid=owner.uuid, state_version=session.state_version,
                          key_version=session.key_version, dissolved=dissolved, members=infos)

    def _my_inbox(self, session: Session) -> str:
        cfg = self._config.broker(session.broker)
        return inbox_topic(cfg.topic_prefix if cfg else "tsc", self._me.uuid)

    def _humans(self, session: Session, exclude: set[int] | None = None) -> list[User]:
        exclude = (exclude or set()) | {self._me.id}
        return [u for u, m in self.members(session.id) if m.role != MemberRole.BOT and u.id not in exclude]

    def _rotate(self, session: Session) -> bytes:
        key = os.urandom(32)
        version = session.key_version + 1
        self._keystore.put_group_key(session.uuid, version, key)
        session.key_version = version
        self._sessions.save(session)
        return key

    async def _send_keys(self, session: Session, key: bytes, users: list[User]) -> None:
        payload = GroupKeyPayload(group_uuid=session.uuid, key_version=session.key_version, group_key=key)
        for user in users:
            try:
                await self._messenger.send_direct(user, EnvelopeType.GROUP_KEY, payload)
            except DomainError as e:
                logger.error("send group key failed: {}", e.error_code)
                self._sink.emit(Notice(level="warning", key="error.send_key_failed", params={"name": user.name}))

    async def _publish_state(self, session: Session, dissolved: bool = False) -> None:
        await self._messenger.send_group(session, EnvelopeType.GROUP_UPDATE,
                                         GroupUpdatePayload(state=self._state(session, dissolved)))

    async def _republish_announcement(self, session: Session) -> None:
        if session.announcement:
            await self._messenger.send_group(session, EnvelopeType.ANNOUNCEMENT,
                                             AnnouncementPayload(content=session.announcement))

    async def _subscribe(self, session: Session) -> None:
        if not session.broker:
            return
        try:
            await self._broker.subscribe(session.broker, [session.msg_topic, session.announcement_topic])
        except DomainError as e:
            logger.error("subscribe group failed: {}", e.error_code)
            self._sink.emit(Notice(level="error", key=e.error_code, params=e.params))

    async def _unsubscribe(self, session: Session) -> None:
        if session.broker and session.topic:
            try:
                await self._broker.unsubscribe(session.broker, [session.msg_topic, session.announcement_topic])
            except DomainError as e:
                logger.debug("unsubscribe failed: {}", e.error_code)

    def _ensure_bot(self, host: User, name: str) -> User:
        uuid = bot_uuid(host.uuid, name)
        bot = self._users.get_by_uuid(uuid)
        if bot is not None:
            return bot
        now = utc_now()
        bot = User(id=self._ids.next_id(), uuid=uuid, type=UserType.BOT, name=name, host_user_id=host.id,
                   verified=True, created_at=now, updated_at=now)
        return self._users.save(bot)

    def _apply_members(self, session: Session, state: GroupState) -> None:
        existing = {m.user_id: m for m in self._sessions.list_members(session.id)}
        members: list[SessionMember] = []
        humans: dict[str, User] = {}
        for info in (i for i in state.members if i.role != MemberRole.BOT):
            if info.uuid == self._me.uuid:
                user = self._me
            else:
                user = self._users.get_by_uuid(info.uuid)
                if user is None:
                    if not info.x25519_public or not info.ed25519_public:
                        continue
                    now = utc_now()
                    user = User(id=self._ids.next_id(), uuid=info.uuid, type=UserType.PEER, name=info.name,
                                broker=session.broker, inbox_topic=info.inbox_topic,
                                x25519_public=info.x25519_public, ed25519_public=info.ed25519_public,
                                fingerprint=self._crypto.fingerprint(info.ed25519_public, info.x25519_public),
                                created_at=now, updated_at=now)
                    self._users.save(user)
                elif user.type in (UserType.CONTACT, UserType.PEER):
                    if user.x25519_public and info.x25519_public and user.x25519_public != info.x25519_public:
                        logger.warning("group member key differs from local record, keeping local")
                    elif user.type == UserType.PEER:
                        user.name, user.inbox_topic, user.broker = info.name, info.inbox_topic, session.broker
                        self._users.save(user)
                else:
                    continue
            humans[info.uuid] = user
            member = existing.get(user.id) or self._new_member(session, user, info.role)
            member.role = info.role
            member.bot_permission = None
            members.append(member)
        for info in (i for i in state.members if i.role == MemberRole.BOT):
            host = humans.get(info.host_uuid or "")
            if host is None or info.uuid != bot_uuid(host.uuid, info.name):
                continue
            bot = self._ensure_bot(host, info.name)
            member = existing.get(bot.id) or self._new_member(session, bot, MemberRole.BOT)
            member.role = MemberRole.BOT
            member.bot_permission = info.bot_permission or BotPermission()
            members.append(member)
        self._sessions.replace_members(session.id, members)

    async def _watch_members(self, session: Session) -> None:
        for user in self._humans(session):
            await self._presence.watch(user)

    # ---------------------------------------------------------------- owner operations

    async def create(self, broker: str | None, name: str, description: str | None) -> Session:
        name = name.strip()
        if not name:
            raise DomainError("error.name_required")
        group_uuid = new_uuid4()
        now = utc_now()
        if broker is None:
            session = Session(id=self._ids.next_id(), uuid=group_uuid, type=SessionType.GROUP,
                              status=SessionStatus.ACTIVE, name=name, description=description or None,
                              broker=None, topic=None, owner_user_id=self._me.id,
                              key_version=0, state_version=1, created_at=now, updated_at=now)
            self._sessions.save(session)
            self._sessions.replace_members(session.id, [self._new_member(session, self._me, MemberRole.OWNER)])
            self._chat.add_system_message(session.id, "system.local_ai_group_created", name=name)
            self._sink.emit(SessionChanged(session_id=session.id))
            return session
        cfg = self._config.broker(broker)
        if cfg is None or not cfg.enabled:
            raise DomainError("error.session_readonly", broker=broker)
        session = Session(id=self._ids.next_id(), uuid=group_uuid, type=SessionType.GROUP,
                          status=SessionStatus.ACTIVE, name=name, description=description or None, broker=broker,
                          topic=group_topic(cfg.topic_prefix, group_uuid), owner_user_id=self._me.id,
                          key_version=0, state_version=1, created_at=now, updated_at=now)
        self._sessions.save(session)
        self._rotate(session)
        self._sessions.replace_members(session.id, [self._new_member(session, self._me, MemberRole.OWNER)])
        await self._subscribe(session)
        self._chat.add_system_message(session.id, "system.group_created", name=name)
        self._sink.emit(SessionChanged(session_id=session.id))
        return session

    async def bind_broker(self, session_id: int, broker: str) -> Session:
        session = self._require_group(session_id)
        self._require_owner(session)
        if not session.is_local_ai_group:
            raise DomainError("error.group_already_bound")
        cfg = self._config.broker(broker)
        if cfg is None or not cfg.enabled:
            raise DomainError("error.session_readonly", broker=broker)
        session.broker = broker
        session.topic = group_topic(cfg.topic_prefix, session.uuid)
        session.psk_enabled = False
        session.state_version += 1
        self._sessions.save(session)
        self._rotate(session)
        await self._subscribe(session)
        self._chat.add_system_message(session.id, "system.group_bound_broker", broker=broker)
        self._sink.emit(SessionChanged(session_id=session.id))
        return session

    def export_invite(self, session_id: int) -> str:
        session = self._require_group(session_id)
        self._require_owner(session)
        if session.is_local_ai_group:
            raise DomainError("error.group_requires_broker")
        cfg = self._config.broker(session.broker)
        if cfg is None or not cfg.enabled:
            raise DomainError("error.session_readonly", broker=session.broker or "-")
        assert self._me.x25519_public and self._me.ed25519_public
        invite = Invite(type=InviteType.GROUP, uuid=self._me.uuid, name=self._me.name, broker_host=cfg.host,
                        broker_port=cfg.port, inbox_topic=inbox_topic(cfg.topic_prefix, self._me.uuid),
                        x25519_public=self._me.x25519_public, ed25519_public=self._me.ed25519_public,
                        group_uuid=session.uuid, group_name=session.name,
                        expires_at=utc_now() + GROUP_INVITE_TTL)
        invite = invite.model_copy(update={"signature": self._crypto.sign(invite_signing_bytes(invite))})
        return encode_invite(invite)

    async def invite(self, session_id: int, user_id: int) -> None:
        session = self._require_group(session_id)
        self._require_owner(session)
        if session.is_local_ai_group:
            raise DomainError("error.group_requires_broker")
        user = self._users.get(user_id)
        if user is None or user.type != UserType.CONTACT:
            raise DomainError("error.contact_not_found")
        await self._add_member(session, user)

    async def _add_member(self, session: Session, user: User) -> None:
        members = self._sessions.list_members(session.id)
        if any(m.user_id == user.id for m in members):
            return
        if len(members) >= MAX_GROUP_MEMBERS:
            raise DomainError("error.group_full", max=MAX_GROUP_MEMBERS)
        if user.broker != session.broker:
            raise DomainError("error.broker_mismatch")
        old_humans = self._humans(session)
        members.append(self._new_member(session, user, MemberRole.MEMBER))
        self._sessions.replace_members(session.id, members)
        key = self._rotate(session)
        session.state_version += 1
        self._sessions.save(session)
        await self._messenger.send_direct(user, EnvelopeType.GROUP_INVITE, GroupInvitePayload(
            state=self._state(session), key_version=session.key_version, group_key=key))
        aliases = self._bot_aliases(session.id)
        if any(v is not None for v in aliases.values()):
            try:
                await self._messenger.send_direct(user, EnvelopeType.BOT_ALIAS_SYNC, BotAliasSyncPayload(
                    group_uuid=session.uuid, state_version=session.state_version, aliases=aliases))
            except DomainError as e:
                logger.warning("send bot aliases to new member failed: {}", e.error_code)
        await self._send_keys(session, key, old_humans)
        await self._publish_state(session)
        await self._republish_announcement(session)
        await self._presence.watch(user)
        self._chat.add_system_message(session.id, "system.member_joined", name=user.name)
        self._sink.emit(SessionChanged(session_id=session.id))

    async def remove(self, session_id: int, user_id: int) -> None:
        session = self._require_group(session_id)
        self._require_owner(session)
        members = self._sessions.list_members(session.id)
        target = next((m for m in members if m.user_id == user_id), None)
        if target is None or user_id == self._me.id:
            raise DomainError("error.member_not_found")
        if target.role == MemberRole.BOT:
            await self.set_bot(session_id, user_id, None)
            return
        removed = self._users.get(user_id)
        hosted = {u.id for u, m in self.members(session.id) if m.role == MemberRole.BOT and u.host_user_id == user_id}
        self._sessions.replace_members(session.id, [m for m in members if m.user_id != user_id
                                                    and m.user_id not in hosted])
        key = self._rotate(session)
        session.state_version += 1
        self._sessions.save(session)
        await self._send_keys(session, key, self._humans(session))
        if removed is not None:
            try:
                await self._messenger.send_direct(removed, EnvelopeType.GROUP_REMOVED,
                                                  GroupRemovedPayload(group_uuid=session.uuid))
            except DomainError as e:
                logger.error("notify removed member failed: {}", e.error_code)
            await self._presence.unwatch(removed)
        await self._publish_state(session)
        await self._republish_announcement(session)
        self._chat.add_system_message(session.id, "system.member_removed", name=removed.name if removed else "?")
        self._sink.emit(SessionChanged(session_id=session.id))

    async def leave(self, session_id: int) -> None:
        session = self._require_group(session_id)
        if session.status != SessionStatus.ACTIVE:
            raise DomainError("error.session_inactive")
        former_humans = self._humans(session)
        if session.is_local_ai_group:
            session.status = SessionStatus.DISSOLVED
            self._sessions.save(session)
            self._chat.add_system_message(session.id, "system.group_dissolved")
            self._sink.emit(SessionChanged(session_id=session.id))
            return
        if session.owner_user_id == self._me.id:
            session.state_version += 1
            self._sessions.save(session)
            await self._publish_state(session, dissolved=True)
            session.status = SessionStatus.DISSOLVED
            self._chat.add_system_message(session.id, "system.group_dissolved")
        else:
            await self._messenger.send_group(session, EnvelopeType.GROUP_LEAVE, EmptyPayload())
            session.status = SessionStatus.LEFT
            self._chat.add_system_message(session.id, "system.group_left")
        self._sessions.save(session)
        await self._unsubscribe(session)
        for user in former_humans:
            await self._presence.unwatch(user)
        self._sink.emit(SessionChanged(session_id=session.id))

    async def publish_announcement(self, session_id: int, content: str) -> None:
        session = self._require_group(session_id)
        self._require_owner(session)
        content = content.strip()
        if session.is_local_ai_group:
            session.announcement = content or None
            session.announcement_at = utc_now()
        else:
            envelope = await self._messenger.send_group(session, EnvelopeType.ANNOUNCEMENT,
                                                        AnnouncementPayload(content=content))
            session.announcement = content or None
            session.announcement_at = envelope.sent_at
        self._sessions.save(session)
        self._chat.add_system_message(session.id, "system.announcement" if content else "system.announcement_cleared",
                                      content=content)
        self._sink.emit(SessionChanged(session_id=session.id))

    async def set_bot(self, session_id: int, bot_user_id: int, permission: BotPermission | None, *,
                      alias: str | None = None) -> None:
        session = self._require_group(session_id)
        self._require_owner(session)
        bot = self._users.get(bot_user_id)
        if bot is None or bot.type != UserType.BOT:
            raise DomainError("error.bot_not_found")
        members = self._sessions.list_members(session.id)
        member_pairs = self.members(session.id)
        users_by_id = {u.id: u for u, _ in member_pairs}
        current = next((m for m in members if m.user_id == bot.id), None)
        display_name = bot.name
        if permission is None:
            if current is None:
                return
            display_name = effective_bot_alias(bot, current, member_pairs, users_by_id)
            members = [m for m in members if m.user_id != bot.id]
            key = "system.bot_removed"
        else:
            clean_alias = normalize_bot_alias(alias)
            if clean_alias is None:
                if current is not None and current.alias:
                    clean_alias = current.alias
                else:
                    clean_alias = self.suggest_bot_alias(session.id, bot.name, bot.host_user_id or 0,
                                                         exclude_bot_user_id=bot.id)
            other_handles = {
                member_handle(u, m, member_pairs, users_by_id).casefold()
                for u, m in member_pairs
                if u.id != bot.id
            }
            if clean_alias.casefold() in other_handles:
                raise DomainError("error.bot_alias_conflict", alias=clean_alias)
            display_name = clean_alias
            if current is None:
                if len(members) >= MAX_GROUP_MEMBERS:
                    raise DomainError("error.group_full", max=MAX_GROUP_MEMBERS)
                if not any(m.user_id == bot.host_user_id for m in members):
                    raise DomainError("error.member_not_found")
                new_member = self._new_member(session, bot, MemberRole.BOT, permission)
                new_member.alias = clean_alias
                members.append(new_member)
                key = "system.bot_added"
            else:
                current.bot_permission = permission
                current.alias = clean_alias
                key = "system.bot_updated"
        self._sessions.replace_members(session.id, members)
        session.state_version += 1
        self._sessions.save(session)
        if not session.is_local_ai_group:
            await self._publish_state(session)
            if permission is not None:
                await self._publish_bot_aliases(session)
        self._chat.add_system_message(session.id, key, name=display_name)
        self._sink.emit(SessionChanged(session_id=session.id))

    # ---------------------------------------------------------------- member operations

    async def request_join(self, invite: Invite) -> None:
        if invite.type != InviteType.GROUP or not invite.group_uuid:
            raise InviteError("error.invite_invalid")
        existing = self._sessions.get_by_uuid(invite.group_uuid)
        if existing is not None and existing.status == SessionStatus.ACTIVE:
            raise DomainError("error.already_member")
        cfg = self._config.broker_by_endpoint(invite.broker_host, invite.broker_port)
        if cfg is None or not cfg.enabled:
            raise InviteError("error.invite_broker_unknown", endpoint=f"{invite.broker_host}:{invite.broker_port}")
        owner = upsert_user_from_invite(self._users, self._ids, self._crypto, invite, cfg.name, UserType.PEER)
        await self._messenger.send_direct(owner, EnvelopeType.GROUP_JOIN_REQUEST, GroupJoinRequestPayload(
            group_uuid=invite.group_uuid, invite=self._contacts.my_invite(cfg.name)), with_sender_keys=True)
        self._sink.emit(Notice(key="notice.join_requested", params={"name": invite.group_name or "-"}))

    async def request_bot_join(self, session_id: int, bot_name: str, *, preferred_alias: str | None = None) -> User:
        session = self._require_group(session_id)
        if session.status != SessionStatus.ACTIVE:
            raise DomainError("error.session_inactive")
        if not any(b.name == bot_name for b in self._config.ai.bots):
            raise DomainError("error.bot_not_found")
        preferred = normalize_bot_alias(preferred_alias)
        bot = self._ensure_bot(self._me, bot_name)
        if session.owner_user_id != self._me.id:
            await self._messenger.send_group(session, EnvelopeType.BOT_JOIN_REQUEST,
                                             BotJoinRequestPayload(bot_uuid=bot.uuid, bot_name=bot_name))
            if preferred is not None:
                await self._messenger.send_group(session, EnvelopeType.BOT_ALIAS_PROPOSE,
                                                 BotAliasProposePayload(bot_uuid=bot.uuid, preferred_alias=preferred))
            self._sink.emit(Notice(key="notice.bot_requested", params={"name": preferred or bot_name}))
        return bot

    async def leave_bot(self, session_id: int, bot_user_id: int) -> None:
        session = self._require_group(session_id)
        bot = self._users.get(bot_user_id)
        if bot is None or bot.host_user_id != self._me.id:
            raise DomainError("error.bot_not_found")
        if session.owner_user_id == self._me.id:
            await self.set_bot(session_id, bot_user_id, None)
        else:
            await self._messenger.send_group(session, EnvelopeType.BOT_LEAVE, BotLeavePayload(bot_uuid=bot.uuid))

    def subscribe_topics(self) -> dict[str, list[str]]:
        result: dict[str, list[str]] = {}
        for session in self._sessions.list_by_type(SessionType.GROUP):
            if session.status == SessionStatus.ACTIVE and session.broker and session.topic:
                result.setdefault(session.broker, []).extend([session.msg_topic, session.announcement_topic])
        return result

    # ---------------------------------------------------------------- approvals

    async def approve_join(self, request_uuid: str, approved: bool) -> None:
        item = self._chat.get_pending(request_uuid)
        if item is None or item[0].type != PendingType.GROUP_JOIN:
            raise DomainError("error.request_not_found")
        _, ctx = item
        if not approved:
            await self._chat.resolve_pending(request_uuid, _rejected("user_rejected"))
            return
        await self._chat.resolve_pending(request_uuid, JournalState(
            type=JournalStateType.DECISION, request_uuid=request_uuid, approved=True))
        await self._execute_join(ctx)
        await self._chat.resolve_pending(request_uuid, _done())

    async def _execute_join(self, ctx: InboundContext) -> None:
        payload: GroupJoinRequestPayload = ctx.payload  # type: ignore[assignment]
        session = self._sessions.get_by_uuid(payload.group_uuid)
        if session is None:
            raise DomainError("error.session_not_found")
        user = upsert_user_from_invite(self._users, self._ids, self._crypto, payload.invite,
                                       session.broker or "", UserType.PEER)
        await self._add_member(session, user)

    async def approve_bot(self, request_uuid: str, permission: BotPermission | None, *,
                          alias: str | None = None) -> None:
        item = self._chat.get_pending(request_uuid)
        if item is None or item[0].type != PendingType.BOT_JOIN:
            raise DomainError("error.request_not_found")
        req, ctx = item
        if permission is None:
            if ctx.session is not None and req.bot_uuid:
                self._proposed_aliases.pop((ctx.session.uuid, req.from_uuid, req.bot_uuid), None)
            await self._chat.resolve_pending(request_uuid, _rejected("user_rejected"))
            return
        chosen = normalize_bot_alias(alias if alias is not None else req.bot_alias)
        await self._chat.resolve_pending(request_uuid, JournalState(
            type=JournalStateType.DECISION, request_uuid=request_uuid, approved=True, bot_permission=permission,
            bot_alias=chosen))
        await self._execute_bot(ctx, permission, chosen)
        if ctx.session is not None and req.bot_uuid:
            self._proposed_aliases.pop((ctx.session.uuid, req.from_uuid, req.bot_uuid), None)
        await self._chat.resolve_pending(request_uuid, _done())

    async def _execute_bot(self, ctx: InboundContext, permission: BotPermission,
                           alias: str | None = None) -> None:
        payload: BotJoinRequestPayload = ctx.payload  # type: ignore[assignment]
        assert ctx.sender is not None and ctx.session is not None
        bot = self._ensure_bot(ctx.sender, payload.bot_name)
        await self.set_bot(ctx.session.id, bot.id, permission, alias=alias)

    # ---------------------------------------------------------------- inbound

    def handled_types(self) -> frozenset[EnvelopeType]:
        return frozenset({
            EnvelopeType.GROUP_INVITE, EnvelopeType.GROUP_KEY, EnvelopeType.GROUP_REMOVED,
            EnvelopeType.GROUP_JOIN_REQUEST, EnvelopeType.GROUP_UPDATE, EnvelopeType.GROUP_LEAVE,
            EnvelopeType.BOT_JOIN_REQUEST, EnvelopeType.BOT_LEAVE,
            EnvelopeType.BOT_ALIAS_SYNC, EnvelopeType.BOT_ALIAS_PROPOSE, EnvelopeType.ANNOUNCEMENT,
        })

    async def handle(self, ctx: InboundContext) -> JournalState:
        if ctx.sender is None and ctx.envelope.type != EnvelopeType.GROUP_JOIN_REQUEST:
            return _rejected("unknown_sender")
        match ctx.envelope.type:
            case EnvelopeType.GROUP_INVITE:
                return await self._on_invite(ctx)
            case EnvelopeType.GROUP_KEY:
                return await self._on_key(ctx)
            case EnvelopeType.GROUP_REMOVED:
                return await self._on_removed(ctx)
            case EnvelopeType.GROUP_JOIN_REQUEST:
                return await self._on_join_request(ctx)
            case EnvelopeType.GROUP_UPDATE:
                return await self._on_update(ctx)
            case EnvelopeType.GROUP_LEAVE:
                return await self._on_leave(ctx)
            case EnvelopeType.BOT_JOIN_REQUEST:
                return await self._on_bot_join(ctx)
            case EnvelopeType.BOT_LEAVE:
                return await self._on_bot_leave(ctx)
            case EnvelopeType.BOT_ALIAS_SYNC:
                return await self._on_bot_alias_sync(ctx)
            case EnvelopeType.BOT_ALIAS_PROPOSE:
                return await self._on_bot_alias_propose(ctx)
            case EnvelopeType.ANNOUNCEMENT:
                return await self._on_announcement(ctx)
        return _rejected("no_handler")

    def _is_owner(self, session: Session, user: User | None) -> bool:
        return user is not None and session.owner_user_id == user.id

    async def _on_invite(self, ctx: InboundContext) -> JournalState:
        payload: GroupInvitePayload = ctx.payload  # type: ignore[assignment]
        state, sender = payload.state, ctx.sender
        assert sender is not None
        if sender.uuid != state.owner_uuid or not any(m.uuid == self._me.uuid for m in state.members):
            return _rejected("invalid_invite")
        if not state.topic.endswith(f"/g/{state.group_uuid}") or state.dissolved:
            return _rejected("invalid_invite")
        self._keystore.put_group_key(state.group_uuid, payload.key_version, payload.group_key)
        session = self._sessions.get_by_uuid(state.group_uuid)
        if session is not None and session.type != SessionType.GROUP:
            return _rejected("invalid_invite")
        if session is not None and session.status == SessionStatus.ACTIVE and \
                session.state_version >= state.state_version:
            await self._chat.retry_waiting(session.uuid)
            return _done("stale")
        now = utc_now()
        if session is None:
            session = Session(id=self._ids.next_id(), uuid=state.group_uuid, type=SessionType.GROUP,
                              status=SessionStatus.ACTIVE, owner_user_id=sender.id, created_at=now, updated_at=now)
        session.status = SessionStatus.ACTIVE
        session.name, session.description = state.name, state.description
        session.broker, session.topic = ctx.incoming.broker, state.topic
        session.owner_user_id = sender.id
        session.key_version = max(payload.key_version, state.key_version)
        session.state_version = state.state_version
        self._sessions.save(session)
        self._apply_members(session, state)
        self._consume_pending_alias_sync(session, state.owner_uuid)
        await self._subscribe(session)
        await self._watch_members(session)
        self._chat.add_system_message(session.id, "system.joined_group", name=state.name)
        self._sink.emit(SessionChanged(session_id=session.id))
        await self._chat.retry_waiting(session.uuid)
        return _done()

    async def _on_key(self, ctx: InboundContext) -> JournalState:
        payload: GroupKeyPayload = ctx.payload  # type: ignore[assignment]
        session = self._sessions.get_by_uuid(payload.group_uuid)
        if session is None or session.type != SessionType.GROUP or not self._is_owner(session, ctx.sender):
            return _rejected("invalid_key_sender")
        self._keystore.put_group_key(session.uuid, payload.key_version, payload.group_key)
        if payload.key_version > session.key_version:
            session.key_version = payload.key_version
            self._sessions.save(session)
            self._sink.emit(SessionChanged(session_id=session.id))
        await self._chat.retry_waiting(session.uuid)
        return _done()

    async def _on_removed(self, ctx: InboundContext) -> JournalState:
        payload: GroupRemovedPayload = ctx.payload  # type: ignore[assignment]
        session = self._sessions.get_by_uuid(payload.group_uuid)
        if session is None or not self._is_owner(session, ctx.sender):
            return _rejected("invalid_sender")
        if session.status == SessionStatus.ACTIVE:
            former_humans = self._humans(session)
            session.status = SessionStatus.LEFT
            self._sessions.save(session)
            await self._unsubscribe(session)
            for user in former_humans:
                await self._presence.unwatch(user)
            self._chat.add_system_message(session.id, "system.you_were_removed")
            self._sink.emit(SessionChanged(session_id=session.id))
        return _done()

    async def _on_join_request(self, ctx: InboundContext) -> JournalState:
        payload: GroupJoinRequestPayload = ctx.payload  # type: ignore[assignment]
        session = self._sessions.get_by_uuid(payload.group_uuid)
        if session is None or session.type != SessionType.GROUP or session.owner_user_id != self._me.id \
                or session.status != SessionStatus.ACTIVE:
            return _rejected("not_owner")
        invite, env = payload.invite, ctx.envelope
        if not self._crypto.verify(invite.ed25519_public, invite_signing_bytes(invite), invite.signature) \
                or invite.uuid != env.sender_uuid:
            return _rejected("invalid_invite")
        keys = (ctx.sender.x25519_public, ctx.sender.ed25519_public) if ctx.sender and ctx.sender.x25519_public \
            else ((env.sender_keys.x25519_public, env.sender_keys.ed25519_public) if env.sender_keys else None)
        if keys != (invite.x25519_public, invite.ed25519_public):
            return _rejected("key_mismatch")
        if ctx.sender is not None and any(m.user_id == ctx.sender.id for m in self._sessions.list_members(session.id)):
            return _done("already_member")
        prior = ctx.prior_state
        if prior is not None and prior.type == JournalStateType.DECISION:
            if prior.approved:
                await self._execute_join(ctx)
                return _done()
            return _rejected("user_rejected")
        expires = ctx.first_received_at + PENDING_TTL
        request = PendingRequest(
            request_uuid=env.uuid, type=PendingType.GROUP_JOIN, journal_id=ctx.journal_id or "",
            from_uuid=invite.uuid, from_name=invite.name,
            fingerprint=self._crypto.fingerprint(invite.ed25519_public, invite.x25519_public),
            session_id=session.id, group_name=session.name, received_at=ctx.first_received_at, expires_at=expires)
        self._chat.register_pending(request, ctx)
        return JournalState(type=JournalStateType.PENDING_APPROVAL, request_uuid=env.uuid,
                            request_type=PendingType.GROUP_JOIN, expires_at=expires)

    async def _on_update(self, ctx: InboundContext) -> JournalState:
        payload: GroupUpdatePayload = ctx.payload  # type: ignore[assignment]
        state, session = payload.state, ctx.session
        assert session is not None and ctx.sender is not None
        if not self._is_owner(session, ctx.sender) or state.owner_uuid != ctx.sender.uuid \
                or state.group_uuid != session.uuid:
            return _rejected("not_owner")
        if state.state_version <= session.state_version:
            return _done("stale")
        former_humans = self._humans(session)
        session.name, session.description = state.name, state.description
        session.key_version = max(session.key_version, state.key_version)
        session.state_version = state.state_version
        self._apply_members(session, state)
        self._consume_pending_alias_sync(session, state.owner_uuid)
        if state.dissolved:
            session.status = SessionStatus.DISSOLVED
            self._chat.add_system_message(session.id, "system.group_dissolved")
        elif not any(m.uuid == self._me.uuid for m in state.members):
            session.status = SessionStatus.LEFT
            self._chat.add_system_message(session.id, "system.you_were_removed")
        self._sessions.save(session)
        if session.status != SessionStatus.ACTIVE:
            await self._unsubscribe(session)
            for user in former_humans:
                await self._presence.unwatch(user)
        else:
            current_ids = {u.id for u in self._humans(session)}
            for user in former_humans:
                if user.id not in current_ids:
                    await self._presence.unwatch(user)
            await self._watch_members(session)
        self._sink.emit(SessionChanged(session_id=session.id))
        await self._chat.retry_waiting(session.uuid)
        return _done()

    async def _on_leave(self, ctx: InboundContext) -> JournalState:
        session = ctx.session
        assert session is not None and ctx.sender is not None
        if session.owner_user_id == self._me.id:
            try:
                await self.remove(session.id, ctx.sender.id)
            except DomainError as e:
                logger.error("process leave failed: {}", e.error_code)
        return _done()

    async def _on_bot_join(self, ctx: InboundContext) -> JournalState:
        payload: BotJoinRequestPayload = ctx.payload  # type: ignore[assignment]
        session, sender = ctx.session, ctx.sender
        assert session is not None and sender is not None
        if session.owner_user_id != self._me.id:
            return _done("not_owner")
        if payload.bot_uuid != bot_uuid(sender.uuid, payload.bot_name):
            return _rejected("bot_uuid_mismatch")
        existing = self._users.get_by_uuid(payload.bot_uuid)
        if existing is not None and any(m.user_id == existing.id for m in self._sessions.list_members(session.id)):
            return _done("already_member")
        prior = ctx.prior_state
        if prior is not None and prior.type == JournalStateType.DECISION:
            if prior.approved and prior.bot_permission is not None:
                await self._execute_bot(ctx, prior.bot_permission, prior.bot_alias)
                return _done()
            return _rejected("user_rejected")
        proposed = self._proposed_aliases.get((session.uuid, sender.uuid, payload.bot_uuid))
        expires = ctx.first_received_at + PENDING_TTL
        request = PendingRequest(
            request_uuid=ctx.envelope.uuid, type=PendingType.BOT_JOIN, journal_id=ctx.journal_id or "",
            from_uuid=sender.uuid, from_name=sender.name, session_id=session.id, group_name=session.name,
            bot_uuid=payload.bot_uuid, bot_name=payload.bot_name, bot_alias=proposed,
            received_at=ctx.first_received_at, expires_at=expires)
        self._chat.register_pending(request, ctx)
        return JournalState(type=JournalStateType.PENDING_APPROVAL, request_uuid=ctx.envelope.uuid,
                            request_type=PendingType.BOT_JOIN, expires_at=expires)

    async def _on_bot_leave(self, ctx: InboundContext) -> JournalState:
        payload: BotLeavePayload = ctx.payload  # type: ignore[assignment]
        session, sender = ctx.session, ctx.sender
        assert session is not None and sender is not None
        if session.owner_user_id != self._me.id:
            return _done("not_owner")
        bot = self._users.get_by_uuid(payload.bot_uuid)
        if bot is None or bot.host_user_id != sender.id:
            return _rejected("not_host")
        try:
            await self.set_bot(session.id, bot.id, None)
        except DomainError as e:
            logger.error("bot leave failed: {}", sanitize(e.error_code))
        return _done()

    async def _on_bot_alias_propose(self, ctx: InboundContext) -> JournalState:
        payload: BotAliasProposePayload = ctx.payload  # type: ignore[assignment]
        session, sender = ctx.session, ctx.sender
        assert session is not None and sender is not None
        if session.owner_user_id != self._me.id:
            return _done("not_owner")
        try:
            alias = normalize_bot_alias(payload.preferred_alias)
        except DomainError:
            return _rejected("invalid_alias")
        if alias is None:
            return _rejected("invalid_alias")
        self._proposed_aliases[(session.uuid, sender.uuid, payload.bot_uuid)] = alias
        updated = False
        for req in self._chat.list_pending():
            if (req.type == PendingType.BOT_JOIN and req.session_id == session.id
                    and req.from_uuid == sender.uuid and req.bot_uuid == payload.bot_uuid):
                req.bot_alias = alias
                updated = True
        if updated:
            self._sink.emit(PendingRequestsChanged(requests=self._chat.list_pending()))
        return _done()

    async def _on_bot_alias_sync(self, ctx: InboundContext) -> JournalState:
        payload: BotAliasSyncPayload = ctx.payload  # type: ignore[assignment]
        sender = ctx.sender
        assert sender is not None
        if ctx.session is not None and ctx.session.type == SessionType.GROUP and ctx.session.uuid != payload.group_uuid:
            return _rejected("session_mismatch")
        session = self._sessions.get_by_uuid(payload.group_uuid)
        if session is None:
            self._pending_alias_sync[payload.group_uuid] = (sender.uuid, payload.state_version, dict(payload.aliases))
            return _done("buffered")
        if session.type != SessionType.GROUP or not self._is_owner(session, sender):
            return _rejected("not_owner")
        if payload.state_version < session.state_version:
            return _done("stale")
        if payload.state_version > session.state_version:
            self._pending_alias_sync[session.uuid] = (sender.uuid, payload.state_version, dict(payload.aliases))
            return _done("buffered")
        if self._apply_bot_aliases(session, payload.aliases):
            self._sink.emit(SessionChanged(session_id=session.id))
        return _done()

    async def _on_announcement(self, ctx: InboundContext) -> JournalState:
        payload: AnnouncementPayload = ctx.payload  # type: ignore[assignment]
        session = ctx.session
        assert session is not None
        if not self._is_owner(session, ctx.sender):
            return _rejected("not_owner")
        if session.announcement_at is not None and ctx.envelope.sent_at <= session.announcement_at:
            return _done("stale")
        content = payload.content.strip()
        session.announcement = content or None
        session.announcement_at = ctx.envelope.sent_at
        self._sessions.save(session)
        self._chat.add_system_message(session.id, "system.announcement" if content else "system.announcement_cleared",
                                      content=content)
        self._sink.emit(SessionChanged(session_id=session.id))
        return _done()

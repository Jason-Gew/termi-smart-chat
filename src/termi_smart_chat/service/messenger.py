from datetime import datetime
from typing import override

from pydantic import BaseModel

from termi_smart_chat.config.app_config import AppConfig
from termi_smart_chat.model.exception import BrokerUnavailable, DomainError
from termi_smart_chat.model.message import BASE_KEY_TYPES, Envelope, EnvelopeHeader, EnvelopeType
from termi_smart_chat.model.sessions import Session
from termi_smart_chat.model.user_meta import IdentityKeys, SenderKeys, User
from termi_smart_chat.service.base import BrokerManager, CryptoService, KeyStore, Messenger
from termi_smart_chat.util.id_generator import new_message_uuid
from termi_smart_chat.util.time import utc_now
from termi_smart_chat.util.topics import contact_control_topic_of_inbox, direct_session_uuid

ANNOUNCEMENT_QOS = 1
CONTACT_CONTROL_QOS = 1


class MqttMessenger(Messenger):

    def __init__(self, me: User, identity: IdentityKeys, config: AppConfig, broker: BrokerManager,
                 crypto: CryptoService, keystore: KeyStore) -> None:
        self._me = me
        self._identity = identity
        self._config = config
        self._broker = broker
        self._crypto = crypto
        self._keystore = keystore

    def _check_broker(self, name: str | None) -> str:
        cfg = self._config.broker(name)
        if cfg is None or not cfg.enabled:
            raise DomainError("error.session_readonly", broker=name or "-")
        if not self._broker.is_connected(cfg.name):
            raise BrokerUnavailable(cfg.name)
        return cfg.name

    def _header(self, envelope_type: EnvelopeType, session_uuid: str, key_version: int, envelope_uuid: str | None,
                sent_at: datetime | None, sender_keys: SenderKeys | None = None) -> EnvelopeHeader:
        return EnvelopeHeader(
            uuid=envelope_uuid or new_message_uuid(), type=envelope_type, session_uuid=session_uuid,
            sender_uuid=self._me.uuid, sent_at=sent_at or utc_now(), key_version=key_version,
            sender_keys=sender_keys,
        )

    @override
    async def send_direct(self, peer: User, envelope_type: EnvelopeType, payload: BaseModel, *,
                          with_sender_keys: bool = False, envelope_uuid: str | None = None,
                          sent_at: datetime | None = None) -> Envelope:
        if not peer.inbox_topic or not peer.x25519_public:
            raise DomainError("error.peer_unreachable", name=peer.name)
        broker = self._check_broker(peer.broker)
        session_uuid = direct_session_uuid(self._me.uuid, peer.uuid)
        psk = None if envelope_type in BASE_KEY_TYPES else self._keystore.get_psk(session_uuid)
        key = self._crypto.direct_key(peer.x25519_public, session_uuid, psk)
        sender_keys = SenderKeys(x25519_public=self._identity.x25519_public,
                                 ed25519_public=self._identity.ed25519_public) if with_sender_keys else None
        header = self._header(envelope_type, session_uuid, 0, envelope_uuid, sent_at, sender_keys)
        envelope = self._crypto.encrypt(header, payload, key)
        if envelope_type == EnvelopeType.CONTACT_DELETE:
            topic = contact_control_topic_of_inbox(peer.inbox_topic, self._me.uuid)
            await self._broker.publish(broker, topic, envelope.to_bytes(), qos=CONTACT_CONTROL_QOS, retain=True)
        else:
            await self._broker.publish(broker, peer.inbox_topic, envelope.to_bytes())
        return envelope

    @override
    async def clear_contact_control(self, peer: User) -> None:
        if not peer.inbox_topic or not peer.broker:
            return
        broker = self._check_broker(peer.broker)
        topic = contact_control_topic_of_inbox(peer.inbox_topic, self._me.uuid)
        await self._broker.publish(broker, topic, b"", qos=CONTACT_CONTROL_QOS, retain=True)

    @override
    async def send_group(self, session: Session, envelope_type: EnvelopeType, payload: BaseModel, *,
                         envelope_uuid: str | None = None, sent_at: datetime | None = None) -> Envelope:
        broker = self._check_broker(session.broker)
        group_key = self._keystore.get_group_key(session.uuid, session.key_version)
        if group_key is None:
            raise DomainError("error.group_key_missing", version=session.key_version)
        key = self._crypto.group_message_key(group_key, session.uuid, session.key_version,
                                             self._keystore.get_psk(session.uuid))
        header = self._header(envelope_type, session.uuid, session.key_version, envelope_uuid, sent_at)
        envelope = self._crypto.encrypt(header, payload, key)
        if envelope_type == EnvelopeType.ANNOUNCEMENT:
            await self._broker.publish(broker, session.announcement_topic, envelope.to_bytes(),
                                       qos=ANNOUNCEMENT_QOS, retain=True)
        else:
            await self._broker.publish(broker, session.msg_topic, envelope.to_bytes())
        return envelope


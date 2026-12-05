import json
from enum import StrEnum

from pydantic import BaseModel, ConfigDict, Field

from termi_smart_chat.model.common import B64Bytes, UtcDatetime
from termi_smart_chat.model.sessions import GroupState
from termi_smart_chat.model.user_meta import Invite, SenderKeys

ENVELOPE_VERSION = 1
SUPPORTED_ENVELOPE_VERSIONS = frozenset({ENVELOPE_VERSION})
MAX_ENVELOPE_BYTES = 2 * 1024 * 1024
MAX_FILE_BYTES = 1024 * 1024 * 1024
# 部分Broker 的 CONNACK 允许 1MB，但约 466KB 的 QoS 1 报文会把 TCP 连接掐断，
# 未确认的分片又会被持久会话反复重投。客户端声明并遵守这个上限。
CLIENT_MAX_PACKET = 64 * 1024


class MessageType(StrEnum):
    TEXT = "text"
    FILE = "file"
    IMAGE = "image"
    SYSTEM = "system"


class MessageStatus(StrEnum):
    SENDING = "sending"
    SENT = "sent"
    RECEIVED = "received"
    FAILED = "failed"
    STREAMING = "streaming"
    INCOMPLETE = "incomplete"


class EnvelopeType(StrEnum):
    TEXT = "text"
    FILE = "file"
    FILE_INLINE = "file_inline"
    FILE_P2P_OFFER = "file_p2p_offer"
    FILE_P2P_ANSWER = "file_p2p_answer"
    FILE_CHUNK = "file_chunk"
    FILE_ACK = "file_ack"
    FILE_RESUME = "file_resume"
    FILE_COMPLETE = "file_complete"
    FILE_CANCEL = "file_cancel"
    CONTACT_REQUEST = "contact_request"
    CONTACT_ACCEPT = "contact_accept"
    CONTACT_DELETE = "contact_delete"
    GROUP_INVITE = "group_invite"
    GROUP_KEY = "group_key"
    GROUP_REMOVED = "group_removed"
    GROUP_JOIN_REQUEST = "group_join_request"
    GROUP_UPDATE = "group_update"
    GROUP_LEAVE = "group_leave"
    BOT_JOIN_REQUEST = "bot_join_request"
    BOT_LEAVE = "bot_leave"
    BOT_ALIAS_SYNC = "bot_alias_sync"
    BOT_ALIAS_PROPOSE = "bot_alias_propose"
    ANNOUNCEMENT = "announcement"
    PSK_OFF = "psk_off"
    PING = "ping"
    PONG = "pong"


INBOX_TYPES = frozenset({
    EnvelopeType.TEXT, EnvelopeType.FILE, EnvelopeType.FILE_INLINE,
    EnvelopeType.FILE_P2P_OFFER, EnvelopeType.FILE_P2P_ANSWER, EnvelopeType.FILE_CHUNK,
    EnvelopeType.FILE_ACK, EnvelopeType.FILE_RESUME, EnvelopeType.FILE_COMPLETE, EnvelopeType.FILE_CANCEL,
    EnvelopeType.CONTACT_REQUEST, EnvelopeType.CONTACT_ACCEPT,
    EnvelopeType.GROUP_INVITE, EnvelopeType.GROUP_KEY, EnvelopeType.GROUP_REMOVED,
    EnvelopeType.GROUP_JOIN_REQUEST, EnvelopeType.BOT_ALIAS_SYNC,
    EnvelopeType.PSK_OFF, EnvelopeType.PING, EnvelopeType.PONG,
})
CONTACT_CONTROL_TYPES = frozenset({EnvelopeType.CONTACT_DELETE})
BASE_KEY_TYPES = frozenset({
    EnvelopeType.CONTACT_REQUEST, EnvelopeType.CONTACT_ACCEPT, EnvelopeType.CONTACT_DELETE,
})
DIRECT_CHAT_TYPES = frozenset({
    EnvelopeType.TEXT, EnvelopeType.FILE, EnvelopeType.FILE_INLINE,
    EnvelopeType.FILE_P2P_OFFER, EnvelopeType.FILE_P2P_ANSWER, EnvelopeType.FILE_CHUNK,
    EnvelopeType.FILE_ACK, EnvelopeType.FILE_RESUME, EnvelopeType.FILE_COMPLETE, EnvelopeType.FILE_CANCEL,
    EnvelopeType.PSK_OFF, EnvelopeType.PING, EnvelopeType.PONG,
})
GROUP_TYPES = frozenset({
    EnvelopeType.TEXT,
    EnvelopeType.GROUP_UPDATE, EnvelopeType.GROUP_LEAVE,
    EnvelopeType.BOT_JOIN_REQUEST, EnvelopeType.BOT_LEAVE,
    EnvelopeType.BOT_ALIAS_SYNC, EnvelopeType.BOT_ALIAS_PROPOSE,
    EnvelopeType.PSK_OFF, EnvelopeType.PING, EnvelopeType.PONG,
})
SENDER_KEYS_TYPES = frozenset({EnvelopeType.CONTACT_REQUEST, EnvelopeType.GROUP_JOIN_REQUEST})


def canonical_json(obj: object) -> bytes:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()


class Message(BaseModel):
    id: int
    uuid: str
    session_id: int
    sender_user_id: int
    type: MessageType
    content: str
    reply_to_uuid: str | None = None
    mentions: list[str] = []
    status: MessageStatus
    sent_at: UtcDatetime
    received_at: UtcDatetime | None = None
    created_at: UtcDatetime
    updated_at: UtcDatetime


class EnvelopeHeader(BaseModel):
    model_config = ConfigDict(extra="forbid")

    version: int = ENVELOPE_VERSION
    uuid: str
    type: EnvelopeType
    session_uuid: str
    sender_uuid: str
    sent_at: UtcDatetime
    key_version: int = Field(default=0, ge=0)
    sender_keys: SenderKeys | None = None

    def canonical(self) -> bytes:
        return canonical_json(self.model_dump(mode="json"))


class Envelope(EnvelopeHeader):
    nonce: B64Bytes
    ciphertext: B64Bytes
    signature: B64Bytes

    def header(self) -> EnvelopeHeader:
        return EnvelopeHeader.model_validate(self.model_dump(exclude={"nonce", "ciphertext", "signature"}))

    def to_bytes(self) -> bytes:
        return self.model_dump_json().encode()


class _Payload(BaseModel):
    model_config = ConfigDict(extra="forbid")


class TextPayload(_Payload):
    content: str
    mentions: list[str] = []
    reply_to: str | None = None
    bot_uuid: str | None = None


class FilePayload(_Payload):
    file_uuid: str
    name: str
    mime_type: str | None = None
    size_bytes: int = Field(ge=0, le=MAX_FILE_BYTES)
    sha256: str
    chunk_size: int = Field(gt=0)
    chunk_count: int = Field(ge=0)


class FileInlinePayload(_Payload):
    file_uuid: str
    name: str
    mime_type: str | None = None
    size_bytes: int = Field(ge=0, le=64 * 1024)
    sha256: str
    data: B64Bytes


class FileP2POfferPayload(_Payload):
    file_uuid: str
    name: str
    mime_type: str | None = None
    size_bytes: int = Field(ge=0, le=MAX_FILE_BYTES)
    sha256: str
    chunk_size: int = Field(gt=0)
    chunk_count: int = Field(ge=0)
    offer_nonce: B64Bytes
    ice_ufrag: str
    ice_pwd: str
    candidates: list[str] = []


class FileP2PAnswerPayload(_Payload):
    file_uuid: str
    accepted: bool
    reason: str | None = None
    cert_fp: str | None = None
    answer_nonce: B64Bytes | None = None
    ice_ufrag: str | None = None
    ice_pwd: str | None = None
    candidates: list[str] = []


class FileChunkPayload(_Payload):
    file_uuid: str
    index: int = Field(ge=0)
    data: B64Bytes


class FileAckPayload(_Payload):
    """接收端已经写入磁盘的分片。file_ack 与 file_resume 使用同一结构。"""
    file_uuid: str
    received_bits: B64Bytes = b""
    credit: int = Field(default=20, ge=1, le=65535)


class FileCompletePayload(_Payload):
    file_uuid: str
    sha256: str


class FileCancelPayload(_Payload):
    file_uuid: str


class ContactPayload(_Payload):
    invite: Invite


class GroupInvitePayload(_Payload):
    state: GroupState
    key_version: int
    group_key: B64Bytes


class GroupKeyPayload(_Payload):
    group_uuid: str
    key_version: int
    group_key: B64Bytes


class GroupRemovedPayload(_Payload):
    group_uuid: str


class GroupJoinRequestPayload(_Payload):
    group_uuid: str
    invite: Invite


class GroupUpdatePayload(_Payload):
    state: GroupState


class EmptyPayload(_Payload):
    pass


class BotJoinRequestPayload(_Payload):
    bot_uuid: str
    bot_name: str


class BotLeavePayload(_Payload):
    bot_uuid: str


class BotAliasSyncPayload(_Payload):
    group_uuid: str
    state_version: int = Field(ge=0)
    aliases: dict[str, str | None] = {}


class BotAliasProposePayload(_Payload):
    bot_uuid: str
    preferred_alias: str


class AnnouncementPayload(_Payload):
    content: str


PAYLOAD_TYPES: dict[EnvelopeType, type[BaseModel]] = {
    EnvelopeType.TEXT: TextPayload,
    EnvelopeType.FILE: FilePayload,
    EnvelopeType.FILE_INLINE: FileInlinePayload,
    EnvelopeType.FILE_P2P_OFFER: FileP2POfferPayload,
    EnvelopeType.FILE_P2P_ANSWER: FileP2PAnswerPayload,
    EnvelopeType.FILE_CHUNK: FileChunkPayload,
    EnvelopeType.FILE_ACK: FileAckPayload,
    EnvelopeType.FILE_RESUME: FileAckPayload,
    EnvelopeType.FILE_COMPLETE: FileCompletePayload,
    EnvelopeType.FILE_CANCEL: FileCancelPayload,
    EnvelopeType.CONTACT_REQUEST: ContactPayload,
    EnvelopeType.CONTACT_ACCEPT: ContactPayload,
    EnvelopeType.CONTACT_DELETE: EmptyPayload,
    EnvelopeType.GROUP_INVITE: GroupInvitePayload,
    EnvelopeType.GROUP_KEY: GroupKeyPayload,
    EnvelopeType.GROUP_REMOVED: GroupRemovedPayload,
    EnvelopeType.GROUP_JOIN_REQUEST: GroupJoinRequestPayload,
    EnvelopeType.GROUP_UPDATE: GroupUpdatePayload,
    EnvelopeType.GROUP_LEAVE: EmptyPayload,
    EnvelopeType.BOT_JOIN_REQUEST: BotJoinRequestPayload,
    EnvelopeType.BOT_LEAVE: BotLeavePayload,
    EnvelopeType.BOT_ALIAS_SYNC: BotAliasSyncPayload,
    EnvelopeType.BOT_ALIAS_PROPOSE: BotAliasProposePayload,
    EnvelopeType.ANNOUNCEMENT: AnnouncementPayload,
    EnvelopeType.PSK_OFF: EmptyPayload,
    EnvelopeType.PING: EmptyPayload,
    EnvelopeType.PONG: EmptyPayload,
}


class IncomingMessage(BaseModel):
    """Paho 投递的入站报文；generation 与 mid 组成当前连接上的 ACK 句柄。"""
    model_config = ConfigDict(frozen=True)

    broker: str
    endpoint: str
    generation: int
    mid: int
    qos: int
    topic: str
    payload: bytes
    retain: bool
    received_at: UtcDatetime
    recovered: bool = False

from enum import StrEnum

from pydantic import BaseModel

from termi_smart_chat.model.common import UtcDatetime


class TransferDirection(StrEnum):
    SEND = "send"
    RECEIVE = "receive"


class TransferStatus(StrEnum):
    PENDING_ACCEPT = "pending_accept"
    SENDING = "sending"
    RECEIVING = "receiving"
    STALLED = "stalled"
    DONE = "done"
    FAILED = "failed"
    CANCELLED = "cancelled"


class TransferTransport(StrEnum):
    MQTT = "mqtt"
    MQTT_INLINE = "mqtt_inline"
    P2P_QUIC = "p2p_quic"
    P2P_TURN = "p2p_turn"


class FileTransfer(BaseModel):
    id: int
    uuid: str
    message_id: int
    direction: TransferDirection
    file_name: str
    mime_type: str | None = None
    size_bytes: int
    sha256: str
    chunk_size: int
    chunk_count: int
    done_chunks: int = 0
    # 点对点接收端已落盘的片号；发送端保存对端确认过的片号。bit i 表示第 i 片。
    received_bits: bytes = b""
    local_path: str
    status: TransferStatus
    transport: TransferTransport = TransferTransport.MQTT
    created_at: UtcDatetime
    updated_at: UtcDatetime

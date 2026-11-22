from pydantic import BaseModel

from termi_smart_chat.model.common import UtcDatetime


class BrokerStatus(BaseModel):
    name: str
    endpoint: str
    enabled: bool
    connected: bool = False
    generation: int = 0
    last_error: str | None = None
    next_retry_at: UtcDatetime | None = None
    max_packet_size: int | None = None

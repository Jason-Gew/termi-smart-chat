from enum import StrEnum
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, SecretStr, model_validator


class Transport(StrEnum):
    TCP = "tcp"
    WEBSOCKETS = "websockets"


class BrokerConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1)
    enabled: bool = True
    host: str = Field(min_length=1)
    port: int = Field(ge=1, le=65535)
    transport: Transport = Transport.TCP
    ws_path: str = "/mqtt"
    tls: bool = True
    tls_min_version: Literal["1.2", "1.3"] = "1.2"
    ca_certs: str | None = None
    client_cert: str | None = None
    client_key: str | None = None
    client_key_password: SecretStr | None = None
    username: str | None = None
    password: SecretStr | None = None
    client_id: str | None = None
    topic_prefix: str = Field(default="tsc", min_length=1)
    qos: int = 1
    keepalive_seconds: int = Field(default=30, ge=5, le=3600)
    session_expiry_hours: int = Field(default=168, ge=0, le=24 * 365)
    # 本连接同时愿意处理的未确认 QoS 1/2 报文数，也是点对点文件的在途分片上限。
    receive_maximum: int = Field(default=20, ge=1, le=65535)

    @model_validator(mode="after")
    def _check(self) -> "BrokerConfig":
        if self.qos not in (1, 2):
            raise ValueError(f"broker {self.name}: qos must be 1 or 2")
        if (self.username is None) != (self.password is None):
            raise ValueError(f"broker {self.name}: username and password must both be set or both be null")
        if bool(self.client_cert) != bool(self.client_key):
            raise ValueError(f"broker {self.name}: client_cert and client_key must both be set or both be null")
        if self.client_key_password is not None and not self.client_key:
            raise ValueError(f"broker {self.name}: client_key_password requires client_key")
        if "/" in self.topic_prefix.strip("/") or any(c in self.topic_prefix for c in "+#"):
            raise ValueError(f"broker {self.name}: topic_prefix must be a single topic level")
        return self

    @property
    def endpoint(self) -> str:
        return f"{self.host}:{self.port}"

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, SecretStr, field_validator, model_validator

DEFAULT_STUN_SERVERS: tuple[str, ...] = (
    "stun.cloudflare.com:3478",
    "stun.l.google.com:19302",
)
DEFAULT_STUN_PORT = 3478
DEFAULT_TURN_PORT = 3478


def parse_host_port(value: str, *, default_port: int, allow_schemes: tuple[str, ...]) -> tuple[str, int]:
    """Parse ``host``, ``host:port``, or ``scheme:host[:port]`` into ``(host, port)``."""
    raw = value.strip()
    if not raw:
        raise ValueError("server address must not be empty")
    lower = raw.lower()
    for scheme in allow_schemes:
        prefix = f"{scheme}:"
        if lower.startswith(prefix):
            raw = raw[len(prefix):].lstrip("/")
            break
    if not raw:
        raise ValueError(f"invalid server address: {value!r}")

    if raw.startswith("["):
        end = raw.find("]")
        if end < 0:
            raise ValueError(f"invalid IPv6 server address: {value!r}")
        host = raw[1:end].strip()
        rest = raw[end + 1:].strip()
        if not rest:
            port = default_port
        elif rest.startswith(":"):
            port = _parse_port(rest[1:], value)
        else:
            raise ValueError(f"invalid server address: {value!r}")
    elif ":" in raw:
        host, port_text = raw.rsplit(":", 1)
        host = host.strip()
        port = _parse_port(port_text, value)
    else:
        host = raw
        port = default_port

    if not host or any(ch.isspace() for ch in host):
        raise ValueError(f"invalid server host: {value!r}")
    return host, port


def _parse_port(text: str, original: str) -> int:
    try:
        port = int(text.strip())
    except ValueError:
        raise ValueError(f"invalid port in server address: {original!r}") from None
    if not 1 <= port <= 65535:
        raise ValueError(f"port out of range in server address: {original!r}")
    return port


class TurnConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    server: str = Field(min_length=1)
    username: str | None = None
    password: SecretStr | None = None
    transport: Literal["udp", "tcp"] = "udp"

    @field_validator("server")
    @classmethod
    def _validate_server(cls, value: str) -> str:
        parse_host_port(value, default_port=DEFAULT_TURN_PORT, allow_schemes=("turn", "turns"))
        return value.strip()

    @model_validator(mode="after")
    def _check_auth(self) -> "TurnConfig":
        has_user = bool(self.username and self.username.strip())
        has_pass = self.password is not None and bool(self.password.get_secret_value())
        if has_user != has_pass:
            raise ValueError("file_transfer.turn: username and password must both be set or both be null")
        return self

    def host_port(self) -> tuple[str, int]:
        return parse_host_port(self.server, default_port=DEFAULT_TURN_PORT, allow_schemes=("turn", "turns"))


class FileTransferConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    enabled: bool = True
    stun: list[str] = Field(default_factory=lambda: list(DEFAULT_STUN_SERVERS))
    turn: TurnConfig | None = None
    inline_max_kb: int = Field(default=24, ge=0, le=48)
    mqtt_fallback_max_mb: int = Field(default=10, ge=0, le=100)
    confirm_above_mb: int = Field(default=50, ge=1, le=1024)
    p2p_timeout_seconds: int = Field(default=12, ge=3, le=60)

    @field_validator("stun", mode="before")
    @classmethod
    def _coerce_stun(cls, value: object) -> object:
        if value is None:
            return []
        if isinstance(value, str):
            stripped = value.strip()
            return [stripped] if stripped else []
        return value

    @field_validator("stun")
    @classmethod
    def _validate_stun(cls, values: list[str]) -> list[str]:
        cleaned: list[str] = []
        for entry in values:
            text = entry.strip()
            if not text:
                continue
            parse_host_port(text, default_port=DEFAULT_STUN_PORT, allow_schemes=("stun",))
            cleaned.append(text)
        return cleaned

    def stun_endpoints(self) -> list[tuple[str, int]]:
        return [parse_host_port(s, default_port=DEFAULT_STUN_PORT, allow_schemes=("stun",)) for s in self.stun]

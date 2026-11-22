import base64
import binascii
from datetime import UTC
from typing import Annotated, Any

from pydantic import AfterValidator, AwareDatetime, BeforeValidator, PlainSerializer

from termi_smart_chat.util.time import format_utc


def _b64_decode(value: Any) -> Any:
    if isinstance(value, str):
        try:
            raw = base64.b64decode(value, validate=True)
        except (binascii.Error, ValueError) as e:
            raise ValueError("invalid base64") from e
        if base64.b64encode(raw).decode("ascii") != value:
            raise ValueError("non-canonical base64")
        return raw
    return value


def b64encode(value: bytes) -> str:
    return base64.b64encode(value).decode("ascii")


UtcDatetime = Annotated[
    AwareDatetime,
    AfterValidator(lambda v: v.astimezone(UTC)),
    PlainSerializer(format_utc, return_type=str, when_used="json"),
]

B64Bytes = Annotated[
    bytes,
    BeforeValidator(_b64_decode),
    PlainSerializer(b64encode, return_type=str, when_used="json"),
]

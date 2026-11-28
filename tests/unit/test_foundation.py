import re
import sys
from datetime import datetime
from types import SimpleNamespace
from unittest import mock

import pytest
from pydantic import ValidationError

from termi_smart_chat.config.app_config import AppSection
from termi_smart_chat.i18n import load
from termi_smart_chat.model.exception import CryptoError, DomainError
from termi_smart_chat.service.encryption import AesGcmCryptoService, FileKeyStore
from termi_smart_chat.util import open_path
from termi_smart_chat.util.console_font import apply_console_font
from termi_smart_chat.util.id_generator import Snowflake, new_message_uuid, new_uuid4
from termi_smart_chat.util.time import format_utc, parse_utc, utc_now
from termi_smart_chat.util.topics import direct_session_uuid


def test_time_roundtrip():
    now = utc_now()
    text = format_utc(now)
    assert re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d{3}Z", text)
    assert parse_utc(text) == now
    with pytest.raises(ValueError):
        format_utc(datetime.now())


def test_snowflake_unique_and_overflow():
    sf = Snowflake(0)
    ids = {sf.next_id() for _ in range(20000)}
    assert len(ids) == 20000
    sf2 = Snowflake(0)
    base = 1_800_000_000_000
    with mock.patch("time.time_ns", return_value=base * 1_000_000):
        issued = {sf2.next_id() for _ in range(4096)}
        with pytest.raises(RuntimeError):
            sf2.next_id()
        with pytest.raises(RuntimeError):
            sf2.next_id()
    with mock.patch("time.time_ns", return_value=(base + 1) * 1_000_000):
        nxt = sf2.next_id()
    assert nxt not in issued and nxt > max(issued)
    with mock.patch("time.time_ns", return_value=(base - 5) * 1_000_000):
        with pytest.raises(RuntimeError):
            sf2.next_id()


def test_generated_uuid_omits_hyphen():
    values = (new_uuid4(), new_message_uuid(), direct_session_uuid(new_uuid4(), new_uuid4()))
    assert all(len(value) == 32 and "-" not in value for value in values)


def _identity(tmp_path, name):
    ks = FileKeyStore(tmp_path / name)
    return ks.create(f"00000000-0000-4000-8000-00000000000{len(name)}", "secret1")


def test_app_error_code_and_message(tmp_path):
    load("en_US")
    try:
        missing = DomainError("error.session_not_found")
        assert str(missing) == missing.error_code == "error.session_not_found"
        assert missing.message == "Session not found."
        unavailable = DomainError("error.broker_unavailable", broker="emqx")
        assert unavailable.message == "Broker emqx is not connected."
        failed = CryptoError("error.crypto_failed")
        assert str(failed) == failed.error_code == "error.crypto_failed"
        assert failed.message == "Decryption or signature verification failed."
        identity = _identity(tmp_path, "peer")
        with pytest.raises(CryptoError) as info:
            AesGcmCryptoService(identity).direct_key(b"\x00", identity.user_uuid, None)
        assert info.value.error_code == "error.crypto_invalid_peer_key"
        load("zh_CN")
        assert info.value.message == "对方公钥无效。"
        assert failed.message == "解密或验签失败。"
    finally:
        load("en_US")


def test_font_size_config_and_apply():
    assert AppSection().font_size is None
    assert AppSection(font_size=16).font_size == 16
    with pytest.raises(ValidationError):
        AppSection(font_size=7)
    with pytest.raises(ValidationError):
        AppSection(font_size=73)

    calls: list[int] = []
    with mock.patch("termi_smart_chat.util.console_font._set_console_font_height",
                    side_effect=lambda size: calls.append(size) or True):
        apply_console_font(None)
        apply_console_font(20)
    if sys.platform == "win32":
        assert calls == [20]
    else:
        assert calls == []


@pytest.mark.parametrize("platform,command", [("win32", None), ("darwin", "open"), ("linux", "xdg-open")])
def test_open_path_uses_platform_viewer(tmp_path, monkeypatch, platform, command):
    path = tmp_path / "invite image.png"
    startfile = mock.Mock()
    popen = mock.Mock()
    monkeypatch.setattr(open_path, "sys", SimpleNamespace(platform=platform))
    monkeypatch.setattr(open_path, "os", SimpleNamespace(startfile=startfile))
    monkeypatch.setattr(open_path, "subprocess", SimpleNamespace(Popen=popen))

    open_path.open_path(path)

    if command is None:
        startfile.assert_called_once_with(path)
        popen.assert_not_called()
    else:
        popen.assert_called_once_with([command, str(path)])
        startfile.assert_not_called()

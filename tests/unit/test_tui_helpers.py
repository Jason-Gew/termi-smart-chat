from types import SimpleNamespace

import pytest
from pydantic import ValidationError

from termi_smart_chat.config.app_config import AppSection
from termi_smart_chat.tui.ui_logging import UiLogBuffer, redact
from termi_smart_chat.tui.widgets.file_name import middle_ellipsis
from termi_smart_chat.tui.widgets.session_list import badge
from termi_smart_chat.util.time import utc_now


def test_badges_widths_and_redaction():
    assert [badge(n) for n in [0, 1, 99, 100]] == ["", "(1)", "(99)", "(99+)"]
    assert AppSection(sidebar_left_width=26).sidebar_left_width == 26
    with pytest.raises(ValidationError):
        AppSection(sidebar_left_width=61)
    text = redact("Bearer abc token=secret https://user:pass@example.com/path?key=123\x1b[31m")
    assert all(s not in text for s in ["abc", "secret", "user:pass", "key=123", "\x1b"])
    assert 'secret value' not in redact('"api_key": "secret value"')
    assert middle_ellipsis("很长的中文文件名example.png", 14).endswith(".png")


def test_bounded_logs():
    buffer = UiLogBuffer()
    for n in range(10000):
        buffer.sink(SimpleNamespace(record={"name": "termi_smart_chat.test", "time": utc_now(),
                     "level": SimpleNamespace(no=20, name="INFO"), "message": f"entry {n}"}))
    assert buffer.dropped == 8000
    assert len(buffer.read(0, 10000)) == 2000
    assert len(buffer.read(0)) == 100

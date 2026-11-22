import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))


@pytest.fixture(autouse=True)
def _keep_invite_image_closed(monkeypatch):
    """生成二维码图片时会打开 PNG，测试里不要拉起系统看图程序。"""
    monkeypatch.setattr("termi_smart_chat.tui.screens.dialogs._open_path", lambda path: None)

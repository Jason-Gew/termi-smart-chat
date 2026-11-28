import pytest


@pytest.fixture(autouse=True)
def _keep_invite_image_closed(monkeypatch):
    """生成二维码图片时会打开 PNG，测试里不要拉起系统看图程序。"""
    monkeypatch.setattr("termi_smart_chat.tui.screens.dialogs.open_path", lambda path: None)

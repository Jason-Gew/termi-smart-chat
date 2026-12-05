import sys
import urllib.request
from pathlib import Path

import pytest
from loguru import logger

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from termi_smart_chat.service import encryption


@pytest.fixture(autouse=True)
def _reset_loguru_handlers():
    """避免前序测试（如调用 main()）把 loguru 绑定到 pytest 已关闭的临时 capsys 流。"""
    yield
    logger.remove()


@pytest.fixture(autouse=True)
def _bypass_system_proxy_for_offline_tests(request, monkeypatch):
    """非联网测试屏蔽宿主系统代理，避免 127.0.0.1 本地 FakeLLM 请求被系统代理劫持返回 502。"""
    if request.node.get_closest_marker("network") is not None:
        return
    for key in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "all_proxy"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("NO_PROXY", "127.0.0.1,localhost,::1")
    monkeypatch.setenv("no_proxy", "127.0.0.1,localhost,::1")
    monkeypatch.setattr(urllib.request, "getproxies", lambda: {})


@pytest.fixture(autouse=True)
def _fast_test_kdf(request, monkeypatch):
    """非加密专项测试使用轻量 Argon2id 参数，保持真实加密链路同时显著提速。"""
    if request.path.name == "test_crypto.py":
        return
    original = encryption.KdfParams

    def fast_kdf(**kwargs):
        kwargs.setdefault("memory_kib", 64)
        kwargs.setdefault("iterations", 1)
        kwargs.setdefault("lanes", 1)
        return original(**kwargs)

    monkeypatch.setattr(encryption, "KdfParams", fast_kdf)

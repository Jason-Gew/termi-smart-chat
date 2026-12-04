import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from termi_smart_chat.service import encryption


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

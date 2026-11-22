import re
from pathlib import Path

SRC = Path(__file__).resolve().parents[1] / "src" / "termi_smart_chat"


def test_no_kind_field_in_models():
    offenders = [str(p.relative_to(SRC)) for p in (SRC / "model").rglob("*.py")
                 if re.search(r"^\s+kind\s*:", p.read_text(encoding="utf-8"), re.MULTILINE)]
    assert offenders == []

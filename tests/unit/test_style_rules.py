import re
from pathlib import Path

SRC = Path(__file__).resolve().parents[2] / "src" / "termi_smart_chat"
COLOR_NAMES = ("red", "green", "blue", "white", "black", "yellow", "cyan", "magenta", "gray", "grey", "orange",
               "purple", "pink", "ansi_")


def test_no_kind_field_in_models():
    offenders = [str(p.relative_to(SRC)) for p in (SRC / "model").rglob("*.py")
                 if re.search(r"^\s+kind\s*:", p.read_text(encoding="utf-8"), re.MULTILINE)]
    assert offenders == []


def test_no_inline_css_in_python():
    offenders = []
    for path in SRC.rglob("*.py"):
        text = path.read_text(encoding="utf-8")
        for pattern in (r"\bDEFAULT_CSS\b", r"^\s*CSS\s*=", r"\.styles\.", r"\bos\.environ\b", r"\bgetenv\("):
            if re.search(pattern, text, re.MULTILINE):
                offenders.append(f"{path.relative_to(SRC)}: {pattern}")
    assert offenders == []


def test_tcss_uses_theme_variables_only():
    offenders = []
    for path in (SRC / "tui" / "styles").glob("*.tcss"):
        text = re.sub(r"/\*.*?\*/", "", path.read_text(encoding="utf-8"), flags=re.DOTALL)
        for lineno, line in enumerate(text.splitlines(), 1):
            if ":" not in line or line.rstrip().endswith("{"):
                continue
            value = line.split(":", 1)[1].lower()
            if re.search(r"#[0-9a-f]{3,8}\b|\brgba?\(|\bhsla?\(", value) or any(
                    re.search(rf"(?<![\w$-]){name}", value) for name in COLOR_NAMES):
                offenders.append(f"{path.name}:{lineno}: {line.strip()}")
    assert offenders == []


def test_ui_layer_is_framework_agnostic():
    forbidden = re.compile(r"^\s*(?:from|import)\s+(?:textual|rich|PySide6|PyQt5|PyQt6)\b", re.MULTILINE)
    offenders = []
    for path in (SRC / "ui").rglob("*.py"):
        text = path.read_text(encoding="utf-8")
        if forbidden.search(text):
            offenders.append(str(path.relative_to(SRC)))
    assert offenders == []

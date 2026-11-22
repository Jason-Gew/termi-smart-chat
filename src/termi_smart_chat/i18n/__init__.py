from functools import cache
from pathlib import Path

import yaml

LANGUAGES = ("en_US", "zh_CN")
FALLBACK = "en_US"
_DIR = Path(__file__).parent
_current = FALLBACK


def _flatten(data: dict, prefix: str = "") -> dict[str, str]:
    result: dict[str, str] = {}
    for key, value in data.items():
        full = f"{prefix}{key}"
        if isinstance(value, dict):
            result.update(_flatten(value, f"{full}."))
        else:
            result[full] = str(value)
    return result


@cache
def _table(lang: str) -> dict[str, str]:
    path = _DIR / f"{lang}.yaml"
    if not path.is_file():
        return {}
    return _flatten(yaml.safe_load(path.read_text(encoding="utf-8")) or {})


def load(lang: str) -> None:
    global _current
    _current = lang if lang in LANGUAGES else FALLBACK
    _table(_current)


def current() -> str:
    return _current


def t(key: str, **kwargs: object) -> str:
    text = _table(_current).get(key) or _table(FALLBACK).get(key) or key
    if kwargs:
        try:
            return text.format(**kwargs)
        except (KeyError, IndexError, ValueError):
            return text
    return text

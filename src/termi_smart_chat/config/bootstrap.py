"""首次启动模板、配置校验与安全持久化，不依赖仓库外部文件。"""


import os
import re
import secrets

from importlib.resources import files
from pathlib import Path
from typing import Any
from yaml import safe_dump, safe_load


REQUIRED_INPUT = "<Must Input Your Own>"
_LANGUAGE_LINE_RE = re.compile(r"^(\s*language:\s*)\S+", re.MULTILINE)


def generate_client_id() -> str:
    """生成 32 位随机小写十六进制 MQTT client_id。"""
    return secrets.token_hex(16)


def create_default_config(path: Path, language: str | None = None) -> bool:
    """仅在文件不存在时创建；返回是否新建，不覆盖已有配置。"""
    if path.exists():
        return False
    template = files("termi_smart_chat.config").joinpath("default.yaml").read_text(encoding="utf-8")
    if language in ("en_US", "zh_CN"):
        template = _LANGUAGE_LINE_RE.sub(rf"\g<1>{language}", template, count=1)
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        with path.open("x", encoding="utf-8") as config_file:
            config_file.write(template)
    except FileExistsError:
        return False
    return True


def placeholder_paths(value: object, path: str = "", ancestors: frozenset[int] = frozenset()) -> list[str]:
    """返回含占位符的 YAML 字段路径，不输出字段值或密钥。"""
    if isinstance(value, str):
        return [path or "<root>"] if REQUIRED_INPUT in value else []
    if not isinstance(value, (dict, list)) or id(value) in ancestors:
        return []
    ancestors = ancestors | {id(value)}
    missing: list[str] = []
    if isinstance(value, dict):
        for key, child in value.items():
            missing.extend(placeholder_paths(child, f"{path}.{key}" if path else str(key), ancestors))
    else:
        for index, child in enumerate(value):
            missing.extend(placeholder_paths(child, f"{path}[{index}]", ancestors))
    return missing


def config_needs_setup(config_file: Path) -> tuple[bool, list[str]]:
    """判断配置文件是否缺失或仍有未填写占位符；语法错误直接向上抛出。"""
    if not config_file.is_file() or config_file.stat().st_size == 0:
        return True, []
    raw = safe_load(config_file.read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        return False, []
    missing = placeholder_paths(raw)
    return bool(missing), missing


def load_raw_config(config_file: Path) -> dict[str, Any]:
    """读取原始 YAML 字典；不存在时返回默认模板内容。"""
    if config_file.is_file() and config_file.stat().st_size > 0:
        raw = safe_load(config_file.read_text(encoding="utf-8"))
        if isinstance(raw, dict):
            return raw
    template = files("termi_smart_chat.config").joinpath("default.yaml").read_text(encoding="utf-8")
    loaded = safe_load(template)
    return loaded if isinstance(loaded, dict) else {}


def _dump_config_yaml(data: dict[str, Any]) -> str:
    """按顶层段落序列化为 YAML，并在不同顶层单元之间插入空行以提升可读性。"""
    if not data:
        return "{}\n"
    blocks = [
        safe_dump({key: value}, allow_unicode=True, sort_keys=False).rstrip("\n")
        for key, value in data.items()
    ]
    return "\n\n".join(blocks) + "\n"


def save_raw_config(config_file: Path, data: dict[str, Any]) -> None:
    """校验并原子写入 config.yaml，保留原文件中未识别的顶层段落。"""
    from termi_smart_chat.config.app_config import AppConfig, AppPaths

    missing = placeholder_paths(data)
    if missing:
        raise ValueError("配置包含未填写占位符: " + ", ".join(missing))
    validated = AppConfig.model_validate(data)
    paths = AppPaths(config_file.resolve().parents[1])
    for broker in validated.brokers:
        if broker.enabled and broker.ca_certs:
            ca = paths.resolve(broker.ca_certs)
            if not ca.is_file():
                raise ValueError(f"broker {broker.name}: ca_certs not found: {ca}")

    merged: dict[str, Any] = {}
    if config_file.is_file() and config_file.stat().st_size > 0:
        existing = safe_load(config_file.read_text(encoding="utf-8"))
        if isinstance(existing, dict):
            merged.update(existing)
    merged.update(data)

    config_file.parent.mkdir(parents=True, exist_ok=True)
    content = _dump_config_yaml(merged)
    tmp = config_file.with_suffix(".yaml.tmp")
    with tmp.open("w", encoding="utf-8") as handle:
        handle.write(content)
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(tmp, config_file)

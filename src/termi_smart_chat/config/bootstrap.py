"""首次启动模板、配置校验与安全持久化，不依赖仓库外部文件。"""

from importlib.resources import files
import os
from pathlib import Path
from typing import Any

from yaml import safe_dump, safe_load

REQUIRED_INPUT = "<Must Input Your Own>"


def create_default_config(path: Path) -> bool:
    """仅在文件不存在时创建；返回是否新建，不覆盖已有配置。"""
    if path.exists():
        return False
    template = files("termi_smart_chat.config").joinpath("default.yaml").read_text(encoding="utf-8")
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
    content = safe_dump(merged, allow_unicode=True, sort_keys=False)
    tmp = config_file.with_suffix(".yaml.tmp")
    with tmp.open("w", encoding="utf-8") as handle:
        handle.write(content)
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(tmp, config_file)

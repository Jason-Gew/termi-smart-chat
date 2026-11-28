"""首次启动模板与用户必填项提示，不依赖仓库外部文件。"""

from importlib.resources import files
from pathlib import Path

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

from pathlib import Path

import yaml
from loguru import logger
from pydantic import BaseModel, ConfigDict, ValidationError
from textual.app import App
from textual.theme import Theme

BUILTIN_DIR = Path(__file__).parent / "themes"
DEFAULT_THEME = "terminal-dark"
REMOVED_THEMES = frozenset({
    "catppuccin-frappe",
    "catppuccin-latte",
    "catppuccin-macchiato",
    "catppuccin-mocha",
    "gruvbox",
    "nord",
    "rose-pine",
    "rose-pine-dawn",
    "rose-pine-moon",
    "solarized-dark",
    "solarized-light",
})


class ThemeConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str
    primary: str
    secondary: str | None = None
    accent: str | None = None
    foreground: str | None = None
    background: str | None = None
    surface: str | None = None
    panel: str | None = None
    success: str | None = None
    warning: str | None = None
    error: str | None = None
    boost: str | None = None
    dark: bool = True
    variables: dict[str, str] = {}

    def to_theme(self) -> Theme:
        return Theme(**self.model_dump())


def _load_dir(app: App, directory: Path, builtin: bool) -> list[tuple[str, str]]:
    """注册目录中的主题，返回被跳过的 (文件名, 原因)。"""
    skipped: list[tuple[str, str]] = []
    if not directory.is_dir():
        return skipped
    for path in sorted(directory.glob("*.yaml")):
        try:
            config = ThemeConfig.model_validate(yaml.safe_load(path.read_text(encoding="utf-8")))
            if config.name in REMOVED_THEMES:
                raise ValueError(f"theme {config.name} is no longer available")
            if config.name in app.available_themes:
                raise ValueError(f"duplicate theme name {config.name}")
            app.register_theme(config.to_theme())
        except (OSError, yaml.YAMLError, ValidationError, ValueError) as e:
            reason = str(e).splitlines()[0][:120]
            logger.warning("theme {} skipped: {}", path.name, reason)
            if builtin:
                raise
            skipped.append((path.name, reason))
    return skipped


def register_themes(app: App, user_dir: Path) -> list[tuple[str, str]]:
    for name in REMOVED_THEMES:
        app.unregister_theme(name)
    _load_dir(app, BUILTIN_DIR, builtin=True)
    return _load_dir(app, user_dir, builtin=False)

from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator
from yaml import safe_load

from termi_smart_chat.config.llm_config import AIConfig
from termi_smart_chat.config.ai_tool_config import WebSearchConfig
from termi_smart_chat.config.file_transfer_config import FileTransferConfig
from termi_smart_chat.config.mqtt_config import BrokerConfig
from termi_smart_chat.config.bootstrap import create_default_config, placeholder_paths

PROJECT_ROOT = Path(__file__).resolve().parents[3]

LogLevel = Literal["TRACE", "DEBUG", "INFO", "SUCCESS", "WARNING", "ERROR", "CRITICAL"]
NotificationMode = Literal["none", "bell", "osc", "both"]


class AppSection(BaseModel):
    model_config = ConfigDict(extra="forbid")

    language: Literal["en_US", "zh_CN"] = "zh_CN"
    theme: str = "terminal-dark"
    sidebar_left_width: int = Field(default=30, ge=20, le=60)
    sidebar_right_width: int = Field(default=34, ge=24, le=80)
    # 控制台字符高度（像素）。None 表示不改终端字体。
    font_size: int | None = Field(default=None, ge=8, le=72)
    max_file_mb: int = Field(default=20, ge=1, le=1024)
    notification_mode: NotificationMode = "bell"
    enable_keystore: bool = False
    log_level: LogLevel = "INFO"
    log_dir: str = "log"


class PresenceConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    interval_seconds: int = Field(default=60, ge=10, le=600)
    inactive_after_missed: int = Field(default=10, ge=1, le=1000)
    offline_after_hours: int = Field(default=24, ge=1, le=24 * 365)


@dataclass(frozen=True)
class AppPaths:
    root: Path

    @property
    def config_dir(self) -> Path:
        return self.root / "config"

    @property
    def config_file(self) -> Path:
        return self.config_dir / "config.yaml"

    @property
    def user_theme_dir(self) -> Path:
        return self.root / "config" / "themes"

    @property
    def data_dir(self) -> Path:
        return self.root / "data"

    @property
    def db_file(self) -> Path:
        return self.data_dir / "chat.db"

    @property
    def journal_file(self) -> Path:
        return self.data_dir / "journal.db"

    @property
    def lock_file(self) -> Path:
        return self.data_dir / ".lock"

    @property
    def key_dir(self) -> Path:
        return self.root / "key"

    @property
    def file_dir(self) -> Path:
        return self.root / "file"

    @property
    def tmp_dir(self) -> Path:
        return self.file_dir / "tmp"

    def resolve(self, value: str) -> Path:
        path = Path(value)
        return path if path.is_absolute() else self.root / path

    def ensure_directories(self) -> None:
        """补齐运行目录；密钥由注册流程创建。"""
        for directory in (self.config_dir, self.data_dir, self.key_dir, self.file_dir, self.tmp_dir):
            directory.mkdir(parents=True, exist_ok=True)


class AppConfig(BaseModel):
    """顶层未识别的段落会被忽略，便于在同一文件里放尚未实现的配置。"""

    model_config = ConfigDict(extra="ignore")

    app: AppSection = AppSection()
    presence: PresenceConfig = PresenceConfig()
    brokers: list[BrokerConfig] = []
    ai: AIConfig = AIConfig()
    web_search: WebSearchConfig = WebSearchConfig()
    file_transfer: FileTransferConfig = FileTransferConfig()

    @model_validator(mode="after")
    def _check(self) -> "AppConfig":
        names = [b.name for b in self.brokers]
        if len(names) != len(set(names)):
            raise ValueError("brokers: name must be unique")
        endpoints = [b.endpoint for b in self.brokers]
        if len(endpoints) != len(set(endpoints)):
            raise ValueError("brokers: host:port must be unique")
        if not any(b.enabled for b in self.brokers) and not self.ai.bots:
            raise ValueError("config: at least one enabled broker or AI bot must be configured")
        bot_names = [b.name for b in self.ai.bots]
        if len(bot_names) != len(set(bot_names)):
            raise ValueError("ai.bots: name must be unique")
        return self

    def broker(self, name: str | None) -> BrokerConfig | None:
        return next((b for b in self.brokers if b.name == name), None)

    def broker_by_endpoint(self, host: str, port: int) -> BrokerConfig | None:
        return next((b for b in self.brokers if b.host == host and b.port == port), None)

    def enabled_brokers(self) -> list[BrokerConfig]:
        return [b for b in self.brokers if b.enabled]


_config: AppConfig | None = None
_paths: AppPaths | None = None


def load_app_config(root: Path = PROJECT_ROOT) -> AppConfig:
    """读取并校验 config/config.yaml；相对路径按 root 解析为绝对路径。"""
    global _config, _paths
    paths = AppPaths(root.resolve())
    paths.ensure_directories()
    created = create_default_config(paths.config_file)
    if not paths.config_file.is_file() or paths.config_file.stat().st_size == 0:
        raise FileNotFoundError(f"config file missing or empty: {paths.config_file}")
    with paths.config_file.open(encoding="utf-8") as config_file:
        raw_config = safe_load(config_file)
    missing = placeholder_paths(raw_config)
    if missing:
        status = "已创建默认配置" if created else "配置尚未填写完成"
        fields = "\n".join(f"  - {field}" for field in missing)
        raise ValueError(f"{status}: {paths.config_file}\n请填写以下必填项后重新启动：\n{fields}")
    config = AppConfig.model_validate(raw_config)
    config.app.log_dir = str(paths.resolve(config.app.log_dir))
    for broker in config.brokers:
        for attr in ("ca_certs", "client_cert", "client_key"):
            raw_path = getattr(broker, attr)
            if raw_path:
                resolved = paths.resolve(raw_path)
                if broker.enabled and not resolved.is_file():
                    raise ValueError(f"broker {broker.name}: {attr} not found: {resolved}")
                setattr(broker, attr, str(resolved))
    _config, _paths = config, paths
    return config


def get_app_config() -> AppConfig:
    if _config is None:
        raise RuntimeError("config not loaded")
    return _config


def get_app_paths() -> AppPaths:
    if _paths is None:
        raise RuntimeError("config not loaded")
    return _paths

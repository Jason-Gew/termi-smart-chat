import sys
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import UTC, time
from pathlib import Path

from loguru import logger

from termi_smart_chat.config.app_config import get_app_config
from termi_smart_chat.util.id_generator import compact_uuid


message_uid_context: ContextVar[str] = ContextVar("message_uid", default="-")


def message_id_filter(record: dict) -> bool:
    """从上下文获取 message_uid，并为无上下文日志补齐默认值。"""
    record["extra"]["message_uid"] = message_uid_context.get()
    return True


@contextmanager
def message_context(message_uid: str):
    # 规范化 UUID，拒绝把未校验的远端字符串拼入日志上下文。
    try:
        value = compact_uuid(message_uid)

    except (ValueError, TypeError):
        value = "-"
    token = message_uid_context.set(value)

    try:
        yield

    finally:
        message_uid_context.reset(token)


def sanitize(text: object, limit: int = 300) -> str:
    """外部错误文本脱敏：去掉控制字符并截断。"""
    value = "".join(c if c.isprintable() else " " for c in str(text))
    return value[:limit]


LOG_FORMAT: str = (
    "<green>{time:YYYY-MM-DDTHH:mm:ss.SSS[Z]!UTC}</green> | "
    "<level>{level: <8}</level> | {extra[message_uid]} | "
    "<cyan>{name}</cyan>#<cyan>{function}</cyan>:<cyan>{line}</cyan> : "
    "<level>{message}</level>"
)


def setup_bootstrap_logging() -> int:
    """配置启动前/退出后的控制台日志（输出至当前 sys.stderr），供配置未就绪阶段使用。"""
    logger.remove()
    return logger.add(
        sys.stderr,
        format=LOG_FORMAT,
        level="INFO",
        filter=message_id_filter,
        diagnose=False,
        backtrace=False,
    )


def setup_logging() -> int:
    cfg = get_app_config().app
    logger.remove()
    console_sink_id = logger.add(
        sys.stdout,
        format=LOG_FORMAT,
        level=cfg.log_level,
        filter=message_id_filter,
        diagnose=False,
        backtrace=False,
    )
    Path(cfg.log_dir).mkdir(parents=True, exist_ok=True)
    logger.add(
        str(Path(cfg.log_dir) / "app_{time:YYYY-MM-DD!UTC}.log"),
        format=LOG_FORMAT,
        rotation=time(0, 0, tzinfo=UTC),
        retention="14 days",
        level="DEBUG",
        encoding="utf-8",
        enqueue=True,
        filter=message_id_filter,
        colorize=False,
        diagnose=False,
        backtrace=False,
    )
    return console_sink_id

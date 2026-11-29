"""可选终端提醒工具：BEL 响铃与隐私脱敏的 OSC 9 通知。"""

import re
import sys

_CTRL_RE = re.compile(r"[\x00-\x1f\x7f-\x9f;]+")


def sanitize_osc_text(text: str, max_len: int = 120) -> str:
    """清除控制字符与 OSC 分隔符，避免污染终端转义序列。"""
    cleaned = _CTRL_RE.sub(" ", text).strip()
    return cleaned[:max_len]


def build_osc9(title: str, body: str) -> str:
    """构造 OSC 9 终端桌面通知序列（兼容 Windows Terminal / iTerm2 / WezTerm / Kitty）。"""
    head = sanitize_osc_text(title, 40)
    detail = sanitize_osc_text(body, 100)
    message = f"{head}: {detail}" if head and detail else (head or detail)
    return f"\x1b]9;{message}\x07"


def notify_terminal(app, mode: str, title: str, body: str) -> None:
    """按配置触发终端响铃（BEL）和/或 OSC 通知，永不抛出异常中断界面。"""
    if mode == "none":
        return
    if mode in ("bell", "both"):
        try:
            app.bell()
        except Exception:  # noqa: BLE001 - best-effort terminal alert
            pass
    if mode in ("osc", "both"):
        seq = build_osc9(title, body)
        _write_osc(app, seq)


def _write_osc(app, sequence: str) -> None:
    driver = getattr(app, "_driver", None)
    if driver is not None and hasattr(driver, "write"):
        try:
            driver.write(sequence)
            return
        except Exception:  # noqa: BLE001 - fallback below
            pass
    stream = getattr(sys, "__stdout__", None) or sys.stdout
    if stream is not None and getattr(stream, "isatty", lambda: False)():
        try:
            stream.write(sequence)
            stream.flush()
        except OSError:
            pass

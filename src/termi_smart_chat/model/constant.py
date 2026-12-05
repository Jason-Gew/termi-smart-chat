from typing import Literal

APP_TITLE = "Termi Smart Chat"

BANNER = """
 ______              _    ____               __     _______        __ 
/_  __/__ ______ _  (_)  / __/_ _  ___ _____/ /_   / ___/ /  ___ _/ /_
 / / / -_) __/  ' \\/ /  _\\ \\/  ' \\/ _ `/ __/ __/  / /__/ _ \\/ _ `/ __/
/_/  \\__/_/ /_/_/_/_/  /___/_/_/_/\\_,_/_/  \\__/   \\___/_//_/\\_,_/\\__/  v{version}
"""

UTF8 = "utf-8"

# i18n Language
ZH_CN = "zh_CN"
EN_US = "en_US"


# Role
ROLE_USER = "user"
ROLE_SYSTEM = "system"
ROLE_ASSISTANT = "assistant"


# Operation Keys
APP_QUIT = "ctrl+q"
KEY_NEW_CHAT = "ctrl+n"
KEY_NEW_AI_CHAT = "ctrl+shift+n"
KEY_SEARCH = "ctrl+k"
KEY_NEW_GROUP = "ctrl+g"
KEY_UPLOAD = "ctrl+u"
KEY_PASTE_IMAGE_ALT = "alt+v"
KEY_PASTE_IMAGE = "ctrl+shift+v"
KEY_MY_INVITE = "ctrl+e"
KEY_REQUESTS = "ctrl+r"
KEY_TOGGLE_SESSIONS = "f5"
KEY_TOGGLE_INFO = "f6"
KEY_TOGGLE_LOGS = "f7"
KEY_ESCAPE = "escape"
KEY_DELETE = "delete"
KEY_ENTER = "enter"
KEY_SHIFT_ENTER = "shift+enter"
KEY_UP = "up"
KEY_DOWN = "down"
KEY_TAB = "tab"
KEY_SHIFT_TAB = "shift+tab"


# Key Display Labels
KEY_LABEL_QUIT = "Ctrl+Q"
KEY_LABEL_NEW_CHAT = "Ctrl+N"
KEY_LABEL_SEARCH = "Ctrl+K"
KEY_LABEL_NEW_GROUP = "Ctrl+G"
KEY_LABEL_MY_INVITE = "Ctrl+E"
KEY_LABEL_REQUESTS = "Ctrl+R"
KEY_LABEL_TOGGLE_SESSIONS = "F5"
KEY_LABEL_TOGGLE_LOGS = "F7"


# UI Symbols & Glyphs
POINT_RIGHT = "▶"
POINT_LEFT = "◀"
POINT_UP = "▲"
POINT_DOWN = "▼"
POINT_RIGHT_SMALL = "▸"
SYMBOL_CLOSE = "×"
SYMBOL_PIN = "★"
SYMBOL_REPLY = "↩"
SYMBOL_BULLET = "•"
SYMBOL_MIDDLE_DOT = "·"
SYMBOL_ELLIPSIS = "…"
PRESENCE_ONLINE_GLYPH = "●"
PRESENCE_INACTIVE_GLYPH = "◐"
PRESENCE_OFFLINE_GLYPH = "○"
AI_SPINNER_FRAMES: tuple[str, ...] = ("|", "/", "-", "\\")


# UI Tags & Badges
TAG_GROUP = "G"
TAG_AI = "AI"
BADGE_IMAGE = "[IMG]"
BADGE_FILE = "[File]"


# Themes
THEME_TERMINAL_DARK = "terminal-dark"
THEME_TERMINAL_LIGHT = "terminal-light"
DEFAULT_THEME = THEME_TERMINAL_DARK
LEGACY_THEME_MAP: dict[str, str] = {
    "termi-light": THEME_TERMINAL_LIGHT,
    "termi-dark": THEME_TERMINAL_DARK,
}
REMOVED_THEMES: frozenset[str] = frozenset({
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


# Notification Modes
NOTIFY_MODE_NONE: Literal["none"] = "none"
NOTIFY_MODE_BELL: Literal["bell"] = "bell"
NOTIFY_MODE_OSC: Literal["osc"] = "osc"
NOTIFY_MODE_BOTH: Literal["both"] = "both"
NotificationMode = Literal["none", "bell", "osc", "both"]
NOTIFICATION_MODES: dict[str, NotificationMode] = {
    NOTIFY_MODE_NONE: NOTIFY_MODE_NONE,
    NOTIFY_MODE_BELL: NOTIFY_MODE_BELL,
    NOTIFY_MODE_OSC: NOTIFY_MODE_OSC,
    NOTIFY_MODE_BOTH: NOTIFY_MODE_BOTH,
}


# TUI Layout & Pagination
DEFAULT_SIDEBAR_LEFT_WIDTH = 30
DEFAULT_SIDEBAR_RIGHT_WIDTH = 34
MIN_SIDEBAR_LEFT_WIDTH = 20
MAX_SIDEBAR_LEFT_WIDTH = 60
MIN_SIDEBAR_RIGHT_WIDTH = 24
MAX_SIDEBAR_RIGHT_WIDTH = 80
COMPACT_WIDTH = 100
MIN_MAIN_WIDTH = 60
SHORT_HEIGHT = 30
MESSAGE_PAGE_SIZE = 50


# Format & Static Options
SIZE_UNITS: tuple[str, ...] = ("B", "KB", "MB", "GB")
TIME_FORMAT = "%H:%M"
DATE_FORMAT = "%Y-%m-%d"
DATETIME_FORMAT = "%Y-%m-%d %H:%M"
LOG_TIME_FORMAT = "%H:%M:%S"
LOG_LEVEL_OPTIONS: list[tuple[str, int]] = [
    ("DEBUG", 10),
    ("INFO", 20),
    ("WARNING", 30),
    ("ERROR", 40),
]
BOT_TYPE_OPTIONS: list[tuple[str, str]] = [
    ("OpenAI Chat Completions", "openai_chat"),
    ("OpenAI Responses API", "openai_responses"),
]
COMPAT_OPTIONS: list[tuple[str, str]] = [
    ("generic", "generic"),
    ("openai", "openai"),
    ("deepseek", "deepseek"),
    ("glm", "glm"),
    ("qwen", "qwen"),
]
TRANSPORT_OPTIONS: list[tuple[str, str]] = [
    ("TCP", "tcp"),
    ("WebSockets", "websockets"),
]
INVITE_URI_SCHEME = "tsc://"
OPTION_LOCAL_AI = "__local_ai__"
OPTION_IMPORT = "__import__"
OPTION_REMARK = "__remark__"

# MQTT Client Defaults
MQTT_DEFAULT_MAX_PACKET = 1024 * 1024
MQTT_ACK_TIMEOUT = 30.0
MQTT_QUEUE_MAX_ITEMS = 256
MQTT_QUEUE_MAX_BYTES = 32 * 1024 * 1024
MQTT_HANDOFF_MAX = 64
MQTT_STOP_JOIN_SECONDS = 2.0
MQTT_SUBSCRIBE_QOS = 1

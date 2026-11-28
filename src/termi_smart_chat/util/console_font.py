"""按配置调整 Windows 控制台字号。Textual 不绘制字体，字符大小由终端决定。"""

import sys
from ctypes import POINTER, Structure, byref, sizeof
from ctypes.wintypes import BOOL, DWORD, HANDLE, SHORT, UINT, ULONG, WCHAR

from loguru import logger

_STD_OUTPUT_HANDLE = -11
_LF_FACESIZE = 32


class _Coord(Structure):
    _fields_ = [("X", SHORT), ("Y", SHORT)]


class _ConsoleFontInfoEx(Structure):
    _fields_ = [
        ("cbSize", ULONG),
        ("nFont", DWORD),
        ("dwFontSize", _Coord),
        ("FontFamily", UINT),
        ("FontWeight", UINT),
        ("FaceName", WCHAR * _LF_FACESIZE),
    ]


def apply_console_font(font_size: int | None) -> None:
    """把当前控制台字体的字符高度设为 font_size 像素。None 表示保持终端原样。"""
    if font_size is None:
        return
    if sys.platform != "win32" or not _set_console_font_height(font_size):
        logger.warning(
            "app.font_size {} was not applied; set the font size in your terminal settings",
            font_size,
        )


def _set_console_font_height(font_size: int) -> bool:
    from ctypes import WinDLL

    kernel = WinDLL("kernel32", use_last_error=True)
    kernel.GetStdHandle.argtypes = [DWORD]
    kernel.GetStdHandle.restype = HANDLE
    kernel.GetCurrentConsoleFontEx.argtypes = [HANDLE, BOOL, POINTER(_ConsoleFontInfoEx)]
    kernel.GetCurrentConsoleFontEx.restype = BOOL
    kernel.SetCurrentConsoleFontEx.argtypes = [HANDLE, BOOL, POINTER(_ConsoleFontInfoEx)]
    kernel.SetCurrentConsoleFontEx.restype = BOOL

    handle = kernel.GetStdHandle(_STD_OUTPUT_HANDLE)
    info = _ConsoleFontInfoEx()
    info.cbSize = sizeof(info)
    if not kernel.GetCurrentConsoleFontEx(handle, False, byref(info)):
        return False
    width = info.dwFontSize.X
    info.dwFontSize.X = 0
    info.dwFontSize.Y = font_size
    if kernel.SetCurrentConsoleFontEx(handle, False, byref(info)):
        return True
    info.dwFontSize.X = width
    info.dwFontSize.Y = font_size
    return bool(kernel.SetCurrentConsoleFontEx(handle, False, byref(info)))

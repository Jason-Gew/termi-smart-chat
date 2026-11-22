from pathlib import Path

import qrcode
import zxingcpp
from PIL import Image


def _matrix(data: str) -> list[list[bool]]:
    qr = qrcode.QRCode(error_correction=qrcode.constants.ERROR_CORRECT_L, border=4)
    qr.add_data(data)
    qr.make(fit=True)
    return qr.get_matrix()


def render_qr_text(data: str) -> str:
    """用 Unicode 半字符块渲染二维码，每个字符表示上下两个模块。"""
    matrix = _matrix(data)
    if len(matrix) % 2:
        matrix.append([False] * len(matrix[0]))
    lines: list[str] = []
    for top, bottom in zip(matrix[0::2], matrix[1::2]):
        row = []
        for t, b in zip(top, bottom):
            if t and b:
                row.append("█")
            elif t:
                row.append("▀")
            elif b:
                row.append("▄")
            else:
                row.append(" ")
        lines.append("".join(row))
    return "\n".join(lines)


def save_qr_png(data: str, path: Path) -> Path:
    img = qrcode.make(data, error_correction=qrcode.constants.ERROR_CORRECT_L, border=4)
    path.parent.mkdir(parents=True, exist_ok=True)
    img.save(path)
    return path


def read_qr_image(path: Path) -> str:
    with Image.open(path) as img:
        results = zxingcpp.read_barcodes(img)
    for result in results:
        if result.text:
            return result.text
    raise ValueError("no QR code found in image")

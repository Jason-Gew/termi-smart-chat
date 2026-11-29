from rich.cells import cell_len
from textual.widgets import Label

from termi_smart_chat.model import constant
from termi_smart_chat.tui.format import clean_text


def middle_ellipsis(text: str, width: int) -> str:
    if cell_len(text) <= width:
        return text
    if width <= 1:
        return constant.SYMBOL_ELLIPSIS if width else ""
    tail_budget = min(max(4, width // 3), width - 1)
    tail = ""
    for char in reversed(text):
        if cell_len(char + tail) > tail_budget:
            break
        tail = char + tail
    head = ""
    for char in text:
        if cell_len(head + char) > width - 1 - cell_len(tail):
            break
        head += char
    return head + constant.SYMBOL_ELLIPSIS + tail


class FileName(Label):
    def __init__(self, text: str, **kwargs) -> None:
        self.full_name = clean_text(text)
        super().__init__(self.full_name, markup=False, **kwargs)
        self.tooltip = self.full_name

    def on_resize(self) -> None:
        self.update(middle_ellipsis(self.full_name, self.content_size.width))

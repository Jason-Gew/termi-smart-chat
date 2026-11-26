"""离线界面：布局、日志、二维码、会话分组和未读标记。"""
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest
from loguru import logger
from rich.cells import cell_len
from textual.widgets import Button, Label, RichLog, TextArea

from termi_smart_chat import i18n
from termi_smart_chat.config.app_config import AppSection
from termi_smart_chat.model.events import MessageChanged
from termi_smart_chat.model.exception import DomainError
from termi_smart_chat.model.message import Message, MessageStatus, MessageType
from termi_smart_chat.model.user_meta import UserType
from termi_smart_chat.tui.app import TermiChatApp
from termi_smart_chat.tui.screens.main import MainScreen
from termi_smart_chat.tui.screens.dialogs import InviteDialog
from termi_smart_chat.tui.theme_loader import register_themes
from termi_smart_chat.tui.ui_logging import UiLogBuffer, redact
from termi_smart_chat.tui.widgets.chat_view import MessageView, Composer
from termi_smart_chat.tui.widgets.log_panel import LogPanel, LogDetailDialog
from termi_smart_chat.tui.widgets.session_list import SessionEntry, badge
from termi_smart_chat.util.id_generator import new_uuid4
from termi_smart_chat.util.qr import render_qr_text, save_qr_png, read_qr_image
from termi_smart_chat.util.time import utc_now
from termi_smart_chat.tui.widgets.file_name import middle_ellipsis
from tests.test_ai import make_services


@pytest.fixture(autouse=True)
def terminal_colors(monkeypatch):
    monkeypatch.delenv("NO_COLOR", raising=False)


def assert_send_not_covered(main):
    """信息栏和折叠按钮与发送按钮并排，收起或展开都不互相遮挡。"""
    send = main.query_one("#btn-send")
    info = main.query_one("#info-region")
    toggle = main.query_one("#info-toggle")
    chat = main.query_one("#chat-view")
    assert send.region.width > 0 and send.region.height > 0
    assert not chat.region.overlaps(info.region)
    assert not send.region.overlaps(info.region)
    assert not send.region.overlaps(toggle.region)
    assert send.region.right <= info.region.x
    assert info.region.right <= main.app.size.width
    assert toggle.region.x >= info.region.x
    assert toggle.region.right <= info.region.right


def capture(app, name):
    """Rasterize actual Textual cells for local visual review, without a GUI."""
    from PIL import Image, ImageDraw, ImageFont
    from rich.cells import cell_len
    folder = Path(__file__).resolve().parents[2] / "output/tui-upgrade"
    folder.mkdir(parents=True, exist_ok=True)
    app.save_screenshot(name + ".svg", path=folder)
    if not Path("C:/Windows/Fonts/consola.ttf").is_file():
        return
    font = ImageFont.truetype("C:/Windows/Fonts/consola.ttf", 16)
    cjk = ImageFont.truetype("C:/Windows/Fonts/msyh.ttc", 16)
    img = Image.new("RGB", (app.size.width * 10, app.size.height * 22))
    draw = ImageDraw.Draw(img)
    for y, strip in enumerate(app.screen._compositor.render_strips()):
        x = 0
        for segment in strip:
            style = segment.style
            bg = style.bgcolor.get_truecolor() if style and style.bgcolor else (0, 0, 0)
            fg = style.color.get_truecolor() if style and style.color else (255, 255, 255)
            width = cell_len(segment.text)
            draw.rectangle((x * 10, y * 22, (x + width) * 10, (y + 1) * 22), fill=tuple(bg))
            for char in segment.text:
                draw.text((x * 10, y * 22), char, font=cjk if ord(char) > 0x3000 else font, fill=tuple(fg))
                x += cell_len(char)
    img.save(folder / (name + ".png"))


class OfflineApp(TermiChatApp):
    CSS_PATH = [Path(__file__).resolve().parents[2] / "src/termi_smart_chat/tui" / p
                for p in TermiChatApp.CSS_PATH]
    def on_mount(self, event):
        event.prevent_default()
        register_themes(self, self.ctx.paths.user_theme_dir)
        i18n.load("zh_CN")
        self.theme = "textual-light"
        self.user = self.services.me
        self.main_screen = MainScreen(self.services, self.services.bots)
        self.push_screen(self.main_screen)


def setup(tmp_path, logs=False):
    svc = make_services(tmp_path, "http://127.0.0.1:9/v1", {"Test Bot": "fake"})
    app = OfflineApp(svc.ctx, lambda *_: svc, UiLogBuffer() if logs else None)
    app.services = svc
    return app, svc


def message(svc, session, text="hello", sender=None, status=MessageStatus.RECEIVED, kind=MessageType.TEXT, at=None):
    now = at or utc_now()
    m = Message(id=svc.ctx.ids.next_id(), uuid=new_uuid4(), session_id=session.id,
                sender_user_id=sender or session.peer_user_id, type=kind, content=text, status=status,
                sent_at=now, received_at=now, created_at=now, updated_at=now)
    svc.ctx.messages.add(m)
    return m


def test_badges_widths_and_redaction():
    assert [badge(n) for n in [0, 1, 99, 100]] == ["", "(1)", "(99)", "(99+)"]
    assert AppSection(sidebar_left_width=26).sidebar_left_width == 26
    with pytest.raises(Exception):
        AppSection(sidebar_left_width=61)
    text = redact("Bearer abc token=secret https://user:pass@example.com/path?key=123\x1b[31m")
    assert all(s not in text for s in ["abc", "secret", "user:pass", "key=123", "\x1b"])
    assert 'secret value' not in redact('"api_key": "secret value"')
    assert middle_ellipsis("很长的中文文件名example.png", 14).endswith(".png")


def test_bounded_logs():
    buffer = UiLogBuffer()
    for n in range(10000):
        buffer.sink(SimpleNamespace(record={"name": "termi_smart_chat.test", "time": utc_now(),
                     "level": SimpleNamespace(no=20, name="INFO"), "message": f"entry {n}"}))
    assert buffer.dropped == 8000
    assert len(buffer.read(0, 10000)) == 2000
    assert len(buffer.read(0)) == 100


def test_remark_and_unread_repository(tmp_path):
    _, svc = setup(tmp_path)
    user = svc.ctx.users.get(svc.bots.open_private("Test Bot").peer_user_id)
    user.type = UserType.CONTACT
    svc.ctx.users.save(user)
    svc.contacts.set_remark(user.id, "  同事  ")
    assert svc.ctx.users.get(user.id).display_name == "同事"
    for invalid in ["x\ny", "x\x00", "x" * 65]:
        with pytest.raises(DomainError):
            svc.contacts.set_remark(user.id, invalid)
    svc.contacts.set_remark(user.id, " ")
    assert svc.ctx.users.get(user.id).display_name == user.name
    session = svc.chat.get_or_create_direct(user)
    message(svc, session, sender=svc.me.id)
    message(svc, session, kind=MessageType.SYSTEM)
    incoming = message(svc, session)
    assert svc.chat.unread_count(session.id) == 1
    svc.chat.mark_read(session.id, incoming.id)
    assert svc.chat.unread_count(session.id) == 0


@pytest.mark.parametrize("size", [(80, 24), (120, 40), (160, 50)])
async def test_layout_logs_and_qr(tmp_path, size):
    app, svc = setup(tmp_path, logs=True)
    async with app.run_test(size=size) as pilot:
        await pilot.pause()
        main = app.main_screen
        session = svc.bots.open_private("Test Bot")
        message(svc, session, "中文 **Markdown**\n\n- list\n- item\n\n```python\nprint('hello')\n```")
        await main.open_session(session)
        await pilot.pause()
        assert main.query_one(Composer).region.right <= size[0]
        main.action_toggle_logs()
        await pilot.pause()
        capture(app, f"chat-{size[0]}")
        assert not main.has_class("-info-hidden")
        assert main.info_panel.region.right <= size[0]
        hints = str(main.query_one("#key-hints-main").content)
        assert "Ctrl+U" not in hints and "F6" not in hints
        assert "Ctrl+Q" in str(main.query_one("#key-hints-quit").content)
        assert str(main.query_one("#info-toggle").tooltip) == "收起信息"
        assert_send_not_covered(main)
        main.action_toggle_info()
        await pilot.pause()
        assert main.has_class("-info-hidden")
        assert str(main.query_one("#info-toggle").tooltip) == "展开信息"
        assert_send_not_covered(main)
        main.action_toggle_info()
        await pilot.pause()
        assert not main.has_class("-info-hidden")
        assert_send_not_covered(main)
        main.action_toggle_info()
        await pilot.pause()
        assert main.has_class("-info-hidden")
        invite = svc.contacts.export_invite("emqx-public")
        app.push_screen(InviteDialog("Invite", invite, tmp_path))
        await pilot.pause()
        await pilot.pause()
        area = app.screen.query_one("#invite-text", TextArea)
        capture(app, f"invite-{size[0]}")
        assert area.text == invite and area.display and not area.has_class("-hidden")
        shown = area.scrollable_content_region.height
        assert 0 < area.wrapped_document.height <= shown
        assert not list(tmp_path.glob("invite-*.png"))
        await pilot.click("#copy")
        await pilot.pause()
        assert app.clipboard == invite
        await pilot.click("#gen-qr")
        await pilot.pause()
        saved = list(tmp_path.glob("invite-*.png"))
        assert saved and str(saved[-1]) in str(app.screen.query_one("#invite-status").content)
        assert read_qr_image(saved[-1]) == invite
        assert area.text == invite
        assert app.screen.query_one(".dialog-buttons").size.height == 1
        await pilot.press("escape")
        output = tmp_path / f"layout-{size[0]}.svg"
        app.save_screenshot(output.name, path=tmp_path)


async def test_read_cursor_and_stream_follow(tmp_path):
    app, svc = setup(tmp_path)
    async with app.run_test(size=(160, 40)) as pilot:
        await pilot.pause()
        main = app.main_screen
        session = svc.bots.open_private("Test Bot")
        for n in range(40):
            message(svc, session, f"line {n}\n\nparagraph")
        await main.open_session(session)
        await pilot.pause(0.4)
        assert svc.chat.unread_count(session.id) == 0
        scroll = main.chat_view.query_one("#message-list")
        scroll.scroll_to(y=10, animate=False)
        await pilot.pause()
        m = message(svc, session, "stream", status=MessageStatus.STREAMING)
        await main.handle_event(MessageChanged(message=m, is_new=True))
        await pilot.pause(0.4)
        assert svc.chat.unread_count(session.id) == 1
        assert not main.chat_view.at_bottom
        m = m.model_copy(update={"content": "stream\n" * 50})
        await main.handle_event(MessageChanged(message=m, is_new=False))
        await pilot.pause()
        assert not main.chat_view.at_bottom
        scroll.scroll_end(animate=False)
        await pilot.pause(0.4)
        assert svc.chat.unread_count(session.id) == 0
        app.push_screen(InviteDialog("Invite", "short", tmp_path))
        await pilot.pause()
        m = message(svc, session)
        await main.handle_event(MessageChanged(message=m, is_new=True))
        await pilot.pause(0.4)
        assert svc.chat.unread_count(session.id) == 1
        await pilot.press("escape")
        await pilot.pause(0.4)
        scroll.scroll_end(animate=False)
        await pilot.pause(0.4)
        assert svc.chat.unread_count(session.id) == 0


def test_qr_roundtrip(tmp_path):
    payload = "tsc://invite/" + "abcdef12345" * 40
    path = save_qr_png(payload, tmp_path / "invite.png")
    assert read_qr_image(path) == payload
    assert render_qr_text(payload).splitlines()[0].strip() == ""


async def test_social_grouping_width_and_resize(tmp_path):
    app, svc = setup(tmp_path)
    async with app.run_test(size=(160, 50)) as pilot:
        await pilot.pause()
        bot = svc.ctx.users.get(svc.bots.open_private("Test Bot").peer_user_id)
        bot.type = UserType.CONTACT
        svc.ctx.users.save(bot)
        session = svc.chat.get_or_create_direct(bot)
        first = message(svc, session, "你好")
        message(svc, session, "第二条")
        message(svc, session, "收到", sender=svc.me.id)
        message(svc, session, "长消息：" + "中文和英文 mixed content " * 20)
        message(svc, session, "一分钟后", at=utc_now() + timedelta(seconds=61))
        main = app.main_screen
        await main.open_session(session)
        await pilot.pause()
        views = list(main.chat_view.query(MessageView))
        assert views[1].has_class("-continuation")
        assert not views[2].has_class("-continuation")
        assert not views[4].has_class("-continuation")
        assert views[0].query_one(".message-bubble").size.width < 50
        assert views[0].size.height == 2
        assert views[1].size.height == 1
        sender = views[3].query_one(".message-sender")
        clock = views[3].query_one(".message-time")
        bubble = views[3].query_one(".message-bubble")
        assert sender.region.right <= clock.region.x <= sender.region.right + 2
        assert clock.region.right + 8 < bubble.region.right
        capture(app, "social-160")
        app.left_width, app.right_width = 60, 80
        app.refresh_css(animate=False)
        main._apply_narrow(160)
        await pilot.pause()
        assert not main.has_class("-info-hidden")
        assert main.info_panel.region.right <= 160
        assert_send_not_covered(main)
        main.action_toggle_info()
        await pilot.pause()
        main.action_toggle_info()
        await pilot.pause()
        assert not main.has_class("-info-hidden")
        assert_send_not_covered(main)
        await pilot.resize_terminal(80, 24)
        await pilot.pause()
        assert main.has_class("-compact")


async def test_log_controls_and_language_rebuild(tmp_path):
    app, svc = setup(tmp_path, logs=True)
    async with app.run_test(size=(120, 40)) as pilot:
        await pilot.pause()
        panel = app.main_screen.query_one(LogPanel)
        for level in [10, 20, 40]:
            app.log_buffer.sink(SimpleNamespace(record={"name": "termi_smart_chat.test", "time": utc_now(),
                "level": SimpleNamespace(no=level, name={10:"DEBUG",20:"INFO",40:"ERROR"}[level]),
                "message": "literal [bold] token=secret"}))
        await pilot.pause(0.3)
        log = panel.query_one(RichLog)
        rendered = "\n".join(line.text for line in log.lines)
        assert "DEBUG" not in rendered and "ERROR" in rendered
        assert "[bold]" in rendered and "secret" not in rendered
        capture(app, "logs-120")
        await pilot.click("#log-detail")
        await pilot.pause()
        await pilot.press("home", "enter")
        await pilot.pause()
        assert isinstance(app.screen, LogDetailDialog)
        await pilot.press("escape")
        await pilot.pause()
        await pilot.click("#log-clear")
        await pilot.pause()
        assert not log.lines
        await pilot.click("#lang-toggle")
        await pilot.pause(0.6)
        assert app.main_screen.query_one(LogPanel).buffer is app.log_buffer
        await pilot.press("f7")
        await pilot.pause()
        assert app.main_screen.query_one(LogPanel).has_class("-hidden")


async def test_sidebar_unread_beside_name_and_section_heights(tmp_path):
    app, svc = setup(tmp_path)
    async with app.run_test(size=(160, 50)) as pilot:
        await pilot.pause()
        bot = svc.ctx.users.get(svc.bots.open_private("Test Bot").peer_user_id)
        bot.type = UserType.CONTACT
        svc.ctx.users.save(bot)
        session = svc.chat.get_or_create_direct(bot)
        message(svc, session, "你好")
        message(svc, session, "第二条")
        main = app.main_screen
        await main.refresh_lists()
        await pilot.pause()
        assert str(main.query_one("#contacts-title", Label).content) == "联系人 [1]"
        assert str(main.query_one("#groups-title", Label).content) == "群聊 [0]"
        assert "(2)" not in str(main.query_one("#contacts-title", Label).content)
        entry = next(item for item in main.query(SessionEntry) if item.data.kind == "contact")
        assert str(entry.query_one(".entry-name", Label).content) == "Test Bot"
        assert str(entry.query_one(".unread-badge", Label).content) == "(2)"
        row = [child for child in entry.query_one(".entry-row").children]
        kinds = ["name" if child.has_class("entry-name") else "badge" if child.has_class("unread-badge") else ""
                 for child in row]
        assert kinds.index("badge") == kinds.index("name") + 1
        assert entry.query_one(".unread-badge").region.right <= main.query_one("#contact-list").region.right
        sidebar = main.query_one("#session-list")
        search = main.query_one("#session-search")
        sections = [main.query_one(f"#{name}-section") for name in ("contacts", "groups", "bots")]
        heights = [section.size.height for section in sections]
        budget = sidebar.content_size.height - search.size.height
        assert max(heights) - min(heights) <= 2
        assert abs(sum(heights) - budget) <= 3

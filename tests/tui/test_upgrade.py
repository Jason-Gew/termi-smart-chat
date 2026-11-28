"""离线界面：布局、日志、二维码、会话分组和未读标记。"""
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest
from loguru import logger
from rich.cells import cell_len
from textual.widgets import Button, Input, Label, OptionList, RichLog, Select, TextArea

from termi_smart_chat import i18n
from termi_smart_chat.config.app_config import AppSection
from termi_smart_chat.main import build_context
from termi_smart_chat.model.events import MessageChanged
from termi_smart_chat.model.exception import DomainError
from termi_smart_chat.model.message import Message, MessageStatus, MessageType
from termi_smart_chat.model.user_meta import UserType
from termi_smart_chat.tui.app import TermiChatApp
from termi_smart_chat.tui.screens.main import MainScreen
from termi_smart_chat.tui.screens.dialogs import InviteDialog
from termi_smart_chat.tui.theme_loader import REMOVED_THEMES, register_themes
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
        async def wait_for(predicate):
            for _ in range(30):
                await pilot.pause(0.1)
                if predicate():
                    return
            assert predicate()

        await pilot.pause()
        main = app.main_screen
        session = svc.bots.open_private("Test Bot")
        for n in range(55):
            message(svc, session, f"line {n}\n\nparagraph")
        await main.open_session(session)
        await wait_for(lambda: svc.chat.unread_count(session.id) == 0)
        assert svc.chat.unread_count(session.id) == 0
        scroll = main.chat_view.query_one("#message-list")
        views = list(scroll.query(MessageView))
        assert views[1].region.y - views[0].region.bottom == 2
        scroll.scroll_to(y=10, animate=False)
        await pilot.pause()
        m = message(svc, session, "stream", status=MessageStatus.STREAMING)
        await main.handle_event(MessageChanged(message=m, is_new=True))
        await wait_for(lambda: (view := scroll.query(MessageView).last()).message.id == m.id and view.region.height > 0)
        assert svc.chat.unread_count(session.id) == 1
        assert not main.chat_view.at_bottom
        views = list(scroll.query(MessageView))
        assert views[-1].region.y - views[-2].region.bottom == 2
        initial_height = views[-1].region.height
        m = m.model_copy(update={"content": "stream\n" * 50})
        await main.handle_event(MessageChanged(message=m, is_new=False))
        await wait_for(lambda: scroll.query(MessageView).last().region.height > initial_height)
        assert not main.chat_view.at_bottom
        views = list(scroll.query(MessageView))
        assert views[-1].region.y - views[-2].region.bottom == 2
        scroll.scroll_end(animate=False)
        await pilot.pause(0.4)
        assert svc.chat.unread_count(session.id) == 0
        anchor = views[0].message.id
        scroll.scroll_to(y=0, animate=False)
        await wait_for(lambda: main.chat_view.read_ready and scroll.query(MessageView).first().message.id < anchor)
        views = list(scroll.query(MessageView))
        assert views[0].message.id < anchor
        assert scroll.scroll_y > 0
        anchored = next(view for view in views if view.message.id == anchor)
        assert anchored.region.y == scroll.scrollable_content_region.y
        assert views[1].region.y - views[0].region.bottom == 2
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
        assert all(after.region.y - before.region.bottom == 1 for before, after in zip(views, views[1:]))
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


async def test_group_messages_have_one_blank_row(tmp_path):
    app, svc = setup(tmp_path)
    async with app.run_test(size=(120, 40)) as pilot:
        await pilot.pause()
        group = await svc.groups.create(svc.ctx.config.enabled_brokers()[0].name, "Group", None)
        message(svc, group, "First", sender=svc.me.id)
        message(svc, group, "Second", sender=svc.me.id)
        await app.main_screen.open_session(group)
        await pilot.pause()
        views = list(app.main_screen.chat_view.query(MessageView))
        assert len(views) == 3
        assert views[-1].has_class("-continuation")
        assert all(after.region.y - before.region.bottom == 1 for before, after in zip(views, views[1:]))


async def test_theme_select_preserves_chat_and_restores_after_login(tmp_path, monkeypatch):
    _, svc = setup(tmp_path)
    svc.ctx.config.app.theme = "nord"
    svc.me.theme = "catppuccin-latte"
    svc.ctx.users.save(svc.me)
    theme_dir = svc.ctx.paths.user_theme_dir
    theme_dir.mkdir()
    (theme_dir / "custom.yaml").write_text('name: zz-custom-theme\nprimary: "#345678"\n', encoding="utf-8")
    (theme_dir / "nord.yaml").write_text('name: nord\nprimary: "#345678"\n', encoding="utf-8")

    async def offline_start():
        pass

    def services_for(user, _sink):
        svc.me = user
        return svc

    async def login(app, pilot):
        app.screen.query_one("#login-password", Input).value = "secret-alice"
        await pilot.click("#login-submit")
        await app.workers.wait_for_complete()
        await pilot.pause()
        return app.main_screen.query_one("#theme-select", Select)

    monkeypatch.setattr(svc, "start", offline_start)
    app = TermiChatApp(svc.ctx, services_for)
    async with app.run_test(size=(80, 24)) as pilot:
        assert app.theme == "terminal-dark"
        assert REMOVED_THEMES.isdisjoint(app.available_themes)
        select = await login(app, pilot)
        main = app.main_screen
        session = svc.bots.open_private("Test Bot")
        for n in range(20):
            message(svc, session, f"Message {n}")
        await main.open_session(session)
        composer = main.query_one(Composer)
        composer.insert("Unsent draft")
        scroll = main.query_one("#message-list")
        scroll.scroll_to(y=8, animate=False)
        await pilot.pause()
        original_y = scroll.scroll_y
        assert original_y > 0
        user = main.query_one("#user-menu")
        assert select.region.height == 1 and select.region.right <= user.region.x < user.region.right <= 80
        assert select.value == app.theme == "terminal-dark"

        await pilot.click("#theme-select")
        await pilot.pause()
        assert select.expanded
        options = select.query_one(OptionList)
        names = {str(options.get_option_at_index(i).prompt) for i in range(options.option_count)}
        assert names == app.available_themes.keys()
        await pilot.press("down", "enter")
        await pilot.pause()
        assert app.theme == select.value == "terminal-light"
        assert svc.ctx.users.get_local().theme == "terminal-light"

        select.focus()
        await pilot.press("enter", "end", "enter")
        await pilot.pause()
        assert app.theme == select.value == "zz-custom-theme"
        assert composer.text == "Unsent draft"
        assert main.current.id == session.id
        assert scroll.scroll_y == original_y
        main.header.set_requests(123)
        user.label = "A long local account name"
        await pilot.resize_terminal(64, 24)
        await pilot.pause()
        assert select.region.right <= user.region.x < user.region.right <= 64

    restarted = TermiChatApp(build_context(svc.ctx.paths.root), services_for)
    async with restarted.run_test(size=(80, 24)) as pilot:
        select = await login(restarted, pilot)
        assert restarted.theme == select.value == "zz-custom-theme"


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

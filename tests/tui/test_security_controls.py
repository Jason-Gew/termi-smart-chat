import pytest
from textual import events
from textual.geometry import Offset
from textual.widgets import Input, Label, TextArea

from termi_smart_chat.i18n import t
from termi_smart_chat.model.exception import AuthError, DomainError
from termi_smart_chat.model.sessions import SessionType
from termi_smart_chat.tui.screens.dialogs import PskDialog, RevealedPskDialog
from termi_smart_chat.tui.widgets.session_list import SessionEntry
from termi_smart_chat.util.id_generator import new_uuid4
from tests.tui.test_upgrade import setup


def group_session(svc):
    ai = svc.bots.open_private("Test Bot")
    group = ai.model_copy(update={"id": svc.ctx.ids.next_id(), "uuid": new_uuid4(),
        "type": SessionType.GROUP, "name": "Original group", "peer_user_id": None})
    svc.ctx.sessions.save(group)
    return group


@pytest.mark.parametrize("kind", ["direct", "group"])
async def test_saved_key_requires_password_each_time(tmp_path, kind):
    app, svc = setup(tmp_path)
    ai = svc.bots.open_private("Test Bot")
    session = group_session(svc) if kind == "group" else svc.chat.get_or_create_direct(svc.ctx.users.get(ai.peer_user_id))
    secret = bytes(range(32))
    svc.ctx.keystore.set_psk(session.uuid, secret)
    svc.ctx.keystore.set_psk_confirmed(session.uuid, True)
    session.psk_enabled = True
    svc.ctx.sessions.save(session)
    async with app.run_test(size=(120, 38)) as pilot:
        await pilot.pause()
        main = app.main_screen
        await main.open_session(session)
        main._psk()
        await pilot.pause()
        assert app.screen.query_one("#psk-input", Input).value == ""
        await pilot.click("#view-psk")
        await pilot.pause()
        field = app.screen.query_one("#field-password", Input)
        assert field.password
        field.value = "incorrect"
        await pilot.click("#ok")
        await pilot.pause(0.4)
        assert isinstance(app.screen, PskDialog)
        assert not app.screen.query("#revealed-psk")
        await pilot.click("#view-psk")
        await pilot.pause()
        app.screen.query_one("#field-password", Input).value = "secret-alice"
        await pilot.click("#ok")
        await pilot.pause(0.4)
        assert isinstance(app.screen, RevealedPskDialog)
        dialog = app.screen
        assert dialog.query_one(TextArea).text == secret.hex()
        assert dialog.query_one(TextArea).read_only
        await pilot.click("#copy-psk")
        assert app.clipboard == secret.hex()
        await pilot.click("#close-psk")
        await pilot.pause()
        assert dialog._value == ""
        assert isinstance(app.screen, PskDialog)
        await pilot.click("#view-psk")
        await pilot.pause()
        assert app.screen.query_one("#field-password", Input).value == ""
        await pilot.press("escape")
        await pilot.pause()
        await pilot.press("escape")
        assert svc.ctx.keystore.get_psk(session.uuid) == secret
        assert svc.ctx.keystore.psk_confirmed(session.uuid)


async def test_group_remark_is_local_searchable_and_clearable(tmp_path):
    app, svc = setup(tmp_path)
    group = group_session(svc)
    async with app.run_test(size=(140, 40)) as pilot:
        await pilot.pause()
        main = app.main_screen
        await main.open_session(group)
        main._remark_current()
        await pilot.pause()
        app.screen.query_one("#field-remark", Input).value = "Local alias"
        await pilot.click("#ok")
        await pilot.pause()
        stored = svc.ctx.sessions.get(group.id)
        assert stored.name == "Original group" and stored.remark == "Local alias"
        assert str(main.query_one("#chat-title", Label).render()) == "Local alias"
        assert t("upgrade.original", name=group.name) in [str(label.render()) for label in main.info_panel.query(Label)]
        assert any(entry.data.name == "Local alias" for entry in main.session_list.query(SessionEntry))
        field = main.query_one("#session-search", Input)
        for query in ("Original", "alias"):
            field.value = query
            await pilot.pause()
            assert any(entry.data.ref == str(group.id) for entry in main.session_list.query(SessionEntry))
        with pytest.raises(DomainError):
            svc.groups.set_remark(group.id, "x" * 65)
        svc.groups.set_remark(group.id, " ")
        await main._refresh_current()
        assert str(main.query_one("#chat-title", Label).render()) == "Original group"


async def test_detached_sidebar_content_cannot_start_text_selection(tmp_path, monkeypatch):
    app, svc = setup(tmp_path)
    group = group_session(svc)
    async with app.run_test(size=(140, 40)) as pilot:
        await pilot.pause()
        main = app.main_screen
        await main.refresh_lists()
        entry = next(e for e in main.session_list.query(SessionEntry) if e.data.ref == str(group.id))
        for widget in entry.query("Label, Static"):
            assert not widget.allow_select
        await pilot.click(entry, times=2)
        await pilot.pause()
        assert main.current.id == group.id
        # Real driver path, unlike Pilot.click which bypasses App.on_event:
        # a stale compositor may still return a child of a removed row.
        stale = main.query_one(".entry-spacer")
        await stale.remove()
        assert stale.parent is None
        monkeypatch.setattr(main, "get_widget_and_offset_at", lambda *_: (stale, Offset(0, 0)))
        await app.on_event(events.MouseDown(None, 15, 10, 0, 0, 1, False, False, False))
        await pilot.pause()


def test_password_verification_does_not_replace_live_keystore(tmp_path):
    from termi_smart_chat.service.encryption import FileKeyStore
    store = FileKeyStore(tmp_path)
    store.create("user", "old-password")
    store.set_psk("session", b"x" * 32)
    store.set_psk_confirmed("session", True)
    data = store._data
    with pytest.raises(AuthError):
        store.reveal_psk("session", "wrong-password")
    assert store.reveal_psk("session", "old-password") == b"x" * 32
    assert store._data is data and store.psk_confirmed("session")
    store.change_password("old-password", "new-password")
    with pytest.raises(AuthError):
        store.reveal_psk("session", "old-password")
    assert store.reveal_psk("session", "new-password") == b"x" * 32

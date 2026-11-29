import asyncio
from dataclasses import dataclass
from datetime import datetime, timezone

from textual import events, on
from textual.app import ComposeResult
from textual.containers import Horizontal, Vertical
from textual.message import Message
from textual.widgets import Button, Input, Label, ListItem, ListView, Static

from termi_smart_chat.i18n import t
from termi_smart_chat.model import constant
from termi_smart_chat.model.sessions import NotifyMode
from termi_smart_chat.model.user_meta import PresenceState

PRESENCE_GLYPH = {
    PresenceState.ONLINE: constant.PRESENCE_ONLINE_GLYPH,
    PresenceState.INACTIVE: constant.PRESENCE_INACTIVE_GLYPH,
    PresenceState.OFFLINE: constant.PRESENCE_OFFLINE_GLYPH,
}
_MIN_DT = datetime.min.replace(tzinfo=timezone.utc)


def badge(count: int) -> str:
    return f"({min(count, 99)}{'+' if count > 99 else ''})" if count else ""


class SidebarLabel(Label):
    ALLOW_SELECT = False


class SidebarSpacer(Static):
    ALLOW_SELECT = False


class PresenceDot(Static):
    ALLOW_SELECT = False

    def __init__(self, state: PresenceState | None = None, **kwargs) -> None:
        super().__init__("", **kwargs)
        self.add_class("presence-dot")
        self.set_state(state)

    def set_state(self, state: PresenceState | None) -> None:
        self.update(PRESENCE_GLYPH.get(state, " ") if state else " ")
        for item in PresenceState:
            self.set_class(item is state, f"-{item}")


@dataclass
class EntryData:
    kind: str                    # contact / group / bot
    ref: str                     # user_id / session_id / bot name
    name: str
    presence: PresenceState | None = None
    unread: int = 0
    extra: str = ""
    original_name: str = ""
    pinned: bool = False
    has_mention: bool = False
    notify_mode: NotifyMode = NotifyMode.ALL
    last_activity: datetime | None = None
    session_id: int | None = None

    @property
    def key(self) -> str:
        return f"{self.kind}:{self.ref}"


class SessionEntry(ListItem):
    ALLOW_SELECT = False

    def __init__(self, data: EntryData, selected: bool, *, show_type_prefix: bool = False) -> None:
        super().__init__(classes="session-entry")
        self.data = data
        self.show_type_prefix = show_type_prefix
        self.set_class(selected, "-selected")
        self.set_class(data.unread > 0, "-unread")
        self.set_class(data.pinned, "-pinned")
        self.set_class(data.has_mention, "-mention")

    def compose(self) -> ComposeResult:
        with Horizontal(classes="entry-row"):
            if self.data.pinned:
                yield SidebarLabel(constant.SYMBOL_PIN, classes="pin-badge")
            if self.data.kind == "contact":
                yield PresenceDot(self.data.presence)
            elif self.show_type_prefix:
                tag = constant.TAG_GROUP if self.data.kind == "group" else constant.TAG_AI
                yield SidebarLabel(tag, classes="entry-type-tag")
            yield SidebarLabel(self.data.name, classes="entry-name", markup=False)
            if self.data.has_mention:
                yield SidebarLabel(t("list.mention_tag"), classes="mention-badge")
            if self.data.unread:
                yield SidebarLabel(badge(self.data.unread), classes="unread-badge")
            yield SidebarSpacer("", classes="entry-spacer")
            if self.data.notify_mode == NotifyMode.MUTE:
                yield SidebarLabel(t("list.mute_tag"), classes="mute-badge")
            elif self.data.notify_mode == NotifyMode.MENTIONS:
                yield SidebarLabel(t("list.mentions_only_tag"), classes="mute-badge")
            if self.data.extra:
                yield SidebarLabel(self.data.extra, classes="entry-extra")

    def on_mouse_down(self, event: events.MouseDown) -> None:
        if event.button == 3:
            event.stop()
            self.post_message(SessionList.ContextRequested(self.data))


class SessionList(Vertical):

    class Selected(Message):
        def __init__(self, data: EntryData) -> None:
            super().__init__()
            self.data = data

    class ContextRequested(Message):
        def __init__(self, data: EntryData) -> None:
            super().__init__()
            self.data = data

    def __init__(self, **kwargs) -> None:
        super().__init__(**kwargs)
        self._data: dict[str, list[EntryData]] = {"contact": [], "group": [], "bot": []}
        self._recent: list[EntryData] = []
        self._selected: str | None = None
        self.active_tab: str = "messages"
        self._render_lock = asyncio.Lock()

    def compose(self) -> ComposeResult:
        with Horizontal(id="sidebar-tabs"):
            yield Button(t("list.tab_messages"), id="tab-messages", variant="primary")
            yield Button(t("list.tab_contacts"), id="tab-contacts")
        yield Input(placeholder=t("upgrade.search"), id="session-search", classes="list-search")
        with Vertical(id="recent-section", classes="list-section"):
            yield ListView(id="recent-list", classes="entry-list")
        with Vertical(id="contacts-view", classes="-hidden"):
            with Vertical(id="contacts-section", classes="list-section"):
                yield Label(t("list.contacts", count=0), id="contacts-title", classes="section-title")
                yield ListView(id="contact-list", classes="entry-list")
            with Vertical(id="groups-section", classes="list-section"):
                yield Label(t("list.groups", count=0), id="groups-title", classes="section-title")
                yield ListView(id="group-list", classes="entry-list")
            with Vertical(id="bots-section", classes="list-section"):
                yield Label(t("list.bots", count=0), id="bots-title", classes="section-title")
                yield ListView(id="bot-list", classes="entry-list")

    def switch_tab(self, tab: str) -> None:
        self.active_tab = "contacts" if tab == "contacts" else "messages"
        in_messages = self.active_tab == "messages"
        self.query_one("#recent-section").set_class(not in_messages, "-hidden")
        self.query_one("#contacts-view").set_class(in_messages, "-hidden")
        self.query_one("#tab-messages", Button).variant = "primary" if in_messages else "default"
        self.query_one("#tab-contacts", Button).variant = "default" if in_messages else "primary"

    @on(Button.Pressed, "#tab-messages")
    def handle_tab_messages(self, event: Button.Pressed) -> None:
        event.stop()
        self.switch_tab("messages")

    @on(Button.Pressed, "#tab-contacts")
    def handle_tab_contacts(self, event: Button.Pressed) -> None:
        event.stop()
        self.switch_tab("contacts")

    async def set_data(self, contacts: list[EntryData], groups: list[EntryData], bots: list[EntryData],
                       recent: list[EntryData] | None = None) -> None:
        async with self._render_lock:
            if not self.is_attached or not self.query("#recent-list"):
                return
            self._data = {"contact": contacts, "group": groups, "bot": bots}
            if recent is None:
                merged = [*contacts, *groups, *bots]
                merged.sort(key=lambda d: (0 if d.pinned else 1, -(d.last_activity or _MIN_DT).timestamp(), d.name.casefold()))
                self._recent = merged
            else:
                self._recent = recent
            if self.query("#contacts-title"):
                self.query_one("#contacts-title", Label).update(t("list.contacts", count=len(contacts)))
                self.query_one("#groups-title", Label).update(t("list.groups", count=len(groups)))
                self.query_one("#bots-title", Label).update(t("list.bots", count=len(bots)))
            await self._render_all()

    async def _render_all(self) -> None:
        await self._render_list("#recent-list", self._recent, show_type_prefix=True)
        await self._render_list("#contact-list", self._data["contact"], show_type_prefix=False)
        await self._render_list("#group-list", self._data["group"], show_type_prefix=False)
        await self._render_list("#bot-list", self._data["bot"], show_type_prefix=False)

    async def _render_list(self, list_id: str, source: list[EntryData], *, show_type_prefix: bool) -> None:
        if not self.is_attached or not self.query(list_id) or not self.query("#session-search"):
            return
        view = self.query_one(list_id, ListView)
        needle = self.query_one("#session-search", Input).value.strip().casefold()
        items = [d for d in source if needle in (d.name + " " + d.original_name).casefold()]
        existing = list(view.query(SessionEntry))
        if [entry.data for entry in existing] == items:
            for entry in existing:
                entry.set_class(entry.data.key == self._selected, "-selected")
            return
        index = view.index
        await view.clear()
        await view.extend(SessionEntry(d, d.key == self._selected, show_type_prefix=show_type_prefix) for d in items)
        if isinstance(index, int) and items:
            view.index = min(index, len(items) - 1)

    def mark_selected(self, key: str | None) -> None:
        self._selected = key
        for entry in self.query(SessionEntry):
            entry.set_class(entry.data.key == key, "-selected")

    def focus_search(self) -> None:
        self.query_one("#session-search", Input).focus()

    @on(Input.Changed, ".list-search")
    async def _on_search(self, event: Input.Changed) -> None:
        async with self._render_lock:
            await self._render_all()

    @on(ListView.Selected)
    def _on_selected(self, event: ListView.Selected) -> None:
        if isinstance(event.item, SessionEntry):
            self.post_message(self.Selected(event.item.data))

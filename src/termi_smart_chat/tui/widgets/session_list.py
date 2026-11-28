from dataclasses import dataclass

from textual import on
from textual.app import ComposeResult
from textual.containers import Horizontal, Vertical
from textual.message import Message
from textual.widgets import Input, Label, ListItem, ListView, Static

from termi_smart_chat.i18n import t
from termi_smart_chat.model.user_meta import PresenceState

PRESENCE_GLYPH = {PresenceState.ONLINE: "●", PresenceState.INACTIVE: "◐", PresenceState.OFFLINE: "○"}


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

    @property
    def key(self) -> str:
        return f"{self.kind}:{self.ref}"


class SessionEntry(ListItem):
    ALLOW_SELECT = False

    def __init__(self, data: EntryData, selected: bool) -> None:
        super().__init__(classes="session-entry")
        self.data = data
        self.set_class(selected, "-selected")
        self.set_class(data.unread > 0, "-unread")

    def compose(self) -> ComposeResult:
        with Horizontal(classes="entry-row"):
            if self.data.kind == "contact":
                yield PresenceDot(self.data.presence)
            yield SidebarLabel(self.data.name, classes="entry-name", markup=False)
            if self.data.unread:
                yield SidebarLabel(badge(self.data.unread), classes="unread-badge")
            yield SidebarSpacer("", classes="entry-spacer")
            if self.data.extra:
                yield SidebarLabel(self.data.extra, classes="entry-extra")


class SessionList(Vertical):

    class Selected(Message):
        def __init__(self, data: EntryData) -> None:
            super().__init__()
            self.data = data

    def __init__(self, **kwargs) -> None:
        super().__init__(**kwargs)
        self._data: dict[str, list[EntryData]] = {"contact": [], "group": [], "bot": []}
        self._selected: str | None = None

    def compose(self) -> ComposeResult:
        yield Input(placeholder=t("upgrade.search"), id="session-search", classes="list-search")
        with Vertical(id="contacts-section", classes="list-section"):
            yield Label(t("list.contacts", count=0), id="contacts-title", classes="section-title")
            yield ListView(id="contact-list", classes="entry-list")
        with Vertical(id="groups-section", classes="list-section"):
            yield Label(t("list.groups", count=0), id="groups-title", classes="section-title")
            yield ListView(id="group-list", classes="entry-list")
        with Vertical(id="bots-section", classes="list-section"):
            yield Label(t("list.bots", count=0), id="bots-title", classes="section-title")
            yield ListView(id="bot-list", classes="entry-list")

    async def set_data(self, contacts: list[EntryData], groups: list[EntryData], bots: list[EntryData]) -> None:
        self._data = {"contact": contacts, "group": groups, "bot": bots}
        self.query_one("#contacts-title", Label).update(t("list.contacts", count=len(contacts)))
        self.query_one("#groups-title", Label).update(t("list.groups", count=len(groups)))
        self.query_one("#bots-title", Label).update(t("list.bots", count=len(bots)))
        await self._render_section("contact")
        await self._render_section("group")
        await self._render_section("bot")

    async def _render_section(self, kind: str) -> None:
        list_id = {"contact": "#contact-list", "group": "#group-list", "bot": "#bot-list"}[kind]
        view = self.query_one(list_id, ListView)
        needle = self.query_one("#session-search", Input).value.strip().casefold()
        items = [d for d in self._data[kind] if needle in (d.name + " " + d.original_name).casefold()]
        existing = list(view.query(SessionEntry))
        if [entry.data for entry in existing] == items:
            for entry in existing:
                entry.set_class(entry.data.key == self._selected, "-selected")
            return
        index = view.index
        await view.clear()
        await view.extend(SessionEntry(d, d.key == self._selected) for d in items)
        if index is not None and items:
            view.index = min(index, len(items) - 1)

    def mark_selected(self, key: str | None) -> None:
        self._selected = key
        for entry in self.query(SessionEntry):
            entry.set_class(entry.data.key == key, "-selected")

    def focus_search(self) -> None:
        self.query_one("#session-search", Input).focus()

    @on(Input.Changed, ".list-search")
    async def _on_search(self, event: Input.Changed) -> None:
        for kind in self._data:
            await self._render_section(kind)

    @on(ListView.Selected)
    def _on_selected(self, event: ListView.Selected) -> None:
        if isinstance(event.item, SessionEntry):
            self.post_message(self.Selected(event.item.data))

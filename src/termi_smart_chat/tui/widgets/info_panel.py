import asyncio

from textual.app import ComposeResult
from textual.containers import Horizontal, VerticalScroll
from textual.widget import Widget
from textual.widgets import Button, Label, Collapsible

from termi_smart_chat.ai.base import ContextStats
from termi_smart_chat.i18n import t
from termi_smart_chat.model.file_transfer import FileTransfer, TransferStatus
from termi_smart_chat.model.sessions import NotifyMode
from termi_smart_chat.model.user_meta import Presence
from termi_smart_chat.tui.format import format_local, format_size, relative_ago
from termi_smart_chat.tui.widgets.session_list import PresenceDot
from termi_smart_chat.tui.widgets.file_name import FileName
from termi_smart_chat.ui.viewmodels import MemberRow


def _title(text: str) -> Label:
    return Label(text, classes="info-title", markup=False)


def _line(text: str, *classes: str) -> Label:
    return Label(text, classes=" ".join(("info-line", *classes)), markup=False)


def _button(label: str, button_id: str, *classes: str) -> Button:
    return Button(label, id=button_id, classes=" ".join(("info-button", *classes)))


def _files(files: list[FileTransfer]) -> list[Widget]:
    widgets: list[Widget] = [_title(t("info.shared_files", count=len(files)))]
    for f in files[:20]:
        row = Horizontal(
            FileName(f.file_name, classes="file-row-name"),
            Label(format_size(f.size_bytes), classes="file-row-size"),
            classes="file-row",
        )
        widgets.append(row)
        if f.status == TransferStatus.DONE:
            widgets.append(_button(t("chat.open"), f"open-{f.message_id}", "-small"))
    return widgets


def _psk(version: int, psk_code: str | None, confirmed: bool) -> list[Widget]:
    widgets: list[Widget] = [_line(t("info.key_psk", version=version,
                                     psk=t("info.psk_on") if psk_code else t("info.psk_off")))]
    if not psk_code:
        widgets.append(_line(t("info.key_unset"), "-unverified"))
        return widgets
    widgets.append(_line(t("info.psk_check", code=psk_code), "fingerprint"))
    widgets.append(_line(t("info.key_ok") if confirmed else t("info.key_wait"),
                         "-verified" if confirmed else "-unverified"))
    return widgets


def _topics(topics: list[tuple[str, str]]) -> list[Widget]:
    if not topics:
        return []
    widgets: list[Widget] = [_title(t("info.topics"))]
    for label, topic in topics:
        widgets += [_line(label, "-muted"), _line(topic, "topic")]
    return widgets


def _session_pref_buttons(pinned: bool, notify_mode: NotifyMode) -> list[Widget]:
    pin_label = t("list.unpin_session") if pinned else t("list.pin_session")
    mode_key = {
        NotifyMode.ALL: "list.notify_all",
        NotifyMode.MENTIONS: "list.notify_mentions",
        NotifyMode.MUTE: "list.notify_mute",
    }.get(notify_mode, "list.notify_all")
    return [
        _button(pin_label, "btn-toggle-pin"),
        _button(f"{t('list.notify_settings')}：{t(mode_key)}", "btn-notify-mode"),
    ]


class InfoPanel(VerticalScroll):

    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self._render_lock = asyncio.Lock()

    def compose(self) -> ComposeResult:
        yield _title(t("menu.info"))

    async def _show(self, widgets: list[Widget]) -> None:
        async with self._render_lock:
            if not self.is_attached:
                return
            await self.remove_children()
            await self.mount_all(widgets)

    async def show_empty(self) -> None:
        await self._show([_title(t("menu.info"))])

    async def show_direct(self, name: str, broker: str | None, presence: Presence, fingerprint: str | None,
                          psk_code: str | None, confirmed: bool, topics: list[tuple[str, str]],
                          files: list[FileTransfer], original_name: str = "", *,
                          active: bool = True, pinned: bool = False,
                          notify_mode: NotifyMode = NotifyMode.ALL) -> None:
        if not active:
            widgets: list[Widget] = [
                _title(t("info.contact_info")),
                Label(name, classes="info-name", markup=False),
                _line(t("upgrade.original", name=original_name or name)),
                _line(t("chat.contact_deleted_readonly"), "-unverified"),
                _line(t("info.broker", name=broker or "-")),
                _button(t("info.readd_contact"), "btn-readd-contact"),
                _button(t("info.delete_direct_session"), "btn-delete-direct-session", "-danger"),
            ]
            if files:
                widgets.extend(_files(files))
            await self._show(widgets)
            return
        if presence.last_seen_at is not None:
            seen = t("info.last_seen", ago=relative_ago(presence.last_seen_at),
                     local=format_local(presence.last_seen_at))
        else:
            seen = t("info.never_seen")
        widgets: list[Widget] = [
            _title(t("info.contact_info")),
            Horizontal(PresenceDot(presence.state), Label(name, classes="info-name", markup=False),
                       Label(t(f"presence.{presence.state}"), classes="info-role"), classes="member-row"),
            _line(t("upgrade.original", name=original_name)),
            _button(t("upgrade.remark"), "btn-remark"),
            *_session_pref_buttons(pinned, notify_mode),
            _line(t("info.broker", name=broker or "-")),
            _line(seen, "-muted"),
            _title(t("info.encryption")),
            _line(t("info.algorithm")),
            *_psk(0, psk_code, confirmed),
            _button(t("info.psk_settings"), "btn-psk"),
        ]
        if psk_code:
            widgets.append(_button(t("chat.psk_verify_card"), "btn-psk-verify"))
        widgets.append(Collapsible(*_topics(topics), _line(t("info.fingerprint")),
                                   _line(fingerprint or "-", "fingerprint"),
                                   title=t("upgrade.technical"), collapsed=True))
        widgets.append(_button(t("info.delete_contact"), "btn-delete-contact", "-danger"))
        widgets.extend(_files(files))
        await self._show(widgets)

    async def show_group(self, name: str, description: str | None, owner: str, broker: str | None,
                         key_version: int, psk_code: str | None, confirmed: bool, topics: list[tuple[str, str]],
                         members: list[MemberRow], is_owner: bool, active: bool, my_fingerprint: str | None,
                         files: list[FileTransfer], can_add_bot: bool, original_name: str = "", *,
                         local_ai_group: bool = False, pinned: bool = False,
                         notify_mode: NotifyMode = NotifyMode.ALL) -> None:
        widgets: list[Widget] = [
            _title(t("info.group_info")),
            Label(name, classes="info-name", markup=False),
            _line(t("upgrade.original", name=original_name or name)),
            _button(t("upgrade.remark"), "btn-remark"),
            *_session_pref_buttons(pinned, notify_mode),
        ]
        if description:
            widgets.append(_line(description, "-muted"))
        widgets.append(_line(t("info.owner", name=owner)))
        if local_ai_group:
            widgets.append(_line(t("chat.local_ai_group_badge"), "-streaming"))
        else:
            widgets += [
                _line(t("info.broker", name=broker or "-")),
                *_psk(key_version, psk_code, confirmed),
                *_topics(topics),
            ]
        widgets.append(_title(t("info.members", count=len(members))))
        for m in members:
            parts: list[Widget] = [PresenceDot(m.presence), Label(m.name, classes="info-name", markup=False),
                                   Label(m.role, classes="info-role")]
            if is_owner and active and m.editable_bot:
                parts.append(_button(t("info.bot_permission"), f"botperm-{m.user_id}", "-small"))
            if is_owner and active and m.removable:
                parts.append(_button(t("info.remove_member"), f"remove-{m.user_id}", "-small", "-danger"))
            widgets.append(Horizontal(*parts, classes="member-row"))
            if m.detail:
                widgets.append(_line(m.detail, "-muted", "member-detail"))
        if active:
            if is_owner:
                if local_ai_group:
                    widgets += [_button(t("chat.upgrade_group_broker"), "btn-upgrade-broker"),
                                _button(t("info.invite_member"), "btn-invite-member"),
                                _button(t("info.announcement"), "btn-announcement")]
                else:
                    widgets += [_button(t("info.invite_member"), "btn-invite-member"),
                                _button(t("info.group_invite"), "btn-group-invite"),
                                _button(t("info.announcement"), "btn-announcement")]
            if can_add_bot:
                widgets.append(_button(t("info.add_bot"), "btn-add-bot"))
        if not local_ai_group:
            widgets += [
                _title(t("info.encryption")),
                _line(t("info.algorithm")),
                _line(t("info.fingerprint")),
                _line(my_fingerprint or "-", "fingerprint"),
            ]
            if active:
                widgets.append(_button(t("info.psk_settings"), "btn-psk"))
            if psk_code:
                widgets.append(_button(t("chat.psk_verify_card"), "btn-psk-verify"))
        if active:
            widgets.append(_button(t("info.dissolve") if is_owner else t("info.leave"), "btn-leave", "-danger"))
        await self._show(widgets)

    async def show_ai(self, bot_name: str, model: str, host: str, context: int, generating: bool,
                      *, reasoning: str, pinned: bool = False, notify_mode: NotifyMode = NotifyMode.ALL,
                      context_stats: ContextStats | None = None) -> None:
        widgets: list[Widget] = [
            _title(t("info.bot_info")),
            Label(bot_name, classes="info-name", markup=False),
            *_session_pref_buttons(pinned, notify_mode),
            _line(t("info.model", model=model)),
            _line(t("info.host", host=host)),
            _line(t("info.context", count=context)),
            _button(t("ai.context"), "btn-ai-context"),
        ]
        if context_stats is not None:
            widgets.append(_line(
                t("ai.tokens_usage", used=context_stats.estimated_tokens,
                  threshold=context_stats.threshold_tokens, percent=context_stats.usage_percent),
                "-muted",
            ))
            widgets.append(_line(t("ai.compaction_strategy", strategy=context_stats.strategy), "-muted"))
            if context_stats.summary_count > 0:
                widgets.append(_line(
                    t("ai.compaction_summary", times=context_stats.summary_count,
                      covered=context_stats.covered_messages),
                    "-muted",
                ))
        compact_btn = _button(t("ai.compact"), "btn-ai-compact")
        compact_btn.disabled = generating
        widgets.append(compact_btn)
        widgets.extend([
            _line(t("info.reasoning", effort=reasoning)),
            _line(t("info.status", status=t("info.generating") if generating else t("info.idle")),
                  "-streaming" if generating else "-muted"),
        ])
        await self._show(widgets)

import re
from collections.abc import Sequence

from termi_smart_chat.model.exception import DomainError
from termi_smart_chat.model.sessions import MemberRole, SessionMember
from termi_smart_chat.model.user_meta import User

MAX_BOT_ALIAS_LEN = 64
_FORBIDDEN_CHARS = frozenset({"@", "/"})
_TRAILING_BOUNDARY = r"(?=$|[\s,.:;!?()\[\]{}<>，。：；！？、（）【】])"


def normalize_bot_alias(raw: str | None) -> str | None:
    """规范化并校验群内 Bot 别名；允许 `~` 与 `#`，禁止空白、`@`、`/` 及不可打印字符。"""
    if raw is None:
        return None
    alias = raw.strip()
    if not alias:
        return None
    if (
        len(alias) > MAX_BOT_ALIAS_LEN
        or any((not ch.isprintable()) or ch.isspace() or ch in _FORBIDDEN_CHARS for ch in alias)
    ):
        raise DomainError("error.bot_alias_invalid", max=MAX_BOT_ALIAS_LEN)
    return alias


def sanitize_alias_segment(name: str, fallback: str) -> str:
    """把 Bot 名或用户名清洗为合法的别名片段（空白、@、/ 等替换为 `-`）。"""
    cleaned = "".join(
        "-" if ((not ch.isprintable()) or ch.isspace() or ch in _FORBIDDEN_CHARS) else ch
        for ch in name.strip()
    )
    cleaned = re.sub(r"-{2,}", "-", cleaned).strip("-")
    return cleaned or fallback


def _fit_alias(base_bot: str, suffix: str) -> str:
    """在 MAX_BOT_ALIAS_LEN 内拼接 `base_bot + suffix`，优先完整保留 suffix。"""
    if len(base_bot) + len(suffix) <= MAX_BOT_ALIAS_LEN:
        return f"{base_bot}{suffix}"
    keep_bot = max(1, MAX_BOT_ALIAS_LEN - len(suffix))
    if len(suffix) >= MAX_BOT_ALIAS_LEN:
        return suffix[-MAX_BOT_ALIAS_LEN:]
    return f"{base_bot[:keep_bot]}{suffix}"


def _has_duplicate_human_name(host: User, members: Sequence[tuple[User, SessionMember]]) -> bool:
    target = host.name.casefold()
    ids = {user.id for user, member in members if member.role != MemberRole.BOT and user.name.casefold() == target}
    ids.add(host.id)
    return len(ids) > 1


def _taken_handles(
    members: Sequence[tuple[User, SessionMember]],
    *,
    exclude_user_id: int | None = None,
    users_by_id: dict[int, User] | None = None,
) -> set[str]:
    taken: set[str] = set()
    for user, member in members:
        if exclude_user_id is not None and user.id == exclude_user_id:
            continue
        if member.role == MemberRole.BOT:
            if member.alias:
                taken.add(member.alias.casefold())
            elif users_by_id is not None:
                taken.add(_deterministic_bot_alias(user, members, users_by_id).casefold())
            else:
                taken.add(user.name.casefold())
        else:
            taken.add(user.name.casefold())
    return taken


def _deterministic_bot_alias(
    bot: User,
    members: Sequence[tuple[User, SessionMember]],
    users_by_id: dict[int, User],
) -> str:
    host = users_by_id.get(bot.host_user_id or 0)
    if host is None:
        return sanitize_alias_segment(bot.name, "bot")
    base_bot = sanitize_alias_segment(bot.name, "bot")
    host_seg = sanitize_alias_segment(host.name, host.uuid[-4:])
    uid4 = host.uuid[-4:]
    if _has_duplicate_human_name(host, members):
        return _fit_alias(base_bot, f"~{host_seg}#{uid4}")
    return _fit_alias(base_bot, f"~{host_seg}")


def default_bot_alias(
    bot_name: str,
    host: User,
    members: Sequence[tuple[User, SessionMember]],
    *,
    exclude_bot_user_id: int | None = None,
    users_by_id: dict[int, User] | None = None,
) -> str:
    """按群内规则生成默认 Bot 别名：`<bot>~<host>`，群内同名用户或冲突时追加 `#<uid后4位>`。"""
    base_bot = sanitize_alias_segment(bot_name, "bot")
    host_seg = sanitize_alias_segment(host.name, host.uuid[-4:])
    uid4 = host.uuid[-4:]
    taken = _taken_handles(members, exclude_user_id=exclude_bot_user_id, users_by_id=users_by_id)

    if not _has_duplicate_human_name(host, members):
        candidate = _fit_alias(base_bot, f"~{host_seg}")
        if candidate.casefold() not in taken:
            return candidate

    candidate_uid4 = _fit_alias(base_bot, f"~{host_seg}#{uid4}")
    if candidate_uid4.casefold() not in taken:
        return candidate_uid4

    candidate_uid6 = _fit_alias(base_bot, f"~{host_seg}#{host.uuid[-6:]}")
    if candidate_uid6.casefold() not in taken:
        return candidate_uid6

    seq = 2
    while True:
        candidate_seq = _fit_alias(base_bot, f"~{host_seg}#{uid4}-{seq}")
        if candidate_seq.casefold() not in taken:
            return candidate_seq
        seq += 1


def effective_bot_alias(
    bot: User,
    member: SessionMember,
    members: Sequence[tuple[User, SessionMember]],
    users_by_id: dict[int, User],
) -> str:
    """返回 Bot 在当前群内的有效句柄；未落盘 alias（旧库或旧版群主）时确定性派生。"""
    if member.alias:
        return member.alias
    derived = _deterministic_bot_alias(bot, members, users_by_id)
    explicit_taken = {
        (m.alias.casefold() if m.role == MemberRole.BOT and m.alias else u.name.casefold())
        for u, m in members
        if u.id != bot.id and (m.role != MemberRole.BOT or m.alias)
    }
    if derived.casefold() not in explicit_taken:
        return derived
    host = users_by_id.get(bot.host_user_id or 0)
    if host is None:
        return derived
    base_bot = sanitize_alias_segment(bot.name, "bot")
    host_seg = sanitize_alias_segment(host.name, host.uuid[-4:])
    uid4 = host.uuid[-4:]
    with_uid4 = _fit_alias(base_bot, f"~{host_seg}#{uid4}")
    if with_uid4.casefold() not in explicit_taken:
        return with_uid4
    return _fit_alias(base_bot, f"~{host_seg}#{host.uuid[-6:]}")


def member_handle(
    user: User,
    member: SessionMember,
    members: Sequence[tuple[User, SessionMember]],
    users_by_id: dict[int, User],
) -> str:
    """群成员在 @提及 与上下文中使用的唯一句柄。"""
    if member.role == MemberRole.BOT:
        return effective_bot_alias(user, member, members, users_by_id)
    return user.name


def handle_includes_host(handle: str, host_name: str | None) -> bool:
    """判断别名是否已经包含 `~<host>` 后缀，避免在 UI 气泡上重复拼接宿主名。"""
    if not host_name:
        return False
    host_seg = sanitize_alias_segment(host_name, "")
    if not host_seg:
        return False
    lowered = handle.casefold()
    marker = f"~{host_seg.casefold()}"
    return lowered.endswith(marker) or f"{marker}#" in lowered


def extract_mentions(
    text: str,
    members: Sequence[tuple[User, SessionMember]],
    users_by_id: dict[int, User],
    *,
    exclude_user_id: int | None = None,
    explicit: dict[str, str] | None = None,
) -> list[str]:
    """按词边界精确提取群消息中被 @ 的成员 UUID，防止前缀包含导致的误命中。"""
    entries: list[tuple[str, str]] = []
    valid_uuids: set[str] = set()
    for user, member in members:
        if exclude_user_id is not None and user.id == exclude_user_id:
            continue
        handle = member_handle(user, member, members, users_by_id)
        entries.append((handle, user.uuid))
        valid_uuids.add(user.uuid)
    if not entries:
        return []

    explicit_lower = {k.casefold(): v for k, v in (explicit or {}).items() if v in valid_uuids}
    # 按句柄长度降序匹配，配合 span 去重，确保长句柄优先且不误伤前缀短句柄。
    entries.sort(key=lambda item: len(item[0]), reverse=True)
    matched: list[tuple[int, str]] = []
    occupied: list[tuple[int, int]] = []
    for handle, user_uuid in entries:
        pattern = re.compile(rf"(?<!\S)@{re.escape(handle)}{_TRAILING_BOUNDARY}", re.IGNORECASE)
        for match in pattern.finditer(text):
            start, end = match.span()
            if any(not (end <= s or start >= e) for s, e in occupied):
                continue
            occupied.append((start, end))
            resolved = explicit_lower.get(handle.casefold(), user_uuid)
            matched.append((start, resolved))

    matched.sort(key=lambda item: item[0])
    return list(dict.fromkeys(uid for _, uid in matched))

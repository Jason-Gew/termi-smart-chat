"""群聊同名 Bot 别名、向下兼容同步、前缀安全 @ 路由、/new 隔离与 Composer 补全测试。"""

import asyncio
import json
import os
from collections.abc import AsyncIterator
from datetime import timedelta
from pathlib import Path

import pytest
from textual.app import App, ComposeResult

from termi_smart_chat.ai.base import AIChatRequest, AIProvider, ChatTurn
from termi_smart_chat.ai.bot_service import LocalBotService
from termi_smart_chat.config.llm_config import AIConfig, BotConfig
from termi_smart_chat.i18n import t
from termi_smart_chat.main import build_context
from termi_smart_chat.model.exception import DomainError
from termi_smart_chat.model.message import (
    BotJoinRequestPayload, Envelope, EnvelopeType, GroupUpdatePayload,
)
from termi_smart_chat.model.sessions import BotPermission, MemberRole, SessionMember
from termi_smart_chat.model.user_meta import User, UserType
from termi_smart_chat.service.chat_service import MqttChatService
from termi_smart_chat.service.contact_service import MqttContactService
from termi_smart_chat.service.container import Services
from termi_smart_chat.service.encryption import AesGcmCryptoService
from termi_smart_chat.service.file_operation import MqttFileService
from termi_smart_chat.service.group_service import MqttGroupService
from termi_smart_chat.service.messenger import MqttMessenger
from termi_smart_chat.service.presence_service import MqttPresenceService
from termi_smart_chat.service.receive_journal import SqliteReceiveJournal
from termi_smart_chat.tui.widgets.chat_view import Composer, MentionCandidate
from termi_smart_chat.util.mentions import (
    default_bot_alias, effective_bot_alias, extract_mentions, handle_includes_host, normalize_bot_alias,
)
from termi_smart_chat.util.time import utc_now
from termi_smart_chat.util.topics import bot_uuid, contact_control_subscription, inbox_topic
from tests.support import CollectSink
from tests.unit.test_contact_deletion import FakeBrokerBus, FakeBrokerClient


BOT_CONFIG = """
brokers:
  - name: local
    host: 127.0.0.1
    port: 1883
    tls: false
ai:
  context_messages: 20
  timeout_seconds: 5
  bots:
    - name: deepseek-flash
      type: openai_chat
      base_url: http://127.0.0.1:9/v1
      model: deepseek-chat
      api_key: sk-test-key
"""


class RecordingProvider(AIProvider):
    def __init__(self, reply_text: str) -> None:
        self.reply_text = reply_text
        self.requests: list[list[ChatTurn]] = []

    async def stream_request(self, request: AIChatRequest) -> AsyncIterator[str]:
        self.requests.append(list(request.turns))
        yield self.reply_text

    async def stream_chat(self, turns: list[ChatTurn]) -> AsyncIterator[str]:
        self.requests.append(list(turns))
        yield self.reply_text

    async def close(self) -> None:
        return None


def _make_user(uid: int, uuid_str: str, name: str, user_type: UserType = UserType.PEER,
               host_user_id: int | None = None) -> User:
    now = utc_now()
    return User(id=uid, uuid=uuid_str, type=user_type, name=name, host_user_id=host_user_id,
                created_at=now, updated_at=now)


def _make_member(mid: int, session_id: int, user_id: int, role: MemberRole, alias: str | None = None) -> SessionMember:
    now = utc_now()
    return SessionMember(id=mid, session_id=session_id, user_id=user_id, role=role, alias=alias,
                         created_at=now, updated_at=now)


def _make_bus_client(
    tmp_path: Path,
    folder: str,
    display_name: str,
    bus: FakeBrokerBus,
    provider: RecordingProvider,
) -> tuple[Services, LocalBotService, FakeBrokerClient, CollectSink]:
    home = tmp_path / folder
    (home / "config").mkdir(parents=True)
    (home / "config" / "config.yaml").write_text(BOT_CONFIG, encoding="utf-8")
    ctx = build_context(home)
    me = ctx.auth.register(display_name, f"secret-{folder}")
    identity = ctx.auth.identity()
    sink = CollectSink()
    crypto = AesGcmCryptoService(identity)
    broker = FakeBrokerClient(bus)
    journal = SqliteReceiveJournal(ctx.paths.journal_file, ctx.paths.tmp_dir, me.uuid, timedelta(days=7))
    messenger = MqttMessenger(me, identity, ctx.config, broker, crypto, ctx.keystore)
    presence = MqttPresenceService(me, ctx.config, broker, ctx.users, ctx.sessions, sink)
    chat = MqttChatService(
        me, ctx.config, ctx.users, ctx.sessions, ctx.messages,
        crypto, ctx.keystore, broker, journal, messenger, presence, sink, ctx.ids,
    )
    files = MqttFileService(
        me, ctx.config, ctx.paths.file_dir, ctx.users, ctx.sessions, ctx.messages, ctx.transfers,
        broker, messenger, chat, sink, ctx.ids,
    )
    contacts = MqttContactService(
        me, ctx.config, ctx.users, ctx.sessions, ctx.keystore, crypto, broker, messenger,
        chat, presence, files, sink, ctx.ids,
    )
    groups = MqttGroupService(
        me, ctx.config, ctx.users, ctx.sessions, ctx.keystore,
        crypto, messenger, broker, chat, contacts, presence, sink, ctx.ids,
    )
    chat.add_handler(contacts)
    chat.add_handler(groups)
    chat.add_handler(files)

    def factory(_bot: BotConfig, _ai: AIConfig) -> AIProvider:
        return provider

    bots = LocalBotService(me, ctx.config, ctx.users, ctx.sessions, ctx.messages, chat, groups, sink, ctx.ids,
                           provider_factory=factory)
    svc = Services(ctx=ctx, me=me, identity=identity, sink=sink, broker=broker, journal=journal, crypto=crypto,
                   presence=presence, chat=chat, contacts=contacts, groups=groups, files=files, bots=bots)
    return svc, bots, broker, sink


async def _subscribe_client(svc: Services, broker: FakeBrokerClient) -> None:
    cfg = svc.ctx.config.broker("local")
    assert cfg is not None
    await broker.subscribe("local", [
        inbox_topic(cfg.topic_prefix, svc.me.uuid),
        contact_control_subscription(cfg.topic_prefix, svc.me.uuid),
    ])


async def _drain_all(clients: list[tuple[Services, LocalBotService, FakeBrokerClient]]) -> None:
    for _ in range(20):
        progressed = False
        for svc, _bots, broker in clients:
            while not broker.queue.empty():
                incoming = broker.queue.get_nowait()
                await svc.chat._on_incoming(incoming)
                progressed = True
        pending_tasks = [t_obj for _svc, bots, _br in clients for t_obj in list(bots._group_tasks) if not t_obj.done()]
        if pending_tasks:
            await asyncio.gather(*pending_tasks, return_exceptions=True)
            progressed = True
        if not progressed:
            break


def test_alias_naming_duplicate_usernames_validation_and_prefix_safety():
    alice = _make_user(1, "0000000000000000000000000000a104", "alice", UserType.LOCAL)
    bob1 = _make_user(2, "00000000000000000000000000001024", "bob")
    bob2 = _make_user(3, "00000000000000000000000000002000", "bob")

    # 1. 无同名用户：只带 ~<username>
    members_unique = [
        (alice, _make_member(10, 1, alice.id, MemberRole.OWNER)),
        (bob1, _make_member(11, 1, bob1.id, MemberRole.MEMBER)),
    ]
    assert default_bot_alias("deepseek-flash", alice, members_unique) == "deepseek-flash~alice"
    assert default_bot_alias("deepseek-flash", bob1, members_unique) == "deepseek-flash~bob"

    # 2. 群内存在同名用户 bob：自动追加 #uid后4位
    members_dup = [
        *members_unique,
        (bob2, _make_member(12, 1, bob2.id, MemberRole.MEMBER)),
    ]
    assert default_bot_alias("deepseek-flash", alice, members_dup) == "deepseek-flash~alice"
    assert default_bot_alias("deepseek-flash", bob1, members_dup) == "deepseek-flash~bob#1024"
    assert default_bot_alias("deepseek-flash", bob2, members_dup) == "deepseek-flash~bob#2000"

    # 3. 校验规则：允许 ~ 和 #，拒绝空白、@、/ 和超长
    assert normalize_bot_alias("  deepseek-flash~bob#1024  ") == "deepseek-flash~bob#1024"
    assert normalize_bot_alias("   ") is None
    for bad in ("bad alias", "bad@alias", "bad/alias", "a" * 65, "bad\x07alias"):
        with pytest.raises(DomainError) as exc:
            normalize_bot_alias(bad)
        assert exc.value.error_code == "error.bot_alias_invalid"

    # 4. 前缀安全 @mention 解析
    bot_a = _make_user(101, bot_uuid(alice.uuid, "deepseek-flash"), "deepseek-flash", UserType.BOT, alice.id)
    bot_b1 = _make_user(102, bot_uuid(bob1.uuid, "deepseek-flash"), "deepseek-flash", UserType.BOT, bob1.id)
    bot_b2 = _make_user(103, bot_uuid(bob2.uuid, "deepseek-flash"), "deepseek-flash", UserType.BOT, bob2.id)
    full_members = [
        *members_dup,
        (bot_a, _make_member(20, 1, bot_a.id, MemberRole.BOT, alias="deepseek-flash~alice")),
        (bot_b1, _make_member(21, 1, bot_b1.id, MemberRole.BOT, alias="deepseek-flash~bob")),
        (bot_b2, _make_member(22, 1, bot_b2.id, MemberRole.BOT, alias="deepseek-flash~bob#2000")),
    ]
    users_by_id = {u.id: u for u, _ in full_members}

    assert extract_mentions("@deepseek-flash~bob#2000 看看这段", full_members, users_by_id) == [bot_b2.uuid]
    assert extract_mentions("@deepseek-flash~bob，看看这段", full_members, users_by_id) == [bot_b1.uuid]
    assert extract_mentions("@deepseek-flash~alice 和 @deepseek-flash~bob#2000", full_members, users_by_id) == [
        bot_a.uuid, bot_b2.uuid,
    ]
    # 邮箱中的 @ 不误命中
    assert extract_mentions("mail@deepseek-flash~alice", full_members, users_by_id) == []
    assert handle_includes_host("deepseek-flash~bob#1024", "bob") is True
    assert handle_includes_host("my-coder", "bob") is False


def test_legacy_null_alias_fallback():
    alice = _make_user(1, "0000000000000000000000000000a104", "alice", UserType.LOCAL)
    bot = _make_user(2, "bot-uuid-1", "deepseek-flash", UserType.BOT, 1)
    owner_member = _make_member(100, 10, 1, MemberRole.OWNER)
    bot_member = _make_member(101, 10, 2, MemberRole.BOT, alias=None)
    pairs = [(alice, owner_member), (bot, bot_member)]
    assert effective_bot_alias(bot, bot_member, pairs, {1: alice, 2: bot}) == "deepseek-flash~alice"


async def test_multi_client_same_name_bots_alias_sync_routing_and_v012_wire_compat(tmp_path):
    bus = FakeBrokerBus()
    prov_a = RecordingProvider("reply from alice bot")
    prov_b1 = RecordingProvider("reply from bob1 bot")
    prov_b2 = RecordingProvider("reply from bob2 bot")

    alice, bots_a, br_a, _ = _make_bus_client(tmp_path, "alice", "alice", bus, prov_a)
    bob1, bots_b1, br_b1, _ = _make_bus_client(tmp_path, "bob1", "bob", bus, prov_b1)
    bob2, bots_b2, br_b2, _ = _make_bus_client(tmp_path, "bob2", "bob", bus, prov_b2)

    clients: list[tuple[Services, LocalBotService, FakeBrokerClient]] = [
        (alice, bots_a, br_a),
        (bob1, bots_b1, br_b1),
        (bob2, bots_b2, br_b2),
    ]
    for svc, _b, br in clients:
        await _subscribe_client(svc, br)
    try:
        # 1. Alice 建群，邀请两个同名用户 bob1 / bob2 加入
        group_a = await alice.groups.create("local", "Dev Group", None)
        inv = alice.groups.export_invite(group_a.id)
        parsed = bob1.contacts.parse_invite(inv)
        await bob1.groups.request_join(parsed)
        await bob2.groups.request_join(bob2.contacts.parse_invite(inv))
        await _drain_all(clients)

        for req in list(alice.chat.list_pending()):
            await alice.groups.approve_join(req.request_uuid, True)
        await _drain_all(clients)

        group_b1 = bob1.ctx.sessions.get_by_uuid(group_a.uuid)
        group_b2 = bob2.ctx.sessions.get_by_uuid(group_a.uuid)
        assert group_b1 is not None and group_b2 is not None

        psk = os.urandom(32)
        await alice.chat.set_psk(group_a.id, psk)
        await bob1.chat.set_psk(group_b1.id, psk)
        await bob2.chat.set_psk(group_b2.id, psk)
        await _drain_all(clients)

        # 2. Alice 引入本机 deepseek-flash（用户名唯一 → deepseek-flash~alice）
        alice_alias = alice.groups.suggest_bot_alias(group_a.id, "deepseek-flash", alice.me.id)
        assert alice_alias == "deepseek-flash~alice"
        bot_user_a = await alice.groups.request_bot_join(group_a.id, "deepseek-flash")
        all_humans = [alice.me.uuid, bob1.me.uuid, bob2.me.uuid]
        await alice.groups.set_bot(
            group_a.id, bot_user_a.id, BotPermission(read_history=True, allowed_members=all_humans), alias=alice_alias,
        )
        await _drain_all(clients)

        # 3. Bob1 与 Bob2 在各自引入端生成默认建议别名（同名 bob → 带 #uid后4位），发起申请
        b1_suggested = bob1.groups.suggest_bot_alias(group_b1.id, "deepseek-flash", bob1.me.id)
        b2_suggested = bob2.groups.suggest_bot_alias(group_b2.id, "deepseek-flash", bob2.me.id)
        assert b1_suggested == f"deepseek-flash~bob#{bob1.me.uuid[-4:]}"
        assert b2_suggested == f"deepseek-flash~bob#{bob2.me.uuid[-4:]}"
        assert b1_suggested != b2_suggested

        # 验证 v0.1.2 线格式兼容：抓包检查 GROUP_UPDATE 与 BOT_JOIN_REQUEST 不含未知字段
        bus.published.clear()
        await bots_b1.request_join(group_b1.id, "deepseek-flash", preferred_alias=b1_suggested)
        await bots_b2.request_join(group_b2.id, "deepseek-flash", preferred_alias=b2_suggested)
        await _drain_all(clients)

        envelopes = [Envelope.model_validate_json(raw) for _, raw, _ in bus.published if raw]
        env_types = [e.type for e in envelopes]
        assert EnvelopeType.BOT_JOIN_REQUEST in env_types
        assert EnvelopeType.BOT_ALIAS_PROPOSE in env_types
        # 验证 BOT_JOIN_REQUEST 密文解密后严格仅含 v0.1.2 字段 {bot_uuid, bot_name}
        for env in envelopes:
            if env.type == EnvelopeType.BOT_JOIN_REQUEST:
                gkey = alice.ctx.keystore.get_group_key(group_a.uuid, env.key_version)
                assert gkey is not None
                mkey = alice.crypto.group_message_key(gkey, group_a.uuid, env.key_version, psk)
                sender = alice.ctx.users.get_by_uuid(env.sender_uuid)
                assert sender is not None and sender.ed25519_public is not None
                payload = alice.crypto.decrypt(env, mkey, sender.ed25519_public, BotJoinRequestPayload)
                assert set(json.loads(payload.model_dump_json()).keys()) == {"bot_uuid", "bot_name"}

        # Alice 审批两个请求，验证 PendingRequest 已携带引入方建议的别名
        pending = alice.chat.list_pending()
        assert len(pending) == 2
        assert {r.bot_alias for r in pending} == {b1_suggested, b2_suggested}
        bus.published.clear()
        for req in list(pending):
            await alice.groups.approve_bot(
                req.request_uuid, BotPermission(read_history=True, allowed_members=all_humans), alias=req.bot_alias,
            )
        await _drain_all(clients)

        # 验证 GROUP_UPDATE 解密后 GroupMemberInfo 仅含 v0.1.2 原有字段
        v012_member_keys = {
            "uuid", "name", "role", "status", "inbox_topic",
            "x25519_public", "ed25519_public", "host_uuid", "bot_permission",
        }
        for _, raw, _ in bus.published:
            env = Envelope.model_validate_json(raw)
            if env.type == EnvelopeType.GROUP_UPDATE:
                gkey2 = alice.ctx.keystore.get_group_key(group_a.uuid, env.key_version)
                assert gkey2 is not None
                mkey2 = alice.crypto.group_message_key(gkey2, group_a.uuid, env.key_version, psk)
                upd = alice.crypto.decrypt(env, mkey2, alice.me.ed25519_public, GroupUpdatePayload)
                for m_dict in json.loads(upd.model_dump_json())["state"]["members"]:
                    assert set(m_dict.keys()) == v012_member_keys

        # 验证冲突别名被拦截
        bot_b1_on_a = alice.ctx.users.get_by_uuid(bot_uuid(bob1.me.uuid, "deepseek-flash"))
        assert bot_b1_on_a is not None
        with pytest.raises(DomainError) as conflict_exc:
            await alice.groups.set_bot(
                group_a.id, bot_b1_on_a.id,
                BotPermission(read_history=True, allowed_members=all_humans), alias=alice_alias,
            )
        assert conflict_exc.value.error_code == "error.bot_alias_conflict"

        # 4. Alice 发送 @b1_suggested → 仅 Bob1 的 AIProvider 被触发，Alice 和 Bob2 均为 0 次
        members_a = alice.groups.members(group_a.id)
        users_a = {u.id: u for u, _ in members_a}
        text_to_b1 = f"@{b1_suggested} hello bob1"
        mentions_to_b1 = extract_mentions(text_to_b1, members_a, users_a, exclude_user_id=alice.me.id)
        assert mentions_to_b1 == [bot_uuid(bob1.me.uuid, "deepseek-flash")]
        await alice.chat.send_text(group_a.id, text_to_b1, mentions=mentions_to_b1)
        await _drain_all(clients)

        assert len(prov_b1.requests) == 1
        assert len(prov_a.requests) == 0
        assert len(prov_b2.requests) == 0
        # System prompt 中 Bob1 的 Bot 知道自己的群内别名
        assert b1_suggested in prov_b1.requests[0][0].content

        # 5. Bob1 发送 @alice_alias → 仅 Alice 的 AIProvider 被触发，且历史中 Bob1 的回复前缀为其群内别名
        members_b1 = bob1.groups.members(group_b1.id)
        users_b1 = {u.id: u for u, _ in members_b1}
        text_to_a = f"@{alice_alias} hello alice"
        mentions_to_a = extract_mentions(text_to_a, members_b1, users_b1, exclude_user_id=bob1.me.id)
        assert mentions_to_a == [bot_user_a.uuid]
        await bob1.chat.send_text(group_b1.id, text_to_a, mentions=mentions_to_a)
        await _drain_all(clients)

        assert len(prov_a.requests) == 1
        assert len(prov_b1.requests) == 1
        assert len(prov_b2.requests) == 0
        assert alice_alias in prov_a.requests[0][0].content
        assert any(turn.content.startswith(f"{b1_suggested}: reply from bob1 bot") for turn in prov_a.requests[0])

        # 6. Alice 发送 @alice_alias /new → 仅 Alice Bot 重置成功，Bob1/Bob2 静默不误报拒绝
        reset_text = f"@{alice_alias} /new"
        reset_mentions = extract_mentions(reset_text, members_a, users_a, exclude_user_id=alice.me.id)
        assert reset_mentions == [bot_user_a.uuid]
        before_count = len(alice.chat.list_messages(group_a.id))
        await alice.chat.send_text(group_a.id, reset_text, mentions=reset_mentions)
        await _drain_all(clients)

        new_msgs = alice.chat.list_messages(group_a.id)[before_count:]
        bot_replies = [m for m in new_msgs if m.sender_user_id != alice.me.id]
        assert len(bot_replies) == 1
        assert bot_replies[0].sender_user_id == bot_user_a.id
        assert bot_replies[0].content == t("ai.group_reset_done")

        # 7. Alice 发送 @b1_suggested /new → 仅 Bob1 Bot 回复无权重置，Alice Bot 不受影响
        reset_other = f"@{b1_suggested} /new"
        reset_other_mentions = extract_mentions(reset_other, members_a, users_a, exclude_user_id=alice.me.id)
        before_count2 = len(alice.chat.list_messages(group_a.id))
        await alice.chat.send_text(group_a.id, reset_other, mentions=reset_other_mentions)
        await _drain_all(clients)

        new_msgs2 = alice.chat.list_messages(group_a.id)[before_count2:]
        bot_replies2 = [m for m in new_msgs2 if m.sender_user_id != alice.me.id]
        assert len(bot_replies2) == 1
        assert bot_replies2[0].sender_user_id == bot_b1_on_a.id
        assert bot_replies2[0].content == t("ai.group_reset_denied")

        # 8. 新成员 Carol 入群后，通过私发 BOT_ALIAS_SYNC 同步拿到全部 Bot 别名
        carol, bots_c, br_c, _ = _make_bus_client(tmp_path, "carol", "carol", bus, RecordingProvider("carol"))
        await _subscribe_client(carol, br_c)
        clients.append((carol, bots_c, br_c))
        await carol.groups.request_join(carol.contacts.parse_invite(inv))
        await _drain_all(clients)
        for req in list(alice.chat.list_pending()):
            await alice.groups.approve_join(req.request_uuid, True)
        await _drain_all(clients)
        group_c = carol.ctx.sessions.get_by_uuid(group_a.uuid)
        assert group_c is not None
        carol_aliases = {
            m.alias for _, m in carol.groups.members(group_c.id) if m.role == MemberRole.BOT
        }
        assert carol_aliases == {alice_alias, b1_suggested, b2_suggested}
    finally:
        for svc, bots, _br in clients:
            await bots.close()
            await svc.journal.close()


async def test_composer_mention_arrow_and_tab_cycling():
    class ComposerApp(App):
        def __init__(self) -> None:
            super().__init__()
            self.submitted: list[str] = []

        def compose(self) -> ComposeResult:
            yield Composer(id="composer")

        def on_composer_submitted(self, event: Composer.Submitted) -> None:
            self.submitted.append(event.text)

    app = ComposerApp()
    async with app.run_test() as pilot:
        composer = app.query_one(Composer)
        composer.candidates = [
            MentionCandidate(uuid="u-a", handle="deepseek-flash~alice", label="deepseek-flash~alice", search="deepseek-flash~alice alice"),
            MentionCandidate(uuid="u-b1", handle="deepseek-flash~bob#1024", label="deepseek-flash~bob#1024", search="deepseek-flash~bob#1024 bob"),
            MentionCandidate(uuid="u-b2", handle="deepseek-flash~bob#2000", label="deepseek-flash~bob#2000", search="deepseek-flash~bob#2000 bob"),
        ]
        composer.focus()

        # 1. ↑/↓ 选择第 2 项 + Enter 确认插入（不直接提交发送）
        composer.insert("@deep")
        composer.update_suggestions()
        assert len(composer.suggestions) == 3
        assert composer.selected_index == 0

        await pilot.press("down")
        assert composer.selected_index == 1
        await pilot.press("enter")
        assert composer.text == "@deepseek-flash~bob#1024 "
        assert composer.explicit_mentions["deepseek-flash~bob#1024"] == "u-b1"
        assert app.submitted == []

        # 2. 连续 Tab / Shift+Tab 轮换所有匹配候选
        composer.clear()
        composer.clear_mentions_state()
        composer.insert("@deep")
        composer.update_suggestions()

        await pilot.press("tab")
        assert composer.text == "@deepseek-flash~alice "
        assert composer.explicit_mentions == {"deepseek-flash~alice": "u-a"}

        await pilot.press("tab")
        assert composer.text == "@deepseek-flash~bob#1024 "
        assert composer.explicit_mentions == {"deepseek-flash~bob#1024": "u-b1"}

        await pilot.press("tab")
        assert composer.text == "@deepseek-flash~bob#2000 "
        assert composer.explicit_mentions == {"deepseek-flash~bob#2000": "u-b2"}

        await pilot.press("shift+tab")
        assert composer.text == "@deepseek-flash~bob#1024 "
        assert composer.explicit_mentions == {"deepseek-flash~bob#1024": "u-b1"}

        # 3. Escape 收起补全条，随后按 Enter 正常提交
        await pilot.press("escape")
        assert composer.suggestions == []
        composer.insert("hello")
        await pilot.press("enter")
        assert app.submitted == ["@deepseek-flash~bob#1024 hello"]

"""三个客户端经公共 EMQX Broker 联调：联系人、私聊、群聊、文件、在线状态。

运行：pytest -m network tests/test_e2e_broker.py -s
"""
import asyncio
import hashlib
import os
from pathlib import Path

import pytest

from termi_smart_chat.model.file_transfer import TransferStatus
from termi_smart_chat.model.journal import PendingType
from termi_smart_chat.model.message import MessageStatus, MessageType
from termi_smart_chat.model.sessions import BotPermission, SessionStatus, SessionType
from termi_smart_chat.model.user_meta import PresenceState, UserType
from termi_smart_chat.service.container import Services
from termi_smart_chat.util.topics import bot_uuid

from tests.ai.fake_llm import FakeLLM
from tests.ai.helpers import config_with_bots
from tests.support import PUBLIC_BROKER_CONFIG, make_client

pytestmark = pytest.mark.network


async def wait_for(predicate, timeout: float = 30.0, what: str = "condition"):
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while loop.time() < deadline:
        result = predicate()
        if result:
            return result
        await asyncio.sleep(0.2)
    raise AssertionError(f"timed out waiting for {what}")


def texts(svc: Services, session_id: int) -> list[str]:
    return [m.content for m in svc.chat.list_messages(session_id) if m.type == MessageType.TEXT]


async def make_contacts(a: Services, b: Services) -> None:
    """b 导入 a 的邀请并发起请求，a 批准。"""
    invite = b.contacts.parse_invite(a.contacts.export_invite("emqx-public"))
    await b.contacts.request_contact(invite)
    pending = await wait_for(lambda: [p for p in a.chat.list_pending() if p.from_uuid == b.me.uuid],
                             what=f"{a.me.name} sees contact request")
    assert pending[0].type == PendingType.CONTACT
    await a.contacts.accept_contact(pending[0].request_uuid)
    await wait_for(lambda: a.ctx.users.get_by_uuid(b.me.uuid) is not None, what="contact saved")


async def test_end_to_end(tmp_path):
    alice, bob, carol = (make_client(tmp_path, n, PUBLIC_BROKER_CONFIG) for n in ("alice", "bob", "carol"))
    clients = (alice, bob, carol)
    try:
        for c in clients:
            await c.start()
        await wait_for(lambda: all(c.broker.is_connected("emqx-public") for c in clients), what="all connected")
        await asyncio.sleep(1)

        # ---- contacts + direct chat
        await make_contacts(alice, bob)
        bob_alice = bob.ctx.users.get_by_uuid(alice.me.uuid)
        alice_bob = alice.ctx.users.get_by_uuid(bob.me.uuid)
        s_bob = bob.chat.get_or_create_direct(bob_alice)
        s_alice = alice.chat.get_or_create_direct(alice_bob)
        assert s_bob.uuid == s_alice.uuid
        chat_psk = os.urandom(32)
        await alice.chat.set_psk(s_alice.id, chat_psk)
        await bob.chat.set_psk(s_bob.id, chat_psk)
        await bob.chat.send_text(s_bob.id, "hello alice 你好")
        await wait_for(lambda: "hello alice 你好" in texts(alice, s_alice.id), what="alice receives direct text")
        await alice.chat.send_text(s_alice.id, "**hi bob**")
        await wait_for(lambda: "**hi bob**" in texts(bob, s_bob.id), what="bob receives direct text")
        print("direct chat ok")

        # ---- presence
        await wait_for(lambda: bob.presence.get(bob_alice.id).state == PresenceState.ONLINE, timeout=30,
                       what="bob sees alice online")
        print("presence ok")

        # ---- PSK mismatch then match
        psk = os.urandom(32)
        await alice.chat.set_psk(s_alice.id, psk)
        await alice.chat.send_text(s_alice.id, "psk-mismatch")
        await wait_for(lambda: any(getattr(e, "key", "") == "error.decrypt_failed" for e in bob.sink.events),
                       what="bob reports decrypt failure")
        await bob.chat.set_psk(s_bob.id, psk)
        await alice.chat.send_text(s_alice.id, "psk-ok")
        await wait_for(lambda: "psk-ok" in texts(bob, s_bob.id), what="psk message decrypted")
        assert "psk-mismatch" not in texts(bob, s_bob.id)
        print("psk ok")

        # ---- carol becomes alice's contact
        await make_contacts(alice, carol)
        alice_carol = alice.ctx.users.get_by_uuid(carol.me.uuid)

        # ---- group: create, invite bob
        group = await alice.groups.create("emqx-public", "Dev Team", "测试群")
        await alice.groups.invite(group.id, alice_bob.id)
        bob_group = await wait_for(lambda: bob.ctx.sessions.get_by_uuid(group.uuid), what="bob gets group invite")
        assert bob_group.type == SessionType.GROUP and bob_group.status == SessionStatus.ACTIVE
        group_psk = os.urandom(32)
        await alice.chat.set_psk(group.id, group_psk)
        await bob.chat.set_psk(bob_group.id, group_psk)
        await asyncio.sleep(1.5)
        await alice.chat.send_text(group.id, "welcome to the group")
        await wait_for(lambda: "welcome to the group" in texts(bob, bob_group.id), what="bob gets group text")
        await bob.chat.send_text(bob_group.id, "thanks")
        await wait_for(lambda: "thanks" in texts(alice, group.id), what="alice gets bob group text")
        print("group invite ok")

        # ---- carol joins by group invite (QR text)
        invite = carol.contacts.parse_invite(alice.groups.export_invite(group.id))
        await carol.groups.request_join(invite)
        pending = await wait_for(lambda: [p for p in alice.chat.list_pending() if p.type == PendingType.GROUP_JOIN],
                                 what="alice sees join request")
        await alice.groups.approve_join(pending[0].request_uuid, True)
        carol_group = await wait_for(lambda: carol.ctx.sessions.get_by_uuid(group.uuid), what="carol joins group")
        await wait_for(lambda: len(bob.ctx.sessions.list_members(bob_group.id)) == 3, what="bob sees 3 members")
        await carol.chat.set_psk(carol_group.id, group_psk)
        await asyncio.sleep(1.5)
        await carol.chat.send_text(carol_group.id, "carol here")
        await wait_for(lambda: "carol here" in texts(alice, group.id), what="alice gets carol text")
        await wait_for(lambda: "carol here" in texts(bob, bob_group.id), what="bob gets carol text")
        print("group join ok")

        # ---- announcement
        await alice.groups.publish_announcement(group.id, "Release at 16:00")
        await wait_for(lambda: (bob.ctx.sessions.get(bob_group.id).announcement == "Release at 16:00"),
                       what="bob gets announcement")

        # ---- remove bob, key rotation
        await alice.groups.remove(group.id, alice_bob.id)
        await wait_for(lambda: bob.ctx.sessions.get(bob_group.id).status == SessionStatus.LEFT,
                       what="bob removed")
        await wait_for(lambda: carol.ctx.sessions.get(carol_group.id).key_version == alice.ctx.sessions.get(
            group.id).key_version, what="carol gets new key")
        await asyncio.sleep(1)
        await alice.chat.send_text(group.id, "after removal")
        await wait_for(lambda: "after removal" in texts(carol, carol_group.id), what="carol gets post-removal text")
        assert "after removal" not in texts(bob, bob_group.id)
        print("group removal ok")

        # ---- file
        payload = os.urandom(300 * 1024 + 7)
        src = tmp_path / "report.bin"
        src.write_bytes(payload)
        s_carol = alice.chat.get_or_create_direct(alice_carol)
        carol_alice = carol.ctx.users.get_by_uuid(alice.me.uuid)
        cs = carol.chat.get_or_create_direct(carol_alice)
        file_psk = os.urandom(32)
        await alice.chat.set_psk(s_carol.id, file_psk)
        await carol.chat.set_psk(cs.id, file_psk)
        await alice.files.send_file(s_carol.id, src)

        def received_file():
            for m in carol.chat.list_messages(cs.id):
                if m.type == MessageType.FILE:
                    t = carol.ctx.transfers.get_by_message(m.id)
                    if t and t.status == TransferStatus.DONE:
                        return t
            return None

        transfer = await wait_for(received_file, timeout=60, what="carol receives file")
        assert hashlib.sha256(Path(transfer.local_path).read_bytes()).hexdigest() == hashlib.sha256(
            payload).hexdigest()
        print("file ok")

        # ---- exit notification -> inactive
        await bob.stop()
        await wait_for(lambda: alice.presence.get(alice_bob.id).state == PresenceState.INACTIVE, timeout=30,
                       what="alice sees bob inactive after exit")
        print("presence exit ok")
    finally:
        for c in clients:
            try:
                await c.stop()
            except Exception:  # noqa: BLE001
                pass


def bot_replies(svc, session_id: int, bot_name: str) -> list:
    result = []
    for m in svc.chat.list_messages(session_id):
        sender = svc.ctx.users.get(m.sender_user_id)
        if sender is not None and sender.type == UserType.BOT and sender.name == bot_name:
            result.append(m)
    return result


async def test_group_bots_over_broker(tmp_path):
    with FakeLLM() as llm:
        alice_cfg = config_with_bots(llm.base_url, {"Alice Bot": "fake"}, PUBLIC_BROKER_CONFIG)
        bob_cfg = config_with_bots(llm.base_url, {"Bob Bot": "fake"}, PUBLIC_BROKER_CONFIG)
        alice = make_client(tmp_path, "alice", alice_cfg)
        bob = make_client(tmp_path, "bob", bob_cfg)
        clients = (alice, bob)
        try:
            for c in clients:
                await c.start()
            await wait_for(lambda: all(c.broker.is_connected("emqx-public") for c in clients), what="all connected")
            await make_contacts(alice, bob)
            alice_bob = alice.ctx.users.get_by_uuid(bob.me.uuid)
            group = await alice.groups.create("emqx-public", "AI Group", None)
            await alice.groups.invite(group.id, alice_bob.id)
            bob_group = await wait_for(lambda: bob.ctx.sessions.get_by_uuid(group.uuid), what="bob joins")
            group_psk = b"\x02" * 32
            await alice.chat.set_psk(group.id, group_psk)
            await bob.chat.set_psk(bob_group.id, group_psk)
            await asyncio.sleep(1.5)

            # ---- owner adds own bot and allows bob
            await alice.bots.request_join(group.id, "Alice Bot")
            alice_bot = alice.ctx.users.get_by_uuid(bot_uuid(alice.me.uuid, "Alice Bot"))
            await alice.groups.set_bot(group.id, alice_bot.id,
                                       BotPermission(allowed_members=[alice.me.uuid, bob.me.uuid]))
            await wait_for(lambda: bob.ctx.users.get_by_uuid(alice_bot.uuid) is not None, what="bob sees alice bot")

            trigger = await bob.chat.send_text(bob_group.id, "@Alice Bot what's up", mentions=[alice_bot.uuid])
            reply = (await wait_for(lambda: bot_replies(bob, bob_group.id, "Alice Bot"), what="bob gets bot reply"))[0]
            assert reply.reply_to_uuid == trigger.uuid and "Hello from **fake**" in reply.content
            assert "bob: @Alice Bot what's up" in llm.requests[-1]["messages"][-1]["content"]
            assert len(llm.requests[-1]["messages"]) == 2
            own = bot_replies(alice, group.id, "Alice Bot")
            assert own[0].status == MessageStatus.SENT and own[0].uuid == reply.uuid

            # ---- host's own mention triggers too
            await alice.chat.send_text(group.id, "@Alice Bot and me?", mentions=[alice_bot.uuid])
            await wait_for(lambda: len(bot_replies(bob, bob_group.id, "Alice Bot")) == 2, what="second reply")
            print("owner-hosted bot ok")

            # ---- member requests own bot, owner approves with history; only alice may mention it
            await bob.bots.request_join(bob_group.id, "Bob Bot")
            pending = await wait_for(lambda: [p for p in alice.chat.list_pending() if p.type == PendingType.BOT_JOIN],
                                     what="alice sees bot join request")
            await alice.groups.approve_bot(pending[0].request_uuid,
                                           BotPermission(read_history=True, allowed_members=[alice.me.uuid]))
            bob_bot_uuid = bot_uuid(bob.me.uuid, "Bob Bot")
            await wait_for(lambda: any(u.uuid == bob_bot_uuid for u, _ in bob.groups.members(bob_group.id)),
                           what="bob sees his bot active")
            count = len(llm.requests)
            await bob.chat.send_text(bob_group.id, "@Bob Bot ignored", mentions=[bob_bot_uuid])
            await alice.chat.send_text(group.id, "@Bob Bot summarize", mentions=[bob_bot_uuid])
            reply = (await wait_for(lambda: bot_replies(alice, group.id, "Bob Bot"), what="alice gets bob bot"))[0]
            assert len(llm.requests) == count + 1
            history = llm.requests[-1]["messages"]
            assert any(m["role"] == "user" and m["content"].startswith("alice: @Bob Bot summarize") for m in history)
            assert len(history) > 3
            print("member-hosted bot ok")
        finally:
            for c in clients:
                await c.stop()

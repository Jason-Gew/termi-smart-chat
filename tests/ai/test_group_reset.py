import asyncio

import pytest

from termi_smart_chat.ai.bot_service import LocalBotService, group_reset_target
from termi_smart_chat.model.message import MessageStatus
from termi_smart_chat.model.sessions import BotPermission, MemberRole, SessionMember, SessionType
from termi_smart_chat.model.user_meta import UserType
from termi_smart_chat.repository.sqlite_repository import SqliteSessionRepository, create_sqlite_engine
from termi_smart_chat.util.time import utc_now
from tests.ai.fake_llm import FakeLLM
from tests.ai.helpers import make_services


@pytest.mark.parametrize("command", ["/new", "/new-chat", "/new-session"])
@pytest.mark.parametrize("prefix", ["@", "/"])
async def test_group_reset_is_durable_scoped_and_owner_only(tmp_path, monkeypatch, command, prefix):
    with FakeLLM() as llm:
        svc = make_services(tmp_path, llm.base_url, {"Fake Bot": "fake", "Other Bot": "fake"})
        bots = svc.bots
        group = bots.new_private("Fake Bot")
        group.type, group.peer_user_id = SessionType.GROUP, None
        svc.ctx.sessions.save(group)
        bot = bots._bot_user("Fake Bot")
        other = bots._bot_user("Other Bot")
        # The group owner is a different human from the Bot owner.
        stranger = svc.me.model_copy(update={"id": svc.ctx.ids.next_id(), "uuid": "stranger", "type": UserType.PEER})
        svc.ctx.users.save(stranger)
        group.owner_user_id = stranger.id
        svc.ctx.sessions.save(group)
        permission = BotPermission(read_history=True, allowed_members=[svc.me.uuid, stranger.uuid])
        now = utc_now()
        svc.ctx.sessions.replace_members(group.id, [
            SessionMember(id=svc.ctx.ids.next_id(), session_id=group.id, user_id=user.id, role=role,
                          bot_permission=permission if role == MemberRole.BOT else None,
                          created_at=now, updated_at=now)
            for user, role in [(svc.me, MemberRole.MEMBER), (stranger, MemberRole.OWNER),
                               (bot, MemberRole.BOT), (other, MemberRole.BOT)]
        ])
        delivered = []

        async def deliver(message_id, **kwargs):
            delivered.append(message_id)

        monkeypatch.setattr(svc.chat, "deliver", deliver)

        def message(content, sender=svc.me, mentions=()):
            msg = bots._new_message(group, sender.id, content, MessageStatus.SENT)
            msg.mentions = list(mentions)
            svc.ctx.messages.update(msg)
            return msg

        async def dispatch(msg):
            await bots.on_group_message(group, msg)
            await asyncio.gather(*bots._group_tasks)

        try:
            await dispatch(message("old question", mentions=[bot.uuid]))
            before = len(llm.requests)
            await dispatch(message(f"{prefix}Fake Bot {command}", stranger, [bot.uuid]))
            assert svc.ctx.sessions.group_bot_context_start(group.id, bot.id) == 0
            assert len(llm.requests) == before
            # Ownership permits resetting even if the owner cannot ask questions.
            members = svc.ctx.sessions.list_members(group.id)
            for member in members:
                if member.bot_permission:
                    member.bot_permission.allowed_members = [stranger.uuid]
            svc.ctx.sessions.replace_members(group.id, members)
            reset = message(f"{prefix}Fake Bot  {command}", mentions=[bot.uuid])
            await dispatch(reset)
            assert len(llm.requests) == before
            assert svc.ctx.sessions.group_bot_context_start(group.id, bot.id) == reset.id
            assert svc.ctx.sessions.group_bot_context_start(group.id, other.id) == 0
            assert svc.ctx.sessions.group_bot_context_start(group.id + 1, bot.id) == 0
            assert len(delivered) == 3
            # Simulate an old answer completing after the reset command was received.
            old = svc.chat.list_messages(group.id)[0]
            bots._new_message(group, bot.id, "late old answer", MessageStatus.RECEIVED, reply_to=old.uuid)
            await dispatch(message("fresh question", stranger, [bot.uuid]))
            contents = [m["content"] for m in llm.requests[-1]["messages"]]
            assert len(contents) == 2
            assert contents[-1].endswith("fresh question")
            assert any(m.content == "old question" for m in svc.chat.list_messages(group.id))
            # A question queued behind the reset must survive even though its ID
            # precedes the acknowledgement that will be generated for the reset.
            lock = bots._group_locks[(group.id, bot.name)]
            async with lock:
                await bots.on_group_message(group, message(f"{prefix}Fake Bot {command}", mentions=[bot.uuid]))
                await bots.on_group_message(group, message("queued fresh question", stranger, [bot.uuid]))
                await asyncio.sleep(0)
            await asyncio.gather(*bots._group_tasks)
            contents = [m["content"] for m in llm.requests[-1]["messages"]]
            assert len(contents) == 2 and contents[-1].endswith("queued fresh question")
            await bots.close()
            # Reopen the database as well as the service, with no in-memory boundary.
            engine = create_sqlite_engine(tmp_path / "alice" / "data" / "chat.db")
            restored = LocalBotService(svc.me, svc.ctx.config, svc.ctx.users, SqliteSessionRepository(engine),
                                      svc.ctx.messages, svc.chat, svc.groups, svc.sink, svc.ctx.ids)
            try:
                trigger = message("after restart", stranger)
                turns = restored._group_turns(group, trigger, bot, svc.ctx.config.ai.bots[0], permission)
                assert all("old question" not in t.content and "late old answer" not in t.content for t in turns)
                other_turns = restored._group_turns(group, trigger, other, svc.ctx.config.ai.bots[1], permission)
                assert any("old question" in t.content for t in other_turns)
            finally:
                await restored.close()
                engine.dispose()
        finally:
            await bots.close()
            await svc.journal.close()


@pytest.mark.parametrize("content", ["/new", "hello @Fake Bot /new", "@Fake Bot /new please",
                                     "@Fake Bot /newer", "@Fake Bot hello"])
def test_reset_requires_exact_addressed_command(content):
    assert group_reset_target(content) is None


def test_version_one_database_gets_context_table(tmp_path):
    from termi_smart_chat.repository import tables

    path = tmp_path / "chat.db"
    engine = create_sqlite_engine(path)
    with engine.begin() as conn:
        tables.group_bot_context.drop(conn)
        conn.exec_driver_sql("PRAGMA user_version=1")
    engine.dispose()
    engine = create_sqlite_engine(path)
    try:
        assert SqliteSessionRepository(engine).group_bot_context_start(1, 2) == 0
        with engine.connect() as conn:
            assert conn.exec_driver_sql("PRAGMA user_version").scalar_one() == 2
    finally:
        engine.dispose()

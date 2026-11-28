"""点对点联系人删除、Retain 系统通知、静默忽略遗留消息与删后重加测试。"""

import asyncio
from datetime import timedelta
from pathlib import Path

import pytest

from termi_smart_chat.main import build_context
from termi_smart_chat.model.broker import BrokerStatus
from termi_smart_chat.model.events import Notice
from termi_smart_chat.model.exception import DomainError
from termi_smart_chat.model.file_transfer import FileTransfer, TransferDirection, TransferStatus
from termi_smart_chat.model.message import EmptyPayload, EnvelopeType, IncomingMessage, Message, MessageStatus, MessageType
from termi_smart_chat.model.sessions import SessionStatus, SessionType
from termi_smart_chat.model.user_meta import UserType
from termi_smart_chat.service.base import BrokerManager
from termi_smart_chat.service.chat_service import MqttChatService
from termi_smart_chat.service.contact_service import MqttContactService
from termi_smart_chat.service.container import Services
from termi_smart_chat.service.encryption import AesGcmCryptoService
from termi_smart_chat.service.file_operation import MqttFileService, part_path_for
from termi_smart_chat.service.group_service import MqttGroupService
from termi_smart_chat.service.messenger import MqttMessenger
from termi_smart_chat.service.presence_service import MqttPresenceService
from termi_smart_chat.service.receive_journal import SqliteReceiveJournal
from termi_smart_chat.util.id_generator import new_message_uuid, new_uuid4
from termi_smart_chat.util.time import utc_now
from termi_smart_chat.util.topics import (
    contact_control_subscription, contact_control_topic, contact_control_topic_of_inbox, direct_session_uuid,
    inbox_topic, is_contact_control_topic, is_retain_allowed, presence_topic_of_inbox, sender_uuid_of_contact_control,
)
from tests.support import CollectSink, OFFLINE_CONFIG


def _mqtt_topic_matches(pattern: str, topic: str) -> bool:
    p_parts = pattern.split("/")
    t_parts = topic.split("/")
    if len(p_parts) != len(t_parts):
        return False
    return all(p == "+" or p == t for p, t in zip(p_parts, t_parts))


class FakeBrokerBus:
    """模拟支持 QoS1、单层通配符 `+` 与 Retain 语义的内存 MQTT Broker。"""

    def __init__(self) -> None:
        self.clients: list["FakeBrokerClient"] = []
        self.retained: dict[str, bytes] = {}
        self.published: list[tuple[str, bytes, bool]] = []
        self._mid = 0

    def next_mid(self) -> int:
        self._mid += 1
        return self._mid

    def publish(self, sender: "FakeBrokerClient", broker: str, topic: str, payload: bytes, retain: bool) -> None:
        if retain and not is_retain_allowed(topic):
            raise ValueError(f"retain disallowed on {topic}")
        self.published.append((topic, payload, retain))
        if retain:
            if payload:
                self.retained[topic] = payload
            else:
                self.retained.pop(topic, None)
        for client in self.clients:
            if client is sender or not client.online:
                continue
            if any(_mqtt_topic_matches(sub, topic) for sub in client.subscriptions):
                client.enqueue(broker, topic, payload, retain=False)

    def deliver_retained(self, client: "FakeBrokerClient", broker: str, pattern: str) -> None:
        if not client.online:
            return
        for topic, payload in list(self.retained.items()):
            if _mqtt_topic_matches(pattern, topic):
                client.enqueue(broker, topic, payload, retain=True)


class FakeBrokerClient(BrokerManager):

    def __init__(self, bus: FakeBrokerBus, broker_name: str = "local", endpoint: str = "127.0.0.1:1883") -> None:
        self.bus = bus
        self.broker_name = broker_name
        self.endpoint = endpoint
        self.online = True
        self.subscriptions: set[str] = set()
        self.queue: asyncio.Queue[IncomingMessage] = asyncio.Queue()
        self._listeners = []
        self.bus.clients.append(self)

    def enqueue(self, broker: str, topic: str, payload: bytes, *, retain: bool) -> None:
        self.queue.put_nowait(IncomingMessage(
            broker=broker, endpoint=self.endpoint, generation=1, mid=self.bus.next_mid(),
            qos=1, topic=topic, payload=payload, retain=retain, received_at=utc_now(),
        ))

    async def start(self, user) -> None:
        self.online = True

    async def stop(self) -> None:
        self.online = False

    async def publish(self, broker: str, topic: str, payload: bytes, *, qos: int | None = None,
                      retain: bool = False) -> None:
        if not self.online:
            raise DomainError("error.broker_unavailable", broker=broker)
        self.bus.publish(self, broker, topic, payload, retain)

    async def subscribe(self, broker: str, topics: list[str]) -> None:
        for topic in topics:
            self.subscriptions.add(topic)
            self.bus.deliver_retained(self, broker, topic)

    async def unsubscribe(self, broker: str, topics: list[str]) -> None:
        for topic in topics:
            self.subscriptions.discard(topic)

    def status(self) -> dict[str, BrokerStatus]:
        return {
            self.broker_name: BrokerStatus(
                name=self.broker_name, endpoint=self.endpoint, enabled=True, connected=self.online,
            )
        }

    def is_connected(self, broker: str | None) -> bool:
        return self.online and broker == self.broker_name

    def max_packet_size(self, broker: str) -> int:
        return 64 * 1024

    async def incoming(self):
        while True:
            yield await self.queue.get()

    async def acknowledge(self, incoming: IncomingMessage) -> None:
        return None

    def add_connect_listener(self, listener) -> None:
        self._listeners.append(listener)


def make_wired_client(tmp_path: Path, name: str, bus: FakeBrokerBus) -> tuple[Services, FakeBrokerClient, CollectSink]:
    home = tmp_path / name
    (home / "config").mkdir(parents=True)
    (home / "config" / "config.yaml").write_text(OFFLINE_CONFIG, encoding="utf-8")
    ctx = build_context(home)
    me = ctx.auth.register(name, f"secret-{name}")
    identity = ctx.auth.identity()
    crypto = AesGcmCryptoService(identity)
    sink = CollectSink()
    broker = FakeBrokerClient(bus)
    journal = SqliteReceiveJournal(ctx.paths.journal_file, ctx.paths.tmp_dir, me.uuid, timedelta(days=7))
    messenger = MqttMessenger(me, identity, ctx.config, broker, crypto, ctx.keystore)
    presence = MqttPresenceService(me, ctx.config, broker, ctx.users, ctx.sessions, sink)
    chat = MqttChatService(me, ctx.config, ctx.users, ctx.sessions, ctx.messages, crypto, ctx.keystore, broker,
                           journal, messenger, presence, sink, ctx.ids)
    files = MqttFileService(me, ctx.config, ctx.paths.file_dir, ctx.users, ctx.sessions, ctx.messages, ctx.transfers,
                            broker, messenger, chat, sink, ctx.ids)
    contacts = MqttContactService(me, ctx.config, ctx.users, ctx.sessions, ctx.keystore, crypto, broker, messenger,
                                  chat, presence, files, sink, ctx.ids)
    groups = MqttGroupService(me, ctx.config, ctx.users, ctx.sessions, ctx.keystore, crypto, messenger, broker, chat,
                              contacts, presence, sink, ctx.ids)
    for handler in (contacts, groups, files):
        chat.add_handler(handler)
    svc = Services(ctx=ctx, me=me, identity=identity, sink=sink, broker=broker, journal=journal, crypto=crypto,
                   presence=presence, chat=chat, contacts=contacts, groups=groups, files=files, bots=None)
    return svc, broker, sink


async def drain(svc: Services, broker: FakeBrokerClient) -> int:
    count = 0
    while not broker.queue.empty():
        incoming = broker.queue.get_nowait()
        await svc.chat._on_incoming(incoming)
        count += 1
    return count


async def connect_and_befriend(alice: Services, ab: FakeBrokerClient, bob: Services, bb: FakeBrokerClient,
                               psk: bytes | None = None):
    for svc, b in ((alice, ab), (bob, bb)):
        cfg = svc.ctx.config.broker("local")
        await b.subscribe("local", [
            inbox_topic(cfg.topic_prefix, svc.me.uuid),
            contact_control_subscription(cfg.topic_prefix, svc.me.uuid),
        ])
    bob_invite = bob.contacts.my_invite("local")
    bob_on_alice = await alice.contacts.request_contact(bob_invite)
    await drain(bob, bb)
    reqs = bob.chat.list_pending()
    assert len(reqs) == 1
    alice_on_bob = await bob.contacts.accept_contact(reqs[0].request_uuid)
    await drain(alice, ab)
    if psk is not None:
        a_sess = alice.chat.get_or_create_direct(bob_on_alice)
        b_sess = bob.chat.get_or_create_direct(alice_on_bob)
        await alice.chat.set_psk(a_sess.id, psk)
        await bob.chat.set_psk(b_sess.id, psk)
        await drain(alice, ab)
        await drain(bob, bb)
        await drain(alice, ab)
    return bob_on_alice, alice_on_bob


def test_contact_control_topics_and_retain_whitelist():
    t_ctrl = contact_control_topic("tsc", "bob123", "alice456")
    assert t_ctrl == "tsc/u/bob123/contact/alice456"
    assert contact_control_topic_of_inbox("tsc/u/bob123/inbox", "alice456") == t_ctrl
    assert contact_control_subscription("tsc", "bob123") == "tsc/u/bob123/contact/+"
    assert sender_uuid_of_contact_control(t_ctrl, "tsc", "bob123") == "alice456"
    assert sender_uuid_of_contact_control(t_ctrl, "tsc", "other") is None
    assert sender_uuid_of_contact_control("tsc/u/bob123/contact/+", "tsc", "bob123") is None
    assert sender_uuid_of_contact_control("tsc/u/bob123/contact/a/b", "tsc", "bob123") is None

    assert is_contact_control_topic(t_ctrl) is True
    assert is_contact_control_topic("tsc/u/bob123/inbox") is False
    assert is_retain_allowed("tsc/u/bob123/presence") is True
    assert is_retain_allowed("tsc/g/grp1/announcement") is True
    assert is_retain_allowed(t_ctrl) is True
    assert is_retain_allowed("tsc/u/bob123/inbox") is False
    assert is_retain_allowed("tsc/g/grp1/msg") is False
    assert is_retain_allowed("tsc/u/bob123/contact/+") is False


async def test_delete_contact_requires_online_broker(tmp_path):
    bus = FakeBrokerBus()
    alice, ab, _ = make_wired_client(tmp_path, "alice", bus)
    bob, bb, _ = make_wired_client(tmp_path, "bob", bus)
    bob_on_alice, _ = await connect_and_befriend(alice, ab, bob, bb, psk=b"\x11" * 32)
    sess = alice.chat.get_or_create_direct(bob_on_alice)
    await alice.chat.send_text(sess.id, "before offline")

    ab.online = False
    with pytest.raises(DomainError) as exc:
        await alice.contacts.delete_contact(bob_on_alice.id)
    assert exc.value.error_code == "error.delete_contact_offline"
    assert alice.ctx.users.get(bob_on_alice.id).type == UserType.CONTACT
    assert alice.ctx.sessions.get(sess.id) is not None
    assert alice.ctx.keystore.get_psk(sess.uuid) == b"\x11" * 32
    assert bus.retained == {}


async def test_online_delete_retain_delivery_cleanup_and_silent_ignore(tmp_path):
    bus = FakeBrokerBus()
    alice, ab, a_sink = make_wired_client(tmp_path, "alice", bus)
    bob, bb, b_sink = make_wired_client(tmp_path, "bob", bus)
    psk = b"\x22" * 32
    bob_on_alice, alice_on_bob = await connect_and_befriend(alice, ab, bob, bb, psk=psk)
    a_sess = alice.chat.get_or_create_direct(bob_on_alice)
    b_sess = bob.chat.get_or_create_direct(alice_on_bob)
    await alice.chat.send_text(a_sess.id, "hello bob")
    await drain(bob, bb)

    # Bob 离线，Alice 删除 Bob。
    bb.online = False
    await alice.contacts.delete_contact(bob_on_alice.id)

    ctrl_topic = contact_control_topic("tsc", bob.me.uuid, alice.me.uuid)
    assert ctrl_topic in bus.retained
    assert alice.contacts.list_contacts() == []
    assert alice.ctx.users.get(bob_on_alice.id).type == UserType.PEER
    assert alice.ctx.sessions.get_by_uuid(a_sess.uuid) is None
    assert alice.ctx.keystore.get_psk(a_sess.uuid) is None
    assert presence_topic_of_inbox(bob_on_alice.inbox_topic) not in ab.subscriptions

    # 模拟 Bob 尚未收到删除通知、仍使用旧 PSK 给 Alice 发送普通文本与 PING 到 Alice inbox。
    a_sink.events.clear()
    bb.online = True
    await bob.chat.send_text(b_sess.id, "are you still there?")
    await bob.chat._send_probe(b_sess, EnvelopeType.PING)
    await bob.chat._send_psk_off(b_sess)
    assert await drain(alice, ab) == 3

    # Alice 必须在解密前全部静默忽略：无解密失败报错、无重建会话、无入库消息。
    assert alice.ctx.sessions.get_by_uuid(a_sess.uuid) is None
    assert not any(isinstance(e, Notice) and e.key == "error.decrypt_failed" for e in a_sink.events)

    # Bob 重新上线并订阅 contact/+，消费 retain 删除消息并清除 Broker 上的 retain。
    b_sink.events.clear()
    await bb.subscribe("local", [contact_control_subscription("tsc", bob.me.uuid)])
    assert await drain(bob, bb) >= 1

    assert ctrl_topic not in bus.retained
    assert bob.contacts.list_contacts() == []
    assert bob.ctx.users.get(alice_on_bob.id).type == UserType.PEER
    assert bob.ctx.keystore.get_psk(b_sess.uuid) is None
    updated_b_sess = bob.ctx.sessions.get(b_sess.id)
    assert updated_b_sess is not None and updated_b_sess.status == SessionStatus.LEFT
    assert updated_b_sess.psk_enabled is False
    assert presence_topic_of_inbox(alice_on_bob.inbox_topic) not in bb.subscriptions
    assert any(isinstance(e, Notice) and e.key == "notice.contact_deleted_by_peer" for e in b_sink.events)
    assert any("contact_deleted_by_peer" in m.content for m in bob.chat.list_messages(b_sess.id))

    # Bob 端无法继续发送消息，且可以手动删除本地只读会话。
    with pytest.raises(DomainError):
        await bob.chat.send_text(b_sess.id, "should fail")
    bob.contacts.delete_local_direct_session(b_sess.id)
    assert bob.ctx.sessions.get(b_sess.id) is None


async def test_offline_retained_delete_survives_beyond_session_expiry(tmp_path):
    bus = FakeBrokerBus()
    alice, ab, _ = make_wired_client(tmp_path, "alice", bus)
    bob, bb, _ = make_wired_client(tmp_path, "bob", bus)
    bob_on_alice, alice_on_bob = await connect_and_befriend(alice, ab, bob, bb, psk=b"\x33" * 32)

    bb.online = False
    old_time = utc_now() - timedelta(days=14)
    await alice.contacts._messenger.send_direct(
        bob_on_alice, EnvelopeType.CONTACT_DELETE, EmptyPayload(), sent_at=old_time,
    )
    ctrl_topic = contact_control_topic("tsc", bob.me.uuid, alice.me.uuid)
    assert ctrl_topic in bus.retained

    # 14 天后 Bob 上线仍可正常消费 retain 删除消息（不被 stale 过期拦截）。
    bb.online = True
    await bb.subscribe("local", [contact_control_subscription("tsc", bob.me.uuid)])
    await drain(bob, bb)
    assert ctrl_topic not in bus.retained
    assert bob.ctx.users.get(alice_on_bob.id).type == UserType.PEER


async def test_shared_active_group_preserves_presence_until_group_ends(tmp_path):
    bus = FakeBrokerBus()
    alice, ab, _ = make_wired_client(tmp_path, "alice", bus)
    bob, bb, _ = make_wired_client(tmp_path, "bob", bus)
    bob_on_alice, alice_on_bob = await connect_and_befriend(alice, ab, bob, bb)

    group = await alice.groups.create("local", "Shared Team", None)
    await alice.groups.invite(group.id, bob_on_alice.id)
    await drain(bob, bb)
    bob_pres = presence_topic_of_inbox(bob_on_alice.inbox_topic)
    assert bob_pres in ab.subscriptions

    # 仍有共同活跃群聊时，删除联系人保留 Bob 的 presence 订阅，且群聊仍可正常通信。
    await alice.contacts.delete_contact(bob_on_alice.id)
    await drain(bob, bb)
    assert alice.ctx.users.get(bob_on_alice.id).type == UserType.PEER
    assert bob_pres in ab.subscriptions

    # 解散共同群聊后，立刻退订 Bob 的 presence，且重启 watch_all 也不再重新订阅。
    await alice.groups.leave(group.id)
    assert bob_pres not in ab.subscriptions
    await alice.presence.watch_all()
    assert bob_pres not in ab.subscriptions


async def test_readd_contact_all_scenarios(tmp_path):
    bus = FakeBrokerBus()
    alice, ab, _ = make_wired_client(tmp_path, "alice", bus)
    bob, bb, _ = make_wired_client(tmp_path, "bob", bus)
    bob_on_alice, alice_on_bob = await connect_and_befriend(alice, ab, bob, bb, psk=b"\x44" * 32)

    # 场景 1：双端完成删除后，Alice 导入邀请重加 -> 进入 Bob 待处理列表 -> Bob 同意 -> 新 PSK 恢复聊天。
    await alice.contacts.delete_contact(bob_on_alice.id)
    await drain(bob, bb)
    assert bob.ctx.sessions.get_by_uuid(direct_session_uuid(alice.me.uuid, bob.me.uuid)).status == SessionStatus.LEFT

    await alice.contacts.request_contact(bob.contacts.my_invite("local"))
    await drain(bob, bb)
    pending = bob.chat.list_pending()
    assert len(pending) == 1
    await bob.contacts.accept_contact(pending[0].request_uuid)
    await drain(alice, ab)

    a_sess = alice.chat.get_or_create_direct(alice.ctx.users.get(bob_on_alice.id))
    b_sess = bob.chat.get_or_create_direct(bob.ctx.users.get(alice_on_bob.id))
    assert a_sess.status == SessionStatus.ACTIVE and b_sess.status == SessionStatus.ACTIVE
    assert a_sess.psk_enabled is False and b_sess.psk_enabled is False
    new_psk = b"\x55" * 32
    await alice.chat.set_psk(a_sess.id, new_psk)
    await bob.chat.set_psk(b_sess.id, new_psk)
    await drain(alice, ab)
    await drain(bob, bb)
    await alice.chat.send_text(a_sess.id, "welcome back")
    await drain(bob, bb)
    assert any(m.content == "welcome back" for m in bob.chat.list_messages(b_sess.id))

    # 场景 2：Alice 再次删除 Bob，Bob 消费后使用一键 readd_contact 重新向 Alice 申请。
    await alice.contacts.delete_contact(bob_on_alice.id)
    await drain(bob, bb)
    await bob.contacts.readd_contact(alice_on_bob.id)
    await drain(alice, ab)
    a_pending = alice.chat.list_pending()
    assert len(a_pending) == 1
    await alice.contacts.accept_contact(a_pending[0].request_uuid)
    await drain(bob, bb)
    assert alice.ctx.users.get(bob_on_alice.id).type == UserType.CONTACT
    assert bob.ctx.users.get(alice_on_bob.id).type == UserType.CONTACT

    # 场景 3：设置 PSK 后 Bob 离线，Alice 删除 Bob 后在 Bob 上线前反悔立即重加。
    psk3 = b"\x66" * 32
    a_sess2 = alice.chat.get_or_create_direct(alice.ctx.users.get(bob_on_alice.id))
    b_sess2 = bob.chat.get_or_create_direct(bob.ctx.users.get(alice_on_bob.id))
    await alice.chat.set_psk(a_sess2.id, psk3)
    await bob.chat.set_psk(b_sess2.id, psk3)
    await drain(alice, ab)
    await drain(bob, bb)

    bb.online = False
    await alice.contacts.delete_contact(bob_on_alice.id)
    ctrl_topic = contact_control_topic("tsc", bob.me.uuid, alice.me.uuid)
    assert ctrl_topic in bus.retained

    # Bob 仍离线，Alice 反悔重加：应先清除未消费的 retain 删除消息，再发基础密钥加密的 CONTACT_REQUEST。
    await alice.contacts.request_contact(bob.contacts.my_invite("local"))
    assert ctrl_topic not in bus.retained

    # Bob 上线并补收 CONTACT_REQUEST：即便 Bob 仍有旧 PSK 也能正常解密，并自动重置旧 PSK。
    bb.online = True
    await bb.subscribe("local", [contact_control_subscription("tsc", bob.me.uuid)])
    # 手动把刚才 Bob 离线期间漏收的 CONTACT_REQUEST 投递给 Bob（模拟 MQTT 5 持久会话投递 inbox）。
    last_req_topic, last_req_payload, _ = next(
        (t, p, r) for t, p, r in reversed(bus.published) if t == inbox_topic("tsc", bob.me.uuid)
    )
    bb.enqueue("local", last_req_topic, last_req_payload, retain=False)
    await drain(bob, bb)
    await drain(alice, ab)

    assert bob.ctx.users.get(alice_on_bob.id).type == UserType.CONTACT
    b_sess3 = bob.ctx.sessions.get(b_sess2.id)
    assert b_sess3.status == SessionStatus.ACTIVE and b_sess3.psk_enabled is False
    assert bob.ctx.keystore.get_psk(b_sess3.uuid) is None


async def test_delete_contact_cancels_active_file_transfer(tmp_path):
    bus = FakeBrokerBus()
    alice, ab, _ = make_wired_client(tmp_path, "alice", bus)
    bob, bb, _ = make_wired_client(tmp_path, "bob", bus)
    bob_on_alice, _ = await connect_and_befriend(alice, ab, bob, bb)
    sess = alice.chat.get_or_create_direct(bob_on_alice)

    now = utc_now()
    final_path = alice.ctx.paths.file_dir / "pending.bin"
    part = part_path_for(final_path)
    part.parent.mkdir(parents=True, exist_ok=True)
    part.write_bytes(b"partial")
    msg = Message(
        id=alice.ctx.ids.next_id(), uuid=new_message_uuid(), session_id=sess.id,
        sender_user_id=bob_on_alice.id, type=MessageType.FILE, content="pending.bin",
        status=MessageStatus.RECEIVED, sent_at=now, received_at=now, created_at=now, updated_at=now,
    )
    alice.ctx.messages.add(msg)
    alice.ctx.transfers.save(FileTransfer(
        id=alice.ctx.ids.next_id(), uuid=new_uuid4(), message_id=msg.id,
        direction=TransferDirection.RECEIVE, file_name="pending.bin", size_bytes=1024, sha256="aa",
        chunk_size=512, chunk_count=2, done_chunks=1, local_path=str(final_path),
        status=TransferStatus.RECEIVING, created_at=now, updated_at=now,
    ))

    await alice.contacts.delete_contact(bob_on_alice.id)
    assert not part.exists()
    assert alice.ctx.sessions.get(sess.id) is None

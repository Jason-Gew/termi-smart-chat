import asyncio
import queue
import socket
import ssl
import threading
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass, field
from datetime import datetime, timedelta

import paho.mqtt.client as mqtt
from loguru import logger
from paho.mqtt.packettypes import PacketTypes
from paho.mqtt.properties import Properties
from paho.mqtt.subscribeoptions import SubscribeOptions

from termi_smart_chat.config.app_config import AppConfig
from termi_smart_chat.config.mqtt_config import BrokerConfig, Transport
from termi_smart_chat.model.broker import BrokerStatus
from termi_smart_chat.model.constant import (
    MQTT_ACK_TIMEOUT,
    MQTT_DEFAULT_MAX_PACKET,
    MQTT_HANDOFF_MAX,
    MQTT_QUEUE_MAX_BYTES,
    MQTT_QUEUE_MAX_ITEMS,
    MQTT_STOP_JOIN_SECONDS,
    MQTT_SUBSCRIBE_QOS,
)
from termi_smart_chat.model.events import BrokerStatusChanged
from termi_smart_chat.model.exception import BrokerRejected, BrokerUnavailable, SubscribeError
from termi_smart_chat.model.message import CLIENT_MAX_PACKET, MAX_ENVELOPE_BYTES, IncomingMessage
from termi_smart_chat.model.user_meta import User
from termi_smart_chat.service.base import BrokerManager, CryptoService, EventSink, ack_rejection
from termi_smart_chat.service.presence_service import build_presence_payload
from termi_smart_chat.util.id_generator import compact_uuid
from termi_smart_chat.util.logging import sanitize
from termi_smart_chat.util.time import utc_now
from termi_smart_chat.util.topics import is_retain_allowed, presence_topic


def _build_tls_context(cfg: BrokerConfig) -> ssl.SSLContext:
    """Build an explicit TLS >= 1.2 (preferring TLS 1.3) client SSLContext with optional mTLS."""
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    ctx.minimum_version = (
        ssl.TLSVersion.TLSv1_3 if cfg.tls_min_version == "1.3" else ssl.TLSVersion.TLSv1_2
    )
    ctx.maximum_version = ssl.TLSVersion.MAXIMUM_SUPPORTED
    ctx.verify_mode = ssl.CERT_REQUIRED
    ctx.check_hostname = True
    if cfg.ca_certs:
        ctx.load_verify_locations(cafile=cfg.ca_certs)
    else:
        ctx.load_default_certs()
    if cfg.client_cert and cfg.client_key:
        pwd = cfg.client_key_password.get_secret_value() if cfg.client_key_password is not None else None
        ctx.load_cert_chain(certfile=cfg.client_cert, keyfile=cfg.client_key, password=pwd)
    return ctx


@dataclass
class _Conn:
    cfg: BrokerConfig
    client: mqtt.Client | None = None
    connected: bool = False
    generation: int = 0
    presence_gen: int = 0
    last_error: str | None = None
    next_retry_at: datetime | None = None
    retry_delay: int = 1
    max_packet: int = MQTT_DEFAULT_MAX_PACKET
    desired: set[str] = field(default_factory=set)
    client_id: str = ""
    lock: threading.Lock = field(default_factory=threading.Lock)
    pending: dict[int, asyncio.Future] = field(default_factory=dict)
    early: dict[int, object] = field(default_factory=dict)
    ignored: set[int] = field(default_factory=set)


class PahoBrokerManager(BrokerManager):

    def __init__(self, config: AppConfig, sink: EventSink, *, crypto: CryptoService | None = None) -> None:
        self._config = config
        self._sink = sink
        self._crypto = crypto
        self._conns: dict[str, _Conn] = {b.name: _Conn(cfg=b) for b in config.brokers}
        self._loop: asyncio.AbstractEventLoop | None = None
        self._queue: asyncio.Queue[IncomingMessage] | None = None
        self._handoff: queue.Queue[IncomingMessage | None] = queue.Queue(maxsize=MQTT_HANDOFF_MAX)
        self._pump: threading.Thread | None = None
        self._queued_bytes = 0
        self._bytes_cond = threading.Condition()
        self._stopping = False
        self._listeners: list[Callable[[str], Awaitable[None]]] = []

    # ---------------------------------------------------------------- lifecycle

    async def start(self, user: User) -> None:
        self._loop = asyncio.get_running_loop()
        self._queue = asyncio.Queue(maxsize=MQTT_QUEUE_MAX_ITEMS)
        self._handoff = queue.Queue(maxsize=MQTT_HANDOFF_MAX)
        self._queued_bytes = 0
        self._stopping = False
        self._ensure_pump()
        for conn in self._conns.values():
            if conn.cfg.enabled:
                self._start_conn(conn, user)
        self._emit_status()

    def _ensure_pump(self) -> None:
        if self._pump is not None and self._pump.is_alive():
            return
        pump = threading.Thread(target=self._pump_incoming, name="mqtt-incoming", daemon=True)
        self._pump = pump
        pump.start()

    def _start_conn(self, conn: _Conn, user: User) -> None:
        cfg = conn.cfg
        client_id = cfg.client_id or f"tsc-{compact_uuid(user.uuid)}"
        conn.client_id = client_id
        client = mqtt.Client(
            mqtt.CallbackAPIVersion.VERSION2,
            client_id=client_id,
            protocol=mqtt.MQTTv5,
            transport="websockets" if cfg.transport == Transport.WEBSOCKETS else "tcp",
            manual_ack=True,
        )
        if cfg.transport == Transport.WEBSOCKETS:
            client.ws_set_options(path=cfg.ws_path)
        if cfg.tls:
            client.tls_set_context(_build_tls_context(cfg))
        if cfg.username is not None and cfg.password is not None:
            client.username_pw_set(cfg.username, cfg.password.get_secret_value())
        conn.presence_gen = max(conn.presence_gen + 1, int(time.time() * 1000))
        now = utc_now()
        lwt_exp = now + timedelta(hours=max(cfg.session_expiry_hours, 24) + 24)
        will_payload = build_presence_payload(
            user.uuid,
            "exit",
            topic_prefix=cfg.topic_prefix,
            gen=conn.presence_gen,
            seq=0,
            at=now,
            exp=lwt_exp,
            lwt=True,
            crypto=self._crypto,
        )
        client.will_set(presence_topic(cfg.topic_prefix, user.uuid), will_payload, qos=1, retain=False)
        client.reconnect_delay_set(1, 60)
        client.on_connect = lambda c, u, f, rc, p: self._on_connect(conn, f, rc, p)
        client.on_connect_fail = lambda c, u: self._on_connect_fail(conn)
        client.on_disconnect = lambda c, u, f, rc, p: self._on_disconnect(conn, f, rc, p)
        client.on_message = lambda c, u, msg: self._on_message(conn, msg)
        client.on_publish = lambda c, u, mid, rc, p: self._resolve(conn, mid, rc)
        client.on_subscribe = lambda c, u, mid, rcs, p: self._resolve(conn, mid, rcs)
        client.on_unsubscribe = lambda c, u, mid, rcs, p: self._resolve(conn, mid, rcs)
        props = Properties(PacketTypes.CONNECT)
        props.SessionExpiryInterval = cfg.session_expiry_hours * 3600
        props.MaximumPacketSize = CLIENT_MAX_PACKET
        props.ReceiveMaximum = cfg.receive_maximum
        conn.client = client
        logger.info("connecting broker {} ({})", cfg.name, cfg.endpoint)
        client.connect_async(cfg.host, cfg.port, cfg.keepalive_seconds, clean_start=False, properties=props)
        client.loop_start()

    async def stop(self) -> None:
        self._stopping = True
        with self._bytes_cond:
            self._bytes_cond.notify_all()
        try:
            self._handoff.put_nowait(None)
        except queue.Full:
            pass
        pump = self._pump
        if pump is not None:
            await asyncio.to_thread(pump.join, MQTT_STOP_JOIN_SECONDS)
        for conn in self._conns.values():
            client = conn.client
            conn.client = None
            conn.connected = False
            if client is not None:
                await asyncio.to_thread(_release_client, client)

    def add_connect_listener(self, listener: Callable[[str], Awaitable[None]]) -> None:
        self._listeners.append(listener)

    # -------------------------------- paho callbacks (network thread) --------------------------------#

    def _on_connect(self, conn: _Conn, flags, reason_code, properties) -> None:
        if reason_code.is_failure:
            conn.last_error = sanitize(reason_code)
            logger.error("broker {} refused connection: {}", conn.cfg.name, conn.last_error)
            self._schedule_retry(conn)
            self._call_soon(self._emit_status)
            return
        max_packet = _prop(properties, "MaximumPacketSize")
        receive_max = _prop(properties, "ReceiveMaximum")
        server_keepalive = _prop(properties, "ServerKeepAlive")
        with conn.lock:
            conn.connected = True
            conn.generation += 1
            conn.last_error = None
            conn.next_retry_at = None
            conn.retry_delay = 1
            conn.max_packet = (
                max_packet
                if isinstance(max_packet, int) and not isinstance(max_packet, bool) and max_packet > 0
                else MQTT_DEFAULT_MAX_PACKET
            )
            topics = sorted(conn.desired)
        logger.info(
            "broker {} connected (generation {}, client_id {}, session_present {}, max packet {}, "
            "receive max {}, server keepalive {})",
            conn.cfg.name, conn.generation, conn.client_id, getattr(flags, "session_present", None),
            conn.max_packet, receive_max, server_keepalive,
        )
        if topics and conn.client is not None:
            rc, mid = conn.client.subscribe([(t, SubscribeOptions(qos=MQTT_SUBSCRIBE_QOS, noLocal=True)) for t in topics])
            if mid is not None:
                with conn.lock:
                    conn.ignored.add(mid)
        self._call_soon(self._emit_status)
        self._call_soon(self._notify_connected, conn.cfg.name)

    def _on_connect_fail(self, conn: _Conn) -> None:
        conn.last_error = "connect failed"
        self._schedule_retry(conn)
        logger.error("broker {} connect failed", conn.cfg.name)
        self._call_soon(self._emit_status)

    def _on_disconnect(self, conn: _Conn, flags, reason_code, properties) -> None:
        with conn.lock:
            conn.connected = False
            pending = list(conn.pending.values())
            conn.pending.clear()
            conn.early.clear()
            conn.ignored.clear()
        if reason_code is not None and reason_code.is_failure:
            conn.last_error = sanitize(reason_code)
        if not self._stopping:
            self._schedule_retry(conn)
            failed = reason_code is not None and reason_code.is_failure
            msg = "broker {} disconnected: from_server={} client_id={} reason={} code={} reason_string={}"
            args = (
                conn.cfg.name, getattr(flags, "is_disconnect_packet_from_server", None), conn.client_id,
                sanitize(reason_code), getattr(reason_code, "value", None), _prop(properties, "ReasonString"),
            )
            if failed:
                logger.error(msg, *args)
            else:
                logger.warning(msg, *args)
        for fut in pending:
            self._call_soon(_fail_future, fut, BrokerUnavailable(conn.cfg.name))
        self._call_soon(self._emit_status)

    @staticmethod
    def _schedule_retry(conn: _Conn) -> None:
        conn.next_retry_at = utc_now() + timedelta(seconds=conn.retry_delay)
        conn.retry_delay = min(conn.retry_delay * 2, 60)

    def _on_message(self, conn: _Conn, msg: mqtt.MQTTMessage) -> None:
        # Paho 在回调期间持有 _in_callback_mutex。这里一旦等待事件循环，网络线程就发不出断开和 PUBACK，
        # loop_stop 又会无超时地 join 这根线程，Ctrl+Q 会停在退出上。
        client = conn.client
        if client is None:
            return
        payload = bytes(msg.payload)

        if len(payload) > MAX_ENVELOPE_BYTES:
            logger.warning("drop oversized message on {} ({} bytes)", conn.cfg.name, len(payload))
            if msg.qos > 0:
                client.ack(msg.mid, msg.qos)
            return

        item = IncomingMessage(
            broker=conn.cfg.name, endpoint=conn.cfg.endpoint, generation=conn.generation, mid=msg.mid,
            qos=msg.qos, topic=msg.topic, payload=payload, retain=bool(msg.retain), received_at=utc_now(),
        )
        try:
            self._handoff.put_nowait(item)
        except queue.Full:
            # 不确认，Broker 的 Receive Maximum 窗口就停在这里，不会继续塞入新的 QoS 1 报文。
            logger.warning("incoming queue full on {}, message left unacked", conn.cfg.name)

    def _pump_incoming(self) -> None:
        while not self._stopping:
            try:
                item = self._handoff.get(timeout=0.5)
            except queue.Empty:
                continue
            if item is None or self._stopping:
                return
            if not self._deliver(item):
                return

    def _deliver(self, item: IncomingMessage) -> bool:
        loop, dest = self._loop, self._queue
        if loop is None or dest is None or loop.is_closed():
            return False
        while not self._stopping:
            with self._bytes_cond:
                waiting = self._queued_bytes + len(item.payload) > MQTT_QUEUE_MAX_BYTES and self._queued_bytes > 0
                if not waiting:
                    break
                self._bytes_cond.wait(timeout=0.5)
        if self._stopping:
            return False
        try:
            fut = asyncio.run_coroutine_threadsafe(self._put_counted(dest, item), loop)
        except RuntimeError:
            return False
        while not self._stopping:
            try:
                fut.result(timeout=0.5)
                return True
            except TimeoutError:
                continue
            except Exception as e:  # noqa: BLE001 - delivery must not kill the pump
                logger.warning("incoming delivery failed: {}", sanitize(e))
                return False
        fut.cancel()
        return False

    async def _put_counted(self, dest: asyncio.Queue[IncomingMessage], item: IncomingMessage) -> None:
        with self._bytes_cond:
            self._queued_bytes += len(item.payload)
        await dest.put(item)

    def _resolve(self, conn: _Conn, mid: int, value: object) -> None:
        with conn.lock:
            if mid in conn.ignored:
                conn.ignored.discard(mid)
                if isinstance(value, list) and any(rc.is_failure for rc in value):
                    logger.error("broker {} resubscribe partially failed: {}", conn.cfg.name, sanitize(value))
                return
            fut = conn.pending.pop(mid, None)
            if fut is None:
                conn.early[mid] = value
                return
        self._call_soon(_set_future, fut, value)

    def _call_soon(self, fn, *args) -> None:
        loop = self._loop
        if loop is not None and not loop.is_closed():
            loop.call_soon_threadsafe(fn, *args)

    # ---------------------------------------------------------------- event loop side

    def _emit_status(self) -> None:
        self._sink.emit(BrokerStatusChanged(statuses=self.status()))

    def _notify_connected(self, broker: str) -> None:
        for listener in self._listeners:
            asyncio.ensure_future(_guard(listener(broker), broker))

    async def _await_mid(self, conn: _Conn, mid: int) -> object:
        assert self._loop is not None
        fut = self._loop.create_future()
        with conn.lock:
            if mid in conn.early:
                fut.set_result(conn.early.pop(mid))
            else:
                conn.pending[mid] = fut
        try:
            return await asyncio.wait_for(fut, MQTT_ACK_TIMEOUT)
        except TimeoutError:
            with conn.lock:
                conn.pending.pop(mid, None)
            raise BrokerUnavailable(conn.cfg.name) from None

    def _conn(self, broker: str) -> _Conn:
        conn = self._conns.get(broker)
        if conn is None or not conn.cfg.enabled:
            raise BrokerUnavailable(broker)
        return conn

    async def publish(self, broker: str, topic: str, payload: bytes, *, qos: int | None = None,
                      retain: bool = False) -> None:
        conn = self._conn(broker)
        if retain and not is_retain_allowed(topic):
            raise ValueError("retain is only allowed for presence, announcement, and contact control")
        client = conn.client
        if client is None or not conn.connected:
            raise BrokerUnavailable(broker)
        if len(payload) > conn.max_packet:
            raise ValueError(f"payload too large for broker {broker}")
        info = client.publish(topic, payload, qos=conn.cfg.qos if qos is None else qos, retain=retain)
        if info.rc != mqtt.MQTT_ERR_SUCCESS:
            logger.error("broker {} publish not sent: {}", broker, sanitize(info.rc))
            raise BrokerUnavailable(broker)
        try:
            rc = await self._await_mid(conn, info.mid)
        except BrokerUnavailable:
            logger.error("broker {} publish timed out", broker)
            raise BrokerRejected(broker, "timeout", retryable=True) from None
        rejected = ack_rejection(broker, rc)
        if rejected is not None:
            logger.error("broker {} publish failed: {} ({})", broker, sanitize(rejected.reason), rejected.code)
            raise rejected

    async def subscribe(self, broker: str, topics: list[str]) -> None:
        conn = self._conn(broker)
        if not topics:
            return
        with conn.lock:
            conn.desired.update(topics)
        client = conn.client
        if client is None or not conn.connected:
            return
        rc, mid = client.subscribe([(t, SubscribeOptions(qos=MQTT_SUBSCRIBE_QOS, noLocal=True)) for t in topics])
        if rc != mqtt.MQTT_ERR_SUCCESS or mid is None:
            raise BrokerUnavailable(broker)
        codes = await self._await_mid(conn, mid)
        for topic, code in zip(topics, codes if isinstance(codes, list) else []):
            if code.is_failure:
                with conn.lock:
                    conn.desired.discard(topic)
                raise SubscribeError("error.subscribe_failed", topic=topic, reason=sanitize(code))

    async def unsubscribe(self, broker: str, topics: list[str]) -> None:
        conn = self._conns.get(broker)
        if conn is None or not topics:
            return
        with conn.lock:
            conn.desired.difference_update(topics)
        client = conn.client
        if client is None or not conn.connected:
            return
        rc, mid = client.unsubscribe(topics)
        if rc == mqtt.MQTT_ERR_SUCCESS and mid is not None:
            await self._await_mid(conn, mid)

    def status(self) -> dict[str, BrokerStatus]:
        return {
            name: BrokerStatus(
                name=name, endpoint=c.cfg.endpoint, enabled=c.cfg.enabled, connected=c.connected,
                generation=c.generation, last_error=c.last_error,
                next_retry_at=None if c.connected else c.next_retry_at,
                max_packet_size=c.max_packet if c.connected else None,
            )
            for name, c in self._conns.items()
        }

    def is_connected(self, broker: str | None) -> bool:
        conn = self._conns.get(broker or "")
        return bool(conn and conn.cfg.enabled and conn.connected)

    def max_packet_size(self, broker: str) -> int:
        return self._conn(broker).max_packet

    def presence_generation(self, broker: str) -> int:
        conn = self._conns.get(broker)
        return conn.presence_gen if conn is not None else 0

    async def incoming(self) -> AsyncIterator[IncomingMessage]:
        assert self._queue is not None, "start() first"
        while True:
            item = await self._queue.get()
            with self._bytes_cond:
                self._queued_bytes -= len(item.payload)
                self._bytes_cond.notify_all()
            yield item

    async def acknowledge(self, incoming: IncomingMessage) -> None:
        if incoming.recovered or incoming.qos == 0:
            return
        conn = self._conns.get(incoming.broker)
        if conn is None or conn.client is None:
            return
        if conn.generation != incoming.generation or not conn.connected:
            logger.debug("skip ack of stale delivery on {}", incoming.broker)
            return
        conn.client.ack(incoming.mid, incoming.qos)


def _prop(properties, name: str):
    if properties is None or not hasattr(properties, name):
        return None
    return getattr(properties, name)


def _call_socket_op(target: object, method: str, *args: object) -> None:
    if target is None:
        return
    try:
        fn = getattr(target, method)
    except AttributeError:
        return
    if callable(fn):
        try:
            fn(*args)
        except OSError:
            pass


def _release_client(client: mqtt.Client) -> None:
    """结束网络线程。paho 的 loop_stop 会一直等到在途 QoS 消息收到 PUBACK，配额卡住时退不出。"""
    client._thread_terminate = True
    pair: object = getattr(client, "_sockpairW", None)
    _call_socket_op(pair, "settimeout", 0.2)
    try:
        client.disconnect()
    except Exception as e:  # noqa: BLE001 - shutdown best effort
        logger.warning("disconnect failed: {}", sanitize(e))
    sock: object = getattr(client, "_sock", None)
    _call_socket_op(sock, "shutdown", socket.SHUT_RDWR)
    _call_socket_op(sock, "close")
    _call_socket_op(pair, "send", b"\x00")
    raw_thread: object = getattr(client, "_thread", None)
    if isinstance(raw_thread, threading.Thread):
        thread: threading.Thread = raw_thread
        if thread is not threading.current_thread():
            thread.join(MQTT_STOP_JOIN_SECONDS)
            if thread.is_alive():
                logger.warning("mqtt network thread still running")


def _set_future(fut: asyncio.Future, value: object) -> None:
    if not fut.done():
        fut.set_result(value)


def _fail_future(fut: asyncio.Future, exc: BaseException) -> None:
    if not fut.done():
        fut.set_exception(exc)


async def _guard(coro: Awaitable[None], broker: str) -> None:
    try:
        await coro
    except Exception as e:  # noqa: BLE001 - listener errors must not break the manager
        logger.error("connect listener for {} failed: {}", broker, sanitize(e))

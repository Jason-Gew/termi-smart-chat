import argparse
import sys
from collections.abc import Iterable
from pathlib import Path

from loguru import logger
from yaml import YAMLError

from termi_smart_chat import __version__
from termi_smart_chat.ai.base import AIProvider
from termi_smart_chat.ai.bot_service import LocalBotService
from termi_smart_chat.ai.openai_chat import create_provider
from termi_smart_chat.ai.tokens import TokenCounter
from termi_smart_chat.config.app_config import PROJECT_ROOT, AppPaths, get_app_paths, load_app_config
from termi_smart_chat.config.bootstrap import config_needs_setup
from termi_smart_chat.config.llm_config import AIConfig, BotConfig
from termi_smart_chat.config.secrets import collect_config_secrets, resolve_config_secrets
from termi_smart_chat.model.constant import BANNER
from termi_smart_chat.model.user_meta import User
from termi_smart_chat.repository.ai_repository import SqliteAIRepository
from termi_smart_chat.repository.journal_tables import create_journal_engine
from termi_smart_chat.repository.migrations import SchemaMigrationError
from termi_smart_chat.repository.sqlite_repository import (
    SqliteFileTransferRepository, SqliteMessageRepository, SqliteSessionRepository, SqliteUserRepository,
    create_sqlite_engine,
)
from termi_smart_chat.service.auth_service import LocalAuthService
from termi_smart_chat.service.base import EventSink
from termi_smart_chat.service.chat_service import MqttChatService
from termi_smart_chat.service.contact_service import MqttContactService
from termi_smart_chat.service.container import AppContext, Services
from termi_smart_chat.service.encryption import AesGcmCryptoService, FileKeyStore
from termi_smart_chat.service.file_operation import MqttFileService
from termi_smart_chat.service.group_service import MqttGroupService
from termi_smart_chat.service.messenger import MqttMessenger
from termi_smart_chat.service.mqtt_service import PahoBrokerManager
from termi_smart_chat.service.presence_service import MqttPresenceService
from termi_smart_chat.service.receive_journal import SqliteReceiveJournal, journal_retention
from termi_smart_chat.util.console_font import apply_console_font
from termi_smart_chat.util.id_generator import Snowflake
from termi_smart_chat.util.lock import InstanceLock, InstanceLockError
from termi_smart_chat.util.logging import setup_bootstrap_logging, setup_logging


def build_context(root: Path) -> AppContext:
    config = load_app_config(root)
    paths = get_app_paths()
    create_journal_engine(paths.journal_file).dispose()
    engine = create_sqlite_engine(paths.db_file)
    users = SqliteUserRepository(engine)
    keystore = FileKeyStore(paths.key_dir)
    ids = Snowflake(0)
    ai_repository = SqliteAIRepository(engine, ids)

    return AppContext(
        config=config, paths=paths, ids=ids, users=users, sessions=SqliteSessionRepository(engine),
        messages=SqliteMessageRepository(engine), transfers=SqliteFileTransferRepository(engine),
        keystore=keystore, auth=LocalAuthService(users, keystore, ids),
        ai_contexts=ai_repository, ai_calls=ai_repository,
    )


def build_services(ctx: AppContext, me: User, sink: EventSink) -> Services:
    config = ctx.config
    missing_secrets: list[str] = []
    if ctx.keystore.is_unlocked():
        config, missing_secrets = resolve_config_secrets(config, ctx.keystore)
        if missing_secrets:
            logger.warning("keystore secrets missing for refs: {}", ", ".join(missing_secrets))
    identity = ctx.auth.identity()
    crypto = AesGcmCryptoService(identity)
    broker = PahoBrokerManager(config, sink, crypto=crypto)
    max_expiry = max((b.session_expiry_hours for b in config.enabled_brokers()), default=168)
    journal = SqliteReceiveJournal(ctx.paths.journal_file, ctx.paths.tmp_dir, me.uuid,
                                   journal_retention(max_expiry))
    messenger = MqttMessenger(me, identity, config, broker, crypto, ctx.keystore)
    presence = MqttPresenceService(me, config, broker, ctx.users, ctx.sessions, sink, crypto=crypto)
    chat = MqttChatService(me, config, ctx.users, ctx.sessions, ctx.messages, crypto, ctx.keystore, broker,
                           journal, messenger, presence, sink, ctx.ids)
    files = MqttFileService(me, config, ctx.paths.file_dir, ctx.users, ctx.sessions, ctx.messages, ctx.transfers,
                            broker, messenger, chat, sink, ctx.ids, crypto=crypto, keystore=ctx.keystore)
    contacts = MqttContactService(me, config, ctx.users, ctx.sessions, ctx.keystore, crypto, broker, messenger,
                                  chat, presence, files, sink, ctx.ids)
    groups = MqttGroupService(me, config, ctx.users, ctx.sessions, ctx.keystore, crypto, messenger, broker, chat,
                              contacts, presence, sink, ctx.ids)
    for handler in (contacts, groups, files):
        chat.add_handler(handler)

    def _provider_factory(bot: BotConfig, ai: AIConfig) -> AIProvider:
        return create_provider(
            bot,
            ai,
            search_config=config.web_search,
            contexts=ctx.ai_contexts,
            calls=ctx.ai_calls,
        )

    bots = LocalBotService(
        me,
        config,
        ctx.users,
        ctx.sessions,
        ctx.messages,
        chat,
        groups,
        sink,
        ctx.ids,
        provider_factory=_provider_factory,
        contexts=ctx.ai_contexts,
        tokens=TokenCounter(ctx.paths.data_dir / "tiktoken_cache"),
    )
    return Services(ctx=ctx, me=me, identity=identity, sink=sink, broker=broker, journal=journal, crypto=crypto,
                    presence=presence, chat=chat, contacts=contacts, groups=groups, files=files, bots=bots,
                    resolved_config=config, missing_secrets=missing_secrets)


def main(argv: list[str] | None = None) -> int:
    setup_bootstrap_logging()
    parser = argparse.ArgumentParser(prog="termi-smart-chat")
    parser.add_argument("--home", type=Path, default=PROJECT_ROOT,
                        help="root directory containing config/, data/, key/, file/ (default: project root)")
    parser.add_argument("--log", action="store_true", help="show in-app runtime logs (F7)")
    parser.add_argument("--setup", action="store_true", help="open interactive TUI setup wizard")
    args = parser.parse_args(argv)
    root: Path = args.home.resolve()
    lock = InstanceLock(AppPaths(root).lock_file)

    try:
        lock.acquire()

    except (InstanceLockError, OSError) as e:
        logger.error("{}", e)
        return 1
    try:
        return run_app(root, args.log, force_setup=args.setup)
    finally:
        lock.release()


def _collect_secrets(ctx: AppContext) -> tuple[str, ...]:
    return collect_config_secrets(ctx.config)


def _stream_is_tty(stream: object) -> bool:
    if stream is None:
        return False
    try:
        isatty = getattr(stream, "isatty")
    except AttributeError:
        return False
    return bool(isatty()) if callable(isatty) else False


def _is_interactive_tty() -> bool:
    return _stream_is_tty(sys.stdin) and _stream_is_tty(sys.stdout)


def _drain_log_queues(sink_ids: Iterable[int]) -> None:
    for sink_id in sink_ids:
        logger.remove(sink_id)
    # loguru.logger.complete() 会同步等待 enqueue=True 写队列排空后再返回 AwaitableCompleter；
    # 当前仅注册同步 sink，无需事件循环 await。
    _ = logger.complete()


def _run_setup_flow(root: Path, show_log: bool) -> int:
    from termi_smart_chat.tui.app import TermiChatApp
    from termi_smart_chat.tui.ui_logging import UiLogBuffer

    ui_sink_holder: list[int] = []

    def _after_setup(ready_ctx: AppContext) -> UiLogBuffer | None:
        console_sink = setup_logging()
        logger.info("{}", BANNER.format(version=__version__))
        logger.remove(console_sink)
        apply_console_font(ready_ctx.config.app.font_size)
        if not show_log:
            return None
        buf = UiLogBuffer(secrets=_collect_secrets(ready_ctx))
        ui_sink_holder.append(buf.install())
        return buf

    app = TermiChatApp(
        None,
        setup_root=root,
        context_builder=build_context,
        services_builder=build_services,
        on_context_ready=_after_setup,
    )
    try:
        app.run()

    finally:
        _drain_log_queues(ui_sink_holder)
    if app.setup_exit_message:
        setup_bootstrap_logging()
        logger.info("{}", app.setup_exit_message)
    return 0


def run_app(root: Path, show_log: bool, *, force_setup: bool = False) -> int:
    paths = AppPaths(root)
    try:
        paths.ensure_directories()
        needs_setup, _ = config_needs_setup(paths.config_file)

    except YAMLError as e:
        logger.error("config error: {}", e)
        return 2

    except OSError as e:
        logger.error("startup filesystem error: {}", e)
        return 2

    if force_setup or (needs_setup and _is_interactive_tty()):
        return _run_setup_flow(root, show_log)

    try:
        ctx = build_context(root)

    except (FileNotFoundError, ValueError, YAMLError) as e:
        logger.error("config error: {}", e)
        return 2

    except SchemaMigrationError as e:
        logger.error("database migration error: {}", e)
        return 2

    except OSError as e:
        logger.error("startup filesystem error: {}", e)
        return 2

    try:
        console_sink = setup_logging()

    except OSError as e:
        setup_bootstrap_logging()
        logger.error("startup logging error: {}", e)
        return 2

    from termi_smart_chat.tui.app import TermiChatApp
    from termi_smart_chat.tui.ui_logging import UiLogBuffer

    log_buffer = UiLogBuffer(secrets=_collect_secrets(ctx)) if show_log else None
    ui_sink = log_buffer.install() if log_buffer is not None else None

    def _services_factory(me: User, sink: EventSink) -> Services:
        return build_services(ctx, me, sink)

    try:
        apply_console_font(ctx.config.app.font_size)
        logger.info("{}", BANNER.format(version=__version__))
        logger.remove(console_sink)
        app = TermiChatApp(ctx, _services_factory, log_buffer=log_buffer)
        app.run()

    finally:
        _drain_log_queues((ui_sink,) if ui_sink is not None else ())

    return 0


if __name__ == "__main__":
    sys.exit(main())


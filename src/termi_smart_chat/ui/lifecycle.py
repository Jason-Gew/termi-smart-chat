"""框架无关的应用启动、登录、KeyStore 密钥落盘/注入与优雅关闭生命周期编排。"""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Mapping

from loguru import logger

from termi_smart_chat import i18n
from termi_smart_chat.config.secrets import PendingSecretStash, collect_config_secrets
from termi_smart_chat.model.user_meta import User
from termi_smart_chat.service.base import EventSink
from termi_smart_chat.service.container import AppContext, Services, ServicesFactory
from termi_smart_chat.util.logging import sanitize


class AppSessionLifecycle:
    """被 Textual TermiChatApp 与未来 PySide6 QtChatApp 共用的会话生命周期管理器。"""

    def __init__(self, ctx: AppContext | None = None) -> None:
        self.ctx: AppContext | None = ctx
        self.pending_secrets = PendingSecretStash()
        self.user: User | None = None
        self.services: Services | None = None
        self._stopping: bool = False

    def attach_context(self, ctx: AppContext) -> None:
        self.ctx = ctx

    def stage_secrets(self, secrets: Mapping[str, str]) -> None:
        self.pending_secrets.stage(secrets)

    def clear_pending_secrets(self) -> None:
        self.pending_secrets.clear()

    def complete_login(
        self,
        user: User,
        factory: ServicesFactory,
        sink: EventSink,
        *,
        on_secrets_resolved: Callable[[tuple[str, ...]], None] | None = None,
    ) -> Services:
        self.user = user
        if self.ctx is not None and not self.pending_secrets.is_empty():
            self.pending_secrets.flush_to(self.ctx.keystore)
        if user.language:
            i18n.load(user.language)
        services = factory(user, sink)
        self.services = services
        if on_secrets_resolved is not None:
            on_secrets_resolved(collect_config_secrets(services.active_config))
        return services

    async def shutdown(self, timeout_seconds: float = 12.0) -> None:
        if self._stopping:
            return
        self._stopping = True
        self.pending_secrets.clear()
        if self.services is not None:
            try:
                await asyncio.wait_for(self.services.stop(), timeout_seconds)
            except TimeoutError:
                logger.warning("services stop timed out")
            except Exception as exc:  # noqa: BLE001 - shutdown best effort
                logger.warning("services stop failed: {}", sanitize(exc))

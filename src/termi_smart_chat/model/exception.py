class AppError(Exception):
    """应用与加解密异常。error_code 对应 i18n 键，message 为当前语言文案。"""

    def __init__(self, error_code: str, **params: object) -> None:
        self.error_code = error_code
        self.params = {k: str(v) for k, v in params.items()}
        super().__init__(error_code)

    @property
    def message(self) -> str:
        from termi_smart_chat.i18n import t
        return t(self.error_code, **self.params)

    def __str__(self) -> str:
        return self.error_code


class DomainError(AppError):
    """可向用户展示的领域异常。"""


class AuthError(DomainError):
    pass


class CryptoError(AppError):
    """验签失败或 AES-GCM 校验失败。不向调用方区分二者。"""


class BrokerUnavailable(DomainError):
    def __init__(self, broker: str | None) -> None:
        super().__init__("error.broker_unavailable", broker=broker or "-")
        self.broker = broker


class BrokerRejected(BrokerUnavailable):
    """这一次发布被 Broker 拒绝，或等待应答超时。retryable 时文件分片可以退避后重试。"""

    def __init__(self, broker: str | None, reason: str, *, code: int | None = None,
                 retryable: bool = False) -> None:
        super().__init__(broker)
        self.reason = reason
        self.code = code
        self.retryable = retryable


class SubscribeError(DomainError):
    pass


class InviteError(DomainError):
    pass

from pathlib import Path

from termi_smart_chat.main import build_context, build_services
from termi_smart_chat.model.events import UiEvent
from termi_smart_chat.service.base import EventSink
from termi_smart_chat.service.container import Services


OFFLINE_CONFIG = """
brokers:
  - name: local
    host: 127.0.0.1
    port: 1883
    tls: false
ai:
  bots: []
"""

PUBLIC_BROKER_CONFIG = """
app:
  language: zh_CN
  max_file_mb: 5
  log_level: INFO
  log_dir: log
presence:
  interval_seconds: 10
  inactive_after_missed: 3
  offline_after_hours: 24
brokers:
  - name: emqx-public
    host: broker.emqx.io
    port: 8883
    tls: true
    topic_prefix: tsc-test
    session_expiry_hours: 1
ai:
  bots: []
"""


class CollectSink(EventSink):
    def __init__(self) -> None:
        self.events: list[UiEvent] = []

    def emit(self, event: UiEvent) -> None:
        self.events.append(event)


def make_client(tmp_path: Path, name: str, config: str = OFFLINE_CONFIG) -> Services:
    home = tmp_path / name
    (home / "config").mkdir(parents=True)
    (home / "config" / "config.yaml").write_text(config, encoding="utf-8")
    ctx = build_context(home)
    me = ctx.auth.register(name, "secret-" + name)
    return build_services(ctx, me, CollectSink())

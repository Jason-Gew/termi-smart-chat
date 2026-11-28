from pathlib import Path

from termi_smart_chat.service.container import Services

from tests.ai.fake_llm import API_KEY
from tests.support import OFFLINE_CONFIG, make_client


def config_with_bots(base_url: str, models: dict[str, str], config: str = OFFLINE_CONFIG) -> str:
    bots = "".join(
        f"""
    - name: {name}
      type: openai_chat
      base_url: {base_url}
      model: {model}
      api_key: {API_KEY}
      system_prompt: Be brief."""
        for name, model in models.items())
    return config.replace("  bots: []", f"  context_messages: 20\n  timeout_seconds: 5\n  bots:{bots}")


def make_services(tmp_path: Path, base_url: str, models: dict[str, str]) -> Services:
    return make_client(tmp_path, "alice", config_with_bots(base_url, models))

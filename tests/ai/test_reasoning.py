import pytest
from pydantic import ValidationError

from termi_smart_chat.ai.reasoning import reasoning_options, reasoning_parameters
from termi_smart_chat.config.llm_config import BotConfig


@pytest.mark.parametrize("model,profile,options", [
    ("deepseek-flash", "deepseek", ("none", "low", "high", "max")),
    ("deepseek-v4-flash", "deepseek", ("none", "low", "high", "max")),
    ("glm-5.3", "glm", ("low", "high", "max")),
    ("z-ai/glm-5.3-flash", "glm", ("low", "high", "max")),
    ("z-ai/glm-unknown", "glm", ()),
    ("qwen4-max", "qwen", ("none", "low", "high", "xhigh")),
    ("gpt-6.1-sol", "openai", ("low", "medium", "high", "xhigh", "max")),
    ("unknown", "generic", ()),
])
def test_model_capabilities_and_validation(model, profile, options):
    assert reasoning_options(model, profile) == options
    raw = dict(name="bot", type="openai_chat", model=model, compatibility=profile,
               api_key="fake", base_url="https://example.test")
    assert BotConfig(**raw).reasoning_effort is None
    for effort in options:
        bot = BotConfig(**raw, reasoning_effort=effort)
        assert reasoning_parameters(bot, responses=True) == {"reasoning": {"effort": effort}}
        chat = reasoning_parameters(bot)
        if profile in ("deepseek", "glm"):
            assert chat["extra_body"]["thinking"]["type"] == ("disabled" if effort == "none" else "enabled")
        if profile == "qwen":
            assert chat["extra_body"]["enable_thinking"] == (effort != "none")
            if effort == "none":
                assert "reasoning_effort" not in chat
    for effort in set(("none", "low", "medium", "high", "xhigh", "max")) - set(options):
        with pytest.raises(ValidationError):
            BotConfig(**raw, reasoning_effort=effort)

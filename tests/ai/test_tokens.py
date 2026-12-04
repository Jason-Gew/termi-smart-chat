"""M2: tiktoken TokenCounter、离线降级、模型窗口映射与 usage 动态校准测试。"""

import pytest

from termi_smart_chat.ai.tokens import (
    DEFAULT_CONTEXT_WINDOW,
    TokenCalibrator,
    TokenCounter,
    encoding_name_for_model,
    heuristic_tokens,
    model_context_window,
)
from termi_smart_chat.ai.tools import ToolDefinition


def test_model_context_window_and_encoding_selection():
    assert model_context_window("gpt-6.1-sol", "openai") == 200_000
    assert model_context_window("deepseek-v4-pro", "deepseek") == 128_000
    assert model_context_window("z-ai/glm-5.3-flash", "glm") == 128_000
    assert model_context_window("qwen4-max", "qwen") == 128_000
    assert model_context_window("custom-local-model", "generic") == DEFAULT_CONTEXT_WINDOW
    assert model_context_window("custom-local-model", "generic", explicit_window=65536) == 65536

    assert encoding_name_for_model("gpt-6.1-sol", "openai") == "o200k_base"
    assert encoding_name_for_model("gpt-4o", "openai") == "o200k_base"
    assert encoding_name_for_model("gpt-4-turbo", "openai") == "cl100k_base"
    assert encoding_name_for_model("deepseek-flash", "deepseek") == "o200k_base"


def test_offline_fallback_and_structured_message_counting(tmp_path):
    counter = TokenCounter(cache_dir=tmp_path / "empty_cache", allow_download=False)
    assert counter.using_tiktoken("gpt-6.1-sol", "openai") is False
    assert counter.count_text("", model="gpt-6.1-sol", compatibility="openai") == 0
    cn_tokens = counter.count_text("你好世界，测试上下文主动压缩。", model="deepseek-flash", compatibility="deepseek")
    en_tokens = counter.count_text("Hello world, testing active context compaction.", model="gpt-6.1-sol", compatibility="openai")
    assert cn_tokens == heuristic_tokens("你好世界，测试上下文主动压缩。")
    assert en_tokens == heuristic_tokens("Hello world, testing active context compaction.")

    messages = [
        {"role": "system", "content": "Be concise."},
        {"role": "user", "content": "Search Python 3.14 features"},
        {
            "role": "assistant",
            "content": None,
            "tool_calls": [{"id": "c1", "type": "function", "function": {"name": "web_search", "arguments": '{"query":"python 3.14"}'}}],
        },
        {"role": "tool", "tool_call_id": "c1", "content": '{"total":1,"results":[{"title":"PEP"}]}'},
        {"type": "compaction", "id": "cmp_1", "encrypted_content": "opaque"},
    ]
    tool = ToolDefinition(name="web_search", description="Search web", parameters={"type": "object", "properties": {"query": {"type": "string"}}})
    without_tools = counter.count_messages(messages, model="deepseek-flash", compatibility="deepseek")
    with_tools = counter.count_messages(messages, model="deepseek-flash", compatibility="deepseek", tools=[tool])
    assert without_tools > 500  # includes compaction item overhead
    assert with_tools > without_tools


def test_token_counter_handles_tiktoken_download_error_gracefully(tmp_path, monkeypatch):
    def boom(_name: str):
        raise ConnectionError("offline environment")

    monkeypatch.setattr("termi_smart_chat.ai.tokens.tiktoken.get_encoding", boom)
    counter = TokenCounter(cache_dir=tmp_path / "cache", allow_download=True)
    assert counter.using_tiktoken("gpt-6.1-sol", "openai") is False
    assert counter.count_text("offline message", model="gpt-6.1-sol", compatibility="openai") > 0


def test_token_calibrator_smoothing_and_clamping():
    cal = TokenCalibrator()
    assert cal.ratio(1, "BotA") == 1.0
    assert cal.calibrate(1, "BotA", 1000) == 1000

    cal.record(1, "BotA", estimated_tokens=1000, actual_input_tokens=1500)
    assert cal.ratio(1, "BotA") == pytest.approx(1.5)
    assert cal.calibrate(1, "BotA", 1000) == 1500

    # Extreme outlier is clamped to [0.5, 2.0].
    cal.record(2, "BotB", estimated_tokens=100, actual_input_tokens=9999)
    assert cal.ratio(2, "BotB") == pytest.approx(2.0)
    cal.record(3, "BotC", estimated_tokens=1000, actual_input_tokens=10)
    assert cal.ratio(3, "BotC") == pytest.approx(0.5)

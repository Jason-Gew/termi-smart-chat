"""配置加载。"""
from importlib.resources import files
from pathlib import Path

import pytest
from yaml import safe_dump, safe_load

from termi_smart_chat.config.app_config import AppConfig, load_app_config
from termi_smart_chat.config.bootstrap import REQUIRED_INPUT, placeholder_paths
from termi_smart_chat.main import build_context, main


def _fill_placeholders(value: object) -> object:
    if isinstance(value, str):
        return value.replace(REQUIRED_INPUT, "example.invalid")
    if isinstance(value, dict):
        return {key: _fill_placeholders(child) for key, child in value.items()}
    if isinstance(value, list):
        return [_fill_placeholders(item) for item in value]
    return value


@pytest.mark.parametrize("content", ["", "brokers: [", "brokers: []", "app: {}", "[]", "null"])
def test_startup_rejects_invalid_config_without_overwrite(tmp_path, capsys, content):
    (tmp_path / "config").mkdir()
    (tmp_path / "config/config.yaml").write_text(content, encoding="utf-8")
    assert main(["--home", str(tmp_path)]) == 2
    assert "config error:" in capsys.readouterr().err
    for directory in ("config", "data", "key", "file", "file/tmp"):
        assert (tmp_path / directory).is_dir()
    assert not (tmp_path / "data/chat.db").exists()
    assert not (tmp_path / "data/journal.db").exists()
    assert not (tmp_path / "data/.lock").exists()
    assert (tmp_path / "config/config.yaml").read_text(encoding="utf-8") == content


def test_first_start_creates_template_and_lists_required_fields(tmp_path, capsys, monkeypatch):
    monkeypatch.chdir(tmp_path)  # The template must not depend on the working directory.
    home = tmp_path / "new-home"
    config_file = home / "config/config.yaml"
    assert main(["--home", str(home)]) == 2
    error = capsys.readouterr().err
    assert "已创建默认配置" in error
    assert str(config_file) in error
    original = config_file.read_bytes()
    config = safe_load(original)
    required = placeholder_paths(config)
    assert required
    for field in required:
        assert field in error
    assert len(config["brokers"]) == len(config["ai"]["bots"]) == 1
    assert config["brokers"][0]["username"] is None
    assert config["brokers"][0]["password"] is None
    assert not (home / "data/chat.db").exists()
    assert not (home / "data/journal.db").exists()
    assert not (home / "data/.lock").exists()

    assert main(["--home", str(home)]) == 2
    assert "配置尚未填写完成" in capsys.readouterr().err
    assert config_file.read_bytes() == original

    filled = _fill_placeholders(config)
    config_file.write_text(safe_dump(filled), encoding="utf-8")
    ctx = build_context(home)
    ctx.users._engine.dispose()
    assert (home / "data/chat.db").is_file()
    assert (home / "data/journal.db").is_file()


def test_example_and_default_template_match_schema():
    example_file = Path(__file__).resolve().parents[2] / "config/config.example.yaml"
    example = safe_load(example_file.read_text(encoding="utf-8"))
    template = safe_load(files("termi_smart_chat.config").joinpath("default.yaml").read_text(encoding="utf-8"))

    # Both example config and filled default template must validate against the live AppConfig schema.
    validated_example = AppConfig.model_validate(example)
    assert validated_example.brokers and validated_example.ai.bots

    expected_sections = set(AppConfig.model_fields)
    assert set(example) == expected_sections
    assert set(template) == expected_sections
    assert set(template["app"]) == set(example["app"])
    assert set(template["presence"]) == set(example["presence"])
    assert set(template["web_search"]) == set(example["web_search"])
    assert set(template["web_search"]["tavily"]) == set(example["web_search"]["tavily"])

    # Default bootstrap template stays minimal, requires user input, and avoids broken default credentials/CA paths.
    assert len(template["brokers"]) == 1 and len(template["ai"]["bots"]) == 1
    assert template["brokers"][0]["ca_certs"] is None
    assert template["brokers"][0]["username"] is None
    assert template["brokers"][0]["password"] is None
    assert template["web_search"]["enabled"] is False
    assert placeholder_paths(template)

    filled_template = _fill_placeholders(template)
    assert placeholder_paths(filled_template) == []
    AppConfig.model_validate(filled_template)


def test_placeholders_are_reported_before_validation_without_secrets(tmp_path, capsys):
    (tmp_path / "config").mkdir()
    config_file = tmp_path / "config/config.yaml"
    content = (
        "brokers:\n"
        f"- {{name: local, host: localhost, port: '{REQUIRED_INPUT}', username: alice, password: private-password}}\n"
        "ai:\n  bots:\n"
        f"  - {{name: bot, type: openai_chat, base_url: 'https://{REQUIRED_INPUT}/v1', model: fake, api_key: private-key}}\n"
    )
    config_file.write_text(content, encoding="utf-8")
    assert main(["--home", str(tmp_path)]) == 2
    error = capsys.readouterr().err
    assert "brokers[0].port" in error
    assert "ai.bots[0].base_url" in error
    assert "private-password" not in error
    assert "private-key" not in error
    assert config_file.read_text(encoding="utf-8") == content
    assert not (tmp_path / "data/chat.db").exists()


def test_startup_rejects_directory_collision(tmp_path, capsys):
    (tmp_path / "key").write_text("keep", encoding="utf-8")
    assert main(["--home", str(tmp_path)]) == 2
    assert "startup filesystem error:" in capsys.readouterr().err
    assert (tmp_path / "key").read_text(encoding="utf-8") == "keep"
    assert not (tmp_path / "data/.lock").exists()


def test_context_initializes_home_idempotently(tmp_path):
    (tmp_path / "config").mkdir()
    config_file = tmp_path / "config/config.yaml"
    content = "brokers:\n- {name: local, host: localhost, port: 1883}\n"
    config_file.write_text(content, encoding="utf-8")
    for _ in range(2):
        ctx = build_context(tmp_path)
        ctx.users._engine.dispose()
    for directory in ("config", "data", "key", "file", "file/tmp"):
        assert (tmp_path / directory).is_dir()
    assert config_file.read_text(encoding="utf-8") == content
    assert (tmp_path / "data/chat.db").is_file()
    assert (tmp_path / "data/journal.db").is_file()


def test_startup_rejects_missing_ca(tmp_path, capsys):
    (tmp_path / "config").mkdir()
    (tmp_path / "config/config.yaml").write_text(
        "brokers:\n- {name: local, host: localhost, port: 8883, tls: true, ca_certs: config/missing.pem}\n",
        encoding="utf-8",
    )
    assert main(["--home", str(tmp_path)]) == 2
    assert "ca_certs not found" in capsys.readouterr().err
    assert not (tmp_path / "data/chat.db").exists()


def test_unknown_top_level_section_is_ignored(tmp_path):
    config_dir = tmp_path / "config"
    config_dir.mkdir()
    (config_dir / "config.yaml").write_text(
        "brokers:\n"
        "  - name: local\n"
        "    host: 127.0.0.1\n"
        "    port: 1883\n"
        "    tls: false\n"
        "tavily:\n"
        "  apikey: tvly-test\n"
        "  include_favicon: false\n",
        encoding="utf-8",
    )
    config = load_app_config(tmp_path)
    assert config.brokers[0].name == "local"
    assert "tavily" not in config.model_dump()
    assert not config.web_search.enabled
    assert config.web_search.tavily.api_key.get_secret_value() == ""


def test_pure_ai_config_without_brokers_and_atomic_save(tmp_path):
    from termi_smart_chat.config.bootstrap import config_needs_setup, save_raw_config

    config_file = tmp_path / "config" / "config.yaml"
    assert config_needs_setup(config_file) == (True, [])
    config_file.parent.mkdir(parents=True)
    config_file.write_text("custom_extra:\n  keep: 1\n", encoding="utf-8")

    save_raw_config(config_file, {
        "app": {"notification_mode": "osc"},
        "brokers": [],
        "ai": {
            "bots": [{
                "name": "Local Bot",
                "type": "openai_chat",
                "compatibility": "generic",
                "base_url": "http://127.0.0.1:8000/v1",
                "model": "test-model",
                "api_key": "sk-pure-ai-test",
            }],
        },
    })
    assert config_needs_setup(config_file) == (False, [])
    loaded = load_app_config(tmp_path)
    assert loaded.brokers == []
    assert loaded.enabled_brokers() == []
    assert loaded.app.notification_mode == "osc"
    assert len(loaded.ai.bots) == 1
    saved_text = config_file.read_text(encoding="utf-8")
    assert "\n\napp:\n" in saved_text
    assert "\n\nbrokers:" in saved_text
    assert "\n\nai:\n" in saved_text
    assert safe_load(saved_text)["custom_extra"] == {"keep": 1}


def test_create_default_config_with_language_and_client_id_generator(tmp_path):
    from termi_smart_chat.config.bootstrap import create_default_config, generate_client_id

    cid1 = generate_client_id()
    cid2 = generate_client_id()
    assert len(cid1) == 32 and len(cid2) == 32
    assert all(c in "0123456789abcdef" for c in cid1)
    assert cid1 != cid2

    config_file = tmp_path / "config" / "config.yaml"
    assert create_default_config(config_file, language="en_US") is True
    raw_text = config_file.read_text(encoding="utf-8")
    assert raw_text.lstrip().startswith("#")
    parsed = safe_load(raw_text)
    assert parsed["app"]["language"] == "en_US"
    # Second call must not overwrite existing config.
    assert create_default_config(config_file, language="zh_CN") is False
    assert safe_load(config_file.read_text(encoding="utf-8"))["app"]["language"] == "en_US"

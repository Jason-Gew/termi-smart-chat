"""配置加载。"""
from importlib.resources import files
from pathlib import Path

import pytest
from yaml import safe_dump, safe_load

from termi_smart_chat.config.app_config import load_app_config
from termi_smart_chat.config.bootstrap import REQUIRED_INPUT
from termi_smart_chat.main import build_context, main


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
    assert "brokers[0].host" in error
    assert "ai.bots[0].api_key" in error
    original = config_file.read_bytes()
    config = safe_load(original)
    assert len(config["brokers"]) == len(config["ai"]["bots"]) == 1
    assert config["brokers"][0]["username"] is None
    assert config["brokers"][0]["password"] is None
    assert not (home / "data/chat.db").exists()
    assert not (home / "data/journal.db").exists()
    assert not (home / "data/.lock").exists()

    assert main(["--home", str(home)]) == 2
    assert "配置尚未填写完成" in capsys.readouterr().err
    assert config_file.read_bytes() == original

    config["brokers"][0]["host"] = "localhost"
    config["ai"]["bots"][0]["api_key"] = "sk-test-do-not-print"
    config_file.write_text(safe_dump(config), encoding="utf-8")
    ctx = build_context(home)
    ctx.users._engine.dispose()
    assert (home / "data/chat.db").is_file()
    assert (home / "data/journal.db").is_file()


def test_default_template_matches_example_defaults():
    example_file = Path(__file__).resolve().parents[2] / "config/config.example.yaml"
    expected = safe_load(example_file.read_text(encoding="utf-8"))
    expected["brokers"] = expected["brokers"][:1]
    expected["brokers"][0].update(host=REQUIRED_INPUT, username=None, password=None)
    expected["ai"]["bots"] = expected["ai"]["bots"][:1]
    expected["ai"]["bots"][0]["api_key"] = REQUIRED_INPUT
    expected["web_search"]["tavily"]["api_key"] = ""
    template = files("termi_smart_chat.config").joinpath("default.yaml").read_text(encoding="utf-8")
    assert safe_load(template) == expected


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
    assert safe_load(config_file.read_text(encoding="utf-8"))["custom_extra"] == {"keep": 1}

"""配置加载。"""
from termi_smart_chat.config.app_config import load_app_config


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

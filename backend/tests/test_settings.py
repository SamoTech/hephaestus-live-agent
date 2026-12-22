import runpy
from pathlib import Path


def test_settings_read_server_environment(monkeypatch):
    monkeypatch.setenv("PORT", "9090")
    monkeypatch.setenv("CORS_ORIGINS", "https://a.example,https://b.example")
    settings = runpy.run_path(str(Path(__file__).parents[1] / "config" / "settings.py"))
    assert settings["PORT"] == 9090
    assert settings["CORS_ORIGINS"] == ["https://a.example", "https://b.example"]


def test_default_websocket_limits(monkeypatch):
    monkeypatch.delenv("WS_MAX_SIZE", raising=False)
    monkeypatch.delenv("WS_PING_TIMEOUT", raising=False)
    settings = runpy.run_path(str(Path(__file__).parents[1] / "config" / "settings.py"))
    assert settings["WS_MAX_SIZE"] == 10 * 1024 * 1024
    assert settings["WS_PING_TIMEOUT"] == 20

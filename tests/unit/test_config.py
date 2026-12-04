import pytest
from pydantic import ValidationError

from wb_stock_sync.config import Settings


def test_config_loads_from_env(monkeypatch, tmp_path):
    monkeypatch.setenv("WB_API_TOKEN", "test_token")
    monkeypatch.setenv("WB_WAREHOUSE_ID", "12345")
    monkeypatch.setenv("STOCKS_CSV_PATH", str(tmp_path / "stocks.csv"))

    settings = Settings()
    assert settings.wb_api_token == "test_token"
    assert settings.wb_warehouse_id == 12345
    assert settings.stocks_csv_path == tmp_path / "stocks.csv"


def test_config_validates_interval_too_low(monkeypatch):
    monkeypatch.setenv("WB_API_TOKEN", "t")
    monkeypatch.setenv("WB_WAREHOUSE_ID", "1")
    monkeypatch.setenv("SYNC_INTERVAL_SECONDS", "5")

    with pytest.raises(ValidationError):
        Settings()


def test_config_validates_interval_too_high(monkeypatch):
    monkeypatch.setenv("WB_API_TOKEN", "t")
    monkeypatch.setenv("WB_WAREHOUSE_ID", "1")
    monkeypatch.setenv("SYNC_INTERVAL_SECONDS", "4000")

    with pytest.raises(ValidationError):
        Settings()


def test_config_ignores_removed_grace_period_setting(monkeypatch):
    monkeypatch.setenv("WB_API_TOKEN", "t")
    monkeypatch.setenv("WB_WAREHOUSE_ID", "1")
    monkeypatch.setenv("MISSING_FILE_GRACE_PERIOD_MINUTES", "0")

    settings = Settings(_env_file=None)
    assert not hasattr(settings, "missing_file_grace_period_minutes")


def test_config_defaults(monkeypatch):
    for name in (
        "SYNC_INTERVAL_SECONDS",
        "STATUS_PORT",
        "STATUS_HOST",
        "LOG_LEVEL",
        "MAPPING_CACHE_REFRESH_HOURS",
        "MAX_DIAGNOSTIC_REQUESTS_PER_CYCLE",
        "TELEGRAM_ENABLED",
        "TELEGRAM_BOT_TOKEN",
        "TELEGRAM_CHAT_ID",
        "TELEGRAM_TRUST_ENV",
    ):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("WB_API_TOKEN", "t")
    monkeypatch.setenv("WB_WAREHOUSE_ID", "1")

    settings = Settings(_env_file=None)
    assert settings.sync_interval_seconds == 60
    assert settings.status_port == 8080
    assert settings.status_host == "127.0.0.1"
    assert settings.log_level == "INFO"
    assert settings.mapping_cache_refresh_hours == 1
    assert settings.max_diagnostic_requests_per_cycle == 10
    assert settings.telegram_enabled is False
    assert settings.telegram_bot_token == ""
    assert settings.telegram_chat_id == ""
    assert settings.telegram_trust_env is True


def test_telegram_trust_env_can_be_disabled(monkeypatch):
    monkeypatch.setenv("WB_API_TOKEN", "t")
    monkeypatch.setenv("WB_WAREHOUSE_ID", "1")
    monkeypatch.setenv("TELEGRAM_TRUST_ENV", "false")
    settings = Settings(_env_file=None)
    assert settings.telegram_trust_env is False

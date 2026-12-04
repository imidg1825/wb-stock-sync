"""Isolation guarantees for the portfolio demonstration runtime."""

from pathlib import Path

import pytest

from wb_stock_sync.services.wb_client import WBClient


def test_demo_settings_ignore_env_and_dotenv(tmp_path, monkeypatch):
    monkeypatch.setenv("WB_API_TOKEN", "REAL_SECRET_MUST_NOT_APPEAR")
    monkeypatch.setenv("DB_PATH", str(tmp_path / "wb_sync.db"))
    monkeypatch.setenv("TELEGRAM_ENABLED", "true")
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "telegram-secret")
    monkeypatch.setenv("STATUS_PORT", "9999")
    (tmp_path / ".env").write_text(
        "WB_API_TOKEN=dotenv-secret\nDB_PATH=./wb_sync.db\n",
        encoding="utf-8",
    )
    monkeypatch.chdir(tmp_path)

    from wb_stock_sync.demo_support import build_demo_settings

    settings = build_demo_settings(tmp_path)
    assert settings.wb_api_token == "demo_token"
    assert "SECRET" not in settings.wb_api_token
    assert settings.db_path == (tmp_path / "demo.db").resolve()
    assert settings.log_path == (tmp_path / "demo.log").resolve()
    assert settings.status_port == 8082
    assert settings.telegram_enabled is False
    assert settings.telegram_bot_token == ""
    assert settings.telegram_chat_id == ""
    assert settings.db_path.name == "demo.db"
    assert "wb_sync.db" not in str(settings.db_path)


def test_demo_marketplace_is_not_live_wb_client():
    from wb_stock_sync.demo_support import DemoMarketplace

    client = DemoMarketplace()
    assert not isinstance(client, WBClient)
    assert getattr(client, "_http", None) is None
    assert getattr(client, "_client", None) is None


@pytest.mark.asyncio
async def test_demo_bootstrap_uses_only_demo_paths(tmp_path, monkeypatch):
    monkeypatch.setenv("WB_API_TOKEN", "REAL_SECRET_MUST_NOT_APPEAR")
    monkeypatch.setenv("DB_PATH", str(tmp_path / "wb_sync.db"))

    from wb_stock_sync.demo_support import build_demo_runtime

    runtime = await build_demo_runtime(tmp_path)
    try:
        assert runtime.settings.db_path == (tmp_path / "demo.db").resolve()
        assert runtime.settings.log_path == (tmp_path / "demo.log").resolve()
        assert runtime.settings.stocks_csv_path.name == "demo_stocks.csv"
        assert runtime.settings.marking_codes_path.name == "demo_marking_codes.txt"
        assert not isinstance(runtime.client, WBClient)
        assert runtime.settings.telegram_enabled is False
        assert Path(tmp_path / "wb_sync.db").exists() is False or (
            Path(tmp_path / "wb_sync.db").stat().st_size == 0
        )
        assert runtime.settings.db_path.exists()
    finally:
        await runtime.aclose()

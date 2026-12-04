import os

import httpcore
import pytest

import wb_stock_sync.config as config_module
from wb_stock_sync.storage.sqlite import SQLiteStorage


@pytest.fixture
def temp_db(tmp_path):
    return SQLiteStorage(tmp_path / "test.db")


@pytest.fixture
def sample_csv(tmp_path):
    csv_path = tmp_path / "stocks.csv"
    csv_path.write_text(
        "баркод;остаток\r\n"
        "2015441575701;10\r\n"
        "2007199835046;12,5\r\n"
        "2031694743087;н/а\r\n"
        "2047063555298;\r\n"
        "2055611992693;-1\r\n"
        "2003477364161;250\r\n",
        encoding="utf-8",
    )
    return csv_path


@pytest.fixture(autouse=True)
def override_settings(monkeypatch, tmp_path):
    """Override settings for tests."""
    monkeypatch.chdir(tmp_path)
    for name in config_module.Settings.model_fields:
        for key in list(os.environ):
            if key.casefold() == name.casefold():
                monkeypatch.delenv(key)

    def deny_network(*args, **kwargs):
        raise AssertionError("Tests must not open real network connections")

    monkeypatch.setattr(httpcore.SyncBackend, "connect_tcp", deny_network)
    monkeypatch.setattr(httpcore.AnyIOBackend, "connect_tcp", deny_network)
    monkeypatch.setenv("WB_API_TOKEN", "test_token")
    monkeypatch.setenv("WB_WAREHOUSE_ID", "564411")
    monkeypatch.setenv("STOCKS_CSV_PATH", str(tmp_path / "stocks.csv"))
    monkeypatch.setenv("LOG_PATH", str(tmp_path / "sync.log"))
    monkeypatch.setenv("WB_MARKETPLACE_URL", "https://marketplace-api-sandbox.wildberries.ru")
    monkeypatch.setenv("WB_CONTENT_URL", "https://content-api-sandbox.wildberries.ru")
    monkeypatch.setenv("WB_COMMON_URL", "https://common-api.wildberries.ru")
    monkeypatch.setattr(config_module, "_settings", None)

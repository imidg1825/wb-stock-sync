"""Regression test for status page rendering (Jinja2 TemplateResponse signature)."""

from time import time
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest

from wb_stock_sync.config import settings
from wb_stock_sync.services.csv_reader import CSVReader
from wb_stock_sync.services.mapping_cache import MappingCache
from wb_stock_sync.services.status_service import StatusService
from wb_stock_sync.services.sync_engine import SyncEngine
from wb_stock_sync.services.wb_client import WBClient
from wb_stock_sync.storage.sqlite import SQLiteStorage
from wb_stock_sync.web.routes import app


@pytest.fixture
def demo_setup(tmp_path):
    """Setup demo environment with mocked WB client."""
    # Create demo CSV with 3 valid items, 1 mismatch, 1 conflicting duplicate, and various problematic rows
    demo_csv = tmp_path / "demo_stocks.csv"
    demo_csv.write_text(
        "баркод;остаток\r\n"
        "2015441575701;100\r\n"  # valid
        "2007199835046;50\r\n"  # valid
        "2003477364161;25\r\n"  # valid (will mismatch)
        "2015441575701;50\r\n"  # conflicting duplicate
        "2031694743087;н/а\r\n"  # non-numeric
        "2047063555298;\r\n"  # empty
        "2055611992693;-1\r\n"  # negative
        "1234567;10\r\n",  # invalid barcode format
        encoding="utf-8",
    )

    settings.stocks_csv_path = demo_csv

    storage = SQLiteStorage(tmp_path / "test.db")
    csv_reader = CSVReader(settings.stocks_csv_path)
    mapping_cache = MappingCache(storage)
    mapping_cache._cache = {
        "2015441575701": [11111],
        "2007199835046": [22222],
        "2003477364161": [33333],
    }
    mapping_cache._last_refresh = time()
    for barcode, chrt_ids in mapping_cache._cache.items():
        mapping_cache.storage.set_mapping(barcode, chrt_ids)

    wb_client = AsyncMock(spec=WBClient)
    wb_client.verify_warehouse.return_value = True
    wb_client.update_stocks = AsyncMock(return_value=MagicMock(status_code=204))
    # Verify returns mismatch for 33333 (expected 25, got 999)
    wb_client.verify_stocks = AsyncMock(
        return_value={
            11111: 100,
            22222: 50,
            33333: 999,
        }
    )

    return storage, csv_reader, mapping_cache, wb_client, tmp_path


@pytest.mark.asyncio
async def test_status_page_renders(demo_setup, monkeypatch):
    """Status page should render without Jinja2 cache key errors."""
    storage, csv_reader, mapping_cache, wb_client, _tmp_path = demo_setup

    engine = SyncEngine(csv_reader, mapping_cache, wb_client, storage)
    await engine.run_cycle()

    status_service = StatusService(storage, engine, is_demo=True)

    # Monkey-patch the global status_service
    import wb_stock_sync.web.routes as routes_module

    monkeypatch.setattr(routes_module, "status_service", status_service)

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        response = await client.get("/")
        metrics = (await client.get("/status-json")).json()

    assert response.status_code == 200
    assert "WB Stock Sync" in response.text
    # Check Russian labels in HTML
    assert "Конфликт дубликатов" in response.text
    assert "Некорректное числовое значение" in response.text
    assert "Остаток не указан" in response.text
    assert "Отрицательный остаток" in response.text
    assert "Некорректный формат баркода" in response.text
    assert {
        key: metrics[key]
        for key in (
            "rows_read",
            "rows_valid",
            "rows_updated",
            "rows_verified",
            "rows_skipped",
            "rows_failed",
        )
    } == {
        "rows_read": 8,
        "rows_valid": 2,
        "rows_updated": 2,
        "rows_verified": 1,
        "rows_skipped": 6,
        "rows_failed": 0,
    }
    assert metrics["is_demo"] is True


@pytest.mark.asyncio
async def test_status_page_with_mismatches(demo_setup, monkeypatch):
    """Status page should display verification mismatches."""
    storage, csv_reader, mapping_cache, wb_client, _tmp_path = demo_setup

    engine = SyncEngine(csv_reader, mapping_cache, wb_client, storage)
    await engine.run_cycle()

    status_service = StatusService(storage, engine)

    import wb_stock_sync.web.routes as routes_module

    monkeypatch.setattr(routes_module, "status_service", status_service)

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        response = await client.get("/")

    assert response.status_code == 200
    # Should show the mismatch (chrtId 33333 expected 25, got 999)
    assert "33333" in response.text
    assert "999" in response.text


@pytest.mark.asyncio
async def test_status_survives_restart_and_can_refresh_initially_empty_tables(
    demo_setup, monkeypatch
):
    import wb_stock_sync.web.routes as routes_module

    storage, reader, cache, api, _ = demo_setup
    reader.csv_path.write_text("баркод;остаток\n2007199835046;50\n", encoding="utf-8")
    engine = SyncEngine(reader, cache, api, storage)
    assert (await engine.run_cycle()).status == "success"
    restarted = SyncEngine(reader, cache, api, SQLiteStorage(storage.db_path))
    monkeypatch.setattr(
        routes_module, "status_service", StatusService(restarted.storage, restarted)
    )

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        payload = (await client.get("/status-json")).json()
        html = (await client.get("/")).text

    assert payload["is_demo"] is False
    assert payload["last_successful_sync_at_iso"] == payload["last_cycle_finished_at_iso"]
    assert 'id="csvIssueTable"' in html
    assert 'id="mismatchTable"' in html
    assert 'id="last_cycle_finished_at"' in html
    assert "csvGracePanel" not in html


def test_template_response_signature():
    """Ensure TemplateResponse is called with correct keyword arguments."""
    import inspect

    from starlette.templating import _TemplateResponse

    sig = inspect.signature(_TemplateResponse.__init__)
    params = list(sig.parameters.keys())
    assert "template" in params
    assert "context" in params

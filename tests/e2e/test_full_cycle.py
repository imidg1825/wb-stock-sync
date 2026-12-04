import httpx
import pytest

from wb_stock_sync.config import settings
from wb_stock_sync.services.csv_reader import CSVReader
from wb_stock_sync.services.mapping_cache import MappingCache
from wb_stock_sync.services.sync_engine import SyncEngine
from wb_stock_sync.services.wb_client import WBClient
from wb_stock_sync.storage.sqlite import SQLiteStorage


@pytest.mark.asyncio
async def test_full_cycle_with_mocks(respx_mock, tmp_path):
    """E2E test: one full sync cycle with mocked WB API."""
    # Setup temp CSV
    csv_path = tmp_path / "stocks.csv"
    csv_path.write_text(
        "баркод;остаток\r\n2015441575701;10\r\n2007199835046;20\r\n",
        encoding="utf-8",
    )

    # Mock WB Content API (mapping)
    respx_mock.post(f"{settings.wb_content_url}/content/v2/get/cards/list").mock(
        return_value=httpx.Response(
            200,
            json={
                "cards": [
                    {
                        "updatedAt": "2024-01-01T00:00:00Z",
                        "nmID": 100,
                        "sizes": [
                            {"chrtID": 111, "skus": ["2015441575701"]},
                            {"chrtID": 222, "skus": ["2007199835046"]},
                        ],
                    }
                ],
                "cursor": {"total": 1},
            },
        )
    )

    # Mock WB Marketplace API (update stocks)
    respx_mock.get(f"{settings.wb_marketplace_url}/api/v3/warehouses").respond(
        200,
        json=[{"id": 564411, "name": "Основной склад"}, {"id": 853138, "name": "Склад Химки"}],
    )
    respx_mock.put(f"{settings.wb_marketplace_url}/api/v3/stocks/564411").mock(
        return_value=httpx.Response(204)
    )

    # Mock WB Marketplace API (verify stocks)
    respx_mock.post(f"{settings.wb_marketplace_url}/api/v3/stocks/564411").mock(
        return_value=httpx.Response(
            200, json={"stocks": [{"chrtId": 111, "amount": 10}, {"chrtId": 222, "amount": 20}]}
        )
    )

    # Override settings
    from wb_stock_sync import config

    config.settings.wb_api_token = "test"
    config.settings.wb_warehouse_id = 564411
    config.settings.stocks_csv_path = csv_path
    config.settings.log_path = tmp_path / "sync.log"
    config.settings.mapping_cache_refresh_hours = 1

    # Initialize components
    storage = SQLiteStorage(tmp_path / "test.db")
    csv_reader = CSVReader(csv_path)
    mapping_cache = MappingCache(storage)
    wb_client = WBClient()

    async with wb_client:
        engine = SyncEngine(csv_reader, mapping_cache, wb_client, storage)
        result = await engine.run_cycle()

    assert result.status == "success"
    assert result.rows_read == 2
    assert result.rows_valid == 2
    assert result.rows_updated == 2
    assert result.rows_verified == 2
    assert result.rows_failed == 0
    assert result.missing_file_timer_active is False
    assert len(result.mismatches) == 0

    # Verify mapping cache was populated
    mappings = mapping_cache.get_all()
    assert "2015441575701" in mappings
    assert mappings["2015441575701"] == [111]
    assert "2007199835046" in mappings
    assert mappings["2007199835046"] == [222]


@pytest.mark.asyncio
async def test_full_cycle_with_problematic_rows(respx_mock, tmp_path):
    """E2E test: cycle with various problematic CSV rows."""
    csv_path = tmp_path / "stocks.csv"
    csv_path.write_text(
        "баркод;остаток\r\n"
        "2015441575701;10\r\n"  # valid
        "2007199835046;12,5\r\n"  # fractional
        "2031694743087;н/а\r\n"  # non-numeric
        "2047063555298;\r\n"  # empty
        "2055611992693;-1\r\n"  # negative
        "2003477364161;250\r\n",  # valid
        encoding="utf-8",
    )

    # Mock mapping for valid barcodes only
    respx_mock.post(f"{settings.wb_content_url}/content/v2/get/cards/list").mock(
        return_value=httpx.Response(
            200,
            json={
                "cards": [
                    {
                        "updatedAt": "2024-01-01T00:00:00Z",
                        "nmID": 100,
                        "sizes": [
                            {"chrtID": 111, "skus": ["2015441575701"]},
                            {"chrtID": 222, "skus": ["2003477364161"]},
                        ],
                    }
                ],
                "cursor": {"total": 1},
            },
        )
    )

    respx_mock.get(f"{settings.wb_marketplace_url}/api/v3/warehouses").respond(
        200,
        json=[{"id": 564411, "name": "Основной склад"}],
    )
    respx_mock.put(f"{settings.wb_marketplace_url}/api/v3/stocks/564411").respond(204)
    respx_mock.post(f"{settings.wb_marketplace_url}/api/v3/stocks/564411").mock(
        return_value=httpx.Response(
            200, json={"stocks": [{"chrtId": 111, "amount": 10}, {"chrtId": 222, "amount": 250}]}
        )
    )

    from wb_stock_sync import config

    config.settings.wb_api_token = "test"
    config.settings.wb_warehouse_id = 564411
    config.settings.stocks_csv_path = csv_path
    config.settings.log_path = tmp_path / "sync.log"

    storage = SQLiteStorage(tmp_path / "test.db")
    csv_reader = CSVReader(csv_path)
    mapping_cache = MappingCache(storage)
    wb_client = WBClient()

    async with wb_client:
        engine = SyncEngine(csv_reader, mapping_cache, wb_client, storage)
        result = await engine.run_cycle()

    assert result.status == "partial"  # valid rows succeeded, invalid rows were reported
    assert result.rows_read == 6
    assert result.rows_valid == 2  # only 2 valid
    assert result.rows_skipped == 4  # 4 problematic
    assert result.rows_updated == 2
    assert result.rows_verified == 2
    assert result.rows_failed == 0

    # Check problematic rows recorded
    assert len(result.errors) == 4
    reasons = [e.reason for e in result.errors]
    assert "fractional_stock" in [r.value for r in reasons]
    assert "non_numeric_stock" in [r.value for r in reasons]
    assert "empty_stock" in [r.value for r in reasons]
    assert "negative_stock" in [r.value for r in reasons]

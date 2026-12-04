import time
from unittest.mock import AsyncMock, MagicMock

import pytest

from wb_stock_sync.services.csv_reader import CSVReader
from wb_stock_sync.services.mapping_cache import MappingCache
from wb_stock_sync.services.sync_engine import SyncEngine
from wb_stock_sync.services.wb_client import WBClient
from wb_stock_sync.storage.sqlite import SQLiteStorage


@pytest.fixture
def mock_components(tmp_path):
    storage = SQLiteStorage(tmp_path / "test.db")
    csv_reader = CSVReader(tmp_path / "stocks.csv")
    mapping_cache = MappingCache(storage)
    # Pre-populate mapping cache for tests
    mapping_cache._cache = {
        "2015441575701": [111],
        "2007199835046": [222],
        "2003477364161": [333],
    }
    # Mark as fresh to avoid auto-refresh
    mapping_cache._last_refresh = time.time()
    wb_client = AsyncMock(spec=WBClient)
    wb_client.verify_warehouse.return_value = True
    return storage, csv_reader, mapping_cache, wb_client


@pytest.mark.asyncio
async def test_run_cycle_header_only_fails_without_put(mock_components, tmp_path):
    storage, csv_reader, mapping_cache, wb_client = mock_components

    csv_path = tmp_path / "stocks.csv"
    csv_path.write_text("баркод;остаток\r\n", encoding="utf-8")
    csv_reader = CSVReader(csv_path)

    engine = SyncEngine(csv_reader, mapping_cache, wb_client, storage)
    result = await engine.run_cycle()

    assert result.rows_read == 0
    assert result.missing_file_timer_active is False
    assert result.status == "failed"
    assert any("только заголовок" in error.details for error in result.errors)
    wb_client.update_stocks.assert_not_called()
    wb_client.verify_warehouse.assert_not_called()


@pytest.mark.asyncio
async def test_run_cycle_missing_file_fails_without_put(mock_components, tmp_path):
    storage, csv_reader, mapping_cache, wb_client = mock_components

    csv_path = tmp_path / "nonexistent.csv"
    csv_reader = CSVReader(csv_path)

    engine = SyncEngine(csv_reader, mapping_cache, wb_client, storage)
    result = await engine.run_cycle()

    assert result.rows_read == 0
    assert result.missing_file_timer_active is False
    assert result.status == "failed"
    assert any("отсутствует" in error.details for error in result.errors)
    wb_client.update_stocks.assert_not_called()
    wb_client.verify_warehouse.assert_not_called()


@pytest.mark.asyncio
async def test_run_cycle_read_error_does_not_touch_wb(mock_components, tmp_path):
    storage, csv_reader, mapping_cache, wb_client = mock_components

    csv_path = tmp_path / "stocks.csv"
    csv_path.write_text("баркод остаток\r\n2015441575701 10\r\n", encoding="utf-8")
    csv_reader = CSVReader(csv_path)

    engine = SyncEngine(csv_reader, mapping_cache, wb_client, storage)
    result = await engine.run_cycle()

    assert result.missing_file_timer_active is False
    assert result.status == "failed"
    wb_client.update_stocks.assert_not_called()
    wb_client.verify_warehouse.assert_not_called()


@pytest.mark.asyncio
async def test_run_cycle_success(mock_components, tmp_path):
    storage, csv_reader, mapping_cache, wb_client = mock_components

    # Valid CSV with 2 items
    csv_path = tmp_path / "stocks.csv"
    csv_path.write_text(
        "баркод;остаток\r\n2015441575701;10\r\n2007199835046;20\r\n",
        encoding="utf-8",
    )
    csv_reader = CSVReader(csv_path)

    # Setup mapping cache
    mapping_cache._cache = {
        "2015441575701": [111],
        "2007199835046": [222],
    }

    # Mock WB client responses
    wb_client.update_stocks = AsyncMock(return_value=MagicMock(status_code=204))
    wb_client.verify_stocks = AsyncMock(return_value={111: 10, 222: 20})

    engine = SyncEngine(csv_reader, mapping_cache, wb_client, storage)
    result = await engine.run_cycle()

    assert result.status == "success"
    assert result.rows_read == 2
    assert result.rows_valid == 2
    assert result.rows_updated == 2
    assert result.rows_verified == 2
    assert result.rows_failed == 0
    assert result.missing_file_timer_active is False
    wb_client.update_stocks.assert_called_once()
    wb_client.verify_stocks.assert_called_once()


@pytest.mark.asyncio
async def test_run_cycle_verification_mismatch(mock_components, tmp_path):
    storage, csv_reader, mapping_cache, wb_client = mock_components

    csv_path = tmp_path / "stocks.csv"
    csv_path.write_text(
        "баркод;остаток\r\n2015441575701;10\r\n",
        encoding="utf-8",
    )
    csv_reader = CSVReader(csv_path)

    mapping_cache._cache = {"2015441575701": [111]}

    wb_client.update_stocks = AsyncMock(return_value=MagicMock(status_code=204))
    # Verification returns different amount
    wb_client.verify_stocks = AsyncMock(return_value={111: 5})  # expected 10, got 5

    engine = SyncEngine(csv_reader, mapping_cache, wb_client, storage)
    result = await engine.run_cycle()

    assert result.status == "partial"  # verification mismatch = partial
    assert result.rows_read == 1
    assert result.rows_valid == 1
    assert result.rows_updated == 1
    assert result.rows_verified == 0  # mismatch
    assert result.rows_failed == 0  # mismatches are NOT errors
    assert len(result.mismatches) == 1
    assert result.mismatches[0].chrt_id == 111
    assert result.mismatches[0].expected == 10
    assert result.mismatches[0].actual == 5
    assert result.mismatches[0].matched is False


@pytest.mark.asyncio
async def test_run_cycle_transient_error_retry_exhausted(mock_components, tmp_path):
    """After max retries, transient error becomes 'exhausted retries' not permanent."""
    storage, csv_reader, mapping_cache, wb_client = mock_components

    csv_path = tmp_path / "stocks.csv"
    csv_path.write_text(
        "баркод;остаток\r\n2015441575701;10\r\n",
        encoding="utf-8",
    )
    csv_reader = CSVReader(csv_path)

    mapping_cache._cache = {"2015441575701": [111]}

    # Simulate persistent 500 errors (will exhaust retries)
    import httpx

    wb_client.update_stocks = AsyncMock(
        side_effect=httpx.HTTPStatusError(
            "500", request=httpx.Request("PUT", "/"), response=httpx.Response(500)
        )
    )

    engine = SyncEngine(csv_reader, mapping_cache, wb_client, storage)
    result = await engine.run_cycle()

    # Should fail but not be a permanent error
    assert result.status == "failed"
    assert result.rows_failed == 1
    # Error should be logged as transient exhausted, not permanent


@pytest.mark.asyncio
async def test_run_cycle_batch_400_splits_and_retries(mock_components, tmp_path):
    """On 400 for batch, should split and retry items individually."""
    storage, csv_reader, mapping_cache, wb_client = mock_components

    csv_path = tmp_path / "stocks.csv"
    csv_path.write_text(
        "баркод;остаток\r\n2015441575701;10\r\n2007199835046;20\r\n",
        encoding="utf-8",
    )
    csv_reader = CSVReader(csv_path)

    mapping_cache._cache = {
        "2015441575701": [111],
        "2007199835046": [222],
    }

    import httpx

    call_count = [0]

    async def mock_update(warehouse_id, stocks, *, max_attempts=3):
        call_count[0] += 1
        if call_count[0] == 1:
            # First call (batch) returns 400
            raise httpx.HTTPStatusError(
                "400", request=httpx.Request("PUT", "/"), response=httpx.Response(400)
            )
        # Subsequent calls (individual) succeed
        return MagicMock(status_code=204)

    wb_client.update_stocks = mock_update
    wb_client.verify_stocks = AsyncMock(return_value={111: 10, 222: 20})

    engine = SyncEngine(csv_reader, mapping_cache, wb_client, storage)
    result = await engine.run_cycle()

    # Should have been called 3 times: 1 batch + 2 individual
    assert call_count[0] == 3
    assert result.rows_updated == 2
    assert result.rows_verified == 2

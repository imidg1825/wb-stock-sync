import asyncio
import json
from datetime import UTC, datetime
from unittest.mock import AsyncMock

import httpx
import pytest

from wb_stock_sync.config import get_settings, settings
from wb_stock_sync.services.csv_reader import CSVReader
from wb_stock_sync.services.mapping_cache import MappingCache
from wb_stock_sync.services.status_service import StatusService
from wb_stock_sync.services.sync_engine import SyncEngine
from wb_stock_sync.services.wb_client import WBClient
from wb_stock_sync.storage.sqlite import SQLiteStorage

HEADER = "баркод;остаток\n"
WH = 564411


@pytest.fixture
def scenario(tmp_path):
    source = tmp_path / "stocks.csv"
    storage = SQLiteStorage(tmp_path / "history.db")
    cache = MappingCache(storage)
    cache._cache = {"2015441575701": [111], "2007199835046": [222], "2015441575702": [111]}
    cache._last_refresh = datetime.now(UTC).timestamp()
    api = AsyncMock(spec=WBClient)
    api.verify_warehouse.return_value = True
    api.update_stocks.return_value = httpx.Response(204)
    return source, storage, cache, api


def _engine(path, cache, api, db):
    return SyncEngine(CSVReader(path), cache, api, db)


@pytest.mark.asyncio
@pytest.mark.parametrize("actual", [{111: 0}, httpx.ReadTimeout("mock failure")])
async def test_verification_counts_only_known_equal_items(scenario, actual):
    path, db, cache, api = scenario
    path.write_text(HEADER + "2015441575701;0\n2007199835046;0\n", encoding="utf-8")
    if isinstance(actual, Exception):
        api.verify_stocks.side_effect = actual
    else:
        api.verify_stocks.return_value = actual
    run = await _engine(path, cache, api, db).run_cycle()
    assert run.rows_updated == 2
    assert run.rows_verified == (1 if isinstance(actual, dict) else 0)
    assert run.rows_failed == 0
    assert run.rows_verify_failed == 2 - run.rows_verified
    assert run.mismatches == []
    assert run.status == "partial"


@pytest.mark.asyncio
async def test_aliases_with_conflicting_amounts_never_reach_put(scenario):
    path, db, cache, api = scenario
    path.write_text(
        HEADER + "2015441575701;9\n2015441575702;10\n2007199835046;1\n2007199835046;1\n",
        encoding="utf-8",
    )
    api.verify_stocks.return_value = {222: 1}
    run = await _engine(path, cache, api, db).run_cycle()
    assert api.update_stocks.await_args.args == (WH, [{"chrtId": 222, "amount": 1}])
    assert [row.row_number for row in run.errors] == [1, 2]
    assert (run.rows_read, run.rows_valid, run.rows_skipped, run.rows_duplicates) == (4, 1, 2, 1)


@pytest.mark.asyncio
async def test_conflicting_barcode_cannot_be_bypassed_by_alias(scenario):
    path, db, cache, api = scenario
    path.write_text(
        HEADER + "2015441575701;9\n2015441575701;10\n2015441575702;9\n", encoding="utf-8"
    )
    api.verify_stocks.return_value = {111: 9}
    run = await _engine(path, cache, api, db).run_cycle()
    assert run.status == "failed"
    assert run.rows_skipped == 3
    api.update_stocks.assert_not_awaited()


@pytest.mark.asyncio
async def test_missing_file_fails_immediately_without_marketplace_calls(scenario):
    path, db, cache, api = scenario
    assert not path.exists()
    run = await _engine(path, cache, api, db).run_cycle()
    assert run.status == "failed"
    assert not run.missing_file_timer_active
    assert run.missing_file_timer_remaining_sec is None
    assert any("отсутствует" in error.details for error in run.errors)
    api.verify_warehouse.assert_not_awaited()
    api.update_stocks.assert_not_awaited()
    api.verify_stocks.assert_not_awaited()
    status = StatusService(db, _engine(path, cache, api, db)).get_status()
    assert status.service_status == "failed"
    assert any("отсутствует" in row.details for row in status.problematic_rows)


@pytest.mark.asyncio
async def test_zero_byte_file_fails_immediately_without_marketplace_calls(scenario):
    path, db, cache, api = scenario
    path.write_bytes(b"")
    run = await _engine(path, cache, api, db).run_cycle()
    assert run.status == "failed"
    assert not run.missing_file_timer_active
    assert any("0 байт" in error.details for error in run.errors)
    api.verify_warehouse.assert_not_awaited()
    api.update_stocks.assert_not_awaited()


@pytest.mark.asyncio
async def test_header_only_file_fails_immediately_without_marketplace_calls(scenario):
    path, db, cache, api = scenario
    path.write_text(HEADER, encoding="utf-8")
    run = await _engine(path, cache, api, db).run_cycle()
    assert run.status == "failed"
    assert not run.missing_file_timer_active
    assert any("только заголовок" in error.details for error in run.errors)
    api.verify_warehouse.assert_not_awaited()
    api.update_stocks.assert_not_awaited()


@pytest.mark.asyncio
async def test_damaged_csv_does_not_touch_wb(scenario):
    path, db, cache, api = scenario
    path.write_text("баркод остаток\n2015441575701 10\n", encoding="utf-8")
    run = await _engine(path, cache, api, db).run_cycle()
    assert run.status == "failed"
    assert any("CSV не прочитан" in error.details for error in run.errors)
    api.verify_warehouse.assert_not_awaited()
    api.update_stocks.assert_not_awaited()


@pytest.mark.asyncio
async def test_csv_without_valid_product_rows_does_not_put(scenario):
    path, db, cache, api = scenario
    path.write_text(HEADER + "absent;NaN\nbad;1.5\n", encoding="utf-8")
    run = await _engine(path, cache, api, db).run_cycle()
    assert run.status == "failed"
    assert run.rows_valid == 0
    assert run.rows_skipped == 2
    api.verify_warehouse.assert_not_awaited()
    api.update_stocks.assert_not_awaited()


@pytest.mark.asyncio
async def test_valid_zero_amount_updates_single_sku(scenario):
    path, db, cache, api = scenario
    path.write_text(HEADER + "2015441575701;0\n", encoding="utf-8")
    api.verify_stocks.return_value = {111: 0}
    run = await _engine(path, cache, api, db).run_cycle()
    assert run.status == "success"
    assert api.update_stocks.await_args.args == (WH, [{"chrtId": 111, "amount": 0}])
    assert api.verify_stocks.await_args.args == (WH, [111])


@pytest.mark.asyncio
async def test_sync_resumes_after_blocking_export_problem(scenario):
    path, db, cache, api = scenario
    path.write_text(HEADER, encoding="utf-8")
    blocked = await _engine(path, cache, api, db).run_cycle()
    assert blocked.status == "failed"
    api.update_stocks.assert_not_awaited()

    path.write_text(HEADER + "2015441575701;8\n", encoding="utf-8")
    api.verify_stocks.return_value = {111: 8}
    recovered = await _engine(path, cache, api, db).run_cycle()
    assert recovered.status == "success"
    assert recovered.rows_verified == 1
    assert api.update_stocks.await_count == 1


@pytest.mark.asyncio
async def test_batch_limit_and_shared_diagnostic_budget(scenario, monkeypatch):
    path, db, cache, api = scenario
    barcodes = [str(2000000000000 + i) for i in range(1, 1003)]
    path.write_text(HEADER + "".join(f"{barcode};1\n" for barcode in barcodes), encoding="utf-8")
    cache._cache = {barcode: [i] for i, barcode in enumerate(barcodes, start=1)}
    monkeypatch.setattr(get_settings(), "max_diagnostic_requests_per_cycle", 1)
    batches = []

    async def put(warehouse_id, stocks, *, max_attempts=3):
        batches.append((warehouse_id, len(stocks), max_attempts))
        if len(stocks) > 1:
            raise httpx.HTTPStatusError(
                "rejected payload",
                request=httpx.Request("PUT", "https://marketplace.test"),
                response=httpx.Response(400),
            )
        return httpx.Response(204)

    api.update_stocks.side_effect = put
    api.verify_stocks.return_value = {1: 1}
    run = await _engine(path, cache, api, db).run_cycle()
    assert batches == [(WH, 1000, 3), (WH, 1, 1), (WH, 2, 3)]
    assert run.rows_updated == run.rows_verified == 1
    assert run.rows_failed == 1001
    assert api.verify_stocks.await_args.args == (WH, [1])


@pytest.mark.asyncio
async def test_wrong_warehouse_preflight_prevents_write(scenario):
    path, db, cache, api = scenario
    path.write_text(HEADER + "2015441575701;8\n", encoding="utf-8")
    api.verify_warehouse.return_value = False
    assert (await _engine(path, cache, api, db).run_cycle()).status == "failed"
    api.update_stocks.assert_not_awaited()


@pytest.mark.asyncio
async def test_cycle_cancellation_persists_terminal_state(scenario):
    path, db, cache, api = scenario
    path.write_text(HEADER + "2015441575701;8\n", encoding="utf-8")
    entered = asyncio.Event()

    async def wait(*args):
        entered.set()
        await asyncio.Future()

    api.update_stocks.side_effect = wait
    engine = _engine(path, cache, api, db)
    task = asyncio.create_task(engine.run_cycle())
    await asyncio.wait_for(entered.wait(), 1)
    queued = asyncio.create_task(engine.run_cycle())
    await asyncio.sleep(0)
    assert api.update_stocks.await_count == 1
    queued.cancel()
    task.cancel()
    for pending in (queued, task):
        with pytest.raises(asyncio.CancelledError):
            await pending
    assert db.get_last_sync()["status"] == "failed"
    assert db.get_last_sync()["finished_at"] is not None


@pytest.mark.asyncio
async def test_successful_update_uses_real_http_contract(scenario, respx_mock):
    path, db, cache, _ = scenario
    endpoint = f"{settings.wb_marketplace_url}/api/v3/stocks/564411"
    respx_mock.get(f"{settings.wb_marketplace_url}/api/v3/warehouses").respond(
        200, json=[{"id": WH}]
    )
    route = respx_mock.put(endpoint).respond(204)
    respx_mock.post(endpoint).respond(200, json={"stocks": [{"chrtId": 111, "amount": 10}]})
    path.write_text(HEADER + "2015441575701;10\n", encoding="utf-8")
    async with WBClient() as api:
        result = await SyncEngine(CSVReader(path), cache, api, db).run_cycle()
    assert result.status == "success"
    assert route.call_count == 1
    assert json.loads(route.calls.last.request.content) == {
        "stocks": [{"chrtId": 111, "amount": 10}]
    }

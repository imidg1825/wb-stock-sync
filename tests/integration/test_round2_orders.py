from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest

from wb_stock_sync.config import Settings
from wb_stock_sync.services.csv_reader import CSVReader
from wb_stock_sync.services.mapping_cache import MappingCache
from wb_stock_sync.services.sync_engine import SyncEngine
from wb_stock_sync.storage.sqlite import SQLiteStorage

NOW = datetime(2026, 12, 4, 17, tzinfo=UTC)
CSV = "баркод;склад;остаток\n2015441575701;Основной;2\n2015441575701;Химки;1\n"


def order(order_id, warehouse, *, age=1):
    return {
        "id": order_id,
        "warehouseId": warehouse,
        "chrtId": 111,
        "article": "ordinary",
        "createdAt": (NOW - timedelta(days=age)).isoformat(),
        "deliveryType": "fbs",
        "supplyId": None,
        "cargoType": 1,
        "crossBorderType": 0,
    }


@pytest.mark.asyncio
async def test_orders_survive_restart_and_use_the_unmodified_csv(tmp_path):
    from wb_stock_sync.services.orders import OrderTracker

    client = SimpleNamespace(
        list_orders=AsyncMock(return_value=[order(1, 564411), order(2, 853138)]),
        list_new_orders=AsyncMock(return_value=[order(1, 564411)]),
        list_supplies=AsyncMock(return_value=[]),
        order_statuses=AsyncMock(return_value={1: ("new", "waiting"), 2: ("confirm", "waiting")}),
    )

    async def per_batch(ids):
        return {key: client.order_statuses.return_value[key] for key in ids}

    client.order_statuses.side_effect = per_batch
    path = tmp_path / "round2.db"
    first = SQLiteStorage(path)
    tracker = OrderTracker(first, client, "test")
    orders, errors = await tracker.refresh({564411, 853138}, NOW)
    assert not errors
    assert {key: [o.order_id for o in value if o.counted] for key, value in orders.items()} == {
        564411: [1],
        853138: [2],
    }
    first.close()
    client.list_orders.return_value = [order(3, 853138, age=0), order(4, 564411, age=0)]
    client.list_new_orders.return_value = []
    client.order_statuses.return_value = {
        1: ("confirm", "declined_by_client"),
        2: ("complete", "sold"),
        3: ("new", "waiting"),
        4: ("complete", "sold"),
    }
    second = SQLiteStorage(path)
    orders, errors = await OrderTracker(second, client, "test").refresh(
        {564411, 853138}, NOW + timedelta(minutes=1)
    )
    assert not errors
    assert {key: [o.order_id for o in value if o.counted] for key, value in orders.items()} == {
        564411: [4],
        853138: [2, 3],
    }


@pytest.mark.asyncio
async def test_engine_writes_independent_amounts_and_fails_closed(tmp_path):
    from wb_stock_sync.services.orders import OrderTracker

    csv = tmp_path / "stocks.csv"
    csv.write_text(CSV, encoding="utf-8")
    storage = SQLiteStorage(tmp_path / "test.db")
    cache = MappingCache(storage)
    cache._cache = {"2015441575701": [111]}
    cache.is_stale = lambda _: False
    writes = {}

    async def put(warehouse, payload):
        writes[warehouse] = payload[0]["amount"]
        return httpx.Response(204)

    async def verify(warehouse, ids):
        return {ids[0]: writes[warehouse]}

    client = SimpleNamespace(
        verify_warehouse=AsyncMock(return_value=True),
        get_warehouses=AsyncMock(return_value=[{"id": 564411}, {"id": 853138}]),
        update_stocks=put,
        verify_stocks=verify,
        list_orders=AsyncMock(return_value=[order(1, 564411), order(2, 853138), order(3, 853138)]),
        list_new_orders=AsyncMock(return_value=[]),
        list_supplies=AsyncMock(return_value=[]),
        order_statuses=AsyncMock(return_value={i: ("confirm", "waiting") for i in [1, 2, 3]}),
    )

    async def per_batch(ids):
        return {key: client.order_statuses.return_value[key] for key in ids}

    client.order_statuses.side_effect = per_batch
    engine = SyncEngine(
        CSVReader(csv),
        cache,
        client,
        storage,
        config=Settings(wb_warehouse_id=564411),
        order_tracker=OrderTracker(storage, client, "test"),
    )
    for _ in range(2):
        writes.clear()
        result = await engine.run_cycle()
        assert writes == {564411: 1, 853138: 0}
        assert result.rows_verified == 2
        assert result.round2["warehouses"]["853138"]["orders"] == 2

    async def status(ids):
        if 2 in ids:
            raise httpx.ReadTimeout("mock")
        return {1: ("new", "waiting")}

    client.order_statuses.side_effect = status
    writes.clear()
    result = await engine.run_cycle()
    assert writes == {564411: 1}
    assert result.status == "partial"

    client.list_orders.side_effect = httpx.ReadTimeout("mock")
    writes.clear()
    assert (await engine.run_cycle()).status == "failed"
    assert writes == {}


@pytest.mark.asyncio
async def test_bootstrap_finds_older_active_orders_via_open_supply(tmp_path):
    from wb_stock_sync.services.orders import OrderTracker

    older = order(88, 853138, age=40)

    async def history(date_from, date_to):
        created = (NOW - timedelta(days=40)).timestamp()
        return [older] if date_from <= created <= date_to else []

    client = SimpleNamespace(
        list_orders=history,
        list_new_orders=AsyncMock(return_value=[]),
        list_supplies=AsyncMock(return_value=[{"id": "WB-GI-99", "done": False}]),
        supply_order_ids=AsyncMock(return_value={88}),
        order_statuses=AsyncMock(return_value={88: ("confirm", "waiting")}),
    )
    tracker = OrderTracker(SQLiteStorage(tmp_path / "test.db"), client, "test")
    orders, errors = await tracker.refresh({564411, 853138}, NOW)
    assert not errors
    assert [entry.order_id for entry in orders[853138] if entry.counted] == [88]

    client.supply_order_ids.return_value = {88, 99}
    unknown = OrderTracker(SQLiteStorage(tmp_path / "unknown.db"), client, "test")
    orders, errors = await unknown.refresh({564411, 853138}, NOW)
    assert not orders
    assert set(errors) == {564411, 853138}


@pytest.mark.asyncio
async def test_bootstrap_does_not_forget_invalid_older_supply_order_on_restart(tmp_path):
    from wb_stock_sync.services.orders import OrderTracker

    older = order(88, 853138, age=40)

    async def history(date_from, date_to):
        created = (NOW - timedelta(days=40)).timestamp()
        return [older.copy()] if date_from <= created <= date_to else []

    client = SimpleNamespace(
        list_orders=history,
        list_new_orders=AsyncMock(return_value=[]),
        list_supplies=AsyncMock(return_value=[{"id": "WB-GI-99", "done": False}]),
        supply_order_ids=AsyncMock(return_value={88}),
        order_statuses=AsyncMock(return_value={88: ("confirm", "waiting")}),
    )
    path = tmp_path / "round2.db"
    older["chrtId"] = None
    with_first_db = SQLiteStorage(path)
    _, errors = await OrderTracker(with_first_db, client, "test").refresh({853138}, NOW)
    assert 853138 in errors
    with_first_db.close()
    # WB no longer reports the supply as open, but its unresolved order must not disappear.
    client.list_supplies.return_value = []
    second = OrderTracker(SQLiteStorage(path), client, "test")
    _, errors = await second.refresh({853138}, NOW + timedelta(minutes=1))
    assert 853138 in errors
    older["chrtId"] = 111
    orders, errors = await second.refresh({853138}, NOW + timedelta(minutes=2))
    assert not errors
    assert [entry.order_id for entry in orders[853138] if entry.counted] == [88]


@pytest.mark.asyncio
async def test_fixed_export_cutoff_includes_sales_before_worker_start(tmp_path):
    from wb_stock_sync.services.orders import OrderTracker

    client = SimpleNamespace(
        list_orders=AsyncMock(return_value=[order(1, 853138, age=1), order(2, 853138, age=3)]),
        list_new_orders=AsyncMock(return_value=[]),
        list_supplies=AsyncMock(return_value=[]),
        order_statuses=AsyncMock(return_value={1: ("complete", "sold"), 2: ("complete", "sold")}),
    )
    tracker = OrderTracker(SQLiteStorage(tmp_path / "test.db"), client, "test")
    cutoff = NOW - timedelta(days=2)
    orders, errors = await tracker.refresh({853138}, NOW, snapshot=("original", cutoff))
    assert not errors
    assert [entry.order_id for entry in orders[853138] if entry.counted] == [1]
    client.list_orders.reset_mock()
    orders, errors = await tracker.refresh({853138}, NOW, snapshot=("changed", cutoff))
    assert not orders and 853138 in errors
    client.list_orders.assert_not_called()


@pytest.mark.asyncio
async def test_supplies_list_405_does_not_block_reliable_order_stock(tmp_path):
    from wb_stock_sync.services.orders import OrderTracker
    from wb_stock_sync.services.wb_client import SuppliesListUnsupported

    csv = tmp_path / "stocks.csv"
    csv.write_text(CSV, encoding="utf-8")
    storage = SQLiteStorage(tmp_path / "test.db")
    cache = MappingCache(storage)
    cache._cache = {"2015441575701": [111]}
    cache.is_stale = lambda _: False
    writes = {}

    async def put(warehouse, payload):
        writes[warehouse] = payload[0]["amount"]
        return httpx.Response(204)

    async def verify(warehouse, ids):
        return {ids[0]: writes[warehouse]}

    client = SimpleNamespace(
        verify_warehouse=AsyncMock(return_value=True),
        get_warehouses=AsyncMock(return_value=[{"id": 564411}, {"id": 853138}]),
        update_stocks=put,
        verify_stocks=verify,
        list_orders=AsyncMock(return_value=[order(1, 564411), order(2, 853138)]),
        list_new_orders=AsyncMock(return_value=[]),
        list_supplies=AsyncMock(side_effect=SuppliesListUnsupported("Список поставок недоступен")),
        order_statuses=AsyncMock(return_value={1: ("new", "waiting"), 2: ("confirm", "waiting")}),
    )

    async def per_batch(ids):
        return {key: client.order_statuses.return_value[key] for key in ids}

    client.order_statuses.side_effect = per_batch
    engine = SyncEngine(
        CSVReader(csv),
        cache,
        client,
        storage,
        config=Settings(wb_warehouse_id=564411),
        order_tracker=OrderTracker(storage, client, "test"),
    )
    result = await engine.run_cycle()
    assert writes == {564411: 1, 853138: 0}
    assert result.rows_verified == 2
    assert result.round2["warehouses"]["564411"]["orders"] == 1
    assert result.round2["warehouses"]["853138"]["orders"] == 1

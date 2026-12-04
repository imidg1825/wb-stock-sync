"""Synthetic, offline demonstration runtime for portfolio showcases.

Reuses SyncEngine / OrderTracker / MarkingService. Never opens a live WB HTTP client,
never reads the working .env, and never touches wb_sync.db.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from time import time
from typing import Any

import httpx
import uvicorn

from wb_stock_sync.config import ALLOWED_WAREHOUSE_ID, KHIMKI_WAREHOUSE_ID, Settings
from wb_stock_sync.services.csv_reader import CSVReader
from wb_stock_sync.services.mapping_cache import MappingCache
from wb_stock_sync.services.marking import MarkingService
from wb_stock_sync.services.orders import OrderTracker
from wb_stock_sync.services.status_service import StatusService
from wb_stock_sync.services.sync_engine import SyncEngine
from wb_stock_sync.storage.sqlite import SQLiteStorage
from wb_stock_sync.utils.logging import setup_logging

DEMO_TOKEN = "demo_token"
DEMO_PORT = 8082

ORDINARY_SKU = "2015441575701"
ORDINARY_CHRT = 11111
MARKED_SKU = "0000000000116"
MARKED_CHRT = 501
MARKED_ARTICLE = "TS-0298"
MISSING_SKU = "0000000000109"
MISSING_CHRT = 502
MISSING_ARTICLE = "TS-0499"
MARKED_GTIN = "00000000000116"
MARKED_CODE = f"01{MARKED_GTIN}21ZZ00000000001\x1d93Fake"

DEMO_CSV = (
    "баркод;склад;остаток\n"
    f"{ORDINARY_SKU};Основной;10\n"
    f"{ORDINARY_SKU};Химки;8\n"
    f"{MARKED_SKU};Химки;5\n"
    f"{MISSING_SKU};Основной;3\n"
)

DEMO_CARDS = [
    {
        "vendorCode": "ordinary",
        "sizes": [{"chrtID": ORDINARY_CHRT, "skus": [ORDINARY_SKU]}],
    },
    {
        "vendorCode": MARKED_ARTICLE,
        "sizes": [{"chrtID": MARKED_CHRT, "skus": [MARKED_SKU]}],
    },
    {
        "vendorCode": MISSING_ARTICLE,
        "sizes": [{"chrtID": MISSING_CHRT, "skus": [MISSING_SKU]}],
    },
]


def ensure_demo_fixtures(root: Path) -> tuple[Path, Path]:
    """Create synthetic CSV/codes under the demo root only when absent."""
    csv_path = root / "demo_stocks.csv"
    codes_path = root / "demo_marking_codes.txt"
    if not csv_path.exists():
        csv_path.write_text(DEMO_CSV, encoding="utf-8")
    if not codes_path.exists():
        codes_path.write_bytes(("\ufeff" + MARKED_CODE + "\r\n").encode("utf-8"))
    return csv_path, codes_path


def build_demo_settings(root: Path) -> Settings:
    """Construct demo settings without pydantic env/.env loading."""
    csv_path, codes_path = ensure_demo_fixtures(root)
    return Settings.model_construct(
        wb_api_token=DEMO_TOKEN,
        wb_marketplace_url="https://marketplace-api.demo.test",
        wb_content_url="https://content-api.demo.test",
        wb_common_url="https://common-api.demo.test",
        wb_warehouse_id=ALLOWED_WAREHOUSE_ID,
        stocks_csv_path=csv_path.resolve(),
        marking_codes_path=codes_path.resolve(),
        db_path=(root / "demo.db").resolve(),
        log_path=(root / "demo.log").resolve(),
        status_port=DEMO_PORT,
        status_host="127.0.0.1",
        telegram_enabled=False,
        telegram_bot_token="",
        telegram_chat_id="",
        sync_interval_seconds=8,
        mapping_cache_refresh_hours=24,
        max_diagnostic_requests_per_cycle=10,
        log_level="INFO",
        stocks_snapshot_at=None,
        telegram_trust_env=False,
    )


def _order(
    order_id: int,
    warehouse_id: int,
    chrt_id: int,
    article: str,
    *,
    age_hours: int = 2,
    optional_meta: list[str] | None = None,
    supply_id: str | None = None,
) -> dict:
    return {
        "id": order_id,
        "warehouseId": warehouse_id,
        "chrtId": chrt_id,
        "article": article,
        "createdAt": (datetime.now(UTC) - timedelta(hours=age_hours)).isoformat(),
        "deliveryType": "fbs",
        "supplyId": supply_id,
        "cargoType": 1,
        "crossBorderType": 0,
        "options": {"isB2B": False},
        "optionalMeta": optional_meta or [],
        "requiredMeta": [],
    }


@dataclass
class DemoMarketplace:
    """Local WB API imitation used only by the demonstration runtime."""

    stocks: dict[int, dict[int, int]] = field(
        default_factory=lambda: {
            ALLOWED_WAREHOUSE_ID: {ORDINARY_CHRT: 10, MISSING_CHRT: 3},
            KHIMKI_WAREHOUSE_ID: {ORDINARY_CHRT: 8, MARKED_CHRT: 5},
        }
    )
    orders: dict[int, dict] = field(default_factory=dict)
    statuses: dict[int, tuple[str, str]] = field(default_factory=dict)
    supplies: dict[str, dict] = field(default_factory=dict)
    members: dict[str, set[int]] = field(default_factory=dict)
    metadata: dict[int, list[str]] = field(default_factory=dict)
    fail_orders: bool = False
    duplicate_verify_rows: bool = False
    _http: Any = None
    _client: Any = None

    async def get_warehouses(self) -> list[dict]:
        return [
            {"id": ALLOWED_WAREHOUSE_ID, "name": "Основной склад"},
            {"id": KHIMKI_WAREHOUSE_ID, "name": "Химки"},
        ]

    async def verify_warehouse(self) -> bool:
        return True

    async def fetch_all_cards(self):
        yield DEMO_CARDS

    async def update_stocks(
        self,
        warehouse_id: int,
        stocks: list[dict],
        *,
        max_attempts: int = 3,
        before_send=None,
    ) -> httpx.Response:
        bucket = self.stocks.setdefault(warehouse_id, {})
        for row in stocks:
            bucket[row["chrtId"]] = row["amount"]
        return httpx.Response(204)

    async def verify_stocks(self, warehouse_id: int, chrt_ids: list[int]) -> dict[int, int]:
        bucket = self.stocks.get(warehouse_id, {})
        rows = []
        for chrt_id in chrt_ids:
            amount = bucket.get(chrt_id, 0)
            rows.append({"chrtId": chrt_id, "amount": amount})
            if self.duplicate_verify_rows:
                rows.append({"chrtId": chrt_id, "amount": amount})
        # Mirror WBClient semantics: identical duplicates collapse to one value.
        result: dict[int, int] = {}
        for item in rows:
            previous = result.get(item["chrtId"])
            if previous is not None and previous != item["amount"]:
                raise ValueError("Конфликтующие остатки для одного chrtId в ответе POST /stocks")
            result[item["chrtId"]] = item["amount"]
        return result

    async def list_new_orders(self) -> list[dict]:
        if self.fail_orders:
            raise httpx.ReadTimeout("demo injected failure")
        return [
            dict(row)
            for oid, row in self.orders.items()
            if self.statuses.get(oid, ("new", "waiting"))[0] == "new"
        ]

    async def list_orders(self, date_from: int, date_to: int) -> list[dict]:
        if self.fail_orders:
            raise httpx.ReadTimeout("demo injected failure")
        out = []
        for row in self.orders.values():
            created = datetime.fromisoformat(row["createdAt"]).timestamp()
            if date_from <= created <= date_to:
                out.append(dict(row))
        return out

    async def order_statuses(self, order_ids: list[int]) -> dict[int, tuple[str, str]]:
        return {oid: self.statuses.get(oid, ("new", "waiting")) for oid in order_ids}

    async def list_supplies(self) -> list[dict]:
        return list(self.supplies.values())

    async def create_supply(self, name: str) -> str:
        supply_id = f"WB-GI-DEMO-{len(self.supplies) + 1}"
        self.supplies[supply_id] = {
            "id": supply_id,
            "name": name,
            "done": False,
            "cargoType": 1,
            "crossBorderType": 0,
            "isB2b": False,
        }
        self.members[supply_id] = set()
        return supply_id

    async def supply_details(self, supply_id: str) -> dict:
        return dict(self.supplies[supply_id])

    async def supply_order_ids(self, supply_id: str) -> set[int]:
        return set(self.members.get(supply_id, ()))

    async def orders_claiming_supply(self, supply_id: str) -> set[int]:
        return {oid for oid, row in self.orders.items() if row.get("supplyId") == supply_id}

    async def add_supply_orders(self, supply_id: str, order_ids: list[int]) -> None:
        members = self.members.setdefault(supply_id, set())
        for oid in order_ids:
            members.add(oid)
            self.statuses[oid] = ("confirm", "waiting")
            if oid in self.orders:
                self.orders[oid]["supplyId"] = supply_id

    async def order_sgtin(self, order_id: int) -> list[str] | None:
        return list(self.metadata.get(order_id, []))

    async def set_order_sgtin(self, order_id: int, code: str) -> None:
        self.metadata[order_id] = [code]


class DemoScenario:
    """Deterministic multi-tick story for the status panel."""

    def __init__(self, client: DemoMarketplace):
        self.client = client
        self.tick = 0
        self.total_ticks = 8

    def apply(self) -> str:
        """Mutate imitation state for the upcoming sync cycle. Returns phase name."""
        phase = {
            0: "baseline",
            1: "new_order",
            2: "stable_order",
            3: "cancel_order",
            4: "marking_success",
            5: "missing_code",
            6: "error",
            7: "recovery",
        }.get(self.tick % self.total_ticks, "baseline")

        if phase == "baseline":
            self.client.orders.clear()
            self.client.statuses.clear()
            self.client.fail_orders = False
        elif phase == "new_order":
            self.client.orders[1001] = _order(
                1001, ALLOWED_WAREHOUSE_ID, ORDINARY_CHRT, "ordinary", age_hours=3
            )
            self.client.statuses[1001] = ("new", "waiting")
        elif phase == "stable_order":
            self.client.statuses[1001] = ("confirm", "waiting")
        elif phase == "cancel_order":
            self.client.statuses[1001] = ("cancel", "canceled")
        elif phase == "marking_success":
            self.client.orders[2001] = _order(
                2001,
                KHIMKI_WAREHOUSE_ID,
                MARKED_CHRT,
                MARKED_ARTICLE,
                age_hours=1,
                optional_meta=["sgtin"],
            )
            self.client.statuses[2001] = ("new", "waiting")
        elif phase == "missing_code":
            self.client.orders[3001] = _order(
                3001,
                ALLOWED_WAREHOUSE_ID,
                MISSING_CHRT,
                MISSING_ARTICLE,
                age_hours=1,
                optional_meta=["sgtin"],
            )
            self.client.statuses[3001] = ("new", "waiting")
        elif phase == "error":
            self.client.fail_orders = True
        elif phase == "recovery":
            self.client.fail_orders = False
            # Keep prior synthetic orders so the panel stays informative after recovery.
            if 1001 not in self.client.orders:
                self.client.orders[1001] = _order(
                    1001, ALLOWED_WAREHOUSE_ID, ORDINARY_CHRT, "ordinary", age_hours=3
                )
                self.client.statuses[1001] = ("cancel", "canceled")
            if 2001 not in self.client.orders:
                self.client.orders[2001] = _order(
                    2001,
                    KHIMKI_WAREHOUSE_ID,
                    MARKED_CHRT,
                    MARKED_ARTICLE,
                    age_hours=1,
                    optional_meta=["sgtin"],
                )
                self.client.statuses[2001] = ("confirm", "waiting")

        self.tick += 1
        return phase


@dataclass
class DemoRuntime:
    root: Path
    settings: Settings
    storage: SQLiteStorage
    client: DemoMarketplace
    engine: SyncEngine
    scenario: DemoScenario
    status_service: StatusService
    logger: Any

    async def run_tick(self):
        phase = self.scenario.apply()
        result = await self.engine.run_cycle()
        # Attach phase for tests without polluting persisted JSON.
        result.round2 = dict(result.round2)
        result.round2["_demo_phase"] = phase
        return result

    async def aclose(self) -> None:
        self.storage.close()
        for handler in list(self.logger.handlers):
            self.logger.removeHandler(handler)
            handler.close()
        self.logger.propagate = True


async def build_demo_runtime(root: Path) -> DemoRuntime:
    root = Path(root).resolve()
    root.mkdir(parents=True, exist_ok=True)
    settings = build_demo_settings(root)
    logger = setup_logging(settings.log_path, settings.log_level, secrets=(settings.wb_api_token,))
    storage = SQLiteStorage(settings.db_path)
    client = DemoMarketplace()
    scope = storage.bind_fbs_account(
        settings.account_scope(ALLOWED_WAREHOUSE_ID),
        {
            settings.account_scope(warehouse)
            for warehouse in (ALLOWED_WAREHOUSE_ID, KHIMKI_WAREHOUSE_ID)
        },
    )
    mapping = MappingCache(storage, scope=settings.account_scope())
    # Prime catalog so the first cycle can mark without waiting on a stale empty cache.
    catalog = {
        ORDINARY_CHRT: ("ordinary", (ORDINARY_SKU,)),
        MARKED_CHRT: (MARKED_ARTICLE, (MARKED_SKU,)),
        MISSING_CHRT: (MISSING_ARTICLE, (MISSING_SKU,)),
    }
    mapping_data = {
        ORDINARY_SKU: [ORDINARY_CHRT],
        MARKED_SKU: [MARKED_CHRT],
        MISSING_SKU: [MISSING_CHRT],
    }
    storage.replace_mapping(mapping_data, time(), settings.account_scope(), catalog=catalog)
    mapping._cache = dict(mapping_data)
    mapping._catalog = dict(catalog)
    mapping.catalog_loaded = True
    mapping._last_refresh = time()

    engine = SyncEngine(
        CSVReader(settings.stocks_csv_path),
        mapping,
        client,
        storage,
        config=settings,
        order_tracker=OrderTracker(storage, client, scope),
        marking=MarkingService(storage, client, settings.marking_codes_path, scope),
    )
    scenario = DemoScenario(client)
    status_service = StatusService(storage, engine, is_demo=True)
    return DemoRuntime(
        root=root,
        settings=settings,
        storage=storage,
        client=client,
        engine=engine,
        scenario=scenario,
        status_service=status_service,
        logger=logger,
    )


async def run_demo_server(root: Path, *, cycle_seconds: float | None = None) -> None:
    """Serve the status page and advance the synthetic scenario in the background."""
    from wb_stock_sync.web import routes

    runtime = await build_demo_runtime(root)
    interval = float(
        cycle_seconds if cycle_seconds is not None else runtime.settings.sync_interval_seconds
    )
    routes.status_service = runtime.status_service

    # First tick so the panel is not empty on first open.
    await runtime.run_tick()

    async def loop() -> None:
        while True:
            await asyncio.sleep(interval)
            try:
                await runtime.run_tick()
            except Exception:
                runtime.logger.exception("Демо-цикл завершился ошибкой")

    task = asyncio.create_task(loop())
    config = uvicorn.Config(
        routes.app,
        host="127.0.0.1",
        port=runtime.settings.status_port,
        log_level="info",
        lifespan="off",
    )
    server = uvicorn.Server(config)
    try:
        print("\n" + "=" * 60)
        print("DEMO MODE — synthetic round-2 scenario")
        print(f"Status page: http://127.0.0.1:{runtime.settings.status_port}")
        print(f"DB: {runtime.settings.db_path}")
        print(f"Log: {runtime.settings.log_path}")
        print("Press Ctrl+C to stop")
        print("=" * 60 + "\n")
        await server.serve()
    finally:
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass
        routes.status_service = None
        await runtime.aclose()

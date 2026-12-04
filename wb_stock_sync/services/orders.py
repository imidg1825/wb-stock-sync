"""Reconcile FBS consumption against the same source inventory snapshot."""

import json
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING

import httpx

from wb_stock_sync.services.wb_client import SuppliesListUnsupported

if TYPE_CHECKING:
    from wb_stock_sync.services.wb_client import WBClient
    from wb_stock_sync.storage.sqlite import SQLiteStorage

_CANCELLED = {"canceled", "canceled_by_client", "declined_by_client", "defect"}
_SUPPLIER = {"new", "confirm", "complete", "cancel"}
_WB = _CANCELLED | {
    "waiting",
    "sorted",
    "sold",
    "ready_for_pickup",
    "postponed_delivery",
    "accepted_by_carrier",
    "sent_to_carrier",
}
_WINDOW = timedelta(days=29)  # less than the WB limit of 30 calendar days
_OVERLAP = timedelta(days=1)
_HISTORY = timedelta(days=88)  # stay within even the shortest three-calendar-month window
_ORDER_FIELDS = {
    "id",
    "warehouseId",
    "chrtId",
    "article",
    "createdAt",
    "deliveryType",
    "supplyId",
    "cargoType",
    "crossBorderType",
    "options",
    "requiredMeta",
    "optionalMeta",
}


@dataclass(frozen=True)
class Order:
    order_id: int
    warehouse_id: int
    chrt_id: int
    article: str
    supply_id: str | None
    cargo_type: int | None
    cross_border_type: int | None
    delivery_type: str | None
    supplier_status: str
    wb_status: str
    is_b2b: bool | None = None
    counted: bool = False
    marking_declared: bool = False


def _created(data: dict) -> int:
    value = data.get("createdAt")
    if not isinstance(value, str):
        raise TypeError("Отсутствует время создания задания")
    parsed = datetime.fromisoformat(value)
    if parsed.tzinfo is None:
        raise ValueError("Время задания не содержит часовой пояс")
    return int(parsed.timestamp())


def _order_id(value: object) -> bool:
    return type(value) is int and 0 < value < 2**63


def _has_order_date(data: dict) -> bool:
    try:
        _created(data)
    except (TypeError, ValueError, OverflowError, OSError):
        return False
    return True


def _read_order(data: dict, status: tuple[str, str], counted: bool) -> Order:
    options = data.get("options")
    article = data.get("article")
    supply = data.get("supplyId")
    delivery = data.get("deliveryType")
    cargo = data.get("cargoType")
    cross_border = data.get("crossBorderType")
    b2b = options.get("isB2B") if isinstance(options, dict) else None
    marking_declared = any(
        isinstance(details, list) and "sgtin" in details
        for details in (data.get("requiredMeta"), data.get("optionalMeta"))
    )
    return Order(
        data["id"],
        data["warehouseId"],
        data["chrtId"],
        article if isinstance(article, str) else "",
        supply if isinstance(supply, str) and supply else None,
        cargo if type(cargo) is int else None,
        cross_border if type(cross_border) is int else None,
        delivery if isinstance(delivery, str) else None,
        *status,
        is_b2b=b2b if type(b2b) is bool else None,
        counted=counted,
        marking_declared=marking_declared,
    )


class OrderTracker:
    """Persist one row per order and keep obligations when WB moves orders to a supply."""

    def __init__(self, storage: "SQLiteStorage", client: "WBClient", scope: str):
        self.storage = storage
        self.client = client
        self.scope = scope

    async def _include_open_supplies(
        self,
        sources: list[list[dict]],
        earliest: int,
        window: int,
        floor: int,
        warehouses: set[int],
    ) -> None:
        # A first launch has no local ledger. Open supplies identify older `confirm` orders
        # that neither /orders/new nor the recent history window necessarily returns.
        try:
            supplies = await self.client.list_supplies()
        except SuppliesListUnsupported:
            # Training hosts may expose only POST /api/v3/supplies. Skip optional bootstrap.
            return
        for supply in supplies:
            if type(supply.get("done")) is not bool:
                raise ValueError("Неизвестен статус поставки WB")
            if not supply["done"]:
                members = await self.client.supply_order_ids(supply.get("id"))
                with self.storage.transaction() as conn:
                    conn.executemany(
                        "INSERT OR IGNORE INTO fbs_bootstrap_pending VALUES (?, ?)",
                        ((self.scope, oid) for oid in members),
                    )
        with self.storage.transaction() as conn:
            open_orders = {
                row["order_id"]
                for row in conn.execute(
                    "SELECT order_id FROM fbs_bootstrap_pending WHERE scope = ?", (self.scope,)
                )
            }
        if not open_orders:
            return

        def ids(rows: list[dict]) -> set[int]:
            return {
                row["id"]
                for row in rows
                if _order_id(row.get("id"))
                and _order_id(row.get("warehouseId"))
                and (
                    row["warehouseId"] not in warehouses
                    or (_order_id(row.get("chrtId")) and _has_order_date(row))
                )
            }

        for rows in sources:
            open_orders.difference_update(ids(rows))
        while open_orders and earliest > floor:
            older = max(floor, earliest - window)
            rows = await self.client.list_orders(older, earliest)
            sources.append(rows)
            open_orders.difference_update(ids(rows))
            earliest = older
        if open_orders:
            raise ValueError("Не удалось сопоставить все задания открытых поставок")

    async def refresh(
        self,
        warehouses: set[int],
        now: datetime | None = None,
        *,
        snapshot: tuple[str, datetime] | None = None,
    ) -> tuple[dict[int, list[Order]], dict[int, str]]:
        now = now or datetime.now(UTC)
        end = int(now.timestamp())
        floor = int((now - _HISTORY).timestamp())
        cutoff = end
        with self.storage.transaction() as conn:
            checkpoint = conn.execute(
                "SELECT baseline, scanned_to FROM fbs_checkpoint WHERE scope = ?", (self.scope,)
            ).fetchone()
            if snapshot is not None:
                digest, exported_at = snapshot
                cutoff = int(exported_at.timestamp())
                registered = conn.execute(
                    "SELECT digest, cutoff FROM fbs_snapshot WHERE scope = ?", (self.scope,)
                ).fetchone()
                if cutoff > end:
                    return {}, dict.fromkeys(warehouses, "Дата выгрузки CSV находится в будущем")
                if registered is not None and registered["digest"] != digest:
                    return {}, dict.fromkeys(
                        warehouses, "Изменился исходный снимок CSV второго раунда"
                    )
                if registered is None:
                    conn.execute(
                        "INSERT INTO fbs_snapshot VALUES (?, ?, ?)", (self.scope, digest, cutoff)
                    )
                else:
                    cutoff = registered["cutoff"]
        baseline = (
            cutoff if snapshot is not None else (checkpoint["baseline"] if checkpoint else end)
        )
        start = (
            min(end - int(_OVERLAP.total_seconds()), checkpoint["scanned_to"] - 1)
            if checkpoint
            else min(cutoff, int((now - _WINDOW).timestamp()))
        )
        if start < floor:
            return {}, dict.fromkeys(warehouses, "История WB не покрывает период учёта заказов")
        incoming: dict[int, dict] = {}
        errors: dict[int, str] = {}
        try:
            # New orders are not time-bounded. All-orders adds already confirmed/shipped ones.
            sources = [await self.client.list_new_orders()]
            window = int(_WINDOW.total_seconds())
            earliest = start
            while start <= end:
                date_to = min(end, start + window)
                sources.append(await self.client.list_orders(start, date_to))
                if date_to == end:
                    break
                start = date_to  # overlap the boundary; order IDs deduplicate it
            if checkpoint is None:
                await self._include_open_supplies(sources, earliest, window, floor, warehouses)
            for source in sources:
                for data in source:
                    if not isinstance(data, dict) or not _order_id(data.get("warehouseId")):
                        raise ValueError("Некорректный склад в списке заданий")
                    warehouse = data["warehouseId"]
                    if warehouse not in warehouses:
                        continue
                    if not _order_id(data.get("id")) or not _order_id(data.get("chrtId")):
                        errors[warehouse] = "Некорректный идентификатор сборочного задания WB"
                        continue
                    if not _has_order_date(data):
                        errors[warehouse] = "Некорректная дата сборочного задания WB"
                        continue
                    old = incoming.get(data["id"])
                    if old and (old["warehouseId"], old["chrtId"]) != (
                        warehouse,
                        data["chrtId"],
                    ):
                        raise ValueError("Противоречивое сопоставление сборочного задания")
                    live = {key: data[key] for key in _ORDER_FIELDS if key in data}
                    if "options" in live:
                        options = live["options"]
                        live["options"] = (
                            {"isB2B": options["isB2B"]}
                            if isinstance(options, dict) and type(options.get("isB2B")) is bool
                            else {}
                        )
                    incoming[data["id"]] = {**(old or {}), **live}
        except (httpx.HTTPError, ValueError):
            return {}, {w: "Не удалось достоверно получить список заданий WB" for w in warehouses}

        with self.storage.transaction() as conn:
            for item, data in incoming.items():
                stored = conn.execute(
                    "SELECT warehouse_id, chrt_id, data FROM fbs_orders WHERE scope = ? AND order_id = ?",
                    (self.scope, item),
                ).fetchone()
                warehouse, chrt = data["warehouseId"], data["chrtId"]
                if stored is not None and (stored["warehouse_id"], stored["chrt_id"]) != (
                    warehouse,
                    chrt,
                ):
                    message = "Изменилось сопоставление сборочного задания WB"
                    errors[warehouse] = errors[stored["warehouse_id"]] = message
                    continue
                if stored is not None:
                    data = {**json.loads(stored["data"]), **data}
                conn.execute(
                    """INSERT INTO fbs_orders (scope, order_id, warehouse_id, chrt_id, data)
                       VALUES (?, ?, ?, ?, ?)
                       ON CONFLICT(scope, order_id) DO UPDATE SET data = excluded.data""",
                    (self.scope, item, warehouse, chrt, json.dumps(data)),
                )
            # Bootstrap is complete only after every relevant order is understood.
            if not errors:
                previous = checkpoint["scanned_to"] if checkpoint else end
                conn.execute(
                    """INSERT INTO fbs_checkpoint (scope, baseline, scanned_to) VALUES (?, ?, ?)
                       ON CONFLICT(scope) DO UPDATE SET baseline = excluded.baseline,
                                                        scanned_to = excluded.scanned_to""",
                    (self.scope, baseline, max(previous, end)),
                )
                conn.execute("DELETE FROM fbs_bootstrap_pending WHERE scope = ?", (self.scope,))
            known = conn.execute(
                "SELECT * FROM fbs_orders WHERE scope = ? ORDER BY order_id", (self.scope,)
            ).fetchall()

        result: dict[int, list[Order]] = {}
        for warehouse in sorted(warehouses - errors.keys()):
            rows = [row for row in known if row["warehouse_id"] == warehouse]
            ids = [row["order_id"] for row in rows]
            statuses = {}
            try:
                for offset in range(0, len(ids), 1000):
                    batch = ids[offset : offset + 1000]
                    batch_statuses = await self.client.order_statuses(batch)
                    if batch_statuses.keys() != set(batch):
                        raise ValueError("Получен неполный набор статусов заданий")
                    statuses.update(batch_statuses)
                orders = []
                with self.storage.transaction() as conn:
                    for row in rows:
                        item = row["order_id"]
                        supplier, wb = statuses[item]
                        if supplier not in _SUPPLIER or wb not in _WB:
                            raise ValueError("Неизвестный статус задания")
                        data = json.loads(row["data"])
                        cancelled = supplier == "cancel" or wb in _CANCELLED
                        # Old sales were already reflected in the initial export. New sales
                        # still consume this unchanged CSV even if they leave the active queue.
                        counted = not cancelled and (
                            wb != "sold" or bool(row["consumed"]) or _created(data) >= baseline
                        )
                        if counted and not row["consumed"]:
                            conn.execute(
                                "UPDATE fbs_orders SET consumed = 1 WHERE scope = ? AND order_id = ?",
                                (self.scope, item),
                            )
                        orders.append(_read_order(data, (supplier, wb), counted))
                result[warehouse] = orders
            except (httpx.HTTPError, ValueError):
                errors[warehouse] = "Не удалось достоверно получить статусы заданий WB"
        return result, errors

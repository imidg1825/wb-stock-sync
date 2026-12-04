from asyncio import CancelledError, Lock
from collections import Counter
from collections.abc import Iterator
from datetime import UTC, datetime
from hashlib import sha256
from typing import TYPE_CHECKING, TypeVar

import httpx

from wb_stock_sync.config import ALLOWED_WAREHOUSE_IDS, Settings, get_settings
from wb_stock_sync.models.stock import (
    CSVRow,
    ProblematicRow,
    SyncCycleResult,
    ValidatedStockRow,
    ValidationErrorReason,
    VerificationResult,
)
from wb_stock_sync.services.csv_reader import CSVReader
from wb_stock_sync.services.mapping_cache import MappingCache
from wb_stock_sync.services.telegram_notifier import TelegramNotifier
from wb_stock_sync.services.wb_client import RateLimitDeferred, RequestAborted, WBClient
from wb_stock_sync.storage.sqlite import SQLiteStorage
from wb_stock_sync.utils.logging import cycle_id, get_logger, redact

if TYPE_CHECKING:
    from wb_stock_sync.services.marking import MarkingService
    from wb_stock_sync.services.orders import OrderTracker

logger = get_logger(__name__)
T = TypeVar("T")
Targets = dict[int, ValidatedStockRow]
WarehouseTargets = dict[int, Targets]
_MARKED_ARTICLES = {"TS-0298", "TS-0499"}


def _now() -> datetime:
    """Return current UTC datetime."""
    return datetime.now(UTC)


def _chunks(items: list[T]) -> Iterator[list[T]]:
    for offset in range(0, len(items), 1000):
        yield items[offset : offset + 1000]


def _http_error(error: Exception) -> str:
    if isinstance(error, httpx.HTTPStatusError):
        return f"WB вернул HTTP {error.response.status_code}"
    if isinstance(error, RateLimitDeferred):
        return "Запрос отложен из-за ограничения частоты WB"
    if isinstance(error, httpx.RequestError):
        return f"Сбой запроса WB ({type(error).__name__})"
    return "Некорректный ответ или параметры запроса WB"


class SyncEngine:
    """Orchestrates the full synchronization cycle."""

    def __init__(
        self,
        csv_reader: CSVReader,
        mapping_cache: MappingCache,
        wb_client: WBClient,
        storage: SQLiteStorage,
        *,
        config: Settings | None = None,
        telegram: TelegramNotifier | None = None,
        order_tracker: "OrderTracker | None" = None,
        marking: "MarkingService | None" = None,
    ):
        self.csv_reader = csv_reader
        self.mapping_cache = mapping_cache
        self.wb_client = wb_client
        self.storage = storage
        self.config = config if config is not None else get_settings()
        self.telegram = telegram
        self.order_tracker = order_tracker
        self.marking = marking
        self._lock = Lock()
        identity = f"{self.config.account_scope()}\0{csv_reader.csv_path.resolve()}"
        self.scope = sha256(identity.encode()).hexdigest()

    async def run_cycle(self) -> SyncCycleResult:
        """Serialize cycles and record a terminal result even on cancellation."""
        async with self._lock:
            started = _now()
            sync_id = self.storage.create_sync_record(started.isoformat())
            token = cycle_id.set(sync_id)
            result = SyncCycleResult(
                started_at=started,
                finished_at=started,
                status="failed",
                rows_read=0,
                rows_valid=0,
                rows_updated=0,
                rows_verified=0,
                rows_skipped=0,
                rows_failed=0,
                mismatches=[],
                errors=[],
                missing_file_timer_active=False,
            )
            accepted: dict[tuple[int, int], ValidatedStockRow] = {}
            verified: dict[tuple[int, int], str] = {}
            try:
                logger.info("Цикл синхронизации начат")
                try:
                    kind, raw_rows = self.csv_reader.read_snapshot()
                except (OSError, ValueError) as e:
                    result.export_issue = "damaged"
                    self._problem(result, ValidationErrorReason.READ_ERROR, f"CSV не прочитан: {e}")
                    return result
                result.rows_read = len(raw_rows)
                if kind == "missing":
                    result.export_issue = "missing"
                    self._problem(
                        result,
                        ValidationErrorReason.READ_ERROR,
                        "Файл остатков отсутствует; остатки на WB не изменялись",
                    )
                    return result
                if kind == "zero_bytes":
                    result.export_issue = "empty"
                    self._problem(
                        result,
                        ValidationErrorReason.READ_ERROR,
                        "Файл пустой (0 байт); остатки на WB не изменялись",
                    )
                    return result
                if kind == "header_only":
                    result.export_issue = "header_only"
                    self._problem(
                        result,
                        ValidationErrorReason.READ_ERROR,
                        "CSV содержит только заголовок; остатки на WB не изменялись",
                    )
                    return result

                items = await self._targets(raw_rows, result)
                if not items:
                    catalog_blocked = any("каталог" in error.details for error in result.errors)
                    if not catalog_blocked:
                        result.export_issue = "no_valid_rows"
                        if not result.errors:
                            self._problem(
                                result,
                                ValidationErrorReason.READ_ERROR,
                                "В CSV нет корректных товарных строк; остатки на WB не изменялись",
                            )
                    return result
                result.rows_targeted = sum(map(len, items.values()))
                results_by_warehouse: dict[str, dict] = {}
                result.round2["warehouses"] = results_by_warehouse
                result.round2["marking"] = {"verified": 0, "supplies": [], "issues": []}
                if self.order_tracker is None and set(items) == {self.config.wb_warehouse_id}:
                    available = set(items) if await self.wb_client.verify_warehouse() else set()
                else:
                    available = {
                        info["id"]
                        for info in await self.wb_client.get_warehouses()
                        if info["id"] in ALLOWED_WAREHOUSE_IDS
                    }
                orders, order_errors = {}, {}
                if self.order_tracker is not None and available:
                    snapshot = self.csv_reader.inventory_snapshot
                    if snapshot is None:
                        raise ValueError("Не удалось идентифицировать исходный снимок CSV")
                    digest, last_modified = snapshot
                    orders, order_errors = await self.order_tracker.refresh(
                        set(ALLOWED_WAREHOUSE_IDS),
                        snapshot=(digest, self.config.stocks_snapshot_at or last_modified),
                    )
                budget = [self.config.max_diagnostic_requests_per_cycle]
                for warehouse, targets in sorted(items.items()):
                    entry = results_by_warehouse[str(warehouse)] = {
                        "orders": None,
                        "items": len(targets),
                        "quantity": None,
                        "updated": 0,
                        "verified": 0,
                        "write_status": "blocked",
                    }
                    if warehouse not in available or warehouse in order_errors:
                        reason = order_errors.get(warehouse, "Склад не найден или недоступен")
                        self._problem(
                            result, ValidationErrorReason.READ_ERROR, reason, warehouse=warehouse
                        )
                        continue
                    counted = Counter(
                        order.chrt_id
                        for order in orders.get(warehouse, [])
                        if order.counted and order.chrt_id in targets
                    )
                    adjusted = {
                        item: row.model_copy(update={"stock": max(0, row.stock - counted[item])})
                        for item, row in targets.items()
                    }
                    entry["orders"] = counted.total()
                    entry["quantity"] = sum(row.stock for row in adjusted.values())
                    local_accepted: Targets = {}
                    local_verified: dict[int, str] = {}
                    try:
                        await self._send(warehouse, adjusted, result, local_accepted, budget)
                        await self._verify(warehouse, local_accepted, result, local_verified)
                    finally:
                        accepted.update(
                            {(warehouse, item): row for item, row in local_accepted.items()}
                        )
                        verified.update(
                            {(warehouse, item): barcode for item, barcode in local_verified.items()}
                        )
                        entry["updated"] = len(local_accepted)
                        entry["verified"] = len(local_verified)
                        entry["write_status"] = (
                            "success"
                            if len(local_verified) == len(adjusted)
                            else "partial"
                            if local_accepted
                            else "failed"
                        )
                if self.marking is not None:
                    try:
                        catalog = self.mapping_cache.get_catalog()
                        result.round2["marking"] = await self.marking.process(
                            [
                                order
                                for warehouse, group in orders.items()
                                if warehouse in available
                                for order in group
                                if (
                                    order.article in _MARKED_ARTICLES
                                    or catalog.get(order.chrt_id, ("", ()))[0] in _MARKED_ARTICLES
                                )
                            ],
                            catalog,
                        )
                    except Exception:  # noqa: BLE001 - labeling must not break stock sync
                        # Do not log exception content: the metadata endpoints can echo codes.
                        logger.error("Ошибка обработки маркировки")
                        result.round2["marking"]["issues"].append(
                            {"order_id": None, "reason": "Ошибка обработки маркировки"}
                        )
                if (
                    len(verified) == result.rows_targeted
                    and not result.errors
                    and not result.round2["marking"]["issues"]
                ):
                    result.status = "success"
                elif accepted:
                    result.status = "partial"
            except CancelledError:
                self._problem(result, ValidationErrorReason.READ_ERROR, "Цикл остановлен")
                raise
            except httpx.HTTPError as e:
                self._problem(result, ValidationErrorReason.READ_ERROR, _http_error(e))
                logger.exception("Цикл завершился ошибкой API")
            except Exception:
                self._problem(
                    result, ValidationErrorReason.READ_ERROR, "Цикл завершился внутренней ошибкой"
                )
                logger.exception("Цикл завершился внутренней ошибкой")
            finally:
                result.finished_at = _now()
                result.rows_updated = len(accepted)
                result.rows_verified = len(verified)
                result.rows_failed = result.rows_attempted - result.rows_updated
                result.rows_verify_failed = (
                    result.rows_updated - result.rows_verified - len(result.mismatches)
                )
                secrets = tuple(
                    value
                    for value in (self.config.wb_api_token, self.config.telegram_bot_token)
                    if value
                )
                for error in result.errors:
                    error.barcode = redact(error.barcode, secrets)
                    error.stock_raw = redact(error.stock_raw, secrets)
                    error.details = redact(error.details, secrets)
                try:
                    self.storage.finish_sync_record(
                        sync_id,
                        result.finished_at.isoformat(),
                        result.status,
                        result.rows_read,
                        result.rows_valid,
                        result.rows_updated,
                        result.rows_verified,
                        result.rows_skipped,
                        result.rows_failed,
                        result.missing_file_timer_active,
                        result.missing_file_timer_remaining_sec,
                        result=result,
                        scope=self.scope,
                        verified=verified,
                    )
                    logger.info("Цикл завершён: %s", result.status)
                    await self._notify_export(result)
                finally:
                    cycle_id.reset(token)
            return result

    async def _notify_export(self, result: SyncCycleResult) -> None:
        if self.telegram is None:
            return
        details = result.errors[0].details if result.errors else ""
        await self.telegram.process_export_issue(self.scope, result.export_issue, details=details)

    async def _targets(
        self, raw_rows: list[CSVRow | ProblematicRow], result: SyncCycleResult
    ) -> WarehouseTargets:
        if self.mapping_cache.is_stale(self.config.mapping_cache_refresh_hours) or (
            self.marking is not None and not self.mapping_cache.catalog_loaded
        ):
            refreshed = await self.mapping_cache.refresh_from_wb(self.wb_client)
            if not refreshed and not self.mapping_cache.get_all():
                self._problem(
                    result,
                    ValidationErrorReason.READ_ERROR,
                    "Не удалось загрузить каталог; достоверный кэш отсутствует",
                )
                return {}
        mapping = self.mapping_cache.get_all()
        valid, problems, total = self.csv_reader.process_rows(raw_rows, mapping)
        result.errors.extend(problems)
        result.rows_duplicates = total - len(valid) - len(problems)
        conflicted_ids = {
            (problem.warehouse_id, item)
            for problem in problems
            if problem.reason == ValidationErrorReason.CONFLICTING_DUPLICATE
            for item in mapping.get(problem.barcode, [])
        }
        groups: dict[tuple[int, int], list[ValidatedStockRow]] = {}
        for row in valid:
            if row.chrt_id is not None:
                groups.setdefault((row.warehouse_id, row.chrt_id), []).append(row)
        items: WarehouseTargets = {}
        for (warehouse, item), rows in groups.items():
            if (warehouse, item) not in conflicted_ids and len({row.stock for row in rows}) == 1:
                result.rows_valid += len(rows)
                items.setdefault(warehouse, {})[item] = rows[0]
            else:
                for row in rows:
                    self._problem(
                        result,
                        ValidationErrorReason.CONFLICTING_STOCK_FOR_CHRTID,
                        "Разные баркоды задают разные остатки",
                        row,
                    )
        result.rows_skipped = total - result.rows_duplicates - result.rows_valid
        return items

    @staticmethod
    def _problem(
        result: SyncCycleResult,
        reason: ValidationErrorReason,
        details: str,
        row: ValidatedStockRow | None = None,
        *,
        warehouse: int | None = None,
    ) -> None:
        result.errors.append(
            ProblematicRow(
                row_number=row.row_number if row is not None else 0,
                barcode=row.barcode if row is not None else "",
                stock_raw=str(row.stock) if row is not None else "",
                reason=reason,
                details=(
                    f"chrtId {row.chrt_id}: {details}"
                    if row is not None
                    else f"Склад {warehouse}: {details}"
                    if warehouse is not None
                    else details
                ),
                warehouse_id=row.warehouse_id if row is not None else warehouse,
            )
        )

    async def _put(
        self,
        warehouse: int,
        entries: list[tuple[int, ValidatedStockRow]],
        *,
        diagnostic: bool = False,
    ) -> None:
        payload = [{"chrtId": item, "amount": row.stock} for item, row in entries]
        kwargs: dict = {"max_attempts": 1} if diagnostic else {}
        response = await self.wb_client.update_stocks(warehouse, payload, **kwargs)
        if response.status_code != 204:
            raise ValueError("Ожидался HTTP 204")

    async def _send(
        self,
        warehouse: int,
        items: Targets,
        result: SyncCycleResult,
        accepted: Targets,
        budget: list[int],
    ) -> None:
        for batch in _chunks(list(items.items())):
            result.rows_attempted += len(batch)
            try:
                await self._put(warehouse, batch)
                accepted.update(batch)
                continue
            except RequestAborted as e:
                if not e.attempted:
                    result.rows_attempted -= len(batch)
                return
            except (httpx.HTTPError, ValueError) as e:
                if (
                    not isinstance(e, httpx.HTTPStatusError)
                    or e.response.status_code != 400
                    or len(batch) == 1
                ):
                    if isinstance(e, RateLimitDeferred):
                        result.rows_attempted -= len(batch)
                    for _, row in batch:
                        self._problem(result, ValidationErrorReason.SEND_ERROR, _http_error(e), row)
                    if isinstance(e, httpx.HTTPStatusError) and e.response.status_code == 400:
                        continue
                    return

            for index, (item, row) in enumerate(batch):
                if not budget[0]:
                    self._problem(
                        result,
                        ValidationErrorReason.SEND_ERROR,
                        "HTTP 400: бюджет диагностики исчерпан",
                        row,
                    )
                    continue
                budget[0] -= 1
                try:
                    await self._put(warehouse, [(item, row)], diagnostic=True)
                    accepted[item] = row
                except RequestAborted:
                    return
                except (httpx.HTTPError, ValueError) as e:
                    self._problem(result, ValidationErrorReason.SEND_ERROR, _http_error(e), row)
                    if not isinstance(e, httpx.HTTPStatusError) or e.response.status_code != 400:
                        for _, other in batch[index + 1 :]:
                            self._problem(
                                result,
                                ValidationErrorReason.SEND_ERROR,
                                "Диагностика остановлена после системной ошибки",
                                other,
                            )
                        return

    async def _verify(
        self, warehouse: int, accepted: Targets, result: SyncCycleResult, verified: dict[int, str]
    ) -> None:
        blocked = None
        for batch in _chunks(list(accepted)):
            actual = {}
            if blocked is None:
                result.verification_was_performed = True
                try:
                    actual = await self.wb_client.verify_stocks(warehouse, batch)
                except (httpx.HTTPError, ValueError) as e:
                    blocked = _http_error(e)
            for item in batch:
                row = accepted[item]
                amount = actual.get(item)
                if amount is None:
                    self._problem(
                        result,
                        ValidationErrorReason.VERIFICATION_ERROR,
                        blocked or "Товар отсутствует в ответе проверки",
                        row,
                    )
                elif amount == row.stock:
                    verified[item] = row.barcode
                else:
                    result.mismatches.append(
                        VerificationResult(
                            chrt_id=item,
                            expected=row.stock,
                            actual=amount,
                            matched=False,
                            barcode=row.barcode,
                            diff=row.stock - amount,
                            warehouse_id=warehouse,
                        )
                    )

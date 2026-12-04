import re
import time
from asyncio import sleep, timeout
from collections.abc import AsyncIterator, Callable
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from time import monotonic
from typing import Self

import httpx

from wb_stock_sync.config import ALLOWED_WAREHOUSE_IDS, settings
from wb_stock_sync.utils.logging import get_logger, log_http_request, log_http_response
from wb_stock_sync.utils.retry import is_retryable_error

logger = get_logger(__name__)

MAX_INLINE_WAIT = 10
MAX_CARD_PAGES = 100
MAX_FBS_PAGES = 1000
_SUPPLY_ID = re.compile(r"WB-GI-(?:SAND-)?[0-9]+")
_SGTIN_STORED = frozenset({"filled", "sgtinIntroduced", "sgtinSoldB2B"})
_SGTIN_EMPTY = frozenset({"optional", "required"})
_SGTIN_PENDING = frozenset({"pending", "deadlineExceeded"})
_SGTIN_REJECTED = frozenset(
    {
        "sgtinInvalidFormat",
        "sgtinNoGS",
        "sgtinHasInvalidSymbols",
        "sgtinHasNonLatinSymbols",
        "sgtinInvalidPattern",
        "sgtinNotFound",
        "sgtinEmitted",
        "sgtinApplied",
        "sgtinWrittenOff",
        "sgtinWithdrawn",
        "sgtinRetired",
        "sgtinDisaggregated",
        "sgtinDisaggregation",
        "sgtinAppliedNotPaid",
    }
)


def _header_int(headers: httpx.Headers, name: str) -> int | None:
    value = headers.get(name, "").strip()
    return int(value) if re.fullmatch(r"[0-9]{1,12}", value) else None


def _retry_after(headers: httpx.Headers) -> float:
    seconds = _header_int(headers, "Retry-After")
    if seconds is not None:
        return float(seconds)
    try:
        date = parsedate_to_datetime(headers.get("Retry-After", ""))
        if date.tzinfo is None:
            date = date.replace(tzinfo=UTC)
        return max(0.0, (date - datetime.now(UTC)).total_seconds())
    except (ValueError, TypeError, OverflowError):
        return 0.0


def _positive_id(value: object) -> bool:
    # SQLite stores signed 64-bit integers.
    return type(value) is int and 0 < value <= 2**63 - 1


def _amount(value: object) -> bool:
    return type(value) is int and 0 <= value <= 100_000


class RateLimitDeferred(httpx.RequestError):
    """A server cooldown is too long to wait within an active cycle."""


class SuppliesListUnsupported(ValueError):
    """Training hosts may expose POST /api/v3/supplies without GET listing."""


class SupplyDetailsUnsupported(ValueError):
    """Training hosts may omit GET /api/v3/supplies/{id}."""


class SupplyMembershipUnsupported(ValueError):
    """Training hosts may omit GET supply membership endpoints."""


class InvalidWBResponse(ValueError):
    """WB sent a successful HTTP response outside the expected API contract."""


class RequestAborted(ValueError):
    """Application state changed while waiting to send a request."""

    def __init__(self, attempted: bool):
        super().__init__("Запрос отменён: изменилось состояние входных данных")
        self.attempted = attempted


class RateLimiter:
    """Minimum spacing and server-advertised cooldown, per API."""

    def __init__(self, min_interval: float = 0):
        self.remaining = 1000
        self.reset_time = 0
        self.limit = 1000
        self._min_interval = min_interval
        self._next_request = 0.0

    def update_from_headers(self, headers: httpx.Headers) -> None:
        remaining = _header_int(headers, "X-Ratelimit-Remaining")
        limit = _header_int(headers, "X-Ratelimit-Limit")
        reset = _header_int(headers, "X-Ratelimit-Reset")
        if remaining is not None:
            self.remaining = remaining
        if limit:
            self.limit = limit
        if reset is not None:
            self.reset_time = monotonic() + reset
            if remaining and limit and reset:
                # Without a known server window the limit alone is not a request rate.
                self.defer(reset / min(remaining, limit))
        elif remaining == 0:
            self.reset_time = max(self.reset_time, monotonic() + 1)

    def defer(self, seconds: float) -> None:
        self._next_request = max(self._next_request, monotonic() + seconds)

    def wait_if_needed(self) -> float:
        """Return seconds to wait before next request."""
        return max(
            0.0,
            max(self._next_request, self.reset_time if self.remaining == 0 else 0) - monotonic(),
        )

    def mark_request(self) -> None:
        self.defer(self._min_interval)


class WBClient:
    """Async HTTPX client for Wildberries API with rate limiting and retry."""

    def __init__(self, warehouse_id: int | None = None):
        self._marketplace_limiter = RateLimiter(0.6)
        self._content_limiter = RateLimiter(1.0)
        self._client: httpx.AsyncClient | None = None
        self._warehouse_id = settings.wb_warehouse_id if warehouse_id is None else warehouse_id

    async def __aenter__(self) -> Self:
        settings.validate_required()
        self._check_warehouse(self._warehouse_id)
        self._marketplace_url = settings.wb_marketplace_url.rstrip("/")
        self._content_url = settings.wb_content_url.rstrip("/")
        self._log_secrets = (settings.wb_api_token,)
        # Authorization header WITHOUT "Bearer " prefix per WB API requirements
        self._client = httpx.AsyncClient(
            timeout=httpx.Timeout(10.0, connect=5.0),
            follow_redirects=False,
            trust_env=False,
            headers={
                "Authorization": settings.wb_api_token,
                "Content-Type": "application/json",
            },
        )
        return self

    async def __aexit__(self, *args) -> None:
        if self._client:
            await self._client.aclose()

    @property
    def client(self) -> httpx.AsyncClient:
        if not self._client:
            raise RuntimeError("WBClient not initialized. Use async context manager.")
        return self._client

    @property
    def warehouse_id(self) -> int:
        return self._warehouse_id

    def _check_warehouse(self, warehouse_id: int) -> None:
        if type(warehouse_id) is not int or warehouse_id not in ALLOWED_WAREHOUSE_IDS:
            raise ValueError("Допустимы только склады 564411 и 853138")

    async def _request_with_retry(
        self,
        method: str,
        url: str,
        *,
        content_api: bool = False,
        max_attempts: int = 3,
        before_send: Callable[[], bool] | None = None,
        sensitive: bool = False,
        **kwargs,
    ) -> httpx.Response:
        limiter = self._content_limiter if content_api else self._marketplace_limiter
        if not 1 <= max_attempts <= 3:
            raise ValueError("Разрешено не более трёх HTTP-попыток")
        for attempt in range(1, max_attempts + 1):
            wait = limiter.wait_if_needed()
            if wait > MAX_INLINE_WAIT:
                logger.warning("WB cooldown: запрос отложен на %.1f с", wait)
                raise RateLimitDeferred("WB ограничил частоту; запрос отложен до следующего цикла")
            if wait:
                await sleep(wait)
            if before_send is not None and not before_send():
                raise RequestAborted(attempted=attempt > 1)
            limiter.mark_request()

            request = self.client.build_request(method, url, **kwargs)
            meta = {"method": method, "url": url, "attempt": attempt}
            log_http_request(
                logger,
                method,
                url,
                attempt=attempt,
                headers=None if sensitive else dict(request.headers),
                body=None if sensitive else kwargs.get("json"),
                secrets=self._log_secrets,
            )
            started = monotonic()
            try:
                try:
                    async with timeout(15):
                        response = await self.client.send(request)
                except TimeoutError as e:
                    raise httpx.ReadTimeout("Истёк общий таймаут HTTP", request=request) from e
            except httpx.RequestError as e:
                log_http_response(
                    logger,
                    None,
                    **meta,
                    duration_ms=round((monotonic() - started) * 1000),
                    error=type(e).__name__ if sensitive else f"{type(e).__name__}: {e}",
                    secrets=self._log_secrets,
                )
                if attempt == max_attempts or not is_retryable_error(e):
                    raise
                limiter.defer(2 ** (attempt - 1))
                continue

            limiter.update_from_headers(response.headers)
            body = None
            if not sensitive:
                try:
                    body = response.json() if response.content else None
                except ValueError:
                    body = response.text
            log_http_response(
                logger,
                response.status_code,
                **meta,
                headers=None if sensitive else dict(response.headers),
                body=body,
                duration_ms=round((monotonic() - started) * 1000),
                error=None if response.is_success or sensitive else response.reason_phrase,
                secrets=self._log_secrets,
            )
            try:
                response.raise_for_status()
            except httpx.HTTPStatusError as e:
                if not is_retryable_error(e):
                    raise
                limiter.defer(
                    max(
                        2 ** (attempt - 1),
                        _retry_after(response.headers),
                        _header_int(response.headers, "X-Ratelimit-Retry") or 0,
                        (_header_int(response.headers, "X-Ratelimit-Reset") or 0)
                        if response.status_code == 429
                        else 0,
                    )
                )
                if attempt == max_attempts or limiter.wait_if_needed() > MAX_INLINE_WAIT:
                    raise
            else:
                return response
        raise AssertionError("HTTP retry loop exited unexpectedly")

    # API Methods
    async def get_warehouses(self) -> list[dict]:
        """GET /api/v3/warehouses"""
        response = await self._request_with_retry(
            "GET",
            f"{self._marketplace_url}/api/v3/warehouses",
        )
        if response.status_code != 200:
            raise InvalidWBResponse(
                f"GET /warehouses ожидал HTTP 200, получен {response.status_code}"
            )
        warehouses = response.json()
        if not isinstance(warehouses, list) or any(
            not isinstance(w, dict) or not _positive_id(w.get("id")) for w in warehouses
        ):
            raise InvalidWBResponse("Некорректный ответ со списком складов")
        return warehouses

    async def verify_warehouse(self) -> bool:
        """Verify that the configured warehouse ID is accessible."""
        warehouses = await self.get_warehouses()
        return any(w.get("id") == self._warehouse_id for w in warehouses)

    async def _fbs(
        self,
        method: str,
        path: str,
        expected: int = 200,
        *,
        write: bool = False,
        **kwargs,
    ) -> dict:
        # FBS bodies can carry personal information or codes, including in error echoes.
        response = await self._request_with_retry(
            method,
            self._marketplace_url + path,
            sensitive=True,
            max_attempts=1 if write else 3,
            **kwargs,
        )
        if response.status_code != expected:
            raise InvalidWBResponse(f"Ожидался HTTP {expected}, получен {response.status_code}")
        if expected == 204:
            return {}
        try:
            data = response.json()
        except ValueError:
            raise InvalidWBResponse("Некорректный JSON ответа FBS") from None
        if not isinstance(data, dict):
            raise InvalidWBResponse("Некорректный ответ FBS")
        return data

    async def _fbs_pages(self, path: str, key: str, **params: int) -> list[dict]:
        seen = {0}
        cursor = 0
        result = []
        for _ in range(MAX_FBS_PAGES):
            page = await self._fbs("GET", path, params={**params, "limit": 1000, "next": cursor})
            items = self._dict_list(page, key)
            cursor = page.get("next")
            if type(cursor) is not int or cursor < 0:
                raise InvalidWBResponse("Некорректный курсор FBS")
            result.extend(items)
            # An empty page or next=0 ends the list. A repeated next on a nonempty page is incomplete.
            if not items or cursor == 0:
                return result
            if cursor in seen:
                raise InvalidWBResponse("Повторяющийся курсор FBS")
            seen.add(cursor)
        raise InvalidWBResponse("Превышен предел страниц FBS")

    @staticmethod
    def _dict_list(data: dict, key: str) -> list[dict]:
        items = data.get(key)
        if not isinstance(items, list) or any(not isinstance(item, dict) for item in items):
            raise InvalidWBResponse("Некорректный список FBS")
        return items

    @staticmethod
    def _check_order_ids(order_ids: list[int], limit: int) -> None:
        if (
            not 1 <= len(order_ids) <= limit
            or not all(map(_positive_id, order_ids))
            or len(set(order_ids)) != len(order_ids)
        ):
            raise ValueError("Некорректные идентификаторы заданий")

    @staticmethod
    def _check_supply_id(supply_id: object) -> str:
        if not isinstance(supply_id, str) or not _SUPPLY_ID.fullmatch(supply_id):
            raise InvalidWBResponse("Некорректный идентификатор поставки")
        return supply_id

    async def list_new_orders(self) -> list[dict]:
        return self._dict_list(await self._fbs("GET", "/api/v3/orders/new"), "orders")

    async def list_orders(self, date_from: int, date_to: int) -> list[dict]:
        if not 0 <= date_to - date_from <= 29 * 86400:
            raise ValueError("Недопустимый диапазон дат заданий")
        return await self._fbs_pages("/api/v3/orders", "orders", dateFrom=date_from, dateTo=date_to)

    async def order_statuses(self, order_ids: list[int]) -> dict[int, tuple[str, str]]:
        self._check_order_ids(order_ids, 1000)
        data = await self._fbs("POST", "/api/v3/orders/status", json={"orders": order_ids})
        result = {}
        wanted = set(order_ids)
        for entry in self._dict_list(data, "orders"):
            order_id = entry.get("id")
            supplier, wb = entry.get("supplierStatus"), entry.get("wbStatus")
            if (
                not _positive_id(order_id)
                or order_id not in wanted
                or order_id in result
                or not isinstance(supplier, str)
                or not isinstance(wb, str)
            ):
                raise InvalidWBResponse("Некорректные статусы заданий WB")
            result[order_id] = (supplier, wb)
        if result.keys() != wanted:
            raise InvalidWBResponse("Неполный ответ со статусами заданий WB")
        return result

    async def list_supplies(self) -> list[dict]:
        try:
            response = await self._request_with_retry(
                "GET",
                self._marketplace_url + "/api/v3/supplies",
                sensitive=True,
                params={"limit": 1000, "next": 0},
            )
        except httpx.HTTPStatusError as exc:
            if exc.response is not None and exc.response.status_code == 405:
                raise SuppliesListUnsupported(
                    "Список поставок недоступен на учебном стенде"
                ) from exc
            raise
        if response.status_code != 200:
            raise InvalidWBResponse(f"Ожидался HTTP 200, получен {response.status_code}")
        try:
            first = response.json()
        except ValueError as exc:
            raise InvalidWBResponse("Некорректный JSON ответа FBS") from exc
        if not isinstance(first, dict):
            raise InvalidWBResponse("Некорректный ответ FBS")
        result = self._dict_list(first, "supplies")
        cursor = first.get("next")
        if type(cursor) is not int or cursor < 0:
            raise InvalidWBResponse("Некорректный курсор FBS")
        if not result or cursor == 0:
            return result
        seen = {0, cursor}
        for _ in range(MAX_FBS_PAGES - 1):
            page = await self._fbs(
                "GET", "/api/v3/supplies", params={"limit": 1000, "next": cursor}
            )
            items = self._dict_list(page, "supplies")
            cursor = page.get("next")
            if type(cursor) is not int or cursor < 0:
                raise InvalidWBResponse("Некорректный курсор FBS")
            result.extend(items)
            if not items or cursor == 0:
                return result
            if cursor in seen:
                raise InvalidWBResponse("Повторяющийся курсор FBS")
            seen.add(cursor)
        raise InvalidWBResponse("Превышен предел страниц FBS")

    async def create_supply(self, name: str) -> str:
        data = await self._fbs("POST", "/api/v3/supplies", 201, write=True, json={"name": name})
        return self._check_supply_id(data.get("id"))

    async def supply_details(self, supply_id: str) -> dict:
        supply_id = self._check_supply_id(supply_id)
        try:
            response = await self._request_with_retry(
                "GET",
                f"{self._marketplace_url}/api/v3/supplies/{supply_id}",
                sensitive=True,
            )
        except httpx.HTTPStatusError as exc:
            if exc.response is not None and exc.response.status_code == 404:
                raise SupplyDetailsUnsupported(
                    "Сведения о поставке недоступны на учебном стенде"
                ) from exc
            raise
        if response.status_code != 200:
            raise InvalidWBResponse(f"Ожидался HTTP 200, получен {response.status_code}")
        try:
            data = response.json()
        except ValueError as exc:
            raise InvalidWBResponse("Некорректный JSON ответа FBS") from exc
        if (
            not isinstance(data, dict)
            or data.get("id") != supply_id
            or type(data.get("done")) is not bool
        ):
            raise InvalidWBResponse("Некорректные сведения о поставке")
        return data

    async def supply_order_ids(self, supply_id: str) -> set[int]:
        supply_id = self._check_supply_id(supply_id)
        try:
            response = await self._request_with_retry(
                "GET",
                f"{self._marketplace_url}/api/marketplace/v3/supplies/{supply_id}/order-ids",
                sensitive=True,
            )
        except httpx.HTTPStatusError as exc:
            if exc.response is not None and exc.response.status_code == 404:
                raise SupplyMembershipUnsupported(
                    "Состав поставки недоступен через order-ids на учебном стенде"
                ) from exc
            raise
        if response.status_code != 200:
            raise InvalidWBResponse(f"Ожидался HTTP 200, получен {response.status_code}")
        try:
            data = response.json()
        except ValueError as exc:
            raise InvalidWBResponse("Некорректный JSON ответа FBS") from exc
        if not isinstance(data, dict):
            raise InvalidWBResponse("Некорректный список заданий поставки")
        ids = data.get("orderIds")
        if not isinstance(ids, list) or not all(map(_positive_id, ids)):
            raise InvalidWBResponse("Некорректный список заданий поставки")
        return set(ids)

    async def orders_claiming_supply(self, supply_id: str) -> set[int]:
        """Fallback membership: scan new + recent orders for supplyId (read-only)."""
        supply_id = self._check_supply_id(supply_id)
        found: set[int] = set()
        sources = [await self.list_new_orders()]
        end = int(time.time())
        start = max(0, end - 2 * 86400)
        sources.append(await self.list_orders(start, end))
        for rows in sources:
            for row in rows:
                if row.get("supplyId") == supply_id and _positive_id(row.get("id")):
                    found.add(row["id"])
        return found

    async def add_supply_orders(self, supply_id: str, order_ids: list[int]) -> None:
        supply_id = self._check_supply_id(supply_id)
        self._check_order_ids(order_ids, 100)
        await self._fbs(
            "PATCH",
            f"/api/marketplace/v3/supplies/{supply_id}/orders",
            204,
            write=True,
            json={"orders": order_ids},
        )

    async def order_sgtin(self, order_id: int) -> list[str] | None:
        self._check_order_ids([order_id], 100)
        data = await self._fbs(
            "POST", "/api/marketplace/v3/orders/meta", json={"orders": [order_id]}
        )
        orders = self._dict_list(data, "orders")
        if len(orders) != 1 or not _positive_id(orders[0].get("id")) or orders[0]["id"] != order_id:
            raise InvalidWBResponse("Ответ не содержит метаданные указанного задания")
        order = orders[0]
        if "metaDetails" in order:
            return self._sgtin_from_details(order.get("metaDetails"))
        # Legacy training hosts may still return the retired meta object.
        return self._sgtin_from_legacy(order.get("meta"))

    @staticmethod
    def _sgtin_from_details(details: object) -> list[str] | None:
        if not isinstance(details, list):
            raise InvalidWBResponse("Некорректные метаданные задания")
        codes: list[str] = []
        found = False
        for item in details:
            if not isinstance(item, dict) or {"key", "value", "decision"} - set(item):
                raise InvalidWBResponse("Некорректные метаданные задания")
            key, value, decision = item.get("key"), item.get("value"), item.get("decision")
            if key != "sgtin":
                continue
            found = True
            if not isinstance(decision, str):
                raise InvalidWBResponse("Некорректный статус маркировки")
            if decision in _SGTIN_PENDING:
                raise InvalidWBResponse("Маркировка ожидает проверки WB")
            if decision in _SGTIN_REJECTED:
                raise InvalidWBResponse("Маркировка отклонена WB")
            if decision in _SGTIN_EMPTY:
                if value is not None:
                    raise InvalidWBResponse("Некорректные метаданные маркировки")
                continue
            if decision in _SGTIN_STORED:
                if not isinstance(value, str) or not value:
                    raise InvalidWBResponse("Некорректные метаданные маркировки")
                codes.append(value)
                continue
            raise InvalidWBResponse("Неизвестный статус маркировки")
        if not found:
            return None
        return codes

    @staticmethod
    def _sgtin_from_legacy(meta: object) -> list[str] | None:
        if not isinstance(meta, dict):
            raise InvalidWBResponse("Некорректные метаданные задания")
        if "sgtin" not in meta:
            return None
        info = meta["sgtin"]
        if not isinstance(info, dict) or "value" not in info:
            raise InvalidWBResponse("Некорректные метаданные маркировки")
        codes = info["value"]
        if codes is None:
            return []
        if not isinstance(codes, list) or any(
            not isinstance(code, str) or not code for code in codes
        ):
            raise InvalidWBResponse("Некорректный список кодов в метаданных WB")
        return codes

    async def set_order_sgtin(self, order_id: int, code: str) -> None:
        self._check_order_ids([order_id], 100)
        if not isinstance(code, str) or not code:
            raise ValueError("Пустой код маркировки")
        await self._fbs(
            "PUT",
            f"/api/v3/orders/{order_id}/meta/sgtin",
            204,
            write=True,
            json={"sgtins": [code]},
        )

    async def fetch_all_cards(self) -> AsyncIterator[list[dict]]:
        """POST /content/v2/get/cards/list with pagination.
        Yields batches of cards (up to 100 per request)."""
        limit = 100
        cursor = {"limit": limit}
        seen: set[tuple[str, int]] = set()
        for _ in range(MAX_CARD_PAGES):
            payload = {
                "settings": {
                    "cursor": cursor,
                    "filter": {"withPhoto": -1},
                    "sort": {"ascending": True},
                }
            }

            response = await self._request_with_retry(
                "POST",
                f"{self._content_url}/content/v2/get/cards/list",
                content_api=True,
                json=payload,
            )
            if response.status_code != 200:
                raise InvalidWBResponse(f"Каталог ожидал HTTP 200, получен {response.status_code}")
            data = response.json()
            cards = data.get("cards") if isinstance(data, dict) else None
            info = data.get("cursor") if isinstance(data, dict) else None
            total = info.get("total") if isinstance(info, dict) else None
            if (
                not isinstance(cards, list)
                or type(total) is not int
                or not 0 <= total <= limit
                or len(cards) != total
            ):
                raise ValueError("Некорректная страница каталога или курсор")
            for card in cards:
                sizes = card.get("sizes") if isinstance(card, dict) else None
                if not isinstance(sizes, list):
                    raise InvalidWBResponse("Некорректные размеры в карточке")
                for size in sizes:
                    if (
                        not isinstance(size, dict)
                        or not _positive_id(size.get("chrtID"))
                        or not isinstance(size.get("skus"), list)
                        or any(not isinstance(sku, str) or not sku.strip() for sku in size["skus"])
                    ):
                        raise ValueError("Некорректный chrtID или баркод в карточке")
            if total == limit:
                updated_at, nm_id = info.get("updatedAt"), info.get("nmID")
                if (
                    not isinstance(updated_at, str)
                    or not updated_at.strip()
                    or not _positive_id(nm_id)
                ):
                    raise ValueError("Некорректный курсор полной страницы каталога")
                if (updated_at, nm_id) in seen:
                    raise ValueError("Повторяющийся курсор каталога")
                seen.add((updated_at, nm_id))
                cursor = {"limit": limit, "updatedAt": updated_at, "nmID": nm_id}
            yield cards
            if total < limit:
                return
        raise ValueError(f"Превышен предел каталога: {MAX_CARD_PAGES} страниц")

    async def update_stocks(
        self,
        warehouse_id: int,
        stocks: list[dict],
        *,
        max_attempts: int = 3,
        before_send: Callable[[], bool] | None = None,
    ) -> httpx.Response:
        self._check_warehouse(warehouse_id)
        if not 1 <= len(stocks) <= 1000 or any(
            not isinstance(s, dict)
            or not _positive_id(s.get("chrtId"))
            or not _amount(s.get("amount"))
            for s in stocks
        ):
            raise ValueError("Некорректные позиции PUT /stocks")
        payload = {"stocks": [{"chrtId": s["chrtId"], "amount": s["amount"]} for s in stocks]}
        response = await self._request_with_retry(
            "PUT",
            f"{self._marketplace_url}/api/v3/stocks/{warehouse_id}",
            json=payload,
            max_attempts=max_attempts,
            before_send=before_send,
        )
        if response.status_code != 204:
            raise InvalidWBResponse(f"PUT /stocks ожидал HTTP 204, получен {response.status_code}")
        return response

    async def verify_stocks(self, warehouse_id: int, chrt_ids: list[int]) -> dict[int, int]:
        """POST /api/v3/stocks/{warehouseId} - verify actual stocks.
        Returns dict[chrt_id] -> actual_amount."""
        self._check_warehouse(warehouse_id)
        if not 1 <= len(chrt_ids) <= 1000 or not all(_positive_id(i) for i in chrt_ids):
            raise ValueError("Некорректные идентификаторы POST /stocks")

        payload = {"chrtIds": chrt_ids}
        response = await self._request_with_retry(
            "POST",
            f"{self._marketplace_url}/api/v3/stocks/{warehouse_id}",
            json=payload,
        )
        if response.status_code != 200:
            raise InvalidWBResponse(f"POST /stocks ожидал HTTP 200, получен {response.status_code}")
        data = response.json()
        stocks = data.get("stocks") if isinstance(data, dict) else None
        if not isinstance(stocks, list):
            raise InvalidWBResponse("Некорректный ответ POST /stocks")
        result: dict[int, int] = {}
        allowed = set(chrt_ids)
        for item in stocks:
            if (
                not isinstance(item, dict)
                or not _positive_id(item.get("chrtId"))
                or not _amount(item.get("amount"))
                or item["chrtId"] not in allowed
            ):
                raise ValueError("Некорректная или повторная позиция в ответе POST /stocks")
            chrt_id = item["chrtId"]
            amount = item["amount"]
            previous = result.get(chrt_id)
            if previous is not None and previous != amount:
                raise ValueError("Конфликтующие остатки для одного chrtId в ответе POST /stocks")
            result[chrt_id] = amount
        return result

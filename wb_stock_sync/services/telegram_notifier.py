from datetime import UTC, datetime, timedelta

import httpx

from wb_stock_sync.config import Settings
from wb_stock_sync.services.telegram_client import (
    TelegramClient,
    TelegramDeliveryError,
    TelegramPermanentError,
    TelegramRateLimited,
)
from wb_stock_sync.storage.sqlite import SQLiteStorage
from wb_stock_sync.utils.logging import get_logger, redact

logger = get_logger(__name__)

PROBLEM_TITLES = {
    "missing": "файл остатков отсутствует",
    "empty": "файл остатков пустой (0 байт)",
    "header_only": "CSV содержит только заголовок",
    "damaged": "CSV повреждён или нестабилен",
    "no_valid_rows": "в CSV нет корректных товарных строк",
}

DELIVERY_IDLE = "idle"
DELIVERY_NEED_PROBLEM = "need_problem"
DELIVERY_PROBLEM_SENT = "problem_sent"
DELIVERY_NEED_CLEARANCE = "need_clearance"

PERMANENT_COOLDOWN = timedelta(minutes=5)
TRANSIENT_COOLDOWN = timedelta(seconds=60)


def _now() -> datetime:
    return datetime.now(UTC)


class TelegramNotifier:
    """Deduped appear/clear alerts for blocking CSV export problems."""

    def __init__(
        self,
        storage: SQLiteStorage,
        config: Settings,
        *,
        client: TelegramClient | None = None,
    ):
        self.storage = storage
        self.config = config
        self._client = client
        self._owns_client = False
        self._warned_incomplete = False

    def _secrets(self) -> tuple[str, ...]:
        return tuple(
            value for value in (self.config.wb_api_token, self.config.telegram_bot_token) if value
        )

    def _configured(self) -> bool:
        if not self.config.telegram_enabled:
            return False
        token = self.config.telegram_bot_token.strip()
        chat_id = self.config.telegram_chat_id.strip()
        if not token or not chat_id:
            if not self._warned_incomplete:
                logger.warning(
                    "Telegram-уведомления включены, но конфигурация неполная "
                    "(нужны TELEGRAM_BOT_TOKEN и TELEGRAM_CHAT_ID); уведомления пропущены"
                )
                self._warned_incomplete = True
            return False
        return True

    def _client_or_create(self) -> TelegramClient:
        if self._client is not None:
            return self._client
        self._client = TelegramClient(
            self.config.telegram_bot_token.strip(),
            self.config.telegram_chat_id.strip(),
            trust_env=self.config.telegram_trust_env,
        )
        self._owns_client = True
        return self._client

    async def aclose(self) -> None:
        if self._owns_client and self._client is not None:
            await self._client.aclose()
            self._client = None
            self._owns_client = False

    def _problem_text(self, issue: str, details: str) -> str:
        title = PROBLEM_TITLES.get(issue, "проблема с файлом остатков")
        detail = details.strip()
        # Prefer the cycle detail once; fall back to the short title.
        body = detail or f"Состояние: {title}."
        lines = ["WB Stock Sync: проблема с входным CSV.", body]
        if "не изменял" not in body.casefold():
            lines.append("Остатки на Wildberries не изменялись.")
        return "\n".join(lines)

    def _recovery_text(self) -> str:
        return (
            "WB Stock Sync: входной файл остатков снова пригоден для обработки.\n"
            "Это уведомление о восстановлении выгрузки, а не о подтверждённом успехе "
            "синхронизации остатков на Wildberries."
        )

    def _save(
        self,
        scope: str,
        *,
        csv_issue: str | None,
        delivery: str,
        retry_not_before: str | None,
    ) -> None:
        self.storage.set_telegram_alert_state(
            scope,
            csv_issue=csv_issue,
            delivery=delivery,
            retry_not_before=retry_not_before,
        )

    def _cooldown_active(self, retry_not_before: str | None) -> bool:
        if not retry_not_before:
            return False
        try:
            return _now() < datetime.fromisoformat(retry_not_before)
        except ValueError:
            return False

    def _next_retry(self, delay: timedelta) -> str:
        return (_now() + delay).isoformat()

    async def process_export_issue(
        self,
        scope: str,
        export_issue: str | None,
        *,
        details: str = "",
    ) -> None:
        """Send appear/clear alerts without blocking the caller on Telegram faults."""
        if not self.config.telegram_enabled:
            return
        if not self._configured():
            return
        try:
            await self._process(scope, export_issue, details=details)
        except (httpx.HTTPError, OSError, RuntimeError, ValueError):
            logger.exception(
                "Сбой обработки Telegram-уведомлений: %s",
                redact("внутренний сбой", self._secrets()),
            )

    async def _process(self, scope: str, export_issue: str | None, *, details: str) -> None:
        state = self.storage.get_telegram_alert_state(scope)
        delivery = (state["delivery"] if state is not None else None) or DELIVERY_IDLE
        retry_not_before = state["retry_not_before"] if state is not None else None

        if export_issue:
            if delivery in {DELIVERY_IDLE, DELIVERY_NEED_CLEARANCE}:
                delivery = DELIVERY_NEED_PROBLEM
        else:
            if delivery == DELIVERY_PROBLEM_SENT:
                delivery = DELIVERY_NEED_CLEARANCE
            elif delivery == DELIVERY_NEED_PROBLEM:
                delivery = DELIVERY_IDLE
                retry_not_before = None

        if delivery not in {DELIVERY_NEED_PROBLEM, DELIVERY_NEED_CLEARANCE}:
            self._save(
                scope,
                csv_issue=export_issue,
                delivery=delivery,
                retry_not_before=retry_not_before,
            )
            return

        if self._cooldown_active(retry_not_before):
            self._save(
                scope,
                csv_issue=export_issue,
                delivery=delivery,
                retry_not_before=retry_not_before,
            )
            return

        text = (
            self._problem_text(export_issue or "missing", details)
            if delivery == DELIVERY_NEED_PROBLEM
            else self._recovery_text()
        )
        sent, retry_not_before = await self._deliver(text)
        if sent:
            if delivery == DELIVERY_NEED_PROBLEM:
                delivery = DELIVERY_PROBLEM_SENT
            else:
                delivery = DELIVERY_IDLE
            retry_not_before = None
        self._save(
            scope,
            csv_issue=export_issue,
            delivery=delivery,
            retry_not_before=retry_not_before,
        )

    async def _deliver(self, text: str) -> tuple[bool, str | None]:
        client = self._client_or_create()
        try:
            await client.send_message(text)
            return True, None
        except TelegramRateLimited as error:
            logger.warning(
                "Telegram ограничил частоту запросов; следующая попытка через %.0f с",
                error.retry_after,
            )
            return False, self._next_retry(timedelta(seconds=error.retry_after))
        except TelegramPermanentError as error:
            logger.warning(
                "Telegram отклонил уведомление без немедленного повтора: %s",
                redact(str(error), self._secrets()),
            )
            return False, self._next_retry(PERMANENT_COOLDOWN)
        except (TelegramDeliveryError, httpx.HTTPError, OSError, ValueError) as error:
            logger.warning(
                "Telegram-уведомление не доставлено: %s",
                redact(str(error), self._secrets()),
            )
            return False, self._next_retry(TRANSIENT_COOLDOWN)

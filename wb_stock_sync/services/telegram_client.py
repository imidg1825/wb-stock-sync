import logging
from typing import Self

import httpx

from wb_stock_sync.utils.logging import get_logger, redact

logger = get_logger(__name__)

TELEGRAM_API_ORIGIN = "https://api.telegram.org"
PERMANENT_STATUS = frozenset({400, 401, 403, 404})


class TelegramDeliveryError(RuntimeError):
    """Telegram rejected the message or returned an unexpected payload."""


class TelegramPermanentError(TelegramDeliveryError):
    """Client-side Telegram rejection that must not be retried immediately."""

    def __init__(self, status_code: int, detail: str = ""):
        self.status_code = status_code
        super().__init__(detail or f"Telegram HTTP {status_code}")


class TelegramRateLimited(TelegramDeliveryError):
    """Telegram asked the client to wait before the next attempt."""

    def __init__(self, retry_after: float):
        self.retry_after = max(0.0, float(retry_after))
        super().__init__(f"Telegram HTTP 429; retry_after={self.retry_after:.0f}s")


class _SecretLogFilter(logging.Filter):
    """Keep Telegram bot tokens out of httpx/httpcore log records."""

    def __init__(self, secrets: tuple[str, ...]):
        super().__init__()
        self.secrets = secrets

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            message = record.getMessage()
        except (TypeError, ValueError):
            return True
        record.msg = redact(message, self.secrets)
        record.args = ()
        return True


def _retry_after_seconds(response: httpx.Response) -> float:
    try:
        payload = response.json()
    except ValueError:
        payload = None
    if isinstance(payload, dict):
        parameters = payload.get("parameters")
        if isinstance(parameters, dict):
            value = parameters.get("retry_after")
            if isinstance(value, (int, float)) and value >= 0:
                return float(value)
    header = response.headers.get("Retry-After", "").strip()
    if header.isdigit():
        return float(header)
    return 60.0


def _describe_transport_error(error: Exception) -> str:
    """Build a human-readable transport error when httpx leaves str(error) empty."""
    detail = str(error).strip()
    if detail:
        return detail
    if isinstance(error, httpx.ConnectTimeout):
        return "таймаут подключения к api.telegram.org"
    if isinstance(error, httpx.ReadTimeout):
        return "таймаут чтения ответа Telegram"
    if isinstance(error, httpx.WriteTimeout):
        return "таймаут записи запроса Telegram"
    if isinstance(error, httpx.PoolTimeout):
        return "таймаут пула соединений Telegram"
    if isinstance(error, httpx.ConnectError):
        return "ошибка подключения к api.telegram.org"
    if isinstance(error, httpx.TimeoutException):
        return "таймаут запроса к Telegram"
    if isinstance(error, httpx.HTTPError):
        return f"сетевая ошибка Telegram ({type(error).__name__})"
    return type(error).__name__


class TelegramClient:
    """Dedicated HTTPX client for Telegram Bot API (no WB credentials)."""

    def __init__(
        self,
        bot_token: str,
        chat_id: str,
        *,
        trust_env: bool = True,
        client: httpx.AsyncClient | None = None,
    ):
        self._bot_token = bot_token
        self._chat_id = chat_id
        self._owns_client = client is None
        self._log_filter = _SecretLogFilter((bot_token,))
        for name in ("httpx", "httpcore"):
            logging.getLogger(name).addFilter(self._log_filter)
        self._client = client or httpx.AsyncClient(
            base_url=TELEGRAM_API_ORIGIN,
            timeout=10.0,
            trust_env=trust_env,
            follow_redirects=False,
            headers={"User-Agent": "wb-stock-sync-telegram/1.0"},
        )

    def __repr__(self) -> str:
        return "TelegramClient(chat_id=***, token=***)"

    def __str__(self) -> str:
        return self.__repr__()

    async def aclose(self) -> None:
        for name in ("httpx", "httpcore"):
            logging.getLogger(name).removeFilter(self._log_filter)
        if self._owns_client:
            await self._client.aclose()

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(self, *args) -> None:
        await self.aclose()

    def _endpoint(self) -> str:
        # Bot API places the token in the path; never log this URL unredacted.
        return f"/bot{self._bot_token}/sendMessage"

    def _safe_error(self, error: Exception) -> str:
        return redact(_describe_transport_error(error), (self._bot_token,))

    async def send_message(self, text: str) -> None:
        """Send one message attempt. Retries across cycles are owned by the notifier."""
        secrets = (self._bot_token,)
        try:
            response = await self._client.post(
                self._endpoint(),
                json={"chat_id": self._chat_id, "text": text},
            )
        except httpx.HTTPError as error:
            raise TelegramDeliveryError(self._safe_error(error)) from None

        if response.status_code == 429:
            raise TelegramRateLimited(_retry_after_seconds(response))
        if response.status_code in PERMANENT_STATUS:
            raise TelegramPermanentError(
                response.status_code, f"Telegram HTTP {response.status_code}"
            )
        if response.status_code >= 500:
            raise TelegramDeliveryError(f"Telegram HTTP {response.status_code}")
        if response.status_code != 200:
            raise TelegramDeliveryError(f"Telegram HTTP {response.status_code}")

        try:
            payload = response.json()
        except ValueError as error:
            raise TelegramDeliveryError(self._safe_error(error)) from None
        if not isinstance(payload, dict) or payload.get("ok") is not True:
            description = ""
            error_code = None
            if isinstance(payload, dict):
                description = str(payload.get("description") or "")
                error_code = payload.get("error_code")
            detail = redact(f"Telegram отклонил сообщение: {description}", secrets)
            if error_code in PERMANENT_STATUS or response.status_code in PERMANENT_STATUS:
                raise TelegramPermanentError(int(error_code or 400), detail)
            if error_code == 429:
                raise TelegramRateLimited(_retry_after_seconds(response))
            raise TelegramDeliveryError(detail)

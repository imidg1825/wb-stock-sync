import logging

import httpx
from tenacity import (
    after_log,
    before_sleep_log,
    retry,
    retry_if_exception,
    stop_after_attempt,
    wait_exponential,
)

logger = logging.getLogger("wb_stock_sync.retry")


def is_retryable_error(exc: Exception) -> bool:
    """Determine if an exception is retryable.

    Only retry transient errors:
    - Network errors (timeout, connection error)
    - 429 Too Many Requests (rate limit)
    - 500, 502, 503, 504 server errors

    Do NOT retry:
    - 400 Bad Request (invalid request data)
    - 401 Unauthorized (auth failure)
    - 403 Forbidden (permission denied)
    - 404 Not Found
    - Other 4xx errors (client errors that won't succeed on retry)
    """
    if isinstance(exc, httpx.HTTPStatusError):
        status = exc.response.status_code
        # Only retry rate limit and server errors
        return status in {429, 500, 502, 503, 504}

    # Network/timeout errors are retryable
    return isinstance(exc, (httpx.TimeoutException, httpx.NetworkError, httpx.RemoteProtocolError))


def get_retry_decorator(max_attempts: int = 5):
    """Create retry decorator with exponential backoff.

    Only retries transient errors (network, timeout, 429, 5xx).
    Does NOT retry permanent errors (4xx except 429).
    """
    return retry(
        reraise=True,
        stop=stop_after_attempt(max_attempts),
        wait=wait_exponential(multiplier=1, min=1, max=30),
        retry=retry_if_exception(is_retryable_error),
        before_sleep=before_sleep_log(logger, logging.WARNING),
        after=after_log(logger, logging.INFO),
    )

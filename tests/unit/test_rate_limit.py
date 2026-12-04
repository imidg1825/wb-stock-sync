import httpx

from wb_stock_sync.services.wb_client import RateLimiter


def test_rate_limiter_initial_state():
    limiter = RateLimiter()
    assert limiter.remaining == 1000
    assert limiter.limit == 1000
    assert limiter.reset_time == 0


def test_rate_limiter_updates_from_headers():
    limiter = RateLimiter()
    headers = httpx.Headers(
        {
            "X-Ratelimit-Remaining": "50",
            "X-Ratelimit-Limit": "100",
            "X-Ratelimit-Reset": "30",
        }
    )
    limiter.update_from_headers(headers)
    assert limiter.remaining == 50
    assert limiter.limit == 100
    # reset_time should be current time + 30 (approximately)
    import time

    assert limiter.reset_time > time.monotonic()
    assert limiter.reset_time < time.monotonic() + 31


def test_rate_limiter_wait_when_exhausted():
    limiter = RateLimiter()
    limiter.remaining = 0
    import time

    limiter.reset_time = time.monotonic() + 10  # 10 seconds in future
    wait = limiter.wait_if_needed()
    assert wait > 9.9  # approximately 10 seconds
    assert wait < 10.5


def test_rate_limiter_no_wait_when_available():
    limiter = RateLimiter()
    limiter.remaining = 10
    wait = limiter.wait_if_needed()
    assert wait == 0


def test_rate_limiter_missing_headers_no_change():
    limiter = RateLimiter()
    original_remaining = limiter.remaining
    headers = httpx.Headers({})  # no rate limit headers
    limiter.update_from_headers(headers)
    assert limiter.remaining == original_remaining

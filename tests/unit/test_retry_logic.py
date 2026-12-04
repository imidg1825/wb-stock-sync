import httpx

from wb_stock_sync.utils.retry import get_retry_decorator, is_retryable_error


def test_is_retryable_429():
    response = httpx.Response(429, request=httpx.Request("GET", "/"))
    exc = httpx.HTTPStatusError("429", request=response.request, response=response)
    assert is_retryable_error(exc) is True


def test_is_retryable_500():
    response = httpx.Response(500, request=httpx.Request("GET", "/"))
    exc = httpx.HTTPStatusError("500", request=response.request, response=response)
    assert is_retryable_error(exc) is True


def test_is_retryable_502():
    response = httpx.Response(502, request=httpx.Request("GET", "/"))
    exc = httpx.HTTPStatusError("502", request=response.request, response=response)
    assert is_retryable_error(exc) is True


def test_is_retryable_503():
    response = httpx.Response(503, request=httpx.Request("GET", "/"))
    exc = httpx.HTTPStatusError("503", request=response.request, response=response)
    assert is_retryable_error(exc) is True


def test_is_retryable_400_not_retryable():
    response = httpx.Response(400, request=httpx.Request("GET", "/"))
    exc = httpx.HTTPStatusError("400", request=response.request, response=response)
    assert is_retryable_error(exc) is False


def test_is_retryable_401_not_retryable():
    response = httpx.Response(401, request=httpx.Request("GET", "/"))
    exc = httpx.HTTPStatusError("401", request=response.request, response=response)
    assert is_retryable_error(exc) is False


def test_is_retryable_403_not_retryable():
    response = httpx.Response(403, request=httpx.Request("GET", "/"))
    exc = httpx.HTTPStatusError("403", request=response.request, response=response)
    assert is_retryable_error(exc) is False


def test_is_retryable_404_not_retryable():
    response = httpx.Response(404, request=httpx.Request("GET", "/"))
    exc = httpx.HTTPStatusError("404", request=response.request, response=response)
    assert is_retryable_error(exc) is False


def test_is_retryable_timeout():
    exc = httpx.TimeoutException("timeout")
    assert is_retryable_error(exc) is True


def test_is_retryable_network_error():
    exc = httpx.NetworkError("network error")
    assert is_retryable_error(exc) is True


def test_is_retryable_connect_error():
    exc = httpx.ConnectError("connection failed")
    assert is_retryable_error(exc) is True


def test_get_retry_decorator_returns_callable():
    decorator = get_retry_decorator(max_attempts=3)
    assert callable(decorator)

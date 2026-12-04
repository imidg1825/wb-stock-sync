import json
import logging
import sys

from wb_stock_sync.utils.logging import (
    JSONLinesFormatter,
    TokenMaskingFormatter,
    cycle_id,
)


def test_token_masking_formatter_masks_authorization():
    formatter = TokenMaskingFormatter("%(message)s")
    record = logging.LogRecord(
        name="test",
        level=logging.INFO,
        pathname="",
        lineno=1,
        msg="Authorization: Bearer secret_token_123",
        args=(),
        exc_info=None,
    )
    formatted = formatter.format(record)
    assert "secret_token_123" not in formatted
    assert "Authorization: ***" in formatted


def test_token_masking_formatter_masks_x_auth_token():
    formatter = TokenMaskingFormatter("%(message)s")
    record = logging.LogRecord(
        name="test",
        level=logging.INFO,
        pathname="",
        lineno=1,
        msg="X-Auth-Token: my_secret_token",
        args=(),
        exc_info=None,
    )
    formatted = formatter.format(record)
    assert "my_secret_token" not in formatted
    assert "X-Auth-Token: ***" in formatted


def test_token_masking_formatter_masks_token_in_url():
    formatter = TokenMaskingFormatter("%(message)s")
    record = logging.LogRecord(
        name="test",
        level=logging.INFO,
        pathname="",
        lineno=1,
        msg="GET https://api.example.com?token=abc123&other=value",
        args=(),
        exc_info=None,
    )
    formatted = formatter.format(record)
    assert "abc123" not in formatted
    assert "token=***" in formatted


def test_json_lines_formatter():
    formatter = JSONLinesFormatter()
    record = logging.LogRecord(
        name="test.logger",
        level=logging.INFO,
        pathname="",
        lineno=1,
        msg="Test message",
        args=(),
        exc_info=None,
    )
    record.extra_field = "extra_value"

    formatted = formatter.format(record)
    parsed = json.loads(formatted)

    assert parsed["level"] == "INFO"
    assert parsed["logger"] == "test.logger"
    assert parsed["message"] == "Test message"
    assert parsed["extra_field"] == "extra_value"
    assert "timestamp" in parsed


def test_json_lines_formatter_masks_token():
    formatter = JSONLinesFormatter()
    record = logging.LogRecord(
        name="test",
        level=logging.INFO,
        pathname="",
        lineno=1,
        msg="Authorization: Bearer secret123",
        args=(),
        exc_info=None,
    )

    formatted = formatter.format(record)
    parsed = json.loads(formatted)

    assert "secret123" not in parsed["message"]
    assert "***" in parsed["message"]


def test_json_lines_masks_nested_secrets_cookies_and_exception():
    formatter = JSONLinesFormatter()
    try:
        raise ValueError('request failed: {"api_key":"exception-secret"}')
    except ValueError:
        record = logging.LogRecord(
            "test",
            logging.ERROR,
            "",
            1,
            "Cookie: session=private-a; second=private-b",
            (),
            sys.exc_info(),
        )
    record.response = {
        "body": [
            {"credentials": {"password": "nested-secret"}},
            {"tokens": ["array-secret"]},
            "api_key=text-secret",
        ]
    }
    record.headers = {"authorization": "header-secret", "set-cookie": "x=cookie-secret"}
    rendered = formatter.format(record)
    for secret in (
        "private-a",
        "private-b",
        "exception-secret",
        "nested-secret",
        "array-secret",
        "text-secret",
        "header-secret",
        "cookie-secret",
    ):
        assert secret not in rendered
    assert json.loads(rendered)["response"]["body"][0]["credentials"] == "***"


def test_text_formatting_masks_arbitrary_auth_scheme_and_json_credentials():
    formatter = TokenMaskingFormatter()
    message = 'Authorization=Basic mock-base64\nMetadata: {"api_key":{"value":"mock-embedded-key"}}'
    record = logging.LogRecord("test", logging.WARNING, "", 1, message, (), None)
    rendered = formatter.format(record)
    assert "mock-base64" not in rendered
    assert "mock-embedded-key" not in rendered


def test_http_request_logs_full_body_beyond_former_size_limit(caplog, monkeypatch):
    from wb_stock_sync.utils import logging as logging_utils

    logger = logging.getLogger("wb_stock_sync.test.http_full_request")
    logger.handlers.clear()
    logger.addHandler(logging.StreamHandler())
    logger.setLevel(logging.INFO)
    # Former artificial limit was 262_144 JSON characters.
    large_body = {
        "cards": [{"nmID": i, "vendorCode": f"sku-{i}", "title": "x" * 80} for i in range(4_000)]
    }
    encoded = json.dumps(large_body, ensure_ascii=False)
    assert len(encoded) > 262_144

    with caplog.at_level(logging.INFO, logger=logger.name):
        token = cycle_id.set(42)
        try:
            logging_utils.log_http_request(
                logger,
                "POST",
                "https://content-api-sandbox.wildberries.ru/content/v2/get/cards/list",
                headers={"authorization": "wb-secret-token"},
                body=large_body,
                attempt=1,
                secrets=("wb-secret-token",),
            )
        finally:
            cycle_id.reset(token)

    record = next(r for r in caplog.records if r.message == "HTTP Request")
    assert getattr(record, "body", None) == large_body
    assert not isinstance(getattr(record, "body", None), dict) or "truncated" not in record.body
    assert record.attempt == 1
    assert record.method == "POST"
    assert "wb-secret-token" not in json.dumps(record.headers, ensure_ascii=False)


def test_http_response_logs_full_catalog_body_and_keeps_metadata(caplog):
    from wb_stock_sync.utils import logging as logging_utils

    logger = logging.getLogger("wb_stock_sync.test.http_full_response")
    logger.handlers.clear()
    logger.addHandler(logging.StreamHandler())
    logger.setLevel(logging.INFO)
    large_body = {
        "cards": [
            {
                "nmID": i,
                "sizes": [{"chrtID": 1000 + i, "skus": [f"{2000000000000 + i}"]}],
                "padding": "y" * 64,
            }
            for i in range(3_500)
        ]
    }
    assert len(json.dumps(large_body, ensure_ascii=False)) > 262_144
    secrets = ("wb-secret-token", "123456:ABC-telegram-secret")

    with caplog.at_level(logging.INFO, logger=logger.name):
        token = cycle_id.set(7)
        try:
            logging_utils.log_http_response(
                logger,
                200,
                headers={"set-cookie": "sid=cookie-secret", "authorization": "wb-secret-token"},
                body={
                    **large_body,
                    "echo": "wb-secret-token",
                    "bot": "https://api.telegram.org/bot123456:ABC-telegram-secret/sendMessage",
                },
                duration_ms=1234,
                attempt=2,
                secrets=secrets,
            )
        finally:
            cycle_id.reset(token)

    record = next(r for r in caplog.records if r.message == "HTTP Response")
    body = record.body
    assert isinstance(body, dict)
    assert "truncated" not in body
    assert "preview" not in body
    assert len(body["cards"]) == 3_500
    assert body["cards"][0]["sizes"][0]["chrtID"] == 1000
    assert record.status == 200
    assert record.duration_ms == 1234
    assert record.attempt == 2
    rendered = JSONLinesFormatter(secrets=secrets).format(record)
    assert "wb-secret-token" not in rendered
    assert "123456:ABC-telegram-secret" not in rendered
    assert "cookie-secret" not in rendered
    assert '"truncated"' not in rendered

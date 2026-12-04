import json
from datetime import UTC, datetime
from unittest.mock import AsyncMock

import httpx
import pytest

from wb_stock_sync.config import Settings, get_settings
from wb_stock_sync.services.csv_reader import CSVReader
from wb_stock_sync.services.mapping_cache import MappingCache
from wb_stock_sync.services.sync_engine import SyncEngine
from wb_stock_sync.services.telegram_client import TelegramClient
from wb_stock_sync.services.telegram_notifier import TelegramNotifier
from wb_stock_sync.services.wb_client import WBClient
from wb_stock_sync.storage.sqlite import SQLiteStorage
from wb_stock_sync.utils.logging import redact

HEADER = "баркод;остаток\n"
TOKEN = "123456:ABC-DEF_telegram-test-token"
CHAT = "424242"
API = "https://api.telegram.org"


@pytest.fixture
def scenario(tmp_path, monkeypatch):
    monkeypatch.setenv("TELEGRAM_ENABLED", "true")
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", TOKEN)
    monkeypatch.setenv("TELEGRAM_CHAT_ID", CHAT)
    conf = Settings(_env_file=None)
    path = tmp_path / "stocks.csv"
    db = SQLiteStorage(tmp_path / "history.db")
    cache = MappingCache(db)
    cache._cache = {"2015441575701": [111]}
    cache._last_refresh = datetime.now(UTC).timestamp()
    api = AsyncMock(spec=WBClient)
    api.verify_warehouse.return_value = True
    api.update_stocks.return_value = httpx.Response(204)
    api.verify_stocks.return_value = {111: 8}
    return path, db, cache, api, conf


def _engine(path, cache, api, db, conf, notifier):
    return SyncEngine(
        CSVReader(path),
        cache,
        api,
        db,
        config=conf,
        telegram=notifier,
    )


async def _cycle(path, cache, api, db, conf, client=None):
    notifier = TelegramNotifier(db, conf, client=client)
    return await _engine(path, cache, api, db, conf, notifier).run_cycle()


@pytest.mark.asyncio
async def test_first_problem_sends_russian_alert(scenario, respx_mock):
    path, db, cache, api, conf = scenario
    route = respx_mock.post(url__regex=rf"{API}/bot.+/sendMessage").respond(
        200, json={"ok": True, "result": {"message_id": 1}}
    )
    assert not path.exists()
    run = await _cycle(path, cache, api, db, conf)
    assert run.status == "failed"
    assert route.call_count == 1
    body = json.loads(route.calls.last.request.content)
    assert body["chat_id"] == CHAT
    assert "отсутствует" in body["text"]
    assert "WB Stock Sync" in body["text"]
    assert TOKEN not in body["text"]
    assert "Authorization" not in route.calls.last.request.headers


@pytest.mark.asyncio
async def test_same_problem_is_not_duplicated_each_cycle(scenario, respx_mock):
    path, db, cache, api, conf = scenario
    route = respx_mock.post(url__regex=rf"{API}/bot.+/sendMessage").respond(
        200, json={"ok": True, "result": {"message_id": 1}}
    )
    path.write_text(HEADER, encoding="utf-8")
    await _cycle(path, cache, api, db, conf)
    await _cycle(path, cache, api, db, conf)
    await _cycle(path, cache, api, db, conf)
    assert route.call_count == 1


@pytest.mark.asyncio
async def test_alert_state_survives_storage_restart(scenario, respx_mock, tmp_path):
    path, db, cache, api, conf = scenario
    route = respx_mock.post(url__regex=rf"{API}/bot.+/sendMessage").respond(
        200, json={"ok": True, "result": {"message_id": 1}}
    )
    path.write_bytes(b"")
    await _cycle(path, cache, api, db, conf)
    assert route.call_count == 1
    db.close()
    restarted = SQLiteStorage(tmp_path / "history.db")
    await _cycle(path, cache, api, restarted, conf)
    assert route.call_count == 1


@pytest.mark.asyncio
async def test_recovery_sends_one_clearance_without_claiming_verified_sync(scenario, respx_mock):
    path, db, cache, api, conf = scenario
    route = respx_mock.post(url__regex=rf"{API}/bot.+/sendMessage").respond(
        200, json={"ok": True, "result": {"message_id": 1}}
    )
    path.write_text(HEADER, encoding="utf-8")
    await _cycle(path, cache, api, db, conf)
    path.write_text(HEADER + "2015441575701;8\n", encoding="utf-8")
    recovered = await _cycle(path, cache, api, db, conf)
    assert recovered.status == "success"
    assert route.call_count == 2
    clearance = json.loads(route.calls.last.request.content)["text"]
    assert "пригоден" in clearance.lower() or "восстанов" in clearance.lower()
    assert "не о подтверждённом успехе" in clearance.lower()


@pytest.mark.asyncio
async def test_problem_after_recovery_sends_new_alert(scenario, respx_mock):
    path, db, cache, api, conf = scenario
    route = respx_mock.post(url__regex=rf"{API}/bot.+/sendMessage").respond(
        200, json={"ok": True, "result": {"message_id": 1}}
    )
    path.write_text(HEADER, encoding="utf-8")
    await _cycle(path, cache, api, db, conf)
    path.write_text(HEADER + "2015441575701;8\n", encoding="utf-8")
    await _cycle(path, cache, api, db, conf)
    path.unlink()
    await _cycle(path, cache, api, db, conf)
    assert route.call_count == 3


@pytest.mark.asyncio
async def test_telegram_network_failure_does_not_block_sync(scenario, respx_mock):
    path, db, cache, api, conf = scenario
    respx_mock.post(url__regex=rf"{API}/bot.+/sendMessage").mock(
        side_effect=httpx.ConnectError("offline")
    )
    path.write_text(HEADER, encoding="utf-8")
    run = await _cycle(path, cache, api, db, conf)
    assert run.status == "failed"
    assert run.export_issue == "header_only"
    assert any("только заголовок" in error.details for error in run.errors)
    api.update_stocks.assert_not_awaited()

    path.write_text(HEADER + "2015441575701;8\n", encoding="utf-8")
    recovered = await _cycle(path, cache, api, db, conf)
    assert recovered.status == "success"
    assert recovered.rows_verified == 1
    api.update_stocks.assert_awaited()


def _only_alert_state(db: SQLiteStorage):
    rows = db._get_conn().execute("SELECT * FROM telegram_alert_state").fetchall()
    assert len(rows) == 1
    return rows[0]


def _clear_retry_cooldown(db: SQLiteStorage) -> None:
    row = _only_alert_state(db)
    db.set_telegram_alert_state(
        row["scope"],
        csv_issue=row["csv_issue"],
        delivery=row["delivery"],
        retry_not_before=None,
    )


@pytest.mark.asyncio
async def test_unsuccessful_telegram_response_retries_on_later_cycle(scenario, respx_mock):
    path, db, cache, api, conf = scenario
    route = respx_mock.post(url__regex=rf"{API}/bot.+/sendMessage").respond(
        200, json={"ok": False, "description": "Forbidden", "error_code": 403}
    )
    path.write_bytes(b"")
    await _cycle(path, cache, api, db, conf)
    assert route.call_count == 1
    route.respond(200, json={"ok": True, "result": {"message_id": 7}})
    _clear_retry_cooldown(db)
    await _cycle(path, cache, api, db, conf)
    assert route.call_count == 2


@pytest.mark.asyncio
async def test_http_500_retries_on_later_cycle_without_inline_spam(scenario, respx_mock):
    path, db, cache, api, conf = scenario
    route = respx_mock.post(url__regex=rf"{API}/bot.+/sendMessage").respond(500, text="boom")
    path.write_text(HEADER, encoding="utf-8")
    await _cycle(path, cache, api, db, conf)
    assert route.call_count == 1
    route.respond(200, json={"ok": True, "result": {"message_id": 8}})
    _clear_retry_cooldown(db)
    await _cycle(path, cache, api, db, conf)
    assert route.call_count == 2


@pytest.mark.asyncio
async def test_disabled_telegram_makes_no_http_calls(scenario, respx_mock, monkeypatch):
    path, db, cache, api, conf = scenario
    monkeypatch.setenv("TELEGRAM_ENABLED", "false")
    conf = Settings(_env_file=None)
    route = respx_mock.post(url__regex=rf"{API}/bot.+/sendMessage").respond(
        200, json={"ok": True, "result": {"message_id": 1}}
    )
    path.write_text(HEADER, encoding="utf-8")
    await _cycle(path, cache, api, db, conf)
    assert route.call_count == 0
    api.update_stocks.assert_not_awaited()


@pytest.mark.asyncio
async def test_incomplete_telegram_config_skips_api_and_keeps_sync(
    scenario, respx_mock, monkeypatch, caplog
):
    path, db, cache, api, conf = scenario
    monkeypatch.setenv("TELEGRAM_ENABLED", "true")
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "")
    monkeypatch.setenv("TELEGRAM_CHAT_ID", CHAT)
    conf = Settings(_env_file=None)
    route = respx_mock.post(url__regex=rf"{API}/bot.+/sendMessage").respond(
        200, json={"ok": True, "result": {"message_id": 1}}
    )
    path.write_text(HEADER + "2015441575701;8\n", encoding="utf-8")
    with caplog.at_level("WARNING"):
        run = await _cycle(path, cache, api, db, conf)
    assert run.status == "success"
    assert route.call_count == 0
    assert any("Telegram" in record.message for record in caplog.records)


@pytest.mark.asyncio
async def test_telegram_token_never_leaks_into_logs_or_redacted_urls(scenario):
    _path, _db, _cache, _api, conf = scenario
    url = f"{API}/bot{TOKEN}/sendMessage"
    assert TOKEN not in redact(url, (TOKEN,))
    assert TOKEN not in redact(f"failed: {url}", (conf.wb_api_token, TOKEN))
    client = TelegramClient(TOKEN, CHAT)
    assert TOKEN not in repr(client)
    assert TOKEN not in str(client)


@pytest.mark.asyncio
async def test_wb_authorization_is_not_sent_to_telegram(scenario, respx_mock):
    path, db, cache, api, conf = scenario
    route = respx_mock.post(url__regex=rf"{API}/bot.+/sendMessage").respond(
        200, json={"ok": True, "result": {"message_id": 1}}
    )
    path.write_text(HEADER, encoding="utf-8")
    await _cycle(path, cache, api, db, conf)
    headers = {k.lower(): v for k, v in route.calls.last.request.headers.items()}
    assert "authorization" not in headers
    assert conf.wb_api_token not in json.dumps(headers)


def test_once_mode_sends_telegram_alert(respx_mock, tmp_path, monkeypatch, capsys):
    from wb_stock_sync import main as entry

    monkeypatch.setenv("TELEGRAM_ENABLED", "true")
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", TOKEN)
    monkeypatch.setenv("TELEGRAM_CHAT_ID", CHAT)
    conf = get_settings()
    monkeypatch.setattr(conf, "stocks_csv_path", tmp_path / "missing.csv")
    monkeypatch.setattr(conf, "db_path", tmp_path / "once.db")
    monkeypatch.setattr(conf, "telegram_enabled", True)
    monkeypatch.setattr(conf, "telegram_bot_token", TOKEN)
    monkeypatch.setattr(conf, "telegram_chat_id", CHAT)
    route = respx_mock.post(url__regex=rf"{API}/bot.+/sendMessage").respond(
        200, json={"ok": True, "result": {"message_id": 1}}
    )
    assert entry.main(["--once"]) == 1
    assert route.call_count == 1
    assert "failed" in capsys.readouterr().out


@pytest.mark.asyncio
async def test_usable_export_with_wb_failure_is_not_a_csv_clearance_without_prior_problem(
    scenario, respx_mock
):
    path, db, cache, api, conf = scenario
    route = respx_mock.post(url__regex=rf"{API}/bot.+/sendMessage").respond(
        200, json={"ok": True, "result": {"message_id": 1}}
    )
    path.write_text(HEADER + "2015441575701;8\n", encoding="utf-8")
    api.update_stocks.side_effect = httpx.HTTPStatusError(
        "500",
        request=httpx.Request("PUT", "https://marketplace-api-sandbox.wildberries.ru"),
        response=httpx.Response(500),
    )
    run = await _cycle(path, cache, api, db, conf)
    assert run.status == "failed"
    assert route.call_count == 0


@pytest.mark.asyncio
async def test_permanent_telegram_errors_are_not_retried_inline(scenario, respx_mock, monkeypatch):
    path, db, cache, api, conf = scenario
    sleeps = AsyncMock()
    monkeypatch.setattr("asyncio.sleep", sleeps)
    route = respx_mock.post(url__regex=rf"{API}/bot.+/sendMessage").respond(
        401, text="unauthorized"
    )
    path.write_text(HEADER, encoding="utf-8")
    await _cycle(path, cache, api, db, conf)
    assert route.call_count == 1
    assert sleeps.await_count == 0
    # Cooldown blocks the next cycle until it expires.
    await _cycle(path, cache, api, db, conf)
    assert route.call_count == 1
    _clear_retry_cooldown(db)
    await _cycle(path, cache, api, db, conf)
    assert route.call_count == 2


@pytest.mark.asyncio
async def test_http_429_uses_retry_after_without_blocking_cycle(scenario, respx_mock, monkeypatch):
    path, db, cache, api, conf = scenario
    sleeps = AsyncMock()
    monkeypatch.setattr("asyncio.sleep", sleeps)
    route = respx_mock.post(url__regex=rf"{API}/bot.+/sendMessage").respond(
        429,
        json={"ok": False, "parameters": {"retry_after": 120}, "description": "Too Many Requests"},
    )
    path.write_text(HEADER, encoding="utf-8")
    await _cycle(path, cache, api, db, conf)
    assert route.call_count == 1
    assert sleeps.await_count == 0
    row = _only_alert_state(db)
    assert row["retry_not_before"] is not None
    await _cycle(path, cache, api, db, conf)
    assert route.call_count == 1


@pytest.mark.asyncio
async def test_token_redacted_in_httpx_errors_and_logger_output(scenario, respx_mock, caplog):
    path, db, cache, api, conf = scenario
    respx_mock.post(url__regex=rf"{API}/bot.+/sendMessage").mock(
        side_effect=httpx.ConnectError(
            f"connection failed to {API}/bot{TOKEN}/sendMessage",
            request=httpx.Request("POST", f"{API}/bot{TOKEN}/sendMessage"),
        )
    )
    path.write_text(HEADER, encoding="utf-8")
    with caplog.at_level("WARNING"):
        await _cycle(path, cache, api, db, conf)
    blob = "\n".join(record.getMessage() for record in caplog.records)
    assert TOKEN not in blob
    assert f"/bot{TOKEN}/" not in blob


@pytest.mark.asyncio
async def test_connect_timeout_logs_readable_reason_without_token(scenario, respx_mock, caplog):
    path, db, cache, api, conf = scenario
    request = httpx.Request("POST", f"{API}/bot{TOKEN}/sendMessage")
    respx_mock.post(url__regex=rf"{API}/bot.+/sendMessage").mock(
        side_effect=httpx.ConnectTimeout("", request=request)
    )
    path.write_text(HEADER, encoding="utf-8")
    with caplog.at_level("WARNING"):
        await _cycle(path, cache, api, db, conf)
    messages = [
        record.getMessage() for record in caplog.records if "Telegram" in record.getMessage()
    ]
    assert messages
    blob = "\n".join(messages)
    assert TOKEN not in blob
    assert "таймаут" in blob.lower() or "timeout" in blob.lower() or "подключ" in blob.lower()
    assert not blob.rstrip().endswith(":")


@pytest.mark.asyncio
async def test_telegram_client_uses_trust_env_setting():
    async with TelegramClient(TOKEN, CHAT, trust_env=True) as client:
        assert client._client.trust_env is True


@pytest.mark.asyncio
async def test_telegram_client_can_disable_trust_env():
    async with TelegramClient(TOKEN, CHAT, trust_env=False) as client:
        assert client._client.trust_env is False


@pytest.mark.asyncio
async def test_notifier_passes_trust_env_from_settings(scenario, monkeypatch):
    _path, db, _cache, _api, conf = scenario
    monkeypatch.setattr(conf, "telegram_trust_env", False)
    created = {}

    class FakeClient(TelegramClient):
        def __init__(self, bot_token, chat_id, *, trust_env=True, client=None):
            created["trust_env"] = trust_env
            super().__init__(bot_token, chat_id, trust_env=trust_env, client=client)

    monkeypatch.setattr("wb_stock_sync.services.telegram_notifier.TelegramClient", FakeClient)
    notifier = TelegramNotifier(db, conf)
    built = notifier._client_or_create()
    assert created["trust_env"] is False
    await built.aclose()


@pytest.mark.asyncio
async def test_new_problem_after_failed_clearance_is_not_missed(scenario, respx_mock):
    path, db, cache, api, conf = scenario
    route = respx_mock.post(url__regex=rf"{API}/bot.+/sendMessage").respond(
        200, json={"ok": True, "result": {"message_id": 1}}
    )
    path.write_text(HEADER, encoding="utf-8")
    await _cycle(path, cache, api, db, conf)
    assert route.call_count == 1

    route.respond(500, text="boom")
    path.write_text(HEADER + "2015441575701;8\n", encoding="utf-8")
    await _cycle(path, cache, api, db, conf)
    assert _only_alert_state(db)["delivery"] == "need_clearance"

    _clear_retry_cooldown(db)
    path.unlink()
    route.respond(200, json={"ok": True, "result": {"message_id": 9}})
    await _cycle(path, cache, api, db, conf)
    assert route.call_count >= 3
    body = json.loads(route.calls.last.request.content)["text"]
    assert "отсутствует" in body
    assert _only_alert_state(db)["delivery"] == "problem_sent"


@pytest.mark.asyncio
async def test_delivery_state_survives_restart_across_failed_clearance(
    scenario, respx_mock, tmp_path
):
    path, db, cache, api, conf = scenario
    route = respx_mock.post(url__regex=rf"{API}/bot.+/sendMessage").respond(
        200, json={"ok": True, "result": {"message_id": 1}}
    )
    path.write_text(HEADER, encoding="utf-8")
    await _cycle(path, cache, api, db, conf)
    route.respond(500, text="boom")
    path.write_text(HEADER + "2015441575701;8\n", encoding="utf-8")
    await _cycle(path, cache, api, db, conf)
    assert _only_alert_state(db)["delivery"] == "need_clearance"
    db.close()

    restarted = SQLiteStorage(tmp_path / "history.db")
    assert (
        restarted.get_telegram_alert_state(_only_alert_state(restarted)["scope"])["delivery"]
        == "need_clearance"
    )
    _clear_retry_cooldown(restarted)
    route.respond(200, json={"ok": True, "result": {"message_id": 11}})
    await _cycle(path, cache, api, restarted, conf)
    assert _only_alert_state(restarted)["delivery"] == "idle"


@pytest.mark.asyncio
async def test_telegram_failure_does_not_sleep_inside_sync_cycle(scenario, respx_mock, monkeypatch):
    path, db, cache, api, conf = scenario
    sleeps = AsyncMock()
    monkeypatch.setattr("asyncio.sleep", sleeps)
    respx_mock.post(url__regex=rf"{API}/bot.+/sendMessage").respond(
        429, json={"ok": False, "parameters": {"retry_after": 600}}
    )
    path.write_text(HEADER, encoding="utf-8")
    await _cycle(path, cache, api, db, conf)
    assert sleeps.await_count == 0


def test_once_mode_finishes_telegram_attempt_without_background_tasks(
    respx_mock, tmp_path, monkeypatch, capsys
):
    from wb_stock_sync import main as entry

    monkeypatch.setenv("TELEGRAM_ENABLED", "true")
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", TOKEN)
    monkeypatch.setenv("TELEGRAM_CHAT_ID", CHAT)
    conf = get_settings()
    monkeypatch.setattr(conf, "stocks_csv_path", tmp_path / "missing.csv")
    monkeypatch.setattr(conf, "db_path", tmp_path / "once.db")
    monkeypatch.setattr(conf, "telegram_enabled", True)
    monkeypatch.setattr(conf, "telegram_bot_token", TOKEN)
    monkeypatch.setattr(conf, "telegram_chat_id", CHAT)
    route = respx_mock.post(url__regex=rf"{API}/bot.+/sendMessage").respond(
        429, json={"ok": False, "parameters": {"retry_after": 600}}
    )
    assert entry.main(["--once"]) == 1
    assert route.call_count == 1
    assert "failed" in capsys.readouterr().out
    db = SQLiteStorage(tmp_path / "once.db")
    assert _only_alert_state(db)["delivery"] == "need_problem"
    db.close()

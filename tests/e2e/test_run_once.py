import json

import httpx
import pytest

from wb_stock_sync import main as entry
from wb_stock_sync.config import get_settings
from wb_stock_sync.storage.sqlite import SQLiteStorage


def test_run_once_uses_mocks_once_and_never_opens_web_server(
    respx_mock, tmp_path, monkeypatch, capsys
):
    conf = get_settings()
    conf.stocks_csv_path.write_text("баркод;остаток\n2015441575701;42\n", encoding="utf-8")
    conf.db_path = tmp_path / "once.db"
    monkeypatch.setattr(entry.uvicorn, "run", lambda *a, **kw: pytest.fail("Started web server"))
    stocks = f"{conf.wb_marketplace_url}/api/v3/stocks/564411"
    respx_mock.post(f"{conf.wb_content_url}/content/v2/get/cards/list").respond(
        200,
        json={
            "cards": [{"sizes": [{"chrtID": 11, "skus": ["2015441575701"]}]}],
            "cursor": {"total": 1},
        },
    )
    respx_mock.get(f"{conf.wb_marketplace_url}/api/v3/warehouses").respond(
        200,
        json=[{"id": 564411, "name": "Основной склад"}],
    )
    respx_mock.get(f"{conf.wb_marketplace_url}/api/v3/orders/new").respond(200, json={"orders": []})
    respx_mock.get(f"{conf.wb_marketplace_url}/api/v3/orders").respond(
        200, json={"orders": [], "next": 0}
    )
    respx_mock.get(f"{conf.wb_marketplace_url}/api/v3/supplies").respond(
        200, json={"supplies": [], "next": 0}
    )
    token = conf.wb_api_token
    update = respx_mock.put(stocks).respond(204, headers={"set-cookie": "cookie=mock-cookie"})
    verify = respx_mock.post(stocks).respond(
        200,
        json={
            "stocks": [{"chrtId": 11, "amount": 42}],
            "echo": token,
            "meta": {"api_key": "mock-api-key"},
        },
    )
    assert entry.main(["--once"]) == 0
    assert update.call_count == verify.call_count == 1
    assert json.loads(verify.calls.last.request.content) == {"chrtIds": [11]}
    assert "success" in capsys.readouterr().out
    db = SQLiteStorage(conf.db_path)
    assert db.get_last_sync()["rows_verified"] == 1
    assert db.get_last_sync()["id"] == 1
    db.close()
    logs = conf.log_path.read_text(encoding="utf-8")
    assert token not in logs and "mock-cookie" not in logs and "mock-api-key" not in logs
    records = [json.loads(line) for line in logs.splitlines()]
    put_result = next(r for r in records if r.get("method") == "PUT" and r.get("status") == 204)
    assert put_result["attempt"] == 1 and put_result["duration_ms"] >= 0
    assert put_result["cycle_id"] == 1
    put_request = next(r for r in records if r.get("method") == "PUT" and "status" not in r)
    assert put_request["headers"]["authorization"] == "***"
    assert put_request["body"] == {"stocks": [{"chrtId": 11, "amount": 42}]}


def test_once_on_missing_csv_makes_no_http_request(tmp_path, monkeypatch, capsys):
    conf = get_settings()
    monkeypatch.setattr(conf, "db_path", tmp_path / "once.db")
    assert entry.main(["--once"]) == 1
    assert "failed" in capsys.readouterr().out
    db = SQLiteStorage(conf.db_path)
    assert not db.get_last_sync()["missing_file_timer_active"]
    db.close()


def test_only_one_worker_for_database(tmp_path):
    from wb_stock_sync.runtime import worker_lock

    db = tmp_path / "shared.db"
    with worker_lock(db), pytest.raises(RuntimeError, match="уже"), worker_lock(db):
        pytest.fail("Overlapping worker acquired the lock")
    with worker_lock(db):
        pass


def test_missing_configuration_stops_before_server(monkeypatch, capsys):
    monkeypatch.setattr(get_settings(), "wb_api_token", "")
    monkeypatch.setattr(entry.uvicorn, "run", lambda *a, **kw: pytest.fail("Started web server"))
    assert entry.main([]) == 1
    assert "WB_API_TOKEN" in capsys.readouterr().err


@pytest.mark.asyncio
async def test_demo_ignores_environment_and_leaves_fixture_intact(tmp_path, monkeypatch):
    import demo
    from wb_stock_sync import demo_support

    sample = tmp_path / "demo_stocks.csv"
    original = "баркод;остаток\n2015441575701;100\n".encode()
    sample.write_bytes(original)
    monkeypatch.setenv("SYNC_INTERVAL_SECONDS", "invalid")
    monkeypatch.setenv("WB_API_TOKEN", "REAL_SECRET_MUST_NOT_APPEAR")
    statuses = []

    async def serve(server):
        assert server.config.lifespan == "off"
        assert server.config.port == 8082
        transport = httpx.ASGITransport(app=server.config.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            statuses.append((await client.get("/status-json")).json())

    monkeypatch.setattr(demo_support.uvicorn.Server, "serve", serve)
    await demo.run_demo(tmp_path, cycle_seconds=3600)
    assert statuses[0]["is_demo"] is True
    assert statuses[0]["rows_verified"] >= 1
    assert sample.read_bytes() == original
    assert not (tmp_path / "wb_sync.db").exists()
    assert (tmp_path / "demo.db").exists()

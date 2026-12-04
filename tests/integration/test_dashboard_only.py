"""Dashboard-only mode: read-only status panel without sync or outbound APIs."""

from datetime import UTC, datetime
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest

from wb_stock_sync.main import main
from wb_stock_sync.models.stock import SyncCycleResult
from wb_stock_sync.storage.sqlite import SQLiteStorage
from wb_stock_sync.web import routes


@pytest.fixture
def dashboard_db(tmp_path, monkeypatch):
    db_path = tmp_path / "wb_sync.db"
    log_path = tmp_path / "sync.log"
    monkeypatch.setenv("DB_PATH", str(db_path))
    monkeypatch.setenv("LOG_PATH", str(log_path))
    monkeypatch.setenv("STATUS_HOST", "127.0.0.1")
    monkeypatch.setenv("STATUS_PORT", "18080")
    monkeypatch.setenv("WB_API_TOKEN", "")
    monkeypatch.setenv("WB_WAREHOUSE_ID", "0")
    monkeypatch.setenv("TELEGRAM_ENABLED", "false")
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "")
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "")
    from wb_stock_sync import config as conf_mod

    conf_mod._settings = None
    storage = SQLiteStorage(db_path)
    started = datetime.now(UTC)
    stamp = started.isoformat()
    sync_id = storage.create_sync_record(stamp)
    result = SyncCycleResult(
        started_at=started,
        finished_at=started,
        status="partial",
        rows_read=8,
        rows_valid=2,
        rows_updated=2,
        rows_verified=1,
        rows_skipped=6,
        rows_failed=0,
        rows_duplicates=1,
        rows_targeted=3,
        rows_attempted=3,
        rows_verify_failed=0,
        verification_was_performed=True,
        missing_file_timer_active=False,
        mismatches=[],
        errors=[],
    )
    storage.finish_sync_record(
        sync_id=sync_id,
        finished_at=stamp,
        status="partial",
        rows_read=8,
        rows_valid=2,
        rows_updated=2,
        rows_verified=1,
        rows_skipped=6,
        rows_failed=0,
        missing_file_timer_active=False,
        missing_file_timer_remaining_sec=None,
        result=result,
    )
    storage.close()
    return db_path


def test_dashboard_only_help_mentions_flag(capsys):
    with pytest.raises(SystemExit) as exited:
        main(["--help"])
    assert exited.value.code == 0
    assert "--dashboard-only" in capsys.readouterr().out


@pytest.mark.asyncio
async def test_dashboard_only_serves_saved_status_without_tokens(dashboard_db, monkeypatch):
    monkeypatch.setattr(routes, "DASHBOARD_ONLY", True)
    routes.status_service = None

    from wb_stock_sync.runtime import open_dashboard
    from wb_stock_sync.services.status_service import StatusService

    async with open_dashboard() as backend:
        routes.status_service = StatusService(backend.storage, backend, is_view_only=True)
        transport = httpx.ASGITransport(app=routes.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            html = (await client.get("/")).text
            payload = (await client.get("/status-json")).json()

    routes.status_service = None
    monkeypatch.setattr(routes, "DASHBOARD_ONLY", False)

    assert payload["is_view_only"] is True
    assert payload["is_demo"] is False
    assert payload["rows_read"] == 8
    assert payload["service_status"] == "partial"
    assert "Режим просмотра" in html
    assert "Демонстрационный режим" not in html


@pytest.mark.asyncio
async def test_dashboard_only_empty_db_shows_waiting_state(tmp_path, monkeypatch):
    monkeypatch.setenv("DB_PATH", str(tmp_path / "empty.db"))
    monkeypatch.setenv("LOG_PATH", str(tmp_path / "empty.log"))
    monkeypatch.setenv("WB_API_TOKEN", "")
    monkeypatch.setenv("WB_WAREHOUSE_ID", "0")
    from wb_stock_sync import config as conf_mod

    conf_mod._settings = None
    monkeypatch.setattr(routes, "DASHBOARD_ONLY", True)

    from wb_stock_sync.runtime import open_dashboard
    from wb_stock_sync.services.status_service import StatusService

    async with open_dashboard() as backend:
        routes.status_service = StatusService(backend.storage, backend, is_view_only=True)
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=routes.app), base_url="http://test"
        ) as client:
            html = (await client.get("/")).text
            payload = (await client.get("/status-json")).json()

    routes.status_service = None
    monkeypatch.setattr(routes, "DASHBOARD_ONLY", False)

    assert payload["is_view_only"] is True
    assert payload["service_status"] == "pending"
    assert payload["service_status_text"] == "Ожидание"
    assert payload["last_cycle_started_at_iso"] is None
    assert payload["last_cycle_finished_at_iso"] is None
    assert "Ожидание" in html
    assert "Выполняется" not in html
    assert "Цикл не завершён" not in html


@pytest.mark.asyncio
async def test_dashboard_only_unfinished_cycle_shows_not_running(tmp_path, monkeypatch):
    """View mode must not claim an interrupted SQLite row is still executing."""
    db_path = tmp_path / "unfinished.db"
    monkeypatch.setenv("DB_PATH", str(db_path))
    monkeypatch.setenv("LOG_PATH", str(tmp_path / "unfinished.log"))
    monkeypatch.setenv("WB_API_TOKEN", "")
    monkeypatch.setenv("WB_WAREHOUSE_ID", "0")
    from wb_stock_sync import config as conf_mod

    conf_mod._settings = None
    storage = SQLiteStorage(db_path)
    started = datetime.now(UTC).isoformat()
    sync_id = storage.create_sync_record(started)
    before = dict(storage.get_last_sync())
    storage.close()
    assert before["status"] == "running"
    assert before["finished_at"] is None

    from wb_stock_sync.runtime import open_dashboard
    from wb_stock_sync.services.status_service import StatusService

    async with open_dashboard() as backend:
        status = StatusService(backend.storage, backend, is_view_only=True).get_status()
        routes.status_service = StatusService(backend.storage, backend, is_view_only=True)
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=routes.app), base_url="http://test"
        ) as client:
            html = (await client.get("/")).text
            payload = (await client.get("/status-json")).json()

    routes.status_service = None
    after = dict(SQLiteStorage(db_path).get_last_sync())

    assert after["id"] == sync_id
    assert after["status"] == "running"
    assert after["finished_at"] is None
    assert payload["service_status"] == "running"
    assert payload["service_status_text"] == "Цикл не завершён"
    assert payload["last_cycle_started_at_iso"] == started
    assert payload["last_cycle_finished_at_iso"] is None
    assert status.service_status_text == "Цикл не завершён"
    assert "Цикл не завершён" in html
    assert "Выполняется" not in html
    assert payload["service_status"] != "success"


@pytest.mark.asyncio
async def test_dashboard_only_lifespan_skips_sync_and_network(dashboard_db, monkeypatch):
    monkeypatch.setattr(routes, "DASHBOARD_ONLY", True)
    create_task = MagicMock()

    with (
        patch("wb_stock_sync.web.routes.asyncio.create_task", create_task),
        patch("wb_stock_sync.web.routes.run_sync_loop", new=AsyncMock()) as loop_mock,
        patch("wb_stock_sync.runtime.WBClient") as wb_cls,
        patch("wb_stock_sync.runtime.TelegramNotifier") as tg_cls,
        patch("wb_stock_sync.runtime.worker_lock") as lock_mock,
        patch.object(SQLiteStorage, "mark_interrupted_cycles") as mark_mock,
    ):
        async with routes.app.router.lifespan_context(routes.app):
            assert routes.status_service is not None
            status = routes.status_service.get_status()
            assert status.is_view_only is True
            assert status.rows_read == 8
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=routes.app), base_url="http://test"
            ) as client:
                assert (await client.get("/health")).status_code == 200
                assert (await client.get("/status-json")).json()["is_view_only"] is True

    monkeypatch.setattr(routes, "DASHBOARD_ONLY", False)
    create_task.assert_not_called()
    loop_mock.assert_not_called()
    wb_cls.assert_not_called()
    tg_cls.assert_not_called()
    lock_mock.assert_not_called()
    mark_mock.assert_not_called()


@pytest.mark.asyncio
async def test_dashboard_only_does_not_alter_sync_history(dashboard_db):
    storage = SQLiteStorage(dashboard_db)
    before = dict(storage.get_last_sync())
    storage.close()

    from wb_stock_sync.runtime import open_dashboard
    from wb_stock_sync.services.status_service import StatusService

    async with open_dashboard() as backend:
        StatusService(backend.storage, backend, is_view_only=True).get_status()

    after = dict(SQLiteStorage(dashboard_db).get_last_sync())
    assert after["id"] == before["id"]
    assert after["status"] == before["status"]
    assert after["finished_at"] == before["finished_at"]
    assert after["rows_read"] == before["rows_read"]


def test_main_dashboard_only_skips_token_validation_and_configures_flag(monkeypatch, tmp_path):
    monkeypatch.setenv("DB_PATH", str(tmp_path / "view.db"))
    monkeypatch.setenv("LOG_PATH", str(tmp_path / "view.log"))
    monkeypatch.setenv("WB_API_TOKEN", "")
    monkeypatch.setenv("WB_WAREHOUSE_ID", "0")
    from wb_stock_sync import config as conf_mod

    conf_mod._settings = None

    called = {}

    def fake_run(*_args, **_kwargs):
        called["dashboard"] = routes.DASHBOARD_ONLY

    monkeypatch.setattr("wb_stock_sync.main.uvicorn.run", fake_run)
    code = main(["--dashboard-only"])
    assert code == 0
    assert called["dashboard"] is True
    assert routes.DASHBOARD_ONLY is False


def test_main_rejects_once_with_dashboard_only(monkeypatch, tmp_path):
    monkeypatch.setenv("DB_PATH", str(tmp_path / "x.db"))
    monkeypatch.setenv("LOG_PATH", str(tmp_path / "x.log"))
    from wb_stock_sync import config as conf_mod

    conf_mod._settings = None
    assert main(["--once", "--dashboard-only"]) == 1

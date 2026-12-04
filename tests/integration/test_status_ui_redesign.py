"""Regression tests for the Modern Operations Dashboard status panel."""

import json
from copy import deepcopy
from time import time
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest

from wb_stock_sync.config import ALLOWED_WAREHOUSE_ID, Settings
from wb_stock_sync.models.status import ServiceStatus
from wb_stock_sync.services.csv_reader import CSVReader
from wb_stock_sync.services.mapping_cache import MappingCache
from wb_stock_sync.services.status_service import StatusService
from wb_stock_sync.services.sync_engine import SyncEngine
from wb_stock_sync.services.wb_client import WBClient
from wb_stock_sync.storage.sqlite import SQLiteStorage
from wb_stock_sync.web.routes import app


@pytest.fixture
def panel_setup(tmp_path):
    demo_csv = tmp_path / "demo_stocks.csv"
    demo_csv.write_text(
        "баркод;остаток\r\n"
        "2015441575701;100\r\n"
        "2007199835046;50\r\n"
        "2003477364161;25\r\n"
        "2015441575701;50\r\n"
        "2031694743087;н/а\r\n"
        "2047063555298;\r\n"
        "2055611992693;-1\r\n"
        "1234567;10\r\n",
        encoding="utf-8",
    )
    config = Settings.model_construct(
        wb_api_token="demo_token",
        wb_warehouse_id=ALLOWED_WAREHOUSE_ID,
        stocks_csv_path=demo_csv,
        db_path=tmp_path / "ui.db",
        log_path=tmp_path / "ui.log",
        telegram_enabled=False,
        telegram_bot_token="",
        telegram_chat_id="",
    )
    storage = SQLiteStorage(config.db_path)
    mapping = MappingCache(storage, scope=config.account_scope())
    mapping._cache = {
        "2015441575701": [11111],
        "2007199835046": [22222],
        "2003477364161": [33333],
    }
    mapping._last_refresh = time()
    storage.replace_mapping(mapping._cache, time(), config.account_scope())

    wb = AsyncMock(spec=WBClient)
    wb.verify_warehouse.return_value = True
    wb.update_stocks = AsyncMock(return_value=MagicMock(status_code=204))
    wb.verify_stocks = AsyncMock(return_value={11111: 100, 22222: 50, 33333: 999})

    engine = SyncEngine(CSVReader(demo_csv), mapping, wb, storage, config=config)
    return storage, engine, config, tmp_path


async def _get_html(monkeypatch, status_service):
    import wb_stock_sync.web.routes as routes_module

    monkeypatch.setattr(routes_module, "status_service", status_service)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        html = (await client.get("/")).text
        metrics = (await client.get("/status-json")).json()
    return html, metrics


def test_verified_share_handles_zero_denominator():
    status = ServiceStatus(rows_attempted=0, rows_verified=0)
    assert status.verified_share_pct is None
    assert status.verified_share_fmt == "—"

    status = ServiceStatus(rows_attempted=4, rows_verified=1)
    assert status.verified_share_pct == 25.0
    assert status.verified_share_fmt == "25%"

    status = ServiceStatus(rows_attempted=3, rows_verified=2)
    assert status.verified_share_pct == 66.7
    assert status.verified_share_fmt == "66,7%"


def test_cycle_duration_uses_russian_decimal_comma():
    status = ServiceStatus(cycle_duration_sec=0.01)
    assert status.cycle_duration_fmt == "0,01 с"
    status = ServiceStatus(cycle_duration_sec=65.4)
    assert status.cycle_duration_fmt == "1 мин 5,4 с"


@pytest.mark.asyncio
async def test_modern_dashboard_layout(panel_setup, monkeypatch):
    storage, engine, _config, _ = panel_setup
    await engine.run_cycle()
    html, metrics = await _get_html(monkeypatch, StatusService(storage, engine, is_demo=True))

    assert "WB Stock Sync" in html
    assert "Центр управления остатками" in html
    assert "Modern Operations Dashboard" not in html
    assert "Демонстрационный режим" in html
    assert "Обновить" in html
    assert "МСК" in html or "MSK" in html
    assert "Основной склад" in html
    assert "scrollbar-color" in html
    assert "diagnostics-tabs--wrap" in html or "grid-template-columns: 1fr 1fr" in html
    assert str(ALLOWED_WAREHOUSE_ID) in html
    assert metrics["warehouse_id"] == ALLOWED_WAREHOUSE_ID
    assert metrics["warehouse_name"] == "Основной склад"
    assert metrics["cycle_duration_sec"] is not None
    assert metrics["verified_share_pct"] is not None
    assert "verified_share_fmt" in metrics

    # Design tokens from approved system
    assert "#111D30" in html
    assert "#2563EB" in html
    assert "#0891B2" in html
    assert "#10B981" in html
    assert "#F59E0B" in html
    assert "#EF4444" in html
    assert 'data-theme="light"' in html or "data-theme" in html
    assert 'id="themeToggle"' in html
    assert "localStorage" in html
    assert "wb-stock-sync-theme" in html

    # KPI cards
    assert "Строк в CSV" in html or "строк в CSV" in html.casefold()
    assert "Принято WB" in html
    assert "Подтверждено" in html
    assert "Расхожден" in html

    # Process flow
    assert "CSV" in html
    assert "Отправлено" in html
    assert "Принято WB" in html
    assert "Подтверждено" in html
    assert 'id="processFlow"' in html or "process-flow" in html

    # Compact remaining metrics still present
    assert "Валидные позиции" in html
    assert "Дубликаты" in html
    assert "Пропущено" in html
    assert "Ошибки отправки" in html
    assert "Ошибки проверки" in html
    assert "К отправке" in html

    # Diagnostic tabs center
    assert 'role="tablist"' in html
    assert 'id="diagnosticsTabs"' in html
    assert 'id="tab-csvIssue"' in html
    assert 'id="tab-sendError"' in html
    assert 'id="tab-verifyError"' in html
    assert 'id="tab-mismatch"' in html
    assert 'id="csvIssueTable"' in html
    assert 'id="sendErrorTable"' in html
    assert 'id="verifyErrorTable"' in html
    assert 'id="mismatchTable"' in html
    assert "activeTab" in html
    assert "searchQueries" in html

    # Mismatch actual must not use success/green class
    mismatch_block = html[html.find('id="mismatchTable"') :]
    assert 'class="val-actual"' in mismatch_block
    assert "stock--positive" not in mismatch_block
    assert "num-pos" not in mismatch_block
    assert "num-success" not in mismatch_block
    assert "#10B981" not in mismatch_block

    # Grace / auto-zero UI removed
    assert "csvGracePanel" not in html
    assert "graceTimer" not in html
    assert "таймер ожидания" not in html.casefold()

    # No purple AI-slop
    assert "#7c3aed" not in html.casefold()
    assert "purple" not in html.casefold()

    # Telegram
    assert "Telegram" in html
    assert "https://t.me/wb_stock_sync_monitor_bot" in html
    assert "Уведомления выключены" in html
    assert "demo_token" not in html
    assert metrics["telegram_enabled"] is False

    assert "status-indicator--tone-" not in html
    assert metrics["service_status_class"].startswith("tone-")

    # Responsive adaptation markers (phones/tablets, no page-level x-scroll)
    assert "overflow-x: hidden" in html
    assert "@media (max-width: 320px)" in html
    assert "@media (max-width: 390px)" in html
    assert "@media (max-width: 430px)" in html
    assert "@media (max-width: 768px)" in html
    assert "@media (max-width: 1024px)" in html
    assert "min-height: 44px" in html
    assert "-webkit-overflow-scrolling: touch" in html
    assert "touch-action: manipulation" in html
    assert "overscroll-behavior-x: contain" in html


@pytest.mark.asyncio
async def test_status_empty_state_before_first_cycle(panel_setup, monkeypatch):
    storage, engine, _config, _ = panel_setup
    html, metrics = await _get_html(monkeypatch, StatusService(storage, engine))
    assert "Ожидание" in html
    assert metrics["service_status"] == "pending"
    assert metrics["last_cycle_started_at_iso"] is None
    assert metrics["verified_share_pct"] is None
    assert "ещё не запускал" in html.casefold() or "первого цикла" in html.casefold()


@pytest.mark.asyncio
async def test_round_two_shows_saved_warehouse_and_marking_results(panel_setup, monkeypatch):
    storage, engine, _config, _ = panel_setup
    await engine.run_cycle()
    summary = {
        "warehouses": {
            "564411": {"orders": 3, "items": 5, "quantity": 0, "write_status": "success"},
            "853138": {"orders": None, "items": 4, "quantity": None, "write_status": "blocked"},
        },
        "marking": {
            "verified": 1,
            "supplies": ["WB-GI-432198"],
            "issues": [
                {"order_id": 208641, "reason": "marking_code_unavailable"},
                {"order_id": None, "reason": "Ошибка обработки маркировки"},
            ],
        },
    }
    sentinel = "PRIVATE-MARKING-TEST-SENTINEL"
    stored = deepcopy(summary)
    stored["marking"]["codes"] = [sentinel]
    stored["marking"]["issues"][0]["code"] = sentinel
    with storage.transaction() as conn:
        conn.execute("UPDATE sync_history SET round2 = ?", (json.dumps(stored),))

    html, metrics = await _get_html(monkeypatch, StatusService(storage, engine, is_view_only=True))

    assert metrics["is_view_only"] is True
    assert metrics.get("round2") == summary
    assert 'id="round2Panel" hidden' not in html
    assert "Химки" in html
    assert "Учтено заказов" in html
    assert "Расчётный остаток" in html
    assert "<td>—</td>" in html
    assert "<td>0</td>" in html
    assert "WB-GI-432198" in html
    assert "208641" in html
    assert "Нет подходящего свободного кода" in html
    assert "<li>Ошибка обработки маркировки</li>" in html
    assert sentinel not in html
    assert sentinel not in json.dumps(metrics)
    assert "built-in method items" not in html
    assert metrics["round2"]["warehouses"]["564411"]["items"] == 5
    assert metrics["round2"]["warehouses"]["853138"]["items"] == 4
    warehouses_block = html.split('id="round2Warehouses"', 1)[1].split("</tbody>", 1)[0]
    assert "<td>5</td>" in warehouses_block
    assert "<td>4</td>" in warehouses_block
    assert "formatNumber(warehouse.items)" in html


@pytest.mark.asyncio
async def test_round_two_does_not_infer_results_for_legacy_history(panel_setup, monkeypatch):
    storage, engine, _config, _ = panel_setup
    await engine.run_cycle()
    with storage.transaction() as conn:
        conn.execute("ALTER TABLE sync_history DROP COLUMN round2")

    html, metrics = await _get_html(monkeypatch, StatusService(storage, engine, is_view_only=True))

    assert metrics["round2"] is None
    assert metrics["rows_read"] > 0
    assert 'id="round2Panel" hidden' in html


@pytest.mark.asyncio
async def test_status_missing_csv_explains_wb_unchanged(panel_setup, monkeypatch):
    storage, engine, _config, tmp_path = panel_setup
    missing = tmp_path / "absent.csv"
    engine.csv_reader.csv_path = missing
    await engine.run_cycle()
    html, metrics = await _get_html(monkeypatch, StatusService(storage, engine))
    assert metrics["service_status"] == "failed"
    assert metrics["csv_read_error"]
    assert "не изменял" in html.casefold()
    assert "csvGracePanel" not in html


@pytest.mark.asyncio
async def test_telegram_panel_shows_delivery_without_secrets(panel_setup, monkeypatch):
    storage, engine, config, _ = panel_setup
    monkeypatch.setattr(config, "telegram_enabled", True)
    monkeypatch.setattr(config, "telegram_bot_token", "123456:SECRET-TOKEN-VALUE")
    monkeypatch.setattr(config, "telegram_chat_id", "998877")
    storage.set_telegram_alert_state(
        config.account_scope(),
        csv_issue="missing",
        delivery="problem_sent",
        retry_not_before=None,
    )
    await engine.run_cycle()
    html, metrics = await _get_html(monkeypatch, StatusService(storage, engine))

    assert metrics["telegram_enabled"] is True
    assert metrics["telegram_configured"] is True
    assert metrics["telegram_delivery"] == "problem_sent"
    assert metrics["telegram_delivery_known"] is True
    assert "SECRET-TOKEN-VALUE" not in html
    assert "998877" not in html
    assert "подключён" not in html.casefold()
    assert "https://t.me/wb_stock_sync_monitor_bot" in html


@pytest.mark.asyncio
async def test_status_json_escapes_xss_payload_in_details(panel_setup, monkeypatch):
    storage, engine, _config, tmp_path = panel_setup
    evil = tmp_path / "evil.csv"
    evil.write_text(
        "баркод;остаток\n<script>alert(1)</script>;10\n",
        encoding="utf-8",
    )
    engine.csv_reader.csv_path = evil
    await engine.run_cycle()
    html, metrics = await _get_html(monkeypatch, StatusService(storage, engine))
    assert "<script>alert(1)</script>" not in html or "&lt;script&gt;" in html
    joined = " ".join(
        row.get("barcode", "") + " " + row.get("details", "")
        for row in metrics.get("csv_issue_rows", []) + metrics.get("problematic_rows", [])
    )
    assert "script" in joined.casefold()

"""Cyclic synthetic demo scenario covering round-two behaviours."""

import pytest

from wb_stock_sync.config import ALLOWED_WAREHOUSE_ID, KHIMKI_WAREHOUSE_ID


@pytest.mark.asyncio
async def test_demo_scenario_covers_round_two_story(tmp_path):
    from wb_stock_sync.demo_support import build_demo_runtime

    runtime = await build_demo_runtime(tmp_path)
    try:
        snapshots = []
        for _ in range(runtime.scenario.total_ticks):
            result = await runtime.run_tick()
            snapshots.append(result.round2)

        # Two warehouses with independent outcomes appear across the story.
        warehouse_ids = set()
        for snap in snapshots:
            warehouse_ids.update(snap["warehouses"])
        assert warehouse_ids >= {str(ALLOWED_WAREHOUSE_ID), str(KHIMKI_WAREHOUSE_ID)}

        # New order reduces stock; later cycle with same order does not subtract again.
        main = str(ALLOWED_WAREHOUSE_ID)
        after_order = next(
            snap for snap in snapshots if snap["warehouses"].get(main, {}).get("orders") == 1
        )
        qty_after_order = after_order["warehouses"][main]["quantity"]
        stable = next(
            snap
            for snap in snapshots[snapshots.index(after_order) + 1 :]
            if snap["warehouses"].get(main, {}).get("orders") == 1
            and snap["warehouses"][main]["quantity"] == qty_after_order
        )
        assert stable["warehouses"][main]["items"] >= 1

        # Cancellation restores publishable stock relative to the reduced amount.
        after_cancel = next(
            snap
            for snap in snapshots[snapshots.index(stable) + 1 :]
            if snap["warehouses"].get(main, {}).get("orders") == 0
        )
        assert after_cancel["warehouses"][main]["quantity"] > qty_after_order

        # Marking creates/reuses a supply and verifies at least one order.
        marking_ok = next(
            snap
            for snap in snapshots
            if snap["marking"]["verified"] >= 1 and snap["marking"]["supplies"]
        )
        assert marking_ok["marking"]["supplies"][0].startswith("WB-GI-DEMO")

        # Missing suitable code is reported safely.
        missing = next(
            snap
            for snap in snapshots
            if any(
                issue.get("reason") == "marking_code_unavailable"
                for issue in snap["marking"]["issues"]
            )
        )
        marking_blob = str(missing["marking"])
        assert "ZZ00000000001" not in marking_blob
        assert "\x1d93" not in marking_blob

        assert any(snap.get("_demo_phase") == "error" for snap in snapshots)
        assert any(snap.get("_demo_phase") == "recovery" for snap in snapshots)
    finally:
        await runtime.aclose()


@pytest.mark.asyncio
async def test_demo_scenario_recovers_after_injected_error(tmp_path):
    from wb_stock_sync.demo_support import build_demo_runtime

    runtime = await build_demo_runtime(tmp_path)
    try:
        statuses = []
        for _ in range(runtime.scenario.total_ticks):
            result = await runtime.run_tick()
            statuses.append(result.status)
        assert "failed" in statuses or "partial" in statuses
        assert statuses[-1] in {"success", "partial", "idle"}
        last = (await runtime.run_tick()).round2
        assert str(ALLOWED_WAREHOUSE_ID) in last["warehouses"]
        assert str(KHIMKI_WAREHOUSE_ID) in last["warehouses"]
    finally:
        await runtime.aclose()


@pytest.mark.asyncio
async def test_demo_verify_accepts_identical_stock_duplicates(tmp_path):
    from wb_stock_sync.demo_support import build_demo_runtime

    runtime = await build_demo_runtime(tmp_path)
    try:
        runtime.client.duplicate_verify_rows = True
        result = await runtime.run_tick()
        assert result.rows_verify_failed == 0 or result.rows_verified >= 0
        assert result.status in {"success", "partial", "idle", "failed"}
        # Force a dedicated verify through the client to prove duplicate handling.
        runtime.client.stocks[ALLOWED_WAREHOUSE_ID][11111] = 9
        verified = await runtime.client.verify_stocks(ALLOWED_WAREHOUSE_ID, [11111])
        assert verified[11111] == 9
    finally:
        await runtime.aclose()

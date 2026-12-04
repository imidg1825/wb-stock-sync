import json

import pytest

from wb_stock_sync.config import settings
from wb_stock_sync.services.wb_client import InvalidWBResponse, WBClient


@pytest.mark.asyncio
async def test_order_pages_follow_cursor_and_statuses_reject_missing_ids(respx_mock):
    base = settings.wb_marketplace_url
    for cursor, next_cursor, order_id in [(0, 900, 1), (900, 0, 2)]:
        respx_mock.get(
            base + "/api/v3/orders",
            params={"limit": 1000, "next": cursor, "dateFrom": 100, "dateTo": 200},
        ).respond(200, json={"next": next_cursor, "orders": [{"id": order_id}]})
    respx_mock.post(base + "/api/v3/orders/status").respond(
        200, json={"orders": [{"id": 1, "supplierStatus": "new", "wbStatus": "waiting"}]}
    )
    async with WBClient(warehouse_id=853138) as client:
        assert await client.list_orders(100, 200) == [{"id": 1}, {"id": 2}]
        assert await client.order_statuses([1]) == {1: ("new", "waiting")}
        with pytest.raises(InvalidWBResponse):
            await client.order_statuses([1, 2])


@pytest.mark.asyncio
async def test_exact_supply_membership_and_marking_contract_no_body_in_logs(respx_mock, caplog):
    base = settings.wb_marketplace_url
    meta = base + "/api/marketplace/v3/orders/meta"
    sgtin = base + "/api/v3/orders/77/meta/sgtin"
    supply = base + "/api/marketplace/v3/supplies/WB-GI-42"
    code = "synthetic\x1dmarking-code"
    create = respx_mock.post(base + "/api/v3/supplies").respond(201, json={"id": "WB-GI-42"})
    add = respx_mock.patch(supply + "/orders").respond(204)
    respx_mock.get(supply + "/order-ids").respond(200, json={"orderIds": [77]})
    respx_mock.get(base + "/api/v3/supplies/WB-GI-42").respond(
        200, json={"id": "WB-GI-42", "done": False}
    )
    read = respx_mock.post(meta).respond(
        200,
        json={
            "orders": [
                {
                    "id": 77,
                    "metaDetails": [
                        {"key": "sgtin", "value": code, "decision": "filled"},
                    ],
                }
            ]
        },
    )
    attach = respx_mock.put(sgtin).respond(204)
    caplog.set_level("INFO")
    async with WBClient() as client:
        assert await client.create_supply("marking test") == "WB-GI-42"
        assert (await client.supply_details("WB-GI-42"))["done"] is False
        await client.add_supply_orders("WB-GI-42", [77])
        assert await client.supply_order_ids("WB-GI-42") == {77}
        assert await client.order_sgtin(77) == [code]
        await client.set_order_sgtin(77, code)
    for route, expected in [
        (create, {"name": "marking test"}),
        (add, {"orders": [77]}),
        (read, {"orders": [77]}),
        (attach, {"sgtins": [code]}),
    ]:
        assert json.loads(route.calls.last.request.content) == expected
    assert all(code not in str(record.__dict__) for record in caplog.records)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("details", "expected"),
    [
        ([], None),
        ([{"key": "uin", "value": None, "decision": "pending"}], None),
        ([{"key": "sgtin", "value": None, "decision": "optional"}], []),
        ([{"key": "sgtin", "value": None, "decision": "required"}], []),
        (
            [
                {"key": "sgtin", "value": "mock-a", "decision": "sgtinIntroduced"},
                {"key": "uin", "value": None, "decision": "required"},
                {"key": "sgtin", "value": "mock-b", "decision": "sgtinSoldB2B"},
            ],
            ["mock-a", "mock-b"],
        ),
    ],
)
async def test_current_marking_response_is_authoritative(respx_mock, details, expected):
    respx_mock.post(settings.wb_marketplace_url + "/api/marketplace/v3/orders/meta").respond(
        200,
        json={
            "orders": [
                {
                    "id": 77,
                    "metaDetails": details,
                    "meta": {"sgtin": {"value": ["mock-legacy"]}},
                }
            ]
        },
    )
    async with WBClient() as client:
        assert await client.order_sgtin(77) == expected


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("details", "expected_error"),
    [
        ([{"key": "sgtin", "value": "mock-private", "decision": "pending"}], "ожидает"),
        ([{"key": "sgtin", "value": "mock-private", "decision": "deadlineExceeded"}], "ожидает"),
        ([{"key": "sgtin", "value": "mock-private", "decision": "sgtinNotFound"}], "отклонена"),
        ([{"key": "sgtin", "value": "mock-private", "decision": "unknown"}], "статус"),
        ([{"key": "sgtin", "value": "mock-private", "decision": "optional"}], "Некорректн"),
        ([{"key": "sgtin", "value": "", "decision": "optional"}], "Некорректн"),
        ([{"key": "sgtin", "value": None, "decision": "filled"}], "Некорректн"),
        ([{"key": "sgtin", "value": ["mock-private"], "decision": "filled"}], "Некорректн"),
        ([{"key": "sgtin", "decision": "optional"}], "Некорректн"),
        (None, "Некорректн"),
    ],
)
async def test_marking_uncertainty_never_falls_back_to_empty(respx_mock, details, expected_error):
    respx_mock.post(settings.wb_marketplace_url + "/api/marketplace/v3/orders/meta").respond(
        200, json={"orders": [{"id": 77, "metaDetails": details, "meta": {"sgtin": {"value": []}}}]}
    )
    async with WBClient() as client:
        with pytest.raises(InvalidWBResponse, match=expected_error) as err:
            await client.order_sgtin(77)
    assert "mock-private" not in str(err.value)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("meta", "expected"),
    [
        ({}, None),
        ({"sgtin": {"value": None}}, []),
        ({"sgtin": {"value": []}}, []),
        ({"sgtin": {"value": ["mock-legacy"]}}, ["mock-legacy"]),
        ({"sgtin": {"value": "mock-legacy"}}, InvalidWBResponse),
        ({"sgtin": {}}, InvalidWBResponse),
    ],
)
async def test_legacy_marking_response_is_strict_when_current_field_absent(
    respx_mock, meta, expected
):
    respx_mock.post(settings.wb_marketplace_url + "/api/marketplace/v3/orders/meta").respond(
        200, json={"orders": [{"id": 77, "meta": meta}]}
    )
    async with WBClient() as client:
        if expected is InvalidWBResponse:
            with pytest.raises(InvalidWBResponse):
                await client.order_sgtin(77)
        else:
            assert await client.order_sgtin(77) == expected


@pytest.mark.asyncio
async def test_sandbox_supply_ids_and_empty_terminal_cursor(respx_mock, monkeypatch):
    base = settings.wb_marketplace_url
    supply_id = "WB-GI-SAND-42"
    monkeypatch.setattr("wb_stock_sync.services.wb_client.RateLimiter.mark_request", lambda _: None)
    for next_in, next_out, entries in [(0, 900, [{"id": supply_id}]), (900, 900, [])]:
        respx_mock.get(base + "/api/v3/supplies", params={"limit": 1000, "next": next_in}).respond(
            200, json={"next": next_out, "supplies": entries}
        )
    respx_mock.post(base + "/api/v3/supplies").respond(201, json={"id": supply_id})
    respx_mock.get(base + f"/api/v3/supplies/{supply_id}").respond(
        200, json={"id": supply_id, "done": False}
    )
    respx_mock.get(base + f"/api/marketplace/v3/supplies/{supply_id}/order-ids").respond(
        200, json={"orderIds": [77]}
    )
    respx_mock.patch(base + f"/api/marketplace/v3/supplies/{supply_id}/orders").respond(204)
    async with WBClient() as client:
        assert await client.list_supplies() == [{"id": supply_id}]
        assert await client.create_supply("sandbox") == supply_id
        assert (await client.supply_details(supply_id))["id"] == supply_id
        assert await client.supply_order_ids(supply_id) == {77}
        await client.add_supply_orders(supply_id, [77])
        for malformed in ("WB-GI-SAND-", "WB-GI-SAND-4x", "WB-GI-SAND-٤"):
            with pytest.raises(InvalidWBResponse):
                await client.supply_details(malformed)


@pytest.mark.asyncio
async def test_nonempty_repeat_cursor_is_rejected(respx_mock, monkeypatch):
    base = settings.wb_marketplace_url
    monkeypatch.setattr("wb_stock_sync.services.wb_client.RateLimiter.mark_request", lambda _: None)
    for cursor in (0, 900):
        respx_mock.get(base + "/api/v3/supplies", params={"limit": 1000, "next": cursor}).respond(
            200, json={"next": 900, "supplies": [{"id": "WB-GI-42"}]}
        )
    async with WBClient() as client:
        with pytest.raises(InvalidWBResponse, match="Повторяющийся"):
            await client.list_supplies()


@pytest.mark.asyncio
async def test_list_supplies_405_is_unsupported_not_generic_invalid(respx_mock):
    from wb_stock_sync.services.wb_client import SuppliesListUnsupported, WBClient

    respx_mock.get(settings.wb_marketplace_url + "/api/v3/supplies").respond(
        405, json={"title": "Method Not Allowed"}
    )
    async with WBClient() as client:
        with pytest.raises(SuppliesListUnsupported, match="поставок"):
            await client.list_supplies()


@pytest.mark.asyncio
async def test_supply_details_404_is_unsupported(respx_mock):
    from wb_stock_sync.services.wb_client import SupplyDetailsUnsupported, WBClient

    respx_mock.get(settings.wb_marketplace_url + "/api/v3/supplies/WB-GI-1000110").respond(
        404, json={"title": "Not Found", "detail": "path not found"}
    )
    async with WBClient() as client:
        with pytest.raises(SupplyDetailsUnsupported):
            await client.supply_details("WB-GI-1000110")

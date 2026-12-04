import json
from datetime import UTC, datetime

import httpx
import pytest

from wb_stock_sync.config import get_settings
from wb_stock_sync.runtime import open_engine


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("meta_after_confirm", "readback_decision", "expected_issues"),
    [
        (False, "filled", [None, None]),
        (True, "sgtinIntroduced", [None, None]),
        (False, "pending", ["marking_write_unverified", "marking_metadata_unavailable"]),
        (False, "sgtinNotFound", ["marking_write_unverified", "marking_metadata_unavailable"]),
        (True, None, ["marking_sgtin_not_available", "marking_sgtin_not_available"]),
    ],
)
async def test_runtime_keeps_confirmed_orders_and_marks_only_the_selected_articles(
    respx_mock, tmp_path, monkeypatch, meta_after_confirm, readback_decision, expected_issues
):
    conf = get_settings()
    conf.db_path = tmp_path / "round2.db"
    conf.marking_codes_path = tmp_path / "offline-codes.txt"
    code = "010000000000011621ZZ00000000001\x1d93Fake"
    conf.marking_codes_path.write_bytes((code + "\n").encode())
    sku = "0000000000116"
    conf.stocks_csv_path.write_text(
        f"баркод;склад;остаток\n{sku};Основной;4\n{sku};Химки;3\n", encoding="utf-8"
    )
    base = conf.wb_marketplace_url
    status = {11: "new", 12: "new"}
    members = []
    meta = {}
    supplies = []
    writes = {564411: [], 853138: []}
    supply_id = "WB-GI-101"
    monkeypatch.setattr("wb_stock_sync.services.wb_client.RateLimiter.mark_request", lambda _: None)

    def orders(*, only_new=False):
        return [
            {
                "id": item,
                "chrtId": 501 if item == 11 else 502,
                "article": "TS-0298" if item == 11 else "ordinary",
                "warehouseId": 853138,
                "cargoType": 1,
                "crossBorderType": 0,
                "options": {"isB2B": False},
                "deliveryType": "fbs",
                "optionalMeta": ["sgtin"] if item == 11 else [],
                "supplyId": supply_id if item in members else None,
                "createdAt": datetime.now(UTC).isoformat(),
            }
            for item in status
            if not only_new or status[item] == "new"
        ]

    respx_mock.post(conf.wb_content_url + "/content/v2/get/cards/list").respond(
        200,
        json={
            "cards": [
                {"vendorCode": "TS-0298", "sizes": [{"chrtID": 501, "skus": [sku]}]},
                {"vendorCode": "ordinary", "sizes": [{"chrtID": 502, "skus": ["2010000000000"]}]},
            ],
            "cursor": {"total": 2},
        },
    )
    respx_mock.get(base + "/api/v3/warehouses").respond(200, json=[{"id": 564411}, {"id": 853138}])
    respx_mock.get(base + "/api/v3/orders/new").mock(
        side_effect=lambda _: httpx.Response(200, json={"orders": orders(only_new=True)})
    )
    respx_mock.get(base + "/api/v3/orders").mock(
        side_effect=lambda _: httpx.Response(200, json={"next": 0, "orders": orders()})
    )
    respx_mock.post(base + "/api/v3/orders/status").mock(
        side_effect=lambda request: httpx.Response(
            200,
            json={
                "orders": [
                    {"id": item, "supplierStatus": status[item], "wbStatus": "waiting"}
                    for item in json.loads(request.content)["orders"]
                ]
            },
        )
    )
    respx_mock.get(base + "/api/v3/supplies").mock(
        side_effect=lambda _: httpx.Response(200, json={"next": 0, "supplies": supplies})
    )

    def create(request):
        assert not supplies
        supplies.append(
            {
                "id": supply_id,
                "name": json.loads(request.content)["name"],
                "done": False,
                "cargoType": 1,
                "crossBorderType": 0,
                "isB2b": None,
            }
        )
        return httpx.Response(201, json={"id": supply_id})

    def place(request):
        assert json.loads(request.content) == {"orders": [11]}
        members.append(11)
        supplies[0]["isB2b"] = False
        status[11] = "confirm"
        return httpx.Response(204)

    create_route = respx_mock.post(base + "/api/v3/supplies").mock(side_effect=create)
    respx_mock.get(base + f"/api/v3/supplies/{supply_id}").mock(
        side_effect=lambda _: httpx.Response(200, json=supplies[0])
    )
    respx_mock.get(base + f"/api/marketplace/v3/supplies/{supply_id}/order-ids").mock(
        side_effect=lambda _: httpx.Response(200, json={"orderIds": members})
    )
    add_route = respx_mock.patch(base + f"/api/marketplace/v3/supplies/{supply_id}/orders").mock(
        side_effect=place
    )

    def read_meta(request):
        assert json.loads(request.content) == {"orders": [11]}
        details = [{"key": "uin", "value": None, "decision": "optional"}]
        if readback_decision is not None and (not meta_after_confirm or status[11] == "confirm"):
            details.append(
                {
                    "key": "sgtin",
                    "value": meta.get(11),
                    "decision": readback_decision if 11 in meta else "optional",
                }
            )
        return httpx.Response(200, json={"orders": [{"id": 11, "metaDetails": details}]})

    def attach(request):
        assert status[11] == "confirm"
        assert json.loads(request.content) == {"sgtins": [code]}
        meta[11] = code
        return httpx.Response(204)

    respx_mock.post(base + "/api/marketplace/v3/orders/meta").mock(side_effect=read_meta)
    attach_route = respx_mock.put(base + "/api/v3/orders/11/meta/sgtin").mock(side_effect=attach)

    def update(request):
        warehouse = int(request.url.path.split("/")[-1])
        writes[warehouse].append(json.loads(request.content)["stocks"])
        return httpx.Response(204)

    def verify(request):
        warehouse = int(request.url.path.split("/")[-1])
        return httpx.Response(200, json={"stocks": writes[warehouse][-1]})

    for warehouse in writes:
        respx_mock.put(base + f"/api/v3/stocks/{warehouse}").mock(side_effect=update)
        respx_mock.post(base + f"/api/v3/stocks/{warehouse}").mock(side_effect=verify)

    # Real SQLite reopen and client reconstruction; all HTTP is mocked.
    for cycle, issue in enumerate(expected_issues):
        async with open_engine() as engine:
            result = await engine.run_cycle()
            assert result.status == ("partial" if issue else "success")
            assert result.round2["warehouses"]["853138"]["orders"] == 1
            assert result.round2["marking"] == {
                "verified": int(issue is None),
                "supplies": [supply_id] if cycle == 0 or issue is None else [],
                "issues": [{"order_id": 11, "reason": issue}] if issue else [],
            }
    assert writes[564411] == [[{"chrtId": 501, "amount": 4}]] * 2
    assert writes[853138] == [[{"chrtId": 501, "amount": 2}]] * 2
    assert create_route.call_count == add_route.call_count == 1
    assert attach_route.call_count == int(readback_decision is not None)
    assert conf.log_path.read_text(encoding="utf-8").find("ZZ00000000001") == -1

import json

import httpx
import pytest

from wb_stock_sync.config import get_settings, settings
from wb_stock_sync.services.wb_client import RateLimitDeferred, WBClient


@pytest.mark.asyncio
async def test_get_warehouses(respx_mock):
    respx_mock.get(f"{settings.wb_marketplace_url}/api/v3/warehouses").mock(
        return_value=httpx.Response(200, json=[{"id": 564411, "name": "Test Warehouse"}])
    )

    async with WBClient() as client:
        from wb_stock_sync import config

        config.settings.wb_api_token = "test"
        result = await client.get_warehouses()

    assert len(result) == 1
    assert result[0]["id"] == 564411
    assert result[0]["name"] == "Test Warehouse"


@pytest.mark.asyncio
async def test_get_warehouses_401(respx_mock):
    route = respx_mock.get(f"{settings.wb_marketplace_url}/api/v3/warehouses").mock(
        return_value=httpx.Response(401, json={"error": "Unauthorized"})
    )

    async with WBClient() as client:
        from wb_stock_sync import config

        config.settings.wb_api_token = "test"
        with pytest.raises(httpx.HTTPStatusError) as exc_info:
            await client.get_warehouses()
        assert exc_info.value.response.status_code == 401
    assert route.call_count == 1


@pytest.mark.asyncio
async def test_update_stocks_204(respx_mock):
    route = respx_mock.put(f"{settings.wb_marketplace_url}/api/v3/stocks/564411").mock(
        return_value=httpx.Response(204)
    )

    async with WBClient() as client:
        from wb_stock_sync import config

        config.settings.wb_api_token = "test"
        config.settings.wb_warehouse_id = 564411
        resp = await client.update_stocks(564411, [{"chrtId": 1, "amount": 10}])

    assert resp.status_code == 204
    assert json.loads(route.calls.last.request.content) == {"stocks": [{"chrtId": 1, "amount": 10}]}
    assert route.calls.last.request.headers["Authorization"] == "test_token"


@pytest.mark.asyncio
async def test_update_stocks_400(respx_mock):
    respx_mock.put(f"{settings.wb_marketplace_url}/api/v3/stocks/564411").mock(
        return_value=httpx.Response(400, json={"error": "Bad Request"})
    )

    async with WBClient() as client:
        from wb_stock_sync import config

        config.settings.wb_api_token = "test"
        config.settings.wb_warehouse_id = 564411
        with pytest.raises(httpx.HTTPStatusError) as exc_info:
            await client.update_stocks(564411, [{"chrtId": 1, "amount": 10}])
        assert exc_info.value.response.status_code == 400


@pytest.mark.asyncio
async def test_verify_stocks(respx_mock):
    route = respx_mock.post(f"{settings.wb_marketplace_url}/api/v3/stocks/564411").mock(
        return_value=httpx.Response(
            200, json={"stocks": [{"chrtId": 1, "amount": 10}, {"chrtId": 2, "amount": 20}]}
        )
    )

    async with WBClient() as client:
        from wb_stock_sync import config

        config.settings.wb_api_token = "test"
        config.settings.wb_warehouse_id = 564411
        result = await client.verify_stocks(564411, [1, 2])

    assert result == {1: 10, 2: 20}
    assert json.loads(route.calls.last.request.content) == {"chrtIds": [1, 2]}


@pytest.mark.asyncio
async def test_fetch_all_cards_pagination(respx_mock):
    # First page
    route = respx_mock.post(f"{settings.wb_content_url}/content/v2/get/cards/list").mock(
        side_effect=[
            httpx.Response(
                200,
                json={
                    "cards": [
                        {
                            "updatedAt": "2024-01-01T00:00:00Z",
                            "nmID": i,
                            "sizes": [{"chrtID": 1000 + i, "skus": [str(2015441575700 + i)]}],
                        }
                        for i in range(1, 101)
                    ],
                    "cursor": {"total": 100, "updatedAt": "2024-01-01T00:00:00Z", "nmID": 100},
                },
            ),
            httpx.Response(
                200,
                json={
                    "cards": [
                        {
                            "updatedAt": "2024-01-01T00:00:00Z",
                            "nmID": 101,
                            "sizes": [{"chrtID": 222, "skus": ["2007199835046"]}],
                        }
                    ],
                    "cursor": {"total": 1, "updatedAt": "2024-01-01T00:00:00Z", "nmID": 101},
                },
            ),
        ]
    )

    async with WBClient() as client:
        from wb_stock_sync import config

        config.settings.wb_api_token = "test"
        cards_batches = []
        async for batch in client.fetch_all_cards():
            cards_batches.append(batch)

    assert len(cards_batches) == 2
    assert len(cards_batches[0]) == 100
    assert len(cards_batches[1]) == 1
    assert [json.loads(call.request.content) for call in route.calls] == [
        {
            "settings": {
                "cursor": {"limit": 100},
                "filter": {"withPhoto": -1},
                "sort": {"ascending": True},
            }
        },
        {
            "settings": {
                "cursor": {"limit": 100, "updatedAt": "2024-01-01T00:00:00Z", "nmID": 100},
                "filter": {"withPhoto": -1},
                "sort": {"ascending": True},
            }
        },
    ]


@pytest.mark.asyncio
async def test_repeated_cursor_rejected(respx_mock):
    route = respx_mock.post(f"{settings.wb_content_url}/content/v2/get/cards/list").respond(
        200,
        json={
            "cards": [
                {"sizes": [{"chrtID": i, "skus": [str(2015441575700 + i)]}]} for i in range(1, 101)
            ],
            "cursor": {"total": 100, "updatedAt": "2024-01-01T00:00:00Z", "nmID": 100},
        },
    )
    async with WBClient() as client:
        with pytest.raises(ValueError, match="курсор"):
            _ = [page async for page in client.fetch_all_cards()]
    assert route.call_count == 2


@pytest.mark.parametrize(
    "overrides",
    [
        {"wb_warehouse_id": 853139},
        {"wb_marketplace_url": "https://marketplace-api.example.com"},
        {"wb_content_url": "https://content-api-sandbox.wildberries.ru@content-api.wildberries.ru"},
    ],
)
@pytest.mark.asyncio
async def test_unsafe_configuration_rejected_before_http(monkeypatch, overrides):
    for key, value in overrides.items():
        monkeypatch.setattr(get_settings(), key, value)
    with pytest.raises(ValueError):
        async with WBClient():
            pytest.fail("Unsafe configuration opened a client")


@pytest.mark.asyncio
async def test_direct_warehouse_override_rejected():
    with pytest.raises(ValueError):
        async with WBClient(warehouse_id=853139):
            pytest.fail("Unsafe warehouse override opened a client")


@pytest.mark.asyncio
async def test_unexpected_success_status_does_not_confirm_put(respx_mock):
    respx_mock.put(f"{settings.wb_marketplace_url}/api/v3/stocks/564411").respond(200, json={})
    async with WBClient() as client:
        with pytest.raises(ValueError):
            await client.update_stocks(564411, [{"chrtId": 1, "amount": 10}])


@pytest.mark.asyncio
async def test_retry_after_seconds_not_milliseconds(respx_mock, monkeypatch):
    import wb_stock_sync.services.wb_client as module

    delays = []
    now = [0.0]

    async def delay(seconds):
        delays.append(seconds)
        now[0] += seconds

    monkeypatch.setattr(module, "monotonic", lambda: now[0], raising=False)
    monkeypatch.setattr(module, "sleep", delay, raising=False)
    route = respx_mock.get(f"{settings.wb_marketplace_url}/api/v3/warehouses").mock(
        side_effect=[
            httpx.Response(429, headers={"Retry-After": "3", "X-Ratelimit-Retry": "2"}),
            httpx.Response(200, json=[]),
        ]
    )
    async with WBClient() as client:
        assert await client.get_warehouses() == []
    assert route.call_count == 2
    assert delays == [3.0]


@pytest.mark.asyncio
async def test_redirect_never_forwards_auth_or_retries(respx_mock):
    endpoint = f"{settings.wb_marketplace_url}/api/v3/stocks/564411"
    route = respx_mock.put(endpoint).respond(
        307,
        headers={"Location": f"{settings.wb_marketplace_url}/api/v3/stocks/853138"},
    )
    async with WBClient() as client:
        with pytest.raises(httpx.HTTPStatusError):
            await client.update_stocks(564411, [{"chrtId": 1, "amount": 10}])
        with pytest.raises(ValueError):
            await client.update_stocks(853139, [{"chrtId": 1, "amount": 10}])
    assert route.call_count == 1


@pytest.mark.asyncio
async def test_long_429_cooldown_does_not_block_content_or_retry_early(respx_mock, monkeypatch):
    import wb_stock_sync.services.wb_client as module

    now = [0.0]
    monkeypatch.setattr(module, "monotonic", lambda: now[0])
    route = respx_mock.get(f"{settings.wb_marketplace_url}/api/v3/warehouses").mock(
        side_effect=[
            httpx.Response(429, headers={"X-Ratelimit-Retry": "120", "X-Ratelimit-Remaining": "0"}),
            httpx.Response(200, json=[]),
        ]
    )
    respx_mock.post(f"{settings.wb_content_url}/content/v2/get/cards/list").respond(
        200,
        json={"cards": [], "cursor": {"total": 0}},
    )
    async with WBClient() as client:
        with pytest.raises(httpx.HTTPStatusError):
            await client.get_warehouses()
        with pytest.raises(RateLimitDeferred):
            await client.get_warehouses()
        assert [page async for page in client.fetch_all_cards()] == [[]]
        assert route.call_count == 1
        now[0] = 120
        assert await client.get_warehouses() == []
    assert route.call_count == 2


@pytest.mark.asyncio
async def test_exhausted_transient_attempts_allow_next_call(respx_mock, monkeypatch):
    import wb_stock_sync.services.wb_client as module

    now = [0.0]
    delays = []

    async def delay(seconds):
        delays.append(seconds)
        now[0] += seconds

    monkeypatch.setattr(module, "monotonic", lambda: now[0])
    monkeypatch.setattr(module, "sleep", delay)
    route = respx_mock.get(f"{settings.wb_marketplace_url}/api/v3/warehouses").mock(
        side_effect=[
            httpx.ReadTimeout("mock timeout"),
            httpx.Response(503),
            httpx.Response(503),
            httpx.Response(200, json=[]),
        ]
    )
    async with WBClient() as client:
        with pytest.raises(httpx.HTTPStatusError):
            await client.get_warehouses()
        assert route.call_count == 3
        assert delays == [1, 2]
        now[0] += 60
        assert await client.get_warehouses() == []
    assert route.call_count == 4


@pytest.mark.asyncio
async def test_https_mock_origin_is_configurable(respx_mock, monkeypatch):
    monkeypatch.setattr(get_settings(), "wb_marketplace_url", "https://marketplace.test/")
    route = respx_mock.get("https://marketplace.test/api/v3/warehouses").respond(200, json=[])
    async with WBClient() as client:
        assert await client.get_warehouses() == []
    assert route.call_count == 1


@pytest.mark.asyncio
async def test_verify_stocks_dedupes_identical_chrt_duplicates(respx_mock):
    respx_mock.post(f"{settings.wb_marketplace_url}/api/v3/stocks/564411").respond(
        200,
        json={
            "stocks": [
                {"chrtId": 1, "amount": 10},
                {"chrtId": 2, "amount": 20},
                {"chrtId": 1, "amount": 10},
            ]
        },
    )
    async with WBClient() as client:
        assert await client.verify_stocks(564411, [1, 2]) == {1: 10, 2: 20}


@pytest.mark.asyncio
async def test_verify_stocks_rejects_conflicting_duplicate_amounts(respx_mock):
    respx_mock.post(f"{settings.wb_marketplace_url}/api/v3/stocks/564411").respond(
        200,
        json={
            "stocks": [
                {"chrtId": 1, "amount": 10},
                {"chrtId": 1, "amount": 11},
            ]
        },
    )
    async with WBClient() as client:
        with pytest.raises(ValueError, match="(?i)конфликт|Некорректн|повторн"):
            await client.verify_stocks(564411, [1])


@pytest.mark.asyncio
async def test_verify_stocks_rejects_foreign_chrt_ids(respx_mock):
    respx_mock.post(f"{settings.wb_marketplace_url}/api/v3/stocks/564411").respond(
        200,
        json={"stocks": [{"chrtId": 1, "amount": 10}, {"chrtId": 99, "amount": 1}]},
    )
    async with WBClient() as client:
        with pytest.raises(ValueError, match="Некорректн|повторн"):
            await client.verify_stocks(564411, [1])

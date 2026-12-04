import httpx
import pytest

from wb_stock_sync.config import settings
from wb_stock_sync.services import mapping_cache
from wb_stock_sync.services.mapping_cache import MappingCache
from wb_stock_sync.services.wb_client import WBClient
from wb_stock_sync.storage.sqlite import SQLiteStorage


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "broken",
    [
        {"cards": [], "cursor": {"total": 0}},
        {"cards": [{"sizes": [{"chrtID": 3, "skus": [False]}]}], "cursor": {"total": 1}},
    ],
)
async def test_bad_catalog_preserves_cache_and_refresh_time(
    tmp_path, respx_mock, monkeypatch, broken
):
    source = f"{settings.wb_content_url}/content/v2/get/cards/list"
    initial = {
        "cards": [{"sizes": [{"chrtID": 11, "skus": ["2015441575701", "2007199835046"]}]}],
        "cursor": {"total": 1},
    }
    respx_mock.post(source).mock(
        side_effect=[
            httpx.Response(200, json=initial),
            httpx.Response(200, json=broken),
        ]
    )
    db_path = tmp_path / "cache.db"
    cache = MappingCache(SQLiteStorage(db_path))
    clock = [100_000.0]
    monkeypatch.setattr(mapping_cache.time, "time", lambda: clock[0])

    async with WBClient() as api:
        assert await cache.refresh_from_wb(api)
        clock[0] += 3601
        restarted = MappingCache(SQLiteStorage(db_path))
        assert restarted.is_stale(1)
        assert not await restarted.refresh_from_wb(api)
        assert MappingCache(SQLiteStorage(db_path)).is_stale(1)
    assert SQLiteStorage(db_path).get_all_mappings() == {
        "2015441575701": [11],
        "2007199835046": [11],
    }


@pytest.mark.asyncio
async def test_catalog_cache_does_not_cross_configuration_scope(tmp_path, respx_mock):
    respx_mock.post(f"{settings.wb_content_url}/content/v2/get/cards/list").respond(
        200,
        json={
            "cards": [{"sizes": [{"chrtID": 11, "skus": ["2015441575701"]}]}],
            "cursor": {"total": 1},
        },
    )
    storage = SQLiteStorage(tmp_path / "scoped.db")
    cache = MappingCache(storage, scope="account-A")
    async with WBClient() as api:
        assert await cache.refresh_from_wb(api)
    assert MappingCache(storage, scope="account-A").get_chrt_ids("2015441575701") == [11]
    assert MappingCache(storage, scope="account-B").get_all() == {}


@pytest.mark.asyncio
async def test_catalog_keeps_shared_and_normalized_gtin_claimants(tmp_path, respx_mock):
    """Ambiguous raw SKUs stay in every variant; GTIN owners use all catalog evidence."""
    respx_mock.post(f"{settings.wb_content_url}/content/v2/get/cards/list").respond(
        200,
        json={
            "cards": [
                {
                    "vendorCode": "TS-0298",
                    "sizes": [{"chrtID": 50, "skus": ["4600605026182", "00000000000116"]}],
                },
                {
                    "vendorCode": "TS-0499",
                    "sizes": [{"chrtID": 51, "skus": ["4600605026182", "0000000000116"]}],
                },
            ],
            "cursor": {"total": 2},
        },
    )
    cache = MappingCache(SQLiteStorage(tmp_path / "gtin.db"), scope="account")
    async with WBClient() as api:
        assert await cache.refresh_from_wb(api)
    catalog = cache.get_catalog()
    assert set(catalog[50][1]) >= {"4600605026182", "00000000000116"}
    assert set(catalog[51][1]) >= {"4600605026182", "0000000000116"}
    assert cache.get_chrt_ids("4600605026182") == [50, 51]

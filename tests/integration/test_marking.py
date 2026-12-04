from dataclasses import replace

import httpx
import pytest

from wb_stock_sync.services.marking import MarkingService
from wb_stock_sync.services.orders import Order
from wb_stock_sync.services.wb_client import (
    RateLimitDeferred,
    SuppliesListUnsupported,
    SupplyDetailsUnsupported,
    SupplyMembershipUnsupported,
)
from wb_stock_sync.storage.sqlite import SQLiteStorage

GTIN = "00000000000116"
OTHER_GTIN = "00000000000123"


def code(n=1, gtin=GTIN, check="Fake"):
    return f"01{gtin}21ZZ{n:011d}\x1d93{check}"


def order(n=1, **overrides):
    base = Order(n, 100, 50, "synthetic-article", None, 1, 0, "fbs", "new", "waiting", False)
    return replace(base, **overrides)


def catalog():
    return {50: ("synthetic-article", (GTIN[1:],))}


class FakeWB:
    def __init__(self):
        self.details = {}
        self.members = {}
        self.metadata = {}
        self.statuses = {}
        self.order_attrs = {}
        self.creates = []
        self.patches = []
        self.puts = []
        self.fail_create = None
        self.list_hidden = False
        self.patch_timeout = False
        self.patch_partial = False
        self.put_timeout = False
        self.put_visible = True
        self.before_put = None
        self.before_create = None
        self.before_status = None
        self.before_metadata = None
        self.metadata_reads = []

    async def list_supplies(self):
        return [] if self.list_hidden else list(self.details.values())

    async def create_supply(self, name):
        self.creates.append(name)
        if self.before_create:
            self.before_create(name)
        if self.fail_create == "before":
            raise TimeoutError("synthetic transport error")
        if isinstance(self.fail_create, httpx.HTTPError):
            raise self.fail_create
        sid = f"synthetic-{len(self.creates)}"
        self.details[sid] = {"id": sid, "name": name, "done": False, "isB2b": None}
        self.members[sid] = set()
        if self.fail_create == "after":
            raise TimeoutError("synthetic transport error")
        return sid

    async def supply_details(self, supply_id):
        return self.details[supply_id]

    async def supply_order_ids(self, supply_id):
        return set(self.members[supply_id])

    async def orders_claiming_supply(self, supply_id):
        return set(self.members.get(supply_id, ()))

    async def order_statuses(self, order_ids):
        if self.before_status:
            self.before_status()
        return {oid: self.statuses.get(oid, ("new", "waiting")) for oid in order_ids}

    async def add_supply_orders(self, supply_id, order_ids):
        self.patches.append((supply_id, order_ids))
        for oid in order_ids[:1] if self.patch_partial else order_ids:
            self.members[supply_id].add(oid)
            self.statuses[oid] = ("confirm", "waiting")
            cargo, cross, b2b = self.order_attrs.get(oid, (1, 0, False))
            self.details[supply_id].update(cargoType=cargo, crossBorderType=cross, isB2b=b2b)
        if self.patch_timeout:
            raise TimeoutError("synthetic transport error")

    async def order_sgtin(self, order_id):
        self.metadata_reads.append(order_id)
        if self.before_metadata:
            self.before_metadata(order_id)
        return self.metadata.get(order_id, [])

    async def set_order_sgtin(self, order_id, value):
        assert self.statuses[order_id] == ("confirm", "waiting")
        if self.before_put:
            self.before_put(order_id, value)
        self.puts.append((order_id, value))
        if self.put_visible:
            self.metadata[order_id] = [value]
        if self.put_timeout:
            raise TimeoutError(value)  # Deliberately sensitive-shaped; never propagated.


@pytest.fixture
def setup(tmp_path):
    storage = SQLiteStorage(tmp_path / "test.sqlite")
    client = FakeWB()
    path = tmp_path / "codes.txt"
    path.write_bytes(("\ufeff" + code() + "\r\n").encode())
    yield storage, client, path, MarkingService(storage, client, path, "test-account")
    storage.close()


async def test_reserves_before_put_and_verifies_same_order_on_restart(setup):
    storage, client, path, service = setup

    def check_journal(oid, value):
        with storage.transaction() as conn:
            rows = conn.execute("SELECT * FROM marking_assignments").fetchall()
        assert len(rows) == 1
        assert rows[0]["order_id"] == oid
        assert value not in rows[0]

    client.before_put = check_journal
    result = await service.process([order()], catalog())
    assert result == {"verified": 1, "supplies": ["synthetic-1"], "issues": []}
    assert client.puts == [(1, code())]
    client.before_put = None
    service = MarkingService(storage, client, path, "test-account")
    result = await service.process(
        [order(2), order(supply_id="synthetic-1", supplier_status="confirm")], catalog()
    )
    assert result["verified"] == 1
    assert [issue["order_id"] for issue in result["issues"]] == [2]
    assert len(client.patches) == len(client.puts) == 1


@pytest.mark.parametrize(
    ("records", "products", "candidates"),
    [
        ([code(gtin=OTHER_GTIN)], catalog(), [order()]),
        ([code()], {50: ("different-article", (GTIN,))}, [order()]),
        ([code()], {**catalog(), 51: ("another", (GTIN,))}, [order()]),
        ([code(check="Fake"), code(check="Test")], catalog(), [order()]),
        ([code().replace("\x1d", r"\u001d")], catalog(), [order()]),
        ([code(gtin="00000000000118")], catalog(), [order()]),
        ([code(check="F#ke")], catalog(), [order()]),
    ],
)
async def test_unmatched_ambiguous_or_malformed_products_never_mutate(
    setup, records, products, candidates
):
    _, client, path, service = setup
    path.write_text("\n".join(records), encoding="utf-8")
    result = await service.process(candidates, products)
    assert result["verified"] == 0
    assert result["issues"]
    assert not (client.creates or client.patches or client.puts)


async def test_excludes_other_fulfillment_and_third_party_supply(setup):
    _, client, _, service = setup
    result = await service.process(
        [
            order(delivery_type="dbs"),
            order(2, supply_id="third-party", supplier_status="confirm"),
            order(3, is_b2b=None),
            order(4, wb_status="declined_by_client"),
        ],
        catalog(),
    )
    assert result["verified"] == 0
    assert not (client.creates or client.patches or client.puts)


async def test_fresh_not_new_status_prevents_patch(setup):
    _, client, _, service = setup

    def check_status():
        # Changes after the initial preflight, just before the potentially moving PATCH.
        if client.creates:
            client.statuses[1] = ("confirm", "waiting")

    client.before_status = check_status
    assert (await service.process([order()], catalog()))["verified"] == 0
    assert not (client.patches or client.puts)


async def test_creation_timeout_recovers_by_journaled_name_without_recreating(setup):
    storage, client, path, service = setup

    def check_intent(name):
        with storage.transaction() as conn:
            row = conn.execute("SELECT name, supply_id FROM marking_supplies").fetchone()
        assert tuple(row) == (name, None)

    client.before_create = check_intent
    client.fail_create = "after"
    client.list_hidden = True
    first = await service.process([order()], catalog())
    assert first["verified"] == 0 and first["issues"]
    assert len(client.creates) == 1
    client.list_hidden = False
    service = MarkingService(storage, client, path, "test-account")
    second = await service.process([order()], catalog())
    assert second["verified"] == 1
    assert len(client.creates) == 1


async def test_creation_timeout_with_no_lookup_match_never_recreates(setup):
    _, client, _, service = setup
    client.fail_create = "before"
    for _ in range(2):
        result = await service.process([order()], catalog())
        assert result["verified"] == 0 and result["issues"]
    assert len(client.creates) == 1
    assert not (client.patches or client.puts)


@pytest.mark.parametrize("failure", [400, 401, 402, 403, 429, 409, 500, "deferred"])
async def test_supply_creation_is_retryable_only_after_definitive_rejection(setup, failure):
    storage, client, path, service = setup
    if failure == "deferred":
        client.fail_create = RateLimitDeferred("synthetic pre-send deferral")
    else:
        request = httpx.Request("POST", "https://example.test/api/v3/supplies")
        client.fail_create = httpx.HTTPStatusError(
            "synthetic rejection",
            request=request,
            response=httpx.Response(failure, request=request),
        )
    assert (await service.process([order()], catalog()))["verified"] == 0
    client.fail_create = None
    service = MarkingService(storage, client, path, "test-account")
    expected = failure not in (409, 500)
    assert (await service.process([order()], catalog()))["verified"] == int(expected)
    assert len(client.creates) == 1 + int(expected)
    assert all(name == client.creates[0] for name in client.creates)


async def test_supply_name_collision_without_creation_intent_is_not_adopted(setup):
    _, client, _, service = setup
    expected = service.journal.planned_supply((100, 1, 0, False), 1)
    client.details["external"] = {"id": "external", "name": expected.name, "done": False}
    result = await service.process([order()], catalog())
    assert result["issues"] and result["supplies"] == []
    assert not (client.creates or client.patches or client.puts)


async def test_restart_after_patch_accepts_confirmed_member_with_stale_snapshot(setup):
    storage, client, path, service = setup
    client.put_visible = False
    first = await service.process([order()], catalog())
    assert first["verified"] == 0
    assert first["supplies"] == ["synthetic-1"]
    client.put_visible = True
    service = MarkingService(storage, client, path, "test-account")
    assert (await service.process([order()], catalog()))["verified"] == 1
    assert client.patches == [("synthetic-1", [1])]
    assert client.puts == [(1, code()), (1, code())]


async def test_closed_supply_is_not_reused_for_new_orders(setup):
    _, client, path, service = setup
    path.write_text(f"{code()}\n{code(2)}\n", encoding="utf-8")
    assert (await service.process([order()], catalog()))["verified"] == 1
    client.details["synthetic-1"]["done"] = True
    result = await service.process([order(2)], catalog())
    assert result == {"verified": 1, "supplies": ["synthetic-2"], "issues": []}
    assert client.patches == [("synthetic-1", [1]), ("synthetic-2", [2])]


async def test_identical_input_lines_and_account_changes_cannot_release_an_assignment(setup):
    storage, client, path, service = setup
    path.write_text(f"{code()}\n{code()}\n", encoding="utf-8")
    assert (await service.process([order(1), order(2)], catalog()))["verified"] == 1
    service = MarkingService(storage, client, path, "different-scope")
    assert (await service.process([order(3)], catalog()))["verified"] == 0
    assert client.puts == [(1, code())]


async def test_known_existing_remote_code_is_not_taken_by_empty_lower_id_order(setup):
    _, client, path, service = setup
    path.write_text(code(9), encoding="utf-8")
    assert (await service.process([order(9)], catalog()))["verified"] == 1
    client.puts.clear()
    # A user added this order directly to a service-owned supply and attached its code.
    client.members["synthetic-1"].add(2)
    client.statuses[2] = ("confirm", "waiting")
    client.metadata[2] = [code()]
    path.write_text(code(), encoding="utf-8")
    result = await service.process(
        [order(1), order(2, supply_id="synthetic-1", supplier_status="confirm")], catalog()
    )
    assert result["verified"] == 1
    assert [issue["order_id"] for issue in result["issues"]] == [1]
    assert not client.puts


@pytest.mark.parametrize("supply_id", ["manual-supply", None, "synthetic-1"])
@pytest.mark.parametrize("error", [TimeoutError, ValueError])
async def test_unreadable_confirmed_peer_quarantines_only_related_units(setup, supply_id, error):
    _, client, path, service = setup
    path.write_text(code(9), encoding="utf-8")
    assert (await service.process([order(9)], catalog()))["verified"] == 1
    client.puts.clear()
    client.members["synthetic-1"].add(2)
    client.statuses[2] = ("confirm", "waiting")
    client.metadata[2] = [code()]
    path.write_text(f"{code()}\n{code(gtin=OTHER_GTIN)}\n", encoding="utf-8")
    products = {**catalog(), 51: ("another", (OTHER_GTIN,))}

    def unreadable(oid):
        if oid == 2:
            raise error("synthetic metadata failure")

    client.before_metadata = unreadable
    result = await service.process(
        [
            order(),
            order(2, supply_id=supply_id, supplier_status="confirm"),
            order(3, chrt_id=51, article="another"),
        ],
        products,
    )
    assert result["verified"] == 1 and 2 in client.metadata_reads
    assert client.puts == [(3, code(gtin=OTHER_GTIN))]
    assert client.patches[-1][1] == [3]
    client.before_metadata = None
    client.metadata[2] = []
    assert (
        await service.process(
            [order(), order(2, supply_id="manual", supplier_status="confirm")], catalog()
        )
    )["verified"] == 1


@pytest.mark.parametrize("representation", ["other-check", "full", "identification"])
async def test_external_observation_blocks_same_gtin_serial_after_restart(setup, representation):
    storage, client, path, service = setup
    prefix = code().split("\x1d")[0]
    remote = {
        "other-check": code(check="Test"),
        "full": f"{prefix}\x1d91Key1\x1d92{'X' * 43}=",
        "identification": prefix,
    }[representation]
    client.metadata[2] = [remote]
    client.statuses[2] = ("confirm", "waiting")
    peer = order(2, supply_id="manual-supply", supplier_status="confirm")
    assert (await service.process([order(), peer], catalog()))["verified"] == 0
    service = MarkingService(storage, client, path, "test-account")
    assert (await service.process([order()], catalog()))["verified"] == 0
    assert client.metadata_reads.count(2) == 1
    assert not (client.creates or client.patches or client.puts)


async def test_newly_confirmed_peer_timeout_blocks_related_put_before_any_write(setup):
    _, client, path, service = setup
    path.write_text(f"{code()}\n{code(2)}\n", encoding="utf-8")

    def unreadable(oid):
        if client.patches and oid == 2:
            raise TimeoutError("synthetic metadata timeout")

    client.before_metadata = unreadable
    result = await service.process(
        [order(marking_declared=True), order(2, marking_declared=True)], catalog()
    )
    assert result["verified"] == 0
    assert client.patches == [("synthetic-1", [1, 2])]
    assert not client.puts


async def test_matching_unit_with_different_check_is_not_successful_write_readback(setup):
    _, client, _, service = setup
    client.put_visible = False

    def fill_after_write(oid):
        if client.puts:
            client.metadata[oid] = [code(check="Test")]

    client.before_metadata = fill_after_write
    result = await service.process([order()], catalog())
    assert client.puts == [(1, code())]
    assert result["verified"] == 0
    assert result["issues"] == [{"order_id": 1, "reason": "marking_write_unverified"}]


async def test_partial_patch_timeout_mutates_only_verified_supply_member(setup):
    _, client, path, service = setup
    path.write_text(f"{code()}\n{code(2)}\n", encoding="utf-8")
    client.patch_timeout = client.patch_partial = True
    result = await service.process([order(), order(2)], catalog())
    assert result["verified"] == 1
    assert [issue["order_id"] for issue in result["issues"]] == [2]
    assert client.patches == [("synthetic-1", [1, 2])]
    assert client.puts == [(1, code())]


@pytest.mark.parametrize("existing", [None, ["unknown synthetic value"], [code(2), code(3)]])
async def test_unavailable_or_unknown_remote_metadata_is_never_overwritten(setup, existing):
    _, client, _, service = setup
    client.metadata[1] = existing
    result = await service.process([order()], catalog())
    assert result["verified"] == 0 and result["issues"]
    assert not (client.creates or client.patches or client.puts)


async def test_missing_codes_file_skips_all_writes(setup):
    _, client, path, service = setup
    path.unlink()
    result = await service.process([order()], catalog())
    assert result["issues"] == [{"order_id": 1, "reason": "marking_file_unavailable"}]
    assert not (client.creates or client.patches or client.puts)


async def test_metadata_filled_after_preflight_is_not_overwritten(setup):
    _, client, _, service = setup

    def set_external_value(oid):
        if client.patches:
            client.metadata[oid] = ["unknown synthetic value"]

    client.before_metadata = set_external_value
    result = await service.process([order()], catalog())
    assert result["verified"] == 0
    assert result["supplies"] == ["synthetic-1"]
    assert result["issues"] == [{"order_id": 1, "reason": "marking_metadata_conflict"}]
    assert not client.puts


@pytest.mark.parametrize("visible", [True, False])
async def test_put_timeout_only_counts_exact_readback_and_hides_errors(setup, visible, caplog):
    _, client, _, service = setup
    client.put_timeout = True
    client.put_visible = visible
    result = await service.process([order()], catalog())
    assert result["verified"] == int(visible)
    assert code() not in str(result) + caplog.text
    assert client.puts == [(1, code())]


async def test_groups_by_warehouse_cargo_cross_border_and_b2b(setup):
    _, client, path, service = setup
    path.write_text("\n".join(code(i) for i in range(1, 7)), encoding="utf-8")
    client.order_attrs = {3: (2, 0, False), 4: (1, 1, False), 5: (1, 0, True)}
    result = await service.process(
        [
            order(),
            order(2, warehouse_id=101),
            order(3, cargo_type=2),
            order(4, cross_border_type=1),
            order(5, is_b2b=True),
            order(6),
        ],
        catalog(),
    )
    assert result["verified"] == 6
    assert len(result["supplies"]) == len(client.creates) == 5
    assert sorted(ids for _, ids in client.patches) == [[1, 6], [2], [3], [4], [5]]


async def test_batches_patch_orders_at_documented_limit(setup):
    _, client, path, service = setup
    path.write_text("\n".join(code(i) for i in range(1, 102)), encoding="utf-8")
    result = await service.process([order(i) for i in range(1, 102)], catalog())
    assert result == {"verified": 101, "supplies": ["synthetic-1"], "issues": []}
    assert [len(ids) for _, ids in client.patches] == [100, 1]


async def test_unsupported_supplies_list_allows_create_without_duplicate_recovery(tmp_path):
    async def no_list():
        raise SuppliesListUnsupported("no list")

    codes = tmp_path / "codes.txt"
    codes.write_bytes(("\ufeff" + code() + "\r\n").encode())

    client = FakeWB()
    client.list_supplies = no_list
    service = MarkingService(SQLiteStorage(tmp_path / "ok.sqlite"), client, codes, "listless")
    ok = await service.process([order()], catalog())
    assert ok["verified"] == 1
    assert len(client.creates) == 1

    pending_client = FakeWB()
    pending_client.list_supplies = no_list
    pending_client.fail_create = "before"
    pending = MarkingService(
        SQLiteStorage(tmp_path / "pending.sqlite"), pending_client, codes, "pending"
    )
    first = await pending.process([order()], catalog())
    assert first["verified"] == 0
    assert len(pending_client.creates) == 1
    pending_client.creates.clear()
    second = await pending.process([order()], catalog())
    assert second["verified"] == 0
    assert pending_client.creates == []


async def test_matched_article_without_code_gtin_is_code_unavailable_not_unmatched(setup):
    _storage, client, path, service = setup
    # Catalog article matches, but SKU GTIN is absent from the codes file.
    products = {50: ("TS-0298", ("2062894157589",))}
    path.write_bytes(("\ufeff" + code() + "\r\n").encode())
    result = await service.process([order(article="TS-0298")], products)
    assert result["verified"] == 0
    assert result["issues"] == [{"order_id": 1, "reason": "marking_code_unavailable"}]
    assert not (client.creates or client.patches or client.puts)


async def test_training_supply_details_404_reuses_journal_supply_via_orders(setup):
    storage, client, path, service = setup

    class TrainingWB(FakeWB):
        def __init__(self):
            super().__init__()
            self.order_rows = {}

        async def supply_details(self, supply_id):
            raise SupplyDetailsUnsupported("path not found")

        async def supply_order_ids(self, supply_id):
            raise SupplyMembershipUnsupported("path not found")

        async def orders_claiming_supply(self, supply_id):
            return {oid for oid, row in self.order_rows.items() if row.get("supplyId") == supply_id}

        async def add_supply_orders(self, supply_id, order_ids):
            await super().add_supply_orders(supply_id, order_ids)
            for oid in order_ids:
                self.order_rows[oid] = {"id": oid, "supplyId": supply_id}
                self.statuses[oid] = ("confirm", "waiting")

    client = TrainingWB()
    service = MarkingService(storage, client, path, "train-account")
    # Seed the journal with the already-created training supply.
    group = (100, 1, 0, False)
    planned = service.journal.planned_supply(group, 1)
    assert service.journal.claim_creation(planned)
    assert service.journal.record_supply_id(planned, "WB-GI-1000110")
    client.details["WB-GI-1000110"] = {
        "id": "WB-GI-1000110",
        "name": planned.name,
        "done": False,
        "isB2b": None,
    }
    client.members["WB-GI-1000110"] = set()
    result = await service.process([order()], catalog())
    assert result["verified"] == 1
    assert result["supplies"] == ["WB-GI-1000110"]
    assert client.creates == []
    assert client.patches == [("WB-GI-1000110", [1])]

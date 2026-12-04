"""Reconcile local, product-matched Data Matrix codes against FBS metadata."""

from __future__ import annotations

import asyncio
import re
from collections import defaultdict
from collections.abc import Set as AbstractSet
from dataclasses import dataclass, field, replace
from hashlib import sha256
from pathlib import Path
from typing import TYPE_CHECKING, TypedDict

import httpx

from wb_stock_sync.services.wb_client import (
    RateLimitDeferred,
    SuppliesListUnsupported,
    SupplyDetailsUnsupported,
    SupplyMembershipUnsupported,
)
from wb_stock_sync.storage.marking import Assignment, MarkingJournal, Supply, SupplyGroup

if TYPE_CHECKING:
    from wb_stock_sync.services.orders import Order
    from wb_stock_sync.services.wb_client import WBClient
    from wb_stock_sync.storage.sqlite import SQLiteStorage

Catalog = dict[int, tuple[str, tuple[str, ...]]]
_NEW = ("new", "waiting")
_CONFIRMED = ("confirm", "waiting")
_WB_ERRORS = (httpx.HTTPError, TimeoutError, ValueError)
_CREATE_REJECTED = frozenset({400, 401, 402, 403, 429})
# The short GS1 format found in the codes file: AI 01, 21, group separator, AI 93.
_GS1_SET_82 = r"""[0-9A-Za-z!"%&'()*+,\-./:;<=>?_]"""
_UNIT = rf"(01([0-9]{{14}})21{_GS1_SET_82}{{13}})"
_SHORT_CHECK = rf"\x1d93{_GS1_SET_82}{{4}}"
_FULL_CHECK = rf"\x1d91{_GS1_SET_82}{{4}}\x1d92{_GS1_SET_82}{{44}}"
_SHORT_CODE = re.compile(_UNIT + _SHORT_CHECK)
_REMOTE_CODE = re.compile(rf"{_UNIT}(?:{_SHORT_CHECK}|{_FULL_CHECK})?")


class MarkingIssue(TypedDict):
    order_id: int
    reason: str


class MarkingResult(TypedDict):
    verified: int
    supplies: list[str]
    issues: list[MarkingIssue]


@dataclass(frozen=True)
class _Code:
    gtin: str
    unit_fp: str
    code_fp: str
    raw: str = field(repr=False)

    def for_product(self, chrt_id: int) -> Assignment:
        return Assignment(chrt_id, self.unit_fp, self.code_fp)


@dataclass(frozen=True)
class _Candidate:
    order: Order
    group: SupplyGroup
    codes: tuple[_Code, ...]
    supply: Supply | None


class _PeerUnits:
    def __init__(self, candidates: list[_Candidate]):
        self.by_gtin: dict[str, set[str]] = defaultdict(set)
        self.by_product: dict[int, set[str]] = defaultdict(set)
        self.by_article: dict[str, set[str]] = defaultdict(set)
        for candidate in candidates:
            order = candidate.order
            for code in candidate.codes:
                self.by_gtin[code.gtin].add(code.unit_fp)
                self.by_product[order.chrt_id].add(code.unit_fp)
                self.by_article[order.article].add(code.unit_fp)

    def for_order(self, order: Order, catalog: Catalog) -> set[str]:
        units = set(self.by_product.get(order.chrt_id, ()))
        card = catalog.get(order.chrt_id)
        if card is None:
            units.update(self.by_article.get(order.article, ()))
        else:
            for sku in card[1]:
                gtin = _gtin(sku)
                if gtin is not None:
                    units.update(self.by_gtin.get(gtin, ()))
        return units


def _fingerprint(value: str) -> str:
    return sha256(value.encode("ascii")).hexdigest()


def _gtin(value: str) -> str | None:
    if len(value) not in (8, 12, 13, 14) or re.fullmatch(r"[0-9]+", value) is None:
        return None
    payload, check = value[:-1], int(value[-1])
    total = sum(int(digit) * (3 if i % 2 == 0 else 1) for i, digit in enumerate(payload[::-1]))
    return value.zfill(14) if any(c != "0" for c in value) and (-total) % 10 == check else None


def _read_codes(path: Path) -> dict[str, tuple[_Code, ...]]:
    # str.splitlines() is deliberately avoided: preserve every literal separator.
    units: dict[str, _Code] = {}
    ambiguous: set[str] = set()
    for line in path.read_bytes().decode("utf-8-sig").split("\n"):
        raw = line.removesuffix("\r")
        match = _SHORT_CODE.fullmatch(raw)
        if match is None or _gtin(match[2]) is None:
            continue
        code = _Code(match[2], _fingerprint(match[1]), _fingerprint(raw), raw)
        previous = units.get(code.unit_fp)
        if previous is not None and previous.code_fp != code.code_fp:
            ambiguous.add(code.unit_fp)
        units.setdefault(code.unit_fp, code)
    codes: dict[str, list[_Code]] = defaultdict(list)
    for unit_fp, code in units.items():
        if unit_fp not in ambiguous:
            codes[code.gtin].append(code)
    return {gtin: tuple(values) for gtin, values in codes.items()}


def _supply_group(order: Order) -> SupplyGroup | None:
    cargo, cross, b2b = order.cargo_type, order.cross_border_type, order.is_b2b
    if cargo is None or cross is None or b2b is None or cargo < 0 or cross < 0:
        return None
    return (order.warehouse_id, cargo, cross, b2b)


class MarkingService:
    def __init__(
        self, storage: SQLiteStorage, client: WBClient, marking_codes_path: Path, scope: str
    ):
        self.client = client
        self.path = Path(marking_codes_path)
        self.journal = MarkingJournal(storage, scope)
        self._lock = asyncio.Lock()

    async def process(self, orders: list[Order], catalog: Catalog) -> MarkingResult:
        async with self._lock:
            return await self._process(orders, catalog)

    async def _process(self, orders: list[Order], catalog: Catalog) -> MarkingResult:
        issues: dict[int, str] = {}
        supplies: set[str] = set()
        verified = 0
        potential = self._candidates(orders, catalog, issues)
        peer_units = _PeerUnits(potential)
        confirmed = {
            order.order_id
            for order in orders
            if order.delivery_type == "fbs" and order.supplier_status == "confirm"
        }
        candidates = await self._refresh_statuses(potential, issues, confirmed)
        plans: dict[SupplyGroup, list[tuple[_Candidate, _Code]]] = defaultdict(list)
        eligible = {x.order.order_id: x for x in candidates}
        peers = {
            order.order_id: peer_units.for_order(order, catalog)
            for order in orders
            if order.delivery_type == "fbs" and order.order_id in confirmed
        }
        eligible_empty: list[_Candidate] = []
        quarantined: set[str] = set()
        filled: list[tuple[_Candidate, _Code]] = []
        for order_id in sorted(eligible.keys() | {oid for oid, units in peers.items() if units}):
            candidate = eligible.get(order_id)
            units = peers.get(order_id, set())
            try:
                remote = await self._read_metadata(order_id, units, quarantined)
            except _WB_ERRORS:
                issues[order_id] = "marking_metadata_unavailable"
                continue
            if candidate is None:
                continue  # Non-owned/supply-unknown orders are observation only.
            if remote is None and candidate.supply is None and candidate.order.marking_declared:
                # The new-order contract declares SGTIN even if WB only exposes its value
                # after confirmation. The actual metadata key is still required before PUT.
                eligible_empty.append(candidate)
            elif remote is None:
                issues[order_id] = "marking_sgtin_not_available"
            elif remote == []:
                eligible_empty.append(candidate)
            else:
                selected = next((code for code in candidate.codes if remote == [code.raw]), None)
                if candidate.supply is None or selected is None:
                    issues[order_id] = "marking_metadata_conflict"
                else:
                    filled.append((candidate, selected))
        for candidate, selected in filled:
            order_id = candidate.order.order_id
            if selected.unit_fp in quarantined:
                issues[order_id] = "marking_peer_metadata_unavailable"
            elif not self.journal.reserve(order_id, selected.for_product(candidate.order.chrt_id)):
                issues[order_id] = "marking_metadata_conflict"
            else:
                plans[candidate.group].append((candidate, selected))
        for candidate in eligible_empty:
            selected = self._reserve(candidate, quarantined)
            if selected is None:
                issues[candidate.order.order_id] = (
                    "marking_peer_metadata_unavailable"
                    if any(code.unit_fp in quarantined for code in candidate.codes)
                    else "marking_code_unavailable"
                )
            else:
                plans[candidate.group].append((candidate, selected))

        located: list[tuple[Supply, _Candidate, _Code]] = []
        for group, plan in plans.items():
            to_place = [(candidate, code) for candidate, code in plan if candidate.supply is None]
            located.extend(
                (candidate.supply, candidate, code)
                for candidate, code in plan
                if candidate.supply is not None
            )
            if to_place:
                located.extend(await self._place(group, to_place, issues))

        # Some orders expose SGTIN only after PATCH. Read every confirmed member first,
        # so a later peer cannot hide an already-used code behind a failed metadata read.
        ready: list[tuple[Supply, int, _Code, set[str]]] = []
        for supply, candidate, code in located:
            oid = candidate.order.order_id
            assert supply.supply_id is not None
            reason, is_member = await self._check_member(supply, oid)
            if is_member:
                supplies.add(supply.supply_id)
            units = peer_units.for_order(candidate.order, catalog)
            try:
                remote = await self._read_metadata(oid, units, quarantined)
            except _WB_ERRORS:
                issues[oid] = reason or "marking_verification_unavailable"
                continue
            if reason is not None:
                issues[oid] = reason
            elif remote is None:
                issues[oid] = "marking_sgtin_not_available"
            elif remote not in ([], [code.raw]):
                issues[oid] = "marking_metadata_conflict"
            else:
                ready.append((supply, oid, code, units))
        for supply, oid, code, units in ready:
            if code.unit_fp in quarantined:
                issues[oid] = "marking_peer_metadata_unavailable"
                continue
            reason = await self._mark_order(supply, oid, code, units, quarantined)
            if reason is None:
                verified += 1
            else:
                issues[oid] = reason
        return {
            "verified": verified,
            "supplies": sorted(supplies),
            "issues": [
                {"order_id": oid, "reason": reason} for oid, reason in sorted(issues.items())
            ],
        }

    def _candidates(
        self, orders: list[Order], catalog: Catalog, issues: dict[int, str]
    ) -> list[_Candidate]:
        unique_orders: dict[int, Order] = {}
        for order in orders:
            other = unique_orders.setdefault(order.order_id, order)
            if other != order:
                issues[order.order_id] = "marking_order_conflict"
        potential = []
        for oid, order in sorted(unique_orders.items()):
            status = (order.supplier_status, order.wb_status)
            if oid in issues or order.delivery_type != "fbs" or status not in (_NEW, _CONFIRMED):
                continue
            if status == _NEW and order.supply_id is not None:
                continue
            group = _supply_group(order)
            if group is None:
                issues[oid] = "marking_group_unknown"
                continue
            supply = None
            if status == _CONFIRMED:
                if order.supply_id is not None:
                    supply = self.journal.owned_supply(group, order.supply_id)
                elif self.journal.assignment(oid) is not None:
                    # The history window may not contain the now-confirmed older order.
                    supply = self.journal.latest_supply(group)
                if supply is None or supply.supply_id is None:
                    issues[oid] = "marking_supply_not_owned"
                    continue
            potential.append((order, group, supply))
        if not potential:
            return []

        try:
            codes_by_gtin = _read_codes(self.path)
        except (OSError, UnicodeError):
            issues.update({order.order_id: "marking_file_unavailable" for order, _, _ in potential})
            return []

        owners: dict[str, set[int]] = defaultdict(set)
        products: dict[int, set[str]] = defaultdict(set)
        for chrt_id, (_, skus) in catalog.items():
            for sku in skus:
                gtin = _gtin(sku)
                if gtin is not None and gtin in codes_by_gtin:
                    owners[gtin].add(chrt_id)
                    products[chrt_id].add(gtin)

        candidates = []
        for order, group, supply in potential:
            card = catalog.get(order.chrt_id)
            if card is None or not order.article or order.article != card[0]:
                issues[order.order_id] = "marking_product_unmatched"
                continue
            codes = tuple(
                code
                for gtin in sorted(products[order.chrt_id])
                if owners[gtin] == {order.chrt_id}
                for code in codes_by_gtin[gtin]
            )
            if codes:
                candidates.append(_Candidate(order, group, codes, supply))
            elif any(len(owners[gtin]) > 1 for gtin in products[order.chrt_id]):
                issues[order.order_id] = "marking_product_unmatched"
            else:
                # Article/variant matched, but no sole-owned GTIN is present in the codes file.
                issues[order.order_id] = "marking_code_unavailable"
        return candidates

    async def _refresh_statuses(
        self, candidates: list[_Candidate], issues: dict[int, str], confirmed: set[int]
    ) -> list[_Candidate]:
        fresh = []
        for offset in range(0, len(candidates), 1000):
            batch = candidates[offset : offset + 1000]
            ids = [candidate.order.order_id for candidate in batch]
            try:
                statuses = await self.client.order_statuses(ids)
            except _WB_ERRORS:
                issues.update({oid: "marking_order_status_unavailable" for oid in ids})
                continue
            for candidate in batch:
                oid = candidate.order.order_id
                status = statuses.get(oid)
                if status is not None and status[0] == "confirm":
                    confirmed.add(oid)
                expected = _CONFIRMED if candidate.supply is not None else _NEW
                if status == expected:
                    fresh.append(candidate)
                elif (
                    candidate.supply is None
                    and status == _CONFIRMED
                    and self.journal.assignment(oid) is not None
                ):
                    # The prior PATCH may have applied while our input still says "new".
                    supply = self.journal.latest_supply(candidate.group)
                    if supply is not None and supply.supply_id is not None:
                        try:
                            members = await self._open_members(supply)
                        except _WB_ERRORS:
                            members = None
                        if members is not None and oid in members:
                            fresh.append(replace(candidate, supply=supply))
                            continue
                    issues[oid] = "marking_supply_membership_unverified"
                else:
                    issues[oid] = "marking_order_status_changed"
        return fresh

    def _reserve(self, candidate: _Candidate, quarantined: AbstractSet[str]) -> _Code | None:
        oid, chrt_id = candidate.order.order_id, candidate.order.chrt_id
        assigned = self.journal.assignment(oid)
        for code in candidate.codes:
            if code.unit_fp in quarantined:
                continue
            assignment = code.for_product(chrt_id)
            if (assigned is None or assigned == assignment) and self.journal.reserve(
                oid, assignment
            ):
                return code
        return None

    async def _place(
        self,
        group: SupplyGroup,
        to_place: list[tuple[_Candidate, _Code]],
        issues: dict[int, str],
    ) -> list[tuple[Supply, _Candidate, _Code]]:
        try:
            supply = await self._get_or_create_supply(group)
            members = await self._open_members(supply) if supply is not None else None
        except _WB_ERRORS:
            members = None
        if members is None:
            issues.update({x.order.order_id: "marking_supply_unavailable" for x, _ in to_place})
            return []
        assert supply is not None and supply.supply_id is not None
        sid = supply.supply_id
        waiting = [x.order.order_id for x, _ in to_place if x.order.order_id not in members]
        for offset in range(0, len(waiting), 100):
            batch = waiting[offset : offset + 100]
            try:
                if offset and await self._open_members(supply) is None:
                    break
                statuses = await self.client.order_statuses(batch)
                add = [oid for oid in batch if statuses.get(oid) == _NEW]
                if add:
                    # The PATCH can *move* orders. Only fresh new/waiting orders qualify.
                    await self.client.add_supply_orders(sid, add)
            except _WB_ERRORS:
                # PATCH may have applied partially or entirely despite a timeout.
                continue
        if waiting:
            try:
                members = await self._open_members(supply)
            except _WB_ERRORS:
                members = None
        located = []
        for candidate, code in to_place:
            oid = candidate.order.order_id
            if members is not None and oid in members:
                located.append((supply, candidate, code))
            else:
                issues[oid] = "marking_supply_membership_unverified"
        return located

    async def _list_supplies(self) -> list[dict] | None:
        try:
            return await self.client.list_supplies()
        except SuppliesListUnsupported:
            return None

    async def _get_or_create_supply(self, group: SupplyGroup) -> Supply | None:
        previous = self.journal.latest_supply(group)
        if previous is not None:
            if previous.supply_id is None:
                return await self._recover_supply(previous)
            try:
                details = await self.client.supply_details(previous.supply_id)
            except SupplyDetailsUnsupported:
                # Training host: keep the journaled supply if membership can be confirmed.
                try:
                    if await self._open_members(previous) is None:
                        return None
                except _WB_ERRORS:
                    return None
                return previous
            if not self._same_supply(previous, details):
                return None
            if details.get("done") is False:
                return previous
            if details.get("done") is not True:
                return None
        generation = 1 if previous is None else previous.generation + 1
        supply = self.journal.planned_supply(group, generation)
        # A name alone doesn't establish ownership without a pre-existing creation intent.
        listed = await self._list_supplies()
        if listed is not None and any(row.get("name") == supply.name for row in listed):
            return None
        if not self.journal.claim_creation(supply):
            return None  # Another caller owns this one attempt.
        try:
            sid = await self.client.create_supply(supply.name)
        except RateLimitDeferred:
            self.journal.clear_rejected_creation(supply)
            return None
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code in _CREATE_REJECTED:
                self.journal.clear_rejected_creation(supply)
                return None
            return await self._recover_supply(supply)
        except _WB_ERRORS:
            return await self._recover_supply(supply)
        if not isinstance(sid, str) or not sid:
            return await self._recover_supply(supply)
        if not self.journal.record_supply_id(supply, sid):
            return None
        return replace(supply, supply_id=sid)

    async def _recover_supply(self, supply: Supply) -> Supply | None:
        listed = await self._list_supplies()
        if listed is None:
            # Without listing, keep the pending creation intent and avoid a second POST.
            return None
        matches = [row for row in listed if row.get("name") == supply.name]
        if len(matches) != 1:
            return None
        sid = matches[0].get("id")
        if not isinstance(sid, str) or not sid:
            return None
        candidate = replace(supply, supply_id=sid)
        # A pending creation has never had orders added by this service.
        if await self._open_members(candidate) != set():
            return None
        return candidate if self.journal.record_supply_id(supply, sid) else None

    @staticmethod
    def _same_supply(supply: Supply, details: dict) -> bool:
        return details.get("id") == supply.supply_id and details.get("name") == supply.name

    async def _membership_ids(self, supply_id: str) -> set[int]:
        try:
            return await self.client.supply_order_ids(supply_id)
        except SupplyMembershipUnsupported:
            return await self.client.orders_claiming_supply(supply_id)

    async def _open_members(self, supply: Supply) -> set[int] | None:
        sid = supply.supply_id
        assert sid is not None
        try:
            details = await self.client.supply_details(sid)
        except SupplyDetailsUnsupported:
            # Confirm an alternative membership channel before treating the supply as usable.
            return await self._membership_ids(sid)
        if not self._same_supply(supply, details) or details.get("done") is not False:
            return None
        try:
            members = await self._membership_ids(sid)
        except _WB_ERRORS:
            return None
        b2b = details.get("isB2b")
        if not members and "isB2b" in details and b2b is None:
            return members  # WB assigns dimensions/types when the first order is added.
        _, cargo, cross, expected_b2b = supply.group
        if (
            type(details.get("cargoType")) is not int
            or details["cargoType"] != cargo
            or type(details.get("crossBorderType")) is not int
            or details["crossBorderType"] != cross
            or b2b is not expected_b2b
        ):
            return None
        return members

    async def _check_member(self, supply: Supply, oid: int) -> tuple[str | None, bool]:
        try:
            members = await self._open_members(supply)
        except _WB_ERRORS:
            return "marking_verification_unavailable", False
        if members is None or oid not in members:
            return "marking_supply_membership_unverified", False
        try:
            if (await self.client.order_statuses([oid])).get(oid) != _CONFIRMED:
                return "marking_order_not_confirmed", True
        except _WB_ERRORS:
            return "marking_verification_unavailable", True
        return None, True

    async def _read_metadata(
        self, oid: int, units: set[str], quarantined: set[str]
    ) -> list[str] | None:
        try:
            remote = await self.client.order_sgtin(oid)
        except _WB_ERRORS:
            quarantined.update(units)
            raise
        observed = set()
        for value in remote or ():
            match = _REMOTE_CODE.fullmatch(value)
            if match is None or _gtin(match[2]) is None:
                quarantined.update(units)
            else:
                observed.add(_fingerprint(match[1]))
        self.journal.observe(oid, observed)
        return remote

    async def _mark_order(
        self, supply: Supply, oid: int, code: _Code, units: set[str], quarantined: set[str]
    ) -> str | None:
        reason, _ = await self._check_member(supply, oid)
        if reason is not None:
            return reason
        try:
            remote = await self._read_metadata(oid, units, quarantined)
        except _WB_ERRORS:
            return "marking_verification_unavailable"
        if self.journal.observed_elsewhere(oid, code.unit_fp):
            return "marking_metadata_conflict"
        if remote == [code.raw]:
            return None
        if remote is None:
            return "marking_sgtin_not_available"
        if remote != []:
            return "marking_metadata_conflict"
        try:
            await self.client.set_order_sgtin(oid, code.raw)
        except _WB_ERRORS:
            # Never include exception text: the submitted marking code may appear in it.
            pass
        try:
            remote = await self._read_metadata(oid, units, quarantined)
        except _WB_ERRORS:
            return "marking_write_unverified"
        return None if remote == [code.raw] else "marking_write_unverified"

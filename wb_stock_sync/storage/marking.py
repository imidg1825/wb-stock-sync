"""Durable marking reservations, without storing marking codes."""

import json
from dataclasses import dataclass
from hashlib import sha256

from wb_stock_sync.storage.sqlite import SQLiteStorage

SupplyGroup = tuple[int, int, int, bool]


@dataclass(frozen=True)
class Supply:
    group: SupplyGroup
    generation: int
    name: str
    supply_id: str | None = None


@dataclass(frozen=True)
class Assignment:
    chrt_id: int
    unit_fp: str
    code_fp: str


class MarkingJournal:
    def __init__(self, storage: SQLiteStorage, scope: str):
        self.storage = storage
        self.scope = scope
        with storage.transaction() as conn:
            conn.execute("""
                CREATE TABLE IF NOT EXISTS marking_assignments (
                    scope TEXT NOT NULL,
                    order_id INTEGER NOT NULL,
                    chrt_id INTEGER NOT NULL,
                    unit_fp TEXT NOT NULL UNIQUE,
                    code_fp TEXT NOT NULL,
                    PRIMARY KEY (scope, order_id)
                )
            """)
            conn.execute("""
                CREATE TABLE IF NOT EXISTS marking_supplies (
                    scope TEXT NOT NULL,
                    group_key TEXT NOT NULL,
                    generation INTEGER NOT NULL,
                    name TEXT NOT NULL UNIQUE,
                    supply_id TEXT,
                    UNIQUE (scope, supply_id),
                    PRIMARY KEY (scope, group_key, generation)
                )
            """)
            conn.execute("""
                CREATE TABLE IF NOT EXISTS marking_observations (
                    unit_fp TEXT NOT NULL,
                    scope TEXT NOT NULL,
                    order_id INTEGER NOT NULL,
                    PRIMARY KEY (unit_fp, scope, order_id)
                )
            """)

    def assignment(self, order_id: int) -> Assignment | None:
        with self.storage.transaction() as conn:
            row = conn.execute(
                "SELECT chrt_id, unit_fp, code_fp FROM marking_assignments"
                " WHERE scope = ? AND order_id = ?",
                (self.scope, order_id),
            ).fetchone()
        return Assignment(*row) if row else None

    def reserve(self, order_id: int, assignment: Assignment) -> bool:
        with self.storage.transaction() as conn:
            conn.execute(
                "INSERT OR IGNORE INTO marking_assignments"
                " SELECT ?, ?, ?, ?, ? WHERE NOT EXISTS ("
                " SELECT 1 FROM marking_observations"
                " WHERE unit_fp = ? AND (scope != ? OR order_id != ?))",
                (
                    self.scope,
                    order_id,
                    assignment.chrt_id,
                    assignment.unit_fp,
                    assignment.code_fp,
                    assignment.unit_fp,
                    self.scope,
                    order_id,
                ),
            )
            row = conn.execute(
                "SELECT chrt_id, unit_fp, code_fp FROM marking_assignments"
                " WHERE scope = ? AND order_id = ? AND NOT EXISTS ("
                " SELECT 1 FROM marking_observations"
                " WHERE unit_fp = ? AND (scope != ? OR order_id != ?))",
                (self.scope, order_id, assignment.unit_fp, self.scope, order_id),
            ).fetchone()
        return row is not None and Assignment(*row) == assignment

    def observe(self, order_id: int, unit_fps: set[str]) -> None:
        if unit_fps:
            with self.storage.transaction() as conn:
                conn.executemany(
                    "INSERT OR IGNORE INTO marking_observations VALUES (?, ?, ?)",
                    ((unit_fp, self.scope, order_id) for unit_fp in unit_fps),
                )

    def observed_elsewhere(self, order_id: int, unit_fp: str) -> bool:
        with self.storage.transaction() as conn:
            return (
                conn.execute(
                    "SELECT 1 FROM marking_observations"
                    " WHERE unit_fp = ? AND (scope != ? OR order_id != ?) LIMIT 1",
                    (unit_fp, self.scope, order_id),
                ).fetchone()
                is not None
            )

    def latest_supply(self, group: SupplyGroup) -> Supply | None:
        with self.storage.transaction() as conn:
            row = conn.execute(
                "SELECT generation, name, supply_id FROM marking_supplies"
                " WHERE scope = ? AND group_key = ? ORDER BY generation DESC LIMIT 1",
                (self.scope, json.dumps(group)),
            ).fetchone()
        return Supply(group, *row) if row else None

    def owned_supply(self, group: SupplyGroup, supply_id: str) -> Supply | None:
        with self.storage.transaction() as conn:
            row = conn.execute(
                "SELECT generation, name, supply_id FROM marking_supplies"
                " WHERE scope = ? AND group_key = ? AND supply_id = ?",
                (self.scope, json.dumps(group), supply_id),
            ).fetchone()
        return Supply(group, *row) if row else None

    def planned_supply(self, group: SupplyGroup, generation: int) -> Supply:
        identity = json.dumps([self.scope, group, generation], separators=(",", ":"))
        name = "wb-stock-sync-marking-" + sha256(identity.encode()).hexdigest()[:24]
        return Supply(group, generation, name)

    def claim_creation(self, supply: Supply) -> bool:
        with self.storage.transaction() as conn:
            row = conn.execute(
                "INSERT OR IGNORE INTO marking_supplies VALUES (?, ?, ?, ?, NULL)",
                (self.scope, json.dumps(supply.group), supply.generation, supply.name),
            )
            return row.rowcount == 1

    def clear_rejected_creation(self, supply: Supply) -> None:
        """Only for requests that could not have created a supply."""
        with self.storage.transaction() as conn:
            conn.execute(
                "DELETE FROM marking_supplies WHERE scope = ? AND name = ? AND supply_id IS NULL",
                (self.scope, supply.name),
            )

    def record_supply_id(self, supply: Supply, supply_id: str) -> bool:
        with self.storage.transaction() as conn:
            conn.execute(
                "UPDATE OR IGNORE marking_supplies SET supply_id = ?"
                " WHERE scope = ? AND name = ? AND supply_id IS NULL",
                (supply_id, self.scope, supply.name),
            )
            row = conn.execute(
                "SELECT supply_id FROM marking_supplies WHERE scope = ? AND name = ?",
                (self.scope, supply.name),
            ).fetchone()
        return row is not None and row["supply_id"] == supply_id

import json
import sqlite3
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from wb_stock_sync.models.stock import SyncCycleResult


class SQLiteStorage:
    """Thread-safe SQLite storage for mapping cache, sync history, errors."""

    def __init__(self, db_path: Path):
        self.db_path = db_path
        self._local = threading.local()
        self._init_db()

    def _get_conn(self) -> sqlite3.Connection:
        if not hasattr(self._local, "conn"):
            self._local.conn = sqlite3.connect(
                self.db_path,
                check_same_thread=False,
            )
            self._local.conn.row_factory = sqlite3.Row
        return self._local.conn

    def close(self) -> None:
        if hasattr(self._local, "conn"):
            self._local.conn.close()
            del self._local.conn

    def _init_db(self) -> None:
        with self._get_conn() as conn:
            conn.executescript("""
                CREATE TABLE IF NOT EXISTS mapping_cache (
                    barcode TEXT NOT NULL,
                    chrt_id INTEGER NOT NULL,
                    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    PRIMARY KEY (barcode, chrt_id)
                );
                CREATE INDEX IF NOT EXISTS idx_mapping_barcode ON mapping_cache(barcode);
                CREATE INDEX IF NOT EXISTS idx_mapping_chrt_id ON mapping_cache(chrt_id);
                CREATE TABLE IF NOT EXISTS catalog_variants (
                    chrt_id INTEGER PRIMARY KEY,
                    article TEXT NOT NULL,
                    skus TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS sync_history (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    started_at TIMESTAMP NOT NULL,
                    finished_at TIMESTAMP,
                    status TEXT NOT NULL,
                    rows_read INTEGER DEFAULT 0,
                    rows_valid INTEGER DEFAULT 0,
                    rows_updated INTEGER DEFAULT 0,
                    rows_verified INTEGER DEFAULT 0,
                    rows_skipped INTEGER DEFAULT 0,
                    rows_failed INTEGER DEFAULT 0,
                    missing_file_timer_active BOOLEAN DEFAULT FALSE,
                    missing_file_timer_remaining_sec INTEGER
                );

                CREATE TABLE IF NOT EXISTS sync_errors (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    sync_id INTEGER NOT NULL,
                    error_type TEXT NOT NULL,
                    barcode TEXT,
                    chrt_id INTEGER,
                    message TEXT NOT NULL,
                    expected INTEGER,
                    actual INTEGER,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    FOREIGN KEY (sync_id) REFERENCES sync_history(id)
                );

                CREATE TABLE IF NOT EXISTS problematic_rows (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    sync_id INTEGER NOT NULL,
                    row_number INTEGER NOT NULL,
                    barcode TEXT NOT NULL,
                    stock_raw TEXT,
                    reason TEXT NOT NULL,
                    details TEXT,
                    FOREIGN KEY (sync_id) REFERENCES sync_history(id)
                );
                CREATE TABLE IF NOT EXISTS mapping_snapshot (
                    id INTEGER PRIMARY KEY CHECK (id = 1),
                    scope TEXT,
                    refreshed_at REAL NOT NULL,
                    catalog_loaded INTEGER NOT NULL DEFAULT 0
                );
                CREATE TABLE IF NOT EXISTS absence_state (
                    scope TEXT PRIMARY KEY,
                    kind TEXT NOT NULL,
                    started_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS managed_items (
                    scope TEXT NOT NULL,
                    chrt_id INTEGER NOT NULL,
                    barcode TEXT NOT NULL,
                    zero_confirmed INTEGER NOT NULL DEFAULT 0,
                    PRIMARY KEY (scope, chrt_id)
                );
                CREATE TABLE IF NOT EXISTS telegram_alert_state (
                    scope TEXT PRIMARY KEY,
                    problem_active INTEGER NOT NULL DEFAULT 0,
                    problem_delivered INTEGER NOT NULL DEFAULT 0,
                    problem_key TEXT,
                    csv_issue TEXT,
                    delivery TEXT NOT NULL DEFAULT 'idle',
                    retry_not_before TEXT,
                    updated_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS fbs_checkpoint (
                    scope TEXT PRIMARY KEY,
                    baseline INTEGER NOT NULL,
                    scanned_to INTEGER NOT NULL
                );
                CREATE TABLE IF NOT EXISTS fbs_snapshot (
                    scope TEXT PRIMARY KEY,
                    digest TEXT NOT NULL,
                    cutoff INTEGER NOT NULL
                );
                CREATE TABLE IF NOT EXISTS fbs_bootstrap_pending (
                    scope TEXT NOT NULL,
                    order_id INTEGER NOT NULL,
                    PRIMARY KEY (scope, order_id)
                );
                CREATE TABLE IF NOT EXISTS fbs_account (
                    id INTEGER PRIMARY KEY CHECK (id = 1),
                    identity TEXT NOT NULL,
                    ledger_scope TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS fbs_orders (
                    scope TEXT NOT NULL,
                    order_id INTEGER NOT NULL,
                    warehouse_id INTEGER NOT NULL,
                    chrt_id INTEGER NOT NULL,
                    data TEXT NOT NULL,
                    consumed INTEGER NOT NULL DEFAULT 0,
                    PRIMARY KEY (scope, order_id)
                );
            """)
            # Run migrations for existing databases
            self._run_migrations(conn)

    def _run_migrations(self, conn: sqlite3.Connection) -> None:
        """Run schema migrations for existing databases."""
        # Check if sync_errors table has expected column
        cursor = conn.execute("PRAGMA table_info(sync_errors)")
        columns = [row[1] for row in cursor.fetchall()]

        if "expected" not in columns:
            conn.execute("ALTER TABLE sync_errors ADD COLUMN expected INTEGER")
        if "actual" not in columns:
            conn.execute("ALTER TABLE sync_errors ADD COLUMN actual INTEGER")
        columns = {row[1] for row in conn.execute("PRAGMA table_info(sync_history)")}
        for column in (
            "rows_duplicates",
            "rows_targeted",
            "rows_attempted",
            "rows_verify_failed",
            "verification_was_performed",
        ):
            if column not in columns:
                conn.execute(f"ALTER TABLE sync_history ADD COLUMN {column} INTEGER DEFAULT 0")
        if "round2" not in columns:
            conn.execute("ALTER TABLE sync_history ADD COLUMN round2 TEXT")
        if "catalog_loaded" not in {
            row[1] for row in conn.execute("PRAGMA table_info(mapping_snapshot)")
        }:
            conn.execute(
                "ALTER TABLE mapping_snapshot ADD COLUMN catalog_loaded INTEGER NOT NULL DEFAULT 0"
            )
        for table in ("problematic_rows", "sync_errors"):
            if "warehouse_id" not in {
                row[1] for row in conn.execute(f"PRAGMA table_info({table})")
            }:
                conn.execute(f"ALTER TABLE {table} ADD COLUMN warehouse_id INTEGER")
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS telegram_alert_state (
                scope TEXT PRIMARY KEY,
                problem_active INTEGER NOT NULL DEFAULT 0,
                problem_delivered INTEGER NOT NULL DEFAULT 0,
                problem_key TEXT,
                csv_issue TEXT,
                delivery TEXT NOT NULL DEFAULT 'idle',
                retry_not_before TEXT,
                updated_at TEXT NOT NULL
            )
            """
        )
        telegram_columns = {
            row[1] for row in conn.execute("PRAGMA table_info(telegram_alert_state)")
        }
        for column, definition in (
            ("csv_issue", "TEXT"),
            ("delivery", "TEXT NOT NULL DEFAULT 'idle'"),
            ("retry_not_before", "TEXT"),
        ):
            if column not in telegram_columns:
                conn.execute(f"ALTER TABLE telegram_alert_state ADD COLUMN {column} {definition}")
        # Preserve legacy flags by mapping them into delivery/csv_issue once.
        conn.execute(
            """
            UPDATE telegram_alert_state
            SET delivery = CASE
                WHEN COALESCE(delivery, '') IN ('', 'idle')
                     AND problem_active = 1 AND problem_delivered = 1
                    THEN 'problem_sent'
                WHEN COALESCE(delivery, '') IN ('', 'idle')
                     AND problem_active = 1 AND problem_delivered = 0
                    THEN 'need_problem'
                ELSE COALESCE(NULLIF(delivery, ''), 'idle')
            END,
            csv_issue = COALESCE(csv_issue, problem_key)
            """
        )

    @contextmanager
    def transaction(self) -> Iterator[sqlite3.Connection]:
        conn = self._get_conn()
        try:
            yield conn
            conn.commit()
        except BaseException:
            conn.rollback()
            raise

    def bind_fbs_account(self, identity: str, compatible_scopes: set[str]) -> str:
        """Do not silently reinitialize a live ledger if the configured account changes."""
        with self.transaction() as conn:
            binding = conn.execute("SELECT identity, ledger_scope FROM fbs_account").fetchone()
            if binding is not None:
                if binding["identity"] != identity:
                    raise ValueError("Настройки аккаунта не совпадают с журналом FBS в SQLite")
                return binding["ledger_scope"]
            state_tables = {
                row[0]
                for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")
            }
            existing = {
                row[0]
                for table in (
                    "fbs_checkpoint",
                    "fbs_orders",
                    "fbs_snapshot",
                    "fbs_bootstrap_pending",
                    "marking_assignments",
                    "marking_supplies",
                )
                if table in state_tables
                for row in conn.execute(f"SELECT DISTINCT scope FROM {table}")
            }
            if len(existing) > 1 or not existing <= compatible_scopes | {identity}:
                raise ValueError("Не удалось однозначно определить аккаунт журнала FBS в SQLite")
            scope = next(iter(existing), identity)
            conn.execute("INSERT INTO fbs_account VALUES (1, ?, ?)", (identity, scope))
            return scope

    # Mapping cache operations
    def get_chrt_ids(self, barcode: str) -> list[int]:
        with self._get_conn() as conn:
            cursor = conn.execute(
                "SELECT chrt_id FROM mapping_cache WHERE barcode = ?",
                (barcode,),
            )
            return [row["chrt_id"] for row in cursor.fetchall()]

    def set_mapping(self, barcode: str, chrt_ids: list[int]) -> None:
        with self.transaction() as conn:
            conn.execute("DELETE FROM mapping_cache WHERE barcode = ?", (barcode,))
            if chrt_ids:
                conn.executemany(
                    "INSERT INTO mapping_cache (barcode, chrt_id) VALUES (?, ?)",
                    [(barcode, chrt_id) for chrt_id in chrt_ids],
                )

    def get_all_mappings(self) -> dict[str, list[int]]:
        with self._get_conn() as conn:
            cursor = conn.execute("SELECT barcode, chrt_id FROM mapping_cache")
            result: dict[str, list[int]] = {}
            for row in cursor.fetchall():
                result.setdefault(row["barcode"], []).append(row["chrt_id"])
            return result

    def clear_mapping_cache(self) -> None:
        with self.transaction() as conn:
            conn.execute("DELETE FROM mapping_cache")
            conn.execute("DELETE FROM mapping_snapshot")
            conn.execute("DELETE FROM catalog_variants")

    def get_mapping_snapshot(self) -> sqlite3.Row | None:
        return (
            self._get_conn()
            .execute("SELECT scope, refreshed_at, catalog_loaded FROM mapping_snapshot")
            .fetchone()
        )

    def get_catalog(self) -> dict[int, tuple[str, tuple[str, ...]]]:
        return {
            row["chrt_id"]: (row["article"], tuple(json.loads(row["skus"])))
            for row in self._get_conn().execute("SELECT * FROM catalog_variants")
        }

    def replace_mapping(
        self,
        mapping: dict[str, list[int]],
        refreshed_at: float,
        scope: str | None,
        *,
        catalog: dict[int, tuple[str, tuple[str, ...]]] | None = None,
    ):
        with self.transaction() as conn:
            conn.execute("DELETE FROM mapping_cache")
            conn.execute("DELETE FROM catalog_variants")
            conn.executemany(
                "INSERT INTO mapping_cache (barcode, chrt_id) VALUES (?, ?)",
                ((barcode, item) for barcode, items in mapping.items() for item in items),
            )
            conn.executemany(
                "INSERT INTO catalog_variants (chrt_id, article, skus) VALUES (?, ?, ?)",
                (
                    (item, article, json.dumps(skus))
                    for item, (article, skus) in (catalog or {}).items()
                ),
            )
            conn.execute(
                "INSERT OR REPLACE INTO mapping_snapshot VALUES (1, ?, ?, ?)",
                (scope, refreshed_at, catalog is not None),
            )

    def observe_absence(self, scope: str, kind: str | None, now: str) -> str | None:
        with self.transaction() as conn:
            current = conn.execute(
                "SELECT kind, started_at FROM absence_state WHERE scope = ?",
                (scope,),
            ).fetchone()
            if kind is not None and current is not None and current["kind"] == kind:
                return current["started_at"]
            if current is not None:
                conn.execute("DELETE FROM absence_state WHERE scope = ?", (scope,))
                conn.execute(
                    "UPDATE managed_items SET zero_confirmed = 0 WHERE scope = ?", (scope,)
                )
            if kind is not None:
                conn.execute("INSERT INTO absence_state VALUES (?, ?, ?)", (scope, kind, now))
                return now
            return None

    def get_managed_items(self, scope: str) -> list[sqlite3.Row]:
        return (
            self._get_conn()
            .execute(
                "SELECT chrt_id, barcode, zero_confirmed FROM managed_items WHERE scope = ? ORDER BY chrt_id",
                (scope,),
            )
            .fetchall()
        )

    # Sync history
    def create_sync_record(self, started_at: str) -> int:
        with self.transaction() as conn:
            cursor = conn.execute(
                "INSERT INTO sync_history (started_at, status) VALUES (?, ?)",
                (started_at, "running"),
            )
            return cursor.lastrowid

    def finish_sync_record(
        self,
        sync_id: int,
        finished_at: str,
        status: str,
        rows_read: int,
        rows_valid: int,
        rows_updated: int,
        rows_verified: int,
        rows_skipped: int,
        rows_failed: int,
        missing_file_timer_active: bool,
        missing_file_timer_remaining_sec: int | None,
        *,
        result: "SyncCycleResult | None" = None,
        scope: str = "",
        verified: dict[tuple[int, int], str] | None = None,
    ) -> None:
        # scope/verified retained for call-site compatibility; managed_items is no longer updated.
        _ = scope, verified
        with self.transaction() as conn:
            conn.execute(
                """
                UPDATE sync_history SET
                    finished_at = ?, status = ?, rows_read = ?, rows_valid = ?,
                    rows_updated = ?, rows_verified = ?, rows_skipped = ?,
                    rows_failed = ?, missing_file_timer_active = ?,
                    missing_file_timer_remaining_sec = ?
                WHERE id = ?
                """,
                (
                    finished_at,
                    status,
                    rows_read,
                    rows_valid,
                    rows_updated,
                    rows_verified,
                    rows_skipped,
                    rows_failed,
                    missing_file_timer_active,
                    missing_file_timer_remaining_sec,
                    sync_id,
                ),
            )
            if result is None:
                return
            conn.execute(
                """UPDATE sync_history SET rows_duplicates = ?, rows_targeted = ?,
                   rows_attempted = ?, rows_verify_failed = ?, verification_was_performed = ?,
                   round2 = ? WHERE id = ?""",
                (
                    result.rows_duplicates,
                    result.rows_targeted,
                    result.rows_attempted,
                    result.rows_verify_failed,
                    result.verification_was_performed,
                    json.dumps(result.round2, ensure_ascii=False),
                    sync_id,
                ),
            )
            conn.executemany(
                """INSERT INTO problematic_rows
                   (sync_id, row_number, barcode, stock_raw, reason, details, warehouse_id)
                   VALUES (?, ?, ?, ?, ?, ?, ?)""",
                (
                    (
                        sync_id,
                        p.row_number,
                        p.barcode,
                        p.stock_raw,
                        p.reason.value,
                        p.details,
                        p.warehouse_id,
                    )
                    for p in result.errors
                ),
            )
            conn.executemany(
                """INSERT INTO sync_errors
                   (sync_id, error_type, message, barcode, chrt_id, expected, actual, warehouse_id)
                   VALUES (?, 'verification', ?, ?, ?, ?, ?, ?)""",
                (
                    (
                        sync_id,
                        "Расхождение остатков",
                        m.barcode,
                        m.chrt_id,
                        m.expected,
                        m.actual,
                        m.warehouse_id,
                    )
                    for m in result.mismatches
                ),
            )

    def get_last_sync(self) -> sqlite3.Row | None:
        with self._get_conn() as conn:
            return conn.execute("SELECT * FROM sync_history ORDER BY id DESC LIMIT 1").fetchone()

    def get_last_successful_sync(self) -> str | None:
        row = (
            self._get_conn()
            .execute(
                """SELECT finished_at FROM sync_history WHERE status = 'success' AND finished_at IS NOT NULL
               ORDER BY id DESC LIMIT 1""",
            )
            .fetchone()
        )
        return row[0] if row is not None else None

    def mark_interrupted_cycles(self, finished_at: str) -> None:
        with self.transaction() as conn:
            conn.execute(
                """INSERT INTO problematic_rows (sync_id, row_number, barcode, reason, details)
                   SELECT id, 0, '', 'read_error', 'Предыдущий процесс не завершил цикл'
                   FROM sync_history WHERE status = 'running'""",
            )
            conn.execute(
                "UPDATE sync_history SET status = 'failed', finished_at = ? WHERE status = 'running'",
                (finished_at,),
            )

    # Errors
    def add_error(
        self,
        sync_id: int,
        error_type: str,
        message: str,
        barcode: str | None = None,
        chrt_id: int | None = None,
        expected: int | None = None,
        actual: int | None = None,
    ) -> None:
        with self.transaction() as conn:
            conn.execute(
                """
                INSERT INTO sync_errors (sync_id, error_type, barcode, chrt_id, message, expected, actual)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (sync_id, error_type, barcode, chrt_id, message, expected, actual),
            )

    def get_errors_for_sync(self, sync_id: int) -> list[sqlite3.Row]:
        with self._get_conn() as conn:
            return conn.execute(
                "SELECT * FROM sync_errors WHERE sync_id = ? ORDER BY id",
                (sync_id,),
            ).fetchall()

    # Problematic rows
    def add_problematic_row(
        self,
        sync_id: int,
        row_number: int,
        barcode: str,
        stock_raw: str,
        reason: str,
        details: str = "",
    ) -> None:
        with self.transaction() as conn:
            conn.execute(
                """
                INSERT INTO problematic_rows (sync_id, row_number, barcode, stock_raw, reason, details)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (sync_id, row_number, barcode, stock_raw, reason, details),
            )

    def get_problematic_rows(self, sync_id: int) -> list[sqlite3.Row]:
        with self._get_conn() as conn:
            return conn.execute(
                "SELECT * FROM problematic_rows WHERE sync_id = ? ORDER BY row_number",
                (sync_id,),
            ).fetchall()

    def get_telegram_alert_state(self, scope: str) -> sqlite3.Row | None:
        with self._get_conn() as conn:
            return conn.execute(
                """
                SELECT scope, problem_active, problem_delivered, problem_key,
                       csv_issue, delivery, retry_not_before, updated_at
                FROM telegram_alert_state WHERE scope = ?
                """,
                (scope,),
            ).fetchone()

    def set_telegram_alert_state(
        self,
        scope: str,
        *,
        csv_issue: str | None,
        delivery: str,
        retry_not_before: str | None,
        updated_at: str | None = None,
    ) -> None:
        from datetime import UTC, datetime

        stamp = updated_at or datetime.now(UTC).isoformat()
        problem_active = 1 if delivery in {"need_problem", "problem_sent", "need_clearance"} else 0
        problem_delivered = 1 if delivery in {"problem_sent", "need_clearance"} else 0
        with self.transaction() as conn:
            conn.execute(
                """
                INSERT INTO telegram_alert_state (
                    scope, problem_active, problem_delivered, problem_key,
                    csv_issue, delivery, retry_not_before, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(scope) DO UPDATE SET
                    problem_active = excluded.problem_active,
                    problem_delivered = excluded.problem_delivered,
                    problem_key = excluded.problem_key,
                    csv_issue = excluded.csv_issue,
                    delivery = excluded.delivery,
                    retry_not_before = excluded.retry_not_before,
                    updated_at = excluded.updated_at
                """,
                (
                    scope,
                    problem_active,
                    problem_delivered,
                    csv_issue,
                    csv_issue,
                    delivery,
                    retry_not_before,
                    stamp,
                ),
            )

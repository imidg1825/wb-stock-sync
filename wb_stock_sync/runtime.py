import sqlite3
from contextlib import asynccontextmanager, contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from wb_stock_sync.config import ALLOWED_WAREHOUSE_ID, ALLOWED_WAREHOUSE_IDS, Settings, get_settings
from wb_stock_sync.services.csv_reader import CSVReader
from wb_stock_sync.services.mapping_cache import MappingCache
from wb_stock_sync.services.marking import MarkingService
from wb_stock_sync.services.orders import OrderTracker
from wb_stock_sync.services.sync_engine import SyncEngine
from wb_stock_sync.services.telegram_notifier import TelegramNotifier
from wb_stock_sync.services.wb_client import WBClient
from wb_stock_sync.storage.sqlite import SQLiteStorage
from wb_stock_sync.utils.logging import setup_logging


@dataclass
class DashboardBackend:
    """Read-only status backend: storage + config, no WB/Telegram clients."""

    storage: SQLiteStorage
    config: Settings


@contextmanager
def worker_lock(db_path: Path):
    """Prevent a web worker and --once from writing the same database at once."""
    guard = db_path.with_name(f"{db_path.name}.worker-lock")
    conn = sqlite3.connect(guard, timeout=0)
    try:
        try:
            conn.execute("BEGIN EXCLUSIVE")
        except sqlite3.OperationalError as e:
            if e.sqlite_errorcode in {sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED}:
                raise RuntimeError("Эту базу уже использует другой процесс синхронизации") from e
            raise
        yield
    finally:
        conn.close()


@asynccontextmanager
async def open_engine():
    config = get_settings()
    config.validate_required()
    config.db_path.parent.mkdir(parents=True, exist_ok=True)
    secrets = tuple(value for value in (config.wb_api_token, config.telegram_bot_token) if value)
    with worker_lock(config.db_path):
        logger = setup_logging(config.log_path, config.log_level, secrets=secrets)
        notifier = None
        try:
            storage = SQLiteStorage(config.db_path)
            try:
                storage.mark_interrupted_cycles(datetime.now(UTC).isoformat())
                cache = MappingCache(storage, scope=config.account_scope())
                notifier = TelegramNotifier(storage, config)
                scope = storage.bind_fbs_account(
                    config.account_scope(ALLOWED_WAREHOUSE_ID),
                    {config.account_scope(warehouse) for warehouse in ALLOWED_WAREHOUSE_IDS},
                )
                async with WBClient() as client:
                    yield SyncEngine(
                        CSVReader(config.stocks_csv_path),
                        cache,
                        client,
                        storage,
                        config=config,
                        telegram=notifier,
                        order_tracker=OrderTracker(storage, client, scope),
                        marking=MarkingService(storage, client, config.marking_codes_path, scope),
                    )
            finally:
                if notifier is not None:
                    await notifier.aclose()
                storage.close()
        finally:
            for handler in list(logger.handlers):
                logger.removeHandler(handler)
                handler.close()
            logger.propagate = True


@asynccontextmanager
async def open_dashboard():
    """Open SQLite for status viewing without locks, sync, WB or Telegram clients."""
    config = get_settings()
    config.validate_dashboard()
    config.db_path.parent.mkdir(parents=True, exist_ok=True)
    logger = setup_logging(config.log_path, config.log_level, secrets=())
    storage = SQLiteStorage(config.db_path)
    try:
        yield DashboardBackend(storage=storage, config=config)
    finally:
        storage.close()
        for handler in list(logger.handlers):
            logger.removeHandler(handler)
            handler.close()
        logger.propagate = True

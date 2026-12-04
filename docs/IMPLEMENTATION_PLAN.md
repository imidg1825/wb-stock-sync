# План реализации: wb-stock-sync

**Версия:** 1.0  
**Дата:** 03.12.2026  
**Методология:** TDD (Red-Green-Refactor), skill-writing-plans  
**Статус:** Готов к выполнению

---

## 0. Контекст и ограничения

- **Стек:** Python 3.11+, FastAPI, HTTPX, SQLite, Pydantic v2, Jinja2, pytest, Git
- **Запуск:** `python -m wb_stock_sync` или `run.bat` на Windows, без Docker
- **Архитектура:** Монолит, asyncio, модульная структура, DI для тестируемости
- **TDD:** Сначала тест (fail), потом код (pass), потом рефакторинг
- **Неопределённость:** Bulk zero-out scope — открытый вопрос (не реализовывать до согласования)

---

## 1. Структура проекта

```
wb-stock-sync/
├── pyproject.toml
├── run.bat
├── .env.example
├── .gitignore
├── README.md
├── wb_stock_sync/
│   ├── __init__.py
│   ├── main.py
│   ├── config.py
│   ├── models/
│   │   ├── __init__.py
│   │   ├── stock.py
│   │   └── status.py
│   ├── services/
│   │   ├── __init__.py
│   │   ├── csv_reader.py
│   │   ├── mapping_cache.py
│   │   ├── wb_client.py
│   │   ├── sync_engine.py
│   │   └── status_service.py
│   ├── storage/
│   │   ├── __init__.py
│   │   └── sqlite.py
│   ├── utils/
│   │   ├── __init__.py
│   │   ├── logging.py
│   │   └── retry.py
│   └── web/
│       ├── __init__.py
│       ├── routes.py
│       └── templates/
│           └── status.html
└── tests/
    ├── __init__.py
    ├── conftest.py
    ├── unit/
    │   ├── test_config.py
    │   ├── test_models.py
    │   ├── test_csv_validation.py
    │   ├── test_mapping_collisions.py
    │   ├── test_retry_logic.py
    │   └── test_rate_limit.py
    ├── integration/
    │   ├── test_csv_reader.py
    │   ├── test_mapping_cache.py
    │   ├── test_wb_client.py
    │   ├── test_sync_engine.py
    │   └── test_status_service.py
    └── e2e/
        └── test_full_cycle.py
```

---

## 2. Этап 1: Фундамент (config, models, logging, SQLite)

### 2.1 `pyproject.toml`

```toml
[project]
name = "wb-stock-sync"
version = "0.1.0"
description = "Wildberries stock synchronization service"
readme = "README.md"
requires-python = ">=3.11"
dependencies = [
    "fastapi>=0.109",
    "uvicorn[standard]>=0.27",
    "httpx>=0.26",
    "pydantic>=2.6",
    "pydantic-settings>=2.2",
    "jinja2>=3.1",
    "python-dotenv>=1.0",
    "tenacity>=8.2",
]
[project.optional-dependencies]
dev = [
    "pytest>=7.4",
    "pytest-asyncio>=0.23",
    "respx>=0.21",
    "httpx>=0.26",
    "ruff>=0.1",
]

[project.scripts]
wb-stock-sync = "wb_stock_sync.main:main"

[tool.pytest.ini_options]
asyncio_mode = "auto"
testpaths = ["tests"]
python_files = ["test_*.py"]
python_functions = ["test_*"]

[tool.ruff]
line-length = 100
target-version = "py311"
```

### 2.2 `wb_stock_sync/config.py`

```python
from pathlib import Path
from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    # WB API
    wb_api_token: str = Field(..., description="Wildberries API token")
    wb_marketplace_url: str = Field(
        default="https://marketplace-api-sandbox.wildberries.ru",
        description="Marketplace API base URL",
    )
    wb_content_url: str = Field(
        default="https://content-api-sandbox.wildberries.ru",
        description="Content API base URL",
    )
    wb_common_url: str = Field(
        default="https://common-api.wildberries.ru",
        description="Common API base URL",
    )
    wb_warehouse_id: int = Field(..., description="Seller warehouse ID")

    # File & Sync
    stocks_csv_path: Path = Field(default=Path("./stocks.csv"), description="Path to stocks CSV")
    sync_interval_seconds: int = Field(default=60, ge=10, le=3600)
    missing_file_grace_period_minutes: int = Field(default=5, ge=1, le=1440)

    # Status page
    status_port: int = Field(default=8080, ge=1024, le=65535)
    status_host: str = Field(default="127.0.0.1")

    # Logging
    log_path: Path = Field(default=Path("./sync.log"))
    log_level: str = Field(default="INFO")

    # Cache
    mapping_cache_refresh_hours: int = Field(default=1, ge=1, le=24)

    # Diagnostics
    max_diagnostic_requests_per_cycle: int = Field(default=10, ge=0, le=100)

    @field_validator("stocks_csv_path", "log_path", mode="before")
    @classmethod
    def expand_path(cls, v: str | Path) -> Path:
        return Path(v).expanduser().resolve()


settings = Settings()
```

### 2.3 `wb_stock_sync/models/stock.py`

```python
from datetime import datetime
from enum import Enum
from typing import Optional
from pydantic import BaseModel, Field, field_validator


class ValidationErrorReason(str, Enum):
    INVALID_BARCODE_FORMAT = "invalid_barcode_format"
    EMPTY_STOCK = "empty_stock"
    NON_NUMERIC_STOCK = "non_numeric_stock"
    FRACTIONAL_STOCK = "fractional_stock"
    NEGATIVE_STOCK = "negative_stock"
    STOCK_EXCEEDS_MAX = "stock_exceeds_max"
    CONFLICTING_DUPLICATE = "conflicting_duplicate"
    BARCODE_NOT_IN_MAPPING = "barcode_not_in_mapping"
    AMBIGUOUS_BARCODE = "ambiguous_barcode"
    CONFLICTING_STOCK_FOR_CHRTID = "conflicting_stock_for_chrtid"


class CSVRow(BaseModel):
    """Raw CSV row before validation."""

    barcode: str
    stock_raw: str
    row_number: int


class ValidatedStockRow(BaseModel):
    """Validated and parsed stock row."""

    barcode: str
    stock: int
    row_number: int
    chrt_id: Optional[int] = None


class ProblematicRow(BaseModel):
    """Row with validation/mapping error for UI display."""

    row_number: int
    barcode: str
    stock_raw: str
    reason: ValidationErrorReason
    details: str = ""


class StockUpdate(BaseModel):
    """Single stock update for WB API."""

    chrt_id: int
    amount: int = Field(ge=0, le=100_000)


class StockBatch(BaseModel):
    """Batch of stock updates (max 1000)."""

    stocks: list[StockUpdate] = Field(min_length=1, max_length=1000)


class VerificationRequest(BaseModel):
    """Request to verify actual stocks."""

    chrt_ids: list[int] = Field(min_length=1, max_length=1000)


class VerificationResult(BaseModel):
    """Result of verification for one chrt_id."""

    chrt_id: int
    expected: int
    actual: int
    matched: bool


class SyncCycleResult(BaseModel):
    """Result of one sync cycle."""

    started_at: datetime
    finished_at: datetime
    rows_read: int
    rows_valid: int
    rows_updated: int
    rows_verified: int
    rows_skipped: int
    rows_failed: int
    mismatches: list[VerificationResult]
    errors: list[ProblematicRow]
    missing_file_timer_active: bool
    missing_file_timer_remaining_sec: Optional[int] = None
    status: str  # "success" | "partial" | "failed"
```

### 2.4 `wb_stock_sync/models/status.py`

```python
from datetime import datetime
from typing import Optional
from pydantic import BaseModel


class ServiceStatus(BaseModel):
    """Data for status page template."""

    service_running: bool
    last_cycle_started_at: Optional[datetime] = None
    last_cycle_finished_at: Optional[datetime] = None
    last_successful_sync_at: Optional[datetime] = None
    rows_read: int = 0
    rows_updated: int = 0
    rows_verified: int = 0
    rows_skipped: int = 0
    rows_failed: int = 0
    problematic_rows: list = []  # ProblematicRow from stock.py
    verification_mismatches: list = []  # VerificationResult from stock.py
    missing_file_timer_active: bool = False
    missing_file_timer_remaining_sec: Optional[int] = None
```

### 2.5 `wb_stock_sync/storage/sqlite.py`

```python
import sqlite3
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator, Optional
import threading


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

                CREATE TABLE IF NOT EXISTS sync_history (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    started_at TIMESTAMP NOT NULL,
                    finished_at TIMESTAMP,
                    status TEXT NOT NULL,  -- success, partial, failed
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
                    error_type TEXT NOT NULL,  -- send, verification, read, mapping
                    barcode TEXT,
                    chrt_id INTEGER,
                    message TEXT NOT NULL,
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
            """)

    @contextmanager
    def transaction(self) -> Iterator[sqlite3.Connection]:
        conn = self._get_conn()
        try:
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise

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
        missing_file_timer_remaining_sec: Optional[int],
    ) -> None:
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

    def get_last_sync(self) -> Optional[sqlite3.Row]:
        with self._get_conn() as conn:
            return conn.execute("SELECT * FROM sync_history ORDER BY id DESC LIMIT 1").fetchone()

    # Errors
    def add_error(
        self,
        sync_id: int,
        error_type: str,
        message: str,
        barcode: Optional[str] = None,
        chrt_id: Optional[int] = None,
    ) -> None:
        with self.transaction() as conn:
            conn.execute(
                """
                INSERT INTO sync_errors (sync_id, error_type, barcode, chrt_id, message)
                VALUES (?, ?, ?, ?, ?)
                """,
                (sync_id, error_type, barcode, chrt_id, message),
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
```

### 2.6 `wb_stock_sync/utils/logging.py`

```python
import logging
import json
import re
from datetime import datetime
from pathlib import Path
from typing import Any


class TokenMaskingFormatter(logging.Formatter):
    """Formatter that masks Authorization tokens in log records."""

    TOKEN_PATTERNS = [
        re.compile(r"(Authorization:\s*Bearer\s+)([^\s]+)", re.IGNORECASE),
        re.compile(r"(X-Auth-Token:\s+)([^\s]+)", re.IGNORECASE),
        re.compile(r"(token[=:]\s*)([^\s&]+)", re.IGNORECASE),
        re.compile(r"(WB_API_TOKEN[=:]\s*)([^\s&]+)", re.IGNORECASE),
    ]

    def format(self, record: logging.LogRecord) -> str:
        msg = super().format(record)
        for pattern in self.TOKEN_PATTERNS:
            msg = pattern.sub(r"\1***", msg)
        return msg


class JSONLinesFormatter(TokenMaskingFormatter):
    """JSON-lines formatter with token masking."""

    def format(self, record: logging.LogRecord) -> str:
        log_obj = {
            "timestamp": datetime.utcnow().isoformat() + "Z",
            "level": record.levelname,
            "logger": record.name,
            "message": record.getMessage(),
        }
        # Add extra fields
        for key, value in record.__dict__.items():
            if key not in {
                "name",
                "msg",
                "args",
                "levelname",
                "levelno",
                "pathname",
                "filename",
                "module",
                "lineno",
                "funcName",
                "created",
                "msecs",
                "relativeCreated",
                "thread",
                "threadName",
                "processName",
                "process",
                "message",
                "exc_info",
                "exc_text",
                "stack_info",
            }:
                log_obj[key] = value
        return json.dumps(log_obj, ensure_ascii=False)


def setup_logging(log_path: Path, level: str = "INFO") -> logging.Logger:
    """Configure application logging."""
    log_path.parent.mkdir(parents=True, exist_ok=True)

    logger = logging.getLogger("wb_stock_sync")
    logger.setLevel(getattr(logging, level.upper()))
    logger.handlers.clear()

    # File handler - JSON lines
    file_handler = logging.FileHandler(log_path, encoding="utf-8")
    file_handler.setFormatter(JSONLinesFormatter())
    logger.addHandler(file_handler)

    # Console handler - human readable
    console_handler = logging.StreamHandler()
    console_handler.setFormatter(
        TokenMaskingFormatter("%(asctime)s | %(levelname)-8s | %(name)s | %(message)s")
    )
    logger.addHandler(console_handler)

    # Silence noisy loggers
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)

    return logger


def log_http_request(logger: logging.Logger, method: str, url: str, **kwargs: Any) -> None:
    """Log HTTP request with masked sensitive data."""
    masked_url = re.sub(r"(token[=:])[^&]+", r"\1***", url)
    logger.info("HTTP Request", extra={"method": method, "url": masked_url, **kwargs})


def log_http_response(logger: logging.Logger, status: int, **kwargs: Any) -> None:
    """Log HTTP response."""
    logger.info("HTTP Response", extra={"status": status, **kwargs})
```

### 2.7 `wb_stock_sync/utils/retry.py`

```python
from tenacity import (
    retry,
    stop_after_attempt,
    wait_exponential,
    retry_if_exception_type,
    before_sleep_log,
    after_log,
)
import logging
import httpx


logger = logging.getLogger("wb_stock_sync.retry")


def is_retryable_error(exc: Exception) -> bool:
    """Determine if an exception is retryable."""
    if isinstance(exc, httpx.HTTPStatusError):
        status = exc.response.status_code
        # 429 - rate limit (retry with header)
        # 5xx - server errors
        # Network errors handled by httpx exception types
        return status == 429 or 500 <= status < 600
    if isinstance(exc, (httpx.TimeoutException, httpx.NetworkError, httpx.ConnectError)):
        return True
    return False


def get_retry_decorator(max_attempts: int = 5):
    """Create retry decorator with exponential backoff."""
    return retry(
        reraise=True,
        stop=stop_after_attempt(max_attempts),
        wait=wait_exponential(multiplier=1, min=1, max=30),
        retry=retry_if_exception_type(
            (
                httpx.HTTPStatusError,
                httpx.TimeoutException,
                httpx.NetworkError,
                httpx.ConnectError,
            )
        ),
        before_sleep=before_sleep_log(logger, logging.WARNING),
        after=after_log(logger, logging.INFO),
    )
```

---

## 3. Этап 2: CSV Reader + Mapping Cache

### 3.1 `wb_stock_sync/services/csv_reader.py`

```python
import csv
import re
from pathlib import Path
from typing import Iterator
from wb_stock_sync.models.stock import (
    CSVRow,
    ValidatedStockRow,
    ProblematicRow,
    ValidationErrorReason,
)


BARCODE_PATTERN = re.compile(r"^\d{8,14}$")


class CSVReader:
    """Reads and validates stocks.csv with UTF-8, semicolon delimiter."""

    def __init__(self, csv_path: Path):
        self.csv_path = csv_path

    def read_rows(self) -> Iterator[CSVRow]:
        """Yield raw CSV rows (including invalid ones)."""
        if not self.csv_path.exists():
            raise FileNotFoundError(f"CSV file not found: {self.csv_path}")

        with self.csv_path.open("r", encoding="utf-8", newline="") as f:
            # Skip BOM if present
            first_char = f.read(1)
            if first_char != "﻿":
                f.seek(0)

            reader = csv.DictReader(f, delimiter=";")
            for i, row in enumerate(reader, start=1):
                yield CSVRow(
                    barcode=row.get("баркод", "").strip(),
                    stock_raw=row.get("остаток", "").strip(),
                    row_number=i,
                )

    def validate_row(
        self, row: CSVRow, mapping_cache: dict[str, list[int]]
    ) -> ValidatedStockRow | ProblematicRow:
        """Validate a single row. Returns ValidatedStockRow or ProblematicRow."""
        # Barcode format
        if not BARCODE_PATTERN.match(row.barcode):
            return ProblematicRow(
                row_number=row.row_number,
                barcode=row.barcode,
                stock_raw=row.stock_raw,
                reason=ValidationErrorReason.INVALID_BARCODE_FORMAT,
                details=f"Barcode '{row.barcode}' does not match 8-14 digits",
            )

        # Empty stock
        if not row.stock_raw:
            return ProblematicRow(
                row_number=row.row_number,
                barcode=row.barcode,
                stock_raw=row.stock_raw,
                reason=ValidationErrorReason.EMPTY_STOCK,
                details="Stock value is empty",
            )

        # Non-numeric (including "н/а", "12,5")
        stock_str = row.stock_raw.replace(",", ".")
        try:
            stock_float = float(stock_str)
        except ValueError:
            return ProblematicRow(
                row_number=row.row_number,
                barcode=row.barcode,
                stock_raw=row.stock_raw,
                reason=ValidationErrorReason.NON_NUMERIC_STOCK,
                details=f"Stock '{row.stock_raw}' is not a number",
            )

        # Fractional (e.g., 12.5)
        if stock_float != int(stock_float):
            return ProblematicRow(
                row_number=row.row_number,
                barcode=row.barcode,
                stock_raw=row.stock_raw,
                reason=ValidationErrorReason.FRACTIONAL_STOCK,
                details=f"Stock '{row.stock_raw}' is fractional",
            )

        stock = int(stock_float)

        # Negative
        if stock < 0:
            return ProblematicRow(
                row_number=row.row_number,
                barcode=row.barcode,
                stock_raw=row.stock_raw,
                reason=ValidationErrorReason.NEGATIVE_STOCK,
                details=f"Stock {stock} is negative",
            )

        # Exceeds WB API max
        if stock > 100_000:
            return ProblematicRow(
                row_number=row.row_number,
                barcode=row.barcode,
                stock_raw=row.stock_raw,
                reason=ValidationErrorReason.STOCK_EXCEEDS_MAX,
                details=f"Stock {stock} exceeds WB API maximum 100000",
            )

        # Mapping lookup
        chrt_ids = mapping_cache.get(row.barcode)
        if not chrt_ids:
            return ProblematicRow(
                row_number=row.row_number,
                barcode=row.barcode,
                stock_raw=row.stock_raw,
                reason=ValidationErrorReason.BARCODE_NOT_IN_MAPPING,
                details=f"Barcode '{row.barcode}' not found in mapping cache",
            )

        # Ambiguous mapping (one barcode -> multiple chrt_id)
        if len(chrt_ids) > 1:
            return ProblematicRow(
                row_number=row.row_number,
                barcode=row.barcode,
                stock_raw=row.stock_raw,
                reason=ValidationErrorReason.AMBIGUOUS_BARCODE,
                details=f"Barcode maps to multiple chrtIds: {chrt_ids}",
            )

        return ValidatedStockRow(
            barcode=row.barcode,
            stock=stock,
            row_number=row.row_number,
            chrt_id=chrt_ids[0],
        )

    def process_csv(
        self, mapping_cache: dict[str, list[int]]
    ) -> tuple[
        list[ValidatedStockRow],  # valid rows
        list[ProblematicRow],  # problematic rows
        int,  # total rows read
    ]:
        """Process entire CSV, return valid rows, problematic rows, total count."""
        seen: dict[str, tuple[int, int]] = {}  # barcode -> (row_number, stock)
        duplicates_conflict: set[str] = set()

        # First pass: collect and detect conflicting duplicates
        all_rows = list(self.read_rows())
        total = len(all_rows)

        for row in all_rows:
            if row.barcode in seen:
                prev_stock = seen[row.barcode][1]
                # Parse current stock for comparison
                try:
                    curr_stock = int(float(row.stock_raw.replace(",", ".")))
                except ValueError:
                    curr_stock = None
                if curr_stock is not None and curr_stock != prev_stock:
                    duplicates_conflict.add(row.barcode)
            else:
                try:
                    stock_val = int(float(row.stock_raw.replace(",", ".")))
                except ValueError:
                    stock_val = None
                if stock_val is not None:
                    seen[row.barcode] = (row.row_number, stock_val)

        # Second pass: validate
        valid_rows: list[ValidatedStockRow] = []
        problematic_rows: list[ProblematicRow] = []

        for row in all_rows:
            # Skip conflicting duplicates entirely
            if row.barcode in duplicates_conflict:
                problematic_rows.append(
                    ProblematicRow(
                        row_number=row.row_number,
                        barcode=row.barcode,
                        stock_raw=row.stock_raw,
                        reason=ValidationErrorReason.CONFLICTING_DUPLICATE,
                        details=f"Conflicting stock values for barcode {row.barcode}",
                    )
                )
                continue

            result = self.validate_row(row, mapping_cache)
            if isinstance(result, ValidatedStockRow):
                valid_rows.append(result)
            else:
                problematic_rows.append(result)

        return valid_rows, problematic_rows, total
```

### 3.2 `wb_stock_sync/services/mapping_cache.py`

```python
import time
from dataclasses import dataclass
from typing import Optional
import httpx

from wb_stock_sync.config import settings
from wb_stock_sync.storage.sqlite import SQLiteStorage
from wb_stock_sync.utils.logging import get_logger


logger = get_logger(__name__)


@dataclass
class MappingCache:
    """In-memory + SQLite cache for barcode -> chrtId mapping."""

    storage: SQLiteStorage
    _cache: dict[str, list[int]]
    _last_refresh: float = 0

    def __init__(self, storage: SQLiteStorage):
        self.storage = storage
        self._cache = storage.get_all_mappings()
        self._last_refresh = time.time()

    def get_chrt_ids(self, barcode: str) -> list[int]:
        """Get chrtIds for a barcode from cache."""
        return self._cache.get(barcode, [])

    def get_all(self) -> dict[str, list[int]]:
        """Get full cache copy."""
        return dict(self._cache)

    def is_stale(self, refresh_hours: int) -> bool:
        """Check if cache needs refresh."""
        return (time.time() - self._last_refresh) > (refresh_hours * 3600)

    async def refresh_from_wb(self, wb_client: "WBClient") -> bool:
        """Fetch full catalog from WB Content API and rebuild cache.
        Returns True on success, False on failure (keeps old cache)."""
        logger.info("Refreshing mapping cache from WB Content API")
        new_cache: dict[str, list[int]] = {}

        try:
            async for cards_batch in wb_client.fetch_all_cards():
                for card in cards_batch:
                    for size in card.get("sizes", []):
                        chrt_id = size.get("chrtID")
                        if not chrt_id:
                            continue
                        for sku in size.get("skus", []):
                            barcode = str(sku).strip()
                            if barcode:
                                new_cache.setdefault(barcode, []).append(chrt_id)

            # Only replace cache if fetch completed successfully
            self.storage.clear_mapping_cache()
            for barcode, chrt_ids in new_cache.items():
                self.storage.set_mapping(barcode, chrt_ids)

            self._cache = new_cache
            self._last_refresh = time.time()
            logger.info(f"Mapping cache refreshed: {len(new_cache)} barcodes")
            return True

        except Exception as e:
            logger.error(f"Failed to refresh mapping cache: {e}")
            return False

    def invalidate_chrt_id(self, chrt_id: int) -> None:
        """Remove specific chrt_id from cache (on 404)."""
        # Find and remove from in-memory cache
        for barcode, chrt_ids in self._cache.items():
            if chrt_id in chrt_ids:
                chrt_ids.remove(chrt_id)
                if not chrt_ids:
                    del self._cache[barcode]
                break
        # Remove from SQLite
        with self.storage._get_conn() as conn:
            conn.execute("DELETE FROM mapping_cache WHERE chrt_id = ?", (chrt_id,))
```

---

## 4. Этап 3: WB HTTP Client

### 4.1 `wb_stock_sync/services/wb_client.py`

```python
import httpx
import time
from typing import AsyncIterator
from wb_stock_sync.config import settings
from wb_stock_sync.utils.logging import get_logger, log_http_request, log_http_response
from wb_stock_sync.utils.retry import get_retry_decorator, is_retryable_error


logger = get_logger(__name__)


class RateLimiter:
    """Token bucket rate limiter based on WB API headers."""

    def __init__(self):
        self.remaining = 1000
        self.reset_time = 0
        self.limit = 1000

    def update_from_headers(self, headers: httpx.Headers) -> None:
        """Update limiter state from response headers."""
        if "X-Ratelimit-Remaining" in headers:
            self.remaining = int(headers["X-Ratelimit-Remaining"])
        if "X-Ratelimit-Limit" in headers:
            self.limit = int(headers["X-Ratelimit-Limit"])
        if "X-Ratelimit-Reset" in headers:
            self.reset_time = time.time() + int(headers["X-Ratelimit-Reset"])

    def wait_if_needed(self) -> float:
        """Return seconds to wait before next request."""
        if self.remaining <= 0:
            wait = max(0, self.reset_time - time.time())
            return wait + 0.1  # small buffer
        return 0


class WBClient:
    """Async HTTPX client for Wildberries API with rate limiting and retry."""

    def __init__(self):
        self.limiter = RateLimiter()
        self._client: httpx.AsyncClient | None = None

    async def __aenter__(self) -> "WBClient":
        self._client = httpx.AsyncClient(
            timeout=httpx.Timeout(30.0, connect=10.0),
            headers={
                "Authorization": f"Bearer {settings.wb_api_token}",
                "Content-Type": "application/json",
            },
        )
        return self

    async def __aexit__(self, *args) -> None:
        if self._client:
            await self._client.aclose()

    @property
    def client(self) -> httpx.AsyncClient:
        if not self._client:
            raise RuntimeError("WBClient not initialized. Use async context manager.")
        return self._client

    async def _request_with_retry(
        self,
        method: str,
        url: str,
        max_retries: int = 5,
        **kwargs,
    ) -> httpx.Response:
        """Execute request with rate limiting and retry logic."""
        retry_decorator = get_retry_decorator(max_retries)

        @retry_decorator
        async def _do_request() -> httpx.Response:
            # Rate limit wait
            wait = self.limiter.wait_if_needed()
            if wait > 0:
                logger.warning(f"Rate limit near exhausted, waiting {wait:.1f}s")
                import asyncio

                await asyncio.sleep(wait)

            log_http_request(logger, method, url)
            response = await self.client.request(method, url, **kwargs)

            self.limiter.update_from_headers(response.headers)
            log_http_response(logger, response.status_code, url=url)

            # Handle 429 with Retry-After header
            if response.status_code == 429:
                retry_after = response.headers.get("X-Ratelimit-Retry")
                if retry_after:
                    wait_ms = int(retry_after)
                    logger.warning(f"429 received, waiting {wait_ms}ms per header")
                    import asyncio

                    await asyncio.sleep(wait_ms / 1000)
                response.raise_for_status()  # Will trigger retry

            # 4XX (except 429) - don't retry, raise immediately
            if 400 <= response.status_code < 500 and response.status_code != 429:
                logger.error(f"Permanent error {response.status_code}: {response.text}")
                response.raise_for_status()

            # 5xx - will be retried by tenacity
            response.raise_for_status()
            return response

        return await _do_request()

    # API Methods
    async def get_warehouses(self) -> list[dict]:
        """GET /api/v3/warehouses"""
        response = await self._request_with_retry(
            "GET",
            f"{settings.wb_marketplace_url}/api/v3/warehouses",
        )
        return response.json()

    async def fetch_all_cards(self) -> AsyncIterator[list[dict]]:
        """POST /content/v2/get/cards/list with pagination.
        Yields batches of cards (up to 100 per request)."""
        cursor: dict | None = None
        limit = 100

        while True:
            payload = {"limit": limit}
            if cursor:
                payload["cursor"] = cursor

            response = await self._request_with_retry(
                "POST",
                f"{settings.wb_content_url}/content/v2/get/cards/list",
                json=payload,
            )
            data = response.json()
            cards = data.get("cards", [])
            yield cards

            total = data.get("total", 0)
            if total < limit:
                break

            # Next cursor
            if cards:
                last_card = cards[-1]
                cursor = {
                    "updatedAt": last_card.get("updatedAt"),
                    "nmID": last_card.get("nmID"),
                }
            else:
                break

    async def update_stocks(self, warehouse_id: int, stocks: list[dict]) -> httpx.Response:
        """PUT /api/v3/stocks/{warehouseId} - batch update up to 1000 items."""
        payload = {"stocks": stocks}
        return await self._request_with_retry(
            "PUT",
            f"{settings.wb_marketplace_url}/api/v3/stocks/{warehouse_id}",
            json=payload,
        )

    async def verify_stocks(self, warehouse_id: int, chrt_ids: list[int]) -> dict[int, int]:
        """POST /api/v3/stocks/{warehouseId} - verify actual stocks.
        Returns dict[chrt_id] -> actual_amount."""
        payload = {"chrtIds": chrt_ids}
        response = await self._request_with_retry(
            "POST",
            f"{settings.wb_marketplace_url}/api/v3/stocks/{warehouse_id}",
            json=payload,
        )
        data = response.json()
        # Expected format: {"stocks": [{"chrtId": 123, "amount": 10}, ...]}
        result = {}
        for item in data.get("stocks", []):
            result[item["chrtId"]] = item["amount"]
        return result
```

---

## 5. Этап 4: Sync Engine

### 5.1 `wb_stock_sync/services/sync_engine.py`

```python
import time
from datetime import datetime
from typing import Optional
from collections import defaultdict

from wb_stock_sync.config import settings
from wb_stock_sync.models.stock import (
    ValidatedStockRow,
    ProblematicRow,
    StockBatch,
    StockUpdate,
    VerificationRequest,
    VerificationResult,
    SyncCycleResult,
    ValidationErrorReason,
)
from wb_stock_sync.services.csv_reader import CSVReader
from wb_stock_sync.services.mapping_cache import MappingCache
from wb_stock_sync.services.wb_client import WBClient
from wb_stock_sync.storage.sqlite import SQLiteStorage
from wb_stock_sync.utils.logging import get_logger


logger = get_logger(__name__)


class SyncEngine:
    """Orchestrates the full synchronization cycle."""

    def __init__(
        self,
        csv_reader: CSVReader,
        mapping_cache: MappingCache,
        wb_client: WBClient,
        storage: SQLiteStorage,
    ):
        self.csv_reader = csv_reader
        self.mapping_cache = mapping_cache
        self.wb_client = wb_client
        self.storage = storage
        self._missing_file_timer_sec: Optional[int] = None
        self._last_successful_sync: Optional[datetime] = None

    async def run_cycle(self) -> SyncCycleResult:
        """Execute one full synchronization cycle."""
        started_at = datetime.utcnow()
        sync_id = self.storage.create_sync_record(started_at.isoformat())

        rows_read = 0
        rows_valid = 0
        rows_updated = 0
        rows_verified = 0
        rows_skipped = 0
        rows_failed = 0
        mismatches: list[VerificationResult] = []
        all_errors: list[ProblematicRow] = []

        try:
            # 1. Check/refresh mapping cache
            if self.mapping_cache.is_stale(settings.mapping_cache_refresh_hours):
                success = await self.mapping_cache.refresh_from_wb(self.wb_client)
                if not success and not self.mapping_cache.get_all():
                    # No valid cache and refresh failed
                    raise RuntimeError("Mapping cache refresh failed and no valid cache exists")

            # 2. Read and validate CSV
            mapping = self.mapping_cache.get_all()
            valid_rows, problematic_rows, rows_read = self.csv_reader.process_csv(mapping)

            rows_valid = len(valid_rows)
            rows_skipped = len(problematic_rows)
            all_errors.extend(problematic_rows)

            # Store problematic rows in DB
            for prob in problematic_rows:
                self.storage.add_problematic_row(
                    sync_id,
                    prob.row_number,
                    prob.barcode,
                    prob.stock_raw,
                    prob.reason.value,
                    prob.details,
                )

            # 3. Handle missing/empty file logic
            if rows_read == 0:
                return await self._handle_empty_file(
                    sync_id, started_at, rows_read, rows_valid, rows_skipped, all_errors
                )

            # 4. Build batches (dedupe by chrt_id)
            batches = self._build_batches(valid_rows)

            # 5. Send updates
            send_errors = await self._send_batches(batches, sync_id)
            rows_failed += len(send_errors)
            all_errors.extend(send_errors)
            rows_updated = rows_valid - rows_failed

            # 6. Verify
            if rows_updated > 0:
                verify_errors, verify_mismatches = await self._verify_stocks(valid_rows, sync_id)
                rows_failed += len(verify_errors)
                all_errors.extend(verify_errors)
                mismatches.extend(verify_mismatches)
                rows_verified = rows_updated - len(verify_errors)

            # 7. Determine overall status
            if rows_failed == 0:
                status = "success"
            elif rows_updated > 0:
                status = "partial"
            else:
                status = "failed"

            # 8. Reset missing file timer
            self._missing_file_timer_sec = None

        except FileNotFoundError:
            return await self._handle_missing_file(
                sync_id, started_at, rows_read, rows_valid, rows_skipped, all_errors
            )
        except Exception as e:
            logger.exception(f"Sync cycle failed: {e}")
            self.storage.add_error(sync_id, "read", str(e))
            status = "failed"
            rows_failed = rows_valid

        finished_at = datetime.utcnow()

        # Calculate timer remaining
        timer_remaining = None
        if self._missing_file_timer_sec:
            elapsed = int((finished_at - started_at).total_seconds())
            timer_remaining = max(0, self._missing_file_timer_sec - elapsed)

        self.storage.finish_sync_record(
            sync_id=sync_id,
            finished_at=finished_at.isoformat(),
            status=status,
            rows_read=rows_read,
            rows_valid=rows_valid,
            rows_updated=rows_updated,
            rows_verified=rows_verified,
            rows_skipped=rows_skipped,
            rows_failed=rows_failed,
            missing_file_timer_active=self._missing_file_timer_sec is not None,
            missing_file_timer_remaining_sec=timer_remaining,
        )

        if status == "success":
            self._last_successful_sync = finished_at

        return SyncCycleResult(
            started_at=started_at,
            finished_at=finished_at,
            rows_read=rows_read,
            rows_valid=rows_valid,
            rows_updated=rows_updated,
            rows_verified=rows_verified,
            rows_skipped=rows_skipped,
            rows_failed=rows_failed,
            mismatches=mismatches,
            errors=all_errors,
            missing_file_timer_active=self._missing_file_timer_sec is not None,
            missing_file_timer_remaining_sec=timer_remaining,
            status=status,
        )

    def _build_batches(self, valid_rows: list[ValidatedStockRow]) -> list[StockBatch]:
        """Build batches of max 1000 items, dedupe by chrt_id (keep last)."""
        chrt_id_to_row: dict[int, ValidatedStockRow] = {}
        for row in valid_rows:
            if row.chrt_id:
                chrt_id_to_row[row.chrt_id] = row

        items = [
            StockUpdate(chrt_id=chrt_id, amount=row.stock)
            for chrt_id, row in chrt_id_to_row.items()
        ]

        batches = []
        for i in range(0, len(items), 1000):
            batches.append(StockBatch(stocks=items[i : i + 1000]))
        return batches

    async def _send_batches(
        self,
        batches: list[StockBatch],
        sync_id: int,
    ) -> list[ProblematicRow]:
        """Send all batches, handle batch splitting on 400 per-item errors."""
        errors: list[ProblematicRow] = []

        for batch in batches:
            try:
                response = await self.wb_client.update_stocks(
                    settings.wb_warehouse_id,
                    [s.model_dump() for s in batch.stocks],
                )
                if response.status_code != 204:
                    logger.warning(f"Unexpected status {response.status_code}: {response.text}")

            except httpx.HTTPStatusError as e:
                if e.response.status_code == 400:
                    # Try to split batch and retry individual items
                    split_errors = await self._handle_batch_400(batch, sync_id)
                    errors.extend(split_errors)
                else:
                    # Permanent error for whole batch
                    for item in batch.stocks:
                        errors.append(
                            ProblematicRow(
                                row_number=0,
                                barcode="",
                                stock_raw=str(item.amount),
                                reason=ValidationErrorReason.NON_NUMERIC_STOCK,  # reuse
                                details=f"Batch send failed: {e.response.status_code} {e.response.text}",
                            )
                        )
                    self.storage.add_error(sync_id, "send", f"Batch failed: {e}")
            except Exception as e:
                logger.exception(f"Batch send error: {e}")
                for item in batch.stocks:
                    errors.append(
                        ProblematicRow(
                            row_number=0,
                            barcode="",
                            stock_raw=str(item.amount),
                            reason=ValidationErrorReason.NON_NUMERIC_STOCK,
                            details=f"Batch send error: {e}",
                        )
                    )

        return errors

    async def _handle_batch_400(
        self,
        batch: StockBatch,
        sync_id: int,
    ) -> list[ProblematicRow]:
        """Split batch and retry items individually on 400."""
        errors: list[ProblematicRow] = []
        # Since WB 400 detail level is unknown (open question),
        # we retry each item individually
        for item in batch.stocks:
            try:
                await self.wb_client.update_stocks(
                    settings.wb_warehouse_id,
                    [item.model_dump()],
                )
            except httpx.HTTPStatusError as e:
                errors.append(
                    ProblematicRow(
                        row_number=0,
                        barcode="",
                        stock_raw=str(item.amount),
                        reason=ValidationErrorReason.NON_NUMERIC_STOCK,
                        details=f"Item {item.chrt_id} failed: {e.response.status_code}",
                    )
                )
                self.storage.add_error(
                    sync_id, "send", f"Item {item.chrt_id} failed", chrt_id=item.chrt_id
                )
            except Exception as e:
                errors.append(
                    ProblematicRow(
                        row_number=0,
                        barcode="",
                        stock_raw=str(item.amount),
                        reason=ValidationErrorReason.NON_NUMERIC_STOCK,
                        details=f"Item {item.chrt_id} error: {e}",
                    )
                )
        return errors

    async def _verify_stocks(
        self,
        valid_rows: list[ValidatedStockRow],
        sync_id: int,
    ) -> tuple[list[ProblematicRow], list[VerificationResult]]:
        """Verify actual stocks after update."""
        errors: list[ProblematicRow] = []
        mismatches: list[VerificationResult] = []

        # Group by chrt_id (already deduped)
        expected: dict[int, int] = {}
        for row in valid_rows:
            if row.chrt_id:
                expected[row.chrt_id] = row.stock

        chrt_ids = list(expected.keys())
        # Verify in batches of 1000
        for i in range(0, len(chrt_ids), 1000):
            batch_ids = chrt_ids[i : i + 1000]
            try:
                actual = await self.wb_client.verify_stocks(settings.wb_warehouse_id, batch_ids)
                for chrt_id in batch_ids:
                    exp = expected[chrt_id]
                    act = actual.get(chrt_id, 0)
                    matched = exp == act
                    vr = VerificationResult(
                        chrt_id=chrt_id,
                        expected=exp,
                        actual=act,
                        matched=matched,
                    )
                    if not matched:
                        mismatches.append(vr)
                        errors.append(
                            ProblematicRow(
                                row_number=0,
                                barcode="",
                                stock_raw=str(exp),
                                reason=ValidationErrorReason.NON_NUMERIC_STOCK,
                                details=f"Verification mismatch chrtId {chrt_id}: expected {exp}, got {act}",
                            )
                        )
                        self.storage.add_error(
                            sync_id,
                            "verification",
                            f"Mismatch chrtId {chrt_id}: expected {exp}, got {act}",
                        )
            except Exception as e:
                logger.exception(f"Verification batch failed: {e}")
                for chrt_id in batch_ids:
                    errors.append(
                        ProblematicRow(
                            row_number=0,
                            barcode="",
                            stock_raw=str(expected[chrt_id]),
                            reason=ValidationErrorReason.NON_NUMERIC_STOCK,
                            details=f"Verification error: {e}",
                        )
                    )

        return errors, mismatches

    async def _handle_empty_file(
        self,
        sync_id: int,
        started_at: datetime,
        rows_read: int,
        rows_valid: int,
        rows_skipped: int,
        errors: list[ProblematicRow],
    ) -> SyncCycleResult:
        """Handle empty file (header only or 0 bytes)."""
        if self._missing_file_timer_sec is None:
            self._missing_file_timer_sec = settings.missing_file_grace_period_minutes * 60
            logger.warning(f"Empty file, starting grace timer: {self._missing_file_timer_sec}s")

        # Timer not expired yet - skip cycle
        if self._missing_file_timer_sec > 0:
            finished_at = datetime.utcnow()
            return SyncCycleResult(
                started_at=started_at,
                finished_at=finished_at,
                rows_read=rows_read,
                rows_valid=rows_valid,
                rows_updated=0,
                rows_verified=0,
                rows_skipped=rows_skipped,
                rows_failed=0,
                mismatches=[],
                errors=errors,
                missing_file_timer_active=True,
                missing_file_timer_remaining_sec=self._missing_file_timer_sec,
                status="partial",
            )

        # Timer expired - zero out stocks (BULK ZERO-OUT - OPEN QUESTION)
        logger.warning("Grace period expired, zeroing out stocks")
        # TODO: Implement bulk zero-out once scope is agreed
        # For now, skip zero-out and log
        self.storage.add_error(sync_id, "read", "Bulk zero-out not implemented (open question)")

        finished_at = datetime.utcnow()
        return SyncCycleResult(
            started_at=started_at,
            finished_at=finished_at,
            rows_read=rows_read,
            rows_valid=rows_valid,
            rows_updated=0,
            rows_verified=0,
            rows_skipped=rows_skipped,
            rows_failed=0,
            mismatches=[],
            errors=errors,
            missing_file_timer_active=False,
            missing_file_timer_remaining_sec=0,
            status="partial",
        )

    async def _handle_missing_file(
        self,
        sync_id: int,
        started_at: datetime,
        rows_read: int,
        rows_valid: int,
        rows_skipped: int,
        errors: list[ProblematicRow],
    ) -> SyncCycleResult:
        """Handle missing file (FileNotFoundError)."""
        # Same logic as empty file
        return await self._handle_empty_file(
            sync_id, started_at, rows_read, rows_valid, rows_skipped, errors
        )
```

---

## 6. Этап 5: Status Service + Web UI

### 6.1 `wb_stock_sync/services/status_service.py`

```python
from datetime import datetime
from typing import Optional
from wb_stock_sync.models.status import ServiceStatus
from wb_stock_sync.models.stock import ProblematicRow, VerificationResult, ValidationErrorReason
from wb_stock_sync.storage.sqlite import SQLiteStorage
from wb_stock_sync.config import settings


class StatusService:
    """Aggregates data for status page."""

    def __init__(self, storage: SQLiteStorage, sync_engine: "SyncEngine"):
        self.storage = storage
        self.sync_engine = sync_engine

    def get_status(self) -> ServiceStatus:
        last_sync = self.storage.get_last_sync()
        if not last_sync:
            return ServiceStatus(service_running=True)

        # Get problematic rows
        prob_rows_db = self.storage.get_problematic_rows(last_sync["id"])
        problematic_rows = []
        for row in prob_rows_db:
            problematic_rows.append(
                ProblematicRow(
                    row_number=row["row_number"],
                    barcode=row["barcode"],
                    stock_raw=row["stock_raw"] or "",
                    reason=ValidationErrorReason(row["reason"]),
                    details=row["details"] or "",
                )
            )

        # Get verification mismatches from sync_errors
        verify_errors = self.storage.get_errors_for_sync(last_sync["id"])
        mismatches = []
        for err in verify_errors:
            if err["error_type"] == "verification":
                # Parse mismatch from message (simplified)
                mismatches.append(
                    VerificationResult(
                        chrt_id=err["chrt_id"] or 0,
                        expected=0,
                        actual=0,
                        matched=False,
                    )
                )

        timer_remaining = last_sync["missing_file_timer_remaining_sec"]
        if timer_remaining and timer_remaining > 0:
            timer_active = True
        else:
            timer_active = False
            timer_remaining = None

        return ServiceStatus(
            service_running=True,
            last_cycle_started_at=datetime.fromisoformat(last_sync["started_at"])
            if last_sync["started_at"]
            else None,
            last_cycle_finished_at=datetime.fromisoformat(last_sync["finished_at"])
            if last_sync["finished_at"]
            else None,
            last_successful_sync_at=self.sync_engine._last_successful_sync,
            rows_read=last_sync["rows_read"],
            rows_updated=last_sync["rows_updated"],
            rows_verified=last_sync["rows_verified"],
            rows_skipped=last_sync["rows_skipped"],
            rows_failed=last_sync["rows_failed"],
            problematic_rows=problematic_rows,
            verification_mismatches=mismatches,
            missing_file_timer_active=timer_active,
            missing_file_timer_remaining_sec=timer_remaining,
        )
```

### 6.2 `wb_stock_sync/web/routes.py`

```python
from contextlib import asynccontextmanager
from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.templating import Jinja2Templates
from pathlib import Path

from wb_stock_sync.config import settings
from wb_stock_sync.services.status_service import StatusService
from wb_stock_sync.services.sync_engine import SyncEngine
from wb_stock_sync.services.csv_reader import CSVReader
from wb_stock_sync.services.mapping_cache import MappingCache
from wb_stock_sync.services.wb_client import WBClient
from wb_stock_sync.storage.sqlite import SQLiteStorage
from wb_stock_sync.utils.logging import setup_logging, get_logger


logger = get_logger(__name__)

# Global instances (initialized in lifespan)
sync_engine: SyncEngine | None = None
status_service: StatusService | None = None
templates = Jinja2Templates(directory=Path(__file__).parent / "templates")


@asynccontextmanager
async def lifespan(app: FastAPI):
    global sync_engine, status_service
    # Setup logging
    setup_logging(settings.log_path, settings.log_level)

    # Initialize components
    storage = SQLiteStorage(Path("./wb_sync.db"))
    csv_reader = CSVReader(settings.stocks_csv_path)
    mapping_cache = MappingCache(storage)
    wb_client = WBClient()

    async with wb_client:
        sync_engine = SyncEngine(csv_reader, mapping_cache, wb_client, storage)
        status_service = StatusService(storage, sync_engine)

        # Start background sync loop
        import asyncio

        sync_task = asyncio.create_task(run_sync_loop())

        yield

        sync_task.cancel()
        try:
            await sync_task
        except asyncio.CancelledError:
            pass


async def run_sync_loop():
    """Background task running sync cycle every minute with drift correction."""
    import asyncio

    interval = settings.sync_interval_seconds
    next_run = 0

    while True:
        try:
            now = asyncio.get_event_loop().time()
            if now >= next_run:
                start = now
                logger.info("Starting sync cycle")
                await sync_engine.run_cycle()
                elapsed = asyncio.get_event_loop().time() - start
                next_run = start + interval
                # Drift correction: if cycle took longer than interval, run immediately next
                if elapsed > interval:
                    next_run = asyncio.get_event_loop().time()
            await asyncio.sleep(1)
        except asyncio.CancelledError:
            break
        except Exception:
            logger.exception("Sync loop error")
            await asyncio.sleep(5)


app = FastAPI(title="WB Stock Sync", lifespan=lifespan)


@app.get("/", response_class=HTMLResponse)
async def status_page(request: Request):
    """Status page with all required fields."""
    status = status_service.get_status()
    return templates.TemplateResponse("status.html", {"request": request, "status": status})


@app.get("/health")
async def health_check():
    """Health check endpoint."""
    return {"status": "ok"}


@app.get("/status-json")
async def status_json():
    """Status as JSON for programmatic access."""
    status = status_service.get_status()
    return JSONResponse(status.model_dump(mode="json"))
```

### 6.3 `wb_stock_sync/web/templates/status.html`

```html
<!DOCTYPE html>
<html lang="ru">
<head>
    <meta charset="UTF-8">
    <meta name="viewport" content="width=device-width, initial-scale=1.0">
    <title>WB Stock Sync - Статус</title>
    <style>
        body { font-family: system-ui, sans-serif; max-width: 1200px; margin: 2rem auto; padding: 0 1rem; }
        .card { border: 1px solid #ddd; border-radius: 8px; padding: 1.5rem; margin-bottom: 1rem; }
        .grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(200px, 1fr)); gap: 1rem; }
        .stat { background: #f5f5f5; padding: 1rem; border-radius: 4px; }
        .stat-label { font-size: 0.875rem; color: #666; }
        .stat-value { font-size: 1.5rem; font-weight: bold; }
        .success { color: #2e7d32; }
        .warning { color: #ed6c02; }
        .error { color: #c62828; }
        table { width: 100%; border-collapse: collapse; margin-top: 1rem; }
        th, td { padding: 0.5rem; text-align: left; border-bottom: 1px solid #eee; }
        th { background: #f5f5f5; font-weight: 600; }
        .timestamp { font-family: monospace; font-size: 0.875rem; }
        .badge { display: inline-block; padding: 0.25rem 0.5rem; border-radius: 4px; font-size: 0.75rem; }
        .badge-success { background: #e8f5e9; color: #2e7d32; }
        .badge-partial { background: #fff3e0; color: #ed6c02; }
        .badge-failed { background: #fdeaea; color: #c62828; }
        .badge-running { background: #e3f2fd; color: #1565c0; }
        h1 { margin-bottom: 0.5rem; }
        h2 { margin-top: 2rem; margin-bottom: 1rem; }
    </style>
</head>
<body>
    <h1>WB Stock Sync — Статус сервиса</h1>

    <div class="card">
        <div class="grid">
            <div class="stat">
                <div class="stat-label">Статус сервиса</div>
                <div class="stat-value">
                    <span class="badge badge-running">Запущен</span>
                </div>
            </div>
            <div class="stat">
                <div class="stat-label">Последний цикл стартовал</div>
                <div class="stat-value timestamp">
                    {{ status.last_cycle_started_at.strftime('%Y-%m-%d %H:%M:%S') if status.last_cycle_started_at else '—' }}
                </div>
            </div>
            <div class="stat">
                <div class="stat-label">Последний цикл завершился</div>
                <div class="stat-value timestamp">
                    {{ status.last_cycle_finished_at.strftime('%Y-%m-%d %H:%M:%S') if status.last_cycle_finished_at else '—' }}
                </div>
            </div>
            <div class="stat">
                <div class="stat-label">Последняя успешная синхронизация</div>
                <div class="stat-value timestamp">
                    {{ status.last_successful_sync_at.strftime('%Y-%m-%d %H:%M:%S') if status.last_successful_sync_at else '—' }}
                </div>
            </div>
        </div>
    </div>

    <div class="card">
        <h2>Счётчики последнего прохода</h2>
        <div class="grid">
            <div class="stat">
                <div class="stat-label">Строк прочитано</div>
                <div class="stat-value">{{ status.rows_read }}</div>
            </div>
            <div class="stat">
                <div class="stat-label">Обновлено и верифицировано</div>
                <div class="stat-value success">{{ status.rows_verified }}</div>
            </div>
            <div class="stat">
                <div class="stat-label">Пропущено (невалидные)</div>
                <div class="stat-value warning">{{ status.rows_skipped }}</div>
            </div>
            <div class="stat">
                <div class="stat-label">Ошибок отправки</div>
                <div class="stat-value error">{{ status.rows_failed }}</div>
            </div>
        </div>
    </div>

    {% if status.missing_file_timer_active %}
    <div class="card" style="border-color: #ed6c02;">
        <h2 style="color: #ed6c02;">⚠ Таймер отсутствия файла активен</h2>
        <p>Остаток времени до обнуления: <strong>{{ status.missing_file_timer_remaining_sec }} сек</strong></p>
    </div>
    {% endif %}

    {% if status.problematic_rows %}
    <div class="card">
        <h2>Проблемные позиции ({{ status.problematic_rows|length }})</h2>
        <table>
            <thead>
                <tr>
                    <th>№ строки</th>
                    <th>Баркод</th>
                    <th>Остаток в CSV</th>
                    <th>Причина</th>
                    <th>Детали</th>
                </tr>
            </thead>
            <tbody>
                {% for row in status.problematic_rows %}
                <tr>
                    <td>{{ row.row_number }}</td>
                    <td>{{ row.barcode }}</td>
                    <td>{{ row.stock_raw }}</td>
                    <td><span class="badge badge-failed">{{ row.reason.value }}</span></td>
                    <td>{{ row.details }}</td>
                </tr>
                {% endfor %}
            </tbody>
        </table>
    </div>
    {% endif %}

    {% if status.verification_mismatches %}
    <div class="card">
        <h2>Расхождения верификации ({{ status.verification_mismatches|length }})</h2>
        <table>
            <thead>
                <tr>
                    <th>chrtId</th>
                    <th>Ожидалось</th>
                    <th>Фактически</th>
                    <th>Статус</th>
                </tr>
            </thead>
            <tbody>
                {% for m in status.verification_mismatches %}
                <tr>
                    <td>{{ m.chrt_id }}</td>
                    <td>{{ m.expected }}</td>
                    <td>{{ m.actual }}</td>
                    <td><span class="badge badge-failed">Не совпадает</span></td>
                </tr>
                {% endfor %}
            </tbody>
        </table>
    </div>
    {% endif %}
</body>
</html>
```

---

## 7. Этап 6: Main Entry Point

### 7.1 `wb_stock_sync/main.py`

```python
import asyncio
import signal
import sys
from pathlib import Path

from wb_stock_sync.config import settings
from wb_stock_sync.web.routes import app
import uvicorn


def main():
    """Entry point: run FastAPI server + background sync loop."""
    # Ensure log directory exists
    settings.log_path.parent.mkdir(parents=True, exist_ok=True)

    # Run uvicorn with the app
    uvicorn.run(
        "wb_stock_sync.web.routes:app",
        host=settings.status_host,
        port=settings.status_port,
        log_level=settings.log_level.lower(),
        reload=False,
    )


if __name__ == "__main__":
    main()
```

### 7.2 `run.bat`

```bat
@echo off
chcp 65001 >nul
echo Starting wb-stock-sync...
python -m wb_stock_sync
pause
```

### 7.3 `.env.example`

```env
# Wildberries API
WB_API_TOKEN=your_token_here
WB_MARKETPLACE_URL=https://marketplace-api-sandbox.wildberries.ru
WB_CONTENT_URL=https://content-api-sandbox.wildberries.ru
WB_COMMON_URL=https://common-api.wildberries.ru
WB_WAREHOUSE_ID=12345

# File & Sync
STOCKS_CSV_PATH=./stocks.csv
SYNC_INTERVAL_SECONDS=60
MISSING_FILE_GRACE_PERIOD_MINUTES=5

# Status page
STATUS_PORT=8080
STATUS_HOST=127.0.0.1

# Logging
LOG_PATH=./sync.log
LOG_LEVEL=INFO

# Cache
MAPPING_CACHE_REFRESH_HOURS=1

# Diagnostics
MAX_DIAGNOSTIC_REQUESTS_PER_CYCLE=10
```

### 7.4 `.gitignore`

```
# Environment
.env
.env.local

# Python
__pycache__/
*.py[cod]
*$py.class
.pytest_cache/
.coverage
htmlcov/
.mypy_cache/
.ruff_cache/

# Database
*.db
*.sqlite
*.sqlite3

# Logs
*.log
sync.log

# OS
.DS_Store
Thumbs.db

# IDE
.vscode/
.idea/
*.swp
*.swo

# Distribution
dist/
build/
*.egg-info/
```

---

## 8. Тесты (TDD — пишутся ПЕРЕД реализацией)

### 8.1 `tests/conftest.py`

```python
import pytest
import asyncio
from pathlib import Path
from wb_stock_sync.config import Settings
from wb_stock_sync.storage.sqlite import SQLiteStorage
from wb_stock_sync.models.stock import *


@pytest.fixture
def temp_db(tmp_path):
    return SQLiteStorage(tmp_path / "test.db")


@pytest.fixture
def sample_csv(tmp_path):
    csv_path = tmp_path / "stocks.csv"
    csv_path.write_text(
        "баркод;остаток\r\n"
        "2015441575701;10\r\n"
        "2007199835046;12,5\r\n"
        "2031694743087;н/а\r\n"
        "2047063555298;\r\n"
        "2055611992693;-1\r\n"
        "2003477364161;250\r\n",
        encoding="utf-8",
    )
    return csv_path


@pytest.fixture
def event_loop():
    loop = asyncio.new_event_loop()
    yield loop
    loop.close()
```

### 8.2 `tests/unit/test_config.py`

```python
import pytest
from pathlib import Path
from wb_stock_sync.config import Settings


def test_config_loads_from_env(monkeypatch, tmp_path):
    monkeypatch.setenv("WB_API_TOKEN", "test_token")
    monkeypatch.setenv("WB_WAREHOUSE_ID", "12345")
    monkeypatch.setenv("STOCKS_CSV_PATH", str(tmp_path / "stocks.csv"))

    settings = Settings()
    assert settings.wb_api_token == "test_token"
    assert settings.wb_warehouse_id == 12345
    assert settings.stocks_csv_path == tmp_path / "stocks.csv"


def test_config_validates_interval(monkeypatch):
    monkeypatch.setenv("WB_API_TOKEN", "t")
    monkeypatch.setenv("WB_WAREHOUSE_ID", "1")
    monkeypatch.setenv("SYNC_INTERVAL_SECONDS", "5")  # too low

    with pytest.raises(Exception):
        Settings()
```

### 8.3 `tests/unit/test_csv_validation.py`

```python
import pytest
from pathlib import Path
from wb_stock_sync.services.csv_reader import CSVReader, BARCODE_PATTERN
from wb_stock_sync.models.stock import ValidationErrorReason


@pytest.fixture
def reader(tmp_path):
    csv_path = tmp_path / "stocks.csv"
    csv_path.write_text("баркод;остаток\r\n2015441575701;10\r\n", encoding="utf-8")
    return CSVReader(csv_path)


def test_barcode_pattern_valid():
    assert BARCODE_PATTERN.match("12345678")
    assert BARCODE_PATTERN.match("12345678901234")
    assert not BARCODE_PATTERN.match("1234567")  # too short
    assert not BARCODE_PATTERN.match("123456789012345")  # too long
    assert not BARCODE_PATTERN.match("abc12345")  # non-digits


def test_validate_valid_row(reader):
    mapping = {"2015441575701": [12345]}
    row = reader.validate_row(
        type("Row", (), {"barcode": "2015441575701", "stock_raw": "10", "row_number": 1})(),
        mapping,
    )
    assert row.barcode == "2015441575701"
    assert row.stock == 10
    assert row.chrt_id == 12345


@pytest.mark.parametrize(
    "stock_raw,reason",
    [
        ("", ValidationErrorReason.EMPTY_STOCK),
        ("н/а", ValidationErrorReason.NON_NUMERIC_STOCK),
        ("12,5", ValidationErrorReason.FRACTIONAL_STOCK),
        ("-1", ValidationErrorReason.NEGATIVE_STOCK),
        ("100001", ValidationErrorReason.STOCK_EXCEEDS_MAX),
        ("abc", ValidationErrorReason.NON_NUMERIC_STOCK),
    ],
)
def test_validate_invalid_stocks(reader, stock_raw, reason):
    mapping = {"2015441575701": [12345]}

    class Row:
        barcode = "2015441575701"
        stock_raw = stock_raw
        row_number = 1

    result = reader.validate_row(Row(), mapping)
    assert result.reason == reason


def test_validate_barcode_not_in_mapping(reader):
    mapping = {}

    class Row:
        barcode = "9999999999999"
        stock_raw = "10"
        row_number = 1

    result = reader.validate_row(Row(), mapping)
    assert result.reason == ValidationErrorReason.BARCODE_NOT_IN_MAPPING


def test_validate_ambiguous_barcode(reader):
    mapping = {"2015441575701": [111, 222]}

    class Row:
        barcode = "2015441575701"
        stock_raw = "10"
        row_number = 1

    result = reader.validate_row(Row(), mapping)
    assert result.reason == ValidationErrorReason.AMBIGUOUS_BARCODE
```

### 8.4 `tests/unit/test_mapping_collisions.py`

```python
import pytest
from wb_stock_sync.services.csv_reader import CSVReader
from wb_stock_sync.models.stock import ValidationErrorReason
from pathlib import Path


def test_conflicting_duplicates_both_skipped(tmp_path):
    csv_path = tmp_path / "stocks.csv"
    csv_path.write_text(
        "баркод;остаток\r\n2015441575701;0\r\n2015441575701;40\r\n",
        encoding="utf-8",
    )
    reader = CSVReader(csv_path)
    mapping = {"2015441575701": [12345]}

    valid, problematic, total = reader.process_csv(mapping)

    assert total == 2
    assert len(valid) == 0
    assert len(problematic) == 2
    assert all(p.reason == ValidationErrorReason.CONFLICTING_DUPLICATE for p in problematic)


def test_non_conflicting_duplicates_deduped(tmp_path):
    csv_path = tmp_path / "stocks.csv"
    csv_path.write_text(
        "баркод;остаток\r\n2015441575701;10\r\n2015441575701;10\r\n",
        encoding="utf-8",
    )
    reader = CSVReader(csv_path)
    mapping = {"2015441575701": [12345]}

    valid, problematic, total = reader.process_csv(mapping)

    assert total == 2
    assert len(valid) == 1  # deduped
    assert len(problematic) == 0
    assert valid[0].stock == 10
```

### 8.5 `tests/unit/test_retry_logic.py`

```python
import pytest
import httpx
from wb_stock_sync.utils.retry import is_retryable_error, get_retry_decorator


def test_is_retryable_429():
    response = httpx.Response(429, request=httpx.Request("GET", "/"))
    exc = httpx.HTTPStatusError("429", request=response.request, response=response)
    assert is_retryable_error(exc) is True


def test_is_retryable_500():
    response = httpx.Response(500, request=httpx.Request("GET", "/"))
    exc = httpx.HTTPStatusError("500", request=response.request, response=response)
    assert is_retryable_error(exc) is True


def test_is_retryable_400_not_retryable():
    response = httpx.Response(400, request=httpx.Request("GET", "/"))
    exc = httpx.HTTPStatusError("400", request=response.request, response=response)
    assert is_retryable_error(exc) is False


def test_is_retryable_401_not_retryable():
    response = httpx.Response(401, request=httpx.Request("GET", "/"))
    exc = httpx.HTTPStatusError("401", request=response.request, response=response)
    assert is_retryable_error(exc) is False


def test_is_retryable_timeout():
    exc = httpx.TimeoutException("timeout")
    assert is_retryable_error(exc) is True


def test_is_retryable_network_error():
    exc = httpx.NetworkError("network")
    assert is_retryable_error(exc) is True
```

### 8.6 `tests/unit/test_rate_limit.py`

```python
import pytest
import httpx
from wb_stock_sync.services.wb_client import RateLimiter


def test_rate_limiter_updates_from_headers():
    limiter = RateLimiter()
    headers = httpx.Headers(
        {
            "X-Ratelimit-Remaining": "50",
            "X-Ratelimit-Limit": "100",
            "X-Ratelimit-Reset": "30",
        }
    )
    limiter.update_from_headers(headers)
    assert limiter.remaining == 50
    assert limiter.limit == 100


def test_rate_limiter_wait_when_exhausted():
    limiter = RateLimiter()
    limiter.remaining = 0
    limiter.reset_time = 9999999999  # far future
    wait = limiter.wait_if_needed()
    assert wait > 0
```

### 8.7 `tests/integration/test_csv_reader.py`

```python
import pytest
from pathlib import Path
from wb_stock_sync.services.csv_reader import CSVReader


def test_read_real_csv_format(tmp_path):
    csv_path = tmp_path / "stocks.csv"
    # CRLF, semicolon, UTF-8
    csv_path.write_bytes(
        b"\xef\xbb\xbf"  # BOM
        b"\xd0\xb1\xd0\xb0\xd1\x80\xd0\xba\xd0\xbe\xd0\xb4;\xd0\xbe\xd1\x81\xd1\x82\xd0\xb0\xd1\x82\xd0\xbe\xd0\xba\r\n"  # заголовок
        b"2015441575701;10\r\n"
        b"2007199835046;12,5\r\n"
    )
    reader = CSVReader(csv_path)
    rows = list(reader.read_rows())

    assert len(rows) == 2
    assert rows[0].barcode == "2015441575701"
    assert rows[0].stock_raw == "10"
    assert rows[1].barcode == "2007199835046"
    assert rows[1].stock_raw == "12,5"
```

### 8.8 `tests/integration/test_wb_client.py`

```python
import pytest
import respx
import httpx
from wb_stock_sync.services.wb_client import WBClient
from wb_stock_sync.config import settings


@pytest.mark.asyncio
async def test_get_warehouses(respx_mock):
    respx_mock.get(f"{settings.wb_marketplace_url}/api/v3/warehouses").mock(
        return_value=httpx.Response(200, json=[{"id": 1, "name": "Test"}])
    )

    async with WBClient() as client:
        # Override settings for test
        import wb_stock_sync.config as config

        config.settings.wb_api_token = "test"
        result = await client.get_warehouses()

    assert len(result) == 1
    assert result[0]["id"] == 1


@pytest.mark.asyncio
async def test_update_stocks_204(respx_mock):
    respx_mock.put(f"{settings.wb_marketplace_url}/api/v3/stocks/12345").mock(
        return_value=httpx.Response(204)
    )

    async with WBClient() as client:
        import wb_stock_sync.config as config

        config.settings.wb_api_token = "test"
        config.settings.wb_warehouse_id = 12345
        resp = await client.update_stocks(12345, [{"chrtId": 1, "amount": 10}])

    assert resp.status_code == 204
```

### 8.9 `tests/integration/test_sync_engine.py`

```python
import pytest
from unittest.mock import AsyncMock, MagicMock
from wb_stock_sync.services.sync_engine import SyncEngine
from wb_stock_sync.services.csv_reader import CSVReader
from wb_stock_sync.services.mapping_cache import MappingCache
from wb_stock_sync.services.wb_client import WBClient
from wb_stock_sync.storage.sqlite import SQLiteStorage
from pathlib import Path


@pytest.fixture
def mock_components(tmp_path):
    storage = SQLiteStorage(tmp_path / "test.db")
    csv_reader = CSVReader(tmp_path / "stocks.csv")
    mapping_cache = MappingCache(storage)
    wb_client = AsyncMock(spec=WBClient)
    return storage, csv_reader, mapping_cache, wb_client


@pytest.mark.asyncio
async def test_run_cycle_empty_file_starts_timer(mock_components, tmp_path):
    storage, csv_reader, mapping_cache, wb_client = mock_components

    # Create empty CSV (header only)
    csv_path = tmp_path / "stocks.csv"
    csv_path.write_text("баркод;остаток\r\n", encoding="utf-8")
    csv_reader = CSVReader(csv_path)

    engine = SyncEngine(csv_reader, mapping_cache, wb_client, storage)
    result = await engine.run_cycle()

    assert result.rows_read == 0
    assert result.missing_file_timer_active is True
    assert result.status == "partial"
    wb_client.update_stocks.assert_not_called()


@pytest.mark.asyncio
async def test_run_cycle_read_error_does_not_zero_out(mock_components, tmp_path):
    """Read errors (corrupt file) should NOT trigger zero-out timer."""
    storage, csv_reader, mapping_cache, wb_client = mock_components

    # Corrupt CSV - missing delimiter
    csv_path = tmp_path / "stocks.csv"
    csv_path.write_text("баркод остаток\r\n2015441575701 10\r\n", encoding="utf-8")
    csv_reader = CSVReader(csv_path)

    engine = SyncEngine(csv_reader, mapping_cache, wb_client, storage)
    result = await engine.run_cycle()

    # Should fail but NOT start missing file timer
    assert result.missing_file_timer_active is False
    assert result.status == "failed"
```

### 8.10 `tests/e2e/test_full_cycle.py`

```python
import pytest
import respx
import httpx
from pathlib import Path
from wb_stock_sync.main import main
from wb_stock_sync.config import settings


@pytest.mark.asyncio
async def test_full_cycle_with_mocks(respx_mock, tmp_path):
    """E2E test: one full sync cycle with mocked WB API."""
    # Setup temp CSV
    csv_path = tmp_path / "stocks.csv"
    csv_path.write_text(
        "баркод;остаток\r\n2015441575701;10\r\n2007199835046;20\r\n",
        encoding="utf-8",
    )

    # Mock WB API
    respx_mock.post(f"{settings.wb_content_url}/content/v2/get/cards/list").mock(
        return_value=httpx.Response(
            200,
            json={
                "cards": [
                    {
                        "sizes": [
                            {"chrtID": 111, "skus": ["2015441575701"]},
                            {"chrtID": 222, "skus": ["2007199835046"]},
                        ]
                    }
                ],
                "total": 1,
            },
        )
    )
    respx_mock.put(f"{settings.wb_marketplace_url}/api/v3/stocks/12345").mock(
        return_value=httpx.Response(204)
    )
    respx_mock.post(f"{settings.wb_marketplace_url}/api/v3/stocks/12345").mock(
        return_value=httpx.Response(
            200, json={"stocks": [{"chrtId": 111, "amount": 10}, {"chrtId": 222, "amount": 20}]}
        )
    )

    # Override settings
    import wb_stock_sync.config as config

    config.settings.wb_api_token = "test"
    config.settings.wb_warehouse_id = 12345
    config.settings.stocks_csv_path = csv_path
    config.settings.log_path = tmp_path / "sync.log"

    # Run sync engine directly
    from wb_stock_sync.services.csv_reader import CSVReader
    from wb_stock_sync.services.mapping_cache import MappingCache
    from wb_stock_sync.services.wb_client import WBClient
    from wb_stock_sync.services.sync_engine import SyncEngine
    from wb_stock_sync.storage.sqlite import SQLiteStorage

    storage = SQLiteStorage(tmp_path / "test.db")
    csv_reader = CSVReader(csv_path)
    mapping_cache = MappingCache(storage)
    wb_client = WBClient()

    async with wb_client:
        engine = SyncEngine(csv_reader, mapping_cache, wb_client, storage)
        result = await engine.run_cycle()

    assert result.status == "success"
    assert result.rows_read == 2
    assert result.rows_valid == 2
    assert result.rows_updated == 2
    assert result.rows_verified == 2
    assert result.rows_failed == 0
```

---

## 9. Критерии приёмки (Definition of Done)

| Этап | Критерий | Команда проверки |
|------|----------|------------------|
| 1 | `pytest tests/unit/test_config.py -v` проходит | `pytest tests/unit/test_config.py -v` |
| 1 | `pytest tests/unit/test_models.py -v` проходит | `pytest tests/unit/test_models.py -v` |
| 1 | `pytest tests/unit/test_retry_logic.py -v` проходит | `pytest tests/unit/test_retry_logic.py -v` |
| 2 | `pytest tests/unit/test_csv_validation.py -v` проходит | `pytest tests/unit/test_csv_validation.py -v` |
| 2 | `pytest tests/unit/test_mapping_collisions.py -v` проходит | `pytest tests/unit/test_mapping_collisions.py -v` |
| 2 | `pytest tests/integration/test_csv_reader.py -v` проходит | `pytest tests/integration/test_csv_reader.py -v` |
| 3 | `pytest tests/unit/test_rate_limit.py -v` проходит | `pytest tests/unit/test_rate_limit.py -v` |
| 3 | `pytest tests/integration/test_wb_client.py -v` проходит | `pytest tests/integration/test_wb_client.py -v` |
| 4 | `pytest tests/integration/test_sync_engine.py -v` проходит | `pytest tests/integration/test_sync_engine.py -v` |
| 5 | `pytest tests/integration/test_status_service.py -v` проходит | `pytest tests/integration/test_status_service.py -v` |
| 6 | `pytest tests/e2e/test_full_cycle.py -v` проходит | `pytest tests/e2e/test_full_cycle.py -v` |
| All | Полный прогон всех тестов | `pytest -v` |
| All | Код форматируется ruff | `ruff check . && ruff format .` |
| Run | Сервис запускается: `python -m wb_stock_sync` | Ручной запуск, открыть http://127.0.0.1:8080 |
| Run | Статусная страница отображает все 10 полей из SPEC §2.9 | Визуальная проверка |
| Security | Токен не в логах | `grep -r "test_token" sync.log` → пусто |
| Security | `.env` в `.gitignore` | `cat .gitignore | grep .env` |
| Security | `.env.example` существует без секретов | `cat .env.example` |

---

## 10. Последовательность выполнения (TDD)

```
1. Написать ВСЕ тесты из §8 (Red)
2. Этап 1: Реализовать config, models, logging, SQLite → Green тесты §8.1-8.3
3. Этап 2: Реализовать CSV Reader + Mapping Cache → Green тесты §8.4-8.7
4. Этап 3: Реализовать WB Client → Green тесты §8.8-8.9
5. Этап 4: Реализовать Sync Engine → Green тесты §8.10
6. Этап 5: Реализовать Status Service + Web UI → Green тесты
7. Этап 6: Реализовать main.py, run.bat, .env.example, .gitignore
8. Полный прогон pytest -v → все зелёные
9. Ручной запуск, проверка статус страницы
10. README (запуск, что сделано/не сделано, подтверждение)
```

---

## 11. Что НЕ входит в план (Out of Scope)

- Docker / Docker Compose
- PostgreSQL / Redis / Celery
- WebSocket / Server-Sent Events для статуса
- Автоматическое создание карточек/складов/заказов в WB
- Реализация bulk zero-out (пока открыт вопрос scope)
- Метрики Prometheus / Grafana
- CI/CD pipeline

---

*План готов. Ожидаю согласования для начала реализации (TDD: сначала тесты).*
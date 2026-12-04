import csv
import os
import re
from collections.abc import Iterator, Sequence
from datetime import UTC, datetime
from decimal import Decimal
from hashlib import sha256
from pathlib import Path

from wb_stock_sync.config import ALLOWED_WAREHOUSE_ID, ALLOWED_WAREHOUSE_IDS, KHIMKI_WAREHOUSE_ID
from wb_stock_sync.models.stock import (
    CSVRow,
    ProblematicRow,
    ValidatedStockRow,
    ValidationErrorReason,
)

BARCODE_PATTERN = re.compile(r"[0-9]{8,14}\Z")
STOCK_PATTERN = re.compile(r"[+-]?[0-9]+(?:[.,][0-9]+)?")
_WAREHOUSE_IDS_BY_NAME = {
    "Основной": ALLOWED_WAREHOUSE_ID,
    "Основной склад": ALLOWED_WAREHOUSE_ID,
    "Химки": KHIMKI_WAREHOUSE_ID,
    "Склад Химки": KHIMKI_WAREHOUSE_ID,
}
_LEGACY_MALFORMED_DETAILS = "Ожидаются ровно два поля CSV: баркод и остаток"


def _signature(stat: os.stat_result) -> tuple:
    return stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns


class CSVReader:
    """Reads and validates stocks.csv with UTF-8, semicolon delimiter."""

    def __init__(self, csv_path: Path):
        self.csv_path = csv_path
        self.inventory_snapshot: tuple[str, datetime] | None = None

    def read_snapshot(self) -> tuple[str, list[CSVRow | ProblematicRow]]:
        """Read a stable snapshot, retaining one row or issue per data line."""
        self.inventory_snapshot = None
        try:
            path_before = _signature(self.csv_path.stat())
        except FileNotFoundError as e:
            if not self.csv_path.parent.is_dir():
                raise ValueError("Папка обмена недоступна; отсутствие CSV не подтверждено") from e
            return "missing", []
        try:
            with self.csv_path.open("rb") as f:
                before = _signature(os.fstat(f.fileno()))
                raw = f.read()
                after = _signature(os.fstat(f.fileno()))
            current = _signature(self.csv_path.stat())
        except FileNotFoundError as e:
            raise ValueError("CSV исчез во время записи или чтения") from e
        # Windows stat(path) and fstat(handle) do not expose identical metadata.
        if before != after or path_before != current or len(raw) != after[2]:
            raise ValueError("CSV изменился во время записи или чтения")
        if not raw:
            return "zero_bytes", []
        if not raw.endswith(b"\n"):
            raise ValueError("CSV не завершён переводом строки; возможно, файл ещё записывается")
        lines = raw.decode("utf-8-sig").replace("\r\n", "\n")[:-1].split("\n")
        try:
            header = next(csv.reader([lines[0]], delimiter=";", strict=True))
        except csv.Error as e:
            raise ValueError("CSV file has invalid header") from e
        header = [field.strip() for field in header]
        if header == ["баркод", "склад", "остаток"]:
            stock_index = 2
            malformed_details = "Ожидаются ровно три поля CSV: баркод, склад и остаток"
        elif header == ["баркод", "остаток"]:
            stock_index = 1
            malformed_details = _LEGACY_MALFORMED_DETAILS
        else:
            raise ValueError(
                "CSV file has invalid header: ожидается баркод;склад;остаток или баркод;остаток"
            )

        # One physical line per item. A broken quote must not consume later rows.
        rows: list[CSVRow | ProblematicRow] = []
        for i, line in enumerate(lines[1:], start=1):
            try:
                row = next(csv.reader([line], delimiter=";", strict=True))
            except csv.Error:
                row = []
            barcode = row[0].strip() if row else ""
            stock_raw = row[stock_index].strip() if len(row) > stock_index else ""
            if len(row) != len(header) or "\x00" in line:
                rows.append(
                    ProblematicRow(
                        barcode=barcode,
                        stock_raw=stock_raw,
                        row_number=i,
                        reason=ValidationErrorReason.MALFORMED_ROW,
                        details=malformed_details,
                    )
                )
                continue
            warehouse_id = (
                _WAREHOUSE_IDS_BY_NAME.get(row[1].strip())
                if stock_index == 2
                else ALLOWED_WAREHOUSE_ID
            )
            if warehouse_id is None:
                rows.append(
                    ProblematicRow(
                        barcode=barcode,
                        stock_raw=stock_raw,
                        row_number=i,
                        reason=ValidationErrorReason.UNKNOWN_WAREHOUSE,
                        details=f"Неизвестный склад {row[1]!r}" if row[1] else "Склад не указан",
                    )
                )
                continue
            rows.append(
                CSVRow(
                    barcode=barcode,
                    stock_raw=stock_raw,
                    row_number=i,
                    warehouse_id=warehouse_id,
                )
            )
        self.inventory_snapshot = (
            sha256(raw).hexdigest(),
            datetime.fromtimestamp(after[3] / 1e9, UTC),
        )
        return ("present" if rows else "header_only"), rows

    def read_rows(self) -> Iterator[CSVRow | ProblematicRow]:
        kind, rows = self.read_snapshot()
        if kind == "missing":
            raise FileNotFoundError(f"CSV file not found: {self.csv_path}")
        yield from rows

    def validate_row(
        self, row: CSVRow, mapping_cache: dict[str, list[int]]
    ) -> ValidatedStockRow | ProblematicRow:
        """Validate a single row. Returns ValidatedStockRow or ProblematicRow."""
        warehouse_id = getattr(row, "warehouse_id", ALLOWED_WAREHOUSE_ID)
        known_warehouse = warehouse_id in ALLOWED_WAREHOUSE_IDS

        def problem(reason: ValidationErrorReason, details: str) -> ProblematicRow:
            return ProblematicRow(
                row_number=row.row_number,
                barcode=row.barcode,
                stock_raw=row.stock_raw,
                reason=reason,
                details=details,
                warehouse_id=warehouse_id if known_warehouse else None,
            )

        if getattr(row, "malformed", False):
            return problem(ValidationErrorReason.MALFORMED_ROW, _LEGACY_MALFORMED_DETAILS)
        if not known_warehouse:
            return problem(
                ValidationErrorReason.UNKNOWN_WAREHOUSE,
                f"Неизвестный идентификатор склада {warehouse_id}",
            )
        if not BARCODE_PATTERN.fullmatch(row.barcode):
            return problem(
                ValidationErrorReason.INVALID_BARCODE_FORMAT,
                f"Баркод '{row.barcode}' не соответствует формату 8-14 цифр",
            )

        # Empty stock
        if not row.stock_raw:
            return problem(ValidationErrorReason.EMPTY_STOCK, "Остаток не указан")

        if not STOCK_PATTERN.fullmatch(row.stock_raw):
            return problem(
                ValidationErrorReason.NON_NUMERIC_STOCK,
                f"Значение '{row.stock_raw}' не является числом",
            )

        stock = Decimal(row.stock_raw.replace(",", "."))
        if stock != stock.to_integral_value():
            return problem(
                ValidationErrorReason.FRACTIONAL_STOCK,
                f"Значение '{row.stock_raw}' является дробным",
            )

        # Negative
        if stock < 0:
            return problem(ValidationErrorReason.NEGATIVE_STOCK, f"Остаток {stock} отрицательный")

        # Exceeds WB API max
        if stock > 100_000:
            return problem(
                ValidationErrorReason.STOCK_EXCEEDS_MAX,
                f"Остаток {stock} превышает максимум WB API (100000)",
            )

        # Mapping lookup
        chrt_ids = mapping_cache.get(row.barcode)
        if not chrt_ids:
            return problem(
                ValidationErrorReason.BARCODE_NOT_IN_MAPPING,
                f"Баркод '{row.barcode}' не найден в маппинге",
            )

        # Ambiguous mapping (one barcode -> multiple chrt_id)
        if len(chrt_ids) > 1:
            return problem(
                ValidationErrorReason.AMBIGUOUS_BARCODE,
                f"Баркод соответствует нескольким chrtId: {chrt_ids}",
            )

        return ValidatedStockRow(
            barcode=row.barcode,
            stock=int(stock),
            row_number=row.row_number,
            chrt_id=chrt_ids[0],
            warehouse_id=warehouse_id,
        )

    def process_csv(
        self, mapping_cache: dict[str, list[int]]
    ) -> tuple[
        list[ValidatedStockRow],  # valid rows
        list[ProblematicRow],  # problematic rows
        int,  # total rows read
    ]:
        """Process entire CSV, return valid rows, problematic rows, total count."""
        return self.process_rows(list(self.read_rows()), mapping_cache)

    def process_rows(
        self, all_rows: Sequence[CSVRow | ProblematicRow], mapping_cache: dict[str, list[int]]
    ) -> tuple[list[ValidatedStockRow], list[ProblematicRow], int]:
        valid_rows: list[ValidatedStockRow] = []
        problematic_rows: list[ProblematicRow] = []
        by_warehouse_barcode: dict[tuple[int, str], list[tuple[ValidatedStockRow, str]]] = {}

        for row in all_rows:
            if isinstance(row, ProblematicRow):
                problematic_rows.append(row)
                continue
            result = self.validate_row(row, mapping_cache)
            if isinstance(result, ValidatedStockRow):
                key = (result.warehouse_id, result.barcode)
                by_warehouse_barcode.setdefault(key, []).append((result, row.stock_raw))
            else:
                problematic_rows.append(result)
        for (warehouse_id, barcode), rows in by_warehouse_barcode.items():
            if len({row.stock for row, _ in rows}) > 1:
                problematic_rows.extend(
                    ProblematicRow(
                        row_number=row.row_number,
                        barcode=barcode,
                        stock_raw=stock_raw,
                        reason=ValidationErrorReason.CONFLICTING_DUPLICATE,
                        details=(
                            f"Конфликтующие значения остатков для баркода {barcode} "
                            f"на складе {warehouse_id}"
                        ),
                        warehouse_id=warehouse_id,
                    )
                    for row, stock_raw in rows
                )
            else:
                valid_rows.append(rows[0][0])

        return valid_rows, sorted(problematic_rows, key=lambda row: row.row_number), len(all_rows)

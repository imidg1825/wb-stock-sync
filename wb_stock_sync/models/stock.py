from datetime import datetime
from enum import Enum

from pydantic import BaseModel, Field, computed_field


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
    SEND_ERROR = "send_error"
    VERIFICATION_ERROR = "verification_error"
    READ_ERROR = "read_error"
    MALFORMED_ROW = "malformed_row"
    UNKNOWN_WAREHOUSE = "unknown_warehouse"


class CSVRow(BaseModel):
    """Raw CSV row before validation."""

    barcode: str
    stock_raw: str
    row_number: int
    malformed: bool = False
    warehouse_id: int = 564411


class ValidatedStockRow(BaseModel):
    """Validated and parsed stock row."""

    barcode: str
    stock: int
    row_number: int
    chrt_id: int | None = None
    warehouse_id: int = 564411


class ProblematicRow(BaseModel):
    """Row with validation/mapping error for UI display."""

    row_number: int
    barcode: str
    stock_raw: str
    reason: ValidationErrorReason
    details: str = ""
    warehouse_id: int | None = None

    @computed_field
    @property
    def reason_label(self) -> str:
        labels = {
            ValidationErrorReason.INVALID_BARCODE_FORMAT: "Некорректный формат баркода",
            ValidationErrorReason.EMPTY_STOCK: "Остаток не указан",
            ValidationErrorReason.NON_NUMERIC_STOCK: "Некорректное числовое значение",
            ValidationErrorReason.FRACTIONAL_STOCK: "Дробный остаток",
            ValidationErrorReason.NEGATIVE_STOCK: "Отрицательный остаток",
            ValidationErrorReason.STOCK_EXCEEDS_MAX: "Превышен макс. остаток",
            ValidationErrorReason.CONFLICTING_DUPLICATE: "Конфликт дубликатов",
            ValidationErrorReason.BARCODE_NOT_IN_MAPPING: "Баркод не в маппинге",
            ValidationErrorReason.AMBIGUOUS_BARCODE: "Неоднозначный баркод",
            ValidationErrorReason.CONFLICTING_STOCK_FOR_CHRTID: "Конфликт остатков одного chrtId",
            ValidationErrorReason.SEND_ERROR: "Ошибка отправки",
            ValidationErrorReason.VERIFICATION_ERROR: "Ошибка верификации",
            ValidationErrorReason.READ_ERROR: "Ошибка чтения",
            ValidationErrorReason.MALFORMED_ROW: "Некорректная строка CSV",
            ValidationErrorReason.UNKNOWN_WAREHOUSE: "Неизвестный склад",
        }
        return labels.get(self.reason, self.reason.value)

    @computed_field
    @property
    def reason_class(self) -> str:
        classes = {
            ValidationErrorReason.INVALID_BARCODE_FORMAT: "error",
            ValidationErrorReason.EMPTY_STOCK: "warning",
            ValidationErrorReason.NON_NUMERIC_STOCK: "error",
            ValidationErrorReason.FRACTIONAL_STOCK: "warning",
            ValidationErrorReason.NEGATIVE_STOCK: "error",
            ValidationErrorReason.STOCK_EXCEEDS_MAX: "error",
            ValidationErrorReason.CONFLICTING_DUPLICATE: "warning",
            ValidationErrorReason.BARCODE_NOT_IN_MAPPING: "warning",
            ValidationErrorReason.AMBIGUOUS_BARCODE: "warning",
            ValidationErrorReason.CONFLICTING_STOCK_FOR_CHRTID: "error",
            ValidationErrorReason.SEND_ERROR: "error",
            ValidationErrorReason.VERIFICATION_ERROR: "error",
            ValidationErrorReason.READ_ERROR: "error",
            ValidationErrorReason.MALFORMED_ROW: "error",
            ValidationErrorReason.UNKNOWN_WAREHOUSE: "error",
        }
        return classes.get(self.reason, "neutral")


class StockUpdate(BaseModel):
    """Single stock update for WB API.

    Uses chrtId field name as per WB API specification.
    """

    chrt_id: int
    amount: int = Field(ge=0, le=100_000)

    def model_dump(self, *args, **kwargs):
        # Serialize with chrtId field name as per WB API spec
        data = super().model_dump(*args, **kwargs)
        if "chrt_id" in data:
            data["chrtId"] = data.pop("chrt_id")
        return data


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
    actual: int | None = None
    matched: bool
    barcode: str | None = None
    diff: int | None = None
    warehouse_id: int = 564411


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
    rows_duplicates: int = 0
    rows_targeted: int = 0
    rows_attempted: int = 0
    rows_verify_failed: int = 0
    verification_was_performed: bool = False
    mismatches: list["VerificationResult"]
    errors: list["ProblematicRow"]
    missing_file_timer_active: bool
    missing_file_timer_remaining_sec: int | None = None
    status: str  # "success" | "partial" | "failed"
    export_issue: str | None = None
    round2: dict = Field(default_factory=dict)

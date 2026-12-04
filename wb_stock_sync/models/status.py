from datetime import UTC, datetime, timedelta, timezone

from pydantic import BaseModel, Field, NonNegativeInt, PositiveInt, computed_field

from wb_stock_sync.models.stock import ProblematicRow, VerificationResult

# Moscow timezone (UTC+3)
MSK_TZ = timezone(timedelta(hours=3))

TELEGRAM_BOT_URL = "https://t.me/wb_stock_sync_monitor_bot"


class WarehouseOutcome(BaseModel):
    orders: NonNegativeInt | None
    items: NonNegativeInt
    quantity: NonNegativeInt | None
    write_status: str


class MarkingIssue(BaseModel):
    order_id: PositiveInt | None
    reason: str


class MarkingOutcome(BaseModel):
    verified: NonNegativeInt
    supplies: list[str]
    issues: list[MarkingIssue]


class RoundTwoStatus(BaseModel):
    """Public projection: only counts, identifiers and safe reasons are serialized."""

    warehouses: dict[int, WarehouseOutcome]
    marking: MarkingOutcome


class ServiceStatus(BaseModel):
    """Data for status page template."""

    # Service state
    service_running: bool = True
    is_demo: bool = False
    is_view_only: bool = False
    service_status: str = "pending"
    service_status_class: str = "tone-neutral"
    service_status_text: str = "Ожидание"
    service_status_title: str = "Ожидание первого цикла"

    # Timestamps (stored in UTC)
    last_cycle_started_at: datetime | None = None
    last_cycle_finished_at: datetime | None = None
    last_successful_sync_at: datetime | None = None

    # ISO format timestamps for JavaScript
    last_cycle_started_at_iso: str | None = None
    last_cycle_finished_at_iso: str | None = None
    last_successful_sync_at_iso: str | None = None

    # Metrics
    rows_read: int = 0
    rows_valid: int = 0
    rows_updated: int = 0
    rows_verified: int = 0
    rows_skipped: int = 0
    rows_failed: int = 0
    rows_duplicates: int = 0
    rows_targeted: int = 0
    rows_attempted: int = 0
    rows_verify_failed: int = 0
    round2: RoundTwoStatus | None = None

    # Computed counts
    problematic_rows_count: int = 0
    verification_mismatches_count: int = 0
    csv_issue_rows_count: int = 0
    send_error_rows_count: int = 0
    verification_error_rows_count: int = 0

    # Data
    problematic_rows: list[ProblematicRow] = Field(default_factory=list)
    verification_mismatches: list[VerificationResult] = Field(default_factory=list)
    csv_issue_rows: list[ProblematicRow] = Field(default_factory=list)
    send_error_rows: list[ProblematicRow] = Field(default_factory=list)
    verification_error_rows: list[ProblematicRow] = Field(default_factory=list)

    # CSV / warehouse presentation
    missing_file_timer_active: bool = False
    missing_file_timer_remaining_sec: int | None = None
    csv_read_error: str | None = None
    warehouse_id: int | None = None
    warehouse_name: str = "Основной склад"
    cycle_duration_sec: float | None = None

    # Telegram presentation (no secrets)
    telegram_enabled: bool = False
    telegram_configured: bool = False
    telegram_delivery: str | None = None
    telegram_status_text: str = "Уведомления выключены"
    telegram_detail_text: str = "Доставка не подтверждена"
    telegram_bot_url: str = TELEGRAM_BOT_URL
    telegram_delivery_known: bool = False

    # Verification
    verification_was_performed: bool = False

    # Display
    last_update_fmt: str = ""

    def _to_msk(self, dt: datetime | None) -> datetime | None:
        """Convert UTC datetime to Moscow time (UTC+3)."""
        if dt is None:
            return None
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=UTC)
        return dt.astimezone(MSK_TZ)

    @computed_field
    @property
    def last_cycle_started_at_fmt(self) -> str:
        dt = self._to_msk(self.last_cycle_started_at)
        return dt.strftime("%d.%m.%Y %H:%M:%S") if dt else "—"

    @computed_field
    @property
    def last_cycle_finished_at_fmt(self) -> str:
        dt = self._to_msk(self.last_cycle_finished_at)
        return dt.strftime("%d.%m.%Y %H:%M:%S") if dt else "—"

    @computed_field
    @property
    def last_successful_sync_at_fmt(self) -> str:
        dt = self._to_msk(self.last_successful_sync_at)
        return dt.strftime("%d.%m.%Y %H:%M:%S") if dt else "—"

    @staticmethod
    def _ru_decimal(value: float, digits: int) -> str:
        """Format a number with a Russian decimal comma."""
        return f"{value:.{digits}f}".replace(".", ",")

    @computed_field
    @property
    def cycle_duration_fmt(self) -> str:
        if self.cycle_duration_sec is None:
            return "—"
        seconds = max(0.0, float(self.cycle_duration_sec))
        if seconds < 60:
            return f"{self._ru_decimal(seconds, 2)} с"
        minutes, rem = divmod(seconds, 60)
        return f"{int(minutes)} мин {self._ru_decimal(rem, 1)} с"

    @computed_field
    @property
    def verified_share_pct(self) -> float | None:
        """Share of verified items among attempted sends; None if denominator is zero."""
        if self.rows_attempted <= 0:
            return None
        return round(100.0 * self.rows_verified / self.rows_attempted, 1)

    @computed_field
    @property
    def verified_share_fmt(self) -> str:
        pct = self.verified_share_pct
        if pct is None:
            return "—"
        if pct == int(pct):
            return f"{int(pct)}%"
        return f"{self._ru_decimal(pct, 1)}%"

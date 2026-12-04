from datetime import UTC, datetime
from sqlite3 import Row
from typing import Any

from pydantic import ValidationError

from wb_stock_sync.config import ALLOWED_WAREHOUSE_ID, KHIMKI_WAREHOUSE_ID
from wb_stock_sync.models.status import MSK_TZ, TELEGRAM_BOT_URL, RoundTwoStatus, ServiceStatus
from wb_stock_sync.models.stock import ProblematicRow, ValidationErrorReason, VerificationResult
from wb_stock_sync.storage.sqlite import SQLiteStorage

CSV_ISSUE_REASONS = frozenset(
    {
        ValidationErrorReason.INVALID_BARCODE_FORMAT,
        ValidationErrorReason.UNKNOWN_WAREHOUSE,
        ValidationErrorReason.EMPTY_STOCK,
        ValidationErrorReason.NON_NUMERIC_STOCK,
        ValidationErrorReason.FRACTIONAL_STOCK,
        ValidationErrorReason.NEGATIVE_STOCK,
        ValidationErrorReason.STOCK_EXCEEDS_MAX,
        ValidationErrorReason.CONFLICTING_DUPLICATE,
        ValidationErrorReason.BARCODE_NOT_IN_MAPPING,
        ValidationErrorReason.AMBIGUOUS_BARCODE,
        ValidationErrorReason.CONFLICTING_STOCK_FOR_CHRTID,
        ValidationErrorReason.READ_ERROR,
        ValidationErrorReason.MALFORMED_ROW,
    }
)

STATUS_MAP = {
    "success": ("tone-success", "Успешно", "Последний цикл завершён успешно"),
    "partial": ("tone-warning", "Частично успешно", "Цикл завершён с ошибками или расхождениями"),
    "failed": ("tone-danger", "Ошибка", "Цикл завершён с ошибкой"),
    "running": ("tone-neutral", "Выполняется", "Цикл в процессе"),
    "idle": ("tone-neutral", "Без изменений", "Нет изменений остатков в последнем цикле"),
}

TELEGRAM_DELIVERY_LABELS = {
    "idle": "Эпизод закрыт (доставка clearance подтверждена или состояние сброшено)",
    "need_problem": "Ожидается доставка уведомления о проблеме",
    "problem_sent": "Уведомление о проблеме доставлено",
    "need_clearance": "Ожидается доставка уведомления о восстановлении",
}


class StatusService:
    """Aggregates data for status page."""

    def __init__(
        self,
        storage: SQLiteStorage,
        sync_engine: Any,
        *,
        is_demo: bool = False,
        is_view_only: bool = False,
    ):
        self.storage = storage
        self.sync_engine = sync_engine
        self.is_demo = is_demo
        self.is_view_only = is_view_only

    def get_status(self) -> ServiceStatus:
        last_sync = self.storage.get_last_sync()
        if not last_sync:
            return self._empty_status()

        problematic_rows = self._load_problematic_rows(last_sync["id"])
        mismatches = self._load_mismatches(last_sync["id"])
        csv_issue_rows = [r for r in problematic_rows if r.reason in CSV_ISSUE_REASONS]
        send_error_rows = [
            r for r in problematic_rows if r.reason == ValidationErrorReason.SEND_ERROR
        ]
        verification_error_rows = [
            r for r in problematic_rows if r.reason == ValidationErrorReason.VERIFICATION_ERROR
        ]

        service_status = last_sync["status"]
        service_status_class, service_status_text, service_status_title = STATUS_MAP.get(
            service_status, ("tone-neutral", "Ожидание", "Ожидание следующего цикла")
        )
        # Dashboard-only does not rewrite interrupted rows; present unfinished cycles factually.
        if self.is_view_only and service_status == "running":
            service_status_class = "tone-warning"
            service_status_text = "Цикл не завершён"
            service_status_title = "Последний цикл не был завершён"
        last_success = self.storage.get_last_successful_sync()
        started = (
            datetime.fromisoformat(last_sync["started_at"]) if last_sync["started_at"] else None
        )
        finished = (
            datetime.fromisoformat(last_sync["finished_at"]) if last_sync["finished_at"] else None
        )
        duration = None
        if started is not None and finished is not None:
            duration = max(0.0, (finished - started).total_seconds())

        csv_error = self._csv_error_message(problematic_rows)
        telegram = self._telegram_presentation()
        warehouse_id = self._warehouse_id()

        return ServiceStatus(
            service_running=True,
            is_demo=self.is_demo,
            is_view_only=self.is_view_only,
            service_status=service_status,
            service_status_class=service_status_class,
            service_status_text=service_status_text,
            service_status_title=service_status_title,
            last_cycle_started_at=started,
            last_cycle_finished_at=finished,
            last_successful_sync_at=datetime.fromisoformat(last_success) if last_success else None,
            last_cycle_started_at_iso=last_sync["started_at"],
            last_cycle_finished_at_iso=last_sync["finished_at"],
            last_successful_sync_at_iso=last_success,
            rows_read=last_sync["rows_read"],
            rows_valid=last_sync["rows_valid"],
            rows_updated=last_sync["rows_updated"],
            rows_verified=last_sync["rows_verified"],
            rows_skipped=last_sync["rows_skipped"],
            rows_failed=last_sync["rows_failed"],
            rows_duplicates=last_sync["rows_duplicates"],
            rows_targeted=last_sync["rows_targeted"],
            rows_attempted=last_sync["rows_attempted"],
            rows_verify_failed=last_sync["rows_verify_failed"],
            round2=self._load_round_two(last_sync),
            problematic_rows_count=len(problematic_rows),
            verification_mismatches_count=len(mismatches),
            csv_issue_rows_count=len(csv_issue_rows),
            send_error_rows_count=len(send_error_rows),
            verification_error_rows_count=len(verification_error_rows),
            problematic_rows=problematic_rows,
            verification_mismatches=mismatches,
            csv_issue_rows=csv_issue_rows,
            send_error_rows=send_error_rows,
            verification_error_rows=verification_error_rows,
            missing_file_timer_active=False,
            missing_file_timer_remaining_sec=None,
            csv_read_error=csv_error,
            warehouse_id=warehouse_id,
            warehouse_name=self._warehouse_name(warehouse_id),
            cycle_duration_sec=duration,
            verification_was_performed=bool(
                last_sync["verification_was_performed"] or last_sync["rows_verified"] or mismatches
            ),
            last_update_fmt=datetime.now(UTC).astimezone(MSK_TZ).strftime("%d.%m.%Y %H:%M:%S"),
            **telegram,
        )

    @staticmethod
    def _load_round_two(run: Row) -> RoundTwoStatus | None:
        try:
            raw = run["round2"]
        except IndexError:
            # A read-only dashboard can open a database from before round two.
            return None
        if raw is None:
            return None
        try:
            return RoundTwoStatus.model_validate_json(raw)
        except ValidationError:
            # Malformed supplementary diagnostics must not hide the rest of the status page.
            return None

    def _empty_status(self) -> ServiceStatus:
        telegram = self._telegram_presentation()
        warehouse_id = self._warehouse_id()
        return ServiceStatus(
            service_running=True,
            is_demo=self.is_demo,
            is_view_only=self.is_view_only,
            service_status="pending",
            service_status_class="tone-neutral",
            service_status_text="Ожидание",
            service_status_title="Ожидание первого цикла",
            warehouse_id=warehouse_id,
            warehouse_name=self._warehouse_name(warehouse_id),
            last_update_fmt=datetime.now(UTC).astimezone(MSK_TZ).strftime("%d.%m.%Y %H:%M:%S"),
            **telegram,
        )

    def _warehouse_id(self) -> int | None:
        raw = getattr(self.sync_engine.config, "wb_warehouse_id", None)
        if raw in (None, 0):
            return ALLOWED_WAREHOUSE_ID if self.is_view_only else raw
        return raw

    @staticmethod
    def _warehouse_name(warehouse_id: int | None) -> str:
        return "Химки" if warehouse_id == KHIMKI_WAREHOUSE_ID else "Основной склад"

    def _load_problematic_rows(self, sync_id: int) -> list[ProblematicRow]:
        rows = []
        for row in self.storage.get_problematic_rows(sync_id):
            reason = row["reason"]
            rows.append(
                ProblematicRow(
                    row_number=row["row_number"],
                    barcode=row["barcode"],
                    stock_raw=row["stock_raw"] or "",
                    reason=(
                        ValidationErrorReason(reason)
                        if reason in ValidationErrorReason._value2member_map_
                        else ValidationErrorReason.READ_ERROR
                    ),
                    details=row["details"] or "",
                    warehouse_id=dict(row).get("warehouse_id"),
                )
            )
        return rows

    def _load_mismatches(self, sync_id: int) -> list[VerificationResult]:
        mismatches = []
        for err in self.storage.get_errors_for_sync(sync_id):
            if (
                err["error_type"] == "verification"
                and err["chrt_id"]
                and err["expected"] is not None
            ):
                actual = err["actual"]
                expected = err["expected"]
                mismatches.append(
                    VerificationResult(
                        chrt_id=err["chrt_id"],
                        expected=expected,
                        actual=actual,
                        matched=False,
                        barcode=err["barcode"],
                        diff=expected - actual if actual is not None else None,
                        warehouse_id=dict(err).get("warehouse_id") or ALLOWED_WAREHOUSE_ID,
                    )
                )
        return mismatches

    @staticmethod
    def _csv_error_message(problematic_rows: list[ProblematicRow]) -> str | None:
        prefixes = (
            "CSV не прочитан:",
            "Файл пустой",
            "Файл остатков отсутствует",
            "CSV содержит только заголовок",
            "В CSV нет корректных товарных строк",
        )
        for row in problematic_rows:
            if any(row.details.startswith(p) for p in prefixes):
                return row.details
        return None

    def _telegram_presentation(self) -> dict:
        config = self.sync_engine.config
        enabled = bool(getattr(config, "telegram_enabled", False))
        token = (getattr(config, "telegram_bot_token", "") or "").strip()
        chat_id = (getattr(config, "telegram_chat_id", "") or "").strip()
        configured = enabled and bool(token) and bool(chat_id)

        delivery = None
        delivery_known = False
        token_present = bool(token)
        if configured and token_present and hasattr(config, "account_scope"):
            scope = config.account_scope()
            state = self.storage.get_telegram_alert_state(scope)
            if state is not None:
                delivery = state["delivery"]
                delivery_known = True

        if not enabled:
            status_text = "Уведомления выключены"
            detail_text = "Включение через TELEGRAM_ENABLED и параметры бота"
        elif not configured:
            status_text = "Конфигурация неполная"
            detail_text = "Заданы не все параметры (токен и chat id); доставка не выполняется"
        elif delivery_known:
            status_text = "Настроены"
            detail_text = TELEGRAM_DELIVERY_LABELS.get(
                delivery or "",
                f"Состояние доставки: {delivery}",
            )
        else:
            status_text = "Настроены"
            detail_text = "Доставка не подтверждена — успешных отправок в журнале нет"

        return {
            "telegram_enabled": enabled,
            "telegram_configured": configured,
            "telegram_delivery": delivery,
            "telegram_status_text": status_text,
            "telegram_detail_text": detail_text,
            "telegram_bot_url": TELEGRAM_BOT_URL,
            "telegram_delivery_known": delivery_known,
        }

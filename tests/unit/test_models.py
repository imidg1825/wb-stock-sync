from datetime import UTC, datetime

import pytest
from pydantic import ValidationError

from wb_stock_sync.models.status import ServiceStatus
from wb_stock_sync.models.stock import (
    CSVRow,
    ProblematicRow,
    StockBatch,
    StockUpdate,
    SyncCycleResult,
    ValidatedStockRow,
    ValidationErrorReason,
    VerificationRequest,
    VerificationResult,
)


def test_csv_row_creation():
    row = CSVRow(barcode="2015441575701", stock_raw="10", row_number=1)
    assert row.barcode == "2015441575701"
    assert row.stock_raw == "10"
    assert row.row_number == 1


def test_validated_stock_row():
    row = ValidatedStockRow(barcode="2015441575701", stock=10, row_number=1, chrt_id=12345)
    assert row.chrt_id == 12345
    assert row.stock == 10


def test_problematic_row():
    row = ProblematicRow(
        row_number=1,
        barcode="2015441575701",
        stock_raw="12,5",
        reason=ValidationErrorReason.FRACTIONAL_STOCK,
        details="Fractional stock",
    )
    assert row.reason == ValidationErrorReason.FRACTIONAL_STOCK
    assert row.details == "Fractional stock"


def test_stock_update_validation():
    # Valid
    update = StockUpdate(chrt_id=123, amount=50)
    assert update.amount == 50

    # Invalid: negative
    with pytest.raises(ValidationError):
        StockUpdate(chrt_id=123, amount=-1)

    # Invalid: exceeds max
    with pytest.raises(ValidationError):
        StockUpdate(chrt_id=123, amount=100001)


def test_stock_batch_size_limit():
    # Valid: 1000 items
    items = [StockUpdate(chrt_id=i, amount=10) for i in range(1000)]
    batch = StockBatch(stocks=items)
    assert len(batch.stocks) == 1000

    # Invalid: 1001 items
    items = [StockUpdate(chrt_id=i, amount=10) for i in range(1001)]
    with pytest.raises(ValidationError):
        StockBatch(stocks=items)

    # Invalid: empty
    with pytest.raises(ValidationError):
        StockBatch(stocks=[])


def test_verification_request():
    req = VerificationRequest(chrt_ids=[1, 2, 3])
    assert len(req.chrt_ids) == 3

    # Max 1000
    req = VerificationRequest(chrt_ids=list(range(1000)))
    assert len(req.chrt_ids) == 1000

    # Invalid: 1001
    with pytest.raises(ValidationError):
        VerificationRequest(chrt_ids=list(range(1001)))


def test_verification_result():
    vr = VerificationResult(chrt_id=123, expected=10, actual=10, matched=True)
    assert vr.matched is True

    vr = VerificationResult(chrt_id=123, expected=10, actual=5, matched=False)
    assert vr.matched is False


def test_sync_cycle_result():
    now = datetime.now(UTC)
    result = SyncCycleResult(
        started_at=now,
        finished_at=now,
        rows_read=100,
        rows_valid=95,
        rows_updated=90,
        rows_verified=88,
        rows_skipped=5,
        rows_failed=2,
        mismatches=[],
        errors=[],
        missing_file_timer_active=False,
        status="partial",
    )
    assert result.rows_read == 100
    assert result.status == "partial"


def test_service_status():
    status = ServiceStatus(service_running=True)
    assert status.service_running is True
    assert status.rows_read == 0

    status = ServiceStatus(
        service_running=True,
        rows_read=100,
        rows_updated=90,
        rows_verified=88,
        rows_skipped=5,
        rows_failed=2,
    )
    assert status.rows_read == 100

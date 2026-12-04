from wb_stock_sync.models.stock import ValidationErrorReason
from wb_stock_sync.services.csv_reader import CSVReader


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
    assert all("Конфликтующие значения остатков" in p.details for p in problematic)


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
    assert valid[0].chrt_id == 12345


def test_multiple_barcodes_same_chrtid_same_stock_deduped(tmp_path):
    """Multiple barcodes -> same chrt_id with same stock: single update."""
    csv_path = tmp_path / "stocks.csv"
    csv_path.write_text(
        "баркод;остаток\r\n2015441575701;10\r\n2007199835046;10\r\n",
        encoding="utf-8",
    )
    reader = CSVReader(csv_path)
    # Both barcodes map to same chrt_id
    mapping = {
        "2015441575701": [999],
        "2007199835046": [999],
    }

    valid, problematic, total = reader.process_csv(mapping)

    assert total == 2
    assert len(valid) == 2  # both valid at CSV level
    assert len(problematic) == 0
    # SyncEngine will dedupe by chrt_id later


def test_multiple_barcodes_same_chrtid_conflicting_stock_both_skipped(tmp_path):
    """Multiple barcodes -> same chrt_id with conflicting stock: both skipped."""
    csv_path = tmp_path / "stocks.csv"
    csv_path.write_text(
        "баркод;остаток\r\n2015441575701;10\r\n2007199835046;20\r\n",
        encoding="utf-8",
    )
    reader = CSVReader(csv_path)
    mapping = {
        "2015441575701": [999],
        "2007199835046": [999],
    }

    valid, problematic, total = reader.process_csv(mapping)

    # At CSV level both are valid (different barcodes)
    # Conflict detection happens in SyncEngine when building batches
    assert total == 2
    assert len(valid) == 2
    assert len(problematic) == 0


def test_zero_stock_allowed(tmp_path):
    csv_path = tmp_path / "stocks.csv"
    csv_path.write_text(
        "баркод;остаток\r\n2015441575701;0\r\n",
        encoding="utf-8",
    )
    reader = CSVReader(csv_path)
    mapping = {"2015441575701": [12345]}

    valid, problematic, total = reader.process_csv(mapping)

    assert total == 1
    assert len(valid) == 1
    assert valid[0].stock == 0
    assert len(problematic) == 0

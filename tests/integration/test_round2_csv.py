import pytest

from wb_stock_sync.models.stock import CSVRow, ProblematicRow, ValidationErrorReason
from wb_stock_sync.services.csv_reader import CSVReader

BARCODE = "2015441575701"
MAPPING = {BARCODE: [12345]}
HEADER = "баркод;склад;остаток\r\n"


def _reader(tmp_path, text):
    path = tmp_path / "stocks.csv"
    path.write_bytes(text.encode("utf-8"))
    return CSVReader(path)


def test_same_barcode_can_have_different_amounts_by_warehouse(tmp_path):
    reader = _reader(tmp_path, HEADER + f"{BARCODE};Основной;10\r\n{BARCODE};Химки;20\r\n")

    kind, rows = reader.read_snapshot()
    assert kind == "present"
    assert all(isinstance(row, CSVRow) for row in rows)
    assert [(row.warehouse_id, row.stock_raw) for row in rows] == [(564411, "10"), (853138, "20")]

    valid, problems, total = reader.process_rows(rows, MAPPING)
    assert [(row.warehouse_id, row.chrt_id, row.stock) for row in valid] == [
        (564411, 12345, 10),
        (853138, 12345, 20),
    ]
    assert problems == []
    assert total == 2


@pytest.mark.parametrize("warehouse", ["Неизвестный склад", "химки", "853138", ""])
def test_unrecognized_warehouse_is_an_issue_not_a_stock_row(tmp_path, warehouse):
    reader = _reader(tmp_path, HEADER + f"{BARCODE};{warehouse};20\r\n{BARCODE};Химки;10\r\n")

    kind, rows = reader.read_snapshot()
    assert kind == "present"
    assert isinstance(rows[0], ProblematicRow)

    valid, problems, total = reader.process_rows(rows, MAPPING)
    assert [(row.warehouse_id, row.stock) for row in valid] == [(853138, 10)]
    assert len(problems) == 1
    problem = problems[0]
    assert (problem.row_number, problem.barcode, problem.stock_raw) == (1, BARCODE, "20")
    assert problem.reason.value == "unknown_warehouse"
    assert problem.warehouse_id is None
    expected_detail = warehouse or "не указан"
    assert expected_detail in problem.details
    assert total == 2


def test_processing_rows_rejects_an_unsupported_warehouse_id(tmp_path):
    reader = CSVReader(tmp_path / "stocks.csv")
    row = CSVRow(barcode=BARCODE, stock_raw="10", row_number=1, warehouse_id=999999)

    valid, problems, total = reader.process_rows([row], MAPPING)
    assert valid == []
    assert len(problems) == 1
    assert problems[0].reason.value == "unknown_warehouse"
    assert "999999" in problems[0].details
    assert total == 1


def test_conflicting_duplicates_only_block_their_own_warehouse(tmp_path):
    reader = _reader(
        tmp_path,
        HEADER + f"{BARCODE};Основной;10\r\n{BARCODE};Химки;20\r\n{BARCODE};Основной;30\r\n",
    )

    valid, problems, total = reader.process_csv(MAPPING)
    assert [(row.warehouse_id, row.stock) for row in valid] == [(853138, 20)]
    assert [(issue.row_number, issue.warehouse_id, issue.stock_raw) for issue in problems] == [
        (1, 564411, "10"),
        (3, 564411, "30"),
    ]
    assert all(issue.reason == ValidationErrorReason.CONFLICTING_DUPLICATE for issue in problems)
    assert total == 3


def test_identical_duplicates_are_collapsed_only_within_the_same_warehouse(tmp_path):
    reader = _reader(
        tmp_path,
        HEADER + f"{BARCODE};Химки;10\r\n{BARCODE};Химки;10\r\n{BARCODE};Основной;10\r\n",
    )

    valid, problems, total = reader.process_csv(MAPPING)
    assert [(row.warehouse_id, row.row_number) for row in valid] == [(853138, 1), (564411, 3)]
    assert problems == []
    assert total == 3


def test_legacy_header_defaults_to_main_warehouse(tmp_path):
    reader = _reader(tmp_path, f"баркод;остаток\r\n{BARCODE};10\r\n")

    (raw,) = reader.read_rows()
    assert isinstance(raw, CSVRow)
    assert raw.warehouse_id == 564411

    valid, problems, total = reader.process_csv(MAPPING)
    assert [(row.warehouse_id, row.stock) for row in valid] == [(564411, 10)]
    assert problems == []
    assert total == 1


def test_damaged_three_column_row_does_not_hide_following_row(tmp_path):
    reader = _reader(tmp_path, HEADER + f"{BARCODE};Химки\r\n{BARCODE};Химки;10\r\n")

    valid, problems, total = reader.process_csv(MAPPING)
    assert [(row.row_number, row.warehouse_id) for row in valid] == [(2, 853138)]
    assert [(issue.row_number, issue.reason) for issue in problems] == [
        (1, ValidationErrorReason.MALFORMED_ROW),
    ]
    assert total == 2

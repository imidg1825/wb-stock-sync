import pytest

from wb_stock_sync.models.stock import (
    ProblematicRow,
    ValidatedStockRow,
    ValidationErrorReason,
)
from wb_stock_sync.services.csv_reader import BARCODE_PATTERN, CSVReader


@pytest.fixture
def reader(tmp_path):
    csv_path = tmp_path / "stocks.csv"
    csv_path.write_text("баркод;остаток\r\n2015441575701;10\r\n", encoding="utf-8")
    return CSVReader(csv_path)


def test_barcode_pattern_valid():
    assert BARCODE_PATTERN.match("12345678") is not None
    assert BARCODE_PATTERN.match("12345678901234") is not None
    assert BARCODE_PATTERN.match("1234567") is None  # too short
    assert BARCODE_PATTERN.match("123456789012345") is None  # too long
    assert BARCODE_PATTERN.match("abc12345") is None  # non-digits
    assert BARCODE_PATTERN.match("") is None


def test_validate_valid_row(reader):
    mapping = {"2015441575701": [12345]}

    class Row:
        barcode = "2015441575701"
        stock_raw = "10"
        row_number = 1

    result = reader.validate_row(Row(), mapping)
    assert isinstance(result, ValidatedStockRow)
    assert result.barcode == "2015441575701"
    assert result.stock == 10
    assert result.chrt_id == 12345


@pytest.mark.parametrize(
    "stock_raw,expected_reason",
    [
        ("", ValidationErrorReason.EMPTY_STOCK),
        ("н/а", ValidationErrorReason.NON_NUMERIC_STOCK),
        ("12,5", ValidationErrorReason.FRACTIONAL_STOCK),
        ("-1", ValidationErrorReason.NEGATIVE_STOCK),
        ("100001", ValidationErrorReason.STOCK_EXCEEDS_MAX),
        ("abc", ValidationErrorReason.NON_NUMERIC_STOCK),
        ("12.5", ValidationErrorReason.FRACTIONAL_STOCK),  # dot decimal
    ],
)
def test_validate_invalid_stocks(reader, stock_raw, expected_reason):
    mapping = {"2015441575701": [12345]}

    class Row:
        barcode = "2015441575701"
        row_number = 1

        def __init__(self, stock_raw):
            self.stock_raw = stock_raw

    result = reader.validate_row(Row(stock_raw), mapping)
    assert isinstance(result, ProblematicRow)
    assert result.reason == expected_reason


def test_validate_barcode_not_in_mapping(reader):
    mapping = {}

    class Row:
        barcode = "9999999999999"
        stock_raw = "10"
        row_number = 1

    result = reader.validate_row(Row(), mapping)
    assert isinstance(result, ProblematicRow)
    assert result.reason == ValidationErrorReason.BARCODE_NOT_IN_MAPPING


def test_validate_ambiguous_barcode(reader):
    mapping = {"2015441575701": [111, 222]}

    class Row:
        barcode = "2015441575701"
        stock_raw = "10"
        row_number = 1

    result = reader.validate_row(Row(), mapping)
    assert isinstance(result, ProblematicRow)
    assert result.reason == ValidationErrorReason.AMBIGUOUS_BARCODE
    assert "111" in result.details and "222" in result.details


def test_validate_invalid_barcode_format(reader):
    mapping = {"12345678": [12345]}

    class Row:
        barcode = "abc12345"
        stock_raw = "10"
        row_number = 1

    result = reader.validate_row(Row(), mapping)
    assert isinstance(result, ProblematicRow)
    assert result.reason == ValidationErrorReason.INVALID_BARCODE_FORMAT

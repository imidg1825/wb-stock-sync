import pytest

from wb_stock_sync.services.csv_reader import CSVReader


def test_read_real_csv_format(tmp_path):
    csv_path = tmp_path / "stocks.csv"
    # CRLF, semicolon, UTF-8 with BOM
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


def test_read_csv_without_bom(tmp_path):
    csv_path = tmp_path / "stocks.csv"
    csv_path.write_text(
        "баркод;остаток\r\n2015441575701;10\r\n2007199835046;20\r\n",
        encoding="utf-8",
    )
    reader = CSVReader(csv_path)
    rows = list(reader.read_rows())

    assert len(rows) == 2
    assert rows[0].barcode == "2015441575701"


def test_read_csv_missing_file(tmp_path):
    csv_path = tmp_path / "nonexistent.csv"
    reader = CSVReader(csv_path)

    with pytest.raises(FileNotFoundError):
        list(reader.read_rows())


def test_unavailable_exchange_directory_is_not_a_missing_export(tmp_path):
    with pytest.raises(ValueError, match="Папка обмена"):
        CSVReader(tmp_path / "unavailable" / "stocks.csv").read_snapshot()


def test_read_csv_empty_file(tmp_path):
    csv_path = tmp_path / "stocks.csv"
    csv_path.write_text("", encoding="utf-8")
    reader = CSVReader(csv_path)

    # Empty file - no rows after header (but header is required)
    rows = list(reader.read_rows())
    assert len(rows) == 0


def test_read_csv_header_only(tmp_path):
    csv_path = tmp_path / "stocks.csv"
    csv_path.write_text("баркод;остаток\r\n", encoding="utf-8")
    reader = CSVReader(csv_path)

    rows = list(reader.read_rows())
    assert len(rows) == 0


def test_invalid_header_is_not_an_empty_export(tmp_path):
    path = tmp_path / "stocks.csv"
    path.write_text("не баркод;остаток\n", encoding="utf-8")
    with pytest.raises(ValueError):
        list(CSVReader(path).read_rows())


def test_damaged_rows_do_not_hide_valid_rows(tmp_path):
    path = tmp_path / "stocks.csv"
    path.write_text(
        "баркод;остаток\n2015441575701\n2015441575701;2;extra\n"
        '"broken;4\n\n2015441575701;Infinity\n2015441575701;10\n',
        encoding="utf-8",
    )
    valid, problems, total = CSVReader(path).process_csv({"2015441575701": [123]})
    assert total == 6
    assert [(row.row_number, row.stock) for row in valid] == [(6, 10)]
    assert [row.row_number for row in problems] == [1, 2, 3, 4, 5]


def test_fraction_smaller_than_float_precision_is_not_sent(tmp_path):
    path = tmp_path / "stocks.csv"
    path.write_text("баркод;остаток\n2015441575701;10.000000000000000001\n", encoding="utf-8")
    valid, problems, _ = CSVReader(path).process_csv({"2015441575701": [123]})
    assert valid == []
    assert problems[0].reason.value == "fractional_stock"


def test_unterminated_export_is_not_used_for_updates(tmp_path):
    path = tmp_path / "stocks.csv"
    path.write_text("баркод;остаток\n2015441575701;1", encoding="utf-8")
    with pytest.raises(ValueError, match="запис"):
        CSVReader(path).process_csv({"2015441575701": [123]})


def test_snapshot_rejects_file_that_changes_while_open(tmp_path, monkeypatch):
    from wb_stock_sync.services import csv_reader

    path = tmp_path / "stocks.csv"
    path.write_text("баркод;остаток\n2015441575701;1\n", encoding="utf-8")
    original = csv_reader._signature
    reads = 0

    def update_during_read(stat):
        nonlocal reads
        reads += 1
        if reads == 2:
            path.write_text("баркод;остаток\n2015441575701;100\n", encoding="utf-8")
        return original(stat)

    monkeypatch.setattr(csv_reader, "_signature", update_during_read)
    with pytest.raises(ValueError, match="изменился"):
        CSVReader(path).read_snapshot()

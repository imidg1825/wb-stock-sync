import pytest

from wb_stock_sync.storage.sqlite import SQLiteStorage


@pytest.fixture
def storage(tmp_path):
    return SQLiteStorage(tmp_path / "test.db")


def test_mapping_cache_crud(storage):
    # Set mapping
    storage.set_mapping("2015441575701", [111, 222])

    # Get
    result = storage.get_chrt_ids("2015441575701")
    assert result == [111, 222]

    # Get all
    all_mappings = storage.get_all_mappings()
    assert all_mappings == {"2015441575701": [111, 222]}

    # Update (replaces)
    storage.set_mapping("2015441575701", [333])
    result = storage.get_chrt_ids("2015441575701")
    assert result == [333]

    # Clear
    storage.clear_mapping_cache()
    result = storage.get_chrt_ids("2015441575701")
    assert result == []


def test_sync_history_crud(storage):
    # Create
    sync_id = storage.create_sync_record("2024-01-01T00:00:00Z")
    assert sync_id == 1

    # Finish
    storage.finish_sync_record(
        sync_id=1,
        finished_at="2024-01-01T00:01:00Z",
        status="success",
        rows_read=100,
        rows_valid=95,
        rows_updated=90,
        rows_verified=88,
        rows_skipped=5,
        rows_failed=2,
        missing_file_timer_active=False,
        missing_file_timer_remaining_sec=None,
    )

    # Get last
    last = storage.get_last_sync()
    assert last is not None
    assert last["id"] == 1
    assert last["status"] == "success"
    assert last["rows_read"] == 100


def test_sync_errors_crud(storage):
    storage.create_sync_record("2024-01-01T00:00:00Z")

    storage.add_error(1, "send", "Failed to update", barcode="2015441575701", chrt_id=111)
    storage.add_error(1, "verification", "Mismatch", chrt_id=222)

    errors = storage.get_errors_for_sync(1)
    assert len(errors) == 2
    assert errors[0]["error_type"] == "send"
    assert errors[0]["barcode"] == "2015441575701"
    assert errors[1]["error_type"] == "verification"
    assert errors[1]["chrt_id"] == 222


def test_problematic_rows_crud(storage):
    storage.create_sync_record("2024-01-01T00:00:00Z")

    storage.add_problematic_row(1, 1, "2015441575701", "12,5", "fractional_stock", "Fractional")
    storage.add_problematic_row(1, 2, "2031694743087", "н/а", "non_numeric_stock", "Not a number")

    rows = storage.get_problematic_rows(1)
    assert len(rows) == 2
    assert rows[0]["row_number"] == 1
    assert rows[0]["reason"] == "fractional_stock"
    assert rows[1]["reason"] == "non_numeric_stock"


def test_thread_safety(storage):
    """SQLiteStorage uses thread-local connections."""
    import threading
    import time

    def worker():
        for i in range(10):
            storage.set_mapping(f"barcode_{threading.current_thread().ident}_{i}", [i])
            time.sleep(0.001)

    threads = [threading.Thread(target=worker) for _ in range(5)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    # Verify data integrity
    all_mappings = storage.get_all_mappings()
    assert len(all_mappings) == 50

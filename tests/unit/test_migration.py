"""Regression tests for SQLite schema migration."""

import sqlite3

from wb_stock_sync.storage.sqlite import SQLiteStorage


def test_migration_adds_expected_actual_columns(tmp_path):
    """Test that migration adds expected and actual columns to existing sync_errors table."""
    # Create a database with OLD schema (without expected/actual columns)
    db_path = tmp_path / "old_schema.db"
    conn = sqlite3.connect(db_path)
    conn.execute("""
        CREATE TABLE sync_errors (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            sync_id INTEGER NOT NULL,
            error_type TEXT NOT NULL,
            barcode TEXT,
            chrt_id INTEGER,
            message TEXT NOT NULL,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
    """)
    # Insert some test data
    conn.execute("""
        INSERT INTO sync_errors (sync_id, error_type, barcode, chrt_id, message)
        VALUES (1, 'verification', '2003477364161', 33333, 'Mismatch')
    """)
    conn.commit()
    conn.close()

    # Now open with SQLiteStorage (should trigger migration)
    storage = SQLiteStorage(db_path)

    # Verify columns exist
    conn = sqlite3.connect(db_path)
    cursor = conn.execute("PRAGMA table_info(sync_errors)")
    columns = [row[1] for row in cursor.fetchall()]
    conn.close()

    assert "expected" in columns, "Migration should add 'expected' column"
    assert "actual" in columns, "Migration should add 'actual' column"

    # Verify existing data preserved
    errors = storage.get_errors_for_sync(1)
    assert len(errors) == 1
    assert errors[0]["error_type"] == "verification"
    assert errors[0]["barcode"] == "2003477364161"
    assert errors[0]["chrt_id"] == 33333


def test_migration_is_idempotent(tmp_path):
    """Test that running migration twice doesn't cause errors."""
    db_path = tmp_path / "test.db"

    # First run - create old schema
    conn = sqlite3.connect(db_path)
    conn.execute("""
        CREATE TABLE sync_errors (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            sync_id INTEGER NOT NULL,
            error_type TEXT NOT NULL,
            barcode TEXT,
            chrt_id INTEGER,
            message TEXT NOT NULL,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
    """)
    conn.commit()
    conn.close()

    # First migration
    storage1 = SQLiteStorage(db_path)

    # Second migration (should not fail)
    storage2 = SQLiteStorage(db_path)

    # Verify columns still exist
    conn = sqlite3.connect(db_path)
    cursor = conn.execute("PRAGMA table_info(sync_errors)")
    columns = [row[1] for row in cursor.fetchall()]
    conn.close()

    assert "expected" in columns
    assert "actual" in columns

    # Verify both storages can add errors
    storage1.add_error(1, "verification", "test", "123", 111, 10, 5)
    storage2.add_error(1, "verification", "test2", "456", 222, 20, 15)

    errors = storage1.get_errors_for_sync(1)
    assert len(errors) == 2


def test_migration_preserves_existing_data(tmp_path):
    """Test that migration preserves all existing sync_errors data."""
    db_path = tmp_path / "test.db"

    # Create old schema with data
    conn = sqlite3.connect(db_path)
    conn.execute("""
        CREATE TABLE sync_errors (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            sync_id INTEGER NOT NULL,
            error_type TEXT NOT NULL,
            barcode TEXT,
            chrt_id INTEGER,
            message TEXT NOT NULL,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
    """)
    conn.execute("""
        INSERT INTO sync_errors (sync_id, error_type, barcode, chrt_id, message)
        VALUES (1, 'send', '1234567890123', 111, 'HTTP 500'),
               (1, 'verification', '9876543210987', 222, 'Mismatch'),
               (2, 'read', '5555555555555', 333, 'File not found')
    """)
    conn.commit()
    conn.close()

    # Run migration
    storage = SQLiteStorage(db_path)

    # Verify all data preserved
    errors = storage.get_errors_for_sync(1)
    assert len(errors) == 2
    assert errors[0]["error_type"] == "send"
    assert errors[0]["barcode"] == "1234567890123"
    assert errors[1]["error_type"] == "verification"
    assert errors[1]["barcode"] == "9876543210987"

    errors2 = storage.get_errors_for_sync(2)
    assert len(errors2) == 1
    assert errors2[0]["error_type"] == "read"
    assert errors2[0]["barcode"] == "5555555555555"

    # Verify new columns are nullable (None for old rows)
    conn = sqlite3.connect(db_path)
    cursor = conn.execute("SELECT expected, actual FROM sync_errors WHERE sync_id = 1")
    for row in cursor.fetchall():
        assert row[0] is None  # expected should be NULL for old rows
        assert row[1] is None  # actual should be NULL for old rows
    conn.close()


def test_new_errors_have_expected_actual(tmp_path):
    """Test that new errors inserted after migration have expected/actual values."""
    db_path = tmp_path / "test.db"

    # Create old schema
    conn = sqlite3.connect(db_path)
    conn.execute("""
        CREATE TABLE sync_errors (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            sync_id INTEGER NOT NULL,
            error_type TEXT NOT NULL,
            barcode TEXT,
            chrt_id INTEGER,
            message TEXT NOT NULL,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
    """)
    conn.commit()
    conn.close()

    # Run migration
    storage = SQLiteStorage(db_path)

    # Add new error with expected/actual
    storage.add_error(1, "verification", "Test", "123", 111, 100, 50)

    # Verify expected/actual stored
    conn = sqlite3.connect(db_path)
    cursor = conn.execute("SELECT expected, actual FROM sync_errors WHERE id = 1")
    row = cursor.fetchone()
    conn.close()

    assert row[0] == 100  # expected
    assert row[1] == 50  # actual

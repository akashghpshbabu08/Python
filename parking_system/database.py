"""Database layer: connection handling, schema creation and seed data.

Only SQLite plumbing lives here. Business rules are in services.py and
HTTP handling is in app.py.
"""
import sqlite3
from pathlib import Path

from werkzeug.security import generate_password_hash

DB_PATH = Path(__file__).parent / "parking.db"

# Slots created on first run: 5 car slots (C-01..C-05) and 5 bike slots (B-01..B-05)
CAR_SLOT_COUNT = 5
BIKE_SLOT_COUNT = 5

SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    username        TEXT    NOT NULL UNIQUE,
    password_hash   TEXT    NOT NULL,
    role            TEXT    NOT NULL CHECK (role IN ('attendant', 'manager')),
    failed_attempts INTEGER NOT NULL DEFAULT 0,
    is_locked       INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS slots (
    slot_number    TEXT PRIMARY KEY,                                  -- e.g. C-01, B-01
    slot_type      TEXT NOT NULL CHECK (slot_type IN ('Car', 'Bike')),
    status         TEXT NOT NULL DEFAULT 'Free'
                        CHECK (status IN ('Free', 'Occupied')),
    vehicle_number TEXT,                                              -- NULL when Free
    entry_time     TEXT                                               -- ISO timestamp, NULL when Free
);
"""


def get_connection(db_path=None):
    """Open a SQLite connection that returns rows addressable by column name."""
    conn = sqlite3.connect(str(db_path or DB_PATH))
    conn.row_factory = sqlite3.Row
    return conn


def init_db(db_path=None):
    """Create tables and seed default users and slots (only if empty)."""
    conn = get_connection(db_path)
    try:
        conn.executescript(SCHEMA)

        if conn.execute("SELECT COUNT(*) FROM users").fetchone()[0] == 0:
            # Demo credentials - change these before any real use.
            conn.executemany(
                "INSERT INTO users (username, password_hash, role) VALUES (?, ?, ?)",
                [
                    ("attendant@mallpark", generate_password_hash("attendant@123"), "attendant"),
                    ("manager@mallpark", generate_password_hash("manager@123"), "manager"),
                ],
            )

        if conn.execute("SELECT COUNT(*) FROM slots").fetchone()[0] == 0:
            slots = [(f"C-{i:02d}", "Car") for i in range(1, CAR_SLOT_COUNT + 1)]
            slots += [(f"B-{i:02d}", "Bike") for i in range(1, BIKE_SLOT_COUNT + 1)]
            conn.executemany(
                "INSERT INTO slots (slot_number, slot_type) VALUES (?, ?)", slots
            )

        conn.commit()
    finally:
        conn.close()

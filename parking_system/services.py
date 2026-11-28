"""Business logic: authentication, slot allocation, entry/exit and tariff rules.

Nothing in here knows about Flask or HTML, so every rule can be tested alone.
"""
import math
import re
import sqlite3
from datetime import datetime

from werkzeug.security import check_password_hash

# ---- Business constants ------------------------------------------------------
MAX_FAILED_LOGINS = 3        # 3 consecutive bad passwords lock the account
FIRST_HOUR_FEE = 20          # Rs. for the first (billed) hour
EXTRA_HOUR_FEE = 10          # Rs. for every additional billed hour
MAX_DAILY_FEE = 100          # Rs. ceiling regardless of duration
VEHICLE_TYPES = ("Car", "Bike")
TIME_FORMAT = "%Y-%m-%dT%H:%M"          # format used by <input type="datetime-local">
REG_NUMBER_PATTERN = re.compile(r"^[A-Z0-9]{4,12}$")


class ParkingError(Exception):
    """Raised for any rule violation that should be shown to the user."""


# ==============================================================================
# Authentication
# ==============================================================================
def validate_login(conn, username, password):
    """Check credentials and enforce the 3-strikes lockout.

    Returns the user row on success. Raises ParkingError otherwise.
    """
    user = conn.execute(
        "SELECT * FROM users WHERE username = ?", (username,)
    ).fetchone()

    # Same message for unknown user / wrong password so usernames can't be probed.
    if user is None:
        raise ParkingError("Invalid username or password.")

    # A locked account is rejected even if the password is correct.
    if user["is_locked"]:
        raise ParkingError(
            "Account locked after 3 failed login attempts. Contact an administrator."
        )

    if not check_password_hash(user["password_hash"], password):
        # Count this failure; lock the account when the limit is reached.
        attempts = user["failed_attempts"] + 1
        locked = 1 if attempts >= MAX_FAILED_LOGINS else 0
        conn.execute(
            "UPDATE users SET failed_attempts = ?, is_locked = ? WHERE id = ?",
            (attempts, locked, user["id"]),
        )
        conn.commit()
        if locked:
            raise ParkingError(
                "Account locked after 3 failed login attempts. Contact an administrator."
            )
        remaining = MAX_FAILED_LOGINS - attempts
        raise ParkingError(
            f"Invalid username or password. {remaining} attempt(s) left before lockout."
        )

    # Only *consecutive* failures count, so a good login resets the counter.
    conn.execute("UPDATE users SET failed_attempts = 0 WHERE id = ?", (user["id"],))
    conn.commit()
    return user


def unlock_user(conn, username):
    """Administrative helper: clear a lockout. Returns True if the user exists."""
    cur = conn.execute(
        "UPDATE users SET is_locked = 0, failed_attempts = 0 WHERE username = ?",
        (username,),
    )
    conn.commit()
    return cur.rowcount > 0


# ==============================================================================
# Tariff
# ==============================================================================
def calculate_billed_hours(entry_time, exit_time):
    """Elapsed time rounded UP to whole hours (15 min -> 1 h, 1h10m -> 2 h).

    A stay is always billed for at least one hour.
    """
    seconds = (exit_time - entry_time).total_seconds()
    if seconds < 0:
        raise ParkingError("Exit time cannot be earlier than the entry time.")
    return max(1, math.ceil(seconds / 3600))


def calculate_parking_fee(entry_time, exit_time):
    """Return (billed_hours, fee in Rs.).

    Rs. 20 for the first hour + Rs. 10 per additional hour, capped at Rs. 100.
    """
    hours = calculate_billed_hours(entry_time, exit_time)
    fee = FIRST_HOUR_FEE + (hours - 1) * EXTRA_HOUR_FEE
    return hours, min(fee, MAX_DAILY_FEE)


# ==============================================================================
# Vehicle helpers
# ==============================================================================
def normalise_vehicle_number(raw):
    """Canonical form: upper-case with spaces/hyphens removed.

    'ka 01 ab 1234', 'KA-01-AB-1234' and 'KA01AB1234' are all the same vehicle,
    so the duplicate-entry check cannot be dodged by changing the spacing.
    """
    cleaned = re.sub(r"[\s\-]+", "", (raw or "").upper())
    if not REG_NUMBER_PATTERN.match(cleaned):
        raise ParkingError(
            "Enter a valid registration number (4-12 letters or digits; spaces and hyphens are ignored)."
        )
    return cleaned


def parse_datetime(value):
    """Parse a datetime-local string; raise a friendly error if malformed."""
    try:
        return datetime.strptime(value, TIME_FORMAT)
    except (TypeError, ValueError):
        raise ParkingError("Invalid date/time. Use the date-time picker.")


# ==============================================================================
# Slot allocation / entry / exit
# ==============================================================================
def is_vehicle_inside(conn, vehicle_number):
    """True if this registration number currently occupies a slot."""
    row = conn.execute(
        "SELECT 1 FROM slots WHERE status = 'Occupied' AND vehicle_number = ?",
        (vehicle_number,),
    ).fetchone()
    return row is not None


def allocate_first_free_slot(conn, vehicle_type):
    """Return the first Free slot (lowest slot number) of the given type, or None."""
    return conn.execute(
        "SELECT * FROM slots WHERE slot_type = ? AND status = 'Free' "
        "ORDER BY slot_number LIMIT 1",
        (vehicle_type,),
    ).fetchone()


def register_vehicle_entry(conn, raw_vehicle_number, vehicle_type, entry_time=None):
    """Park a vehicle. Returns (slot_number, entry_time).

    Checks, in order: valid input -> duplicate -> free slot available.
    """
    if vehicle_type not in VEHICLE_TYPES:
        raise ParkingError("Select a vehicle type (Car or Bike).")
    vehicle_number = normalise_vehicle_number(raw_vehicle_number)

    # 1. Duplicate check: the same vehicle cannot be inside twice.
    if is_vehicle_inside(conn, vehicle_number):
        raise ParkingError(f"Vehicle {vehicle_number} is already parked inside.")

    # 2. Slot allocation: first free slot matching the vehicle type.
    slot = allocate_first_free_slot(conn, vehicle_type)

    # 3. Full capacity: deny entry with a clear message.
    if slot is None:
        raise ParkingError(
            f"Entry denied: all {vehicle_type} slots are occupied. Parking is full for {vehicle_type}s."
        )

    # 4. Recording: mark occupied and store the entry timestamp.
    entry_time = entry_time or datetime.now().replace(second=0, microsecond=0)
    # "AND status = 'Free'" guards against two attendants grabbing the same slot.
    cur = conn.execute(
        "UPDATE slots SET status = 'Occupied', vehicle_number = ?, entry_time = ? "
        "WHERE slot_number = ? AND status = 'Free'",
        (vehicle_number, entry_time.isoformat(timespec="minutes"), slot["slot_number"]),
    )
    if cur.rowcount != 1:
        conn.rollback()
        raise ParkingError("Slot was just taken. Please try again.")
    conn.commit()
    return slot["slot_number"], entry_time


def register_vehicle_exit(conn, raw_vehicle_number, exit_time):
    """Process a departure, free the slot and return a receipt dict."""
    vehicle_number = normalise_vehicle_number(raw_vehicle_number)

    slot = conn.execute(
        "SELECT * FROM slots WHERE status = 'Occupied' AND vehicle_number = ?",
        (vehicle_number,),
    ).fetchone()
    if slot is None:
        raise ParkingError(f"Vehicle {vehicle_number} is not currently parked.")

    entry_time = datetime.fromisoformat(slot["entry_time"])
    hours, fee = calculate_parking_fee(entry_time, exit_time)  # validates exit >= entry

    # Slot release: back to Free and clear the vehicle number / entry time.
    conn.execute(
        "UPDATE slots SET status = 'Free', vehicle_number = NULL, entry_time = NULL "
        "WHERE slot_number = ?",
        (slot["slot_number"],),
    )
    conn.commit()

    return {
        "vehicle_number": vehicle_number,
        "slot_number": slot["slot_number"],
        "slot_type": slot["slot_type"],
        "entry_time": entry_time,
        "exit_time": exit_time,
        "billed_hours": hours,
        "fee": fee,
    }


# ==============================================================================
# Reporting
# ==============================================================================
def get_all_slots(conn):
    """Every slot, ordered by type then number (for the attendant's slot table)."""
    return conn.execute(
        "SELECT * FROM slots ORDER BY slot_type DESC, slot_number"
    ).fetchall()


def add_slot(conn, slot_number, vehicle_type):
    """Add a free parking slot. Returns the canonical slot number."""
    if vehicle_type not in VEHICLE_TYPES:
        raise ParkingError("Select a vehicle type (Car or Bike).")

    canonical = re.sub(r"\s+", "-", (slot_number or "").strip().upper())
    canonical = re.sub(r"-+", "-", canonical)
    if not re.fullmatch(r"[A-Z0-9-]{2,20}", canonical):
        raise ParkingError("Enter a valid slot number (2-20 letters, digits or hyphen).")

    prefix = "C" if vehicle_type == "Car" else "B"
    if not canonical.startswith(prefix + "-"):
        raise ParkingError(f"{vehicle_type} slots must use the '{prefix}-' prefix.")

    try:
        conn.execute(
            "INSERT INTO slots (slot_number, slot_type) VALUES (?, ?)",
            (canonical, vehicle_type),
        )
        conn.commit()
    except sqlite3.IntegrityError:
        conn.rollback()
        raise ParkingError(f"Slot {canonical} already exists.")
    return canonical


def get_slot_summary(conn):
    """Free / occupied counts per vehicle type, e.g. {'Car': {'free': 3, 'occupied': 2}, ...}."""
    summary = {t: {"free": 0, "occupied": 0} for t in VEHICLE_TYPES}
    rows = conn.execute(
        "SELECT slot_type, status, COUNT(*) AS n FROM slots GROUP BY slot_type, status"
    ).fetchall()
    for row in rows:
        summary[row["slot_type"]][row["status"].lower()] = row["n"]
    return summary


def get_parked_vehicles(conn, now=None):
    """All currently parked vehicles with slot, arrival time and live fee."""
    now = now or datetime.now()
    rows = conn.execute(
        "SELECT slot_number, slot_type, vehicle_number, entry_time FROM slots "
        "WHERE status = 'Occupied' ORDER BY entry_time, slot_number"
    ).fetchall()
    vehicles = []
    for row in rows:
        entry_time = datetime.fromisoformat(row["entry_time"])
        _hours, fee = calculate_parking_fee(entry_time, now)
        vehicles.append({
            **dict(row),
            "entry_time": entry_time,
            "fee": fee,
        })
    return vehicles


def get_live_amount_summary(conn, now=None):
    """Accrued parking fees grouped by vehicle type plus a grand total."""
    now = now or datetime.now()
    amounts = {t: 0 for t in VEHICLE_TYPES}
    rows = conn.execute(
        "SELECT slot_type, entry_time FROM slots "
        "WHERE status = 'Occupied'"
    ).fetchall()

    for row in rows:
        entry_time = datetime.fromisoformat(row["entry_time"])
        _hours, fee = calculate_parking_fee(entry_time, now)
        amounts[row["slot_type"]] += fee

    amounts["Total"] = sum(amounts.values())
    return amounts

"""SQLite storage. One connection, guarded by a lock; the app is mostly single-threaded asyncio."""
import os
import json
import sqlite3
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

SCHEMA = """
CREATE TABLE IF NOT EXISTS extension_assessment_cache (
    reservation_id INTEGER NOT NULL,
    mode TEXT NOT NULL,
    context TEXT NOT NULL,
    digest TEXT NOT NULL,
    message_count INTEGER NOT NULL,
    assessment TEXT NOT NULL,
    PRIMARY KEY (reservation_id, mode)
);

CREATE TABLE IF NOT EXISTS extension_live_inquiries (
    id INTEGER PRIMARY KEY,
    listing_id INTEGER NOT NULL,
    received_at TEXT NOT NULL,
    attempts INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS extension_live_holds (
    listing_id INTEGER NOT NULL,
    night TEXT NOT NULL,
    reservation_id INTEGER NOT NULL,
    marker TEXT NOT NULL,
    original_note TEXT NOT NULL,
    hold_label TEXT,
    PRIMARY KEY (listing_id, night)
);
CREATE TABLE IF NOT EXISTS extension_status_notes (
    reservation_id INTEGER PRIMARY KEY,
    listing_id INTEGER NOT NULL,
    night TEXT NOT NULL,
    note TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS extension_prompt_deliveries (
    reservation_id INTEGER NOT NULL,
    checkout TEXT NOT NULL,
    prompt TEXT NOT NULL,
    channel TEXT NOT NULL,
    PRIMARY KEY (reservation_id, checkout, prompt, channel)
);
CREATE TABLE IF NOT EXISTS extension_live_messages (
    reservation_id INTEGER NOT NULL,
    checkout TEXT NOT NULL,
    PRIMARY KEY (reservation_id, checkout)
);
CREATE TABLE IF NOT EXISTS extension_messages (
    id INTEGER PRIMARY KEY,
    reservation_id INTEGER NOT NULL,
    processed INTEGER NOT NULL DEFAULT 0,
    attempts INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS extension_rates (
    listing_id INTEGER NOT NULL,
    night TEXT NOT NULL,
    rate TEXT NOT NULL,
    applied INTEGER NOT NULL DEFAULT 0,
    captured_on TEXT,
    snapshot_rate TEXT,
    restored_on TEXT,
    tracking INTEGER NOT NULL DEFAULT 1,
    base_rate TEXT,
    reservation_id INTEGER,
    guest_key TEXT,
    use_stay_average INTEGER NOT NULL DEFAULT 0,
    stay_average_rate TEXT,
    owner TEXT,
    checkout_night TEXT,
    checkout_cleanup INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (listing_id, night)
);
CREATE TABLE IF NOT EXISTS extension_price_windows (
    listing_id INTEGER NOT NULL,
    night TEXT NOT NULL,
    starts_at REAL NOT NULL,
    cutoff REAL NOT NULL,
    PRIMARY KEY (listing_id, night, cutoff)
);
CREATE TABLE IF NOT EXISTS extension_checkout_holds (
    listing_id INTEGER NOT NULL,
    night TEXT NOT NULL,
    reservation_id INTEGER NOT NULL,
    checkout_at TEXT NOT NULL,
    original_note TEXT NOT NULL,
    PRIMARY KEY (listing_id, night)
);
CREATE TABLE IF NOT EXISTS extension_checkout_reviews (
    listing_id INTEGER NOT NULL,
    reservation_id INTEGER NOT NULL,
    old_checkout TEXT NOT NULL,
    PRIMARY KEY (listing_id, reservation_id, old_checkout)
);
CREATE TABLE IF NOT EXISTS extension_booking_events (
    reservation_id INTEGER NOT NULL,
    listing_id INTEGER NOT NULL,
    arrival TEXT NOT NULL,
    departure TEXT NOT NULL,
    guest_key TEXT,
    booked_at REAL NOT NULL,
    currency TEXT NOT NULL,
    PRIMARY KEY (reservation_id, listing_id, arrival, departure, booked_at)
);
CREATE TABLE IF NOT EXISTS extension_booked_nights (
    listing_id INTEGER NOT NULL,
    night TEXT NOT NULL,
    reservation_id INTEGER NOT NULL,
    currency TEXT NOT NULL,
    net_rent TEXT NOT NULL,
    rent_increase TEXT NOT NULL,
    PRIMARY KEY (listing_id, night)
);
CREATE TABLE IF NOT EXISTS pricing_simulations (
    id INTEGER PRIMARY KEY,
    created_at TEXT NOT NULL,
    property_id INTEGER NOT NULL,
    simulation_at TEXT NOT NULL,
    config_json TEXT NOT NULL,
    rows_json TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS holiday_calendar_changes (
    listing_id INTEGER NOT NULL,
    night TEXT NOT NULL,
    field TEXT NOT NULL,
    original_note TEXT NOT NULL,
    PRIMARY KEY (listing_id, night, field)
);

CREATE TABLE IF NOT EXISTS properties (
    id INTEGER PRIMARY KEY,
    hostaway_listing_id INTEGER UNIQUE,
    hostaway_name TEXT,
    name TEXT NOT NULL,
    active INTEGER NOT NULL DEFAULT 1,
    lock_automation INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS locks (
    id INTEGER PRIMARY KEY,
    entity_id TEXT NOT NULL UNIQUE,
    name TEXT,
    state TEXT,
    property_id INTEGER REFERENCES properties(id) ON DELETE SET NULL,
    match_source TEXT,
    code_hashes TEXT,
    code_names TEXT,
    codes_read_at TEXT,
    codes_error TEXT,
    seen_at TEXT
);

CREATE TABLE IF NOT EXISTS reservations (
    id INTEGER PRIMARY KEY,
    listing_id INTEGER NOT NULL,
    guest_name TEXT,
    status TEXT NOT NULL,
    active INTEGER NOT NULL,
    arrival_date TEXT NOT NULL,
    departure_date TEXT NOT NULL,
    check_in_at TEXT NOT NULL,
    check_out_at TEXT NOT NULL,
    door_code TEXT,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS reservations_listing ON reservations(listing_id, check_in_at);
CREATE TABLE IF NOT EXISTS door_code_guards (
    reservation_id INTEGER PRIMARY KEY,
    listing_id INTEGER NOT NULL,
    state TEXT NOT NULL,
    code TEXT,
    message_id INTEGER,
    next_scan REAL NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS events (
    id INTEGER PRIMARY KEY,
    at TEXT NOT NULL,
    level TEXT NOT NULL,
    kind TEXT NOT NULL,
    property_id INTEGER,
    reservation_id INTEGER,
    message TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS events_at ON events(at);

CREATE TABLE IF NOT EXISTS monthly_discount_savings (
    reservation_id INTEGER PRIMARY KEY,
    event_id INTEGER NOT NULL,
    owner TEXT NOT NULL,
    guest TEXT NOT NULL,
    alteration_date TEXT,
    savings_cents INTEGER,
    reason TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS settings (
    key TEXT PRIMARY KEY,
    value TEXT
);

CREATE TABLE IF NOT EXISTS guest_notices (
    reservation_id INTEGER PRIMARY KEY,
    property_id INTEGER,
    sent_at TEXT NOT NULL,
    delivered INTEGER NOT NULL,
    message TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS staff_alert_events (
    event_key TEXT PRIMARY KEY,
    payload TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS staff_alert_deliveries (
    id INTEGER PRIMARY KEY,
    event_key TEXT NOT NULL,
    recipient_id INTEGER,
    channel TEXT NOT NULL,
    destination TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending',
    attempts INTEGER NOT NULL DEFAULT 0,
    next_attempt_at TEXT NOT NULL,
    sent_at TEXT,
    last_error TEXT,
    UNIQUE(event_key,channel,destination)
);
CREATE INDEX IF NOT EXISTS staff_alert_due ON staff_alert_deliveries(status,channel,next_attempt_at);
CREATE TABLE IF NOT EXISTS alerts_sent (
    key TEXT PRIMARY KEY,
    at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS staff (
    id INTEGER PRIMARY KEY,
    name TEXT NOT NULL UNIQUE,
    code TEXT NOT NULL,
    active INTEGER NOT NULL DEFAULT 1
);

CREATE TABLE IF NOT EXISTS alert_recipients (
    id INTEGER PRIMARY KEY,
    name TEXT NOT NULL,
    target TEXT NOT NULL,
    active INTEGER NOT NULL DEFAULT 1
);

CREATE TABLE IF NOT EXISTS preview_codes (
    id INTEGER PRIMARY KEY,
    property_id INTEGER NOT NULL REFERENCES properties(id) ON DELETE CASCADE,
    label TEXT NOT NULL,
    code TEXT NOT NULL,
    expires_at TEXT NOT NULL,   -- UTC, same format as next_check_at; the lock logic removes the code after this
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS thermostat_stay_pauses (
    reservation_id INTEGER PRIMARY KEY,
    source TEXT NOT NULL,
    reason TEXT NOT NULL,
    paused_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS thermostat_note_updates (
    reservation_id INTEGER PRIMARY KEY,
    attempts INTEGER NOT NULL DEFAULT 0,
    next_attempt_at TEXT NOT NULL,
    synced_at TEXT,
    last_error TEXT
);
CREATE TABLE IF NOT EXISTS thermostat_daily_checks (
    thermostat_id INTEGER NOT NULL,
    reservation_id INTEGER NOT NULL,
    local_date TEXT NOT NULL,
    result TEXT NOT NULL,
    PRIMARY KEY(thermostat_id, reservation_id, local_date)
);

CREATE TABLE IF NOT EXISTS thermostat_daily_mode_changes (
    thermostat_id INTEGER NOT NULL,
    reservation_id INTEGER NOT NULL,
    local_date TEXT NOT NULL,
    desired_mode TEXT NOT NULL,
    target INTEGER NOT NULL,
    requested_at TEXT NOT NULL,
    PRIMARY KEY (thermostat_id, reservation_id, local_date)
);

CREATE TABLE IF NOT EXISTS thermostats (
    id INTEGER PRIMARY KEY,
    entity_id TEXT NOT NULL UNIQUE,
    name TEXT,
    state TEXT,              -- HVAC mode (heat, cool, heat_cool, auto, off) or unavailable
    property_id INTEGER REFERENCES properties(id) ON DELETE SET NULL,
    match_source TEXT,
    current_temp REAL,
    target_temp REAL,
    target_low REAL,
    target_high REAL,
    hvac_action TEXT,
    fan_mode TEXT,
    offline_since TEXT,
    last_mode TEXT,          -- occupied | vacant: what we last set successfully
    last_applied_at TEXT,
    fail_count INTEGER NOT NULL DEFAULT 0,
    last_error TEXT,
    seen_at TEXT
);
"""

# Columns added after the first release; applied to existing databases on start.
MIGRATIONS = {
    "extension_rates": {
        "checkout_night": "TEXT",
        "checkout_cleanup": "INTEGER NOT NULL DEFAULT 0",
        "verified_rate": "TEXT",
        "verified_at": "TEXT",
        "written_at": "TEXT",
    },
    "extension_live_holds": {"hold_label": "TEXT", "checkout_date": "TEXT"},
    "staff": {
        "owner_scope": "TEXT NOT NULL DEFAULT ''",
    },
    "alert_recipients": {
        "email": "TEXT NOT NULL DEFAULT ''",
        "owners": "TEXT NOT NULL DEFAULT 'Mike,Kurt'",
        "alert_types": "TEXT NOT NULL DEFAULT 'all'",
    },
    "thermostats": {
        "min_temp": "REAL",        # the range Home Assistant says the device accepts
        "max_temp": "REAL",
        "retry_after": "TEXT",     # a failed change waits until then before it is tried again
        "last_reservation_id": "INTEGER",  # stay we last set occupied for; a new booking after 3pm still gets 72°
    },
    "reservations": {
        "owner_scope": "TEXT NOT NULL DEFAULT ''",
        "override_code": "TEXT",   # a code staff typed for the guest; replaces Hostaway's and survives syncs
    },
    "properties": {
        "owner_scope": "TEXT NOT NULL DEFAULT ''",
        "backup_code": "TEXT",
        "backup_used_by": "INTEGER",
        "address": "TEXT",
        "thermostat_automation": "INTEGER NOT NULL DEFAULT 0",
    },
    "locks": {
        "battery": "INTEGER",
        "next_check_at": "TEXT",
        "fail_count": "INTEGER NOT NULL DEFAULT 0",
        "last_error": "TEXT",
        "last_reconciled_at": "TEXT",
    },
}


def utcnow() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class DB:
    def __init__(self, path: str):
        if path != ":memory:":
            Path(path).parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(path, check_same_thread=False, isolation_level=None)
        if path != ':memory:':
            for protected in (path, str(path) + '-wal', str(path) + '-shm'):
                if Path(protected).exists():
                    os.chmod(protected, 0o600)
        self._conn.row_factory = sqlite3.Row
        self._lock = threading.Lock()
        with self._lock:
            self._conn.execute("PRAGMA journal_mode=WAL")
            self._conn.execute("PRAGMA foreign_keys=ON")
            self._conn.executescript(SCHEMA)
            for table, columns in MIGRATIONS.items():
                have = {row[1] for row in self._conn.execute(f"PRAGMA table_info({table})")}
                for column, ddl in columns.items():
                    if column not in have:
                        self._conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {ddl}")

    def query(self, sql: str, args: tuple = ()) -> list[dict[str, Any]]:
        with self._lock:
            return [dict(row) for row in self._conn.execute(sql, args).fetchall()]

    def one(self, sql: str, args: tuple = ()) -> dict[str, Any] | None:
        rows = self.query(sql, args)
        return rows[0] if rows else None

    def execute(self, sql: str, args: tuple = ()) -> int:
        with self._lock:
            return self._conn.execute(sql, args).lastrowid

    def get_setting(self, key: str, default: str | None = None) -> str | None:
        row = self.one("SELECT value FROM settings WHERE key = ?", (key,))
        return row["value"] if row else default

    def set_setting(self, key: str, value: str) -> None:
        self.execute(
            "INSERT INTO settings(key, value) VALUES(?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (key, value),
        )

    def set_settings(self, values: dict[str, str]) -> None:
        """Commit related connection settings together, including their secret and enable switch."""
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                self._conn.executemany(
                    "INSERT INTO settings(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                    list(values.items()))
                self._conn.execute("COMMIT")
            except BaseException:
                self._conn.execute("ROLLBACK")
                raise

    def get_int(self, key: str, default: int) -> int:
        try:
            return int(self.get_setting(key, str(default)))
        except (TypeError, ValueError):
            return default

    def get_bool(self, key: str, default: bool = False) -> bool:
        return self.get_setting(key, "1" if default else "0") == "1"

    def log(self, kind: str, message: str, *, level: str = "info",
            property_id: int | None = None, reservation_id: int | None = None) -> None:
        self.execute(
            "INSERT INTO events(at, level, kind, property_id, reservation_id, message) "
            "VALUES(?, ?, ?, ?, ?, ?)",
            (utcnow(), level, kind, property_id, reservation_id, message),
        )

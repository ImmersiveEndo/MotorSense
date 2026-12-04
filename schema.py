"""The database layout, and opening the (encrypted) database. Shared by every platform's capture
and by the analysis, which never needs the capture code itself."""

import os

from config import DB_PATH as DEFAULT_DB  # noqa: F401  (re-exported)

SCHEMA_VERSION = 1

SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (
    key   TEXT PRIMARY KEY,
    value TEXT
);
CREATE TABLE IF NOT EXISTS sessions (
    id              INTEGER PRIMARY KEY,
    start_wall_ns   INTEGER NOT NULL,   -- Unix time (ns) at which t_ns == 0
    end_wall_ns     INTEGER,            -- updated on every flush, so survives crashes
    capture_version TEXT,
    host_json       TEXT,               -- OS / Python version
    system_json     TEXT                -- pointer settings, accel curve, monitors at start
);
CREATE TABLE IF NOT EXISTS devices (
    id                 INTEGER PRIMARY KEY,
    name               TEXT UNIQUE,     -- Windows device path (stable across sessions)
    info_json          TEXT,
    first_seen_wall_ns INTEGER
);
-- One row per raw report from the hardware.
CREATE TABLE IF NOT EXISTS mouse_events (
    session_id   INTEGER NOT NULL,
    t_ns         INTEGER NOT NULL,      -- perf_counter ns since session start, taken on receipt
    msg_ms       INTEGER,               -- Windows message tick (ms, ~16 ms resolution, wraps)
    device_id    INTEGER,               -- devices.id
    move_flags   INTEGER,               -- RAWMOUSE.usFlags (bit 0 = absolute coordinates)
    dx           INTEGER,               -- raw device counts, before pointer acceleration
    dy           INTEGER,
    button_flags INTEGER,               -- RI_MOUSE_* transitions
    button_data  INTEGER,               -- wheel delta (signed) when a wheel flag is set
    cursor_x     INTEGER,               -- on-screen cursor, physical pixels
    cursor_y     INTEGER,
    extra        INTEGER                -- RAWMOUSE.ulExtraInformation
);
-- One row per raw HID report from a precision touchpad (decode with touchpad.py
-- using devices.info_json -> preparsed_hex). Holds per-finger X/Y in device units.
CREATE TABLE IF NOT EXISTS hid_reports (
    session_id INTEGER NOT NULL,
    t_ns       INTEGER NOT NULL,
    device_id  INTEGER,
    report     BLOB NOT NULL
);
-- Keystroke timing (only if the user opted in). Which key was pressed is never stored:
-- only how long a key was held and the gap since the previous key went down.
CREATE TABLE IF NOT EXISTS key_events (
    session_id  INTEGER NOT NULL,
    t_ns        INTEGER NOT NULL,      -- key-down time
    device_id   INTEGER,
    hold_ms     REAL NOT NULL,
    flight_ms   REAL,                  -- since the previous key-down (NULL after a pause > 2 s)
    is_modifier INTEGER NOT NULL
);
-- Non-movement context: foreground app, device plug/unplug, settings changes.
CREATE TABLE IF NOT EXISTS context_events (
    session_id INTEGER NOT NULL,
    t_ns       INTEGER NOT NULL,
    kind       TEXT NOT NULL,
    value      TEXT
);
"""


def open_db(path):
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    import db
    conn = db.connect(path, check_same_thread=False, timeout=30)   # encrypted (see db.py)
    conn.execute("PRAGMA journal_mode=WAL")   # lets the app read while capture writes
    conn.execute("PRAGMA synchronous=NORMAL")
    conn.executescript(SCHEMA)
    row = conn.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()
    if row is None:
        conn.execute("INSERT INTO meta VALUES ('schema_version', ?)", (str(SCHEMA_VERSION),))
    elif int(row[0]) != SCHEMA_VERSION:
        conn.close()
        raise RuntimeError(f"{path} uses schema v{row[0]}, this capture writes v{SCHEMA_VERSION}")
    conn.commit()
    return conn

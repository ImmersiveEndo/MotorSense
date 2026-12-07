"""The database layout, and opening the (encrypted) database. Shared by every platform's capture
and by the analysis, which never needs the capture code itself."""

import os

from config import DB_PATH as DEFAULT_DB  # noqa: F401  (re-exported)

SCHEMA_VERSION = 2   # 2: raw input in compressed chunks (rawstore.py)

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
-- Raw mouse / touchpad input lives in raw_chunks (see rawstore.py): compressed chunks,
-- about a tenth of the size of one row per event.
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
    import rawstore
    conn = db.connect(path, check_same_thread=False, timeout=30)   # encrypted (see db.py)
    if conn.execute("SELECT COUNT(*) FROM sqlite_master").fetchone()[0] == 0:
        # A new database: let deleted data give its space back (see maintenance.py).
        conn.execute("PRAGMA auto_vacuum=INCREMENTAL")
    conn.execute("PRAGMA journal_mode=WAL")   # lets the app read while capture writes
    conn.execute("PRAGMA synchronous=NORMAL")
    conn.executescript(SCHEMA)
    rawstore.ensure_schema(conn)
    import maintenance
    maintenance.ensure_archive(conn)
    import scaling
    scaling.ensure_schema(conn)
    import checkin
    checkin.ensure_schema(conn)
    row = conn.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()
    if row is None:
        conn.execute("INSERT INTO meta VALUES ('schema_version', ?)", (str(SCHEMA_VERSION),))
    elif int(row[0]) == 1:
        conn.commit()
        _migrate_v1(conn)
    elif int(row[0]) != SCHEMA_VERSION:
        conn.close()
        raise RuntimeError(f"{path} uses schema v{row[0]}, this version of MotorSense reads v{SCHEMA_VERSION}")
    conn.commit()
    return conn


V1_MIGRATE_BATCH = 200_000


def _migrate_v1(conn):
    """v1 stored one row per raw event; move it all into compressed chunks, then shrink the file.

    Feature extraction remembered how far it had got by row id; that becomes a time. Pointer
    movement Windows made up from the touchpad (no device handle) is dropped, as capture now
    does: the touchpad's own reports are the real data, and its clicks are kept.
    """
    import logging
    import numpy as np
    import rawstore
    log = logging.getLogger(__name__)
    log.info("Converting raw input to compressed storage (one-time)")
    tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    has_state = "extract_state" in tables
    state = {}
    if has_state:
        cols = [r[1] for r in conn.execute("PRAGMA table_info(extract_state)")]
        if "last_rowid" in cols:
            state = {(sid, src): rid for sid, src, rid in conn.execute("SELECT session_id, source, last_rowid FROM extract_state")}
    no_handle = {r[0] for r in conn.execute("SELECT id FROM devices WHERE name='<no device handle>'")}
    new_state = {}
    plans = []
    if "hid_reports" in tables:
        plans.append(("hid", "hid", "SELECT rowid, t_ns, report FROM hid_reports WHERE session_id=? AND device_id IS ?"
                      " AND rowid > ? ORDER BY rowid LIMIT ?", "hid_reports"))
    if "mouse_events" in tables:
        plans.append(("mouse", "mouse", "SELECT rowid, t_ns, msg_ms, move_flags, dx, dy, button_flags, button_data,"
                      " cursor_x, cursor_y, extra FROM mouse_events WHERE session_id=? AND device_id IS ?"
                      " AND rowid > ? ORDER BY rowid LIMIT ?", "mouse_events"))
    for kind, prefix, sql, table in plans:
        pairs = conn.execute(f"SELECT DISTINCT session_id, device_id FROM {table}").fetchall()
        for sid, device_id in pairs:
            wanted = state.get((sid, f"{prefix}:{device_id}"))
            last_rowid, last_us = 0, None
            while True:
                rows = conn.execute(sql, (sid, device_id, last_rowid, V1_MIGRATE_BATCH)).fetchall()
                if not rows:
                    break
                rowids = np.array([r[0] for r in rows], np.int64)
                t_us = rawstore._times_us(np.array([r[1] for r in rows], np.int64))
                if last_us is not None:
                    t_us = rawstore._times_us(np.concatenate(([last_us * 1000], t_us * 1000)))[1:]
                if wanted is not None:
                    hit = np.flatnonzero(rowids <= wanted)
                    if len(hit):
                        new_state[(sid, f"{prefix}:{device_id}")] = int(t_us[hit[-1]]) * 1000
                if kind == "hid":
                    payload = [r[2] for r in rows]
                    keep = np.ones(len(rows), bool)
                else:
                    payload = np.array([r[2:] for r in rows], np.int64)
                    keep = np.ones(len(rows), bool)
                    if device_id in no_handle:
                        keep = payload[:, 4] != 0               # button / wheel rows only
                idx = np.flatnonzero(keep)
                # One chunk per 30 s of input.
                if len(idx):
                    bounds = np.flatnonzero(np.diff(t_us[idx] // (rawstore.COMPACT_SPAN_NS // 1000))) + 1
                    for part in np.split(idx, bounds):
                        rows_out = [payload[i] for i in part] if kind == "hid" else payload[part]
                        rawstore._write(conn, sid, device_id, kind, t_us[part], rows_out)
                last_rowid, last_us = int(rowids[-1]), int(t_us[-1])
                conn.commit()
            if wanted is not None and (sid, f"{prefix}:{device_id}") not in new_state:
                new_state[(sid, f"{prefix}:{device_id}")] = -1
    if has_state:
        conn.execute("DROP TABLE extract_state")
        conn.execute("CREATE TABLE extract_state (session_id INTEGER NOT NULL, source TEXT NOT NULL,"
                     " last_t_ns INTEGER NOT NULL, PRIMARY KEY (session_id, source))")
        conn.executemany("INSERT INTO extract_state VALUES (?,?,?)",
                         [(sid, src, t) for (sid, src), t in new_state.items()])
    conn.execute("DROP TABLE IF EXISTS hid_reports")
    conn.execute("DROP TABLE IF EXISTS mouse_events")
    conn.execute("INSERT OR REPLACE INTO meta VALUES ('schema_version', ?)", (str(SCHEMA_VERSION),))
    conn.commit()
    # Give the space back: VACUUM rewrites the file, and incremental auto-vacuum from now on.
    conn.execute("PRAGMA auto_vacuum=INCREMENTAL")
    conn.execute("VACUUM")
    log.info("Raw input converted")

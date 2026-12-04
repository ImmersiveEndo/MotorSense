import os
import sqlite3
import sys

import numpy as np

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import features  # noqa: E402
import maintenance  # noqa: E402
import rawstore as R  # noqa: E402
import schema  # noqa: E402


def mem():
    conn = sqlite3.connect(":memory:")
    R.ensure_schema(conn)
    return conn


def test_hid_and_mouse_round_trip_exactly():
    rng = np.random.default_rng(0)
    conn = mem()
    w = R.Writer(1)
    reports, mouse, t_h, t_m = [], [], [], []
    for i in range(1000):
        r = bytes(rng.integers(0, 256, 30, dtype=np.uint8)) if i % 7 == 0 else bytes([i % 256] * 30)
        t = 10**9 + i * 8_000_123
        w.add("hid", 2, t, r)
        reports.append(r)
        t_h.append(t)
        row = (i, 0, int(rng.integers(-5, 6)), int(rng.integers(-5, 6)), 0, 0, 900 + i, 400, 4283520906)
        w.add("mouse", 6, t + 1000, row)
        mouse.append(row)
        t_m.append(t + 1000)
        if i % 50 == 0:
            w.flush(conn)
    w.flush(conn)
    t, got = R.read(conn, 1, 2, "hid")
    assert got == reports and np.abs(t - np.array(t_h)).max() < 1000
    t, got = R.read(conn, 1, 6, "mouse")
    assert (got == np.array(mouse)).all() and (np.diff(t) > 0).all()
    assert R.compact(conn) > 0                               # merged into fewer, longer chunks
    t2, got2 = R.read(conn, 1, 6, "mouse")
    assert (t2 == t).all() and (got2 == got).all()
    assert R.read(conn, 1, 2, "hid")[1] == reports


def test_reading_windows_and_after():
    conn = mem()
    R.append(conn, 1, 1, "mouse", [1000, 2000, 2000, 5000], [(0,) * 9] * 4)   # a duplicate time
    t, rows = R.read(conn, 1, 1, "mouse")
    assert list(t) == [1000, 2000, 3000, 5000]               # made strictly increasing (µs steps)
    assert list(R.read(conn, 1, 1, "mouse", after=2000)[0]) == [3000, 5000]
    assert list(R.read(conn, 1, 1, "mouse", t_from=2000, t_to=3000)[0]) == [2000, 3000]
    R.append(conn, 1, 1, "mouse", [4000], [(0,) * 9])        # earlier than what's stored: moved after it
    assert R.read(conn, 1, 1, "mouse")[0][-1] == 6000


def test_compaction_leaves_the_live_stretch_alone():
    conn = mem()
    w = R.Writer(1)
    for i in range(400):                                    # 400 s of one event per second
        w.add("mouse", 1, i * 10**9, (0,) * 9)
        w.flush(conn)
    R.compact(conn, {1: 400 * 10**9})
    spans = conn.execute("SELECT t0_ns, t1_ns FROM raw_chunks ORDER BY t0_ns").fetchall()
    assert all(b - a <= R.COMPACT_SPAN_NS for a, b in spans)
    recent = [a for a, b in spans if b >= (400 - 120) * 10**9]
    assert len(recent) >= 100                                # the last two minutes are untouched
    assert len(spans) < 160


def test_old_databases_are_converted(tmp_path):
    path = str(tmp_path / "old.db")
    conn = schema.open_db(path)
    # Make it look like a version 1 database: one row per event, extraction state by row id.
    conn.execute("UPDATE meta SET value='1' WHERE key='schema_version'")
    conn.executescript("""
        CREATE TABLE mouse_events (session_id INTEGER, t_ns INTEGER, msg_ms INTEGER, device_id INTEGER,
            move_flags INTEGER, dx INTEGER, dy INTEGER, button_flags INTEGER, button_data INTEGER,
            cursor_x INTEGER, cursor_y INTEGER, extra INTEGER);
        CREATE TABLE hid_reports (session_id INTEGER, t_ns INTEGER, device_id INTEGER, report BLOB);
        CREATE TABLE extract_state (session_id INTEGER, source TEXT, last_rowid INTEGER,
            PRIMARY KEY (session_id, source));
    """)
    conn.execute("INSERT INTO sessions (id, start_wall_ns, end_wall_ns, system_json) VALUES (1, 0, 10, '{}')")
    conn.execute("INSERT INTO devices (id, name, info_json) VALUES (5, '<no device handle>', '{}')")
    conn.execute("INSERT INTO devices (id, name, info_json) VALUES (6, 'mouse', '{}')")
    conn.execute("INSERT INTO devices (id, name, info_json) VALUES (2, 'touchpad', '{}')")
    for i in range(300):
        conn.execute("INSERT INTO mouse_events VALUES (1,?,0,6,0,1,0,0,0,0,0,0)", (i * 10**6,))
        conn.execute("INSERT INTO mouse_events VALUES (1,?,0,5,0,1,0,?,0,0,0,0)", (i * 10**6 + 1, 1 if i == 9 else 0))
        conn.execute("INSERT INTO hid_reports VALUES (1,?,2,?)", (i * 10**6, bytes([i % 256]) * 30))
    rowid_100 = conn.execute("SELECT rowid FROM mouse_events WHERE device_id=6 AND t_ns=?", (100 * 10**6,)).fetchone()[0]
    conn.execute("INSERT INTO extract_state VALUES (1, 'mouse:6', ?)", (rowid_100,))
    conn.commit()
    conn.close()

    conn = schema.open_db(path)                              # converts
    tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    assert "mouse_events" not in tables and "hid_reports" not in tables
    assert conn.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()[0] == "2"
    t, rows = R.read(conn, 1, 6, "mouse")
    assert len(t) == 300 and rows[:, 2].sum() == 300
    t, rows = R.read(conn, 1, 5, "mouse")
    assert len(t) == 1 and rows[0, 4] == 1                    # only the touchpad's click survives
    t, reports = R.read(conn, 1, 2, "hid")
    assert reports[7] == bytes([7]) * 30 and len(reports) == 300
    state = conn.execute("SELECT last_t_ns FROM extract_state WHERE source='mouse:6'").fetchone()[0]
    assert state == 100 * 10**6                               # row id became the row's time
    assert conn.execute("PRAGMA auto_vacuum").fetchone()[0] == 2
    conn.close()
    assert features.extract(path, now_wall_ns=10**15) is not None


def test_pruning_gives_space_back(tmp_path):
    path = str(tmp_path / "p.db")
    conn = schema.open_db(path)
    features._ensure_schema(conn, rebuild=False)
    conn.execute("INSERT INTO sessions (id, start_wall_ns, end_wall_ns, system_json) VALUES (1, 0, 1, '{}')")
    rng = np.random.default_rng(1)
    w = R.Writer(1)
    for i in range(200_000):
        w.add("hid", 2, i * 8 * 10**6, bytes(rng.integers(0, 256, 30, dtype=np.uint8)))
    w.flush(conn)
    conn.execute("INSERT INTO extract_state VALUES (1, 'hid:2', ?)", (R.last_time(conn, 1, 2, "hid"),))
    conn.commit()
    conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    before = os.path.getsize(path)
    assert maintenance.prune_raw(conn, retention_days=1, now_ns=10 * 86400 * 10**9) == 1
    conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    assert os.path.getsize(path) < before / 3

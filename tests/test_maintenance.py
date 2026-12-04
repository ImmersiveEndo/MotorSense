"""Keeping the database small without losing anything that matters: the capture writer's
transactions, re-extraction after an extractor update, and archiving old measurements."""

import os
import sqlite3
import sys
from datetime import date, datetime, time as dtime, timedelta

import numpy as np

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import baseline as B  # noqa: E402
import capture_common as C  # noqa: E402
import features as F  # noqa: E402
import maintenance as M  # noqa: E402
import rawstore as R  # noqa: E402
import report  # noqa: E402
from schema import open_db  # noqa: E402


class FlakyConn:
    """A connection whose key_events insert fails once, like a briefly locked database."""

    def __init__(self, conn):
        self.conn, self.fail = conn, True

    def execute(self, *a):
        return self.conn.execute(*a)

    def executemany(self, sql, rows):
        if self.fail and "key_events" in sql:
            self.fail = False
            raise sqlite3.OperationalError("database is locked")
        return self.conn.executemany(sql, rows)

    def commit(self):
        self.conn.commit()

    def rollback(self):
        self.conn.rollback()


def test_failed_commit_is_rolled_back_and_retried_without_duplicates(tmp_path):
    conn = open_db(str(tmp_path / "w.db"))
    conn.execute("INSERT INTO sessions (id, start_wall_ns, end_wall_ns) VALUES (1, 0, 0)")
    conn.commit()
    batch = C.Batch(1)
    for i in range(100):
        batch.raw.add("mouse", 3, i * 8 * 10**6, (0, 0, 1, 0, 0, 0, 0, 0, 0))
    batch.keys.append((1, 5 * 10**8, 4, 95.0, None, 0))
    batch.contexts.append((1, 0, "foreground_app", "word.exe"))
    flaky = FlakyConn(conn)
    try:
        batch.commit(flaky)
        raise AssertionError("the first commit should fail")
    except sqlite3.OperationalError:
        pass
    assert conn.execute("SELECT COUNT(*) FROM raw_chunks").fetchone()[0] == 0     # rolled back
    written = batch.commit(flaky)                                                  # retried
    assert written == {"mouse": 100, "key": 1}
    t, rows = R.read(conn, 1, 3, "mouse")
    assert len(t) == 100 and rows[:, 2].sum() == 100
    assert conn.execute("SELECT COUNT(*) FROM key_events").fetchone()[0] == 1
    assert conn.execute("SELECT COUNT(*) FROM context_events").fetchone()[0] == 1


def test_idle_writer_only_writes_a_heartbeat():
    batch = C.Batch(1)
    now = batch.last_commit
    assert not batch.due(now + 1)                          # nothing to write: no disk access
    assert batch.due(now + C.HEARTBEAT_SEC + 0.1)          # ...except the session's end time
    batch.keys.append((1, 0, None, 90.0, None, 0))
    assert batch.due(now + 0.5)


def _movement(conn, sid, t_ns, path=30.0):
    conn.execute("INSERT INTO movements (session_id, device_id, source, units, start_wall_ns, duration_s, path_mm,"
                 " displacement_mm, straightness, peak_speed, mean_speed, path_speed, time_to_peak_frac, truncated,"
                 " n_submovements, norm_jerk, mean_abs_accel, direction_deg, tremor_rms_mm)"
                 " VALUES (?, 2, 'touchpad', 'mm', ?, 0.5, ?, 25, 0.8, 120, 60, 50, 0.5, 0, 1, 40, 500, 0, 0.3)",
                 (sid, t_ns, path))


def test_extractor_update_keeps_features_whose_raw_input_is_gone(tmp_path):
    conn = open_db(str(tmp_path / "x.db"))
    F._ensure_schema(conn, rebuild=False)
    conn.execute("INSERT INTO sessions (id, start_wall_ns, end_wall_ns) VALUES (1, 0, 10), (2, 100, 200)")
    _movement(conn, 1, 5)            # session 1: raw input already deleted, only its features are left
    _movement(conn, 2, 150)          # session 2: raw input still kept, so it can be extracted again
    R.append(conn, 2, 3, "mouse", [10, 20], [(0, 0, 1, 0, 0, 0, 0, 0, 0)] * 2)
    conn.execute("INSERT INTO extract_state VALUES (2, 'mouse:3', 20)")
    conn.execute("INSERT OR REPLACE INTO meta VALUES ('extractor_version', '1')")
    conn.execute("INSERT OR REPLACE INTO meta VALUES ('flags_last_movement_id', '2')")
    conn.commit()
    F._ensure_schema(conn, rebuild=False)                  # an update changed the extractor
    assert [r[0] for r in conn.execute("SELECT session_id FROM movements")] == [1]
    assert conn.execute("SELECT COUNT(*) FROM extract_state").fetchone()[0] == 0
    assert conn.execute("SELECT value FROM meta WHERE key='flags_last_movement_id'").fetchone()[0] == "1"


def test_extractor_update_adds_new_columns_to_old_tables(tmp_path):
    conn = open_db(str(tmp_path / "c.db"))
    conn.execute("CREATE TABLE holds (id INTEGER PRIMARY KEY, session_id INTEGER NOT NULL, start_wall_ns INTEGER)")
    conn.execute("INSERT INTO holds (session_id, start_wall_ns) VALUES (1, 5)")
    F._ensure_schema(conn, rebuild=False)
    cols = {r[1] for r in conn.execute("PRAGMA table_info(holds)")}
    assert {"tremor_rms_mm", "tremor_band_ratio", "app"} <= cols
    assert conn.execute("SELECT COUNT(*) FROM holds").fetchone()[0] == 1


def _noon_ns(d, hour=12):
    return int(datetime.combine(d, dtime(hour)).timestamp() * 1e9)


def test_archiving_old_days_keeps_the_trend_analysis_identical(tmp_path):
    conn = open_db(str(tmp_path / "a.db"))
    F._ensure_schema(conn, rebuild=False)
    today = date(2026, 6, 1)
    first = today - timedelta(days=100)
    conn.execute("INSERT INTO sessions (id, start_wall_ns, end_wall_ns) VALUES (1, 0, ?), (2, ?, ?)",
                 (_noon_ns(today - timedelta(days=70)), _noon_ns(today - timedelta(days=70)), _noon_ns(today)))
    rng = np.random.default_rng(3)
    for i in range(101):
        d = first + timedelta(days=i)
        sid = 1 if d < today - timedelta(days=70) else 2
        for j in range(25):
            _movement(conn, sid, _noon_ns(d, 9 + j % 10) + j, path=float(rng.uniform(12, 50)))
            conn.execute("INSERT INTO clicks (session_id, device_id, wall_ns, hold_ms) VALUES (?, 2, ?, ?)",
                         (sid, _noon_ns(d, 10) + j, float(rng.normal(110, 10))))
        for j in range(60):
            conn.execute("INSERT INTO key_events VALUES (?, ?, 4, ?, NULL, 0)",
                         (sid, _noon_ns(d, 15) + j * 10**8 - (0 if sid == 1 else _noon_ns(today - timedelta(days=70))),
                          float(rng.normal(100, 10))))
        conn.execute("INSERT INTO context_events VALUES (?, ?, 'foreground_app', 'word.exe')", (sid, 0))
    conn.commit()

    before = B.evaluate(B.load_cells(conn))
    removed = M.archive_features(conn, keep_days=60, today=today)
    assert removed == 40 * (25 + 25 + 60)                              # 40 whole days folded away
    cutoff = M.archive_cutoff_ns(60, today)
    assert conn.execute("SELECT MIN(start_wall_ns) FROM movements").fetchone()[0] >= cutoff
    assert conn.execute("SELECT SUM(keys), SUM(clicks) FROM archived_counts").fetchone() == (40 * 60, 40 * 25)
    assert conn.execute("SELECT COUNT(*) FROM context_events WHERE session_id=1").fetchone()[0] == 0
    assert conn.execute("SELECT COUNT(*) FROM context_events WHERE session_id=2").fetchone()[0] > 0
    after = B.evaluate(B.load_cells(conn))

    key = ["metric", "device_id", "day"]
    a, b = before.sort_values(key).reset_index(drop=True), after.sort_values(key).reset_index(drop=True)
    assert len(a) == len(b) and (a["day"] == b["day"]).all()
    assert np.allclose(a["value"], b["value"]) and np.allclose(a["cusum"], b["cusum"])
    assert M.archive_features(conn, keep_days=60, today=today) == 0   # nothing more to do

    import flags
    flags.ensure_schema(conn)
    page = report.build_html(conn, days=365, results=after, today=today)
    # The report still counts the archived days (101 days, 25 movements and 60 keystrokes a day).
    for text in ("<b>101</b>", "<b>2,525</b><span class=\"muted\">movements", "<b>6,060</b>"):
        assert text in page, text

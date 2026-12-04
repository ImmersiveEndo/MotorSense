"""Raw-data retention and keeping the database small.

Raw input (~3-5 MB per day of normal use, compressed; see rawstore.py) is more personal than
anything derived from it, so it is deleted once it is older than the retention period *and*
features have been extracted from all of it.

The features themselves (one row per movement, rest, click and keystroke: ~1 MB per day) are
kept for FEATURE_KEEP_DAYS. After that each day is folded into what the trend analysis actually
uses, the day's summary values (baseline.load_cells), kept for good in archived_cells, and the
rows are deleted. So the database levels off instead of growing forever. Flags, their replay
clips, reviews and diary entries are always kept.

After deleting, the freed space is given back to the disk (incremental auto-vacuum).
"""

import time
from datetime import date, datetime, timedelta

import rawstore

DAY_NS = 86400 * 10**9
SOURCES = (("hid", "hid"), ("mouse", "mouse"), ("touch", "touch"))
FEATURE_KEEP_DAYS = 60       # > the 30 days the personal thresholds and app model look back

ARCHIVE_SCHEMA = """
CREATE TABLE IF NOT EXISTS archived_cells (     -- baseline.load_cells() rows of archived days
    metric    TEXT NOT NULL,
    device_id INTEGER,
    day       TEXT NOT NULL,                     -- local date, YYYY-MM-DD
    block     INTEGER NOT NULL,
    value     REAL,
    n         INTEGER,
    PRIMARY KEY (metric, device_id, day, block)
);
CREATE TABLE IF NOT EXISTS archived_counts (    -- how much was measured on archived days
    day       TEXT PRIMARY KEY,
    movements INTEGER NOT NULL DEFAULT 0,
    holds     INTEGER NOT NULL DEFAULT 0,
    clicks    INTEGER NOT NULL DEFAULT 0,
    keys      INTEGER NOT NULL DEFAULT 0
);
"""

# (table, SQL for each row's wall-clock time, FROM clause) for every per-event feature table.
FEATURE_ROWS = (
    ("movements", "start_wall_ns", "movements"),
    ("holds", "start_wall_ns", "holds"),
    ("clicks", "wall_ns", "clicks"),
    ("keys", "s.start_wall_ns + k.t_ns", "key_events k JOIN sessions s ON s.id = k.session_id"),
)


def ensure_archive(conn):
    conn.executescript(ARCHIVE_SCHEMA)


def archive_cutoff_ns(keep_days, today=None):
    """Local midnight starting the oldest day that is kept in full."""
    first_kept = (today or date.today()) - timedelta(days=keep_days)
    return int(datetime.combine(first_kept, datetime.min.time()).timestamp() * 1e9)


def archive_features(conn, keep_days=FEATURE_KEEP_DAYS, today=None):
    """Fold whole days older than keep_days into archived_cells / archived_counts and delete
    their rows. Returns the number of rows deleted."""
    import baseline
    ensure_archive(conn)
    cutoff = archive_cutoff_ns(keep_days, today)
    old = 0
    for _, t, frm in FEATURE_ROWS:
        try:
            old += conn.execute(f"SELECT COUNT(*) FROM {frm} WHERE {t} < ?", (cutoff,)).fetchone()[0]
        except Exception:          # feature tables not created yet
            return 0
    if not old:
        return 0

    cells = baseline.load_cells(conn, before_ns=cutoff, archived=False)
    conn.executemany(
        "INSERT OR REPLACE INTO archived_cells (metric, device_id, day, block, value, n) VALUES (?,?,?,?,?,?)",
        [(r.metric, None if r.device_id is None else int(r.device_id), r.day.isoformat(), int(r.block),
          float(r.value), int(r.n)) for r in cells.itertuples(index=False)])
    for name, t, frm in FEATURE_ROWS:
        for day, n in conn.execute(f"SELECT date(({t}) / 1000000000, 'unixepoch', 'localtime'), COUNT(*)"
                                   f" FROM {frm} WHERE {t} < ? GROUP BY 1", (cutoff,)).fetchall():
            conn.execute(f"INSERT INTO archived_counts (day, {name}) VALUES (?, ?)"
                         f" ON CONFLICT(day) DO UPDATE SET {name} = {name} + excluded.{name}", (day, n))
    conn.execute("DELETE FROM movements WHERE start_wall_ns < ?", (cutoff,))
    conn.execute("DELETE FROM holds WHERE start_wall_ns < ?", (cutoff,))
    conn.execute("DELETE FROM clicks WHERE wall_ns < ?", (cutoff,))
    conn.execute("DELETE FROM key_events WHERE rowid IN (SELECT k.rowid FROM key_events k JOIN sessions s"
                 " ON s.id = k.session_id WHERE s.start_wall_ns + k.t_ns < ?)", (cutoff,))
    # Which app was in front: only needed to label rows that still exist. Sessions that ended
    # before the cutoff are done with; one still running keeps all of its history.
    conn.execute("DELETE FROM context_events WHERE session_id IN (SELECT id FROM sessions WHERE end_wall_ns < ?)",
                 (cutoff,))
    conn.commit()
    release_space(conn)
    return old


def _fully_extracted(conn, sid):
    for kind, prefix in SOURCES:
        for device_id in rawstore.devices(conn, sid, kind):
            last = rawstore.last_time(conn, sid, device_id, kind)
            row = conn.execute("SELECT last_t_ns FROM extract_state WHERE session_id=? AND source=?",
                               (sid, f"{prefix}:{device_id}")).fetchone()
            if row is None or row[0] < last:
                return False
    return True


def prune_raw(conn, retention_days, now_ns=None):
    """Delete raw input of old, fully processed sessions. Returns number of sessions pruned."""
    now_ns = now_ns or time.time_ns()
    cutoff = now_ns - retention_days * DAY_NS
    pruned = 0
    for (sid,) in conn.execute("SELECT id FROM sessions WHERE end_wall_ns < ?", (cutoff,)).fetchall():
        if not rawstore.has_raw(conn, sid) or not _fully_extracted(conn, sid):
            continue
        rawstore.delete_session(conn, sid)
        pruned += 1
    conn.commit()
    if pruned:
        release_space(conn)
    return pruned


def release_space(conn):
    """Hand free pages back to the disk (the file only ever grows otherwise)."""
    if conn.execute("PRAGMA auto_vacuum").fetchone()[0] == 2:      # INCREMENTAL
        conn.execute("PRAGMA incremental_vacuum").fetchall()     # it only runs as the rows are read
        conn.commit()


def compact(conn, now_ns=None):
    """Merge the half-second chunks capture writes into longer, better-compressed ones."""
    now_ns = now_ns or time.time_ns()
    open_sessions = {sid: now_ns - start for sid, start, end in conn.execute(
        "SELECT id, start_wall_ns, end_wall_ns FROM sessions") if end is None or now_ns - end < 10 * 60 * 10**9}
    removed = rawstore.compact(conn, open_sessions)
    if removed:
        release_space(conn)
    return removed

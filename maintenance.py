"""Raw-data retention and keeping the database small.

Raw input (~5 MB per day of normal use, compressed; see rawstore.py) is more personal than
anything derived from it, so it is deleted once it is older than the retention period *and*
features have been extracted from all of it. Features, flags and flag replay clips are kept.
After deleting, the freed space is given back to the disk (incremental auto-vacuum).
"""

import time

import rawstore

DAY_NS = 86400 * 10**9
SOURCES = (("hid", "hid"), ("mouse", "mouse"), ("touch", "touch"))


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

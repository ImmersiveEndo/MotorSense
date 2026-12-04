"""Raw-data retention.

Raw input is large (~25 MB per hour of touchpad use) and more personal than
anything derived from it, so it is deleted once it is older than the
retention period *and* features have been extracted from all of it. Features,
flags and flag replay clips are kept.
"""

import time

DAY_NS = 86400 * 10**9


def _fully_extracted(conn, sid):
    for table, prefix in (("hid_reports", "hid"), ("mouse_events", "mouse")):
        for device_id, max_rowid in conn.execute(
                f"SELECT device_id, MAX(rowid) FROM {table} WHERE session_id=? GROUP BY device_id", (sid,)):
            row = conn.execute("SELECT last_rowid FROM extract_state WHERE session_id=? AND source=?",
                               (sid, f"{prefix}:{device_id}")).fetchone()
            if row is None or row[0] < max_rowid:
                return False
    return True


def prune_raw(conn, retention_days, now_ns=None):
    """Delete raw rows of old, fully processed sessions. Returns number of sessions pruned."""
    now_ns = now_ns or time.time_ns()
    cutoff = now_ns - retention_days * DAY_NS
    pruned = 0
    for (sid,) in conn.execute("SELECT id FROM sessions WHERE end_wall_ns < ?", (cutoff,)).fetchall():
        has_raw = conn.execute("SELECT EXISTS(SELECT 1 FROM hid_reports WHERE session_id=?)"
                               " OR EXISTS(SELECT 1 FROM mouse_events WHERE session_id=?)", (sid, sid)).fetchone()[0]
        if not has_raw or not _fully_extracted(conn, sid):
            continue
        conn.execute("DELETE FROM hid_reports WHERE session_id=?", (sid,))
        conn.execute("DELETE FROM mouse_events WHERE session_id=?", (sid,))
        pruned += 1
    conn.commit()
    return pruned

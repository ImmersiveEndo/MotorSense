"""Compact storage for raw input.

Raw input arrives ~125 times a second per device. Stored one database row per event it took
~50 bytes each (~50 MB a day of normal use). Here it is stored in chunks instead: one row per
device per stretch of time, with the events packed column by column, delta-encoded and
zlib-compressed. That is ~4-5 bytes per event, about a tenth of the size, and reading a stretch
back is faster too.

Kinds of raw data:
    hid    raw HID reports from a Windows precision touchpad (bytes, decoded by touchpad.py)
    mouse  relative pointer reports: MOUSE_COLS per event
    touch  finger contacts from macOS / Linux touchpads: TOUCH_COLS per contact per frame,
           positions in the device's own units (devices.info_json says how many per mm)
    key    (not stored here: keystroke timing has its own small table)

Times are session-relative nanoseconds (like everywhere else), kept to the microsecond and
strictly increasing per device and kind, so "everything after time t" is exact.
"""

import struct
import zlib

import numpy as np

SCHEMA = """
CREATE TABLE IF NOT EXISTS raw_chunks (
    id         INTEGER PRIMARY KEY,
    session_id INTEGER NOT NULL,
    device_id  INTEGER,
    kind       TEXT NOT NULL,       -- hid | mouse | touch
    t0_ns      INTEGER NOT NULL,    -- session-relative time of the first event
    t1_ns      INTEGER NOT NULL,    -- ... and of the last
    n          INTEGER NOT NULL,    -- events in the chunk
    data       BLOB NOT NULL        -- see encode()
);
CREATE INDEX IF NOT EXISTS raw_chunks_by_device ON raw_chunks (session_id, kind, device_id, t0_ns);
"""

MOUSE_COLS = ("msg_ms", "move_flags", "dx", "dy", "button_flags", "button_data", "cursor_x", "cursor_y", "extra")
TOUCH_COLS = ("contact", "x", "y", "tip")      # tip: 1 while the finger touches, 0 on the lift-off frame
WIDTH = {"mouse": len(MOUSE_COLS), "touch": len(TOUCH_COLS)}
COMPACT_SPAN_NS = 30 * 10**9           # chunks are merged up to this length once they're settled
COMPACT_AFTER_NS = 120 * 10**9         # ...which is this long after they were written
_FORMAT = 1


def _times_us(t_ns):
    """Session-relative ns -> integer µs, strictly increasing (a duplicate moves on by 1 µs)."""
    t = (np.asarray(t_ns, dtype=np.int64) + 500) // 1000
    if len(t) > 1:
        t = np.maximum.accumulate(t - np.arange(len(t))) + np.arange(len(t))
    return t


def _pack_ints(cols):
    """Columns of int64 -> bytes: each delta-encoded, as int32 where it fits."""
    out = []
    for col in cols:
        d = np.diff(col, prepend=np.int64(0))
        if len(d) == 0 or (d.min() >= -2**31 and d.max() < 2**31):
            out.append(b"\x04" + d.astype("<i4").tobytes())
        else:
            out.append(b"\x08" + d.astype("<i8").tobytes())
    return b"".join(out)


def _unpack_ints(buf, n, ncols, pos=0):
    cols = []
    for _ in range(ncols):
        size = buf[pos]
        dtype = "<i4" if size == 4 else "<i8"
        d = np.frombuffer(buf, dtype=dtype, count=n, offset=pos + 1).astype(np.int64)
        cols.append(np.cumsum(d))
        pos += 1 + size * n
    return cols, pos


def encode(kind, t_us, payload):
    """Compressed chunk body. t_us: increasing µs; payload: list of equal-length bytes (hid) or
    an (n, WIDTH[kind]) integer array (mouse, touch)."""
    n = len(t_us)
    t_off = np.asarray(t_us, dtype=np.int64) - int(t_us[0])
    if kind == "hid":
        width = len(payload[0])
        rep = np.frombuffer(b"".join(payload), dtype=np.uint8).reshape(n, width).astype(np.int16)
        # Each byte as the change from the previous report, byte position by byte position:
        # consecutive reports barely differ, so this is mostly zeros.
        delta = np.diff(rep, axis=0, prepend=np.zeros((1, width), np.int16)).astype(np.uint8).T
        body = _pack_ints([t_off]) + delta.tobytes()
    else:
        arr = np.asarray(payload, dtype=np.int64).reshape(n, WIDTH[kind])
        width = WIDTH[kind]
        body = _pack_ints([t_off] + [arr[:, i] for i in range(width)])
    return struct.pack("<BHI", _FORMAT, width, n) + zlib.compress(body, 6)


def decode(kind, t0_ns, blob):
    """(t_ns array, payload) for one chunk; payload as in encode()."""
    fmt, width, n = struct.unpack_from("<BHI", blob)
    if fmt != _FORMAT:
        raise ValueError(f"unknown raw chunk format {fmt}")
    body = zlib.decompress(blob[7:])
    (t_off,), pos = _unpack_ints(body, n, 1)
    t_ns = (t0_ns // 1000 + t_off) * 1000
    if kind == "hid":
        delta = np.frombuffer(body, dtype=np.uint8, count=n * width, offset=pos).reshape(width, n).T
        rep = np.cumsum(delta.astype(np.int64), axis=0).astype(np.uint8)    # mod 256, undoing the deltas
        return t_ns, [r.tobytes() for r in rep]
    cols, _ = _unpack_ints(body, n, width, pos)
    return t_ns, np.stack(cols, axis=1) if n else np.zeros((0, width), np.int64)


def ensure_schema(conn):
    conn.executescript(SCHEMA)


# --------------------------------------------------------------------------
# Writing
# --------------------------------------------------------------------------

class Writer:
    """Buffers events per device and writes them as chunks. Keeps times strictly increasing."""

    def __init__(self, session_id):
        self.session_id = session_id
        self.buffers = {}            # (kind, device_id) -> (times, payloads)
        self.last_us = {}

    def add(self, kind, device_id, t_ns, payload):
        key = (kind, device_id)
        t = (int(t_ns) + 500) // 1000
        last = self.last_us.get(key)
        if last is not None and t <= last:
            t = last + 1
        self.last_us[key] = t
        times, rows = self.buffers.setdefault(key, ([], []))
        times.append(t)
        rows.append(payload)

    def __len__(self):
        return sum(len(t) for t, _ in self.buffers.values())

    def counts(self):
        """{kind: events buffered}."""
        out = {}
        for (kind, _), (times, _) in self.buffers.items():
            out[kind] = out.get(kind, 0) + len(times)
        return out

    def write(self, conn):
        """Insert everything buffered without committing or forgetting it: if the transaction
        fails, the caller rolls back and the same events are written on the next try."""
        written = 0
        for (kind, device_id), (times, rows) in self.buffers.items():
            if times:
                written += _write(conn, self.session_id, device_id, kind, times, rows)
        return written

    def clear(self):
        self.buffers.clear()

    def flush(self, conn):
        """Write everything buffered and forget it; returns the number of events written."""
        written = self.write(conn)
        self.clear()
        return written


def _write(conn, sid, device_id, kind, t_us, rows):
    """Insert chunks (split where a HID report's length changes). t_us already increasing."""
    groups = [(0, len(rows))]
    if kind == "hid":
        groups, start = [], 0
        for i in range(1, len(rows) + 1):
            if i == len(rows) or len(rows[i]) != len(rows[start]):
                groups.append((start, i))
                start = i
    for a, b in groups:
        conn.execute("INSERT INTO raw_chunks (session_id, device_id, kind, t0_ns, t1_ns, n, data)"
                     " VALUES (?,?,?,?,?,?,?)",
                     (sid, device_id, kind, int(t_us[a]) * 1000, int(t_us[b - 1]) * 1000, b - a,
                      encode(kind, t_us[a:b], rows[a:b])))
    return len(rows)


def append(conn, sid, device_id, kind, t_ns, rows):
    """Write events in one go (tests, migration, imports). t_ns need not be strictly increasing."""
    if len(rows) == 0:
        return 0
    last = conn.execute("SELECT MAX(t1_ns) FROM raw_chunks WHERE session_id=? AND kind=? AND device_id IS ?",
                        (sid, kind, device_id)).fetchone()[0]
    t_us = _times_us(t_ns)
    if last is not None and t_us[0] <= last // 1000:
        t_us = _times_us(np.concatenate(([last], np.asarray(t_ns, np.int64))))[1:]
    if kind != "hid":
        rows = np.asarray(rows, dtype=np.int64).reshape(len(t_us), WIDTH[kind])
    return _write(conn, sid, device_id, kind, t_us, list(rows) if kind == "hid" else rows)


# --------------------------------------------------------------------------
# Reading
# --------------------------------------------------------------------------

def read(conn, sid, device_id, kind, t_from=None, t_to=None, after=None):
    """(t_ns, payload) of one device's events in a session, in time order.

    t_from / t_to: inclusive bounds; after: only events strictly later than this time.
    hid payload: list of bytes; mouse / touch: (n, WIDTH) int64 array.
    """
    lo = after + 1 if after is not None else t_from
    sql = "SELECT t0_ns, data FROM raw_chunks WHERE session_id=? AND kind=? AND device_id IS ?"
    args = [sid, kind, device_id]
    if lo is not None:
        sql += " AND t1_ns >= ?"
        args.append(lo)
    if t_to is not None:
        sql += " AND t0_ns <= ?"
        args.append(t_to)
    times, parts = [], []
    for t0, blob in conn.execute(sql + " ORDER BY t0_ns", args).fetchall():
        t, p = decode(kind, t0, blob)
        keep = np.ones(len(t), bool)
        if lo is not None:
            keep &= t >= lo
        if t_to is not None:
            keep &= t <= t_to
        times.append(t[keep])
        parts.append([r for r, k in zip(p, keep) if k] if kind == "hid" else p[keep])
    if not times:
        return np.zeros(0, np.int64), ([] if kind == "hid" else np.zeros((0, WIDTH[kind]), np.int64))
    t = np.concatenate(times)
    return t, ([r for p in parts for r in p] if kind == "hid" else np.concatenate(parts))


def devices(conn, sid, kind):
    return [r[0] for r in conn.execute("SELECT DISTINCT device_id FROM raw_chunks WHERE session_id=? AND kind=?",
                                       (sid, kind))]


def last_time(conn, sid, device_id, kind):
    row = conn.execute("SELECT MAX(t1_ns) FROM raw_chunks WHERE session_id=? AND kind=? AND device_id IS ?",
                       (sid, kind, device_id)).fetchone()
    return row[0]


def has_raw(conn, sid):
    return conn.execute("SELECT EXISTS(SELECT 1 FROM raw_chunks WHERE session_id=?)", (sid,)).fetchone()[0]


def delete_session(conn, sid):
    conn.execute("DELETE FROM raw_chunks WHERE session_id=?", (sid,))


def total_events(conn):
    return conn.execute("SELECT COALESCE(SUM(n), 0) FROM raw_chunks").fetchone()[0]


# --------------------------------------------------------------------------
# Compaction: half-second chunks (written as input arrives) -> 30 s chunks
# --------------------------------------------------------------------------

def compact(conn, now_by_session=None):
    """Merge settled short chunks into longer ones: bigger chunks compress better (~30% smaller)
    and mean fewer rows. now_by_session: {sid: session-relative now}, so the stretch still being
    written is left alone; sessions not listed are finished. Returns chunks removed."""
    removed = 0
    keys = conn.execute("SELECT DISTINCT session_id, kind, device_id FROM raw_chunks"
                        " WHERE t1_ns - t0_ns < ?", (COMPACT_SPAN_NS // 3,)).fetchall()
    for sid, kind, device_id in keys:
        limit = (now_by_session or {}).get(sid)
        rows = conn.execute("SELECT id, t0_ns, t1_ns FROM raw_chunks WHERE session_id=? AND kind=? AND device_id IS ?"
                            " ORDER BY t0_ns", (sid, kind, device_id)).fetchall()
        groups, cur = [], []
        for cid, t0, t1 in rows:
            settled = limit is None or t1 < limit - COMPACT_AFTER_NS
            if not settled:
                break
            if cur and t1 - cur[0][1] > COMPACT_SPAN_NS:
                groups.append(cur)
                cur = []
            cur.append((cid, t0, t1))
        groups.append(cur)
        for group in groups:
            if len(group) < 2:
                continue
            ids = [g[0] for g in group]
            marks = ",".join("?" * len(ids))
            times, payload = [], []
            for t0, blob in conn.execute(f"SELECT t0_ns, data FROM raw_chunks WHERE id IN ({marks}) ORDER BY t0_ns",
                                         ids).fetchall():
                t, p = decode(kind, t0, blob)
                times.append(t // 1000)
                payload.extend(p) if kind == "hid" else payload.append(p)
            t_us = np.concatenate(times)
            rows_out = payload if kind == "hid" else np.concatenate(payload)
            conn.execute(f"DELETE FROM raw_chunks WHERE id IN ({marks})", ids)
            _write(conn, sid, device_id, kind, t_us, rows_out)
            removed += len(ids) - 1
    conn.commit()
    return removed

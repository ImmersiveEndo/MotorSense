"""Mouse sensitivity: keeping mouse measurements comparable when DPI or Windows' pointer speed changes.

A mouse reports "counts", not millimetres, and two settings change what a count means:

  Windows pointer speed (Settings > Mouse > Mouse pointer speed, and "Enhance pointer precision")
      Screen distance per count. The same on-screen reach then takes a different number of counts,
      so reach sizes and speeds of mice step by Windows' gain ratio. This is read directly and
      corrected exactly: mouse reach measures are multiplied by Windows' gain for the setting in
      force at the time, which keeps them in "screen" units.

  DPI (on the mouse, or in its own software: SteelSeries GG, Logitech G HUB...)
      Counts per inch of hand movement. Windows never learns it, so it can't be read. After a
      change you adapt within minutes (moving your hand less or more to reach the same things on
      screen), so reach measures, which are counted against the screen, come back to where they
      were. Only purely physical motion scales with DPI. On real data (one healthy user, 2026-12),
      the 4-12 Hz content of slow movements grew almost in proportion to movement size: it is mostly
      the movement's own small corrections, also screen-referenced, so a DPI change hardly moves it.
      Two consequences:
        - rescaling by the DPI ratio would *create* a step, so nothing is rescaled;
        - detecting a DPI change from the data isn't reliable (the step is small next to ordinary
          hour-to-hour variation), so you record it instead (Settings > Mouse sensitivity).

After either kind of change the minutes of adapting are left out of everything that learns
(ADAPT_S), and tremor-while-moving flags for that mouse wait until there's fresh history at the new
setting (flags.personal_move_threshold uses only movements since the last change).

Corrections are applied when measurements are read (baseline.load_cells), not when they're stored.
"""

import sys
import time

import numpy as np

ADAPT_S = 10 * 60                 # minutes left out after a sensitivity change (you're still adapting)

# Windows' pointer speed slider (1-20, default 10) -> cursor pixels per count with "Enhance pointer
# precision" off. With it on, Windows' acceleration curve is scaled by roughly the same factor.
WINDOWS_SPEED_GAIN = {1: 1 / 32, 2: 1 / 16, 3: 1 / 8, 4: 2 / 8, 5: 3 / 8, 6: 4 / 8, 7: 5 / 8, 8: 6 / 8,
                      9: 7 / 8, 10: 1.0, 11: 1.25, 12: 1.5, 13: 1.75, 14: 2.0, 15: 2.25, 16: 2.5,
                      17: 2.75, 18: 3.0, 19: 3.25, 20: 3.5}

SCHEMA = """
CREATE TABLE IF NOT EXISTS sensitivity_changes (
    id          INTEGER PRIMARY KEY,
    t_ns        INTEGER NOT NULL,
    kind        TEXT NOT NULL,    -- 'pointer': Windows pointer settings | 'dpi': you changed a mouse's DPI
    device_id   INTEGER,          -- the mouse, for 'dpi' (NULL = every mouse)
    speed       INTEGER,          -- Windows pointer speed 1-20 ('pointer')
    accel       INTEGER,          -- "Enhance pointer precision" on/off ('pointer')
    dpi         INTEGER,          -- the new DPI, if you entered it ('dpi')
    first       INTEGER NOT NULL DEFAULT 0   -- 1: the first reading, not a change
);
"""

REACH_COLUMNS = ("path_mm", "displacement_mm", "peak_speed", "mean_speed", "path_speed")


def ensure_schema(conn):
    conn.executescript(SCHEMA)
    conn.commit()


def _pointer_epochs(conn):
    try:
        rows = conn.execute("SELECT t_ns, speed FROM sensitivity_changes WHERE kind='pointer'"
                            " ORDER BY t_ns, id").fetchall()
    except Exception:          # table not created yet
        return None
    if not rows:
        return None
    return (np.array([r[0] for r in rows], dtype=np.int64),
            np.array([WINDOWS_SPEED_GAIN.get(r[1], 1.0) for r in rows], float))


def mouse_ids(conn):
    """Devices whose measurements are in counts (mice), not real millimetres (touchpads)."""
    try:
        return {r[0] for r in conn.execute("SELECT DISTINCT device_id FROM movements WHERE units='mm_nominal'")}
    except Exception:
        return set()


def apply(conn, df, mice):
    """Put mouse reach measures in screen units (x Windows' gain at the time). Touchpads untouched."""
    ep = _pointer_epochs(conn)
    if ep is None or not len(df) or not mice:
        return df
    is_mouse = df["device_id"].isin(mice).to_numpy()
    if not is_mouse.any():
        return df
    ts, gains = ep
    i = np.searchsorted(ts, df["t"].to_numpy(dtype=np.int64), side="right") - 1
    # Before the first reading, assume the first setting seen (most people never change it).
    gain = gains[np.clip(i, 0, None)]
    f = np.where(is_mouse, gain / gains[0], 1.0)       # relative to the first setting: default units stay
    for c in REACH_COLUMNS:
        if c in df:
            df[c] = df[c] * f
    return df


def changes(conn):
    """[(t_ns, kind, device_id)] of real changes (not first readings), oldest first."""
    try:
        return conn.execute("SELECT t_ns, kind, device_id FROM sensitivity_changes WHERE first=0"
                            " ORDER BY t_ns").fetchall()
    except Exception:
        return []


def last_change_ns(conn, device_id):
    """When this mouse's sensitivity last changed (its DPI, or Windows' pointer settings), or 0."""
    t = 0
    for t_ns, kind, dev in changes(conn):
        if dev is None or dev == device_id:
            t = max(t, t_ns)
    return t


def adaptation_windows(conn):
    """(start_ns, end_ns) after each change: you're still getting used to it."""
    return [(t, t + ADAPT_S * 10**9) for t, _, _ in changes(conn)]


def record_dpi_change(conn, device_id, dpi=None, t_ns=None):
    """You changed a mouse's DPI (device_id None: every mouse)."""
    ensure_schema(conn)
    conn.execute("INSERT INTO sensitivity_changes (t_ns, kind, device_id, dpi) VALUES (?, 'dpi', ?, ?)",
                 (t_ns or time.time_ns(), device_id, int(dpi) if dpi else None))
    conn.commit()


def last_dpi(conn, device_id):
    """(dpi, t_ns) you last entered for this mouse, or None."""
    try:
        return conn.execute("SELECT dpi, t_ns FROM sensitivity_changes WHERE kind='dpi' AND dpi IS NOT NULL"
                            " AND (device_id=? OR device_id IS NULL) ORDER BY t_ns DESC LIMIT 1",
                            (device_id,)).fetchone()
    except Exception:
        return None


def read_windows_pointer():
    """(speed 1-20, acceleration on) from Windows, or None elsewhere / on failure."""
    if sys.platform != "win32":
        return None
    try:
        import ctypes
        SPI_GETMOUSE, SPI_GETMOUSESPEED = 0x0003, 0x0070
        speed = ctypes.c_int()
        mouse = (ctypes.c_int * 3)()
        user32 = ctypes.windll.user32
        if not user32.SystemParametersInfoW(SPI_GETMOUSESPEED, 0, ctypes.byref(speed), 0):
            return None
        if not user32.SystemParametersInfoW(SPI_GETMOUSE, 0, mouse, 0):
            return None
        return int(speed.value), bool(mouse[2])
    except Exception:
        return None


def record_pointer(conn, reading=None, now_ns=None):
    """Store Windows' pointer settings when they change. Returns True on a change (not the first reading)."""
    reading = reading if reading is not None else read_windows_pointer()
    if reading is None:
        return False
    ensure_schema(conn)
    speed, accel = reading
    last = conn.execute("SELECT speed, accel FROM sensitivity_changes WHERE kind='pointer'"
                        " ORDER BY t_ns DESC, id DESC LIMIT 1").fetchone()
    if last is not None and (last[0], bool(last[1])) == (speed, accel):
        return False
    conn.execute("INSERT INTO sensitivity_changes (t_ns, kind, speed, accel, first) VALUES (?, 'pointer', ?, ?, ?)",
                 (now_ns or time.time_ns(), speed, int(accel), int(last is None)))
    conn.commit()
    return last is not None

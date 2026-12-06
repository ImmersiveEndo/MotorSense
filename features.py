"""Step 2: turn raw recordings into per-movement features.

Reads what capture.py stored and writes three feature tables to the same
database:

  movements  one row per purposeful movement (a reach, a drag, a flick):
             duration, distance, straightness, peak speed, how many
             corrective sub-movements it took, smoothness (jerk), and how
             much 4-12 Hz tremor rode on top of it.
  holds      one row per period of at least a second where a finger rests on
             the touchpad without moving: drift, jitter and tremor (power,
             peak frequency, share of the movement that is tremor).
  clicks     one row per button press: how long it was held, and the time
             since the previous press of the same button.

Units are millimetres of finger movement on a touchpad. Ordinary mice only
report "counts", whose size depends on the mouse's CPI setting, so mouse
features are converted with a nominal 800 CPI and marked 'mm_nominal'; the
personal baseline compares each device only with itself, so this is fine.

Extraction is incremental: each run picks up where the last one stopped and
never splits a movement in half, so it can be called repeatedly while
capture.py is still recording.

    python features.py              # extract anything new
    python features.py --summary    # ...then print a per-day summary
    python features.py --rebuild    # throw features away and re-extract
"""

import argparse
import json
import math
import sys
import time
from dataclasses import dataclass

import numpy as np
from scipy.signal import butter, detrend, find_peaks, savgol_filter, sosfiltfilt
from scipy.signal.windows import dpss

import rawstore
from schema import DEFAULT_DB, open_db

EXTRACTOR_VERSION = 3   # 2: movements.path_speed. 3: rests: 1 Hz drift high-pass, multitaper spectrum, rhythm

FS = 100.0                       # every stroke is resampled to this uniform rate (Hz)
NOMINAL_COUNTS_PER_MM = 31.5     # 800 CPI; real mouse CPI is unknown to software

# Segmentation runs on a 3 Hz low-passed speed so tremor can neither start a
# "movement" nor break a hold. Features are computed on the full-band signal.
SEGMENT_LOWPASS_HZ = 3.0
MOVE_START_MM_S = 8.0            # a movement must exceed this speed...
MOVE_END_MM_S = 3.0              # ...and lasts until speed falls below this
MERGE_GAP_S = 0.05               # movements separated by less than this are one movement
MIN_MOVE_S = 0.08
MIN_MOVE_PATH_MM = 1.0
HOLD_MAX_MM_S = 2.0              # finger counts as resting below this speed
MIN_HOLD_S = 1.0                 # long enough to resolve 4 Hz with ~1 Hz resolution
HOLD_TRIM_S = 0.1                # drop the edges of a hold (transition in/out)

TREMOR_BAND_HZ = (4.0, 12.0)     # covers parkinsonian rest (4-6) and action/essential (4-12) tremor
TREMOR_PEAK_SEARCH_HZ = (3.0, 15.0)
TREMOR_TOTAL_HZ = (1.0, 20.0)
MIN_TREMOR_MOVE_S = 0.4          # shorter movements give no meaningful tremor estimate
DRIFT_HIGHPASS_HZ = 1.0          # slower motion during a rest is creep, not wobble
SPECTRUM_HALF_BW_HZ = 1.0        # multitaper smoothing of rest spectra (+- Hz)
MAX_TAPER_NW = 10.0              # caps the number of tapers (19) for very long rests
PEAK_WINDOW_HZ = 1.0             # a tremor peak's power is counted within +- this of its top

MOUSE_STROKE_GAP_NS = 50_000_000  # mice send nothing while still; a gap this long ends a stroke
MOUSE_PAD_S = 0.1
SESSION_OPEN_GRACE_NS = 60 * 10**9
NO_HANDLE = "<no device handle>"

BUTTONS = [  # (down flag, up flag, name) from RAWMOUSE.usButtonFlags
    (0x0001, 0x0002, "left"),
    (0x0004, 0x0008, "right"),
    (0x0010, 0x0020, "middle"),
    (0x0040, 0x0080, "x1"),
    (0x0100, 0x0200, "x2"),
]
MOUSE_MOVE_ABSOLUTE = 0x01

_SOS_SEGMENT = butter(4, SEGMENT_LOWPASS_HZ, btype="low", fs=FS, output="sos")
# Filter edges sit outside the 4-12 Hz band so the band itself is passed at
# close to full amplitude; with edges at 4 Hz exactly, a 4-5 Hz parkinsonian
# tremor would be reported at about half its true size.
TREMOR_FILTER_HZ = (3.0, 15.0)
_SOS_TREMOR = butter(4, TREMOR_FILTER_HZ, btype="band", fs=FS, output="sos")
_SOS_DRIFT = butter(2, DRIFT_HIGHPASS_HZ, btype="high", fs=FS, output="sos")

FEATURE_SCHEMA = """
CREATE TABLE IF NOT EXISTS movements (
    id                INTEGER PRIMARY KEY,
    session_id        INTEGER NOT NULL,
    device_id         INTEGER,
    source            TEXT,     -- 'touchpad' | 'mouse'
    units             TEXT,     -- 'mm' | 'mm_nominal'
    start_wall_ns     INTEGER,
    duration_s        REAL,
    path_mm           REAL,     -- distance travelled
    displacement_mm   REAL,     -- start-to-end straight-line distance
    straightness      REAL,     -- displacement / path, 1 = perfectly straight
    peak_speed        REAL,     -- mm/s
    mean_speed        REAL,     -- path / duration (includes any wobble)
    path_speed        REAL,     -- mean speed of the < 3 Hz path: how fast the finger actually travels,
                                -- not inflated by tremor. Used to pick "slow" movements for tremor checks.
    time_to_peak_frac REAL,     -- 0.5 = symmetric bell-shaped speed profile
    truncated         INTEGER,  -- 1 if the finger landed or lifted mid-movement: duration/speed are
                                -- partial and norm_jerk/tremor are NULL (not measurable)
    n_submovements    INTEGER,  -- speed peaks; >1 means corrections
    norm_jerk         REAL,     -- dimensionless; higher = less smooth (min-jerk reach ~ 19)
    mean_abs_accel    REAL,     -- mm/s^2
    direction_deg     REAL,     -- 0 = right, 90 = up
    tremor_rms_mm     REAL,     -- 4-12 Hz component during the movement (NULL if too short).
                                -- Fast movements leak a little into this band (~0.03 mm for a
                                -- 40 mm / 0.8 s reach), so compare movements of similar speed;
                                -- holds are the clean tremor measurement.
    app               TEXT
);
CREATE TABLE IF NOT EXISTS holds (
    id                INTEGER PRIMARY KEY,
    session_id        INTEGER NOT NULL,
    device_id         INTEGER,
    start_wall_ns     INTEGER,
    duration_s        REAL,
    drift_mm_s        REAL,     -- slow creep of the resting finger
    jitter_rms_mm     REAL,     -- all motion above 1 Hz (after removing creep)
    tremor_rms_mm     REAL,     -- 3-15 Hz component (a 4-12 Hz band with room at the edges)
    tremor_peak_hz    REAL,     -- dominant frequency in 3-15 Hz
    tremor_band_ratio REAL,     -- 4-12 Hz power / 1-20 Hz power (~0.42 for featureless noise)
    app               TEXT,
    tremor_rhythm     REAL      -- share of 1-20 Hz power in a peak above the background (0 = none)
);
CREATE TABLE IF NOT EXISTS clicks (
    id          INTEGER PRIMARY KEY,
    session_id  INTEGER NOT NULL,
    device_id   INTEGER,
    wall_ns     INTEGER,
    button      TEXT,
    hold_ms     REAL,
    interval_ms REAL,           -- since previous press of the same button (same session/device)
    app         TEXT
);
CREATE TABLE IF NOT EXISTS extract_state (
    session_id INTEGER NOT NULL,
    source     TEXT NOT NULL,   -- 'hid:<device_id>' | 'mouse:<device_id>'
    last_t_ns  INTEGER NOT NULL,    -- session-relative time of the last raw event processed
    PRIMARY KEY (session_id, source)
);
"""
FEATURE_TABLES = ("movements", "holds", "clicks", "extract_state")


# --------------------------------------------------------------------------
# Signal analysis (pure functions on arrays; units are mm and seconds)
# --------------------------------------------------------------------------

def _filtfilt(sos, sig):
    # Long odd-symmetric padding continues the signal's trend past each edge,
    # so a finger that lands or lifts mid-movement doesn't make the filter ring.
    return sosfiltfilt(sos, sig, padtype="odd", padlen=min(len(sig) - 1, int(FS)))


def _runs(mask):
    """(start, end_exclusive) for each run of True in a boolean array."""
    edges = np.diff(np.concatenate(([0], mask.astype(np.int8), [0])))
    return list(zip(np.flatnonzero(edges == 1), np.flatnonzero(edges == -1)))


def resample_uniform(t, x, y):
    """Resample irregular samples onto a uniform FS grid starting at t[0]."""
    keep = np.concatenate(([True], np.diff(t) > 0))
    t, x, y = t[keep], x[keep], y[keep]
    if len(t) < 2:
        return None
    tt = t[0] + np.arange(0.0, t[-1] - t[0] + 1e-9, 1.0 / FS)
    return tt - t[0], np.interp(tt, t, x), np.interp(tt, t, y)


@dataclass
class Kinematics:
    x: np.ndarray
    y: np.ndarray
    vx: np.ndarray
    vy: np.ndarray
    ax: np.ndarray
    ay: np.ndarray
    jx: np.ndarray
    jy: np.ndarray
    speed: np.ndarray
    seg_speed: np.ndarray        # low-passed, for segmentation only
    tremor_mag: np.ndarray       # |4-12 Hz band-passed position|, NaN if stroke too short


def kinematics(x, y):
    n = len(x)
    win = min(15, n if n % 2 else n - 1)
    if win < 7:
        return None
    d = [savgol_filter(sig, win, 4, deriv=k, delta=1.0 / FS) for sig in (x, y) for k in (1, 2, 3)]
    vx, ax, jx, vy, ay, jy = d
    speed = np.hypot(vx, vy)
    # Low-pass the *position*, then differentiate: tremor oscillation cancels
    # out. (Low-passing |speed| would not: a tremor's speed is always positive.)
    if n > 30:
        xs, ys = _filtfilt(_SOS_SEGMENT, x), _filtfilt(_SOS_SEGMENT, y)
        seg_speed = np.hypot(np.gradient(xs), np.gradient(ys)) * FS
    else:
        seg_speed = speed
    if n >= int(0.3 * FS):
        tremor_mag = np.hypot(_filtfilt(_SOS_TREMOR, x), _filtfilt(_SOS_TREMOR, y))
    else:
        tremor_mag = np.full(n, np.nan)
    return Kinematics(x, y, vx, vy, ax, ay, jx, jy, speed, seg_speed, tremor_mag)


def segment_movements(seg_speed):
    runs = [(a, b) for a, b in _runs(seg_speed > MOVE_END_MM_S) if seg_speed[a:b].max() > MOVE_START_MM_S]
    merged = []
    for a, b in runs:
        if merged and a - merged[-1][1] <= MERGE_GAP_S * FS:
            merged[-1] = (merged[-1][0], b)
        else:
            merged.append((a, b))
    return [(a, b) for a, b in merged if (b - a) / FS >= MIN_MOVE_S]


def segment_holds(seg_speed):
    trim = int(HOLD_TRIM_S * FS)
    out = []
    for a, b in _runs(seg_speed < HOLD_MAX_MM_S):
        a, b = a + trim, b - trim
        if (b - a) / FS >= MIN_HOLD_S:
            out.append((a, b))
    return out


def movement_features(k, a, b):
    x, y = k.x[a:b], k.y[a:b]
    truncated = a == 0 or b >= len(k.x)
    duration = (b - a) / FS
    path = float(np.hypot(np.diff(x), np.diff(y)).sum())
    if path < MIN_MOVE_PATH_MM:
        return None
    dx, dy = x[-1] - x[0], y[-1] - y[0]
    displacement = float(math.hypot(dx, dy))
    sp = k.speed[a:b]
    peak = float(sp.max())
    peaks, _ = find_peaks(sp, prominence=0.2 * peak, distance=max(1, int(0.1 * FS)))
    jerk_sq = float(((k.jx[a:b] ** 2 + k.jy[a:b] ** 2).sum()) / FS)
    tremor = k.tremor_mag[a:b]
    return {
        "start_index": a,
        "duration_s": duration,
        "path_mm": path,
        "displacement_mm": displacement,
        "straightness": displacement / path,
        "peak_speed": peak,
        "mean_speed": path / duration,
        "path_speed": float(k.seg_speed[a:b].mean()),
        "time_to_peak_frac": float(np.argmax(sp) / max(1, b - a - 1)),
        "truncated": int(truncated),
        "n_submovements": max(1, len(peaks)),
        "norm_jerk": None if truncated else math.sqrt(0.5 * jerk_sq * duration ** 5 / path ** 2),
        "mean_abs_accel": float(np.hypot(k.ax[a:b], k.ay[a:b]).mean()),
        "direction_deg": math.degrees(math.atan2(-dy, dx)) % 360.0,  # screen/touchpad y points down
        "tremor_rms_mm": (float(np.sqrt(np.mean(tremor ** 2)))
                          if duration >= MIN_TREMOR_MOVE_S and not truncated and not np.isnan(tremor).any()
                          else None),
    }


def rest_spectrum(xd, yd):
    """Power spectrum of a rest's wobble (x and y summed): (frequencies, power).

    Multitaper: several orthogonal tapers over the whole rest, averaged. That gives a steady
    estimate even for a 1-second rest (Welch's method would have a single slice to average) and
    the same frequency smoothing for every rest: +-SPECTRUM_HALF_BW_HZ once the rest is longer
    than 1.5 s, slightly wider below. Zero-padded to a fine grid so the peak can be located
    between grid points.
    """
    n = len(xd)
    nw = min(max(1.5, SPECTRUM_HALF_BW_HZ * n / FS), MAX_TAPER_NW)
    k = max(2, min(int(2 * nw) - 1, 2 * int(MAX_TAPER_NW) - 1))
    tapers = _tapers(n, nw, k)
    nfft = max(1024, 1 << (n - 1).bit_length())
    f = np.fft.rfftfreq(nfft, 1.0 / FS)
    p = np.zeros(len(f))
    for sig in (xd, yd):
        p += (np.abs(np.fft.rfft(tapers * sig, nfft, axis=1)) ** 2).mean(axis=0)
    return f, p, nw * FS / n


_TAPER_CACHE = {}


def _tapers(n, nw, k):
    key = (n, round(nw, 3), k)
    if key not in _TAPER_CACHE:
        if len(_TAPER_CACHE) > 64:
            _TAPER_CACHE.clear()
        _TAPER_CACHE[key] = dpss(n, nw, k)
    return _TAPER_CACHE[key]


def rhythm_measures(f, p, half_bw):
    """Band share, peak frequency and rhythm from a rest_spectrum.

    band ratio  power in 4-12 Hz / power in 1-20 Hz. Even, featureless noise already scores
                ~0.42 (8 of the 19 Hz), so on its own it says "in the tremor range", not "rhythmic".
    peak        frequency of the highest point in 3-15 Hz, refined between grid points.
    rhythm      how much of the 1-20 Hz power sits in a peak *above* the surrounding level:
                the power within the peak window minus what the background (median level
                elsewhere) would put there. ~0 for noise, drift or random unsteadiness; close
                to 1 for a steady oscillation. This is what tells tremor from mere wobble.
    """
    total_mask = (f >= TREMOR_TOTAL_HZ[0]) & (f <= TREMOR_TOTAL_HZ[1])
    total = p[total_mask].sum()
    if total <= 0:
        return None, None, None
    band = (f >= TREMOR_BAND_HZ[0]) & (f <= TREMOR_BAND_HZ[1])
    idx = np.flatnonzero((f >= TREMOR_PEAK_SEARCH_HZ[0]) & (f <= TREMOR_PEAK_SEARCH_HZ[1]))
    i = idx[np.argmax(p[idx])]
    peak = f[i]
    if 0 < i < len(p) - 1:
        a, b, c = p[i - 1], p[i], p[i + 1]
        denom = a - 2 * b + c
        if denom < 0:
            peak += 0.5 * (a - c) / denom * (f[1] - f[0])
    win = max(PEAK_WINDOW_HZ, half_bw)
    in_peak = total_mask & (np.abs(f - peak) <= win)
    away = total_mask & (np.abs(f - peak) > 2 * win)
    background = np.median(p[away]) if away.any() else 0.0
    excess = max(0.0, float((p[in_peak] - background).sum()))
    return float(p[band].sum() / total), float(peak), min(1.0, excess / total)


def hold_features(k, a, b):
    x, y = k.x[a:b], k.y[a:b]
    n = b - a
    duration = n / FS
    # Wobble = what's left after removing slow creep. A straight-line fit takes out the offset and
    # a steady creep; the 1 Hz high-pass then also takes out creep that curves or changes speed,
    # which a line can't, so it isn't counted as jitter or leaked into the spectrum.
    xd = _filtfilt(_SOS_DRIFT, detrend(x))
    yd = _filtfilt(_SOS_DRIFT, detrend(y))
    jitter = float(np.sqrt(np.mean(xd ** 2 + yd ** 2)))
    # Filter the hold on its own samples: filtering the whole stroke would let
    # ringing from a fast movement just before/after leak into the hold.
    tremor = np.hypot(_filtfilt(_SOS_TREMOR, xd), _filtfilt(_SOS_TREMOR, yd))
    out = {
        "start_index": a,
        "duration_s": duration,
        "drift_mm_s": float(math.hypot(x[-1] - x[0], y[-1] - y[0]) / duration),
        "jitter_rms_mm": jitter,
        "tremor_rms_mm": float(np.sqrt(np.mean(tremor ** 2))),
        "tremor_peak_hz": None,
        "tremor_band_ratio": None,
        "tremor_rhythm": None,
    }
    if jitter > 0:
        f, p, half_bw = rest_spectrum(xd, yd)
        out["tremor_band_ratio"], out["tremor_peak_hz"], out["tremor_rhythm"] = rhythm_measures(f, p, half_bw)
    return out


def analyse_stroke(t_s, x_mm, y_mm):
    """Analyse one continuous stroke (a single-finger touch, or a burst of mouse motion).

    Returns (movements, holds): lists of feature dicts whose 'start_s' is
    relative to t_s[0].
    """
    r = resample_uniform(np.asarray(t_s, float), np.asarray(x_mm, float), np.asarray(y_mm, float))
    if r is None:
        return [], []
    _, x, y = r
    k = kinematics(x, y)
    if k is None:
        return [], []
    movements = []
    for a, b in segment_movements(k.seg_speed):
        f = movement_features(k, a, b)
        if f:
            f["start_s"] = f.pop("start_index") / FS
            movements.append(f)
    holds = []
    for a, b in segment_holds(k.seg_speed):
        f = hold_features(k, a, b)
        f["start_s"] = f.pop("start_index") / FS
        holds.append(f)
    return movements, holds


# --------------------------------------------------------------------------
# Turning raw rows into strokes
# --------------------------------------------------------------------------

@dataclass
class Stroke:
    t_ns: int                 # session-relative receipt time of the first sample
    t_s: np.ndarray           # sample times relative to the first sample (best clock available)
    x_mm: np.ndarray
    y_mm: np.ndarray


def hardware_times(t_ns, scan_times):
    """Rebuild a smooth timeline from the touchpad's own scan clock.

    Scan time is a wrapping 16-bit counter in 100 us units; receipt times are
    used to resolve wraps and long gaps, and as a fallback when they disagree.
    """
    out = np.zeros(len(t_ns))
    for i in range(1, len(t_ns)):
        rx = (t_ns[i] - t_ns[i - 1]) / 1e9
        dt = rx
        if scan_times[i] is not None and scan_times[i - 1] is not None and rx < 3.0:
            hw = ((scan_times[i] - scan_times[i - 1]) % 65536) / 1e4
            if abs(hw - rx) < 0.05:
                dt = hw
        out[i] = out[i - 1] + dt
    return out


def touchpad_strokes(t_ns, decoded, counts_per_mm):
    """Single-finger touches as strokes. Multi-finger gestures (scroll, zoom) and palms are skipped."""
    hw = hardware_times(t_ns, [d["scan_time"] for d in decoded])
    strokes, cur = [], None

    def finish():
        if cur and len(cur["t"]) >= 10:
            t = np.array(cur["t"])
            strokes.append(Stroke(cur["t_ns"], t - t[0],
                                  np.array(cur["x"]) / counts_per_mm[0], np.array(cur["y"]) / counts_per_mm[1]))

    for i, d in enumerate(decoded):
        fingers = [c for c in d["contacts"] if c["tip"] and c["confidence"]]
        if len(fingers) == 1:
            c = fingers[0]
            if cur is None or cur["id"] != c["id"]:
                finish()
                cur = {"id": c["id"], "t_ns": int(t_ns[i]), "t": [], "x": [], "y": []}
            cur["t"].append(hw[i])
            cur["x"].append(c["x"])
            cur["y"].append(c["y"])
        else:
            finish()
            cur = None
    finish()
    return strokes


def mouse_strokes(t_ns, dx, dy, flags):
    """Bursts of relative mouse motion separated by MOUSE_STROKE_GAP_NS of silence."""
    rel = (flags & MOUSE_MOVE_ABSOLUTE) == 0
    moving = rel & ((dx != 0) | (dy != 0))
    t_ns, dx, dy = t_ns[moving], dx[moving], dy[moving]
    if len(t_ns) == 0:
        return []
    breaks = np.flatnonzero(np.diff(t_ns) > MOUSE_STROKE_GAP_NS) + 1
    strokes = []
    for idx in np.split(np.arange(len(t_ns)), breaks):
        if len(idx) < 5:
            continue
        t = (t_ns[idx] - t_ns[idx[0]]) / 1e9
        x = np.cumsum(dx[idx]) / NOMINAL_COUNTS_PER_MM
        y = np.cumsum(dy[idx]) / NOMINAL_COUNTS_PER_MM
        first_gap = float(np.median(np.diff(t))) if len(t) > 1 else 0.008
        # The mouse was still before the first report and after the last one.
        t = np.concatenate(([-MOUSE_PAD_S, -first_gap], t, [t[-1] + MOUSE_PAD_S]))
        x = np.concatenate(([0.0, 0.0], x, [x[-1]]))
        y = np.concatenate(([0.0, 0.0], y, [y[-1]]))
        strokes.append(Stroke(int(t_ns[idx[0]] - MOUSE_PAD_S * 1e9), t - t[0], x, y))
    return strokes


def extract_clicks(t_ns, flags):
    """[(down_t_ns, button, hold_ms or None)] pairing each press with its release."""
    out, down = [], {}
    for t, f in zip(t_ns, flags):
        if not f:
            continue
        for down_flag, up_flag, name in BUTTONS:
            if f & up_flag and name in down:
                i = down.pop(name)
                out[i] = (out[i][0], name, (t - out[i][0]) / 1e6)
            if f & down_flag:
                down[name] = len(out)
                out.append((int(t), name, None))
    return out


# --------------------------------------------------------------------------
# Incremental extraction over the database
# --------------------------------------------------------------------------

class _AppLookup:
    """Foreground app at a time in one session (loaded on first use: most runs need none)."""

    def __init__(self, conn, sid):
        self.conn, self.sid, self.t = conn, sid, None

    def __call__(self, t_ns):
        if self.t is None:
            rows = self.conn.execute("SELECT t_ns, value FROM context_events WHERE session_id=?"
                                     " AND kind='foreground_app' ORDER BY t_ns", (self.sid,)).fetchall()
            self.t = np.array([r[0] for r in rows], dtype=np.int64)
            self.apps = [r[1] for r in rows]
        i = int(np.searchsorted(self.t, t_ns, side="right")) - 1
        return self.apps[i] if i >= 0 else None


def _add_missing_columns(conn):
    """A newer extractor may add columns (always nullable): add them to the existing tables."""
    import re
    for table, body in re.findall(r"CREATE TABLE IF NOT EXISTS (\w+) \((.*?)\n\);", FEATURE_SCHEMA, re.S):
        have = {r[1] for r in conn.execute(f"PRAGMA table_info({table})")}
        for line in body.splitlines():
            m = re.match(r"\s*(\w+)\s+(INTEGER|REAL|TEXT)\b", line)
            if m and m.group(1) not in have:
                conn.execute(f"ALTER TABLE {table} ADD COLUMN {m.group(1)} {m.group(2)}")


def _forget_reextractable(conn):
    """Delete the features of sessions whose raw input still exists, so they're extracted again.

    Older sessions' raw input has been deleted (maintenance.py): their features are all that is
    left of them, and they hold your baseline, so they're kept as they are.
    """
    sids = [r[0] for r in conn.execute("SELECT DISTINCT session_id FROM raw_chunks")]
    for sid in sids:
        for table in ("movements", "holds", "clicks", "extract_state"):
            conn.execute(f"DELETE FROM {table} WHERE session_id=?", (sid,))
    # The flag scanner continues after the last row it saw; re-extracted rows get new, higher ids.
    for key, table in (("flags_last_hold_id", "holds"), ("flags_last_movement_id", "movements")):
        row = conn.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
        if row is not None:
            kept = conn.execute(f"SELECT COALESCE(MAX(id), 0) FROM {table}").fetchone()[0]
            conn.execute("UPDATE meta SET value=? WHERE key=?", (str(min(int(row[0]), kept)), key))
    return len(sids)


def _ensure_schema(conn, rebuild):
    conn.executescript(FEATURE_SCHEMA)
    _add_missing_columns(conn)
    row = conn.execute("SELECT value FROM meta WHERE key='extractor_version'").fetchone()
    if row is not None and int(row[0]) != EXTRACTOR_VERSION and not rebuild:
        print(f"Feature extractor changed (v{row[0]} -> v{EXTRACTOR_VERSION}); re-extracting what raw input "
              "is still kept.")
        rebuild = True
    if rebuild:
        _forget_reextractable(conn)
    conn.execute("INSERT OR REPLACE INTO meta VALUES ('extractor_version', ?)", (str(EXTRACTOR_VERSION),))
    conn.commit()


def _state(conn, sid, source):
    row = conn.execute("SELECT last_t_ns FROM extract_state WHERE session_id=? AND source=?",
                       (sid, source)).fetchone()
    return row[0] if row else -1


def _save_state(conn, sid, source, t_ns):
    conn.execute("INSERT INTO extract_state VALUES (?, ?, ?) ON CONFLICT(session_id, source)"
                 " DO UPDATE SET last_t_ns=excluded.last_t_ns", (sid, source, int(t_ns)))


def _insert_stroke_features(conn, sid, device_id, source, units, start_wall_ns, stroke, app_at, counts):
    movements, holds = analyse_stroke(stroke.t_s, stroke.x_mm, stroke.y_mm)
    for m in movements:
        t = stroke.t_ns + int(m.pop("start_s") * 1e9)
        conn.execute(
            "INSERT INTO movements (session_id, device_id, source, units, start_wall_ns, duration_s, path_mm,"
            " displacement_mm, straightness, peak_speed, mean_speed, path_speed, time_to_peak_frac, truncated,"
            " n_submovements, norm_jerk, mean_abs_accel, direction_deg, tremor_rms_mm, app)"
            " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (sid, device_id, source, units, start_wall_ns + t, m["duration_s"], m["path_mm"],
             m["displacement_mm"], m["straightness"], m["peak_speed"], m["mean_speed"], m["path_speed"],
             m["time_to_peak_frac"], m["truncated"], m["n_submovements"], m["norm_jerk"], m["mean_abs_accel"],
             m["direction_deg"], m["tremor_rms_mm"], app_at(t)))
    for h in holds:
        t = stroke.t_ns + int(h.pop("start_s") * 1e9)
        conn.execute(
            "INSERT INTO holds (session_id, device_id, start_wall_ns, duration_s, drift_mm_s, jitter_rms_mm,"
            " tremor_rms_mm, tremor_peak_hz, tremor_band_ratio, tremor_rhythm, app) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            (sid, device_id, start_wall_ns + t, h["duration_s"], h["drift_mm_s"], h["jitter_rms_mm"],
             h["tremor_rms_mm"], h["tremor_peak_hz"], h["tremor_band_ratio"], h["tremor_rhythm"], app_at(t)))
    counts["movements"] += len(movements)
    counts["holds"] += len(holds)


def _extract_touchpad(conn, sid, device_id, info, start_wall_ns, is_open, app_at, counts):
    source = f"hid:{device_id}"
    axes = info.get("touchpad", {}).get("axes", {})
    cpm = (axes.get("x", {}).get("counts_per_mm"), axes.get("y", {}).get("counts_per_mm"))
    if not all(cpm) or "preparsed_hex" not in info:
        return
    if sys.platform != "win32":
        return              # Windows touchpad reports are decoded by Windows itself (touchpad.py)
    from touchpad import TouchpadDecoder
    times, reports = rawstore.read(conn, sid, device_id, "hid", after=_state(conn, sid, source))
    if not len(times):
        return
    decoder = TouchpadDecoder(bytes.fromhex(info["preparsed_hex"]))
    decoded = [decoder.decode(r) for r in reports]
    end = len(times)
    if is_open:
        # Only process up to the last moment no finger was down, so a touch
        # that's still in progress is left for the next run.
        lifted = [i for i, d in enumerate(decoded) if not any(c["tip"] for c in d["contacts"])]
        if not lifted:
            return
        end = lifted[-1] + 1
    for stroke in touchpad_strokes(times[:end], decoded[:end], cpm):
        _insert_stroke_features(conn, sid, device_id, "touchpad", "mm", start_wall_ns, stroke, app_at, counts)
    _save_state(conn, sid, source, times[end - 1])


def touch_frames(t_ns, rows):
    """macOS / Linux contact rows (one per finger per frame, rawstore.TOUCH_COLS) -> (frame times,
    frames shaped like touchpad.py's decoded reports). A row with contact -1 is an empty frame
    (every finger lifted)."""
    times, frames = [], []
    for i in range(len(t_ns)):
        if not frames or t_ns[i] != times[-1]:
            times.append(t_ns[i])
            frames.append({"scan_time": None, "contacts": []})
        contact, x, y, tip = (int(v) for v in rows[i])
        if contact >= 0:
            frames[-1]["contacts"].append({"id": contact, "x": x, "y": y, "tip": bool(tip), "confidence": True})
    return np.array(times, dtype=np.int64), frames


def _extract_touch(conn, sid, device_id, info, start_wall_ns, is_open, app_at, counts):
    source = f"touch:{device_id}"
    axes = info.get("touchpad", {}).get("axes", {})
    cpm = (axes.get("x", {}).get("counts_per_mm"), axes.get("y", {}).get("counts_per_mm"))
    if not all(cpm):
        return
    t_ns, rows = rawstore.read(conn, sid, device_id, "touch", after=_state(conn, sid, source))
    if not len(t_ns):
        return
    times, frames = touch_frames(t_ns, rows)
    end = len(frames)
    if is_open:
        lifted = [i for i, f in enumerate(frames) if not any(c["tip"] for c in f["contacts"])]
        if not lifted:
            return
        end = lifted[-1] + 1
    for stroke in touchpad_strokes(times[:end], frames[:end], cpm):
        _insert_stroke_features(conn, sid, device_id, "touchpad", "mm", start_wall_ns, stroke, app_at, counts)
    # Everything up to and including the last row of the last processed frame.
    _save_state(conn, sid, source, times[end - 1])


def _extract_mouse(conn, sid, device_id, name, start_wall_ns, is_open, app_at, counts):
    source = f"mouse:{device_id}"
    t_ns, rows = rawstore.read(conn, sid, device_id, "mouse", after=_state(conn, sid, source))
    if len(rows) == 0:
        return
    dx, dy, mflags, bflags = rows[:, 2], rows[:, 3], rows[:, 1], rows[:, 4]
    end = len(rows)
    if is_open:
        # Cut at the last silence that isn't in the middle of a button press.
        held, safe = set(), []
        for i in range(len(rows) - 1):
            for down_flag, up_flag, bname in BUTTONS:
                if bflags[i] & down_flag:
                    held.add(bname)
                if bflags[i] & up_flag:
                    held.discard(bname)
            if not held and t_ns[i + 1] - t_ns[i] > MOUSE_STROKE_GAP_NS:
                safe.append(i)
        if not safe:
            return
        end = safe[-1] + 1
    sl = slice(0, end)

    # Pointer movement Windows synthesises (touchpad, automation, RDP) is not
    # hand movement; its clicks are still real presses, so keep those.
    if name != NO_HANDLE:
        for stroke in mouse_strokes(t_ns[sl], dx[sl], dy[sl], mflags[sl]):
            _insert_stroke_features(conn, sid, device_id, "mouse", "mm_nominal", start_wall_ns, stroke,
                                    app_at, counts)

    last_press = {}
    prev = conn.execute("SELECT button, MAX(wall_ns) FROM clicks WHERE session_id=? AND device_id IS ?"
                        " GROUP BY button", (sid, device_id)).fetchall()
    for button, wall in prev:
        last_press[button] = wall
    for t, button, hold_ms in extract_clicks(t_ns[sl], bflags[sl]):
        wall = start_wall_ns + t
        interval = (wall - last_press[button]) / 1e6 if button in last_press else None
        last_press[button] = wall
        conn.execute("INSERT INTO clicks (session_id, device_id, wall_ns, button, hold_ms, interval_ms, app)"
                     " VALUES (?,?,?,?,?,?,?)", (sid, device_id, wall, button, hold_ms, interval, app_at(t)))
        counts["clicks"] += 1
    _save_state(conn, sid, source, t_ns[end - 1])


def extract(db_path=DEFAULT_DB, rebuild=False, now_wall_ns=None):
    """Extract features for everything not yet processed. Returns counts of new rows."""
    conn = open_db(db_path)
    _ensure_schema(conn, rebuild)
    now = now_wall_ns if now_wall_ns is not None else time.time_ns()
    counts = {"movements": 0, "holds": 0, "clicks": 0}
    devices = {i: (n, json.loads(j or "{}")) for i, n, j in conn.execute("SELECT id, name, info_json FROM devices")}

    with_raw = {r[0] for r in conn.execute("SELECT DISTINCT session_id FROM raw_chunks")}
    for sid, start_ns, end_ns in conn.execute("SELECT id, start_wall_ns, end_wall_ns FROM sessions").fetchall():
        if sid not in with_raw:
            continue                     # raw input already deleted: nothing left to extract
        is_open = end_ns is None or now - end_ns < SESSION_OPEN_GRACE_NS
        app_at = _AppLookup(conn, sid)
        for device_id in rawstore.devices(conn, sid, "hid"):
            name, info = devices.get(device_id, (None, {}))
            _extract_touchpad(conn, sid, device_id, info, start_ns, is_open, app_at, counts)
        for device_id in rawstore.devices(conn, sid, "touch"):
            name, info = devices.get(device_id, (None, {}))
            _extract_touch(conn, sid, device_id, info, start_ns, is_open, app_at, counts)
        for device_id in rawstore.devices(conn, sid, "mouse"):
            name, _ = devices.get(device_id, (None, {}))
            _extract_mouse(conn, sid, device_id, name, start_ns, is_open, app_at, counts)
        conn.commit()
    conn.close()
    return counts


# --------------------------------------------------------------------------
# Summary
# --------------------------------------------------------------------------

def daily_summary(db_path=DEFAULT_DB):
    """Per-day medians of the main features (local dates). Returns a pandas DataFrame."""
    import pandas as pd
    import db
    conn = db.connect(db_path, readonly=True)

    def day(df, col):
        df["day"] = pd.to_datetime(df[col], unit="ns", utc=True).dt.tz_convert(_local_tz()).dt.date
        return df

    mv = day(db.query_frame(conn, "SELECT * FROM movements"), "start_wall_ns")
    hd = day(db.query_frame(conn, "SELECT * FROM holds"), "start_wall_ns")
    ck = day(db.query_frame(conn, "SELECT * FROM clicks"), "wall_ns")
    conn.close()

    parts = []
    if len(mv):
        mv = mv[mv["truncated"] == 0]   # partial movements would skew duration/speed medians
    if len(mv):
        parts.append(mv.groupby(["day", "source"]).agg(
            movements=("id", "size"),
            peak_speed=("peak_speed", "median"),
            duration_s=("duration_s", "median"),
            straightness=("straightness", "median"),
            submovements=("n_submovements", "mean"),
            norm_jerk=("norm_jerk", "median"),
            move_tremor_mm=("tremor_rms_mm", "median"),
        ))
    if len(hd):
        h = hd.assign(source="touchpad").groupby(["day", "source"]).agg(
            holds=("id", "size"),
            hold_tremor_mm=("tremor_rms_mm", "median"),
            hold_tremor_ratio=("tremor_band_ratio", "median"),
            hold_rhythm=("tremor_rhythm", "median"),
            hold_peak_hz=("tremor_peak_hz", "median"),
        )
        parts.append(h)
    if len(ck):
        parts.append(ck.assign(source="all").groupby(["day", "source"]).agg(
            clicks=("id", "size"), click_hold_ms=("hold_ms", "median")))
    if not parts:
        return pd.DataFrame()
    return pd.concat(parts, axis=1).sort_index()


def _local_tz():
    from datetime import datetime
    return datetime.now().astimezone().tzinfo


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--db", default=DEFAULT_DB)
    parser.add_argument("--rebuild", action="store_true",
                        help="re-extract the features of every session whose raw input is still kept")
    parser.add_argument("--summary", action="store_true", help="print per-day feature summary")
    args = parser.parse_args()

    started = time.perf_counter()
    counts = extract(args.db, rebuild=args.rebuild)
    print(f"Extracted {counts['movements']} movements, {counts['holds']} holds, {counts['clicks']} clicks "
          f"in {time.perf_counter() - started:.1f} s.")
    if args.summary:
        import pandas as pd
        with pd.option_context("display.width", 200, "display.max_columns", 30, "display.precision", 3):
            print(daily_summary(args.db))


if __name__ == "__main__":
    main()

"""Movement check-in: a short, fixed task, so results can be compared across days and people.

Everyday use is messy (what you do changes from day to day), so this is the controlled version:

  1. Target clicking: TARGETS circles, one at a time, at your own pace ("as fast and accurately as
     you comfortably can"). The sequence is the same every time (fixed seed), so the task is too.
     Measured from the pointer's own path:
       - movement time       previous click -> this click (median)
       - throughput (bits/s) Fitts' law: log2(distance / width + 1) / movement time, averaged.
                             Combines speed and difficulty into one number; standard in pointing research
       - accuracy            share of clicks inside the circle
       - path efficiency     straight-line distance / distance the pointer actually travelled (1 = straight)
       - corrections         speed peaks per movement (same rule as features.py: 20% prominence, 0.1 s apart)
     The first target is a warm-up and not counted. A second click within MIN_MT_S of the last one is an
     accidental double-click, not a movement, and is ignored.

  2. Rest hold (touchpad only): one finger kept still on the touchpad for REST_S seconds, read back
     from the recording and measured exactly like an everyday rest (features.hold_features):
     tremor size, rhythm, peak frequency, jitter.

Check-ins are saved with the hand used and an optional label ("tired"...), and compared with your
earlier ones on the same kind of device with the same hand. "Export" writes one row per check-in to a CSV with no names, for studies. The minutes of a
check-in are left out of everyday analysis (deliberate, fast clicking isn't everyday pointing).
"""

import csv
import json
import math
import time

import numpy as np

TARGETS = 31                     # the first is a warm-up: 30 counted
TARGET_DIAMETER = 44             # pixels at 100% scaling
DISTANCES = (160, 320, 480)      # pixels at 100% scaling
SEED = 2026
REST_S = 20
MIN_MT_S = 0.1                   # nobody reaches the next circle this fast: an accidental double-click
MAX_MISSES = 3                   # more than this of 30 and the results ask you to slow down

SCHEMA = """
CREATE TABLE IF NOT EXISTS checkins (
    id                INTEGER PRIMARY KEY,
    started_ns        INTEGER NOT NULL,
    ended_ns          INTEGER NOT NULL,
    label             TEXT,
    device            TEXT,     -- touchpad | mouse
    targets           INTEGER,
    movement_time_s   REAL,     -- median, previous click -> this click
    throughput_bps    REAL,     -- Fitts' law bits per second (mean of ID / MT)
    accuracy          REAL,     -- share of clicks inside the target
    path_efficiency   REAL,     -- median straight distance / travelled distance
    corrections       REAL,     -- mean speed peaks per movement
    rest_tremor_mm    REAL,     -- rest hold (touchpad): 3-15 Hz RMS
    rest_rhythm       REAL,
    rest_peak_hz      REAL,
    rest_jitter_mm    REAL,
    details_json      TEXT,     -- throughput_effective, trials (see click_measures)
    hand              TEXT NOT NULL DEFAULT 'usual'   -- usual | other: the hand you normally use for this
);
"""

MEASURES = (   # (column, label, unit, format, higher is better)
    ("movement_time_s", "Movement time", "s", "{:.2f}", False),
    ("throughput_bps", "Throughput", "bits/s", "{:.2f}", True),
    ("accuracy", "Accuracy", "", "{:.0%}", True),
    ("path_efficiency", "Path efficiency", "", "{:.0%}", True),
    ("corrections", "Corrections per movement", "", "{:.2f}", False),
    ("rest_tremor_mm", "Rest tremor", "mm", "{:.3f}", False),
    ("rest_rhythm", "Rest rhythm", "", "{:.2f}", False),
)


def ensure_schema(conn):
    conn.executescript(SCHEMA)
    if "hand" not in [r[1] for r in conn.execute("PRAGMA table_info(checkins)")]:      # made by 0.5.4
        conn.execute("ALTER TABLE checkins ADD COLUMN hand TEXT NOT NULL DEFAULT 'usual'")
    _drop_double_clicks(conn)
    conn.commit()


def _drop_double_clicks(conn):
    """Up to 0.5.6 an accidental double-click counted as a movement of a few milliseconds, which could
    double the throughput: work those check-ins out again without it. (Path efficiency is a median and
    its paths aren't kept, so it stays as it was.)"""
    for cid, text in conn.execute("SELECT id, details_json FROM checkins WHERE details_json LIKE '%trials%'").fetchall():
        details = json.loads(text)
        kept = [t for t in details["trials"] if t[0] >= MIN_MT_S]
        if not kept or len(kept) == len(details["trials"]):
            continue
        new = _summary(kept)
        details.update(trials=kept, throughput_effective=new.pop("throughput_effective"))
        conn.execute(f"UPDATE checkins SET {', '.join(k + '=?' for k in new)}, details_json=? WHERE id=?",
                     (*new.values(), json.dumps(details), cid))


def targets(width, height, scale=1.0):
    """The fixed sequence of (x, y, radius) for a canvas of this size."""
    rng = np.random.default_rng(SEED)
    r = TARGET_DIAMETER * scale / 2
    margin = r + 8 * scale
    x, y = width / 2, height / 2
    out = [(x, y, r)]
    for _ in range(TARGETS - 1):
        for _attempt in range(200):
            d = DISTANCES[rng.integers(len(DISTANCES))] * scale
            a = rng.uniform(0, 2 * math.pi)
            nx, ny = x + d * math.cos(a), y + d * math.sin(a)
            if margin <= nx <= width - margin and margin <= ny <= height - margin:
                break
        else:                                  # a tiny window: just go somewhere that fits
            nx, ny = rng.uniform(margin, width - margin), rng.uniform(margin, height - margin)
        x, y = nx, ny
        out.append((x, y, r))
    return out


def _corrections(path):
    """Speed peaks in one movement's pointer path [(t_s, x, y)], resampled to 100 Hz."""
    from scipy.signal import find_peaks, savgol_filter
    if len(path) < 4:
        return 1
    t, x, y = (np.array(c, float) for c in zip(*path))
    keep = np.concatenate(([True], np.diff(t) > 0))
    t, x, y = t[keep], x[keep], y[keep]
    if len(t) < 4 or t[-1] - t[0] < 0.05:
        return 1
    tt = np.arange(t[0], t[-1], 0.01)
    xi, yi = np.interp(tt, t, x), np.interp(tt, t, y)
    if len(tt) >= 7:
        xi, yi = savgol_filter(xi, 7, 2), savgol_filter(yi, 7, 2)
    speed = np.hypot(np.gradient(xi), np.gradient(yi)) * 100
    if speed.max() <= 0:
        return 1
    peaks, _ = find_peaks(speed, prominence=0.2 * speed.max(), distance=10)
    return max(1, len(peaks))


def effective_throughput(rows):
    """Throughput corrected for accuracy (ISO 9241-411), in bits/s, or None.

    rows: [(seconds, distance, along)] where along is how far past (+) or short of (-) the target's
    centre the click landed, in the direction of the movement; distances in target widths. Instead of
    the drawn size, the width is the spread of where clicks actually landed (4.133 SD), so rushing and
    missing no longer looks like being faster. Worked out per target distance, then averaged."""
    by_distance = {}
    for mt, d, along in rows:
        by_distance.setdefault(round(d, 1), []).append((mt, d + along, along))
    out = []
    for group in by_distance.values():
        if len(group) < 3:
            continue
        mt, reached, along = np.array(group, float).T
        width = max(4.133 * float(np.std(along, ddof=1)), 0.05)       # never zero (perfect clicks)
        out.append((math.log2(max(float(reached.mean()), 0) / width + 1) / float(mt.mean()), len(group)))
    return float(np.average([v for v, _ in out], weights=[n for _, n in out])) if out else None


def _summary(raw):
    """Measures that follow from the per-click rows (seconds, distance, miss along, miss across, corrections)."""
    mt, d, along, across, corr = np.array(raw, float).T
    return {
        "targets": len(raw),
        "movement_time_s": float(np.median(mt)),
        "throughput_bps": float(np.mean(np.log2(d + 1) / mt)),
        "accuracy": float(np.mean(np.hypot(along, across) <= 0.5005)),       # rows are rounded to 0.001
        "corrections": float(np.mean(corr)),
        # The nominal distances, so clicks that start off-centre still group with their target.
        "throughput_effective": effective_throughput(
            [(r[0], min(DISTANCES, key=lambda n: abs(n / TARGET_DIAMETER - r[1])) / TARGET_DIAMETER, r[2])
             for r in raw]),
    }


def click_measures(trials):
    """trials: [{'start': (x, y), 'target': (x, y, r), 'click': (x, y), 'mt': seconds,
    'path': [(t, x, y), ...]}], the first being the warm-up. Returns the summary dict."""
    counted = [tr for tr in trials[1:] if tr["mt"] >= MIN_MT_S]
    if not counted:
        return {}
    eff, raw = [], []
    for tr in counted:
        (sx, sy), (tx, ty, r), (cx, cy) = tr["start"], tr["target"], tr["click"]
        d = math.hypot(tx - sx, ty - sy)
        pts = np.array([(p[1], p[2]) for p in tr["path"]] + [(cx, cy)], float)
        travelled = float(np.hypot(*np.diff(np.vstack(([sx, sy], pts)), axis=0).T).sum())
        straight = math.hypot(cx - sx, cy - sy)
        if travelled > 0:
            eff.append(min(1.0, straight / travelled))
        ux, uy = ((tx - sx) / d, (ty - sy) / d) if d else (1.0, 0.0)
        ex, ey = cx - tx, cy - ty                              # the miss, in target widths:
        raw.append((round(tr["mt"], 4), round(d / (2 * r), 3),
                    round((ex * ux + ey * uy) / (2 * r), 3),   # along the movement
                    round((ey * ux - ex * uy) / (2 * r), 3),   # and across it
                    _corrections(tr["path"])))
    return {
        **_summary(raw),
        "path_efficiency": float(np.median(eff)) if eff else None,
        "trials": raw,             # (seconds, distance, miss along, miss across, corrections), under 1 kB
    }


def rest_measures(traces):
    """Rest-hold measures from simulate.record() traces (touchpad only), or {}."""
    import features as F
    best = None
    for tr in traces:
        if tr.units != "mm":
            continue
        _, holds = F.analyse_stroke(tr.t, tr.x, tr.y)
        for h in holds:
            if best is None or h["duration_s"] > best["duration_s"]:
                best = h
    if best is None:
        return {}
    return {"rest_tremor_mm": best["tremor_rms_mm"], "rest_rhythm": best["tremor_rhythm"],
            "rest_peak_hz": best["tremor_peak_hz"], "rest_jitter_mm": best["jitter_rms_mm"],
            "rest_seconds": best["duration_s"]}


def save(conn, started_ns, ended_ns, label, device, result, hand="usual"):
    ensure_schema(conn)
    cols = ("targets", "movement_time_s", "throughput_bps", "accuracy", "path_efficiency", "corrections",
            "rest_tremor_mm", "rest_rhythm", "rest_peak_hz", "rest_jitter_mm")
    cur = conn.execute(
        f"INSERT INTO checkins (started_ns, ended_ns, label, device, hand, {', '.join(cols)}, details_json)"
        f" VALUES (?, ?, ?, ?, ?, {', '.join('?' * len(cols))}, ?)",
        (started_ns, ended_ns, (label or '').strip() or None, device, hand, *[result.get(c) for c in cols],
         json.dumps({k: v for k, v in result.items() if k not in cols})))
    conn.commit()
    return cur.lastrowid


def usual(conn, before_id, device, hand="usual", n=10):
    """Median of each measure over your last n earlier check-ins on the same kind of device
    with the same hand (any label), or {} if none."""
    try:
        rows = conn.execute(f"SELECT {', '.join(m[0] for m in MEASURES)} FROM checkins WHERE id < ?"
                            " AND device IS ? AND hand = ? ORDER BY id DESC LIMIT ?", (before_id, device, hand, n)).fetchall()
    except Exception:
        return {}
    out = {}
    for i, (col, *_rest) in enumerate(MEASURES):
        vals = [r[i] for r in rows if r[i] is not None]
        if vals:
            out[col] = float(np.median(vals))
    out["n"] = len(rows)
    return out


def compare(value, usual_value, col):
    """'12% slower than usual', 'about the same as usual', or '' when there's nothing to compare."""
    if value is None or usual_value is None or not usual_value:
        return ""
    change = (value - usual_value) / abs(usual_value)
    if abs(change) < 0.05:
        return "about the same as usual"
    if col == "movement_time_s":
        word = "slower" if change > 0 else "faster"
    else:
        word = "higher" if change > 0 else "lower"
    return f"{abs(change):.0%} {word} than usual"


def windows(conn, pad_s=30):
    """(start_ns, end_ns) of each check-in: left out of everyday analysis."""
    try:
        return [(a - pad_s * 10**9, b + pad_s * 10**9)
                for a, b in conn.execute("SELECT started_ns, ended_ns FROM checkins")]
    except Exception:
        return []


def export_csv(conn, path):
    """One row per check-in, no names. Returns the number of rows."""
    ensure_schema(conn)
    cols = ("started_ns", "label", "device", "hand", "targets", "movement_time_s", "throughput_bps", "accuracy", "path_efficiency",
            "corrections", "rest_tremor_mm", "rest_rhythm", "rest_peak_hz", "rest_jitter_mm", "details_json")
    rows = conn.execute(f"SELECT {', '.join(cols)} FROM checkins ORDER BY started_ns").fetchall()
    with open(path, "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(("date_time",) + cols[1:-1] + ("throughput_effective_bps",))
        for r in rows:
            w.writerow((time.strftime("%Y-%m-%d %H:%M", time.localtime(r[0] / 1e9)),)
                       + tuple("" if v is None else v for v in
                               r[1:-1] + (json.loads(r[-1] or "{}").get("throughput_effective"),)))
    return len(rows)

"""Flags: moments worth reviewing, and sustained trends.

Moment flags
    Individual holds (finger resting on the touchpad) or slow movements that
    look like tremor. 'likely' = large, steadily rhythmic 4-12 Hz motion; 'uncertain'
    = weaker or less rhythmic. Each flag stores a short clip of the raw finger
    trace (kept even after raw data is deleted) so it can be replayed and
    reviewed in the dashboard.

    Reviews are the user's labels: 'tremor', 'not_tremor' or 'disregarded'. Labels
    are kept as training data for a future model, and 'not_tremor' reviews
    already raise the bar for 'uncertain' flags so the same kind of moment
    stops being flagged.

Trend flags
    Created by baseline.trend_events() when a feature shows a sustained change.

The thresholds are starting points; they should be tuned on real data.
"""

import json
import math
import time
from datetime import date, datetime

import numpy as np

import baseline as B
import features as F

# Rest flags need size *and* rhythm (features.rhythm_measures: the share of the motion in one
# spectral peak above the background). Calibrated in 0.5.2 on 722 real touchpad rests of one
# healthy user, with and without simulated tremor added (4 and 8 Hz):
#   real rests                     0 flagged (their peaks sit at ~3 Hz, below PEAK_RANGE_HZ)
#   0.1 mm peak-to-peak tremor     ~90% uncertain, 0% likely
#   0.3 mm peak-to-peak tremor     100% uncertain, ~97% likely
HOLD_LIKELY_RMS = 0.05          # mm of 3-15 Hz motion while resting...
HOLD_LIKELY_RHYTHM = 0.7        # ...and most of the resting motion is one steady rhythm
HOLD_UNCERTAIN_RMS = 0.025
HOLD_UNCERTAIN_RHYTHM = 0.5
PEAK_RANGE_HZ = (3.5, 12.5)
MOVE_UNCERTAIN_RMS = 0.12       # absolute floor for tremor-while-moving flags (see personal_move_threshold)
MOVE_MAX_MEAN_SPEED = 60.0      # only slow movements (fast ones leak into the band)
MOVE_MIN_HISTORY = 300          # slow movements needed before any tremor-while-moving flag
MOVE_HISTORY_DAYS = 30
MOVE_PERSONAL_PERCENTILE = 99.5
MAX_MOMENT_FLAGS_PER_DAY = 12   # default for Settings > "At most N uncertain flags a day"; 'likely' always added
MERGE_WINDOW_S = 30             # one flag per device per 30 s
CLIP_PAD_S = 1.5
FEEDBACK_MIN = 3                # dismissals needed before thresholds adapt
FEEDBACK_DAYS = 90

LEVEL_RANK = {"uncertain": 0, "likely": 1, "notice": 2, "warning": 3}
REVIEWS = ("unreviewed", "tremor", "not_tremor", "disregarded", "acknowledged", "test")
# acknowledged: trend flags. disregarded: you weren't sure, or were deliberately imitating a tremor;
# the flag is hidden. test: made by the tremor simulator. Disregarded and test moments (and the few
# minutes around them) are left out of everything that learns from you: the personal model, the
# threshold feedback, your movement-tremor threshold and the trend baseline.
LEFT_OUT = ("disregarded", "test")
TEST_MARGIN_S = 120


def test_windows(conn):
    """(start_ns, end_ns) left out of learning: around each flag you disregarded or the simulator
    made, just after each mouse sensitivity change, and during movement check-ins."""
    import checkin
    import scaling
    m = TEST_MARGIN_S * 10**9
    try:
        out = [(a - m, b + m) for a, b in conn.execute(
            "SELECT start_wall_ns, end_wall_ns FROM flags WHERE review IN ('disregarded', 'test')"
            " AND start_wall_ns IS NOT NULL")]
    except Exception:
        out = []
    # and the minutes after a mouse sensitivity change, and movement check-ins (deliberate, not everyday)
    return out + scaling.adaptation_windows(conn) + checkin.windows(conn)


def in_test_window(t_ns, windows):
    return any(a <= t_ns <= b for a, b in windows)

SCHEMA = """
CREATE TABLE IF NOT EXISTS flags (
    id               INTEGER PRIMARY KEY,
    created_wall_ns  INTEGER NOT NULL,
    kind             TEXT NOT NULL,   -- hold_tremor | movement_tremor | trend | population
    level            TEXT NOT NULL,   -- uncertain | likely | notice | warning
    session_id       INTEGER,
    device_id        INTEGER,
    start_wall_ns    INTEGER,
    end_wall_ns      INTEGER,
    metric           TEXT,            -- trend/population flags
    day              TEXT,            -- trend/population flags
    score            REAL,
    details_json     TEXT,
    clip_json        TEXT,            -- raw trace for replay (moment flags)
    review           TEXT NOT NULL DEFAULT 'unreviewed',
    reviewed_wall_ns INTEGER,
    note             TEXT,
    notified         INTEGER NOT NULL DEFAULT 0,
    UNIQUE (kind, metric, device_id, day)
);
"""


def ensure_schema(conn):
    conn.executescript(SCHEMA)
    # 0.5.2 merged "Not sure" and "I was testing" into "Disregard" (simulator flags stay 'test').
    conn.execute("UPDATE flags SET review='disregarded' WHERE review='unsure'"
                 " OR (review='test' AND details_json NOT LIKE '%\"simulated\"%')")
    conn.commit()


def _meta_int(conn, key):
    row = conn.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
    return int(row[0]) if row else 0


def _set_meta(conn, key, value):
    conn.execute("INSERT OR REPLACE INTO meta VALUES (?, ?)", (key, str(value)))


# --------------------------------------------------------------------------
# Thresholds (adapted by the user's reviews)
# --------------------------------------------------------------------------

def _timeline(conn):
    import context
    try:
        return context.Timeline(conn)
    except Exception:
        return None


def _everyday(timeline, t_ns):
    """True where the moment was ordinary use (not a game, drawing app, remote desktop...)."""
    if timeline is None:
        return np.ones(np.size(t_ns), bool) if np.ndim(t_ns) else True
    return timeline.kind_at(t_ns) == "normal"


def thresholds(conn, now_ns=None, hold_feedback=True, timeline=None):
    """Flag thresholds, raised by 'not tremor' answers.

    hold_feedback=False once the personal model exists: the model learns *which kind* of
    moment you dismiss (say fast typing vibration), whereas this simple rule would raise
    the bar for every kind (including slow rest tremor you do want to see).
    """
    now_ns = now_ns or time.time_ns()
    th = {"hold_uncertain_rms": HOLD_UNCERTAIN_RMS, "hold_likely_rms": HOLD_LIKELY_RMS}
    since = now_ns - FEEDBACK_DAYS * 86400 * 10**9

    def dismissed(kind, device_id=None):
        rows = conn.execute("SELECT details_json FROM flags WHERE kind=? AND review='not_tremor' AND level='uncertain'"
                            " AND created_wall_ns >= ?" + (" AND device_id IS ?" if kind == "movement_tremor" else ""),
                            (kind, since) + ((device_id,) if kind == "movement_tremor" else ())).fetchall()
        return [json.loads(r[0])["tremor_rms_mm"] for r in rows]

    if hold_feedback:
        rms = dismissed("hold_tremor")
        if len(rms) >= FEEDBACK_MIN:
            th["hold_uncertain_rms"] = min(HOLD_LIKELY_RMS, max(HOLD_UNCERTAIN_RMS, 1.1 * float(np.median(rms))))
    # Tremor while moving: one threshold per device (a mouse in counts and a touchpad in mm aren't
    # comparable), each from that device's own history.
    try:
        devices = [r[0] for r in conn.execute("SELECT device_id FROM movements GROUP BY device_id"
                                              " ORDER BY MAX(start_wall_ns) DESC")]
    except Exception:
        devices = []
    th["move_by_device"] = {}
    for dev in devices:
        value = personal_move_threshold(conn, now_ns, timeline, device_id=dev)
        rms = dismissed("movement_tremor", dev)
        if len(rms) >= FEEDBACK_MIN:
            value = max(value, 1.1 * float(np.median(rms)))
        th["move_by_device"][dev] = value
    # The most recently used device's, for callers that want one number (tests, the simulator).
    th["move_uncertain_rms"] = th["move_by_device"][devices[0]] if devices else math.inf
    return th


def personal_move_threshold(conn, now_ns, timeline=None, device_id=None):
    """Tremor-while-moving threshold, from your own recent slow movements.

    Real finger movement always carries some 4-12 Hz content (small corrections as you
    steer), and how much differs between people and devices; on the first real touchpad
    data, ordinary slow movements had a median of ~0.33 mm. So a fixed threshold flags
    normal movement. Instead: no flags until there's enough of your own history, then only
    movements in your top 0.5%, and never below the absolute floor.

    With device_id: only that device's movements since its sensitivity last changed (a new mouse
    DPI or Windows pointer speed), so after a change the flags wait for fresh history.
    """
    import scaling
    since = now_ns - MOVE_HISTORY_DAYS * 86400 * 10**9
    if device_id is not None:
        since = max(since, scaling.last_change_ns(conn, device_id))
    tests = test_windows(conn)
    try:
        rows = [r for r in conn.execute(
            "SELECT tremor_rms_mm, start_wall_ns FROM movements WHERE truncated=0 AND tremor_rms_mm IS NOT NULL"
            " AND COALESCE(path_speed, mean_speed) < ? AND start_wall_ns >= ?"
            + (" AND device_id IS ?" if device_id is not None else ""),
            (MOVE_MAX_MEAN_SPEED, since) + ((device_id,) if device_id is not None else ()))
            if not in_test_window(r[1], tests)]
        everyday = _everyday(timeline if timeline is not None else _timeline(conn),
                             np.array([r[1] for r in rows], dtype=np.int64)) if rows else []
        vals = [r[0] for r, ok in zip(rows, everyday) if ok]   # games etc. aren't your normal range
    except Exception:
        vals = []
    if len(vals) < MOVE_MIN_HISTORY:
        return math.inf
    return max(MOVE_UNCERTAIN_RMS, float(np.percentile(vals, MOVE_PERSONAL_PERCENTILE)))


def classify_hold(h, th):
    rms, rhythm, peak = h["tremor_rms_mm"], h["tremor_rhythm"], h["tremor_peak_hz"]
    if rms is None or rhythm is None or peak is None:
        return None
    if not PEAK_RANGE_HZ[0] <= peak <= PEAK_RANGE_HZ[1]:
        return None
    if rms >= th["hold_likely_rms"] and rhythm >= HOLD_LIKELY_RHYTHM:
        return "likely"
    if rms >= th["hold_uncertain_rms"] and rhythm >= HOLD_UNCERTAIN_RHYTHM:
        return "uncertain"
    return None


HOLD_DETAILS = ("duration_s", "tremor_rms_mm", "tremor_peak_hz", "tremor_band_ratio", "tremor_rhythm",
                "jitter_rms_mm", "app")
MOVE_DETAILS = ("duration_s", "tremor_rms_mm", "mean_speed", "path_speed", "path_mm", "app")


def judge_hold(h, th, personal):
    """(level or None, details) for one hold: the thresholds, then what your past answers say."""
    import model as M
    level = classify_hold(h, th)
    if not level:
        return None, None
    details = {k: h[k] for k in HOLD_DETAILS}
    p = M.predict(personal, details)
    if p is not None:
        details["model_p"] = p
        if level == "uncertain" and p < M.SUPPRESS_P:
            return None, details                  # your past answers say this kind isn't tremor
        if level == "uncertain" and p > M.UPGRADE_P:
            level = "likely"
    return level, details


def classify_movement(m, th):
    rms = m["tremor_rms_mm"]
    speed = m["path_speed"] if m["path_speed"] is not None else m["mean_speed"]
    if rms is None or m["truncated"] or speed >= MOVE_MAX_MEAN_SPEED:
        return None
    limit = th.get("move_by_device", {}).get(m["device_id"], th.get("move_uncertain_rms", math.inf))
    return "uncertain" if rms >= limit else None


# --------------------------------------------------------------------------
# Replay clips
# --------------------------------------------------------------------------

def build_clip(conn, session_id, device_id, start_wall_ns, end_wall_ns):
    """Raw finger/mouse trace around a moment: {'units', 't', 'x', 'y', 'mark'} or None."""
    row = conn.execute("SELECT start_wall_ns FROM sessions WHERE id=?", (session_id,)).fetchone()
    dev = conn.execute("SELECT name, info_json FROM devices WHERE id=?", (device_id,)).fetchone()
    if not row or not dev:
        return None
    t0 = start_wall_ns - row[0] - int(CLIP_PAD_S * 1e9)
    t1 = end_wall_ns - row[0] + int(CLIP_PAD_S * 1e9)
    info = json.loads(dev[1] or "{}")

    import rawstore
    is_touch = "touchpad" in info and "preparsed_hex" not in info       # macOS / Linux contacts
    if "preparsed_hex" in info or is_touch:
        axes = info.get("touchpad", {}).get("axes", {})
        cpm = (axes["x"]["counts_per_mm"], axes["y"]["counts_per_mm"])
        if is_touch:
            t_rows, rows = rawstore.read(conn, session_id, device_id, "touch", t_from=t0, t_to=t1)
            t_ns, decoded = F.touch_frames(t_rows, rows)
        else:
            from touchpad import TouchpadDecoder
            t_ns, reports = rawstore.read(conn, session_id, device_id, "hid", t_from=t0, t_to=t1)
            dec = TouchpadDecoder(bytes.fromhex(info["preparsed_hex"]))
            decoded = [dec.decode(r) for r in reports]
        if len(decoded) < 5:
            return None
        hw = F.hardware_times(t_ns, [d["scan_time"] for d in decoded])
        t, x, y = [], [], []
        for ti, d in zip(hw, decoded):
            fingers = [c for c in d["contacts"] if c["tip"] and c["confidence"]]
            if len(fingers) == 1:
                t.append(ti)
                x.append(fingers[0]["x"] / cpm[0])
                y.append(fingers[0]["y"] / cpm[1])
        units, first_ns = "mm", int(t_ns[0])
        size = [axes["x"].get("size_mm"), axes["y"].get("size_mm")]
    else:
        t_rows, rows = rawstore.read(conn, session_id, device_id, "mouse", t_from=t0, t_to=t1)
        moving = (rows[:, 2] != 0) | (rows[:, 3] != 0)
        t_rows, rows = t_rows[moving], rows[moving]
        if len(rows) < 5:
            return None
        first_ns = int(t_rows[0])
        t = list((t_rows - first_ns) / 1e9)
        x = list(np.cumsum(rows[:, 2]) / F.NOMINAL_COUNTS_PER_MM)
        y = list(np.cumsum(rows[:, 3]) / F.NOMINAL_COUNTS_PER_MM)
        units, size = "mm_nominal", None
    if len(t) < 5:
        return None
    offset = (first_ns + row[0] - start_wall_ns) / 1e9   # clip time of the flagged moment's start
    return {
        "units": units, "pad_size_mm": size,
        "t": [round(v, 4) for v in t], "x": [round(v, 4) for v in x], "y": [round(v, 4) for v in y],
        "mark": [round(-offset, 3), round(-offset + (end_wall_ns - start_wall_ns) / 1e9, 3)],
    }


# --------------------------------------------------------------------------
# Scanning for moment flags
# --------------------------------------------------------------------------

def _day_of(wall_ns):
    return datetime.fromtimestamp(wall_ns / 1e9).date().isoformat()


def _add_moment(conn, kind, level, row, score, details, now_ns, per_day, max_per_day=MAX_MOMENT_FLAGS_PER_DAY):
    start, end = row["start_wall_ns"], row["start_wall_ns"] + int(row["duration_s"] * 1e9)
    near = conn.execute(
        "SELECT id, level FROM flags WHERE kind IN ('hold_tremor','movement_tremor') AND device_id IS ?"
        " AND start_wall_ns BETWEEN ? AND ?",
        (row["device_id"], start - MERGE_WINDOW_S * 10**9, start + MERGE_WINDOW_S * 10**9)).fetchone()
    if near:
        if LEVEL_RANK[level] > LEVEL_RANK[near[1]]:
            conn.execute("UPDATE flags SET level=?, score=?, details_json=?, notified=0 WHERE id=?",
                         (level, score, json.dumps(details), near[0]))
            return near[0]
        return None
    day = _day_of(start)
    if level == "uncertain" and per_day.get(day, 0) >= max_per_day:
        return None
    clip = build_clip(conn, row["session_id"], row["device_id"], start, end)
    cur = conn.execute(
        "INSERT INTO flags (created_wall_ns, kind, level, session_id, device_id, start_wall_ns, end_wall_ns,"
        " score, details_json, clip_json) VALUES (?,?,?,?,?,?,?,?,?,?)",
        (now_ns, kind, level, row["session_id"], row["device_id"], start, end, score,
         json.dumps(details), json.dumps(clip) if clip else None))
    per_day[day] = per_day.get(day, 0) + 1
    return cur.lastrowid


def scan_moments(conn, now_ns=None, max_per_day=MAX_MOMENT_FLAGS_PER_DAY, flag_movement=False):
    """Flag new holds/movements since the last scan. Returns new or upgraded flag ids.

    max_per_day: 'uncertain' moment flags a day (Settings); 'likely' ones are always added.
    flag_movement: also flag tremor while moving (Settings; off by default). In early real use
    every one of these that was reviewed was a false alarm. Movement tremor is measured and followed
    as a trend either way. Movements seen while it's off are not flagged later if it's turned on."""
    import db
    import model as M
    ensure_schema(conn)
    now_ns = now_ns or time.time_ns()
    personal = M.refresh(conn)                # retrains when you've answered more flags
    timeline = _timeline(conn)                # games, drawing apps, remote desktops: never flagged
    th = thresholds(conn, now_ns, hold_feedback=personal is None, timeline=timeline)
    per_day = dict(conn.execute(
        "SELECT strftime('%Y-%m-%d', start_wall_ns / 1e9, 'unixepoch', 'localtime'), COUNT(*) FROM flags"
        " WHERE kind IN ('hold_tremor','movement_tremor') AND review NOT IN ('not_tremor', 'disregarded', 'test') GROUP BY 1").fetchall())
    new_ids = []
    old_factory = conn.row_factory
    conn.row_factory = db.Row
    try:
        last_hold = _meta_int(conn, "flags_last_hold_id")
        for h in conn.execute("SELECT * FROM holds WHERE id > ? ORDER BY id", (last_hold,)).fetchall():
            level, details = judge_hold(h, th, personal) if _everyday(timeline, h["start_wall_ns"]) else (None, None)
            if level:
                fid = _add_moment(conn, "hold_tremor", level, h, h["tremor_rms_mm"] * h["tremor_rhythm"],
                                  details, now_ns, per_day, max_per_day)
                if fid:
                    new_ids.append(fid)
            last_hold = h["id"]
        _set_meta(conn, "flags_last_hold_id", last_hold)

        last_move = _meta_int(conn, "flags_last_movement_id")
        for m in conn.execute("SELECT * FROM movements WHERE id > ? ORDER BY id", (last_move,)).fetchall():
            level = classify_movement(m, th) if flag_movement and _everyday(timeline, m["start_wall_ns"]) else None
            if level:
                details = {k: m[k] for k in MOVE_DETAILS}
                fid = _add_moment(conn, "movement_tremor", level, m, m["tremor_rms_mm"], details, now_ns, per_day,
                                  max_per_day)
                if fid:
                    new_ids.append(fid)
            last_move = m["id"]
        _set_meta(conn, "flags_last_movement_id", last_move)
    finally:
        conn.row_factory = old_factory
    conn.commit()
    return new_ids


# --------------------------------------------------------------------------
# Trend flags
# --------------------------------------------------------------------------

def _clean(obj):
    if isinstance(obj, dict):
        return {k: _clean(v) for k, v in obj.items()}
    if isinstance(obj, (np.floating, float)):
        return None if math.isnan(obj) else float(obj)
    if isinstance(obj, np.integer):
        return int(obj)
    return obj


def record_trends(conn, results, now_ns=None):
    """Store new trend/population flags. Returns ids of newly created flags."""
    ensure_schema(conn)
    now_ns = now_ns or time.time_ns()
    new_ids = []
    for metric, device_id, day, level, details in B.trend_events(results):
        cur = conn.execute(
            "INSERT OR IGNORE INTO flags (created_wall_ns, kind, level, device_id, metric, day, score, details_json)"
            " VALUES (?, 'trend', ?, ?, ?, ?, ?, ?)",
            (now_ns, level, int(device_id), metric, day.isoformat(), details["cusum"], json.dumps(_clean(details))))
        if cur.rowcount:
            new_ids.append(cur.lastrowid)
    today = date.today().isoformat()
    for metric, device_id in B.population_notes(results):
        conn.execute(
            "INSERT OR IGNORE INTO flags (created_wall_ns, kind, level, device_id, metric, day, details_json, notified)"
            " VALUES (?, 'population', 'notice', ?, ?, ?, ?, ?)",
            (now_ns, int(device_id), metric, today,
             json.dumps({"label": B.METRIC_BY_NAME[metric].label,
                         "note": "Generic reference values are provisional."}),
             0 if B.GENERIC_VALIDATED else 1))      # provisional: shown in the dashboard, never notified
    conn.commit()
    return new_ids


# --------------------------------------------------------------------------
# Review / notification helpers for the app and dashboard
# --------------------------------------------------------------------------

def set_review(conn, flag_id, review, note=None):
    if review not in REVIEWS:
        raise ValueError(review)
    conn.execute("UPDATE flags SET review=?, note=?, reviewed_wall_ns=? WHERE id=?",
                 (review, note, time.time_ns() if review != "unreviewed" else None, flag_id))
    conn.commit()


def take_notifications(conn, include_uncertain=True):
    """Unnotified flags that deserve a notification; marks them all notified."""
    ensure_schema(conn)
    rows = conn.execute("SELECT id, kind, level, details_json FROM flags WHERE notified=0").fetchall()
    conn.execute("UPDATE flags SET notified=1 WHERE notified=0")
    conn.commit()
    return [r for r in rows if include_uncertain or r[2] != "uncertain"]

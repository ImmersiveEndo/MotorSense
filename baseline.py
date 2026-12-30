"""Step 4: personal baseline and change detection.

How it works
------------
1. Daily values. For every device, each feature (resting tremor, movement
   speed, click hold time, ...) is summarised per day *and per 6-hour block of
   the day*, because people move differently at 9am and 11pm. A block only
   counts if it has enough observations.

2. Baseline. Each day's values are compared with a baseline built from that
   device's own history, 7-90 days back. The 7-day lag stops a change from
   immediately becoming the new normal. Blocks with enough history get their
   own time-of-day baseline.

   The personal baseline is blended with a generic one: with no history the
   generic baseline is used, and the personal one takes over gradually as
   days accumulate (weight = days / (days + 10)), feature by feature. For
   change detection only the *spread* is blended; the center is purely
   personal (see blended_baseline for why).

3. Change detection. Each day's deviation (a z-score, signed so that positive
   always means "in the concerning direction") feeds a CUSUM: a running sum
   that ignores ordinary day-to-day noise but grows steadily when a feature
   stays shifted. A feature is "in alarm" when its CUSUM passes a threshold.
   There are two of them per feature: one against the rolling baseline (finds
   changes over weeks) and one against the user's first month (finds slow
   drift over months that a rolling baseline would gradually absorb).

4. Status. Nothing is ever reported until there are at least 14 days of
   personal history. After that: 'ok', 'notice' (one area shows a sustained
   change), or 'warning' (several independent areas changed, or one changed
   strongly).

The generic numbers below are placeholders chosen from typical movement
ranges; they matter only for the first few weeks, and they should be replaced
with values measured across many users once that data exists.
"""

import math
import time
from dataclasses import dataclass
from datetime import date, datetime

import numpy as np

WINDOW_DAYS = 90         # rolling baseline looks back this far...
LAG_DAYS = 7             # ...but ignores the most recent week
READY_DAYS = 14          # personal days needed before anything is reported
ANCHOR_DAYS = 28         # the user's first month, kept as a long-term reference
K_GENERIC = 10.0         # personal weight = days / (days + K_GENERIC)
K_BLOCK = 7.0            # same idea for time-of-day blocks vs whole-day baseline
MIN_BLOCK_DAYS = 3
MIN_SCALE_FRAC = 0.5     # personal spread is never trusted below half the generic spread
CUSUM_K = 0.5            # deviations smaller than this (in SDs) are treated as noise
# The first-month reference never updates, so any error in estimating it
# persists forever; it's there to catch large slow drift, so it gets more slack.
CUSUM_K_ANCHOR = 0.75
# Alarm threshold. With 10 features x 2 detectors running daily, the textbook
# h=5 (one false alarm per ~940 days *per detector*) would give a false notice
# every ~7 weeks overall. h=10 was chosen by simulation (see
# tests/test_baseline.py): few false notices per user-year, while a sustained
# 1-SD shift is still caught in ~3 weeks and a 2-SD shift in ~1 week.
CUSUM_H = 10.0
REARM_DAYS = 14          # an alarm that flickers off and on within this is one episode
RECENT_DAYS = 7          # an alarm must involve data from the last week to count as current
MAX_DAY_Z = 4.0          # one day counts for at most this many SDs, so a single freak day can't raise a notice
MIN_HOLD_MS = 15         # no finger presses and lets go this fast: a program (auto-clicker) or a worn switch
POPULATION_Z = 4.0       # "far outside the typical range" check against the generic baseline
GENERIC_VALIDATED = False  # placeholder generic values: population check is shown, never notified

BLOCK_NAMES = ["night", "morning", "afternoon", "evening"]


@dataclass(frozen=True)
class Metric:
    name: str
    label: str
    group: str            # independent areas: tremor | slowness | smoothness | amplitude | clicks | typing
    table: str
    column: str
    agg: str              # median | p90 | mean | iqr
    direction: int        # +1: higher is concerning, -1: lower is concerning
    generic_center: float
    generic_scale: float  # typical day-to-day spread of the daily value
    min_n: int            # observations needed in a day-block for it to count
    unit: str
    where: str = ""       # pandas query applied before aggregating
    context: str = "normal"   # which time it's measured in: everyday use ("normal") or games ("game")


# From real touchpad rests (one person, 6 days: daily medians 0.31-0.35); spread kept cautious.
GENERIC_RHYTHM_CENTER, GENERIC_RHYTHM_SCALE = 0.33, 0.03
MID = "truncated == 0 and path_mm >= 10 and path_mm <= 60"   # comparable-size movements
METRICS = [
    Metric("hold_tremor", "Resting tremor (typical)", "tremor", "holds", "tremor_rms_mm", "median",
           +1, 0.010, 0.004, 5, "mm"),
    Metric("hold_tremor_p90", "Resting tremor (strongest 10%)", "tremor", "holds", "tremor_rms_mm", "p90",
           +1, 0.025, 0.010, 10, "mm"),
    # Share of resting motion that is one steady rhythm (features.rhythm_measures); replaced the plain
    # 4-12 Hz share in 0.5.2, which even featureless noise puts at ~0.4.
    Metric("hold_rhythm", "Steady rhythm in resting motion", "tremor", "holds", "tremor_rhythm",
           "median", +1, GENERIC_RHYTHM_CENTER, GENERIC_RHYTHM_SCALE, 5, "", "tremor_rhythm == tremor_rhythm"),
    # Generic values from the first real touchpad data (one person, first day): real slow finger
    # movement carries far more 4-12 Hz content (~0.33 mm) than smooth synthetic movements.
    Metric("move_tremor", "Tremor during slow movements", "tremor", "movements", "tremor_rms_mm", "median",
           +1, 0.33, 0.08, 10, "mm", "truncated == 0 and path_speed < 60 and tremor_rms_mm == tremor_rms_mm"),
    Metric("peak_speed", "Movement speed", "slowness", "movements", "peak_speed", "median",
           -1, 120.0, 20.0, 15, "mm/s", MID),
    Metric("duration", "Movement time", "slowness", "movements", "duration_s", "median",
           +1, 0.45, 0.06, 15, "s", MID),
    Metric("amplitude", "Typical movement size", "amplitude", "movements", "path_mm", "median",
           -1, 15.0, 4.0, 20, "mm", "truncated == 0"),
    Metric("submovements", "Corrections per movement", "smoothness", "movements", "n_submovements", "mean",
           +1, 1.4, 0.15, 15, "", MID),
    Metric("jerk", "Jerkiness", "smoothness", "movements", "norm_jerk", "median",
           +1, 40.0, 10.0, 15, "", MID + " and norm_jerk == norm_jerk"),
    Metric("click_hold", "Click hold time", "clicks", "clicks", "hold_ms", "median",
           +1, 110.0, 15.0, 10, "ms", "hold_ms == hold_ms"),
    # Typing (only with the opt-in keystroke timing). Longer, more variable key holds are among
    # the best-studied keyboard signs of slowed movement.
    Metric("key_hold", "Key hold time (typing)", "typing", "keys", "hold_ms", "median",
           +1, 100.0, 12.0, 50, "ms", "is_modifier == 0 and hold_ms < 1000"),
    Metric("key_hold_var", "Key hold variability (typing)", "typing", "keys", "hold_ms", "iqr",
           +1, 40.0, 8.0, 50, "ms", "is_modifier == 0 and hold_ms < 1000"),

    # In games (EXPERIMENTAL: shown in Trends, never notified or counted in the overall status).
    # Raw input measures the hand, not the cursor, so in-game sensitivity doesn't matter, and
    # a game you keep playing is a repeatable task. But getting better at a game changes these
    # too, so they need validating before they can be trusted on their own.
    Metric("game_flick_speed", "In games: flick speed", "game", "movements", "peak_speed", "median",
           -1, 300.0, 60.0, 20, "mm/s", "truncated == 0 and path_mm >= 20", "game"),
    Metric("game_flick_corrections", "In games: corrections per flick", "game", "movements", "n_submovements",
           "mean", +1, 1.6, 0.2, 20, "", "truncated == 0 and path_mm >= 20", "game"),
    Metric("game_aim_tremor", "In games: tremor while holding aim", "game", "holds", "tremor_rms_mm", "median",
           +1, 0.010, 0.004, 10, "mm", "", "game"),
    Metric("game_tap_interval", "In games: rapid key-press interval", "game", "keys", "flight_ms", "median",
           +1, 150.0, 25.0, 50, "ms", "flight_ms == flight_ms and flight_ms < 300", "game"),
    Metric("game_tap_variability", "In games: rapid key-press variability", "game", "keys", "flight_ms", "iqr",
           +1, 40.0, 10.0, 50, "ms", "flight_ms == flight_ms and flight_ms < 300", "game"),
    Metric("game_click_hold", "In games: click hold time", "game", "clicks", "hold_ms", "median",
           +1, 90.0, 15.0, 20, "ms", "hold_ms == hold_ms", "game"),
]
EXPERIMENTAL_GROUPS = {"game"}
METRIC_BY_NAME = {m.name: m for m in METRICS}


# --------------------------------------------------------------------------
# Daily cells
# --------------------------------------------------------------------------

def _local_tz():
    return datetime.now().astimezone().tzinfo


def local_day_and_block(t_ns):
    """(local dates, 6-hour block numbers) for wall-clock ns, each with the UTC offset in force at
    that moment (so days before a daylight-saving change aren't shifted by an hour)."""
    import pandas as pd
    t = np.asarray(t_ns, dtype=np.int64)
    hours = t // (3600 * 10**9)
    uniq, inv = np.unique(hours, return_inverse=True)
    offsets = np.array([time.localtime(int(h) * 3600).tm_gmtoff for h in uniq], dtype=np.int64)
    local = pd.to_datetime(t + offsets[inv.reshape(-1)] * 10**9, unit="ns")
    return local.date, local.hour // 6


def _drop_tests(conn, df):
    """Leave out movements/holds around moments you marked as deliberate tests."""
    import flags
    windows = flags.test_windows(conn)
    if not windows:
        return df
    t = df["t"].to_numpy()
    keep = np.ones(len(df), bool)
    for a, b in windows:
        keep &= ~((t >= a) & (t <= b))
    return df[keep].reset_index(drop=True)


def load_cells(conn, before_ns=None, archived=True):
    """One row per (metric, device, day, time block) with the block's value and count.

    before_ns: only rows before this time (used when archiving). archived: include the days
    whose rows were already folded into archived_cells (maintenance.archive_features).
    """
    import pandas as pd

    import db
    queries = {
        "movements": "SELECT device_id, start_wall_ns AS t, truncated, path_mm, mean_speed, path_speed, peak_speed,"
                     " duration_s, n_submovements, norm_jerk, tremor_rms_mm FROM movements",
        "holds": "SELECT device_id, start_wall_ns AS t, tremor_rms_mm, tremor_rhythm FROM holds",
        "clicks": f"SELECT device_id, wall_ns AS t, hold_ms FROM clicks WHERE hold_ms >= {MIN_HOLD_MS}",
        "keys": "SELECT k.device_id, s.start_wall_ns + k.t_ns AS t, k.hold_ms, k.flight_ms, k.is_modifier"
                f" FROM key_events k JOIN sessions s ON s.id = k.session_id WHERE k.hold_ms >= {MIN_HOLD_MS}"
                # Typing from no physical keyboard was made by a program (or relayed by remote desktop).
                " AND k.device_id NOT IN (SELECT id FROM devices WHERE name = '<no device handle>')",
    }
    import context
    import scaling
    try:
        timeline = context.Timeline(conn)
    except Exception:
        timeline = None
    mice = scaling.mouse_ids(conn)
    frames = {}
    for table, sql in queries.items():
        try:
            df = db.query_frame(conn, sql)
        except Exception:      # feature tables not created yet
            df = pd.DataFrame()
        if len(df) and before_ns is not None:
            df = df[df["t"] < before_ns].reset_index(drop=True)
        if len(df) and table in ("movements", "holds"):
            df = _drop_tests(conn, df)
            df = scaling.apply(conn, df, mice)     # mouse reach in screen units (Windows pointer speed)
        if len(df):
            # Everyday metrics use everyday time only; game metrics use game time only.
            df["context"] = timeline.kind_at(df["t"].to_numpy()) if timeline is not None else "normal"
            df["day"], df["block"] = local_day_and_block(df["t"].to_numpy())
        frames[table] = df

    parts = []
    if archived:
        try:
            old = db.query_frame(conn, "SELECT metric, device_id, day, block, value, n FROM archived_cells")
        except Exception:      # nothing archived yet
            old = pd.DataFrame()
        if len(old):
            old["day"] = [date.fromisoformat(d) for d in old["day"]]
            parts.append(old)
    for m in METRICS:
        df = frames[m.table]
        if not len(df):
            continue
        df = df[df["context"] == m.context]
        if m.where and len(df):
            df = df.query(m.where)
        if not len(df):
            continue
        g = df.groupby(["device_id", "day", "block"])[m.column]
        value = {"median": g.median, "mean": g.mean, "p90": lambda: g.quantile(0.9),
                 "iqr": lambda: g.quantile(0.75) - g.quantile(0.25)}[m.agg]()
        out = pd.DataFrame({"value": value, "n": g.size()}).reset_index()
        out = out[out["n"] >= m.min_n]
        out["metric"] = m.name
        parts.append(out)
    if not parts:
        return pd.DataFrame(columns=["metric", "device_id", "day", "block", "value", "n"])
    cells = pd.concat(parts, ignore_index=True)[["metric", "device_id", "day", "block", "value", "n"]]
    # A day can only be in both if raw input kept longer than features was re-extracted: the
    # freshly computed cells (added last) win.
    return cells.drop_duplicates(["metric", "device_id", "day", "block"], keep="last").reset_index(drop=True)


# --------------------------------------------------------------------------
# Baseline
# --------------------------------------------------------------------------

def _robust(values):
    center = float(np.median(values))
    scale = float(np.median(np.abs(values - center)) * 1.4826)
    return center, scale


def blended_baseline(metric, days, blocks, values, block, blend_center=True):
    """(center, scale, personal_weight) for one time block, from window arrays.

    The spread is always blended with the generic spread (a few days of data
    can understate natural variation, so this keeps early detection cautious).
    The center is blended only when blend_center is True: that's right for
    display ("compared with typical"), but change detection must not use it.
    A CUSUM adds up small persistent offsets, so a center pulled toward the
    generic value would make anyone who is simply different from "typical"
    look like they are changing.
    """
    gc, gs = metric.generic_center, metric.generic_scale
    n_days = len(np.unique(days))
    if n_days == 0:
        return gc, gs, 0.0
    pc, ps = _robust(values)
    in_block = blocks == block
    nb = len(np.unique(days[in_block]))
    if nb >= MIN_BLOCK_DAYS:
        bc, bs = _robust(values[in_block])
        wb = nb / (nb + K_BLOCK)
        pc, ps = wb * bc + (1 - wb) * pc, wb * bs + (1 - wb) * ps
    ps = max(ps, MIN_SCALE_FRAC * gs)
    w = n_days / (n_days + K_GENERIC)
    center = w * pc + (1 - w) * gc if blend_center else pc
    scale = math.sqrt(w * ps ** 2 + (1 - w) * gs ** 2)
    if not blend_center:
        # The personal center is itself an estimate (variance of a median is
        # ~pi/2 * sd^2 / n). Without this, its error early on looks like a
        # persistent offset, which is exactly what a CUSUM accumulates.
        scale *= math.sqrt(1 + 1.57 / n_days)
    return center, scale, w


# --------------------------------------------------------------------------
# Change detection
# --------------------------------------------------------------------------

def _capped(z):
    return min(max(z, -MAX_DAY_Z), MAX_DAY_Z)


def evaluate(cells, excluded_days=None):
    """Run baseline + CUSUM over every day. Returns a DataFrame, one row per (metric, device, day).

    excluded_days: dates from the diary (injury, illness, new device...) that are left out
    entirely, both from the baseline and from change detection.
    """
    import pandas as pd

    rows = []
    if excluded_days and len(cells):
        cells = cells[~cells["day"].isin(excluded_days)]
    if not len(cells):
        return pd.DataFrame()
    for (name, device_id), g in cells.groupby(["metric", "device_id"]):
        m = METRIC_BY_NAME[name]
        g = g.sort_values("day")
        d = np.array([x.toordinal() for x in g["day"]])
        blocks, values, ns = g["block"].to_numpy(), g["value"].to_numpy(float), g["n"].to_numpy(float)
        unique_days = np.unique(d)
        anchor_end = unique_days[ANCHOR_DAYS - 1] if len(unique_days) >= ANCHOR_DAYS else None
        s_short = s_anchor = 0.0

        for day in unique_days:
            today = d == day
            lo = np.searchsorted(d, day - WINDOW_DAYS, "left")
            hi = np.searchsorted(d, day - LAG_DAYS, "left")
            wd, wb, wv = d[lo:hi], blocks[lo:hi], values[lo:hi]
            personal_days = len(np.unique(wd))
            ready = personal_days >= READY_DAYS

            weights = ns[today]
            value = float(np.average(values[today], weights=weights))
            zs, centers, scales = [], [], []
            for b, v in zip(blocks[today], values[today]):
                c, s, w = blended_baseline(m, wd, wb, wv, b, blend_center=False)
                zs.append(m.direction * (v - c) / s)
                centers.append(c)
                scales.append(s)
            z_short = float(np.average(zs, weights=weights))
            s_short = max(0.0, s_short + _capped(z_short) - CUSUM_K) if ready else 0.0

            z_anchor = math.nan
            if anchor_end is not None and day > anchor_end + LAG_DAYS:
                a_hi = np.searchsorted(d, anchor_end, "right")
                za = [m.direction * (v - c) / s for b, v in zip(blocks[today], values[today])
                      for c, s, _ in [blended_baseline(m, d[:a_hi], blocks[:a_hi], values[:a_hi], b,
                                                       blend_center=False)]]
                z_anchor = float(np.average(za, weights=weights))
                s_anchor = max(0.0, s_anchor + _capped(z_anchor) - CUSUM_K_ANCHOR)

            rows.append({
                "metric": name, "device_id": device_id, "day": date.fromordinal(int(day)),
                "value": value, "n": int(weights.sum()),
                "center": float(np.average(centers, weights=weights)),
                "scale": float(np.average(scales, weights=weights)),
                "personal_weight": w, "personal_days": personal_days, "ready": ready,
                "z_short": z_short, "cusum_short": s_short,
                "z_anchor": z_anchor, "cusum_anchor": s_anchor,
                "z_generic": m.direction * (value - m.generic_center) / m.generic_scale,
            })
    out = pd.DataFrame(rows)
    out["cusum"] = out[["cusum_short", "cusum_anchor"]].max(axis=1)
    out["alarm"] = out["ready"] & (out["cusum"] >= CUSUM_H)
    return out


def evaluate_db(conn):
    """Load daily cells and evaluate them, leaving out days excluded in the diary."""
    import diary
    return evaluate(load_cells(conn), excluded_days=diary.excluded_days(conn))


def _experimental(name):
    return METRIC_BY_NAME[name].group in EXPERIMENTAL_GROUPS


def _level_for(day_rows):
    """'warning' / 'notice' / None for one device's metrics on one day."""
    alarms = day_rows[day_rows["alarm"] & ~day_rows["metric"].map(_experimental)]
    if not len(alarms):
        return None
    groups = {METRIC_BY_NAME[n].group for n in alarms["metric"]}
    if len(groups) >= 2 or (alarms["cusum"] >= 2 * CUSUM_H).any():
        return "warning"
    return "notice"


def trend_events(results):
    """Days on which a feature newly entered alarm: [(metric, device_id, day, level, details)]."""
    events = []
    if not len(results):
        return events
    for (name, device_id), g in results.groupby(["metric", "device_id"]):
        if _experimental(name):
            continue
        g = g.sort_values("day")
        last_alarm_day = None
        starts = []
        for _, r in g.iterrows():
            if r["alarm"]:
                if last_alarm_day is None or (r["day"] - last_alarm_day).days > REARM_DAYS:
                    starts.append(r)
                last_alarm_day = r["day"]
        for r in starts:
            same_day = results[(results["device_id"] == device_id) & (results["day"] == r["day"])]
            events.append((name, device_id, r["day"], _level_for(same_day) or "notice", {
                "label": METRIC_BY_NAME[name].label,
                "value": r["value"], "baseline": r["center"], "spread": r["scale"],
                "cusum": r["cusum"], "unit": METRIC_BY_NAME[name].unit,
                "versus": "first month" if r["cusum_anchor"] >= r["cusum_short"] else "recent weeks",
            }))
    return events


def population_notes(results):
    """Features persistently far outside the generic range (5 of the last 7 measured days)."""
    notes = []
    if not len(results):
        return notes
    for (name, device_id), g in results.groupby(["metric", "device_id"]):
        if METRIC_BY_NAME[name].group != "tremor":
            continue
        last = g.sort_values("day").tail(7)
        if len(last) >= 5 and (last["z_generic"] >= POPULATION_Z).sum() >= 5:
            notes.append((name, device_id))
    return notes


def status(results, today=None):
    """Overall state for the dashboard / tray."""
    today = today or date.today()
    info = {"state": "learning", "personal_days": 0, "ready_days": READY_DAYS,
            "alarms": [], "population": population_notes(results), "evaluated_at": time.time()}
    if not len(results):
        return info
    info["personal_days"] = int(results["personal_days"].max())
    if not results["ready"].any():
        return info
    recent = results[results["day"] >= date.fromordinal(today.toordinal() - RECENT_DAYS)]
    latest = recent.sort_values("day").groupby(["metric", "device_id"]).tail(1)
    alarms = latest[latest["alarm"] & ~latest["metric"].map(_experimental)]
    info["alarms"] = [{"metric": r["metric"], "label": METRIC_BY_NAME[r["metric"]].label,
                       "device_id": r["device_id"], "cusum": r["cusum"]} for _, r in alarms.iterrows()]
    levels = [_level_for(g) for _, g in latest.groupby("device_id")]
    info["state"] = "warning" if "warning" in levels else "notice" if "notice" in levels else "ok"
    return info


STATE_TEXT = {
    "learning": "Learning your normal movement patterns. Nothing will be flagged as a trend until "
                "{ready} days of data have been collected ({days} so far).",
    "ok": "No sustained changes in your movement patterns.",
    "notice": "One area of your movement has changed consistently over recent weeks. This is common "
              "(new device, injury, tiredness, a different routine) and is not a diagnosis.",
    "warning": "Several aspects of your movement have changed consistently over recent weeks. This can "
               "have many ordinary causes and is not a diagnosis. If you have also noticed changes "
               "yourself, such as shaking, stiffness or slowness, consider mentioning it to a doctor.",
}


def describe(info):
    return STATE_TEXT[info["state"]].format(ready=info["ready_days"], days=info["personal_days"])

"""Tremor simulator: add a made-up tremor to your own real finger movement and see if it's caught.

You rest a finger on the touchpad (or move it slowly) for a few seconds. MotorSense reads exactly
that stretch back from the recording, adds a simulated tremor of several sizes and two typical
frequencies, and runs each version through the same detector the app uses all day (same
segmentation, same thresholds, including the ones your answers have raised, and your personal
model). So it shows what your setup would catch, on your hand and your touchpad.

The simulated tremor is not a pure sine wave: its frequency wanders a little, its size swells
and fades, and it moves along an ellipse, like a real one. It is added before the touchpad's own
resolution is applied, so a tremor smaller than the touchpad can see is lost, as it would be.

Nothing is stored unless you ask for a test flag, which is marked "I was testing" so it's kept out
of everything MotorSense learns from.
"""

import json
import math
import time
from dataclasses import dataclass

import numpy as np

import features as F
import flags

RECORD_S = 8
STRENGTHS_MM = (0.05, 0.1, 0.2, 0.5, 1.0, 2.0)          # peak to peak, along the tremor's main axis
TREMORS = (
    ("rest", 5.0, "Parkinson's-type (5 Hz)"),
    ("action", 8.0, "Essential-type (8 Hz)"),
)
LEVEL_ORDER = {None: 0, "uncertain": 1, "likely": 2}


@dataclass
class Trace:
    device_id: int
    units: str               # "mm" (touchpad) or "mm_nominal" (mouse, assumed 800 CPI)
    quantum_mm: tuple        # smallest step the device reports, per axis
    t: np.ndarray            # seconds from the first sample
    x: np.ndarray
    y: np.ndarray
    start_wall_ns: int
    pad_size_mm: list = None


def tremor_offsets(t, freq_hz, pp_mm, seed=0):
    """(dx, dy) in mm of a realistic tremor with the given frequency and peak-to-peak size."""
    rng = np.random.default_rng(seed)
    t = np.asarray(t, float)
    p1, p2, p3 = rng.uniform(0, 2 * math.pi, 3)
    freq = freq_hz + 0.3 * np.sin(2 * math.pi * 0.13 * t + p1)        # wanders by +-0.3 Hz
    phase = 2 * math.pi * np.concatenate(([0.0], np.cumsum(freq[1:] * np.diff(t))))
    amp = pp_mm / 2 * (1 + 0.2 * np.sin(2 * math.pi * 0.37 * t + p2))  # swells and fades by 20%
    major, minor = amp * np.sin(phase), 0.4 * amp * np.cos(phase)     # an ellipse, not a line
    return (major * math.cos(p3) - minor * math.sin(p3),
            major * math.sin(p3) + minor * math.cos(p3))


def _quantize(v, q):
    return np.round(v / q) * q


def record(conn, start_wall_ns, end_wall_ns):
    """The touchpad touches and mouse movements recorded between the two times, as Traces."""
    row = conn.execute("SELECT id, start_wall_ns FROM sessions WHERE start_wall_ns <= ? ORDER BY id DESC LIMIT 1",
                       (start_wall_ns,)).fetchone()
    if not row:
        return []
    sid, s0 = row
    t0, t1 = start_wall_ns - s0, end_wall_ns - s0
    traces = []
    for device_id, info_json in conn.execute("SELECT id, info_json FROM devices").fetchall():
        info = json.loads(info_json or "{}")
        if "preparsed_hex" in info:
            axes = info.get("touchpad", {}).get("axes", {})
            cpm = (axes.get("x", {}).get("counts_per_mm"), axes.get("y", {}).get("counts_per_mm"))
            if not all(cpm):
                continue
            reports = conn.execute("SELECT t_ns, report FROM hid_reports WHERE session_id=? AND device_id=?"
                                   " AND t_ns BETWEEN ? AND ? ORDER BY rowid", (sid, device_id, t0, t1)).fetchall()
            if len(reports) < 10:
                continue
            from touchpad import TouchpadDecoder
            dec = TouchpadDecoder(bytes.fromhex(info["preparsed_hex"]))
            t_ns = np.array([r[0] for r in reports], dtype=np.int64)
            for st in F.touchpad_strokes(t_ns, [dec.decode(r[1]) for r in reports], cpm):
                traces.append(Trace(device_id, "mm", (1 / cpm[0], 1 / cpm[1]), st.t_s, st.x_mm, st.y_mm,
                                    s0 + st.t_ns, [axes["x"].get("size_mm"), axes["y"].get("size_mm")]))
        else:
            rows = conn.execute("SELECT t_ns, dx, dy, move_flags FROM mouse_events WHERE session_id=? AND device_id=?"
                                " AND t_ns BETWEEN ? AND ? ORDER BY rowid", (sid, device_id, t0, t1)).fetchall()
            if len(rows) < 5:
                continue
            a = np.array(rows, dtype=np.int64)
            q = 1 / F.NOMINAL_COUNTS_PER_MM
            for st in F.mouse_strokes(a[:, 0], a[:, 1], a[:, 2], a[:, 3]):
                traces.append(Trace(device_id, "mm_nominal", (q, q), st.t_s, st.x_mm, st.y_mm, s0 + st.t_ns))
    return [tr for tr in traces if len(tr.t) >= 10 and tr.t[-1] - tr.t[0] >= F.MIN_HOLD_S]


def _detect(trace, x, y, th, personal, kind=None):
    """The strongest flag the detector would raise on this trace: (level, kind, details, segment).
    kind: only look at "hold_tremor" or "movement_tremor" flags (None: both)."""
    moves, holds = F.analyse_stroke(trace.t, x, y)
    if kind == "hold_tremor":
        moves = []
    elif kind == "movement_tremor":
        holds = []
    best = (None, None, None, None)
    for h in holds:
        level, details = flags.judge_hold(dict(h, app=None), th, personal)
        if LEVEL_ORDER[level] > LEVEL_ORDER[best[0]]:
            best = (level, "hold_tremor", details, (h["start_s"], h["start_s"] + h["duration_s"]))
    for m in moves:
        level = flags.classify_movement(m, th)
        if LEVEL_ORDER[level] > LEVEL_ORDER[best[0]]:
            details = {k: m.get(k) for k in flags.MOVE_DETAILS}
            best = (level, "movement_tremor", details, (m["start_s"], m["start_s"] + m["duration_s"]))
    return best


def run(conn, traces, kind=None):
    """Every simulated tremor through the detector.

    Returns {"alone": level, "cells": {(tremor, pp_mm): result}, "move_checked": bool}, where a
    result is {"level", "kind", "details", "segment", "trace", "x", "y"}.
    """
    import model as M
    personal = M.load(conn)
    th = flags.thresholds(conn, hold_feedback=personal is None)

    def best_over(offsets_for):
        best = {"level": None}
        for i, tr in enumerate(traces):
            dx, dy = offsets_for(i, tr)
            x, y = _quantize(tr.x + dx, tr.quantum_mm[0]), _quantize(tr.y + dy, tr.quantum_mm[1])
            level, found, details, segment = _detect(tr, x, y, th, personal, kind)
            if best["level"] is None or LEVEL_ORDER[level] > LEVEL_ORDER[best["level"]]:
                best = {"level": level, "kind": found, "details": details, "segment": segment,
                        "trace": tr, "x": x, "y": y}
        return best

    alone = best_over(lambda i, tr: (0.0, 0.0))
    cells = {}
    for name, freq, _ in TREMORS:
        for k, pp in enumerate(STRENGTHS_MM):
            cells[(name, pp)] = best_over(lambda i, tr: tremor_offsets(tr.t, freq, pp, seed=k * 31 + i))
    return {"alone": alone, "cells": cells, "move_checked": math.isfinite(th["move_uncertain_rms"])}


def smallest_caught(result, tremor):
    for pp in STRENGTHS_MM:
        if result["cells"][(tremor, pp)]["level"]:
            return pp
    return None


def save_test_flag(conn, cell, freq_hz, pp_mm):
    """Store one simulated detection as a flag you can replay, already marked "I was testing"."""
    flags.ensure_schema(conn)
    tr = cell["trace"]
    a, b = cell["segment"]
    start = tr.start_wall_ns + int(a * 1e9)
    details = dict(cell["details"] or {})
    details["simulated"] = {"freq_hz": freq_hz, "pp_mm": pp_mm}
    clip = {"units": tr.units, "pad_size_mm": tr.pad_size_mm,
            "t": [round(float(v), 4) for v in tr.t], "x": [round(float(v), 4) for v in cell["x"]],
            "y": [round(float(v), 4) for v in cell["y"]], "mark": [round(a, 3), round(b, 3)]}
    now = time.time_ns()
    cur = conn.execute(
        "INSERT INTO flags (created_wall_ns, kind, level, device_id, start_wall_ns, end_wall_ns, score,"
        " details_json, clip_json, review, reviewed_wall_ns, note) VALUES (?,?,?,?,?,?,?,?,?, 'test', ?, ?)",
        (now, cell["kind"], cell["level"], tr.device_id, start, tr.start_wall_ns + int(b * 1e9),
         details.get("tremor_rms_mm"), json.dumps(flags._clean(details)), json.dumps(clip), now,
         f"Simulated {freq_hz:g} Hz tremor, {pp_mm:g} mm (Test detection)"))
    conn.commit()
    return cur.lastrowid

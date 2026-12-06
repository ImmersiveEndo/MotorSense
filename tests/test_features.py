"""Known-answer tests for features.py.

Synthetic movements whose true properties are known analytically are run
through the extractor and the results checked. Run:  python -m pytest tests
"""

import math
import os
import sys
import time

import numpy as np
import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import features  # noqa: E402
from schema import open_db  # noqa: E402

TOUCHPAD_HZ = 143.0
COUNTS_PER_MM = 31.3   # matches the real touchpad; used for quantisation


def min_jerk(length, duration, t):
    """Minimum-jerk reach: the textbook smooth human point-to-point movement."""
    tau = np.clip(t / duration, 0, 1)
    return length * (10 * tau ** 3 - 15 * tau ** 4 + 6 * tau ** 5)


def quantise(mm):
    return np.round(mm * COUNTS_PER_MM) / COUNTS_PER_MM


def reach_stroke(length=30.0, duration=0.5, rest=0.3, angle_deg=45.0):
    t = np.arange(0, rest * 2 + duration, 1 / TOUCHPAD_HZ)
    s = min_jerk(length, duration, t - rest)
    a = math.radians(angle_deg)
    return t, quantise(s * math.cos(a)), quantise(-s * math.sin(a))  # y down, so "up" is negative


def test_min_jerk_reach():
    t, x, y = reach_stroke()
    movements, holds = features.analyse_stroke(t, x, y)
    assert len(movements) == 1
    m = movements[0]
    assert m["peak_speed"] == pytest.approx(1.875 * 30 / 0.5, rel=0.1)   # analytic peak speed
    assert m["n_submovements"] == 1
    assert m["straightness"] > 0.98
    assert m["displacement_mm"] == pytest.approx(30, abs=1.5)
    assert m["norm_jerk"] == pytest.approx(math.sqrt(360), rel=0.3)       # analytic value ~19
    assert 0.35 < m["duration_s"] < 0.75
    assert m["direction_deg"] == pytest.approx(45, abs=3)
    assert 0.35 < m["time_to_peak_frac"] < 0.65
    assert holds == []                                                     # rests are too short


def test_corrective_submovement_counted():
    t = np.arange(0, 1.6, 1 / TOUCHPAD_HZ)
    x = min_jerk(30, 0.45, t - 0.3) + min_jerk(6, 0.3, t - 0.7)            # overshoot-style correction
    movements, _ = features.analyse_stroke(t, quantise(x), np.zeros_like(x))
    assert len(movements) == 1
    assert movements[0]["n_submovements"] == 2


def test_hold_with_5hz_tremor():
    t = np.arange(0, 4.0, 1 / TOUCHPAD_HZ)
    amp = 0.15  # mm
    x = 50 + amp * np.sin(2 * np.pi * 5.0 * t)
    y = 30 + 0.02 * t                                                       # slow drift
    movements, holds = features.analyse_stroke(t, quantise(x), quantise(y))
    assert movements == []                                                  # tremor must not look like movement
    assert len(holds) == 1
    h = holds[0]
    assert h["tremor_peak_hz"] == pytest.approx(5.0, abs=0.8)
    assert h["tremor_rms_mm"] == pytest.approx(amp / math.sqrt(2), rel=0.25)
    assert h["tremor_band_ratio"] > 0.8
    assert h["tremor_rhythm"] > 0.7                                         # one steady peak


def test_random_unsteadiness_is_not_rhythmic():
    rng = np.random.default_rng(3)
    t = np.arange(0, 4.0, 1 / TOUCHPAD_HZ)
    wobble = np.cumsum(rng.normal(0, 0.01, (2, len(t))), axis=1)          # random wandering, no rhythm
    _, holds = features.analyse_stroke(t, quantise(50 + wobble[0]), quantise(30 + wobble[1]))
    assert holds and all(h["tremor_rhythm"] < 0.5 for h in holds)


@pytest.mark.parametrize("freq", [4.0, 6.0, 9.0])
def test_strong_tremor_across_band(freq):
    t = np.arange(0, 4.0, 1 / TOUCHPAD_HZ)
    amp = 0.4
    x = 50 + amp * np.sin(2 * np.pi * freq * t)
    y = 30 + amp * np.cos(2 * np.pi * freq * t)                             # circular tremor
    movements, holds = features.analyse_stroke(t, quantise(x), quantise(y))
    assert movements == []
    assert len(holds) == 1
    assert holds[0]["tremor_peak_hz"] == pytest.approx(freq, abs=0.8)
    assert holds[0]["tremor_rms_mm"] == pytest.approx(amp, rel=0.25)


def test_tremor_during_reach():
    t, x, y = reach_stroke(length=40, duration=0.8)
    x = quantise(x + 0.2 * np.sin(2 * np.pi * 6.0 * t))
    movements, _ = features.analyse_stroke(t, x, y)
    assert len(movements) == 1
    assert movements[0]["n_submovements"] == 1                               # tremor isn't a correction
    assert movements[0]["tremor_rms_mm"] == pytest.approx(0.2 / math.sqrt(2), rel=0.35)

    # A fast voluntary movement leaks a little energy into the band; real
    # tremor must still stand well clear of that floor.
    clean = features.analyse_stroke(*reach_stroke(length=40, duration=0.8))[0][0]
    assert clean["tremor_rms_mm"] < 0.05
    assert movements[0]["tremor_rms_mm"] > 3 * clean["tremor_rms_mm"]


def test_big_tremor_does_not_make_a_slow_movement_look_fast():
    # A slow 30 mm / 1.2 s movement with a large 5 Hz wobble. Counting every back-and-forth as
    # distance makes it look fast (and it used to be skipped by the slow-movements-only tremor check);
    # path_speed follows how fast the finger actually travels.
    t, x, y = reach_stroke(length=30, duration=1.2, rest=0.4, angle_deg=0)
    x = quantise(x + 2.0 * np.sin(2 * np.pi * 5.0 * t))
    m = max(features.analyse_stroke(t, x, y)[0], key=lambda m: m["path_mm"])
    clean = features.analyse_stroke(*reach_stroke(length=30, duration=1.2, rest=0.4, angle_deg=0))[0][0]
    assert m["mean_speed"] > 1.5 * m["path_speed"]
    assert m["path_speed"] < 45 and m["path_speed"] == pytest.approx(clean["path_speed"], rel=0.5)


def test_flick_cut_off_by_landing_and_liftoff():
    # Finger lands already moving and lifts while still moving (a flick).
    t = np.arange(0, 0.5, 1 / TOUCHPAD_HZ)
    x = quantise(5 + 150 * t)
    movements, _ = features.analyse_stroke(t, x, np.full_like(x, 20.0))
    assert len(movements) == 1
    m = movements[0]
    assert m["truncated"] == 1
    assert m["norm_jerk"] is None and m["tremor_rms_mm"] is None
    assert m["peak_speed"] == pytest.approx(150, rel=0.1)


def test_hold_then_flick_off_keeps_clean_hold():
    # Rest for 2 s, then flick away and lift mid-motion: the hold must not
    # pick up filter ringing from the abrupt end of the stroke.
    t = np.arange(0, 2.4, 1 / TOUCHPAD_HZ)
    x = quantise(40 + np.where(t > 2.0, (t - 2.0) * 200, 0))
    movements, holds = features.analyse_stroke(t, x, np.full_like(x, 20.0))
    assert len(holds) == 1 and holds[0]["tremor_rms_mm"] < 0.02
    assert movements[0]["truncated"] == 1


def test_still_hold_has_no_tremor():
    t = np.arange(0, 3.0, 1 / TOUCHPAD_HZ)
    rng = np.random.default_rng(0)
    x = quantise(40 + 0.01 * rng.standard_normal(len(t)))
    movements, holds = features.analyse_stroke(t, x, np.full_like(x, 20.0))
    assert movements == []
    assert len(holds) == 1
    assert holds[0]["tremor_rms_mm"] < 0.02


def test_hardware_times_fix_bunched_receipt():
    # Reports scanned every 7 ms but received in pairs 0.1 ms apart.
    scans = [(1000 + 70 * i) % 65536 for i in range(6)]
    t_ns = np.array([0, 100_000, 14_000_000, 14_100_000, 28_000_000, 28_100_000])
    hw = features.hardware_times(t_ns, scans)
    assert np.allclose(np.diff(hw), 0.007)


def test_scan_time_wraparound():
    scans = [65500, 64]   # wrapped: 100 counts = 10 ms
    hw = features.hardware_times(np.array([0, 10_000_000]), scans)
    assert hw[1] == pytest.approx(0.010)


def test_clicks_pairing():
    t = np.array([0, 95_000_000, 500_000_000, 560_000_000])
    flags = np.array([0x1, 0x2, 0x4, 0x8])
    assert features.extract_clicks(t, flags) == [(0, "left", 95.0), (500_000_000, "right", 60.0)]


# ---------------------------------------------------------------- database

def _make_db(tmp_path, end_wall_ns):
    db = str(tmp_path / "test.db")
    conn = open_db(db)
    conn.execute("INSERT INTO sessions (id, start_wall_ns, end_wall_ns, system_json) VALUES (1, 0, ?, '{}')",
                 (end_wall_ns,))
    conn.execute("INSERT INTO devices (id, name, info_json) VALUES (1, 'HID#VID_046D&PID_C077', '{}')")
    conn.execute("INSERT INTO context_events VALUES (1, 0, 'foreground_app', 'code.exe')")
    return db, conn


def _mouse_reach_rows(start_ns, length_mm=40.0, duration=0.4):
    """1000 Hz mouse reports for a min-jerk reach, as integer counts like real hardware."""
    t = np.arange(0, duration + 0.001, 0.001)
    counts = np.round(min_jerk(length_mm * features.NOMINAL_COUNTS_PER_MM, duration, t)).astype(int)
    dx = np.diff(counts, prepend=0)
    return [(1, start_ns + int(ti * 1e9), 0, 1, 0, int(d), 0, 0, 0, 0, 0, 0)
            for ti, d in zip(t, dx) if d != 0]


def _insert_mouse(conn, rows):
    """rows shaped like the old one-row-per-event table: (sid, t, msg, device, flags, dx, dy, ...)."""
    import rawstore
    rows = sorted(rows, key=lambda r: r[1])
    rawstore.append(conn, rows[0][0], rows[0][3], "mouse", [r[1] for r in rows],
                    [(r[2], *r[4:]) for r in rows])
    conn.commit()


def test_mouse_extraction_end_to_end(tmp_path):
    db, conn = _make_db(tmp_path, end_wall_ns=10 * 10**9)
    rows = _mouse_reach_rows(1 * 10**9)
    rows += [(1, 3 * 10**9, 0, 1, 0, 0, 0, 0x1, 0, 0, 0, 0), (1, 3 * 10**9 + 95_000_000, 0, 1, 0, 0, 0, 0x2, 0, 0, 0, 0)]
    _insert_mouse(conn, rows)
    conn.close()

    counts = features.extract(db, now_wall_ns=10**12)       # session long finished
    assert counts == {"movements": 1, "holds": 0, "clicks": 1}

    conn = open_db(db)
    m = conn.execute("SELECT source, units, peak_speed, n_submovements, app FROM movements").fetchone()
    assert m[0:2] == ("mouse", "mm_nominal")
    assert m[2] == pytest.approx(1.875 * 40 / 0.4, rel=0.1)
    assert m[3] == 1 and m[4] == "code.exe"
    assert conn.execute("SELECT button, hold_ms FROM clicks").fetchone() == ("left", 95.0)

    # Running again must not duplicate anything.
    assert features.extract(db, now_wall_ns=10**12) == {"movements": 0, "holds": 0, "clicks": 0}


def test_incremental_extraction_waits_for_unfinished_stroke(tmp_path):
    now = 5 * 10**9
    db, conn = _make_db(tmp_path, end_wall_ns=now)          # session still recording
    first = _mouse_reach_rows(1 * 10**9)
    second = _mouse_reach_rows(3 * 10**9)[:150]             # still moving when we look
    _insert_mouse(conn, first + second)
    conn.close()

    assert features.extract(db, now_wall_ns=now)["movements"] == 1   # only the finished one

    conn = open_db(db)
    _insert_mouse(conn, _mouse_reach_rows(3 * 10**9)[150:])          # the stroke completes
    conn.execute("UPDATE sessions SET end_wall_ns=?", (now,))
    conn.commit()
    conn.close()

    assert features.extract(db, now_wall_ns=now + 10**12)["movements"] == 1
    conn = open_db(db)
    assert conn.execute("SELECT COUNT(*) FROM movements").fetchone()[0] == 2

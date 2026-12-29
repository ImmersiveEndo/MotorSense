import json
import os
import sys
from datetime import date, timedelta

import numpy as np

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import baseline as B  # noqa: E402
import features as F  # noqa: E402
import flags  # noqa: E402
from schema import open_db  # noqa: E402

S = 10**9
DAY0 = 1_800_000_000 * S   # a fixed wall-clock origin


def make_db(tmp_path):
    conn = open_db(str(tmp_path / "f.db"))
    F._ensure_schema(conn, rebuild=False)
    flags.ensure_schema(conn)
    conn.execute("INSERT INTO sessions (id, start_wall_ns, end_wall_ns, system_json) VALUES (1, ?, ?, '{}')",
                 (DAY0, DAY0 + 3600 * S))
    conn.execute("INSERT INTO devices (id, name, info_json) VALUES (1, 'mouse', '{}')")
    return conn


def add_hold(conn, t_s, rms, rhythm, peak=5.0, duration=2.0):
    conn.execute("INSERT INTO holds (session_id, device_id, start_wall_ns, duration_s, drift_mm_s, jitter_rms_mm,"
                 " tremor_rms_mm, tremor_peak_hz, tremor_band_ratio, tremor_rhythm, app)"
                 " VALUES (1,1,?,?,0,?,?,?,?,?,'x.exe')",
                 (DAY0 + int(t_s * S), duration, rms, rms, peak, rhythm, rhythm))


def levels(conn):
    return [r[0] for r in conn.execute("SELECT level FROM flags ORDER BY start_wall_ns")]


def test_hold_classification(tmp_path):
    conn = make_db(tmp_path)
    add_hold(conn, 10, 0.08, 0.7)            # strong rhythmic -> likely
    add_hold(conn, 100, 0.03, 0.55)           # weaker -> uncertain
    add_hold(conn, 200, 0.01, 0.1)           # normal resting finger -> nothing
    add_hold(conn, 300, 0.08, 0.7, peak=1.5) # too slow to be tremor -> nothing
    conn.commit()
    flags.scan_moments(conn, now_ns=DAY0)
    assert levels(conn) == ["likely", "uncertain"]
    assert flags.scan_moments(conn, now_ns=DAY0) == []        # nothing re-flagged


def test_nearby_moments_merge_and_upgrade(tmp_path):
    conn = make_db(tmp_path)
    add_hold(conn, 10, 0.03, 0.55)
    add_hold(conn, 20, 0.03, 0.55)            # same episode
    add_hold(conn, 25, 0.09, 0.8)            # same episode, stronger: upgrades the flag
    conn.commit()
    flags.scan_moments(conn, now_ns=DAY0)
    assert levels(conn) == ["likely"]


def test_daily_cap_applies_to_uncertain_only(tmp_path):
    conn = make_db(tmp_path)
    for i in range(flags.MAX_MOMENT_FLAGS_PER_DAY + 5):
        add_hold(conn, 60 * i, 0.03, 0.55)
    add_hold(conn, 60 * 100, 0.09, 0.8)
    conn.commit()
    flags.scan_moments(conn, now_ns=DAY0)
    lv = levels(conn)
    assert lv.count("uncertain") == flags.MAX_MOMENT_FLAGS_PER_DAY and lv.count("likely") == 1


def test_dismissed_flags_do_not_use_up_the_daily_cap(tmp_path):
    conn = make_db(tmp_path)
    for i in range(flags.MAX_MOMENT_FLAGS_PER_DAY):
        add_hold(conn, 60 * i, 0.03, 0.55)
    conn.commit()
    flags.scan_moments(conn, now_ns=DAY0)
    for (fid,) in conn.execute("SELECT id FROM flags").fetchall():
        flags.set_review(conn, fid, "not_tremor")
    add_hold(conn, 60 * 50, 0.08, 0.55)       # later the same day: still gets flagged
    conn.commit()
    flags.scan_moments(conn, now_ns=DAY0)
    assert len(levels(conn)) == flags.MAX_MOMENT_FLAGS_PER_DAY + 1


def test_test_moments_are_kept_out_of_learning(tmp_path):
    import model as M
    conn = make_db(tmp_path)
    rng = np.random.default_rng(5)
    for i in range(400):
        add_movement(conn, 60 * i, float(rng.lognormal(np.log(0.33), 0.3)))
    for j in range(20):                                    # a burst of deliberate wobbling
        add_movement(conn, 60 * 500 + 5 * j, 4.0)
    conn.commit()
    with_tests = flags.thresholds(conn, now_ns=DAY0 + 10**12)["move_uncertain_rms"]
    flags.scan_moments(conn, now_ns=DAY0 + 10**12, flag_movement=True)
    test_ids = [r[0] for r in conn.execute("SELECT id FROM flags")]
    assert test_ids
    for fid in test_ids:
        flags.set_review(conn, fid, "disregarded")
    without = flags.thresholds(conn, now_ns=DAY0 + 10**12)["move_uncertain_rms"]
    assert without < with_tests                            # tests no longer inflate your normal range
    assert M.training_data(conn)[0].shape[0] == 0          # and never become model labels
    cells_mv = B.load_cells(conn)
    assert not (cells_mv["metric"] == "move_tremor").any() or \
        cells_mv[cells_mv["metric"] == "move_tremor"]["value"].max() < 4.0


def test_dismissals_raise_the_bar(tmp_path):
    conn = make_db(tmp_path)
    for i in range(3):
        add_hold(conn, 60 * i, 0.035, 0.55)
    conn.commit()
    flags.scan_moments(conn, now_ns=DAY0)
    for (fid,) in conn.execute("SELECT id FROM flags").fetchall():
        flags.set_review(conn, fid, "not_tremor")
    assert flags.thresholds(conn, now_ns=DAY0)["hold_uncertain_rms"] > 0.035

    add_hold(conn, 1000, 0.036, 0.55)         # same kind of moment: no longer flagged
    add_hold(conn, 2000, 0.09, 0.8)          # a strong one still is
    conn.commit()
    flags.scan_moments(conn, now_ns=DAY0)
    assert levels(conn)[-1] == "likely" and len(levels(conn)) == 4


def test_clip_from_raw_mouse_data(tmp_path):
    conn = make_db(tmp_path)
    t = np.arange(0, 6, 0.001)
    x = np.round(np.cumsum(np.where(t > 2, 3 * np.sin(2 * np.pi * 5 * t), 0))).astype(int)
    dx = np.diff(x, prepend=0)
    import rawstore
    keep = [(int(ti * S), int(d)) for ti, d in zip(t, dx) if d]
    rawstore.append(conn, 1, 1, "mouse", [k[0] for k in keep], [(0, 0, d, 0, 0, 0, 0, 0, 0) for _, d in keep])
    conn.commit()
    times, _ = rawstore.read(conn, 1, 1, "mouse")
    clip = flags.build_clip(conn, 1, 1, DAY0 + 3 * S, DAY0 + 4 * S)
    assert clip["units"] == "mm_nominal"
    assert clip["t"][0] == 0 and clip["t"][-1] <= 1.0 + 2 * flags.CLIP_PAD_S
    m0, m1 = clip["mark"]
    assert abs((m1 - m0) - 1.0) < 1e-6
    # The mark points at 3 s session time, which is 1.5 s into a clip starting at 1.5 s.
    first_t = int(times[times >= int(1.5 * S)][0])
    assert abs(m0 - (3.0 - first_t / S)) < 0.01


def test_trend_flags_are_idempotent(tmp_path):
    conn = make_db(tmp_path)
    sys.path.insert(0, os.path.dirname(__file__))
    from test_baseline import simulate
    change = lambda name, i: 2.0 if name == "click_hold" and i >= 60 else 0.0
    results = B.evaluate(simulate(days=130, seed=11, change=change))
    first = flags.record_trends(conn, results)
    assert len(first) == 1
    assert flags.record_trends(conn, results) == []
    note = flags.take_notifications(conn)
    assert len(note) == 1 and note[0][1] == "trend"
    assert flags.take_notifications(conn) == []
    details = json.loads(conn.execute("SELECT details_json FROM flags").fetchone()[0])
    assert details["label"] == "Click hold time"


def add_movement(conn, t_s, rms, speed=30.0):
    conn.execute("INSERT INTO movements (session_id, device_id, source, units, start_wall_ns, duration_s, path_mm,"
                 " truncated, mean_speed, tremor_rms_mm, app) VALUES (1,1,'touchpad','mm',?,0.8,20,0,?,?,'x.exe')",
                 (DAY0 + int(t_s * S), speed, rms))


def test_movement_tremor_needs_personal_history_then_flags_only_your_extremes(tmp_path):
    conn = make_db(tmp_path)
    rng = np.random.default_rng(3)
    for i in range(100):                                   # normal real movement: ~0.33 mm in the band
        add_movement(conn, 60 * i, float(rng.lognormal(np.log(0.33), 0.3)))
    conn.commit()
    flags.scan_moments(conn, now_ns=DAY0 + 10**12, flag_movement=True)
    assert levels(conn) == []                              # not enough history yet: no flags at all

    for i in range(100, 500):
        add_movement(conn, 60 * i, float(rng.lognormal(np.log(0.33), 0.3)))
    add_movement(conn, 60 * 600, 3.0)                      # far outside your own range
    conn.commit()
    th = flags.thresholds(conn, now_ns=DAY0 + 10**12)["move_uncertain_rms"]
    assert 0.5 < th < 1.5                                  # ~ your 99.5th percentile, well above 0.12
    flags.scan_moments(conn, now_ns=DAY0 + 10**12, flag_movement=True)
    kinds = conn.execute("SELECT kind, details_json FROM flags").fetchall()
    assert len(kinds) <= 4 and any(json.loads(d)["tremor_rms_mm"] == 3.0 for _, d in kinds)


def test_movement_flags_are_off_by_default_and_not_added_later(tmp_path):
    conn = make_db(tmp_path)
    rng = np.random.default_rng(3)
    for i in range(500):
        add_movement(conn, 60 * i, float(rng.lognormal(np.log(0.33), 0.3)))
    add_movement(conn, 60 * 600, 3.0)
    add_hold(conn, 60 * 700, 0.09, 0.8)
    conn.commit()
    flags.scan_moments(conn, now_ns=DAY0 + 10**12)
    assert [k for k, in conn.execute("SELECT kind FROM flags")] == ["hold_tremor"]     # rests still flagged
    flags.scan_moments(conn, now_ns=DAY0 + 10**12, flag_movement=True)
    assert [k for k, in conn.execute("SELECT kind FROM flags")] == ["hold_tremor"]     # no flood of old ones


def test_notifications_include_uncertain_unless_turned_off(tmp_path):
    conn = make_db(tmp_path)
    add_hold(conn, 10, 0.09, 0.8)                  # likely
    add_hold(conn, 100, 0.03, 0.55)                 # uncertain
    conn.commit()
    flags.scan_moments(conn, now_ns=DAY0)
    assert sorted(n[2] for n in flags.take_notifications(conn)) == ["likely", "uncertain"]

    add_hold(conn, 200, 0.09, 0.8)
    add_hold(conn, 300, 0.03, 0.55)
    conn.commit()
    flags.scan_moments(conn, now_ns=DAY0)
    assert [n[2] for n in flags.take_notifications(conn, include_uncertain=False)] == ["likely"]
    assert flags.take_notifications(conn) == []    # the skipped one isn't re-sent later

"""Mouse sensitivity changes (scaling.py) and the daily flag limit setting."""
import os
import sys

import numpy as np

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import baseline as B  # noqa: E402
import flags  # noqa: E402
import scaling  # noqa: E402
from test_flags import DAY0, S, add_hold, levels, make_db  # noqa: E402


def add_mouse_movement(conn, t_s, rms, path=20.0, speed=30.0, device=1):
    conn.execute("INSERT INTO movements (session_id, device_id, source, units, start_wall_ns, duration_s, path_mm,"
                 " truncated, mean_speed, path_speed, peak_speed, n_submovements, norm_jerk, tremor_rms_mm, app)"
                 " VALUES (1,?,'mouse','mm_nominal',?,0.8,?,0,?,?,?,1,30,?,'x.exe')",
                 (device, DAY0 + int(t_s * S), path, speed, speed, speed * 2, rms))


def test_windows_pointer_speed_is_corrected_for_mouse_reach(tmp_path):
    conn = make_db(tmp_path)
    assert scaling.record_pointer(conn, (10, True), now_ns=DAY0) is False          # first reading: not a change
    assert scaling.record_pointer(conn, (10, True), now_ns=DAY0 + S) is False      # unchanged
    for i in range(40):
        add_mouse_movement(conn, 60 * i, 0.2, path=20.0)                          # at speed 10 (gain 1)
    # Pointer speed doubled (14 = 2x): the same on-screen reach now takes half the counts.
    assert scaling.record_pointer(conn, (14, True), now_ns=DAY0 + 3600 * S) is True
    for i in range(40):
        add_mouse_movement(conn, 3600 + 900 + 60 * i, 0.2, path=10.0)
    conn.commit()
    import db
    df = db.query_frame(conn, "SELECT device_id, start_wall_ns AS t, path_mm, tremor_rms_mm FROM movements")
    df = scaling.apply(conn, df, scaling.mouse_ids(conn))
    assert np.allclose(df["path_mm"], 20.0)                  # same screen reach before and after
    assert np.allclose(df["tremor_rms_mm"], 0.2)             # physical measures are left alone
    # The minutes right after the change are left out of learning.
    windows = flags.test_windows(conn)
    assert any(a == DAY0 + 3600 * S for a, _ in windows)


def test_touchpads_are_never_rescaled(tmp_path):
    conn = make_db(tmp_path)
    scaling.record_pointer(conn, (10, False), now_ns=DAY0)
    scaling.record_pointer(conn, (20, False), now_ns=DAY0 + S)
    conn.execute("INSERT INTO movements (session_id, device_id, source, units, start_wall_ns, duration_s, path_mm,"
                 " truncated, mean_speed) VALUES (1,1,'touchpad','mm',?,0.5,15,0,30)", (DAY0 + 10 * S,))
    conn.commit()
    import db
    df = scaling.apply(conn, db.query_frame(conn, "SELECT device_id, start_wall_ns AS t, path_mm FROM movements"),
                       scaling.mouse_ids(conn))
    assert df["path_mm"].iloc[0] == 15


def test_dpi_change_pauses_movement_flags_until_fresh_history(tmp_path):
    conn = make_db(tmp_path)
    rng = np.random.default_rng(1)
    for i in range(flags.MOVE_MIN_HISTORY + 50):
        add_mouse_movement(conn, 30 * i, float(rng.lognormal(np.log(0.3), 0.3)))
    conn.commit()
    now = DAY0 + 10**13
    assert np.isfinite(flags.thresholds(conn, now_ns=now)["move_by_device"][1])
    scaling.record_dpi_change(conn, 1, 1600, t_ns=DAY0 + 30 * (flags.MOVE_MIN_HISTORY + 60) * S)
    assert scaling.last_dpi(conn, 1)[0] == 1600
    # Right after the change there's no history at the new setting: nothing is flagged.
    assert flags.thresholds(conn, now_ns=now)["move_by_device"][1] == np.inf


def test_daily_flag_limit_is_a_setting(tmp_path):
    conn = make_db(tmp_path)
    for i in range(20):
        add_hold(conn, 60 * i, 0.03, 0.55)                  # uncertain
    add_hold(conn, 60 * 100, 0.09, 0.8)                      # likely
    conn.commit()
    flags.scan_moments(conn, now_ns=DAY0, max_per_day=3)
    lv = levels(conn)
    assert lv.count("uncertain") == 3 and lv.count("likely") == 1


def test_flag_limit_zero_means_likely_only(tmp_path):
    conn = make_db(tmp_path)
    add_hold(conn, 10, 0.03, 0.55)
    add_hold(conn, 100, 0.09, 0.8)
    conn.commit()
    flags.scan_moments(conn, now_ns=DAY0, max_per_day=0)
    assert levels(conn) == ["likely"]


def test_trends_read_corrected_mouse_values(tmp_path):
    conn = make_db(tmp_path)
    scaling.record_pointer(conn, (10, False), now_ns=DAY0 - S)
    scaling.record_pointer(conn, (14, False), now_ns=DAY0 + 12 * 3600 * S)
    for i in range(30):
        add_mouse_movement(conn, 60 * i, 0.2, path=30.0)                      # morning, gain 1
        add_mouse_movement(conn, 13 * 3600 + 60 * i, 0.2, path=15.0)          # afternoon, gain 2
    conn.commit()
    cells = B.load_cells(conn)
    amp = cells[cells["metric"] == "amplitude"]["value"]
    assert len(amp) == 2 and np.allclose(amp, 30.0)

import json
import os
import sys

import numpy as np

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import flags  # noqa: E402
import simulate as SIM  # noqa: E402
from test_flags import DAY0, S, make_db  # noqa: E402


def still_finger(seconds=8.0, rate=125.0, seed=1):
    """A finger resting on a touchpad: a little slow drift and sensor noise, no tremor."""
    rng = np.random.default_rng(seed)
    t = np.arange(0, seconds, 1 / rate)
    x = 40 + 0.02 * np.cumsum(rng.normal(0, 0.05, len(t))) + rng.normal(0, 0.005, len(t))
    y = 30 + 0.02 * np.cumsum(rng.normal(0, 0.05, len(t))) + rng.normal(0, 0.005, len(t))
    return SIM.Trace(1, "mm", (0.025, 0.025), t, x, y, DAY0 + 10 * S, [100, 60])


def test_tremor_offsets_have_the_asked_size_and_frequency():
    t = np.arange(0, 8, 0.01)
    dx, dy = SIM.tremor_offsets(t, 5.0, 1.0, seed=3)
    along = max(np.ptp(dx), np.ptp(dy))
    assert 0.6 < along <= 1.25                     # ~1 mm peak to peak along the main axis
    f = np.fft.rfftfreq(len(t), 0.01)
    peak = f[np.argmax(np.abs(np.fft.rfft(dx - dx.mean())) + np.abs(np.fft.rfft(dy - dy.mean())))]
    assert 4.5 <= peak <= 5.5


def test_a_still_finger_is_not_flagged_but_a_clear_tremor_is(tmp_path):
    conn = make_db(tmp_path)
    result = SIM.run(conn, [still_finger()], kind="hold_tremor")
    assert result["alone"]["level"] is None
    for name, _, _ in SIM.TREMORS:
        assert result["cells"][(name, 1.0)]["level"] == "likely"
        assert result["cells"][(name, 1.0)]["kind"] == "hold_tremor"
        assert SIM.smallest_caught(result, name) is not None
    # Bigger tremors are never caught less than smaller ones.
    for name, _, _ in SIM.TREMORS:
        ranks = [SIM.LEVEL_ORDER[result["cells"][(name, pp)]["level"]] for pp in SIM.STRENGTHS_MM]
        assert ranks == sorted(ranks)


def test_a_tremor_smaller_than_the_touchpad_can_see_is_lost(tmp_path):
    conn = make_db(tmp_path)
    tr = still_finger()
    tr.quantum_mm = (1.0, 1.0)                     # a very coarse device: 1 mm steps
    tr.x, tr.y = np.full(len(tr.t), 40.0), np.full(len(tr.t), 30.0)
    result = SIM.run(conn, [tr], kind="hold_tremor")
    assert result["cells"][("rest", 0.1)]["level"] is None


def test_test_flags_are_marked_as_testing_and_notified(tmp_path):
    conn = make_db(tmp_path)
    result = SIM.run(conn, [still_finger()], kind="hold_tremor")
    fid = SIM.save_test_flag(conn, result["cells"][("rest", 1.0)], 5.0, 1.0)
    row = conn.execute("SELECT kind, level, review, clip_json, details_json FROM flags WHERE id=?", (fid,)).fetchone()
    assert row[:3] == ("hold_tremor", "likely", "test")
    clip, details = json.loads(row[3]), json.loads(row[4])
    assert clip["units"] == "mm" and len(clip["t"]) == len(clip["x"]) and clip["mark"][1] > clip["mark"][0]
    assert details["simulated"] == {"freq_hz": 5.0, "pp_mm": 1.0}
    assert [n[0] for n in flags.take_notifications(conn)] == [fid]
    assert flags.test_windows(conn)                # and kept out of what MotorSense learns from


def test_record_reads_mouse_movement_back(tmp_path):
    conn = make_db(tmp_path)
    t = np.arange(0, 3, 0.008)
    conn.executemany("INSERT INTO mouse_events VALUES (1,?,0,1,0,?,?,0,0,0,0,0)",
                     [(int((5 + ti) * S), 2, 1) for ti in t])
    conn.commit()
    traces = SIM.record(conn, DAY0 + 4 * S, DAY0 + 9 * S)
    assert len(traces) == 1 and traces[0].units == "mm_nominal"
    assert abs(traces[0].x[-1] - 2 * len(t) / 31.5) < 0.1
    assert SIM.record(conn, DAY0 + 20 * S, DAY0 + 25 * S) == []

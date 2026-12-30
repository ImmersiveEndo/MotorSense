"""Movement check-in (checkin.py)."""
import csv
import json
import math
import os
import sys

import numpy as np
import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import checkin as CK  # noqa: E402
import flags  # noqa: E402
import simulate as SIM  # noqa: E402
from test_flags import DAY0, S, make_db  # noqa: E402


def straight_trials(seq, mt=0.8, miss=0.0, wobble=False):
    """Trials as if the pointer moved in a smooth bell-shaped stroke from target to target."""
    trials, prev = [], None
    for i, (x, y, r) in enumerate(seq):
        start = prev or (x, y)
        t = np.linspace(0, mt, 40)
        s = (1 - np.cos(np.pi * t / mt)) / 2                     # one smooth speed peak
        if wobble:                                               # a second, corrective sub-movement
            s = np.where(t < mt * 0.6, 0.75 * (1 - np.cos(np.pi * t / (mt * 0.6))) / 2,
                         0.75 + 0.25 * (1 - np.cos(np.pi * (t - mt * 0.6) / (mt * 0.4))) / 2)
        px, py = start[0] + s * (x - start[0]), start[1] + s * (y - start[1])
        click = (x + miss * r, y)
        trials.append({"start": start, "target": (x, y, r), "click": click, "mt": mt,
                       "path": list(zip(t + 10 * i, px, py))})
        prev = click
    return trials


def test_targets_are_fixed_and_fit_the_canvas():
    a, b = CK.targets(900, 600), CK.targets(900, 600)
    assert a == b and len(a) == CK.TARGETS
    for x, y, r in a:
        assert r <= x <= 900 - r and r <= y <= 600 - r
    small = CK.targets(450, 300, scale=0.5)
    assert np.allclose(np.array(small), np.array(a) * 0.5)      # same task, just smaller


def test_click_measures_of_clean_movements():
    seq = CK.targets(900, 600)
    m = CK.click_measures(straight_trials(seq, mt=0.8))
    assert m["targets"] == CK.TARGETS - 1                        # the warm-up isn't counted
    assert m["movement_time_s"] == pytest.approx(0.8)
    assert m["accuracy"] == 1.0
    assert m["path_efficiency"] == pytest.approx(1.0, abs=0.01)
    assert m["corrections"] == pytest.approx(1.0)
    ids = [math.log2(math.hypot(x - px, y - py) / (2 * r) + 1)
           for (px, py, _), (x, y, r) in zip(seq, seq[1:])]
    assert m["throughput_bps"] == pytest.approx(np.mean(ids) / 0.8, rel=0.01)


def test_slower_misses_and_corrections_are_measured():
    seq = CK.targets(900, 600)
    m = CK.click_measures(straight_trials(seq, mt=1.6, miss=1.5, wobble=True))
    clean = CK.click_measures(straight_trials(seq, mt=0.8))
    assert m["throughput_bps"] < clean["throughput_bps"] * 0.6
    assert m["accuracy"] == 0.0
    assert m["corrections"] >= 1.9


def test_rest_hold_measured_like_everyday_rests():
    t = np.arange(0, 20, 1 / 143)
    x = 50 + 0.1 * np.sin(2 * np.pi * 5 * t)
    trace = SIM.Trace(1, "mm", (0.03, 0.03), t, x, np.full_like(t, 30.0), DAY0)
    out = CK.rest_measures([trace])
    assert out["rest_peak_hz"] == pytest.approx(5, abs=0.8)
    assert out["rest_rhythm"] > 0.7
    mouse = SIM.Trace(2, "mm_nominal", (0.03, 0.03), t, x, np.full_like(t, 30.0), DAY0)
    assert CK.rest_measures([mouse]) == {}                       # touchpad only


def test_save_compare_and_export(tmp_path):
    conn = make_db(tmp_path)
    for i, mt in enumerate((0.80, 0.82, 0.78)):
        CK.save(conn, DAY0 + i * 86400 * S, DAY0 + i * 86400 * S + 90 * S, "", "touchpad",
                {"movement_time_s": mt, "throughput_bps": 4.0, "accuracy": 0.97})
    CK.save(conn, DAY0, DAY0 + S, "", "mouse", {"movement_time_s": 0.5})
    cid = CK.save(conn, DAY0 + 4 * 86400 * S, DAY0 + 4 * 86400 * S + 90 * S, " left hand ", "touchpad",
                  {"movement_time_s": 0.96, "throughput_bps": 4.0})
    usual = CK.usual(conn, cid, "touchpad")
    assert usual["n"] == 3 and usual["movement_time_s"] == pytest.approx(0.80)   # the mouse one isn't mixed in
    assert CK.compare(0.96, usual["movement_time_s"], "movement_time_s") == "20% slower than usual"
    assert CK.compare(4.1, 4.0, "throughput_bps") == "about the same as usual"
    path = tmp_path / "out.csv"
    assert CK.export_csv(conn, path) == 5
    rows = list(csv.DictReader(open(path, encoding="utf-8")))
    assert "left hand" in [r["label"] for r in rows]
    assert not any("name" in k or "id" == k for k in rows[0])     # anonymous


def test_checkins_are_left_out_of_everyday_learning(tmp_path):
    conn = make_db(tmp_path)
    CK.save(conn, DAY0 + 1000 * S, DAY0 + 1090 * S, None, "touchpad", {})
    windows = flags.test_windows(conn)
    assert flags.in_test_window(DAY0 + 1050 * S, windows)
    assert not flags.in_test_window(DAY0 + 5000 * S, windows)


def test_other_hand_never_changes_your_usual(tmp_path):
    conn = make_db(tmp_path)
    CK.save(conn, DAY0, DAY0 + S, "", "mouse", {"movement_time_s": 0.8})
    for _ in range(5):
        cid = CK.save(conn, DAY0, DAY0 + S, "", "mouse", {"movement_time_s": 1.6}, "other")
    assert CK.usual(conn, cid + 1, "mouse")["movement_time_s"] == pytest.approx(0.8)
    assert CK.usual(conn, cid + 1, "mouse", "other")["movement_time_s"] == pytest.approx(1.6)
    path = tmp_path / "out.csv"
    CK.export_csv(conn, path)
    assert [r["hand"] for r in csv.DictReader(open(path, encoding="utf-8"))] == ["usual"] + ["other"] * 5


def test_check_ins_from_0_5_4_are_kept(tmp_path):
    conn = make_db(tmp_path)
    conn.execute("DROP TABLE checkins")
    conn.execute("CREATE TABLE checkins (id INTEGER PRIMARY KEY, started_ns INTEGER NOT NULL, ended_ns INTEGER"
                 " NOT NULL, label TEXT, device TEXT, targets INTEGER, movement_time_s REAL, throughput_bps REAL,"
                 " accuracy REAL, path_efficiency REAL, corrections REAL, rest_tremor_mm REAL, rest_rhythm REAL,"
                 " rest_peak_hz REAL, rest_jitter_mm REAL, details_json TEXT)")
    conn.execute("INSERT INTO checkins (id, started_ns, ended_ns, device, movement_time_s, details_json)"
                 " VALUES (1, 1, 2, 'mouse', 0.5, '{}')")
    CK.ensure_schema(conn)
    CK.ensure_schema(conn)
    assert CK.usual(conn, 2, "mouse")["movement_time_s"] == 0.5
    assert CK.export_csv(conn, tmp_path / "out.csv") == 1


def test_effective_throughput_doesnt_reward_rushing(tmp_path):
    seq = CK.targets(900, 600)

    def run(mt, spread):
        rng = np.random.default_rng(1)
        trials = straight_trials(seq, mt=mt)
        for i, tr in enumerate(trials):
            x, y, r = tr["target"]
            tr["click"] = (x + rng.normal(0, spread * 2 * r), y + rng.normal(0, spread * 2 * r))
            if i:
                tr["start"] = trials[i - 1]["click"]
        return CK.click_measures(trials)
    careful, rushed = run(0.8, 0.2), run(0.6, 0.7)
    assert careful["accuracy"] > 0.85 and rushed["accuracy"] < 0.5
    assert rushed["throughput_bps"] > careful["throughput_bps"]                 # the plain one is fooled
    assert rushed["throughput_effective"] < careful["throughput_effective"]     # this one isn't
    # A click spread of 4.133 SD = one target width gives back the plain formula.
    rows = [(0.5, 4.0, e) for e in np.array([-1, 0, 1]) / 4.133]
    assert CK.effective_throughput(rows) == pytest.approx(math.log2(5) / 0.5)
    conn = make_db(tmp_path)
    CK.save(conn, DAY0, DAY0 + S, "", "mouse", careful)
    size = conn.execute("SELECT LENGTH(details_json) FROM checkins").fetchone()[0]
    assert size < 1500                                                          # storage stays tiny
    CK.export_csv(conn, tmp_path / "out.csv")
    row = next(csv.DictReader(open(tmp_path / "out.csv", encoding="utf-8")))
    assert float(row["throughput_effective_bps"]) == pytest.approx(careful["throughput_effective"])


def test_an_accidental_double_click_changes_nothing():
    trials = straight_trials(CK.targets(1000, 680), mt=0.5)
    clean = CK.click_measures(trials)
    x, y = trials[9]["click"]
    bounce = {"start": (x, y), "target": trials[10]["target"], "click": (x, y), "mt": 0.0155, "path": []}
    assert CK.click_measures(trials[:10] + [bounce] + trials[10:]) == clean


def test_saved_double_clicks_are_worked_out_again(tmp_path):
    conn = make_db(tmp_path)
    good = CK.click_measures(straight_trials(CK.targets(1000, 680), mt=0.5))
    bad = dict(good, targets=31, throughput_bps=11.6, throughput_effective=3.7, accuracy=0.9,
               trials=[*good["trials"], (0.0155, 7.5, -7.2, 0.0, 1)])
    CK.save(conn, 1, 2, None, "mouse", bad)
    CK.save(conn, 3, 4, None, "mouse", {"movement_time_s": 0.8})               # no per-click rows
    CK.ensure_schema(conn)
    tp, n, acc, details = conn.execute("SELECT throughput_bps, targets, accuracy, details_json FROM checkins"
                                       " WHERE id=1").fetchone()
    details = json.loads(details)
    assert abs(tp - good["throughput_bps"]) < 1e-9 and n == 30 and acc == good["accuracy"]
    assert abs(details["throughput_effective"] - good["throughput_effective"]) < 1e-9 and len(details["trials"]) == 30
    assert conn.execute("SELECT movement_time_s FROM checkins WHERE id=2").fetchone()[0] == 0.8

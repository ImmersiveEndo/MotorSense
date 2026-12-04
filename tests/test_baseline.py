"""Simulation tests for baseline.py.

Months of daily feature values are simulated for a user who differs from the
generic baseline, has day-to-day noise, moves differently in the evening and
doesn't use the computer every day. Then changes are injected and we check
they're caught, and that nothing is raised when nothing changed.
"""

import os
import sys
from datetime import date, timedelta

import numpy as np
import pandas as pd
import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import baseline as B  # noqa: E402

START = date(2026, 1, 1)


def simulate(days=150, seed=0, change=None, evening_shift=0.8, evening_only_frac=0.15):
    """Return cells like baseline.load_cells() would.

    change(metric_name, day_index) -> shift in *personal SDs* in the concerning direction.
    """
    rng = np.random.default_rng(seed)
    personal = {m.name: (m.generic_center + rng.normal(0, 1.5) * m.generic_scale,
                         m.generic_scale * rng.uniform(0.6, 1.2)) for m in B.METRICS}
    rows = []
    for i in range(days):
        if rng.random() < 0.1:                       # didn't use the computer today
            continue
        if rng.random() < evening_only_frac:
            blocks = [3]
        else:
            blocks = sorted(rng.choice([1, 2, 3], size=rng.integers(1, 4), replace=False))
        day = START + timedelta(days=i)
        for m in B.METRICS:
            center, sd = personal[m.name]
            day_effect = rng.normal(0, 0.7)          # shared by all blocks that day
            shift = change(m.name, i) if change else 0.0
            for b in blocks:
                tod = evening_shift if b == 3 else 0.0
                z = day_effect + rng.normal(0, 0.5) + tod + shift
                rows.append((m.name, 1, day, int(b), center + m.direction * z * sd, 50))
    return pd.DataFrame(rows, columns=["metric", "device_id", "day", "block", "value", "n"])


def first_alarm(results, metric):
    hits = results[(results["metric"] == metric) & results["alarm"]]
    return None if hits.empty else (hits["day"].min() - START).days


def test_blending_moves_from_generic_to_personal():
    m = B.METRIC_BY_NAME["peak_speed"]
    c0, s0, w0 = B.blended_baseline(m, np.array([]), np.array([]), np.array([]), 1)
    assert (c0, s0, w0) == (m.generic_center, m.generic_scale, 0.0)

    days = np.arange(60)
    values = np.full(60, 80.0) + np.random.default_rng(0).normal(0, 5, 60)
    c, s, w = B.blended_baseline(m, days, np.ones(60, int), values, 1)
    assert w == pytest.approx(60 / 70)
    assert abs(c - 80) < abs(c - m.generic_center) / 4           # mostly personal now


def test_learning_period_reports_nothing():
    cells = simulate(days=18, change=lambda name, i: 3.0)      # even a huge deviation
    results = B.evaluate(cells)
    assert not results["alarm"].any()
    info = B.status(results, today=START + timedelta(days=18))
    assert info["state"] == "learning"


@pytest.mark.parametrize("seed", range(4))
def test_stable_user_raises_no_alarms(seed):
    results = B.evaluate(simulate(days=200, seed=seed))
    assert not results["alarm"].any(), results[results["alarm"]][["metric", "day", "cusum"]]


def test_time_of_day_does_not_cause_alarms():
    # Much slower/shakier in the evenings, and some days are evening-only.
    for seed in range(2):
        results = B.evaluate(simulate(days=200, seed=100 + seed, evening_shift=2.5, evening_only_frac=0.3))
        assert not results["alarm"].any()


def test_step_change_in_resting_tremor_is_caught():
    change = lambda name, i: 1.5 if name == "hold_tremor" and i >= 80 else 0.0
    results = B.evaluate(simulate(days=160, seed=3, change=change))
    day = first_alarm(results, "hold_tremor")
    assert day is not None and 80 <= day <= 110
    others = results[(results["metric"] != "hold_tremor") & results["alarm"]]
    assert others.empty


def test_slow_drift_over_months_is_caught():
    # Movement time creeps up by 2 SD over four months: too slow to see day to day.
    change = lambda name, i: 2.0 * min(1.0, max(0.0, (i - 60) / 120)) if name == "duration" else 0.0
    results = B.evaluate(simulate(days=240, seed=5, change=change))
    day = first_alarm(results, "duration")
    assert day is not None and day < 200


def test_multiple_areas_escalate_to_warning():
    change = lambda name, i: 1.5 if name in ("hold_tremor", "peak_speed") and i >= 70 else 0.0
    results = B.evaluate(simulate(days=130, seed=7, change=change))
    info = B.status(results, today=START + timedelta(days=130))
    assert info["state"] == "warning"
    assert {a["metric"] for a in info["alarms"]} >= {"hold_tremor", "peak_speed"}
    levels = {(e[0], e[3]) for e in B.trend_events(results)}
    assert any(level == "warning" for _, level in levels)


def test_trend_events_fire_once_per_episode():
    change = lambda name, i: 2.0 if name == "click_hold" and i >= 60 else 0.0
    results = B.evaluate(simulate(days=150, seed=11, change=change))
    events = [e for e in B.trend_events(results) if e[0] == "click_hold"]
    assert len(events) == 1

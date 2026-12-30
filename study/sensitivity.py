"""How big a change would MotorSense notice, and how often would it cry wolf?

    python study/sensitivity.py

A test with a known answer. It reads your own daily summaries (read-only), builds imaginary 90-day
histories by picking your real days at random, and slows the movements down by a known amount from day 60:
movement time goes up and top speed goes down. Then the app's own trend analysis runs on each history.
With no slowdown, any notice is a false alarm.

What it can't show: that real Parkinson's looks like this, or how a real life drifts (random days are
steadier than real weeks, so real false alarms will be more common than here).
"""

import os
import sys
from collections import Counter
from concurrent.futures import ProcessPoolExecutor
from datetime import date, timedelta

import numpy as np

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import baseline as B  # noqa: E402

DAYS, CHANGE_DAY, HISTORIES = 90, 60, 40
SLOWDOWNS = (0, 0.05, 0.10, 0.15, 0.20, 0.30)
START = date(2026, 1, 1)


def imaginary_history(cells, seed):
    """90 days, each a copy of one real day (all its measures together)."""
    import pandas as pd
    rng = np.random.default_rng(seed)
    by_day = [g for _, g in cells.groupby("day")]
    return pd.concat([by_day[k].assign(day=START + timedelta(days=i))
                      for i, k in enumerate(rng.integers(len(by_day), size=DAYS))], ignore_index=True)


def slow_down(cells, amount):
    out = cells.copy()
    after = out["day"] >= START + timedelta(days=CHANGE_DAY)
    out.loc[after & (out["metric"] == "duration"), "value"] *= 1 + amount
    out.loc[after & (out["metric"] == "peak_speed"), "value"] /= 1 + amount
    return out


def one_history(job):
    """For each slowdown: (measures with a notice before the change, days from the change to the first
    notice or None). Histories that already had a notice can't show a delay."""
    cells, seed = job
    history, out = imaginary_history(cells, seed), []
    for amount in SLOWDOWNS:
        r = B.evaluate(slow_down(history, amount))
        days = [(d - START).days for d in r[r["alarm"]]["day"]]
        after = [d - CHANGE_DAY for d in days if d >= CHANGE_DAY]
        early = {m for m, d in zip(r[r["alarm"]]["metric"], days) if d < CHANGE_DAY}
        out.append((early, min(after) if after else None))
    return out


def main(db_path=None):
    import db
    db_path = db_path or os.path.join(os.environ["LOCALAPPDATA"], "MotorSense", "mouse.db")
    cells = B.load_cells(db.connect(db_path, readonly=True))
    cells = cells[[not B._experimental(m) for m in cells["metric"]]]
    moves = cells[cells["metric"] == "duration"]
    device = moves.groupby("device_id")["day"].nunique().idxmax()         # most days of movements
    cells = cells[cells["device_id"] == device]
    print(f"Device {device}: {cells['day'].nunique()} real days, {HISTORIES} imaginary histories of {DAYS} days\n")
    with ProcessPoolExecutor(4) as pool:
        results = list(pool.map(one_history, [(cells, s) for s in range(HISTORIES)]))
    early = [r[0][0] for r in results]
    print(f"False notices before anything changed (days {B.READY_DAYS}-{CHANGE_DAY}): {sum(map(bool, early))} of {HISTORIES}"
          f"  {dict(Counter(m for e in early for m in e)) or ''}")
    quiet = [r for r in results if not r[0][0]]
    print(f"\nThe other {len(quiet)} histories:\n{'Slowdown':>9}   noticed within {DAYS - CHANGE_DAY} days   typical delay")
    for i, amount in enumerate(SLOWDOWNS):
        delays = [r[i][1] for r in quiet if r[i][1] is not None]
        print(f"{amount:9.0%}   {f'{len(delays)} of {len(quiet)}':>22}"
              + (f"{np.median(delays):11.0f} days" if delays else "") + ("" if amount else "   <- false alarms"))


if __name__ == "__main__":
    main(*sys.argv[1:2])

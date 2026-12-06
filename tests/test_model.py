import json
import os
import sys

import numpy as np

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import flags  # noqa: E402
import model as M  # noqa: E402
from test_flags import DAY0, S, add_hold, levels, make_db  # noqa: E402


def add_reviewed(conn, n, peak, review, rng):
    for _ in range(n):
        details = {"duration_s": 2.0, "tremor_rms_mm": float(rng.uniform(0.03, 0.06)),
                   "tremor_peak_hz": float(peak + rng.normal(0, 0.4)),
                   "tremor_band_ratio": float(rng.uniform(0.4, 0.7)),
                   "tremor_rhythm": float(rng.uniform(0.5, 0.7)), "jitter_rms_mm": 0.05}
        conn.execute("INSERT INTO flags (created_wall_ns, kind, level, details_json, review)"
                     " VALUES (?, 'hold_tremor', 'uncertain', ?, ?)", (DAY0, json.dumps(details), review))
    conn.commit()


def test_needs_enough_answers(tmp_path):
    conn = make_db(tmp_path)
    rng = np.random.default_rng(0)
    add_reviewed(conn, 12, 5.0, "tremor", rng)
    add_reviewed(conn, 3, 10.0, "not_tremor", rng)
    assert M.refresh(conn) is None
    assert "more needed" in M.status_text(conn)


def test_learns_what_you_call_tremor_and_applies_it(tmp_path):
    conn = make_db(tmp_path)
    rng = np.random.default_rng(1)
    add_reviewed(conn, 15, 5.0, "tremor", rng)          # you confirm slow rhythmic moments...
    add_reviewed(conn, 15, 10.0, "not_tremor", rng)     # ...and dismiss fast ones (e.g. typing vibration)
    m = M.refresh(conn)
    assert m is not None and m["n"] == 30 and m["accuracy"] >= 0.85
    assert "trained on 30" in M.status_text(conn)

    add_hold(conn, 100, 0.045, 0.6, peak=10.0)      # uncertain, the kind you dismiss -> not shown
    add_hold(conn, 200, 0.045, 0.6, peak=5.0)      # uncertain, the kind you confirm -> upgraded
    add_hold(conn, 300, 0.09, 0.8, peak=10.0)      # likely by the rules: never hidden by the model
    conn.commit()
    flags.scan_moments(conn, now_ns=DAY0)
    new = conn.execute("SELECT start_wall_ns, level, details_json FROM flags WHERE start_wall_ns IS NOT NULL"
                       " ORDER BY start_wall_ns").fetchall()
    assert [((t - DAY0) // S, lvl) for t, lvl, _ in new] == [(200, "likely"), (300, "likely")]
    assert json.loads(new[0][2])["model_p"] > M.UPGRADE_P

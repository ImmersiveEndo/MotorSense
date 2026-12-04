import os
import sys
from datetime import date, timedelta

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import baseline as B  # noqa: E402
import diary  # noqa: E402
from schema import open_db  # noqa: E402
from test_baseline import START, simulate  # noqa: E402


def test_entries_and_excluded_days(tmp_path):
    conn = open_db(str(tmp_path / "d.db"))
    d0 = date(2026, 3, 1)
    a = diary.add(conn, "injury", d0, d0 + timedelta(days=2), "sprained wrist")    # excluded by default
    diary.add(conn, "medication", d0, d0, "started new tablets")                     # kept by default
    b = diary.add(conn, "illness", d0 + timedelta(days=10), None)                      # ongoing
    days = diary.excluded_days(conn, today=d0 + timedelta(days=12))
    assert days == {d0, d0 + timedelta(days=1), d0 + timedelta(days=2),
                    d0 + timedelta(days=10), d0 + timedelta(days=11), d0 + timedelta(days=12)}
    diary.end(conn, b, d0 + timedelta(days=10))
    assert d0 + timedelta(days=11) not in diary.excluded_days(conn, today=d0 + timedelta(days=12))
    diary.delete(conn, a)
    assert [e["category"] for e in diary.entries(conn)] == ["illness", "medication"]


def test_injury_days_do_not_cause_a_false_trend():
    # Two weeks of much slower movement during an injury...
    injury = range(80, 94)
    change = lambda name, i: 3.0 if name in ("duration", "peak_speed") and i in injury else 0.0
    cells = simulate(days=130, seed=21, change=change)
    assert B.evaluate(cells)["alarm"].any()                 # ...is (correctly) a change without context
    excluded = {START + timedelta(days=i) for i in injury}
    assert not B.evaluate(cells, excluded_days=excluded)["alarm"].any()   # but not once it's in the diary

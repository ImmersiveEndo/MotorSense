"""The two-hand experiment's statistics (study/analyse.py)."""
import os
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "study"))

import analyse as A  # noqa: E402


def row(when, hand, tp, device="mouse", label=""):
    return {"date_time": when, "hand": hand, "device": device, "label": label, A.PRIMARY: str(tp)}


def test_sign_flip_known_answers():
    assert A.sign_flip_p([1] * 10) == pytest.approx(2 / 1024)      # all the same way: the smallest possible
    assert A.sign_flip_p([1, -1]) == 1.0
    assert A.sign_flip_p([3, 1]) == pytest.approx(0.5)


def test_pairs_leave_out_what_the_plan_says():
    rows = [row("2026-12-30 10:00", "usual", 5), row("2026-12-30 10:02", "other", 3),
            row("2026-12-30 10:05", "other", 9),                       # a redo doesn't count
            row("2026-12-31 10:00", "usual", 5, label="Practice"), row("2026-12-31 10:02", "other", 3),
            row("2027-01-01 10:00", "usual", 5, device="touchpad"),
            row("2027-01-02 10:00", "usual", ""),                      # from 0.5.4
            row("2027-01-03 10:01", "usual", 6), row("2027-01-03 10:00", "other", 4)]
    prs, left_out = A.pairs(rows)
    assert [(a[A.PRIMARY], b[A.PRIMARY]) for a, b in prs] == [("5", "3"), ("6", "4")]
    assert len(left_out) == 5
    r = A.compare(prs, A.PRIMARY)
    assert r["difference"] == pytest.approx(-2) and r["lower"] == 2

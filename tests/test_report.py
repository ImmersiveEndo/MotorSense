import json
import os
import sys
import time
from datetime import timedelta
from html.parser import HTMLParser

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import baseline as B  # noqa: E402
import diary  # noqa: E402
import features as F  # noqa: E402
import flags  # noqa: E402
import report  # noqa: E402
from schema import open_db  # noqa: E402
from test_baseline import simulate  # noqa: E402


class _Check(HTMLParser):
    def __init__(self):
        super().__init__()
        self.stack, self.ok = [], True

    def handle_starttag(self, tag, attrs):
        if tag not in ("meta", "br", "rect", "circle", "polygon", "polyline"):
            self.stack.append(tag)

    def handle_endtag(self, tag):
        if tag in ("rect", "circle", "polygon", "polyline"):
            return
        if not self.stack or self.stack.pop() != tag:
            self.ok = False


def test_report_contents(tmp_path):
    conn = open_db(str(tmp_path / "r.db"))
    F._ensure_schema(conn, rebuild=False)
    flags.ensure_schema(conn)
    change = lambda name, i: 2.0 if name == "hold_tremor" and i >= 70 else 0.0
    results = B.evaluate(simulate(days=120, seed=7, change=change))
    today = max(results["day"])
    diary.add(conn, "injury", today - timedelta(days=20), today - timedelta(days=18), "wrist <sprain>")
    now = time.time_ns()
    conn.execute("INSERT INTO flags (created_wall_ns, kind, level, start_wall_ns, details_json, review)"
                 " VALUES (?, 'hold_tremor', 'likely', ?, ?, 'tremor')",
                 (now, now - 3600 * 10**9, json.dumps({"tremor_rms_mm": 0.08, "tremor_peak_hz": 5.1,
                                                       "tremor_band_ratio": 0.7, "app": "word.exe"})))
    conn.commit()

    page = report.build_html(conn, days=90, results=results, today=today)
    for text in ("MotorSense movement summary", "Resting tremor (typical)", "Sustained change from",
                 "wrist &lt;sprain&gt;", "5.1 Hz", "1 confirmed as tremor", "not a medical device"):
        assert text in page, text
    assert "<sprain>" not in page                       # user text is escaped
    checker = _Check()
    checker.feed(page)
    assert checker.ok and checker.stack == []           # well-formed

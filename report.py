"""Report for your doctor: a self-contained, printable HTML page.

Opens in the default browser, where "Print / Save as PDF" gives a PDF.
(Browsers' built-in PDF printing keeps the app free of a PDF library.)
Nothing in it leaves the computer unless you choose to share it.
"""

import html
import json
import os
import time
from datetime import date, datetime, timedelta

import numpy as np

import baseline as B
import config
import diary
import model as M

PERIODS = {"Last 30 days": 30, "Last 90 days": 90, "Last 6 months": 182, "Last year": 365}
RECENT_DAYS = 14


def _e(x):
    return html.escape(str(x))


def _fmt(v, unit):
    if v is None or (isinstance(v, float) and np.isnan(v)):
        return "–"
    digits = 3 if abs(v) < 1 else 1 if abs(v) < 100 else 0
    return f"{v:.{digits}f} {unit}".strip()


def _sparkline(g, w=220, h=46):
    """Daily values with the usual-range band, as inline SVG."""
    if len(g) < 2:
        return ""
    days = np.array([d.toordinal() for d in g["day"]], float)
    vals = g["value"].to_numpy(float)
    center = g["center"].rolling(7, center=True, min_periods=1).mean().to_numpy()
    spread = g["scale"].rolling(7, center=True, min_periods=1).mean().to_numpy()
    ready = g["ready"].to_numpy()
    lo, hi = np.maximum(center - 2 * spread, 0), center + 2 * spread
    ymin = min(vals.min(), lo[ready].min() if ready.any() else vals.min())
    ymax = max(vals.max(), hi[ready].max() if ready.any() else vals.max())
    if ymax - ymin < 1e-12:
        ymax = ymin + 1
    X = lambda d: 2 + (d - days.min()) / max(days.max() - days.min(), 1) * (w - 4)
    Y = lambda v: 2 + (ymax - v) / (ymax - ymin) * (h - 4)
    parts = [f'<svg width="{w}" height="{h}" viewBox="0 0 {w} {h}" role="img" aria-label="daily values">']
    idx = np.flatnonzero(ready)
    if len(idx) > 1:
        pts = [f"{X(days[i]):.1f},{Y(hi[i]):.1f}" for i in idx] + \
              [f"{X(days[i]):.1f},{Y(lo[i]):.1f}" for i in idx[::-1]]
        parts.append(f'<polygon points="{" ".join(pts)}" fill="#dcebf3"/>')
    parts.append('<polyline fill="none" stroke="#9aa7b4" stroke-width="1" points="' +
                 " ".join(f"{X(d):.1f},{Y(v):.1f}" for d, v in zip(days, vals)) + '"/>')
    for d, v, alarm in zip(days, vals, g["alarm"]):
        if alarm:
            parts.append(f'<rect x="{X(d) - 2:.1f}" y="{Y(v) - 2:.1f}" width="4" height="4" fill="#d66428"/>')
        else:
            parts.append(f'<circle cx="{X(d):.1f}" cy="{Y(v):.1f}" r="1.6" fill="#2e7da0"/>')
    parts.append("</svg>")
    return "".join(parts)


def build_html(conn, days=90, results=None, status=None, today=None):
    today = today or date.today()
    since = today - timedelta(days=days)
    since_ns = int(datetime.combine(since, datetime.min.time()).timestamp() * 1e9)
    if results is None:
        results = B.evaluate_db(conn)
    status = status or B.status(results, today=today)

    def count(sql, params=()):
        try:
            return conn.execute(sql, params).fetchone()[0] or 0
        except Exception:
            return 0

    # Days older than maintenance.FEATURE_KEEP_DAYS only exist as archived daily summaries.
    old = (since.isoformat(),)
    coverage = {
        "days": count("SELECT COUNT(*) FROM (SELECT date(start_wall_ns / 1000000000, 'unixepoch', 'localtime') AS d"
                      " FROM movements WHERE start_wall_ns >= ?"
                      " UNION SELECT day FROM archived_counts WHERE day >= ? AND movements > 0)", (since_ns,) + old),
        "movements": count("SELECT COUNT(*) FROM movements WHERE start_wall_ns >= ?", (since_ns,)),
        "holds": count("SELECT COUNT(*) FROM holds WHERE start_wall_ns >= ?", (since_ns,)),
        "clicks": count("SELECT COUNT(*) FROM clicks WHERE wall_ns >= ?", (since_ns,)),
        "keys": count("SELECT COUNT(*) FROM key_events k JOIN sessions s ON s.id = k.session_id"
                      " WHERE s.start_wall_ns + k.t_ns >= ?", (since_ns,)),
    }
    for key in ("movements", "holds", "clicks", "keys"):
        coverage[key] += count(f"SELECT SUM({key}) FROM archived_counts WHERE day >= ?", old)

    # ---- features table
    rows_html = []
    if results is not None and len(results):
        for m in B.METRICS:
            if m.group in B.EXPERIMENTAL_GROUPS:
                continue                       # game measures aren't validated yet
            r = results[results["metric"] == m.name]
            if not len(r):
                continue
            dev = r.groupby("device_id")["n"].sum().idxmax()          # the device used most for this
            g = r[r["device_id"] == dev].sort_values("day")
            first = g.head(B.ANCHOR_DAYS)["value"].median()
            recent_rows = g[g["day"] > today - timedelta(days=RECENT_DAYS)]
            recent = recent_rows["value"].median() if len(recent_rows) else float("nan")
            change = (recent - first) / first * 100 if first and not np.isnan(recent) else float("nan")
            worse = (not np.isnan(change)) and np.sign(change) == m.direction and abs(change) >= 1
            alarm_days = g[g["alarm"] & (g["day"] >= since)]["day"]
            if len(alarm_days):
                status_cell = f'<span class="chg">Sustained change from {alarm_days.min():%d %b %Y}</span>'
            elif not g["ready"].any():
                status_cell = "Still learning"
            else:
                status_cell = "No sustained change"
            in_period = g[g["day"] >= since]
            rows_html.append(
                f"<tr><td>{_e(m.label)}</td><td class='num'>{_fmt(first, m.unit)}</td>"
                f"<td class='num'>{_fmt(recent, m.unit)}</td>"
                f"<td class='num{' worse' if worse else ''}'>{'–' if np.isnan(change) else f'{change:+.0f}%'}</td>"
                f"<td>{status_cell}</td><td>{_sparkline(in_period)}</td></tr>")

    # ---- tremor moments
    def flag_rows(where, params=()):
        try:
            return conn.execute(f"SELECT start_wall_ns, level, review, details_json FROM flags WHERE "
                                f"kind IN ('hold_tremor','movement_tremor') AND start_wall_ns >= ? {where}"
                                f" ORDER BY start_wall_ns", (since_ns,) + params).fetchall()
        except Exception:
            return []
    moments = flag_rows("")
    by = lambda key, val: sum(1 for x in moments if x[key] == val)
    confirmed = [x for x in moments if x[2] == "tremor"]
    confirmed_rows = []
    for t, _level, _review, details_json in confirmed[-30:]:
        d = json.loads(details_json or "{}")
        freq = f"{d['tremor_peak_hz']:.1f} Hz" if d.get("tremor_peak_hz") else "–"
        share = d.get("tremor_rhythm", d.get("tremor_band_ratio"))      # older flags: the 4-12 Hz share
        share = f"{share * 100:.0f}%" if share is not None else "–"
        confirmed_rows.append(
            f"<tr><td>{datetime.fromtimestamp(t / 1e9):%d %b %Y %H:%M}</td><td class='num'>{freq}</td>"
            f"<td class='num'>{d.get('tremor_rms_mm', 0):.3f} mm</td><td class='num'>{share}</td>"
            f"<td>{_e(d.get('app') or '')}</td></tr>")
    confirmed_html = "".join(confirmed_rows)

    # ---- diary
    diary_rows = []
    for e in diary.entries(conn, since=since):
        until = e["end"].strftime("%d %b %Y") if e["end"] else "ongoing"
        diary_rows.append(f"<tr><td>{e['start']:%d %b %Y}</td><td>{until}</td><td>{_e(e['label'])}</td>"
                          f"<td>{_e(e['note'] or '')}</td><td>{'Yes' if e['exclude'] else 'No'}</td></tr>")
    diary_html = "".join(diary_rows)

    devices = []
    for name, info in conn.execute("SELECT name, info_json FROM devices").fetchall():
        info = json.loads(info or "{}")
        if "touchpad" in info:
            ax = info["touchpad"].get("axes", {}).get("x", {})
            devices.append(f"Touchpad ({ax.get('size_mm', '?')} mm wide)")
        elif info.get("vid"):
            devices.append("Mouse")
    devices = sorted(set(devices)) or ["None recorded yet"]

    headline = {"learning": "Still learning normal patterns", "ok": "No sustained changes",
                "notice": "A sustained change was noticed", "warning": "Several sustained changes were noticed"}
    generated = datetime.now()
    return f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>MotorSense movement summary</title>
<style>
  :root {{ --text:#1d2733; --muted:#5d6b7a; --line:#d9dee4; --accent:#2e7da0; --warn:#b4531f; }}
  body {{ font: 14px/1.45 "Segoe UI", Verdana, sans-serif; color: var(--text); background:#fff;
         max-width: 980px; margin: 24px auto; padding: 0 20px; }}
  h1 {{ font-size: 24px; margin: 0 0 4px; }} h2 {{ font-size: 17px; margin: 28px 0 8px;
       border-bottom: 2px solid var(--line); padding-bottom: 4px; }}
  .muted {{ color: var(--muted); }} .box {{ border: 1px solid var(--line); border-radius: 8px; padding: 12px 16px; }}
  .fields {{ display: flex; gap: 32px; margin: 14px 0; }} .fields span {{ flex: 1; border-bottom: 1px solid #999; }}
  table {{ border-collapse: collapse; width: 100%; }} th, td {{ text-align: left; padding: 6px 8px;
         border-bottom: 1px solid var(--line); vertical-align: middle; }}
  th {{ font-size: 12px; text-transform: uppercase; letter-spacing: .03em; color: var(--muted); }}
  td.num {{ text-align: right; white-space: nowrap; font-variant-numeric: tabular-nums; }}
  .worse {{ color: var(--warn); font-weight: 600; }} .chg {{ color: var(--warn); font-weight: 600; }}
  .stats {{ display: flex; flex-wrap: wrap; gap: 24px; }} .stats b {{ font-size: 18px; display: block; }}
  button {{ font: inherit; padding: 8px 16px; border-radius: 6px; border: 1px solid var(--accent);
           background: var(--accent); color: #fff; cursor: pointer; }}
  @media print {{ .noprint {{ display: none; }} body {{ margin: 0; max-width: none; }}
                  h2 {{ break-after: avoid; }} tr {{ break-inside: avoid; }} }}
</style></head><body>
<p class="noprint"><button onclick="window.print()">Print / Save as PDF</button>
  <span class="muted">&nbsp; In the print dialog, choose "Save as PDF" (or "Microsoft Print to PDF").</span></p>
<h1>MotorSense movement summary</h1>
<div class="muted">{since:%d %B %Y} to {today:%d %B %Y} · generated {generated:%d %B %Y %H:%M} ·
  MotorSense {config.APP_VERSION}</div>
<div class="fields"><span>Name:</span><span>Date of birth:</span></div>

<div class="box"><b>{_e(headline.get(status['state'], status['state']))}.</b> {_e(B.describe(status))}</div>

<h2>Data in this period</h2>
<div class="stats">
  <div><b>{coverage['days']}</b><span class="muted">days with data</span></div>
  <div><b>{coverage['movements']:,}</b><span class="muted">movements</span></div>
  <div><b>{coverage['holds']:,}</b><span class="muted">finger rests</span></div>
  <div><b>{coverage['clicks']:,}</b><span class="muted">clicks</span></div>
  <div><b>{coverage['keys']:,}</b><span class="muted">keystrokes (timing only{'' if coverage['keys'] else ', not enabled'})</span></div>
</div>
<p class="muted">Devices: {_e(', '.join(devices))}.</p>

<h2>Movement measures</h2>
<p class="muted">Each measure compares this person with themselves. "First month" is the median of their first
{B.ANCHOR_DAYS} days of data; changes in the direction associated with motor symptoms are highlighted. Charts show
daily values for the period with the person's usual range shaded; squares mark days within a sustained change.</p>
<table><tr><th>Measure</th><th>First month</th><th>Last {RECENT_DAYS} days</th><th>Change</th><th>Status</th>
<th>Daily values</th></tr>
{''.join(rows_html) or '<tr><td colspan="6" class="muted">Not enough data yet.</td></tr>'}
</table>

<h2>Possible tremor moments</h2>
<p>{len(moments)} flagged in this period ({by(1, 'likely')} rated likely, {by(1, 'uncertain')} uncertain).
Reviewed by the user: {by(2, 'tremor')} confirmed as tremor, {by(2, 'not_tremor')} not tremor,
{by(2, 'disregarded')} disregarded, {by(2, 'unreviewed')} not reviewed.</p>
{('<table><tr><th>When</th><th>Frequency</th><th>Size (RMS)</th><th>Rhythmic share</th><th>App in use</th></tr>'
  + confirmed_html + '</table>') if confirmed else '<p class="muted">No moments were confirmed as tremor.</p>'}
<p class="muted">{_e(M.status_text(conn))}</p>

<h2>Diary</h2>
{('<table><tr><th>From</th><th>Until</th><th>Event</th><th>Note</th><th>Left out of analysis</th></tr>'
  + diary_html + '</table>') if diary_html else '<p class="muted">No diary entries in this period.</p>'}

<h2>How this was measured</h2>
<p>MotorSense records everyday mouse and touchpad use in the background (and, if enabled, keystroke
<i>timing</i> without which keys were pressed). For touchpads it uses the raw finger-contact reports
(millimetres, hardware timestamps). From these it measures purposeful movements (speed, duration,
smoothness, corrective sub-movements), periods with the finger at rest (4–12 Hz tremor amplitude,
frequency and rhythmicity), click hold times and key hold times.</p>
<p>Each measure is compared with the person's own history for the same time of day. A "sustained
change" means the daily values stayed shifted for long enough to pass a cumulative-sum (CUSUM) test
designed to ignore normal day-to-day variation. Days the person marked in the diary (injury, illness,
new device) are left out.</p>
<p><b>Limitations.</b> This is not a medical device and has not been clinically validated. Mouse and
touchpad use depends on the task, device, posture, fatigue and many other factors. A change here is
a prompt for a conversation, not a finding; no change here does not rule anything out.</p>
</body></html>"""


def create(conn, days=90, results=None, status=None):
    """Write the report and return its path."""
    folder = os.path.join(config.DATA_DIR, "reports")
    os.makedirs(folder, exist_ok=True)
    path = os.path.join(folder, f"MotorSense-report-{date.today():%Y-%m-%d}-{days}d.html")
    with open(path, "w", encoding="utf-8") as f:
        f.write(build_html(conn, days, results, status))
    return path

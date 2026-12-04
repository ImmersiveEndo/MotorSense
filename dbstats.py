"""Summarise what capture.py has recorded and how good the data is.

    python dbstats.py                 # every session in data/mouse.db
    python dbstats.py --session 3     # one session
"""

import argparse
import json
from collections import Counter

import numpy as np

import db
import rawstore
from schema import DEFAULT_DB

RI_MOUSE_LEFT_DOWN = 0x0001
RI_MOUSE_RIGHT_DOWN = 0x0004
RI_MOUSE_WHEEL = 0x0400
RI_MOUSE_HWHEEL = 0x0800

CONTINUOUS_GAP_NS = 50_000_000   # gaps shorter than this count as "still moving"


def describe_touchpad(conn, sid):
    """Decode the session's touchpad HID reports and check their quality."""
    devices = [(d, conn.execute("SELECT info_json FROM devices WHERE id=?", (d,)).fetchone()[0])
               for d in rawstore.devices(conn, sid, "hid")]
    for device_id, info_json in devices:
        info = json.loads(info_json)
        if "preparsed_hex" not in info:
            continue
        from touchpad import TouchpadDecoder
        decoder = TouchpadDecoder(bytes.fromhex(info["preparsed_hex"]))
        axes = info.get("touchpad", {}).get("axes", {})
        _, reports = rawstore.read(conn, sid, device_id, "hid")
        decoded = [decoder.decode(r) for r in reports]
        print(f"  touchpad device {device_id}: {len(decoded)} contact reports, "
              f"{axes.get('x', {}).get('size_mm', '?')} x {axes.get('y', {}).get('size_mm', '?')} mm, "
              f"{axes.get('x', {}).get('counts_per_mm', '?')} counts/mm")

        scan = np.array([d["scan_time"] for d in decoded if d["scan_time"] is not None], dtype=float)
        if len(scan) > 10:
            step = np.diff(scan) % 65536               # scan time is a wrapping 16-bit counter, 100 us units
            step = step[(step > 0) & (step < 500)]     # ignore lift-off gaps
            if len(step):
                print(f"    hardware scan interval median {np.median(step) / 10:.1f} ms "
                      f"(~{10000 / np.median(step):.0f} Hz)")
        counts = Counter(sum(c["tip"] for c in d["contacts"]) for d in decoded)
        print("    fingers down per report: " + ", ".join(f"{k}: {v}" for k, v in sorted(counts.items())))

        cpm = axes.get("x", {}).get("counts_per_mm")
        travel, last = 0.0, {}
        for d in decoded:
            for c in d["contacts"]:
                key = c["id"]
                if c["tip"] and key in last:
                    travel += np.hypot(c["x"] - last[key][0], c["y"] - last[key][1])
                last[key] = (c["x"], c["y"]) if c["tip"] else None
                if last[key] is None:
                    del last[key]
        if cpm:
            print(f"    total finger travel: {travel / cpm:.0f} mm")


def describe_session(conn, sid, start_ns, end_ns, system_json):
    parts = []
    for device_id in rawstore.devices(conn, sid, "mouse"):
        t, r = rawstore.read(conn, sid, device_id, "mouse")
        dev = np.full(len(t), -1 if device_id is None else device_id, np.int64)
        parts.append(np.column_stack([t, r[:, 0], dev, r[:, 2], r[:, 3], r[:, 4]]))
    rows = np.concatenate(parts) if parts else np.zeros((0, 6), np.int64)
    rows = rows[np.argsort(rows[:, 0], kind="stable")]
    duration = (end_ns - start_ns) / 1e9
    pointer = json.loads(system_json)["pointer"]
    print(f"\n=== Session {sid}: {duration / 60:.1f} min, {len(rows)} raw reports ===")
    print(f"  pointer speed {pointer['speed']}/20, enhance pointer precision "
          f"{'ON' if pointer['enhance_pointer_precision'] else 'off'}")
    if len(rows) == 0:
        describe_touchpad(conn, sid)
        return

    t, msg_ms, dev, dx, dy, bflags = rows.T
    names = dict(conn.execute("SELECT id, name FROM devices").fetchall())

    for d in np.unique(dev):
        sel = dev == d
        td = t[sel]
        gaps = np.diff(td)
        moving = gaps[(gaps > 0) & (gaps < CONTINUOUS_GAP_NS)]
        label = names.get(int(d), "<unknown>")
        if len(label) > 70:
            label = label[:67] + "..."
        print(f"  device {d}: {label}")
        print(f"    reports: {sel.sum()}   active time: {moving.sum() / 1e9:.1f} s")
        if len(moving) > 10:
            med = np.median(moving)
            print(f"    report interval median {med / 1e6:.2f} ms (~{1e9 / med:.0f} Hz), "
                  f"p5 {np.percentile(moving, 5) / 1e6:.2f} ms, p95 {np.percentile(moving, 95) / 1e6:.2f} ms")
            # Reports arriving in bursts (interval << median) mean they were queued
            # before we read them, i.e. our timestamps lagged the hardware.
            burst = np.mean(moving < med * 0.25)
            print(f"    bunched reports (read late, < 1/4 median interval): {burst * 100:.1f}%")
        zero = np.mean((dx[sel] == 0) & (dy[sel] == 0) & (bflags[sel] == 0))
        print(f"    reports with no movement or buttons: {zero * 100:.1f}%")

    # Delay between Windows queueing the message and us reading it.
    # msg_ms only has ~16 ms resolution, so this only catches large stalls.
    delay = t / 1e6 - np.unwrap(msg_ms.astype(float), period=2**32)
    delay -= np.median(delay)
    print(f"  stalls > 32 ms between Windows queueing a report and us reading it: "
          f"{np.mean(delay > 32) * 100:.2f}%  (max {delay.max():.0f} ms)")

    print(f"  left clicks: {np.count_nonzero(bflags & RI_MOUSE_LEFT_DOWN)}   "
          f"right clicks: {np.count_nonzero(bflags & RI_MOUSE_RIGHT_DOWN)}   "
          f"wheel reports: {np.count_nonzero(bflags & (RI_MOUSE_WHEEL | RI_MOUSE_HWHEEL))}")

    describe_touchpad(conn, sid)

    ctx = conn.execute("SELECT kind, value FROM context_events WHERE session_id=?", (sid,)).fetchall()
    apps = Counter(v for k, v in ctx if k == "foreground_app")
    other = Counter(k for k, _ in ctx if k != "foreground_app")
    if apps:
        print(f"  foreground switches: {sum(apps.values())}   apps: "
              + ", ".join(f"{a} ({n})" for a, n in apps.most_common(6)))
    if other:
        print("  other context events: " + ", ".join(f"{k} ({n})" for k, n in other.items()))


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--db", default=DEFAULT_DB)
    parser.add_argument("--session", type=int)
    args = parser.parse_args()

    conn = db.connect(args.db, readonly=True)
    query = "SELECT id, start_wall_ns, end_wall_ns, system_json FROM sessions"
    params = ()
    if args.session is not None:
        query += " WHERE id=?"
        params = (args.session,)
    for sid, start_ns, end_ns, system_json in conn.execute(query + " ORDER BY id", params).fetchall():
        describe_session(conn, sid, start_ns, end_ns or start_ns, system_json)
    conn.close()


if __name__ == "__main__":
    main()

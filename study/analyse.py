"""Compare the two hands from exported check-ins (see README.md for the plan, fixed beforehand).

    python study/analyse.py motorsense-checkins.csv
"""

import csv
import itertools
import os
import sys

import numpy as np

PRIMARY = "throughput_effective_bps"
MEASURES = (            # (column, label, scale)
    (PRIMARY, "Effective throughput (bits/s)", 1),
    ("movement_time_s", "Time per click (s)", 1),
    ("accuracy", "Circles hit (%)", 100),
    ("path_efficiency", "Path straightness (%)", 100),
    ("corrections", "Corrections per movement", 1),
)
PLANNED_PAIRS = 10
HANDS = ("usual", "other")


def load(path):
    with open(path, newline="", encoding="utf-8") as f:
        return list(csv.DictReader(f))


def pairs(rows, device="mouse"):
    """([(usual row, other row)], [reasons rows were left out]). The first check-in with each hand on a
    day makes that day's pair."""
    days, left_out = {}, []
    for r in sorted(rows, key=lambda r: r["date_time"]):
        day, hand = r["date_time"][:10], r.get("hand", "")
        if r["device"] != device:
            left_out.append(f"{r['date_time']}: not done with the {device}")
        elif (r.get("label") or "").strip().lower() == "practice":
            left_out.append(f"{r['date_time']}: practice")
        elif not r.get(PRIMARY):
            left_out.append(f"{r['date_time']}: no effective throughput (made before version 0.5.5)")
        elif hand in days.setdefault(day, {}):
            left_out.append(f"{r['date_time']}: second {hand}-hand check-in that day")
        else:
            days[day][hand] = r
    out = []
    for day, d in sorted(days.items()):
        if all(h in d for h in HANDS):
            out.append((d["usual"], d["other"]))
        elif d:
            left_out.append(f"{day}: only the {next(iter(d))} hand")
    return out, left_out


def sign_flip_p(diffs):
    """Exact two-sided paired permutation test: if the hands were equal, each difference could as well
    have had the opposite sign. The share of all sign patterns at least as extreme as the real one."""
    diffs = np.asarray(diffs, float)
    if len(diffs) > 20:
        raise ValueError("Too many pairs for the exact test")
    signs = np.array(list(itertools.product((1, -1), repeat=len(diffs))))
    return float(np.mean(np.abs(signs @ diffs) >= abs(diffs.sum()) - 1e-9))


def compare(prs, column, scale=1):
    """Summary of one measure over the pairs that have it, or None."""
    vals = np.array([[float(a[column]), float(b[column])] for a, b in prs if a.get(column) and b.get(column)])
    if len(vals) < 2:
        return None
    vals = vals * scale
    d = vals[:, 1] - vals[:, 0]
    return {"n": len(d), "usual": float(vals[:, 0].mean()), "other": float(vals[:, 1].mean()),
            "difference": float(d.mean()), "sd": float(d.std(ddof=1)), "p": sign_flip_p(d),
            "lower": int((d < 0).sum()), "higher": int((d > 0).sum())}


def plot(prs, path):
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    ink, muted, grid = "#191919", "#666666", "#e7e7e7"
    colours = {"usual": "#257de0", "other": "#f47230"}
    markers = {"usual": "o", "other": "s"}                       # not told apart by colour alone
    shown = MEASURES[:4]
    fig, axes = plt.subplots(2, 2, figsize=(9, 6.4), dpi=150, facecolor="white")
    for ax, (col, label, scale) in zip(axes.flat, shown):
        for i, (a, b) in enumerate(prs, 1):
            if not (a.get(col) and b.get(col)):
                continue
            y = {"usual": float(a[col]) * scale, "other": float(b[col]) * scale}
            ax.plot([i, i], list(y.values()), color="#c4c4c4", lw=1.5, zorder=1)
            for h in HANDS:
                ax.plot(i, y[h], markers[h], color=colours[h], ms=8, mec="white", mew=1.2, zorder=2)
        ax.set_title(label, loc="left", fontsize=10.5, color=ink)
        ax.set_xticks(range(1, len(prs) + 1))
        ax.tick_params(colors=muted, labelsize=8.5, length=0)
        ax.grid(axis="y", color=grid, lw=0.8)
        ax.set_axisbelow(True)
        ax.margins(y=0.15)
        for s in ax.spines.values():
            s.set_visible(False)
    for ax in axes[1]:
        ax.set_xlabel("Pair", fontsize=9, color=muted)
    handles = [plt.Line2D([], [], ls="", marker=markers[h], color=colours[h], ms=8,
                          label={"usual": "Usual hand", "other": "Other hand"}[h]) for h in HANDS]
    fig.legend(handles=handles, loc="upper right", ncols=2, frameon=False, fontsize=9.5, labelcolor=ink)
    fig.suptitle(f"Usual and other hand, {len(prs)} pairs of check-ins, one person", x=0.015, ha="left",
                 fontsize=12, color=ink)
    fig.tight_layout(rect=(0, 0, 1, 0.97))
    fig.savefig(path)
    plt.close(fig)


def main(path):
    prs, left_out = pairs(load(path))
    print(f"{len(prs)} pairs" + (f" (the plan is {PLANNED_PAIRS})" if len(prs) != PLANNED_PAIRS else ""))
    if left_out:
        print("Left out:\n  " + "\n  ".join(left_out))
    if len(prs) < 2:
        print("Not enough pairs to compare yet.")
        return
    first = sum(a["date_time"] <= b["date_time"] for a, b in prs)
    print(f"Usual hand first in {first} of {len(prs)} pairs\n")
    print(f"{'':32}{'usual':>8}{'other':>8}{'diff':>8}{'SD':>7}{'p':>8}   other hand lower / higher")
    for col, label, scale in MEASURES:
        r = compare(prs, col, scale)
        if r:
            print(f"{label:32}{r['usual']:8.2f}{r['other']:8.2f}{r['difference']:+8.2f}{r['sd']:7.2f}"
                  f"{r['p']:8.3f}   {r['lower']} / {r['higher']} of {r['n']}"
                  + ("   <- main measure" if col == PRIMARY else ""))
    if len(prs) < PLANNED_PAIRS:
        print("\nThe experiment isn't finished: don't draw conclusions or stop early based on this.")
    print("\nOnly the main measure was chosen in advance as the test. The others are for description.")
    out = os.path.join(os.path.dirname(os.path.abspath(path)), "hands.png")
    plot(prs, out)
    print(f"Chart: {out}")


if __name__ == "__main__":
    if len(sys.argv) != 2:
        sys.exit(__doc__)
    main(sys.argv[1])

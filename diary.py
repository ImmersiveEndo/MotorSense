"""Life-events diary.

Things that change how you move for ordinary reasons (an injury, illness, a
new mouse, a bad night) can be noted here. Entries:
  * appear on the Trends charts and in the doctor report, as context
  * can leave their days out of change detection, so they don't build up
    into a false "sustained change" or distort your personal baseline

Medication changes are recorded but not excluded by default: seeing how
movement responds to them is exactly what a doctor would want.
"""

import time
from datetime import date, timedelta

# key -> (label, excluded from change detection by default)
CATEGORIES = {
    "injury": ("Injury or pain in hand, wrist or arm", True),
    "illness": ("Illness", True),
    "device": ("New mouse or touchpad, or a different computer", True),
    "sleep": ("Poor sleep or very tired", False),
    "medication": ("Medication started, stopped or changed", False),
    "caffeine": ("A lot of caffeine or alcohol", False),
    "routine": ("Travel or a change of routine", False),
    "other": ("Other", False),
}

SCHEMA = """
CREATE TABLE IF NOT EXISTS diary (
    id              INTEGER PRIMARY KEY,
    created_wall_ns INTEGER NOT NULL,
    category        TEXT NOT NULL,
    start_day       TEXT NOT NULL,   -- ISO date
    end_day         TEXT,            -- ISO date, inclusive; NULL = ongoing
    note            TEXT,
    exclude         INTEGER NOT NULL DEFAULT 0
);
"""


def ensure_schema(conn):
    conn.executescript(SCHEMA)
    conn.commit()


def add(conn, category, start_day, end_day=None, note=None, exclude=None):
    if category not in CATEGORIES:
        raise ValueError(category)
    if exclude is None:
        exclude = CATEGORIES[category][1]
    if end_day is not None and end_day < start_day:
        raise ValueError("end before start")
    ensure_schema(conn)
    cur = conn.execute("INSERT INTO diary (created_wall_ns, category, start_day, end_day, note, exclude)"
                       " VALUES (?,?,?,?,?,?)",
                       (time.time_ns(), category, start_day.isoformat(),
                        end_day.isoformat() if end_day else None, note or None, int(bool(exclude))))
    conn.commit()
    return cur.lastrowid


def end(conn, entry_id, end_day=None):
    end_day = end_day or date.today()
    conn.execute("UPDATE diary SET end_day=? WHERE id=? AND end_day IS NULL", (end_day.isoformat(), entry_id))
    conn.commit()


def delete(conn, entry_id):
    conn.execute("DELETE FROM diary WHERE id=?", (entry_id,))
    conn.commit()


def entries(conn, since=None):
    """[{id, category, label, start, end (None if ongoing), note, exclude}] newest first."""
    try:
        rows = conn.execute("SELECT id, category, start_day, end_day, note, exclude FROM diary"
                            " ORDER BY start_day DESC, id DESC").fetchall()
    except Exception:   # table not created yet
        return []
    out = []
    for i, cat, start_s, end_s, note, exclude in rows:
        start, end_d = date.fromisoformat(start_s), date.fromisoformat(end_s) if end_s else None
        if since and (end_d or date.today()) < since:
            continue
        out.append({"id": i, "category": cat, "label": CATEGORIES.get(cat, (cat,))[0], "start": start,
                    "end": end_d, "note": note, "exclude": bool(exclude)})
    return out


def excluded_days(conn, today=None):
    """Set of dates to leave out of baseline and change detection."""
    today = today or date.today()
    days = set()
    for e in entries(conn):
        if not e["exclude"]:
            continue
        d, last = e["start"], e["end"] or today
        while d <= last:
            days.add(d)
            d += timedelta(days=1)
    return days

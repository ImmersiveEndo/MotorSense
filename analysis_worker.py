"""The periodic analysis, run in a separate low-priority process.

Feature extraction, flagging and the trend analysis are CPU-heavy numpy/pandas work. Run on a thread
inside the app they hold Python's global lock for long stretches, so the window stalls (slow to open,
slow to switch to) whenever an analysis happens to be running, and worse when Windows throttles a
background app. In their own process they can't block the window at all, and below-normal priority
keeps them out of the way of whatever you're doing.

The app sends what the analysis needs (database path, two settings and some bookkeeping) and gets back
plain results; it does the notifications and the window refresh itself.
"""

import json
import logging
import logging.handlers
import os
import sys
import time

BASELINE_INTERVAL_S = 30 * 60
PRUNE_INTERVAL_S = 24 * 3600

log = logging.getLogger("motorsense.analysis")


def init_worker(log_path):
    """Runs once in the worker process: lower its priority and give it its own log file."""
    try:
        if sys.platform == "win32":
            import ctypes
            from ctypes import wintypes
            k32 = ctypes.WinDLL("kernel32")
            k32.GetCurrentProcess.restype = wintypes.HANDLE      # a pseudo-handle, -1: keep all 64 bits
            k32.SetPriorityClass.argtypes = (wintypes.HANDLE, wintypes.DWORD)
            BELOW_NORMAL_PRIORITY_CLASS = 0x4000
            k32.SetPriorityClass(k32.GetCurrentProcess(), BELOW_NORMAL_PRIORITY_CLASS)
        else:
            os.nice(5)
    except Exception:
        pass
    if log_path:
        # A separate file: two processes rotating the same log would trip over each other on Windows.
        handler = logging.handlers.RotatingFileHandler(log_path, maxBytes=500_000, backupCount=1,
                                                       encoding="utf-8")
        handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s analysis: %(message)s"))
        root = logging.getLogger()
        root.setLevel(logging.INFO)
        root.addHandler(handler)


def ping():
    return os.getpid()


def analyse(db_path, settings, state, force_baseline=False):
    """One analysis pass. state: last_baseline, last_prune, baseline_stale, baseline_day, keys_mark,
    have_results. Returns a dict with counts, new_flags, results (DataFrame or None), status, notes,
    questions and the updated state."""
    import config
    config.DB_PATH = db_path
    import baseline
    import features
    import flags
    import maintenance
    from schema import open_db

    state = dict(state)
    started = time.perf_counter()
    counts = features.extract(db_path)
    results = status = None
    conn = open_db(db_path)
    try:
        flags.ensure_schema(conn)
        import scaling
        if scaling.record_pointer(conn):
            log.info("Windows pointer settings changed: %s", scaling.read_windows_pointer())
        new_moments = flags.scan_moments(conn, max_per_day=int(settings.get("max_flags_per_day",
                                                                            flags.MAX_MOMENT_FLAGS_PER_DAY)),
                                         flag_movement=bool(settings.get("flag_movement", False)))
        now = time.time()
        # The trend analysis reads every measurement, so it's only re-run when something
        # it depends on changed: new measurements, typing, a new day, or a change you made.
        keys_mark = conn.execute("SELECT MAX(rowid) FROM key_events").fetchone()[0]
        if any(counts.values()) or keys_mark != state.get("keys_mark"):
            state["baseline_stale"] = True
        state["keys_mark"] = keys_mark
        stale = state.get("baseline_stale", True) or time.strftime("%Y-%m-%d") != state.get("baseline_day")
        if force_baseline or not state.get("have_results") or (
                stale and now - state.get("last_baseline", 0.0) >= BASELINE_INTERVAL_S):
            results = baseline.evaluate_db(conn)      # leaves out diary-excluded days
            flags.record_trends(conn, results)
            status = baseline.status(results)
            conn.execute("INSERT OR REPLACE INTO meta VALUES ('last_status', ?)",
                         (json.dumps(status, default=str),))
            conn.commit()
            state.update(last_baseline=now, baseline_stale=False, baseline_day=time.strftime("%Y-%m-%d"))
        try:
            maintenance.compact(conn)
        except Exception:
            log.exception("Could not compact raw input")
        if now - state.get("last_prune", 0.0) >= PRUNE_INTERVAL_S:
            retention = int(settings["raw_retention_days"])
            pruned = maintenance.prune_raw(conn, retention)
            if pruned:
                log.info("Deleted raw input of %d old sessions", pruned)
            try:
                # Kept at least a week longer than raw input, so re-extraction never overlaps.
                archived = maintenance.archive_features(conn, max(maintenance.FEATURE_KEEP_DAYS, retention + 7))
                if archived:
                    log.info("Folded %d old measurements into daily summaries", archived)
            except Exception:
                log.exception("Could not archive old measurements")
            state["last_prune"] = now
        notes = flags.take_notifications(conn, settings.get("notify_uncertain", True))
        try:
            import context
            questions = context.update_questions(conn, context.Classifier(conn))
        except Exception:
            log.exception("Could not update the app questions")
            questions = []
    finally:
        conn.close()
    seconds = time.perf_counter() - started
    log.info("Analysis: %s, %d new flags, %.1f s", counts, len(new_moments), seconds)
    return {"counts": counts, "new_flags": len(new_moments), "results": results, "status": status,
            "notes": [tuple(n) for n in notes], "questions": questions, "state": state, "seconds": seconds}

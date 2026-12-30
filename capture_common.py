"""What the macOS and Linux recorders share: the session, the writer, keystroke pairing and
watching which app is in front. Each platform file only has to deliver events.

The Windows recorder (capture.py) predates this and keeps its own copy of the same logic; the
data both write is identical (see rawstore.py for the raw input, schema.py for the rest).

Events go through one queue to a writer thread that commits every half second:
    ("d", handle, name, info)                  a device was found (info: devices.info_json)
    ("m", t_ns, handle, row)                   pointer report, rawstore.MOUSE_COLS
    ("t", t_ns, handle, (contact, x, y, tip))  one finger in one touchpad frame
    ("k", t_down_ns, handle, hold_ms, flight_ms, is_modifier)   keystroke timing (no key codes)
    ("c", t_ns, kind, value)                   context: foreground app, device changes, marks
"""

import json
import os
import platform
import queue
import threading
import time

import rawstore
from schema import DEFAULT_DB, open_db

CAPTURE_VERSION = "1.0"
FLUSH_INTERVAL_SEC = 0.5
WINDOW_STATE_INTERVAL_S = 2.0
KEY_STALE_NS = 5 * 10**9

# Mouse buttons in the Windows raw-input encoding the analysis understands (features.BUTTONS).
LEFT_DOWN, LEFT_UP, RIGHT_DOWN, RIGHT_UP, MIDDLE_DOWN, MIDDLE_UP = 0x1, 0x2, 0x4, 0x8, 0x10, 0x20
WHEEL, HWHEEL = 0x400, 0x800
WHEEL_DELTA = 120

# Where game stores install games (lower case, '/' separators).
GAME_STORE_FOLDERS = (
    ("steam", "/steamapps/common/"), ("steam", "/steam/steamapps/"), ("epic", "/epic games/"),
    ("gog", "/gog games/"), ("gog", "/gog galaxy/"), ("itch", "/itch/apps/"), ("lutris", "/games/lutris/"),
    ("heroic", "/heroic/"), ("minecraft", "/minecraft"), ("roblox", "/roblox"), ("battle.net", "/battle.net/"),
)

_STOP = object()
HEARTBEAT_SEC = 15.0          # with nothing to write, the session's end time is refreshed this often
MAX_PENDING_EVENTS = 1_000_000  # if the database can't be written for this long, older input is dropped


class Batch:
    """What a writer thread has collected since its last commit, written in one transaction.

    Nothing touches the disk while there's nothing to write, apart from a heartbeat every
    HEARTBEAT_SEC (the session's end time). If a commit fails (disk full, the database briefly
    locked), it's rolled back and everything is kept for the next try: nothing is lost, and
    nothing is written twice. Shared by the Windows recorder (capture.py) and CaptureBase.
    """

    def __init__(self, session_id):
        self.sid = session_id
        self.raw = rawstore.Writer(session_id)
        self.keys, self.contexts = [], []
        self.last_commit = time.monotonic()
        self.dropped = 0

    def due(self, now):
        return bool(len(self.raw) or self.keys or self.contexts) or now - self.last_commit >= HEARTBEAT_SEC

    def commit(self, conn):
        """Write and commit; returns {kind: events written} (raw kinds, plus 'key')."""
        written = dict(self.raw.counts(), key=len(self.keys))
        try:
            self.raw.write(conn)
            if self.keys:
                conn.executemany("INSERT INTO key_events VALUES (?,?,?,?,?,?)", self.keys)
            if self.contexts:
                conn.executemany("INSERT INTO context_events VALUES (?,?,?,?)", self.contexts)
            conn.execute("UPDATE sessions SET end_wall_ns=? WHERE id=?", (time.time_ns(), self.sid))
            conn.commit()
        except Exception:
            try:
                conn.rollback()
            except Exception:
                pass
            if len(self.raw) > MAX_PENDING_EVENTS:     # don't run out of memory if it never recovers
                self.dropped += len(self.raw)
                self.raw.clear()
            raise
        self.raw.clear()
        self.keys.clear()
        self.contexts.clear()
        self.last_commit = time.monotonic()
        return written


def save_device(conn, name, info):
    """Insert or update a device and commit straight away; returns its id."""
    conn.execute("INSERT INTO devices (name, info_json, first_seen_wall_ns) VALUES (?, ?, ?)"
                 " ON CONFLICT(name) DO UPDATE SET info_json=excluded.info_json",
                 (name, json.dumps(info), time.time_ns()))
    conn.commit()
    return conn.execute("SELECT id FROM devices WHERE name=?", (name,)).fetchone()[0]


def game_store(path):
    p = (path or "").lower().replace("\\", "/")
    return next((store for store, folder in GAME_STORE_FOLDERS if folder in p), None)


class CaptureBase:
    """Background recorder. start() returns once recording is live (or waiting for permission)."""

    BACKEND = "base"

    def __init__(self, db_path=DEFAULT_DB, broadcast=False, keyboard=False, mask=None):
        self.db_path = db_path
        self.mask = mask                       # (app, store) -> category stored instead of the name, or None
        self.keyboard = keyboard
        self.events_received = 0
        self.hid_reports_received = 0          # touchpad frames, to match the Windows counter name
        self.events_written = 0
        self.hid_reports_written = 0
        self.key_events_received = 0
        self.key_events_written = 0
        self.callback_errors = 0
        self.last_error = None
        self.permission_problem = None         # text for the dashboard when the OS won't let us read input
        self.devices = {}
        self._queue = queue.SimpleQueue()
        self._stop = threading.Event()
        self._ready = threading.Event()
        self._start_error = None
        self._threads = []
        self._keys_down = {}
        self._last_keydown_ns = None
        self._last_state = None
        self._last_fg = None
        self._last_app = None                  # real name: in memory only when masked
        self.session_id = None
        self._moves = 0

    # ---- for the platform recorders -------------------------------------

    def _input_loop(self):
        """Read input until self._stop is set. Call self._ready.set() once listening."""
        raise NotImplementedError

    def foreground(self):
        """(app name, executable path) of the app in front, or (None, None) if unknown."""
        return None, None

    def window_flags(self):
        """{'fullscreen': bool, 'hidden': bool, 'clipped': bool} for the app in front."""
        return {"fullscreen": False, "hidden": False, "clipped": False}

    def system_snapshot(self):
        return {"platform": platform.platform(), "backend": self.BACKEND}

    def add_device(self, handle, name, info):
        self.devices[handle] = name
        self._queue.put(("d", handle, name, info))

    def mouse(self, t_ns, handle, dx=0, dy=0, button_flags=0, button_data=0):
        self._queue.put(("m", t_ns, handle, (0, 0, int(dx), int(dy), int(button_flags), int(button_data), 0, 0, 0)))
        self.events_received += 1
        if dx or dy:
            self._moves += 1

    def touch_frame(self, t_ns, handle, contacts):
        """contacts: [(contact id, x, y, touching)] in the device's units; [] = every finger lifted."""
        for c in contacts or [(-1, 0, 0, False)]:
            self._queue.put(("t", t_ns, handle, (int(c[0]), int(c[1]), int(c[2]), int(bool(c[3])))))
        self.hid_reports_received += 1

    def key(self, t_ns, handle, code, down, is_modifier):
        """Pair key-down with key-up in memory; only the timings are queued, never the key."""
        if not self.keyboard:
            return
        k = (handle, code)
        if not down:
            pressed = self._keys_down.pop(k, None)
            if pressed is not None:
                down_ns, flight_ms, is_mod = pressed
                self._queue.put(("k", down_ns, handle, (t_ns - down_ns) / 1e6, flight_ms, is_mod))
                self.key_events_received += 1
            return
        if k in self._keys_down:                       # auto-repeat while held
            return
        if len(self._keys_down) > 8:
            self._keys_down = {a: v for a, v in self._keys_down.items() if t_ns - v[0] < KEY_STALE_NS}
        last = self._last_keydown_ns
        flight = (t_ns - last) / 1e6 if last is not None and t_ns - last < 2 * 10**9 else None
        self._last_keydown_ns = t_ns
        self._keys_down[k] = (t_ns, flight, int(bool(is_modifier)))

    def context(self, kind, value):
        self._queue.put(("c", self._now_ns(), kind, value))

    def _now_ns(self):
        return time.perf_counter_ns() - self.start_perf_ns

    # ---- lifecycle -------------------------------------------------------

    def start(self):
        self._conn = open_db(self.db_path)
        self.start_wall_ns = time.time_ns()
        self.start_perf_ns = time.perf_counter_ns()
        host = {"os": platform.platform(), "python": platform.python_version(), "machine": platform.machine(),
                "backend": self.BACKEND}
        cur = self._conn.execute(
            "INSERT INTO sessions (start_wall_ns, end_wall_ns, capture_version, host_json, system_json)"
            " VALUES (?, ?, ?, ?, ?)",
            (self.start_wall_ns, self.start_wall_ns, CAPTURE_VERSION, json.dumps(host),
             json.dumps(self.system_snapshot())))
        self.session_id = cur.lastrowid
        self._conn.commit()
        self._stop.clear()
        for target, name in ((self._writer_loop, "capture-writer"), (self._run_input, "capture-input"),
                             (self._sample_windows, "capture-windows")):
            th = threading.Thread(target=target, name=name, daemon=True)
            th.start()
            self._threads.append(th)
            if name == "capture-input":
                self._ready.wait(10)
                if self._start_error is not None:
                    self.stop()
                    raise self._start_error
        return self

    def _run_input(self):
        try:
            self._input_loop()
        except Exception as exc:
            self.last_error = repr(exc)
            if not self._ready.is_set():
                self._start_error = exc
            self._ready.set()

    def stop(self):
        if not self._threads:
            return
        self._stop.set()
        writer = self._threads[0]
        for th in self._threads[1:]:
            th.join(5)
        self._queue.put(_STOP)
        writer.join(10)
        self._threads = []
        try:
            self._conn.execute("UPDATE sessions SET end_wall_ns=? WHERE id=?", (time.time_ns(), self.session_id))
            self._conn.commit()
            self._conn.close()
        except Exception:
            pass

    def is_alive(self):
        # The writer too: if it stopped, input would pile up in memory and never be saved.
        return len(self._threads) == 3 and self._threads[0].is_alive() and self._threads[1].is_alive()

    def mark(self, kind, value):
        self.context(kind, value)

    # ---- which app is in front ------------------------------------------

    def _sample_windows(self):
        while not self._stop.wait(WINDOW_STATE_INTERVAL_S):
            try:
                app, path = self.foreground()
                real, store = app, game_store(path)
                if self.mask:
                    app, store = self.mask(app, store), None
                if app and app != self._last_fg:
                    self._last_fg = app
                    self.context("foreground_app", app)
                moves, self._moves = self._moves, 0
                state = {"app": app, "store": store, "captured": False, **self.window_flags()}
                previous = self._last_state or {}
                if self._last_app == real and moves < 10:
                    state["hidden"] = previous.get("hidden", False)
                self._last_app = real
                if state != self._last_state:
                    self._last_state = state
                    self.context("window_state", json.dumps(state, sort_keys=True))
            except Exception as exc:
                self.callback_errors += 1
                self.last_error = repr(exc)

    # ---- writer ----------------------------------------------------------

    def _writer_loop(self):
        conn, sid = self._conn, self.session_id
        device_ids, batch = {}, Batch(sid)
        last_flush = time.monotonic()
        stopping = False
        while True:
            try:
                item = self._queue.get(timeout=max(0.0, FLUSH_INTERVAL_SEC - (time.monotonic() - last_flush)))
            except queue.Empty:
                item = None
            if item is _STOP:
                stopping = True
            elif item is not None:
                kind = item[0]
                try:
                    if kind == "m":
                        batch.raw.add("mouse", device_ids.get(item[2]), item[1], item[3])
                    elif kind == "t":
                        batch.raw.add("touch", device_ids.get(item[2]), item[1], item[3])
                    elif kind == "k":
                        _, t_ns, handle, hold, flight, is_mod = item
                        batch.keys.append((sid, t_ns, device_ids.get(handle), hold, flight, is_mod))
                    elif kind == "c":
                        batch.contexts.append((sid, item[1], item[2], item[3]))
                    elif kind == "d":
                        _, handle, name, info = item
                        device_ids[handle] = save_device(conn, name, info)
                except Exception as exc:
                    self.callback_errors += 1
                    self.last_error = repr(exc)
            now = time.monotonic()
            if stopping or now - last_flush >= FLUSH_INTERVAL_SEC:
                last_flush = now
                if stopping or batch.due(now):
                    try:
                        written = batch.commit(conn)
                        self.events_written += written.get("mouse", 0)
                        self.hid_reports_written += written.get("touch", 0)
                        self.key_events_written += written["key"]
                    except Exception as exc:
                        self.callback_errors += 1
                        self.last_error = repr(exc)
            if stopping:
                return


def executable_name(path):
    return os.path.basename(path).lower() if path else None

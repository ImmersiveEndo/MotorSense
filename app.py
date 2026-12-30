"""MotorSense: the background tray app.

Runs everything in one app:
  * capture       records raw mouse/touchpad input (capture.py)
  * analysis      every few minutes: extract features, flag tremor moments;
                  every half hour: re-run the baseline / trend detection;
                  daily: delete raw input older than the retention period.
                  Runs in its own low-priority process (analysis_worker.py) so
                  it never stalls the window.
  * tray icon     status, pause/resume, open dashboard, quit
  * dashboard     tkinter window (dashboard.py), opened from the tray

    python app.py               # run (also what the .exe does)
    python app.py --selftest    # start everything, run one analysis, exit
"""

import argparse
import ctypes
import json
import logging
import logging.handlers
import os
import queue
import sys
import threading
import time
import traceback

import config
import system

ANALYSIS_INTERVAL_S = 5 * 60

log = logging.getLogger("motorsense")


def setup_logging():
    handler = logging.handlers.RotatingFileHandler(config.LOG_PATH, maxBytes=1_000_000, backupCount=2,
                                                   encoding="utf-8")
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(threadName)s: %(message)s"))
    root = logging.getLogger()
    root.setLevel(logging.INFO)
    root.addHandler(handler)
    if sys.stderr is not None and not config.FROZEN:
        root.addHandler(logging.StreamHandler())

    def thread_hook(args):
        log.error("Unhandled error in %s:\n%s", args.thread.name,
                  "".join(traceback.format_exception(args.exc_type, args.exc_value, args.exc_traceback)))
    threading.excepthook = thread_hook


def acquire_single_instance():
    """True if this is the only copy of MotorSense running."""
    return system.acquire_single_instance(config.DATA_DIR, config.APP_NAME)


_OPEN_EVENT = f"Local\\{config.APP_NAME}-open"
_OPEN_REQUEST = os.path.join(config.DATA_DIR, "open-request.txt")


def signal_running_instance(tab=None):
    """Ask the copy that's already running to show its window (at `tab`). True if it was told."""
    if not system.IS_WINDOWS:
        # The running copy checks for this file every second (see _listen_for_open_requests).
        try:
            with open(_OPEN_REQUEST, "w", encoding="utf-8") as f:
                f.write(tab or "overview")
            return True
        except OSError:
            return False
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.OpenEventW.restype = ctypes.c_void_p
    handle = kernel32.OpenEventW(0x0002, False, _OPEN_EVENT)          # EVENT_MODIFY_STATE
    if not handle:
        return False
    try:
        with open(_OPEN_REQUEST, "w", encoding="utf-8") as f:
            f.write(tab or "")
    except OSError:
        pass
    kernel32.SetEvent(ctypes.c_void_p(handle))
    kernel32.CloseHandle(ctypes.c_void_p(handle))
    return True


class App:
    def __init__(self):
        # Must come before any window (tkinter, tray) is created.
        if system.IS_WINDOWS:
            from capture import enable_dpi_awareness
            enable_dpi_awareness()

        self.settings = config.load_settings()
        self.capture = None
        self.paused = False
        self.status = None              # baseline.status() dict
        self.results = None             # baseline.evaluate() DataFrame, for the Trends tab
        self.last_analysis = None
        self.ui_queue = queue.Queue()   # actions for the tkinter (main) thread
        self._stop = threading.Event()
        self._wake = threading.Event()
        self._report_next = False       # the next analysis was asked for with "Analyse now"
        self.gaming_until = None        # monotonic time Gaming mode switches itself off, or None
        self._analysis_lock = threading.Lock()
        self._pool = None               # the analysis process (analysis_worker.py)
        self._last_baseline = 0.0
        self._last_prune = 0.0
        self._baseline_stale = True
        self._baseline_day = None
        self._keys_mark = None
        self.icon = None
        self.no_tray = False
        self.root = None
        self.db_reset_notice = False
        self.dashboard = None
        self.start_tab = None           # from a motorsense: link the app was started with
        self._held = []                 # notifications waiting for a full-screen app to close
        self._held_apps = []
        self._held_lock = threading.Lock()
        self._load_cached_status()

    # ---- capture ---------------------------------------------------------

    def open_database_safely(self):
        """Open (creating, or encrypting an old plain database) before anything else uses it.

        If it can't be decrypted (the key file was lost, e.g. after copying the data folder
        to another PC), set it aside rather than failing forever, and start a new one.
        """
        import db
        from schema import open_db
        try:
            open_db(config.DB_PATH).close()
        except (db.DatabaseError, db.KeyMissing, OSError):
            log.exception("Database can't be opened; setting it aside")
            stamp = time.strftime("%Y%m%d-%H%M%S")
            for suffix in ("", "-wal", "-shm", ".key"):
                if os.path.exists(config.DB_PATH + suffix):
                    os.replace(config.DB_PATH + suffix, f"{config.DB_PATH}.unreadable-{stamp}{suffix}")
            self.db_reset_notice = True
            open_db(config.DB_PATH).close()

    def start_capture(self):
        Capture = system.capture_class()
        try:
            self.capture = Capture(config.DB_PATH,
                                   keyboard=bool(self.settings.get("keystroke_timing")),
                                   mask=None if self.settings.get("app_names", True) else self._name_mask()).start()
            log.info("Capture started (session %s)", self.capture.session_id)
            if self.gaming_mode:                  # carries over into a new recording session
                self.capture.mark("gaming_mode", "on")
        except Exception:
            log.exception("Could not start capture")
            self.capture = None

    def stop_capture(self):
        if self.capture is not None:
            self.capture.stop()
            log.info("Capture stopped (%s pointer events, %s touchpad reports)",
                     self.capture.events_written, self.capture.hid_reports_written)
            self.capture = None

    def _name_mask(self):
        import context
        from schema import open_db
        conn = open_db(config.DB_PATH)
        try:
            return context.name_mask(context.labels(conn), context.windows_game_list())
        finally:
            conn.close()

    def set_app_names(self, enabled, remove_stored=False):
        """Store program names, or only their category (restarts recording so it takes effect).
        remove_stored: also replace the names already stored; runs in the background."""
        self.settings["app_names"] = bool(enabled)
        config.save_settings(self.settings)
        log.info("Program names %s", "on" if enabled else "off")
        if not self.paused:
            self.stop_capture()
            self.start_capture()
        if remove_stored and not enabled:
            threading.Thread(target=self._remove_names, name="remove-names", daemon=True).start()

    def _remove_names(self):
        import context
        from schema import open_db
        try:
            with self._analysis_lock:             # never while an analysis is reading or writing them
                conn = open_db(config.DB_PATH)
                try:
                    context.remove_names(conn, self._name_mask())
                    conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
                finally:
                    conn.close()
            log.info("Stored program names replaced with categories")
            self.ui_queue.put(("refresh",))
        except Exception as e:
            log.exception("Could not remove stored program names")
            message = f"The program names already stored couldn't be removed: {e}\n\nNew ones aren't being stored."
            from tkinter import messagebox
            self.ui_queue.put(("call", lambda: messagebox.showerror(config.APP_NAME, message)))

    def set_keystroke_timing(self, enabled):
        """Turn the opt-in keystroke timing on/off (restarts recording so it takes effect)."""
        self.settings["keystroke_timing"] = bool(enabled)
        config.save_settings(self.settings)
        log.info("Keystroke timing %s", "enabled" if enabled else "disabled")
        if not self.paused:
            self.stop_capture()
            self.start_capture()

    GAMING_MODE_HOURS = 3      # switches itself off, so a forgotten toggle can't hide everyday use

    @property
    def gaming_mode(self):
        return self.gaming_until is not None and time.monotonic() < self.gaming_until

    def set_gaming_mode(self, on):
        """Treat everything as game time (for games MotorSense doesn't recognise by itself)."""
        self.gaming_until = time.monotonic() + self.GAMING_MODE_HOURS * 3600 if on else None
        if self.capture is not None:
            self.capture.mark("gaming_mode", "on" if on else "off")
        log.info("Gaming mode %s", "on" if on else "off")
        self.refresh_tray()
        self.ui_queue.put(("refresh",))

    def set_paused(self, paused):
        self.paused = paused
        if paused:
            self.stop_capture()
        else:
            self.start_capture()
        self.refresh_tray()

    # ---- analysis --------------------------------------------------------

    def _load_cached_status(self):
        try:
            import db
            conn = db.connect(config.DB_PATH, readonly=True)
            row = conn.execute("SELECT value FROM meta WHERE key='last_status'").fetchone()
            conn.close()
            if row:
                self.status = json.loads(row[0])
        except Exception:
            pass

    def _worker(self):
        """The analysis process (analysis_worker.py), started on first use and restarted if it died."""
        if self._pool is None:
            import multiprocessing
            from concurrent.futures import ProcessPoolExecutor
            import analysis_worker
            log_path = os.path.splitext(config.LOG_PATH)[0] + "-analysis.log"
            self._pool = ProcessPoolExecutor(1, mp_context=multiprocessing.get_context("spawn"),
                                             initializer=analysis_worker.init_worker, initargs=(log_path,))
        return self._pool

    def _stop_worker(self):
        pool, self._pool = self._pool, None
        if pool is None:
            return
        procs = list(getattr(pool, "_processes", {}).values())
        pool.shutdown(wait=False, cancel_futures=True)
        for p in procs:                      # don't wait for an analysis in progress; SQLite rolls it back
            try:
                p.terminate()
            except Exception:
                pass

    def run_analysis(self, force_baseline=False, manual=False):
        from concurrent.futures.process import BrokenProcessPool
        import analysis_worker

        with self._analysis_lock:
            results_before = self.results
            state = {"last_baseline": self._last_baseline, "last_prune": self._last_prune,
                     "baseline_stale": self._baseline_stale, "baseline_day": self._baseline_day,
                     "keys_mark": self._keys_mark, "have_results": self.results is not None}
            self._baseline_stale = False          # set again below if something changes meanwhile
            settings = {k: self.settings.get(k) for k in ("raw_retention_days", "notify_uncertain",
                                                           "max_flags_per_day", "flag_movement") if k in self.settings}
            args = (config.DB_PATH, settings, state, force_baseline)
            try:
                out = self._worker().submit(analysis_worker.analyse, *args).result()
            except BrokenProcessPool:
                log.warning("The analysis process stopped; starting a new one")
                self._stop_worker()
                out = self._worker().submit(analysis_worker.analyse, *args).result()
            except Exception:
                self._baseline_stale = self._baseline_stale or state["baseline_stale"]
                raise
            st = out["state"]
            self._last_baseline, self._last_prune = st["last_baseline"], st["last_prune"]
            self._baseline_day, self._keys_mark = st["baseline_day"], st["keys_mark"]
            self._baseline_stale = self._baseline_stale or st["baseline_stale"]
            if out["results"] is not None:
                # A diary or app change made in the window during the analysis clears self.results;
                # keep it cleared so the trends are recalculated with that change.
                if not (results_before is not None and self.results is None):
                    self.results = out["results"]
                self.status = out["status"]
            self.last_analysis = time.time()
            counts, notes = out["counts"], out["notes"]
            log.info("Analysis: %s, %d new flags, %.1f s", counts, out["new_flags"], out["seconds"])
        self.notify(notes)
        self._ask_about_apps(out["questions"])
        if manual:
            self._report_manual_analysis(counts, notes)
        self.refresh_tray()
        self.ui_queue.put(("refresh",))

    def _analysis_loop(self):
        next_run = time.monotonic() + 20      # first pass shortly after start-up
        while not self._stop.is_set():
            self._wake.wait(max(0.0, next_run - time.monotonic()))
            if self._stop.is_set():
                break
            force = self._wake.is_set()
            manual, self._report_next = self._report_next, False
            if self.gaming_until is not None and not self.gaming_mode:
                self.set_gaming_mode(False)           # timed out
            self._wake.clear()
            if not self.paused and (self.capture is None or not self.capture.is_alive()):
                log.warning("Capture not running; restarting it")
                self.stop_capture()
                self.start_capture()
            try:
                self.run_analysis(force_baseline=force, manual=manual)
            except Exception:
                log.exception("Analysis failed")
            next_run = time.monotonic() + ANALYSIS_INTERVAL_S

    def analyse_now(self, report=True):
        """Run the analysis now. report=True (the "Analyse now" buttons) always says what it found."""
        if report:
            self._report_next = True
        self._wake.set()

    def _listen_for_open_requests(self):
        """Another launch of MotorSense (Start menu, a notification click) asks us to show the window."""
        if not system.IS_WINDOWS:
            while not self._stop.wait(1.0):
                try:
                    with open(_OPEN_REQUEST, encoding="utf-8") as f:
                        tab = f.read().strip() or None
                    os.remove(_OPEN_REQUEST)
                except OSError:
                    continue
                self.ui_queue.put(("open", tab))
            return
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.CreateEventW.restype = ctypes.c_void_p
        handle = kernel32.CreateEventW(None, False, False, _OPEN_EVENT)   # auto-reset
        if not handle:
            log.warning("Could not create the open-window event")
            return
        while not self._stop.is_set():
            if kernel32.WaitForSingleObject(ctypes.c_void_p(handle), 1000) == 0:   # WAIT_OBJECT_0
                tab = None
                try:
                    with open(_OPEN_REQUEST, encoding="utf-8") as f:
                        tab = f.read().strip() or None
                    os.remove(_OPEN_REQUEST)
                except OSError:
                    pass
                self.ui_queue.put(("open", tab))

    # ---- notifications / tray -------------------------------------------

    def _toast(self, title, body, tab=None):
        """A real Windows notification (kept in the notification centre); balloon if that fails."""
        try:
            if system.IS_WINDOWS:
                import notifier
                notifier.show(title, body, tab)
            else:
                system.notify(title, body)
            return
        except Exception:
            log.exception("System notification failed; using a tray balloon instead")
        if self.icon is not None:
            self.icon.notify(body, title)

    HOLD_CHECK_S = 15

    def notify(self, notes):
        if not notes or not self.settings.get("notifications", True) or (self.icon is None and not self.no_tray):
            return
        # Windows hides banners while something is full screen (a video, a game), so the flag would
        # sit unseen in the notification centre. Keep it until the screen is free instead.
        why = system.notifications_held_back()
        if why:
            with self._held_lock:
                self._held.extend(notes)
            log.info("Holding %d notification(s) back: %s", len(notes), why)
            return
        self._show_notes(notes)

    def _release_held_loop(self):
        """Show held-back notifications once nothing is full screen any more."""
        while not self._stop.wait(self.HOLD_CHECK_S):
            if (self._held or self._held_apps) and not system.notifications_held_back():
                with self._held_lock:
                    notes, self._held = self._held, []
                    apps, self._held_apps = self._held_apps, []
                if notes:
                    log.info("Showing %d held-back notification(s)", len(notes))
                    self._show_notes(notes)
                if apps:
                    self._ask_about_apps(list(dict.fromkeys(apps)))

    def _show_notes(self, notes):
        moments = [n for n in notes if n[1] in ("hold_tremor", "movement_tremor")]
        trends = [n for n in notes if n[1] == "trend"]
        try:
            if trends:
                labels = sorted({json.loads(n[3]).get("label", "a movement feature").lower() for n in trends})
                self._toast("Sustained change noticed",
                            "A sustained change was noticed in " + ", ".join(labels) +
                            ". Click to see the details. This is not a diagnosis.", "flags")
            elif moments and all("simulated" in (n[3] or "") for n in moments):
                self._toast("Test flag: possible tremor moment",
                            "Your simulated tremor was caught, and this is the notification you'd get. "
                            "Click to replay it.", "flags")
            elif moments:
                # One notification per analysis pass, however many moments, so a burst doesn't spam.
                likely = sum(1 for n in moments if n[2] == "likely")
                n = len(moments)
                title = f"{n} possible tremor moments flagged" if n > 1 else "Possible tremor moment flagged"
                detail = (f"{likely} of them rated likely. " if likely and n > 1 else
                          "Rated likely. " if likely else "")
                self._toast(title, f"{detail}Click to replay and review "
                                   f"{'them' if n > 1 else 'it'}.", "flags")
        except Exception:
            log.exception("Notification failed")

    def _ask_about_apps(self, apps):
        """'What kind of app is this?' as a notification (never a window that could pop up over a game)."""
        if not apps or not self.settings.get("notifications", True):
            return
        if system.notifications_held_back():
            with self._held_lock:
                self._held_apps.extend(apps)
            return
        if len(apps) == 1:
            title, body = (f"What kind of app is {apps[0]}?", "From how it's used, MotorSense thinks it might be "
                           "a game. Click to answer, so its mouse movements are analysed the right way.")
        else:
            title, body = (f"What kind of apps are {', '.join(apps[:3])}{'...' if len(apps) > 3 else ''}?",
                           "From how they're used, MotorSense thinks they might be games. Click to answer.")
        try:
            self._toast(title, body, "overview")
        except Exception:
            log.exception("Notification failed")

    def _report_manual_analysis(self, counts, notes):
        """Answer for "Analyse now", shown even if notifications are off (you asked)."""
        if self.icon is None:
            return
        flagged = [n for n in notes if n[1] in ("hold_tremor", "movement_tremor", "trend")]
        if flagged and self.settings.get("notifications", True):
            return                                   # notify() already said what was found
        moves, holds = counts.get("movements", 0), counts.get("holds", 0)
        if flagged:
            text = f"{len(flagged)} new flag{'s' if len(flagged) > 1 else ''}. Open MotorSense to review."
        else:
            text = (f"Checked {moves} new movement{'s' if moves != 1 else ''} and {holds} "
                    f"rest{'s' if holds != 1 else ''} since the last check. Nothing new looked like a tremor.")
        try:
            self._toast("Analysis finished", text, "flags" if flagged else "overview")
        except Exception:
            log.exception("Notification failed")

    def tray_state(self):
        if self.paused:
            return "paused"
        return (self.status or {}).get("state", "learning")

    def refresh_tray(self):
        if self.icon is None:
            return
        if system.IS_MAC and threading.current_thread() is not threading.main_thread():
            self.ui_queue.put(("tray",))             # AppKit may only be touched from the main thread
            return
        from icon import make_icon
        state = self.tray_state()
        self.icon.icon = make_icon(64, state)
        self.icon.title = f"{config.APP_NAME}: " + {
            "paused": "recording paused", "learning": "learning your patterns",
            "ok": "no sustained changes", "notice": "a change was noticed",
            "warning": "several changes were noticed"}.get(state, state)
        self.icon.update_menu()

    def _build_tray(self):
        import pystray
        from icon import make_icon
        post = self.ui_queue.put
        menu = pystray.Menu(
            pystray.MenuItem("Open MotorSense", lambda: post(("open",)), default=True),
            pystray.MenuItem(lambda _: "Resume recording" if self.paused else "Pause recording",
                             lambda: post(("toggle_pause",))),
            pystray.MenuItem("Gaming mode (leave the next 3 hours out)",
                             lambda: self.set_gaming_mode(not self.gaming_mode),
                             checked=lambda _: self.gaming_mode),
            pystray.MenuItem("Add diary note...", lambda: post(("open", "diary"))),
            pystray.MenuItem("Analyse now", lambda: self.analyse_now()),
            pystray.MenuItem("Test tremor detection...", lambda: post(("simulate",))),
            pystray.Menu.SEPARATOR,
            pystray.MenuItem("Quit", lambda: post(("quit",))),
        )
        self.icon = pystray.Icon(config.APP_NAME, make_icon(64, self.tray_state()), config.APP_NAME, menu)
        if system.IS_MAC:
            self.icon.run_detached()                 # the menu bar item lives on Tk's main-thread loop
        else:
            threading.Thread(target=self.icon.run, name="tray", daemon=True).start()

    # ---- UI thread -------------------------------------------------------

    def open_dashboard(self, tab=None):
        from dashboard import Dashboard
        if self.dashboard is None or not self.dashboard.winfo_exists():
            self.dashboard = Dashboard(self.root, self)
        self.dashboard.show(tab)

    def _first_run(self):
        from tkinter import messagebox
        self.open_dashboard("overview")
        startup = (f"It starts automatically when you sign in to {system.OS_NAME}, so it keeps learning without you "
                   "having to remember to open it. You can turn that off in Settings.\n\n"
                   if config.is_startup_enabled() else "")
        messagebox.showinfo(
            config.APP_NAME,
            "Welcome to MotorSense.\n\nIt runs quietly in the system tray and learns how you normally use "
            "your mouse and touchpad, so it can point out sustained changes over time. Everything stays on "
            "this computer.\n\n"
            "What it records: how the pointer moves, clicks, and which program is in front (its name only, for "
            "example chrome.exe), so games and drawing can be left out. Never window titles, websites or what you "
            "type. You can turn off program names in Settings.\n\n" + startup +
            "Closing this window keeps it running in the " + ("menu bar." if system.IS_MAC else "tray.") + " You can change its appearance (theme, "
            "text size, font) in Settings.",
            parent=self.dashboard)
        self.settings["first_run_done"] = True
        config.save_settings(self.settings)
        self._ask_keystroke_timing()

    def _ask_keystroke_timing(self):
        """One-time opt-in, asked on first run (or the first run after updating)."""
        from tkinter import messagebox
        if self.settings.get("keystroke_timing") is not None:
            return
        self.open_dashboard()
        answer = messagebox.askyesno(
            config.APP_NAME,
            "Optional: typing rhythm\n\n"
            "MotorSense can also measure how long you hold keys down and the gaps between them. Changes in "
            "typing rhythm are one of the better-studied early signs of slowed movement.\n\n"
            "What is recorded: only timings (for example \"held for 95 ms\") and whether it was a key like Shift "
            "or Ctrl.\n"
            "What is never recorded: which letters, numbers or other keys you press, so what you type, including "
            "passwords, can't be read back.\n\n"
            "Like everything else it stays on this computer, encrypted. You can turn it off any time in "
            "Settings.\n\nTurn on typing rhythm?",
            parent=self.dashboard)
        self.set_keystroke_timing(answer)

    def _poll_ui(self):
        try:
            while True:
                action = self.ui_queue.get_nowait()
                kind = action[0]
                if kind == "open":
                    self.open_dashboard(action[1] if len(action) > 1 else None)
                elif kind == "toggle_pause":
                    self.set_paused(not self.paused)
                    if self.dashboard is not None and self.dashboard.winfo_exists():
                        self.dashboard.refresh()
                elif kind == "rebuild_dashboard":
                    # Appearance changed: rebuild the window with the new theme/size/font.
                    if self.dashboard is not None and self.dashboard.winfo_exists():
                        self.dashboard.destroy()
                    self.dashboard = None
                    self.open_dashboard(action[1] if len(action) > 1 else None)
                elif kind == "tray":
                    self.refresh_tray()
                elif kind == "call":                  # work finished on another thread
                    action[1]()
                elif kind == "simulate":
                    self.open_dashboard("settings")
                    self.dashboard.test_detection()
                elif kind == "refresh":
                    if self.dashboard is not None and self.dashboard.winfo_exists():
                        self.dashboard.refresh()
                elif kind == "quit":
                    self.quit()
                    return
        except queue.Empty:
            pass
        self.root.after(200, self._poll_ui)

    def quit(self):
        log.info("Quitting")
        if self.dashboard is not None and self.dashboard.winfo_exists():
            self.dashboard.remember_geometry()
        self._stop.set()
        self._wake.set()
        self.stop_capture()
        self._stop_worker()
        if self.icon is not None:
            try:
                self.icon.stop()
            except Exception:
                pass
        self.root.destroy()

    def delete_all_data(self):
        """Stop recording, delete the database, start fresh."""
        was_paused = self.paused
        self.stop_capture()
        with self._analysis_lock:
            import db
            db.delete_database(config.DB_PATH)      # data, journal and encryption key
            self.status, self.results = None, None
        log.info("All recorded data deleted by the user")
        if not was_paused:
            self.start_capture()
        self.refresh_tray()

    def run(self, selftest=False):
        import tkinter as tk
        from PIL import ImageTk
        from icon import make_icon

        self.root = tk.Tk()
        self.root.withdraw()
        self._app_icon = ImageTk.PhotoImage(make_icon(64))
        self.root.iconphoto(True, self._app_icon)
        # Errors inside the window would otherwise vanish (there's no console): log them.
        self.root.report_callback_exception = lambda *exc: log.error("Error in the window", exc_info=exc)

        self.open_database_safely()
        self.start_capture()
        try:
            self._build_tray()
        except Exception:
            # Some Linux desktops (GNOME without an extension) have no tray: keep the window
            # instead, minimised rather than hidden when closed.
            log.exception("No system tray; MotorSense will keep its window open instead")
            self.icon = None
            self.no_tray = True
            if not selftest:
                self.ui_queue.put(("open", "overview"))
        threading.Thread(target=self._analysis_loop, name="analysis", daemon=True).start()
        if not selftest:
            threading.Thread(target=self._listen_for_open_requests, name="open-requests", daemon=True).start()
            threading.Thread(target=self._release_held_loop, name="held-notifications", daemon=True).start()
            if system.IS_WINDOWS:
                try:
                    import notifier
                    notifier.register()
                except Exception:
                    log.exception("Could not register for Windows notifications")
            if self.start_tab:
                self.ui_queue.put(("open", self.start_tab))

        if selftest:
            def check():
                self.run_analysis(force_baseline=True)
                self.open_dashboard()
                for tab in ("flags", "trends", "settings", "overview"):
                    self.dashboard.show(tab)
                    self.root.update()
                self.selftest_ok = self.capture is not None and self.capture.is_alive()
                result = "OK" if self.selftest_ok else "FAILED: capture not running"
                log.info("SELFTEST %s", result)
                print("SELFTEST", result, flush=True)
                self.quit()
            self.root.after(1500, check)
        elif not self.settings.get("first_run_done"):
            self.root.after(300, self._first_run)
        elif self.settings.get("keystroke_timing") is None:
            self.root.after(300, self._ask_keystroke_timing)     # existing users, after an update

        self.root.after(200, self._poll_ui)
        self.root.mainloop()
        return 0 if not selftest or getattr(self, "selftest_ok", False) else 1


def main():
    parser = argparse.ArgumentParser(description=config.APP_NAME)
    parser.add_argument("--selftest", action="store_true", help="start, run one analysis, open the UI, exit")
    parser.add_argument("link", nargs="?", help="motorsense:<tab> link, e.g. from clicking a notification")
    args = parser.parse_args()
    link_tab = None
    if args.link and args.link.lower().startswith("motorsense:"):
        tab = args.link.split(":", 1)[1].strip("/ ").lower()
        link_tab = tab if tab in ("overview", "flags", "trends", "diary", "apps", "settings") else None

    setup_logging()
    if not acquire_single_instance():
        if args.selftest:
            print("SELFTEST FAILED: already running", flush=True)
            return
        # Already running: show its window instead (Start menu shortcut, notification click).
        if not signal_running_instance(link_tab or "overview"):
            system.message_box(f"{config.APP_NAME} is already running. Look for its icon in the "
                               + ("system tray (you may need to click the ^ arrow)." if system.IS_WINDOWS
                                  else "menu bar." if system.IS_MAC else "system tray."),
                               config.APP_NAME, 0x40)
        return
    log.info("%s %s starting (data: %s)", config.APP_NAME, config.APP_VERSION, config.DATA_DIR)
    try:
        if not args.selftest and config.sync_startup(config.load_settings()):
            log.info("Start-up entry %s", config.startup_command() if config.is_startup_enabled() else "removed")
    except OSError:
        log.exception("Could not check the start-up entry")
    try:
        app = App()
        app.start_tab = link_tab
        return app.run(selftest=args.selftest)
    except Exception:
        log.exception("Fatal error")
        raise


if __name__ == "__main__":
    import multiprocessing
    multiprocessing.freeze_support()      # the packaged app's analysis process starts here
    sys.exit(main())

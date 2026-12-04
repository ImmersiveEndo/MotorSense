"""The macOS / Linux recorders' shared plumbing and the Linux event decoding, with synthetic
input (runs on every platform; real devices are only touched on a real Linux / Mac)."""

import os
import sys
import time

import numpy as np

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import capture_common as CC  # noqa: E402
import capture_linux as CL  # noqa: E402
import features  # noqa: E402
import rawstore  # noqa: E402
from schema import open_db  # noqa: E402

CPM = 40                                 # touchpad units per mm


class FakeCapture(CC.CaptureBase):
    """Plays back a resting finger with a 5 Hz, 0.3 mm tremor, a slow 30 mm swipe and a click."""

    BACKEND = "fake"

    def _input_loop(self):
        info = {"name": "Fake touchpad", "touchpad": {"axes": {"x": {"counts_per_mm": CPM, "size_mm": 100},
                                                               "y": {"counts_per_mm": CPM, "size_mm": 60}}}}
        self.add_device("pad", "Fake touchpad", info)
        self.add_device("mouse", "Fake mouse", {"name": "Fake mouse"})
        self._ready.set()
        t = np.arange(0, 4, 1 / 125)
        x = 50 + np.where(t < 2.5, 0.15 * np.sin(2 * np.pi * 5 * t), 0.15 * np.sin(2 * np.pi * 5 * t)
                          + 30 * np.clip((t - 2.5) / 1.0, 0, 1))
        for ti, xi in zip(t, x):
            self.touch_frame(int(ti * 1e9) + 10**9, "pad", [(7, round(xi * CPM), 30 * CPM, True)])
        self.touch_frame(int(4.01e9) + 10**9, "pad", [(7, round(x[-1] * CPM), 30 * CPM, False)])
        self.mouse(int(6e9), "mouse", button_flags=CC.LEFT_DOWN)
        self.mouse(int(6.09e9), "mouse", button_flags=CC.LEFT_UP)
        self.key(int(6.2e9), "kbd", 30, True, False)          # keyboard timing is opt-in: ignored here
        self.key(int(6.3e9), "kbd", 30, False, False)
        self._stop.wait()


def test_recorded_touch_frames_become_holds_movements_and_clicks(tmp_path):
    path = str(tmp_path / "m.db")
    cap = FakeCapture(path).start()
    time.sleep(1.2)
    cap.stop()
    conn = open_db(path)
    sid = cap.session_id
    t, rows = rawstore.read(conn, sid, conn.execute("SELECT id FROM devices WHERE name='Fake touchpad'").fetchone()[0],
                            "touch")
    assert len(t) == 501 and rows[-1, 3] == 0              # 500 touching frames + the lift
    assert conn.execute("SELECT COUNT(*) FROM key_events").fetchone()[0] == 0
    conn.close()
    counts = features.extract(path, now_wall_ns=time.time_ns() + 10**12)
    assert counts["holds"] >= 1 and counts["movements"] >= 1 and counts["clicks"] == 1
    conn = open_db(path)
    rms, peak = conn.execute("SELECT tremor_rms_mm, tremor_peak_hz FROM holds ORDER BY duration_s DESC").fetchone()
    assert 0.05 < rms < 0.2 and 4 <= peak <= 6               # the 5 Hz tremor, in real millimetres


def test_keystroke_timing_stores_only_timings(tmp_path):
    cap = CC.CaptureBase(str(tmp_path / "k.db"), keyboard=True)
    cap.key(1_000_000_000, "kbd", 30, True, False)
    cap.key(1_000_500_000, "kbd", 30, True, False)            # auto-repeat: ignored
    cap.key(1_095_000_000, "kbd", 30, False, False)
    cap.key(1_200_000_000, "kbd", 42, True, True)
    cap.key(1_300_000_000, "kbd", 42, False, True)
    items = []
    while not cap._queue.empty():
        items.append(cap._queue.get())
    assert [i[0] for i in items] == ["k", "k"]
    assert items[0][3] == 95.0 and items[0][4] is None        # held 95 ms, first key: no flight time
    assert items[1][4] == 200.0 and items[1][5] == 1          # 200 ms since the last key went down; modifier


class FakeDevice(CL._Device):
    def __init__(self, kind):
        super().__init__("/dev/input/event9", -1, kind, "dev", {})


def drain(cap):
    out = []
    while not cap._queue.empty():
        out.append(cap._queue.get())
    return out


def test_linux_multitouch_protocol_b_decoding():
    cap = CL.Capture()
    pad = FakeDevice("touchpad")
    ev = lambda code, value, etype=CL.EV_ABS: cap._event(pad, 1000, etype, code, value)   # noqa: E731
    # Two fingers land; the second turns out to be a palm; then the first lifts.
    ev(CL.ABS_MT_SLOT, 0); ev(CL.ABS_MT_TRACKING_ID, 11); ev(CL.ABS_MT_POSITION_X, 100); ev(CL.ABS_MT_POSITION_Y, 200)
    ev(CL.ABS_MT_SLOT, 1); ev(CL.ABS_MT_TRACKING_ID, 12); ev(CL.ABS_MT_POSITION_X, 500); ev(CL.ABS_MT_POSITION_Y, 600)
    ev(CL.SYN_REPORT, 0, CL.EV_SYN)
    ev(CL.ABS_MT_TOOL_TYPE, CL.MT_TOOL_PALM)
    ev(CL.ABS_MT_SLOT, 0); ev(CL.ABS_MT_POSITION_X, 104)
    ev(CL.SYN_REPORT, 0, CL.EV_SYN)
    ev(CL.ABS_MT_TRACKING_ID, -1)
    ev(CL.SYN_REPORT, 0, CL.EV_SYN)
    frames = [i[3] for i in drain(cap)]
    assert frames[0:2] == [(11, 100, 200, 1), (12, 500, 600, 1)]
    assert frames[2] == (11, 104, 200, 1)                    # the palm is left out
    assert frames[3] == (11, 104, 200, 0)                    # lift-off


def test_linux_mouse_reports_and_buttons():
    cap = CL.Capture()
    mouse = FakeDevice("mouse")
    cap._event(mouse, 5, CL.EV_REL, CL.REL_X, 3)
    cap._event(mouse, 5, CL.EV_REL, CL.REL_Y, -2)
    cap._event(mouse, 5, CL.EV_KEY, CL.BTN_LEFT, 1)
    cap._event(mouse, 5, CL.EV_SYN, CL.SYN_REPORT, 0)
    cap._event(mouse, 9, CL.EV_REL, CL.REL_WHEEL, -1)
    cap._event(mouse, 9, CL.EV_KEY, CL.BTN_LEFT, 0)
    cap._event(mouse, 9, CL.EV_SYN, CL.SYN_REPORT, 0)
    rows = [i[3] for i in drain(cap)]
    assert rows[0][2:5] == (3, -2, CC.LEFT_DOWN)
    assert rows[1][4:6] == (CC.WHEEL, -120)
    assert rows[2][4] == CC.LEFT_UP


def test_game_store_folders_on_macos_and_linux():
    assert CC.game_store("/home/a/.local/share/Steam/steamapps/common/Celeste/Celeste") == "steam"
    assert CC.game_store("/Applications/Safari.app/Contents/MacOS/Safari") is None

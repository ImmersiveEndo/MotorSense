import os
import queue
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

if sys.platform != "win32":
    import pytest
    pytest.skip("Windows Raw Input capture (Windows only)", allow_module_level=True)

import capture  # noqa: E402

MS = 10**6


def key(make, vkey=0x41, up=False):
    kb = capture.RAWKEYBOARD()
    kb.MakeCode, kb.VKey, kb.Flags = make, vkey, capture.RI_KEY_BREAK if up else 0
    return kb


def run(events):
    cap = capture.Capture.__new__(capture.Capture)        # no window / database needed
    cap.keyboard = True
    cap._queue = queue.SimpleQueue()
    cap._keys_down, cap._last_keydown_ns, cap.key_events_received = {}, None, 0
    for t_ms, kb in events:
        cap._on_key(t_ms * MS, 7, kb)
    out = []
    while not cap._queue.empty():
        out.append(cap._queue.get())
    return out


def test_hold_and_flight_times_without_key_identity():
    out = run([
        (0, key(0x1E)), (90, key(0x1E, up=True)),         # 'a' held 90 ms
        (150, key(0x30)), (170, key(0x30)), (190, key(0x30)),   # 'b' down, then auto-repeat
        (260, key(0x30, up=True)),                         # held 110 ms; repeats ignored
        (5000, key(0x2A, vkey=0xA0)), (5400, key(0x2A, vkey=0xA0, up=True)),   # Shift, after a pause
    ])
    assert [(o[0], o[1] // MS, o[3], o[4], o[5]) for o in out] == [
        ("k", 0, 90.0, None, 0),
        ("k", 150, 110.0, 150.0, 0),
        ("k", 5000, 400.0, None, 1),       # flight reset after > 2 s; marked as modifier
    ]
    # Nothing that identifies the key (make code or virtual key) leaves the capture thread.
    for o in out:
        assert 0x1E not in o and 0x30 not in o and 0x2A not in o and 0xA0 not in o


def test_overlapping_keys_pair_correctly():
    out = run([(0, key(0x1E)), (40, key(0x30)), (80, key(0x1E, up=True)), (120, key(0x30, up=True))])
    assert [(o[1] // MS, o[3]) for o in out] == [(0, 80.0), (40, 80.0)]

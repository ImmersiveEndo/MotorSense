import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import shortcuts as K  # noqa: E402


def test_key_events_get_readable_layout_independent_names(monkeypatch):
    monkeypatch.setattr(K, "ALT", 0x20000)
    monkeypatch.setattr(K.sys, "platform", "win32")
    NUM_LOCK = 0x8                                                  # always set on most keyboards
    assert K.from_event("1", 0x4 | NUM_LOCK, 0x31) == "Ctrl+1"
    assert K.from_event("exclam", 0x1 | 0x4, 0x31) == "Ctrl+Shift+1"
    assert K.from_event("y", NUM_LOCK, 0x59) == "Y"
    assert K.from_event("k", 0x20000 | 0x4, 0x4B) == "Ctrl+Alt+K"
    assert K.from_event("Escape", 0, 27) == "Esc" and K.from_event("F5", 0, 116) == "F5"
    assert K.from_event("Control_L", 0x4, 17) is None


def test_your_changes_override_defaults_and_conflicts_are_refused():
    keys = K.load({"shortcuts": {"page_overview": "Alt+1", "refresh": None, "unknown": "X"}})
    assert keys["page_overview"] == "Alt+1" and keys["refresh"] is None and "unknown" not in keys
    assert K.lookup(keys)["Alt+1"] == "page_overview" and "F5" not in K.lookup(keys)
    assert K.changed(keys) == {"page_overview": "Alt+1", "refresh": None}
    assert "Go to Flags" in K.problem(keys, "page_overview", "Ctrl+2")
    assert "Alt+underlined" in K.problem(keys, "page_overview", "Alt+F")
    assert K.problem(keys, "page_overview", "Ctrl+Alt+1") is None
    assert K.problem(keys, "page_overview", "Alt+1") is None            # its own key again is fine


def test_plain_keys_are_the_ones_you_could_be_typing():
    assert K.is_plain("Y") and K.is_plain("Shift+Y") and K.is_plain("Space")
    assert not K.is_plain("Ctrl+Y") and not K.is_plain("F5") and not K.is_plain("Esc")

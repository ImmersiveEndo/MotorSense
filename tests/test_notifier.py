import os
import sys
from xml.dom.minidom import parseString

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

if sys.platform != "win32":
    import pytest
    pytest.skip("Windows notifications (Windows only)", allow_module_level=True)

import notifier  # noqa: E402


def test_toast_xml_is_valid_and_escaped():
    xml = notifier.toast_xml('3 < 4 & "quotes"', "Click to <review>", "flags")
    toast = parseString(xml).documentElement
    assert toast.getAttribute("launch") == "motorsense:flags"
    assert toast.getAttribute("activationType") == "protocol"
    texts = [t.firstChild.data for t in toast.getElementsByTagName("text")]
    assert texts == ['3 < 4 & "quotes"', "Click to <review>"]
    assert "launch" not in notifier.toast_xml("a", "b")


def test_links_only_open_known_tabs():
    assert notifier.tab_from_link("motorsense:flags/") == "flags"
    assert notifier.tab_from_link("MotorSense:Overview") == "overview"
    assert notifier.tab_from_link("motorsense:../../etc") is None
    assert notifier.tab_from_link("--selftest") is None
    assert notifier.tab_from_link(None) is None


def test_notifications_wait_while_something_is_full_screen(monkeypatch):
    import threading
    import app as A
    import system
    a = A.App.__new__(A.App)
    a.settings, a.icon = {"notifications": True}, object()
    a._held, a._held_apps, a._held_lock = [], [], threading.Lock()
    a._stop = threading.Event()
    shown = []
    monkeypatch.setattr(a, "_toast", lambda title, body, tab=None: shown.append(title), raising=False)
    note = (1, "hold_tremor", "likely", "{}")
    monkeypatch.setattr(system, "notifications_held_back", lambda: "a full-screen app is open")
    a.notify([note])
    a._ask_about_apps(["game.exe"])
    assert shown == [] and a._held == [note] and a._held_apps == ["game.exe"]
    monkeypatch.setattr(system, "notifications_held_back", lambda: None)
    monkeypatch.setattr(A.App, "HOLD_CHECK_S", 0.01)
    threading.Timer(0.2, a._stop.set).start()
    a._release_held_loop()
    assert shown == ["Possible tremor moment flagged", "What kind of app is game.exe?"]
    assert a._held == [] and a._held_apps == []

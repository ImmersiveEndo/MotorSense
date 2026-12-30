import json
import os
import sys

import numpy as np

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import baseline as B  # noqa: E402
import context  # noqa: E402
import flags  # noqa: E402
from test_flags import DAY0, S, add_hold, add_movement, levels, make_db  # noqa: E402


def ctx(conn, t_s, kind, value):
    conn.execute("INSERT INTO context_events VALUES (1, ?, ?, ?)", (int(t_s * S), kind, value))


def state(conn, t_s, app, **kw):
    st = {"app": app, "store": None, "fullscreen": False, "hidden": False, "clipped": False, "captured": False}
    st.update(kw)
    ctx(conn, t_s, "window_state", json.dumps(st))


def session_until(conn, t_s):
    conn.execute("UPDATE sessions SET end_wall_ns=? WHERE id=1", (DAY0 + int(t_s * S),))


def classifier(conn, game_list=()):
    return context.Classifier(conn, game_list=set(game_list))


def test_timeline_kinds_and_precedence(tmp_path):
    conn = make_db(tmp_path)
    state(conn, 0, "code.exe")                                         # built-in everyday app
    state(conn, 100, "valorant.exe", fullscreen=True, hidden=True, captured=True)  # looks like a game
    state(conn, 200, "krita.exe")                                      # built-in drawing app
    state(conn, 300, "mygame.exe", store="steam")                      # game store folder
    state(conn, 400, "chrome.exe", captured=True)                      # browser game with pointer lock
    state(conn, 500, "amongus.exe")                                    # on Windows' game list
    ctx(conn, 600, "gaming_mode", "on")                                # manual Gaming mode
    state(conn, 600, "notepad.exe")
    ctx(conn, 700, "gaming_mode", "off")
    state(conn, 700, "notepad.exe", hidden=True)
    session_until(conn, 800)
    conn.commit()
    tl = context.Timeline(conn, classifier(conn, {"amongus.exe"}))
    at = lambda t: tl.kind_at(DAY0 + int(t * S))
    assert [at(t) for t in (50, 150, 250, 350, 450, 550, 650, 750)] == \
        ["normal", "game", "creative", "game", "captured", "game", "game", "normal"]
    assert tl.excluded_seconds(DAY0, DAY0 + 800 * S)["game"] == 100 + 100 + 100 + 100


def test_unconfirmed_games_are_asked_about_once_and_answers_teach_the_model(tmp_path):
    conn = make_db(tmp_path)
    state(conn, 0, "mystery.exe", fullscreen=True, hidden=True, captured=True)
    state(conn, 600, "videoplayer.exe", fullscreen=True)               # full screen alone: not a game
    session_until(conn, 1200)
    conn.commit()
    clf = classifier(conn)
    kind, source, p = clf.decide("mystery.exe")
    assert kind == "game" and source == "guess" and p > 0.9
    assert clf.decide("videoplayer.exe")[0] == "normal"
    assert context.update_questions(conn, clf) == ["mystery.exe"]
    assert context.update_questions(conn, classifier(conn)) == []      # not asked twice
    assert [a for a, _ in context.open_questions(conn)] == ["mystery.exe"]

    context.set_label(conn, "mystery.exe", "normal")                   # "no, it's everyday use"
    clf = classifier(conn)
    assert clf.decide("mystery.exe") == ("normal", "you", None)
    assert context.open_questions(conn) == []
    assert clf.weights[2] < context.PRIOR_W[2]                          # captured mouse now counts for less


def test_snoozed_questions_come_back_later(tmp_path):
    conn = make_db(tmp_path)
    state(conn, 0, "mystery.exe", fullscreen=True, captured=True)
    session_until(conn, 600)
    conn.commit()
    context.update_questions(conn, classifier(conn))
    context.snooze(conn, "mystery.exe", hours=-1)                       # snooze already over
    assert [a for a, _ in context.open_questions(conn)] == ["mystery.exe"]
    context.snooze(conn, "mystery.exe", hours=24)
    assert context.open_questions(conn) == []


def test_game_time_is_never_flagged(tmp_path):
    conn = make_db(tmp_path)
    state(conn, 0, "code.exe")
    state(conn, 1000, "osu!.exe", store="steam")                        # a rhythm game
    session_until(conn, 2000)
    add_hold(conn, 500, 0.09, 0.8)                                      # strong "tremor" in everyday use
    add_hold(conn, 1500, 0.09, 0.8)                                     # the same during a stream map
    conn.commit()
    flags.scan_moments(conn, now_ns=DAY0)
    starts = [r[0] for r in conn.execute("SELECT start_wall_ns FROM flags")]
    assert levels(conn) == ["likely"] and starts == [DAY0 + 500 * S]


def test_everyday_and_game_metrics_use_separate_time(tmp_path):
    conn = make_db(tmp_path)
    state(conn, 0, "code.exe")
    state(conn, 5000, "shooter.exe", store="steam")
    session_until(conn, 10000)
    rng = np.random.default_rng(1)
    for i in range(40):
        add_hold(conn, 10 + i * 100, 0.010, 0.1)                        # everyday rests
        add_hold(conn, 5010 + i * 100, float(rng.uniform(0.04, 0.05)), 0.1)   # aim holds in the game
    conn.commit()
    cells = B.load_cells(conn)
    everyday = cells[cells["metric"] == "hold_tremor"]["value"]
    game = cells[cells["metric"] == "game_aim_tremor"]["value"]
    assert len(everyday) and everyday.max() < 0.02                     # game holds didn't leak in
    assert len(game) and game.min() > 0.03


def test_game_measures_never_raise_the_status(tmp_path):
    sys.path.insert(0, os.path.dirname(__file__))
    from test_baseline import simulate
    change = lambda name, i: 3.0 if name == "click_hold" and i >= 60 else 0.0
    cells = simulate(days=130, seed=2, change=change)
    cells.loc[cells["metric"] == "click_hold", "metric"] = "game_click_hold"
    results = B.evaluate(cells)
    assert results[results["metric"] == "game_click_hold"]["alarm"].any()     # visible in Trends...
    assert B.trend_events(results) == []                                        # ...but never notified
    assert B.status(results, today=results["day"].max())["state"] == "ok"


def test_chat_media_and_launchers_are_analysed_mouse_sharing_is_not(tmp_path):
    conn = make_db(tmp_path)
    state(conn, 0, "whatsapp.exe")                                     # built-in chat
    state(conn, 100, "overwolf.exe", fullscreen=True)                  # game companion: menus are pointing
    state(conn, 200, "powertoys.mousewithoutborders.exe")              # mouse sharing
    state(conn, 300, "oddtool.exe")
    session_until(conn, 400)
    conn.commit()
    context.set_label(conn, "oddtool.exe", "ignore")                   # "leave out (other reason)"
    clf = classifier(conn)
    assert clf.decide("whatsapp.exe")[:2] == ("chat", "built-in")
    assert clf.decide("overwolf.exe")[:2] == ("launcher", "built-in")
    assert clf.decide("powertoys.mousewithoutborders.exe")[:2] == ("remote", "built-in")
    tl = context.Timeline(conn, clf)
    at = lambda t: tl.kind_at(DAY0 + int(t * S))
    assert [at(t) for t in (50, 150, 250, 350)] == ["normal", "normal", "remote", "ignore"]


def test_any_analysed_kind_counts_as_not_a_game_for_the_model(tmp_path):
    conn = make_db(tmp_path)
    state(conn, 0, "fullscreenchat.exe", fullscreen=True, captured=True)
    session_until(conn, 600)
    conn.commit()
    context.set_label(conn, "fullscreenchat.exe", "chat")
    assert classifier(conn).weights[2] < context.PRIOR_W[2]


def test_program_names_off_stores_only_categories():
    mask = context.name_mask({"mygame.exe": "game", "private.exe": "ignore"}, {"amongus.exe"})
    assert [mask(a, s) for a, s in (("chrome.exe", None), ("discord.exe", None), ("krita.exe", None),
                                    ("mstsc.exe", None), ("mygame.exe", None), ("AmongUs.exe", None),
                                    ("odd.exe", "steam"), ("private.exe", None), ("secretproject.exe", None))] == \
        ["(everyday app)", "(everyday app)", "(drawing app)", "(remote control)", "(game)", "(game)", "(game)",
         "(left-out app)", "(other app)"]
    assert mask(None) is None and mask("(game)") == "(game)"


def test_remove_stored_names_keeps_what_is_left_out(tmp_path):
    conn = make_db(tmp_path)
    for t, app, kw in ((0, "secretproject.exe", {}), (100, "mygame.exe", {"store": "steam"}), (200, "krita.exe", {}),
                       (300, "unknowngame.exe", {"captured": True}), (400, "chrome.exe", {})):
        ctx(conn, t, "foreground_app", app)
        state(conn, t + 1, app, **kw)
    session_until(conn, 500)
    add_hold(conn, 50, 0.09, 0.8)
    conn.execute("UPDATE holds SET app='secretproject.exe'")
    conn.commit()
    flags.scan_moments(conn, now_ns=DAY0)
    conn.execute("INSERT INTO app_questions (app) VALUES ('unknowngame.exe')")
    conn.commit()
    times = (50, 150, 250, 350, 450)
    before = [context.Timeline(conn, classifier(conn)).kind_at(DAY0 + t * S) for t in times]
    assert before == ["normal", "game", "creative", "game", "normal"]

    context.remove_names(conn, context.name_mask({}, set()))
    after = context.Timeline(conn, classifier(conn))                       # not a stale cached copy
    # The unrecognised game was a guess from its name's history; it's still left out (mouse taken over).
    assert [after.kind_at(DAY0 + t * S) for t in times] == ["normal", "game", "creative", "captured", "normal"]
    tables = [r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")]
    dump = str([conn.execute(f"SELECT * FROM {t}").fetchall() for t in tables]).lower()
    assert "(other app)" in dump and "steam" not in dump
    for name in ("secretproject", "mygame", "krita", "unknowngame", "chrome"):
        assert name not in dump                                           # nowhere in the database
    assert context.update_questions(conn, classifier(conn)) == []          # never asks "is (other app) a game?"
    assert conn.execute("SELECT details_json FROM flags").fetchone()[0].count("(other app)") == 1


def test_recorder_never_queues_a_name_when_names_are_off(monkeypatch):
    import capture_common as CC
    apps = iter([("secretproject.exe", "C:/x/secretproject.exe"), ("mygame.exe", "C:/steamapps/common/g/mygame.exe"),
                 ("chrome.exe", "C:/chrome.exe"), ("firefox.exe", "C:/firefox.exe")])

    class Fake(CC.CaptureBase):
        def foreground(self):
            try:
                return next(apps)
            except StopIteration:
                self._stop.set()
                return "firefox.exe", "C:/firefox.exe"

        def window_flags(self):
            return {"fullscreen": False, "hidden": False, "clipped": False}

    monkeypatch.setattr(CC, "WINDOW_STATE_INTERVAL_S", 0.001)
    cap, seen = Fake(":memory:", mask=context.name_mask({}, set())), []
    cap.context = lambda kind, value: seen.append((kind, value))
    cap._sample_windows()
    assert cap.last_error is None
    assert [v for k, v in seen if k == "foreground_app"] == ["(other app)", "(game)", "(everyday app)"]
    assert ".exe" not in str(seen) and "steam" not in str(seen)


def test_clicks_and_typing_made_by_programs_are_left_out(tmp_path):
    conn = make_db(tmp_path)
    conn.execute("INSERT INTO devices (id, name) VALUES (50, '<no device handle>'), (51, 'a real keyboard')")
    session_until(conn, 3600)
    for i in range(60):
        t = DAY0 + i * S
        conn.executemany("INSERT INTO clicks (session_id, device_id, wall_ns, button, hold_ms) VALUES (1,?,?,'left',?)",
                         [(50, t, 0.3), (50, t, 120.0), (51, t, 9.0)])
        conn.executemany("INSERT INTO key_events VALUES (1,?,?,?,NULL,0)", [(i * S, 50, 80.0), (i * S, 51, 95.0)])
    conn.commit()
    cells = B.load_cells(conn)
    got = {(r.metric, r.device_id): r.value for r in cells.itertuples()}
    assert got[("click_hold", 50)] == 120.0          # touchpad taps have no device either: they stay
    assert ("click_hold", 51) not in got             # only impossible 9 ms clicks
    assert got[("key_hold", 51)] == 95.0 and ("key_hold", 50) not in got


def test_one_freak_day_is_not_a_sustained_change():
    import datetime

    import pandas as pd
    def alarms(freak_days):
        days = [datetime.date(2026, 1, 1) + datetime.timedelta(days=i) for i in range(60)]
        noise = np.random.default_rng(0).normal(110, 3, 60)
        noise[40:40 + freak_days] = 1800.0                        # a program holding the button down
        cells = pd.DataFrame({"metric": "click_hold", "device_id": 1, "day": days, "block": 2, "value": noise, "n": 50})
        return int(B.evaluate(cells)["alarm"].sum())
    assert alarms(1) == 0 and alarms(2) == 0
    assert alarms(5) > 0                                          # but one that lasts is still caught

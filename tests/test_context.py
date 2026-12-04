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

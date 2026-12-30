"""What kind of program you were using, so games and the like don't confuse the analysis.

Games (flicks, aim corrections, rhythm-game streams, fidgeting while spectating), drawing apps
(deliberate scribbles) and remote desktops / virtual machines (input relayed somewhere else) all
move the mouse in ways that have nothing to do with ordinary pointing. Time spent in them is
recorded as usual but labelled, so it is:
  - never flagged as a possible tremor,
  - kept out of your everyday trends and normal ranges,
  - and, for games, analysed separately (see baseline.py, the 'game' metrics).

Each app gets one of the KINDS. Some are just more precise names for everyday use (chat, video,
game launchers: their menus are ordinary pointing) and are analysed as usual; the rest are left
out. Every kind is decided in this order:
  1. your own answer (Settings > Apps, or the "Is this a game?" question),
  2. built-in lists of well-known apps,
  3. Windows' own game list (Game Bar's GameConfigStore) or a game store's install folder,
  4. otherwise a small model: P(game) from how the app is used (full screen, mouse captured,
     cursor hidden). At P >= ASK_P the app is treated as a game for now, and you're asked to
     confirm. The model starts from sensible weights and learns from your answers.
On top of that, any stretch where a program has taken over the mouse (it moves but the cursor
doesn't) is left out of everyday analysis whatever the app, e.g. a browser game, and so is
everything while "Gaming mode" is switched on from the tray.
"""

import json
import math
import time

import numpy as np

KINDS = ("normal", "chat", "media", "launcher", "game", "creative", "remote", "ignore")
KIND_LABEL = {
    "normal": "Everyday app", "chat": "Chat / calls", "media": "Video / music",
    "launcher": "Game launcher / companion", "game": "Game", "creative": "Drawing / design",
    "remote": "Remote control / mouse sharing", "ignore": "Leave out (other reason)",
    "captured": "Mouse taken over by a program",
}
KIND_HINT = {
    "normal": "browsers, documents, coding, settings",
    "chat": "WhatsApp, Discord, Teams, Zoom",
    "media": "YouTube apps, Netflix, Spotify, video players",
    "launcher": "Steam, Overwolf, Epic, Battle.net; their menus are ordinary pointing",
    "game": "anything you play",
    "creative": "drawing, painting, photo and video editing, 3D",
    "remote": "remote desktop, virtual machines, Mouse Without Borders, Synergy",
    "ignore": "anything else whose mouse use you don't want counted",
}
ANALYSED = frozenset({"normal", "chat", "media", "launcher"})      # ordinary pointing: analysed as usual
LEFT_OUT_LABEL = {"game": "games", "creative": "drawing apps", "remote": "remote control",
                  "captured": "mouse taken over", "ignore": "apps you left out"}


def timeline_kind(kind):
    """What a kind means for the analysis: 'normal' (analysed) or the reason it's left out."""
    return "normal" if kind in ANALYSED else kind

# Built-in lists: apps whose kind is clear without asking.
CHAT_APPS = {
    "whatsapp.exe", "whatsapp.root.exe", "discord.exe", "discordptb.exe", "discordcanary.exe", "teams.exe",
    "ms-teams.exe", "slack.exe", "telegram.exe", "signal.exe", "zoom.exe", "skype.exe", "messenger.exe",
    "element.exe", "webex.exe", "ciscocollabhost.exe",
}
MEDIA_APPS = {
    "vlc.exe", "spotify.exe", "mpc-hc64.exe", "mpc-hc.exe", "mpc-be64.exe", "potplayermini64.exe", "mpv.exe",
    "wmplayer.exe", "video.ui.exe", "music.ui.exe", "microsoft.media.player.exe", "itunes.exe",
    "applemusic.exe", "plex.exe", "kodi.exe", "stremio.exe", "netflix.exe", "primevideo.exe",
}
LAUNCHER_APPS = {
    "steam.exe", "steamwebhelper.exe", "epicgameslauncher.exe", "battle.net.exe", "riotclientux.exe",
    "riotclientservices.exe", "galaxyclient.exe", "eadesktop.exe", "origin.exe", "ubisoftconnect.exe", "upc.exe",
    "overwolf.exe", "overwolfbrowser.exe", "xboxpcapp.exe", "gamebar.exe", "medal.exe", "playnite.desktopapp.exe",
    "playnite.fullscreenapp.exe", "curseforge.exe", "minecraftlauncher.exe", "prismlauncher.exe",
    "nvidia app.exe", "geforceexperience.exe", "amdsoftware.exe", "rockstarlauncher.exe",
}
NORMAL_APPS = {
    "chrome.exe", "msedge.exe", "firefox.exe", "opera.exe", "brave.exe", "vivaldi.exe", "iexplore.exe",
    "explorer.exe", "searchhost.exe", "startmenuexperiencehost.exe", "shellexperiencehost.exe",
    "applicationframehost.exe", "lockapp.exe", "textinputhost.exe", "systemsettings.exe",
    "winword.exe", "excel.exe", "powerpnt.exe", "outlook.exe", "onenote.exe", "olk.exe", "acrobat.exe",
    "acrord32.exe", "notepad.exe", "notepad++.exe", "wordpad.exe", "code.exe", "devenv.exe", "pycharm64.exe",
    "idea64.exe", "windowsterminal.exe", "cmd.exe", "powershell.exe", "pwsh.exe",
    "obs64.exe", "taskmgr.exe", "mmc.exe", "motorsense.exe", "powertoys.exe", "powertoys.settings.exe",
    "python.exe", "pythonw.exe", "claude.exe", "notion.exe", "obsidian.exe",
}
CREATIVE_APPS = {
    "mspaint.exe", "photoshop.exe", "illustrator.exe", "krita.exe", "clipstudiopaint.exe", "paintdotnet.exe",
    "aseprite.exe", "inkscape.exe", "blender.exe", "sai.exe", "sai2.exe", "firealpaca.exe",
    "medibangpaintpro.exe", "figma.exe", "designer.exe", "photo.exe", "sketchbook.exe", "artrage.exe",
    "xournalpp.exe", "rebelle.exe", "gimp.exe", "gimp-2.10.exe", "gimp-3.0.exe", "afterfx.exe", "resolve.exe",
}
REMOTE_APPS = {
    "mstsc.exe", "msrdc.exe", "vmconnect.exe", "virtualboxvm.exe", "vmware-vmx.exe", "vmware.exe",
    "vmplayer.exe", "parsecd.exe", "moonlight.exe", "anydesk.exe", "teamviewer.exe", "rustdesk.exe",
    "remoting_desktop.exe", "windowsapp.exe",
    # mouse / keyboard sharing between computers
    "powertoys.mousewithoutborders.exe", "powertoys.mousewithoutbordershelper.exe", "mousewithoutborders.exe",
    "synergy.exe", "synergys.exe", "synergy-core.exe", "deskflow.exe", "barrier.exe", "barriers.exe",
    "inputleap.exe", "input-leap.exe", "sharemouse.exe",
}
CLOUD_GAMING_APPS = {"geforcenow.exe", "boosteroid.exe", "shadow.exe"}    # remote, but they're games

# With "Remember program names" off (Settings), the recorder stores one of these instead of the name:
# enough to leave games and drawing out, without a record of which programs you use.
MASKED_KIND = {"(game)": "game", "(drawing app)": "creative", "(remote control)": "remote",
               "(left-out app)": "ignore", "(everyday app)": "normal", "(other app)": "normal"}
MASKED_NAME = {"game": "(game)", "creative": "(drawing app)", "remote": "(remote control)",
               "ignore": "(left-out app)"}

# Window-type model: P(game) = sigmoid(w . [1, fullscreen share, mouse captured, cursor hidden share]).
FEATURE_NAMES = ("bias", "fullscreen", "captured", "hidden")
PRIOR_W = np.array([-3.0, 2.5, 4.5, 1.5])
PRIOR_STRENGTH = 2.0       # how firmly the starting weights hold against your answers
ASK_P = 0.5                # from here an unconfirmed app is treated as a game and you're asked
MIN_ASK_SECONDS = 300      # ...once you've used it for 5 minutes
CAPTURED_SATURATE_S = 60   # a minute of captured mouse counts as fully "captured"
HISTORY_DAYS = 30


def ensure_schema(conn):
    conn.executescript("""
    CREATE TABLE IF NOT EXISTS app_labels (
        app        TEXT PRIMARY KEY,
        kind       TEXT NOT NULL,        -- one of KINDS
        updated_ns INTEGER
    );
    CREATE TABLE IF NOT EXISTS app_questions (
        app          TEXT PRIMARY KEY,
        created_ns   INTEGER,
        notified     INTEGER DEFAULT 0,
        snooze_until INTEGER DEFAULT 0,
        p_game       REAL
    );
    """)


def windows_game_list():
    """Executable names Windows' Game Bar has recognised as games on this PC."""
    import os
    import sys
    names = set()
    if sys.platform != "win32":
        return names                     # no Game Bar list; store folders and the model still apply
    import winreg
    try:
        root = winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"System\GameConfigStore\Children")
    except OSError:
        return names
    with root:
        i = 0
        while True:
            try:
                sub = winreg.EnumKey(root, i)
            except OSError:
                break
            i += 1
            try:
                with winreg.OpenKey(root, sub) as k:
                    path, _ = winreg.QueryValueEx(k, "MatchedExeFullPath")
                    if path:
                        names.add(os.path.basename(path).lower())
            except OSError:
                continue
    return names


def labels(conn):
    ensure_schema(conn)
    return dict(conn.execute("SELECT app, kind FROM app_labels"))


def known_kind(app, user, games):
    """(kind, source) from your answers, the built-in lists or Windows' game list, else (None, None)."""
    if app in user:
        return user[app], "you"
    if app in MASKED_KIND:
        return MASKED_KIND[app], "built-in"
    for kind, apps in (("game", CLOUD_GAMING_APPS), ("remote", REMOTE_APPS), ("creative", CREATIVE_APPS),
                       ("chat", CHAT_APPS), ("media", MEDIA_APPS), ("launcher", LAUNCHER_APPS),
                       ("normal", NORMAL_APPS)):
        if app in apps:
            return kind, "built-in"
    if app in games:
        return "game", "windows"
    return None, None


def name_mask(user, games):
    """A function (app, store) -> the category stored instead of the app's name."""
    user, games = dict(user), frozenset(games)

    def mask(app, store=None):
        if not app or app == "unknown" or app in MASKED_KIND:
            return app
        kind = known_kind(app.lower(), user, games)[0] or ("game" if store else None)
        return "(other app)" if kind is None else MASKED_NAME.get(kind, "(everyday app)")
    return mask


def remove_names(conn, mask):
    """Replace every program name already stored with its category. Your own answers on the Apps page
    are kept, so those apps are still recognised."""
    ensure_schema(conn)
    conn.execute("PRAGMA secure_delete=ON")                  # overwrite, don't just unlink
    stores = {}
    states = conn.execute("SELECT rowid, value FROM context_events WHERE kind='window_state'").fetchall()
    parsed = []
    for rowid, value in states:
        try:
            state = json.loads(value)
        except ValueError:
            state = {}
        parsed.append((rowid, state))
        if state.get("store"):
            stores[state.get("app")] = state["store"]
    conn.executemany("UPDATE context_events SET value=? WHERE rowid=?", [
        (json.dumps({**st, "app": mask(st.get("app"), stores.get(st.get("app"))), "store": None}, sort_keys=True), i)
        for i, st in parsed])

    def replace(table, column, where=""):
        for (app,) in conn.execute(f"SELECT DISTINCT {column} FROM {table} {where}").fetchall():
            new = mask(app, stores.get(app))
            if new != app:
                conn.execute(f"UPDATE {table} SET {column}=? {where or 'WHERE 1'} AND {column}=?", (new, app))
    replace("context_events", "value", "WHERE kind='foreground_app'")
    tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    for table in ("movements", "holds", "clicks"):
        if table in tables:
            replace(table, "app")
    if "flags" in tables:
        for fid, details in conn.execute("SELECT id, details_json FROM flags WHERE details_json LIKE '%\"app\"%'"
                                         ).fetchall():
            d = json.loads(details)
            d["app"] = mask(d.get("app"), stores.get(d.get("app")))
            conn.execute("UPDATE flags SET details_json=? WHERE id=?", (json.dumps(d), fid))
    conn.execute("DELETE FROM app_questions")
    conn.execute("INSERT OR REPLACE INTO meta VALUES ('names_removed', ?)", (str(time.time_ns()),))
    conn.commit()
    _SEGMENT_CACHE.clear()


def set_label(conn, app, kind):
    """Your answer for an app; kind=None goes back to automatic."""
    ensure_schema(conn)
    if kind is None:
        conn.execute("DELETE FROM app_labels WHERE app=?", (app,))
    else:
        if kind not in KINDS:
            raise ValueError(kind)
        conn.execute("INSERT OR REPLACE INTO app_labels VALUES (?, ?, ?)", (app, kind, time.time_ns()))
    conn.execute("DELETE FROM app_questions WHERE app=?", (app,))
    conn.commit()


def snooze(conn, app, hours=24):
    conn.execute("UPDATE app_questions SET snooze_until=? WHERE app=?",
                 (time.time_ns() + int(hours * 3600e9), app))
    conn.commit()


# --------------------------------------------------------------------------
# Timeline: what was in front, and how it was used, at every moment
# --------------------------------------------------------------------------

_SEGMENT_CACHE = {}


def _segments(conn, since_ns=None):
    """[(start_ns, end_ns, app, state dict, gaming_mode)] in wall-clock time, from context events.

    Cached until new events or sessions arrive (the history only grows); the open end of the
    session that is still recording is brought up to now on every call.
    """
    if since_ns is None:
        key = (tuple(conn.execute("PRAGMA database_list").fetchone()[2:3]),
               tuple(conn.execute("SELECT COUNT(*), MAX(rowid) FROM context_events").fetchone()),
               tuple(conn.execute("SELECT COUNT(*), MAX(id), MAX(end_wall_ns) FROM sessions").fetchone()),
               conn.execute("SELECT MAX(value) FROM meta WHERE key='names_removed'").fetchone()[0])
        cached = _SEGMENT_CACHE.get(key[0])
        if cached and cached[0] == key:
            segs = list(cached[1])
            if segs:
                a, b, app, state, gaming = segs[-1]
                segs[-1] = (a, max(b, time.time_ns()), app, state, gaming)
            return segs
        segs = _compute_segments(conn)
        _SEGMENT_CACHE[key[0]] = (key, segs)
        return list(segs)
    return _compute_segments(conn, since_ns)


def _compute_segments(conn, since_ns=None):
    out = []
    sessions = conn.execute("SELECT id, start_wall_ns, end_wall_ns FROM sessions ORDER BY id").fetchall()
    now = time.time_ns()
    for sid, s0, s1 in sessions:
        end_of_session = max(s1 or s0, s0)
        if since_ns and end_of_session < since_ns and sid != sessions[-1][0]:
            continue
        events = conn.execute("SELECT t_ns, kind, value FROM context_events WHERE session_id=? AND kind IN"
                              " ('foreground_app', 'window_state', 'gaming_mode') ORDER BY t_ns, rowid",
                              (sid,)).fetchall()
        if sid == sessions[-1][0]:
            end_of_session = max(end_of_session, now)     # still running
        app, state, gaming, t_prev = None, {}, False, s0
        for t_rel, kind, value in events:
            t = s0 + t_rel
            if t > t_prev and app is not None:
                out.append((t_prev, t, app, state, gaming))
            t_prev = max(t_prev, t)
            if kind == "foreground_app":
                if value != app:
                    state = {}
                app = value
            elif kind == "window_state":
                try:
                    state = json.loads(value)
                except ValueError:
                    state = {}
                app = state.get("app") or app
            elif kind == "gaming_mode":
                gaming = value == "on"
        if app is not None and end_of_session > t_prev:
            out.append((t_prev, end_of_session, app, state, gaming))
    return out


def app_features(segments, since_ns=None):
    """Per app: seconds used, and the shares used full screen / with the mouse captured / cursor hidden."""
    stats = {}
    for a, b, app, state, _ in segments:
        if since_ns and b < since_ns:
            continue
        s = stats.setdefault(app, {"seconds": 0.0, "fullscreen": 0.0, "captured_s": 0.0, "hidden": 0.0,
                                   "store": None})
        dur = (b - a) / 1e9
        s["seconds"] += dur
        s["fullscreen"] += dur * bool(state.get("fullscreen"))
        s["captured_s"] += dur * bool(state.get("captured"))
        s["hidden"] += dur * bool(state.get("hidden"))
        s["store"] = s["store"] or state.get("store")
    for s in stats.values():
        if s["seconds"] > 0:
            s["fullscreen"] /= s["seconds"]
            s["hidden"] /= s["seconds"]
    return stats


def feature_vector(s):
    return np.array([1.0, s["fullscreen"], min(1.0, s["captured_s"] / CAPTURED_SATURATE_S), s["hidden"]])


def train(stats, user_labels):
    """Window-type model weights: the prior, nudged by your game / not-a-game answers (MAP logistic)."""
    X, y = [], []
    for app, kind in user_labels.items():
        if app in stats and stats[app]["seconds"] > 0 and (kind == "game" or kind in ANALYSED):
            X.append(feature_vector(stats[app]))
            y.append(1.0 if kind == "game" else 0.0)
    w = PRIOR_W.copy()
    if not X:
        return w
    X, y = np.array(X), np.array(y)
    for _ in range(50):                                  # Newton steps on log-loss + prior penalty
        p = 1 / (1 + np.exp(-X @ w))
        grad = X.T @ (p - y) + PRIOR_STRENGTH * (w - PRIOR_W)
        H = (X.T * (p * (1 - p))) @ X + PRIOR_STRENGTH * np.eye(len(w))
        step = np.linalg.solve(H, grad)
        w -= step
        if np.abs(step).max() < 1e-6:
            break
    return w


def p_game(s, w):
    return float(1 / (1 + math.exp(-float(feature_vector(s) @ w))))


class Classifier:
    """Decides each app's kind, and says where the decision came from."""

    def __init__(self, conn, segments=None, game_list=None):
        ensure_schema(conn)
        self.user = labels(conn)
        self.game_list = windows_game_list() if game_list is None else game_list
        since = time.time_ns() - HISTORY_DAYS * 86400 * 10**9
        self.segments = _segments(conn) if segments is None else segments
        self.stats = app_features(self.segments, since)
        self.weights = train(app_features(self.segments), self.user)

    def decide(self, app):
        """(kind, source, p_game or None). source: you | built-in | windows | store | guess."""
        app = (app or "").lower()
        kind, source = known_kind(app, self.user, self.game_list)
        if kind:
            return kind, source, None
        s = self.stats.get(app)
        if s and s["store"]:
            return "game", "store", None
        if not s:
            return "normal", "guess", None
        p = p_game(s, self.weights)
        return ("game" if p >= ASK_P else "normal"), "guess", p


class Timeline:
    """Kind of use at any moment: 'normal' (analysed), or why it's left out: 'game', 'creative',
    'remote', 'ignore' or 'captured'."""

    def __init__(self, conn, classifier=None):
        self.classifier = classifier or Classifier(conn)
        starts, ends, kinds = [], [], []
        decided = {}
        for a, b, app, state, gaming in self.classifier.segments:
            if app not in decided:
                decided[app] = timeline_kind(self.classifier.decide(app)[0])
            kind = decided[app]
            if gaming:
                kind = "game"
            elif kind == "normal" and state.get("captured"):
                kind = "captured"
            starts.append(a)
            ends.append(b)
            kinds.append(kind)
        order = np.argsort(starts, kind="stable")
        self.starts = np.array(starts, dtype=np.int64)[order]
        self.ends = np.array(ends, dtype=np.int64)[order]
        self.kinds = np.array(kinds, dtype=object)[order] if kinds else np.array([], dtype=object)

    def kind_at(self, t_ns):
        """Kinds for one time or an array of times (wall-clock ns). Unknown times count as 'normal'."""
        t = np.atleast_1d(np.asarray(t_ns, dtype=np.int64))
        out = np.full(len(t), "normal", dtype=object)
        if len(self.starts):
            i = np.searchsorted(self.starts, t, side="right") - 1
            ok = (i >= 0) & (t < self.ends[np.clip(i, 0, None)])
            out[ok] = self.kinds[i[ok]]
        return out if np.ndim(t_ns) else out[0]

    def excluded_seconds(self, since_ns, until_ns=None):
        """Seconds of each non-everyday kind between since and until (for the Overview)."""
        until_ns = until_ns or time.time_ns()
        totals = {}
        for a, b, k in zip(self.starts, self.ends, self.kinds):
            if k == "normal":
                continue
            overlap = min(b, until_ns) - max(a, since_ns)
            if overlap > 0:
                totals[k] = totals.get(k, 0) + overlap / 1e9
        return totals


# --------------------------------------------------------------------------
# "Is this a game?" questions
# --------------------------------------------------------------------------

def update_questions(conn, classifier):
    """Create questions for apps the model thinks are games but nobody has confirmed.

    Returns apps with a new question that hasn't been notified yet (marks them notified).
    """
    ensure_schema(conn)
    now = time.time_ns()
    for app, s in classifier.stats.items():
        kind, source, p = classifier.decide(app)
        if source == "guess" and p is not None and p >= ASK_P and s["seconds"] >= MIN_ASK_SECONDS:
            conn.execute("INSERT OR IGNORE INTO app_questions (app, created_ns, p_game) VALUES (?, ?, ?)",
                         (app, now, p))
            conn.execute("UPDATE app_questions SET p_game=? WHERE app=?", (p, app))
    rows = [r[0] for r in conn.execute("SELECT app FROM app_questions WHERE notified=0 AND snooze_until<=?", (now,))]
    conn.execute("UPDATE app_questions SET notified=1 WHERE notified=0 AND snooze_until<=?", (now,))
    conn.commit()
    return rows


def open_questions(conn):
    """[(app, p_game)] waiting for your answer, not snoozed."""
    ensure_schema(conn)
    return conn.execute("SELECT app, p_game FROM app_questions WHERE snooze_until<=? ORDER BY created_ns",
                        (time.time_ns(),)).fetchall()


def app_overview(classifier):
    """For Settings > Apps: [(app, hours in the last 30 days, kind, source, p_game)], most used first."""
    rows = []
    for app, s in classifier.stats.items():
        if not app or app == "unknown" or s["seconds"] < 60:
            continue
        kind, source, p = classifier.decide(app)
        rows.append((app, s["seconds"] / 3600, kind, source, p))
    for app, kind in classifier.user.items():                 # answered apps not used recently
        if app not in classifier.stats:
            rows.append((app, 0.0, kind, "you", None))
    return sorted(rows, key=lambda r: -r[1])

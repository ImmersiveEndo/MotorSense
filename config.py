"""App-wide paths, settings and start-at-login registration (Windows Run key; on macOS and Linux
a LaunchAgent / XDG autostart entry, see system.py)."""

import json
import os
import sys

APP_NAME = "MotorSense"
APP_VERSION = "0.5.6"

FROZEN = getattr(sys, "frozen", False)          # True when running as the PyInstaller .exe
BASE_DIR = os.path.dirname(os.path.abspath(__file__))


def data_dir():
    """The installed app keeps data in %LOCALAPPDATA% (macOS: ~/Library/Application Support, Linux:
    $XDG_DATA_HOME); running from source keeps it in ./data. MOTORSENSE_DATA_DIR overrides both
    (the build's self-test uses an empty folder, so it never touches or waits on your own data)."""
    if os.environ.get("MOTORSENSE_DATA_DIR"):
        path = os.environ["MOTORSENSE_DATA_DIR"]
    elif FROZEN:
        if sys.platform == "win32":
            root = os.environ.get("LOCALAPPDATA") or os.path.expanduser("~")
        elif sys.platform == "darwin":
            root = os.path.expanduser("~/Library/Application Support")
        else:
            root = os.environ.get("XDG_DATA_HOME") or os.path.expanduser("~/.local/share")
        path = os.path.join(root, APP_NAME)
    else:
        path = os.path.join(BASE_DIR, "data")
    os.makedirs(path, exist_ok=True)
    return path


DATA_DIR = data_dir()
DB_PATH = os.path.join(DATA_DIR, "mouse.db")
LOG_PATH = os.path.join(DATA_DIR, "motorsense.log")
SETTINGS_PATH = os.path.join(DATA_DIR, "settings.json")

DEFAULT_SETTINGS = {
    "first_run_done": False,
    "notifications": True,
    "notify_uncertain": True,   # also notify for 'uncertain' tremor moments, not just 'likely' ones
    "flag_movement": False,     # flag tremor while moving too (mostly false alarms; still measured for trends)
    "max_flags_per_day": 12,    # 'uncertain' tremor flags a day at most ('likely' ones are always added)
    "raw_retention_days": 30,   # raw input is deleted after this (measurements: see maintenance.py)
    # Appearance (see themes.py)
    "theme": "system",          # system | light | dark | high_contrast
    "text_size": "normal",      # normal | large | extra_large
    "font": "Segoe UI",
    "autoplay": True,           # flag replays start playing by themselves
    "app_names": True,          # store program names (chrome.exe); off = only a category such as "(game)"
    "keystroke_timing": None,   # None = not asked yet; True/False = the user's choice
    # Start with Windows: on unless the user turns it off. None = work it out from older versions.
    "start_with_windows": None,
}


def load_settings():
    settings = dict(DEFAULT_SETTINGS)
    try:
        with open(SETTINGS_PATH, encoding="utf-8") as f:
            settings.update(json.load(f))
    except (OSError, ValueError):
        pass
    return settings


def save_settings(settings):
    tmp = SETTINGS_PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(settings, f, indent=2)
    os.replace(tmp, SETTINGS_PATH)


# ---- start with Windows (HKCU Run key: shows up in Task Manager > Startup apps)

_RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"


WINDOWS = sys.platform == "win32"


def startup_command():
    """What start-at-login runs: a command line on Windows, an argv list elsewhere."""
    if FROZEN:
        return f'"{sys.executable}"' if WINDOWS else [sys.executable]
    if not WINDOWS:
        return [sys.executable, os.path.join(BASE_DIR, "app.py")]
    pythonw = os.path.join(os.path.dirname(sys.executable), "pythonw.exe")
    exe = pythonw if os.path.exists(pythonw) else sys.executable
    return f'"{exe}" "{os.path.join(BASE_DIR, "app.py")}"'


def _registered_command():
    if not WINDOWS:
        import system
        return system.autostart_command()
    import winreg
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, _RUN_KEY) as key:
            value, _ = winreg.QueryValueEx(key, APP_NAME)
            return value or None
    except OSError:
        return None


def is_startup_enabled():
    return _registered_command() is not None


_APPROVED_KEY = r"Software\Microsoft\Windows\CurrentVersion\Explorer\StartupApproved\Run"


def startup_disabled_in_windows():
    """True if the user switched MotorSense off in Task Manager > Startup apps (or Settings > Apps > Startup).

    Windows keeps the Run entry but marks it disabled here; an odd first byte means disabled.
    """
    if not WINDOWS:
        return False
    import winreg
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, _APPROVED_KEY) as key:
            value, _ = winreg.QueryValueEx(key, APP_NAME)
            return bool(value) and value[0] % 2 == 1
    except OSError:
        return False


def _clear_windows_disable():
    if not WINDOWS:
        return
    import winreg
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, _APPROVED_KEY, 0, winreg.KEY_SET_VALUE) as key:
            winreg.DeleteValue(key, APP_NAME)
    except OSError:
        pass


def sync_startup(settings):
    """Make the Run entry match the 'start_with_windows' setting. Returns True if it changed anything.

    Start-up is on by default, so people who install MotorSense and forget about it are still
    covered. Running from source never registers itself (that's a development checkout).
    Older versions asked on first run: someone who answered No there is kept at No.
    """
    if settings.get("start_with_windows") is None:
        settings["start_with_windows"] = is_startup_enabled() if settings.get("first_run_done") else True
        save_settings(settings)
    if not FROZEN:
        return False
    want = bool(settings["start_with_windows"])
    current = _registered_command()
    if want and current != startup_command():
        set_startup(True)
        return True
    if not want and current is not None:
        set_startup(False)
        return True
    return False


def set_startup(enabled):
    if not WINDOWS:
        import system
        system.set_autostart(startup_command() if enabled else None)
        return
    import winreg
    with winreg.OpenKey(winreg.HKEY_CURRENT_USER, _RUN_KEY, 0, winreg.KEY_SET_VALUE) as key:
        if enabled:
            winreg.SetValueEx(key, APP_NAME, 0, winreg.REG_SZ, startup_command())
            _clear_windows_disable()       # an explicit "on" also undoes a Task Manager "disable"
        else:
            try:
                winreg.DeleteValue(key, APP_NAME)
            except FileNotFoundError:
                pass

"""The few things that differ between Windows, macOS and Linux outside input capture.

Opening files and folders, message boxes, dark mode, the visible screen area and
start-at-login. Input capture is the big platform-specific part and lives in
capture.py (Windows); see README > "macOS and Linux" for the plan for the others.
"""

import os
import subprocess
import sys

IS_WINDOWS = sys.platform == "win32"
IS_MAC = sys.platform == "darwin"
IS_LINUX = sys.platform.startswith("linux")
OS_NAME = "Windows" if IS_WINDOWS else "macOS" if IS_MAC else "Linux"


def open_path(path):
    """Open a file or folder with the system's default app."""
    if IS_WINDOWS:
        os.startfile(path)
    else:
        subprocess.Popen(["open" if IS_MAC else "xdg-open", path], stdout=subprocess.DEVNULL,
                         stderr=subprocess.DEVNULL)


def message_box(text, title, flags=0x40):
    """A simple information box that works before any window exists."""
    if IS_WINDOWS:
        import ctypes
        ctypes.windll.user32.MessageBoxW(None, text, title, flags)
        return
    import tkinter as tk
    from tkinter import messagebox
    root = tk.Tk()
    root.withdraw()
    messagebox.showinfo(title, text, parent=root)
    root.destroy()


QUNS_NAMES = {1: "the screen is locked", 2: "a full-screen app is open", 3: "a full-screen game is running",
              4: "presentation mode is on", 6: "Windows is in its first hour after setup",
              7: "a full-screen app is open"}


def notifications_held_back():
    """Why Windows would hide a notification banner right now (None if it would show it).

    While a full-screen app (a video, a game, a presentation) has the screen, Windows sends
    notifications straight to the notification centre without showing them.
    """
    if not IS_WINDOWS:
        return None
    try:
        import ctypes
        state = ctypes.c_int()
        if ctypes.windll.shell32.SHQueryUserNotificationState(ctypes.byref(state)) != 0:
            return None
        return QUNS_NAMES.get(state.value)       # 5 = QUNS_ACCEPTS_NOTIFICATIONS
    except Exception:
        return None


def virtual_screen(widget):
    """(x, y, width, height) of the area covered by all monitors."""
    if IS_WINDOWS:
        import ctypes
        u = ctypes.windll.user32
        return tuple(u.GetSystemMetrics(i) for i in (76, 77, 78, 79))   # SM_XVIRTUALSCREEN ...
    return 0, 0, widget.winfo_vrootwidth() or widget.winfo_screenwidth(), \
        widget.winfo_vrootheight() or widget.winfo_screenheight()


def dark_mode():
    """Whether macOS / GNOME / KDE is set to a dark appearance (Windows: see themes.py)."""
    try:
        if IS_MAC:
            out = subprocess.run(["defaults", "read", "-g", "AppleInterfaceStyle"], capture_output=True,
                                 text=True, timeout=2)
            return out.stdout.strip().lower() == "dark"
        if IS_LINUX:
            out = subprocess.run(["gsettings", "get", "org.gnome.desktop.interface", "color-scheme"],
                                 capture_output=True, text=True, timeout=2)
            if "dark" in out.stdout:
                return True
            return "dark" in os.environ.get("GTK_THEME", "").lower()
    except (OSError, subprocess.SubprocessError):
        pass
    return False


# ---- start at login on macOS (a LaunchAgent) and Linux (an XDG autostart entry)

LABEL = "com.motorsense.app"


def autostart_path():
    if IS_MAC:
        return os.path.expanduser(f"~/Library/LaunchAgents/{LABEL}.plist")
    config_home = os.environ.get("XDG_CONFIG_HOME") or os.path.expanduser("~/.config")
    return os.path.join(config_home, "autostart", "motorsense.desktop")


def autostart_file(argv):
    """Contents of the start-at-login file that runs argv (a list)."""
    if IS_MAC:
        from xml.sax.saxutils import escape
        args = "".join(f"\n        <string>{escape(a)}</string>" for a in argv)
        return f"""<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
    <key>Label</key>
    <string>{LABEL}</string>
    <key>ProgramArguments</key>
    <array>{args}
    </array>
    <key>RunAtLoad</key>
    <true/>
</dict>
</plist>
"""
    import shlex
    return ("[Desktop Entry]\nType=Application\nName=MotorSense\n"
            f"Exec={' '.join(shlex.quote(a) for a in argv)}\n"
            "X-GNOME-Autostart-enabled=true\nNoDisplay=false\n")


def autostart_command():
    """argv in the start-at-login file, or None if there isn't one."""
    try:
        with open(autostart_path(), encoding="utf-8") as f:
            text = f.read()
    except OSError:
        return None
    if IS_MAC:
        import re
        from xml.sax.saxutils import unescape
        block = re.search(r"<array>(.*?)</array>", text, re.S)
        return [unescape(a) for a in re.findall(r"<string>(.*?)</string>", block.group(1))] if block else []
    import shlex
    for line in text.splitlines():
        if line.startswith("Exec="):
            return shlex.split(line[5:])
    return []


def set_autostart(argv):
    """Write (argv) or remove (None) the start-at-login file."""
    path = autostart_path()
    if argv is None:
        try:
            os.remove(path)
        except FileNotFoundError:
            pass
        return
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(autostart_file(argv))
    os.replace(tmp, path)


# ---- which recorder, one copy at a time, notifications ---------------------

def capture_class():
    """The input recorder for this platform."""
    if IS_WINDOWS:
        from capture import Capture
    elif IS_MAC:
        from capture_mac import Capture
    else:
        from capture_linux import Capture
    return Capture


_lock_file = None


def acquire_single_instance(data_dir, app_name):
    """True if this is the only copy running (Windows: a named mutex; elsewhere: a locked file)."""
    global _lock_file
    if IS_WINDOWS:
        import ctypes
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.CreateMutexW.restype = ctypes.c_void_p
        _lock_file = kernel32.CreateMutexW(None, False, f"Local\\{app_name}-single-instance")
        return ctypes.get_last_error() != 183          # ERROR_ALREADY_EXISTS
    import fcntl
    os.makedirs(data_dir, exist_ok=True)
    _lock_file = open(os.path.join(data_dir, "instance.lock"), "w")
    try:
        fcntl.flock(_lock_file, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        return False
    return True


def notify(title, body):
    """A desktop notification on macOS / Linux. Raises if there's no way to show one."""
    if IS_MAC:
        def q(s):
            return '"' + s.replace("\\", "\\\\").replace('"', '\\"') + '"'
        subprocess.run(["osascript", "-e", f"display notification {q(body)} with title {q(title)}"],
                       check=True, timeout=10, capture_output=True)
    elif IS_LINUX:
        subprocess.run(["notify-send", "--app-name=MotorSense", title, body], check=True, timeout=10,
                       capture_output=True)
    else:
        raise RuntimeError("use notifier.py on Windows")

"""Windows notifications that actually stay where you can find them.

The tray library's notify() uses the old balloon API. Windows 10/11 shows those as banner-only
toasts: never kept in the notification centre, and silently dropped while Do Not Disturb or
Focus is on or a full-screen app is open. So a flag notification could vanish unseen.

Instead MotorSense registers itself as a notification sender (an AppUserModelID under
HKCU\\Software\\Classes, which works for ordinary unpackaged apps) and shows real toasts through
WinRT. Those stay in the notification centre until dismissed. Clicking one opens MotorSense at
the right tab through a motorsense: link, which a second copy of the app receives and passes on
to the running one (see app.py, signal_running_instance).

If anything here fails, callers fall back to the balloon, which is better than nothing.
"""

import logging
import os
import winreg
from xml.sax.saxutils import escape, quoteattr

import config

log = logging.getLogger(__name__)

AUMID = config.APP_NAME
PROTOCOL = "motorsense"
_CLASSES = r"Software\Classes"


def _set(path, name, value):
    with winreg.CreateKey(winreg.HKEY_CURRENT_USER, path) as k:
        winreg.SetValueEx(k, name, 0, winreg.REG_SZ, value)


def register():
    """(Re)register the notification sender and the motorsense: link. Cheap; done at every start."""
    icon_path = os.path.join(config.DATA_DIR, "notification-icon.png")
    try:
        from icon import make_icon
        make_icon(128).save(icon_path)
    except Exception:
        log.exception("Could not write the notification icon")
        icon_path = None
    key = rf"{_CLASSES}\AppUserModelId\{AUMID}"
    _set(key, "DisplayName", config.APP_NAME)
    if icon_path:
        _set(key, "IconUri", icon_path)
    _set(rf"{_CLASSES}\{PROTOCOL}", "", f"URL:{config.APP_NAME}")
    _set(rf"{_CLASSES}\{PROTOCOL}", "URL Protocol", "")
    _set(rf"{_CLASSES}\{PROTOCOL}\shell\open\command", "", config.startup_command() + ' "%1"')


def unregister():
    for path in (rf"{_CLASSES}\{PROTOCOL}\shell\open\command", rf"{_CLASSES}\{PROTOCOL}\shell\open",
                 rf"{_CLASSES}\{PROTOCOL}\shell", rf"{_CLASSES}\{PROTOCOL}", rf"{_CLASSES}\AppUserModelId\{AUMID}"):
        try:
            winreg.DeleteKey(winreg.HKEY_CURRENT_USER, path)
        except OSError:
            pass


def toast_xml(title, body, tab=None):
    launch = f' activationType="protocol" launch={quoteattr(f"{PROTOCOL}:{tab}")}' if tab else ""
    return (f"<toast{launch}><visual><binding template=\"ToastGeneric\">"
            f"<text>{escape(title)}</text><text>{escape(body)}</text>"
            f"</binding></visual></toast>")


def show(title, body, tab=None):
    """Show a real Windows notification. Raises if it can't (the caller falls back)."""
    from winrt.windows.data.xml.dom import XmlDocument
    from winrt.windows.ui.notifications import ToastNotification, ToastNotificationManager

    doc = XmlDocument()
    doc.load_xml(toast_xml(title, body, tab))
    ToastNotificationManager.create_toast_notifier_with_id(AUMID).show(ToastNotification(doc))


def tab_from_link(arg):
    """'motorsense:flags/' -> 'flags'; anything unexpected -> None (just open the window)."""
    if not arg or not arg.lower().startswith(PROTOCOL + ":"):
        return None
    tab = arg.split(":", 1)[1].strip("/ ").lower()
    return tab if tab in ("overview", "flags", "trends", "diary", "settings") else None

"""Appearance options for accessibility: themes, text size, fonts, motion.

Every colour the dashboard draws comes from a palette here, so adding a theme
is just adding a dict. Status is never shown by colour alone (there is always
a text label too), and the chart colours (blue / orange) stay distinguishable
with the common forms of colour blindness.
"""

import ctypes
import sys
from ctypes import wintypes

THEMES = {
    "light": {
        "bg": "#f5f6f8", "card": "#ffffff", "text": "#1d2733", "muted": "#5d6b7a", "grid": "#e4e8ed",
        "canvas": "#fbfcfd", "field": "#ffffff", "border": "#c9d2db", "button": "#eef1f4",
        "select_bg": "#2e7da0", "select_fg": "#ffffff",
        "accent": "#2e7da0", "accent2": "#d66428", "band": "#dcebf3", "faint": "#c9d2db", "mark": "#fbe9df",
        "learning": "#6e8296", "ok": "#2e8c57", "notice": "#c98a12", "warning": "#d66428", "paused": "#969696",
    },
    "dark": {
        "bg": "#16191d", "card": "#1f2328", "text": "#e6e9ed", "muted": "#a3adb8", "grid": "#343b43",
        "canvas": "#1a1d21", "field": "#2a2f35", "border": "#46505a", "button": "#2c3238",
        "select_bg": "#2f6f8f", "select_fg": "#ffffff",
        "accent": "#5bb0d6", "accent2": "#f0904f", "band": "#21394a", "faint": "#4d5761", "mark": "#3f2a1f",
        "learning": "#8aa0b5", "ok": "#4cb87a", "notice": "#e3ad3f", "warning": "#f0904f", "paused": "#8a8a8a",
    },
    "high_contrast": {
        "bg": "#000000", "card": "#000000", "text": "#ffffff", "muted": "#ffffff", "grid": "#7a7a7a",
        "canvas": "#000000", "field": "#000000", "border": "#ffffff", "button": "#000000",
        "select_bg": "#ffff00", "select_fg": "#000000",
        "accent": "#00ffff", "accent2": "#ffff00", "band": "#003838", "faint": "#9a9a9a", "mark": "#4a3c00",
        "learning": "#ffffff", "ok": "#3dff3d", "notice": "#ffff00", "warning": "#ff9d2e", "paused": "#c0c0c0",
    },
}

THEME_LABELS = {"system": "Match system", "light": "Light", "dark": "Dark", "high_contrast": "High contrast"}
TEXT_SIZES = {"normal": 1.0, "large": 1.25, "extra_large": 1.5}
TEXT_SIZE_LABELS = {"normal": "Normal", "large": "Large", "extra_large": "Extra large"}
# Clear sans-serif faces; Verdana, Tahoma, Arial, Century Gothic and Comic Sans
# are recommended by the British Dyslexia Association's style guide.
FONTS = ["Segoe UI", "Verdana", "Tahoma", "Arial", "Century Gothic", "Comic Sans MS"]

DEFAULTS = {"theme": "system", "text_size": "normal", "font": "Segoe UI", "autoplay": True}


class _HIGHCONTRAST(ctypes.Structure):
    _fields_ = [("cbSize", wintypes.UINT), ("dwFlags", wintypes.DWORD), ("lpszDefaultScheme", wintypes.LPWSTR)]


def windows_high_contrast():
    if sys.platform != "win32":
        return False
    hc = _HIGHCONTRAST()
    hc.cbSize = ctypes.sizeof(hc)
    try:
        if ctypes.windll.user32.SystemParametersInfoW(0x0042, hc.cbSize, ctypes.byref(hc), 0):  # SPI_GETHIGHCONTRAST
            return bool(hc.dwFlags & 0x1)                                                      # HCF_HIGHCONTRASTON
    except (AttributeError, OSError):
        pass
    return False


def windows_dark_mode():
    """Whether the system is in dark mode (Windows, macOS or a GNOME / KDE desktop)."""
    if sys.platform != "win32":
        import system
        return system.dark_mode()
    import winreg
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER,
                            r"Software\Microsoft\Windows\CurrentVersion\Themes\Personalize") as key:
            return winreg.QueryValueEx(key, "AppsUseLightTheme")[0] == 0
    except OSError:
        return False


def resolve(settings, available_fonts=None):
    """(theme name, palette dict, text scale, font family, autoplay) from user settings."""
    theme = settings.get("theme", DEFAULTS["theme"])
    if theme not in THEMES:
        theme = "high_contrast" if windows_high_contrast() else "dark" if windows_dark_mode() else "light"
    scale = TEXT_SIZES.get(settings.get("text_size"), 1.0)
    family = settings.get("font", DEFAULTS["font"])
    if available_fonts is not None and family not in available_fonts:
        family = "Segoe UI"
    return theme, THEMES[theme], scale, family, bool(settings.get("autoplay", True))

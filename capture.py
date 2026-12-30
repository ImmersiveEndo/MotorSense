"""Raw mouse capture for Windows.

Records every report the mouse hardware sends through the Windows Raw Input
API, i.e. the device's own movement counts *before* Windows applies pointer
speed / "Enhance pointer precision". For precision touchpads it also stores
the raw HID contact reports (each finger's position in the touchpad's own
units, decodable with touchpad.py), because the pointer movement Windows
derives from a touchpad has already been through its own acceleration.
Alongside each pointer report it stores:

  * a high-resolution timestamp taken the moment the report is read
  * the on-screen cursor position (physical pixels, DPI-aware)
  * button presses/releases and wheel movement
  * which device sent it (so a mouse and a trackpad are never mixed up)

and, per session, the system settings that decide how hand movement maps to
cursor movement (pointer speed, acceleration curve, monitor layout and DPI),
plus which application is in the foreground (executable name only, never
window titles or anything typed).

Rows are only written when the device actually reports something, so a gap
in the data always means "the mouse did not move", never "we dropped it".

Everything is stored locally in a SQLite database. Standard library only.

    python capture.py                 # record until Ctrl+C
    python capture.py --broadcast     # also stream cursor to visualizer.py
"""

import argparse
import ctypes
import json
import os
import platform
import queue
import re
import socket
import sys
import threading
import time
from ctypes import wintypes

if sys.platform != "win32":
    raise SystemExit("capture.py uses the Windows Raw Input API and only runs on Windows.")

CAPTURE_VERSION = "1.0"

from capture_common import Batch, save_device  # noqa: E402
from schema import DEFAULT_DB, SCHEMA, SCHEMA_VERSION, open_db  # noqa: E402,F401  (re-exported)

FLUSH_INTERVAL_SEC = 0.5     # how often buffered events are committed to disk
SYSTEM_RECHECK_SEC = 30.0    # how often settings / monitor layout are re-checked
VISUALIZER_ADDR = ("127.0.0.1", 9999)

# --------------------------------------------------------------------------
# Win32 definitions
# --------------------------------------------------------------------------

user32 = ctypes.WinDLL("user32", use_last_error=True)
kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
try:
    shcore = ctypes.WinDLL("shcore")
except OSError:  # pre-Windows 8.1
    shcore = None

LRESULT = ctypes.c_ssize_t

WM_INPUT_DEVICE_CHANGE = 0x00FE
WM_INPUT = 0x00FF
WM_QUIT = 0x0012

RIM_TYPEMOUSE = 0
RIM_TYPEKEYBOARD = 1
RIM_TYPEHID = 2
RI_KEY_BREAK = 0x01
RI_KEY_E0 = 0x02
RI_KEY_E1 = 0x04
HID_USAGE_GENERIC_KEYBOARD = 0x06
# Shift, Ctrl, Alt, Windows, Caps Lock (and their left/right variants): held for long, varying
# times as part of shortcuts, so their timing is stored separately from ordinary typing.
MODIFIER_VKEYS = {0x10, 0x11, 0x12, 0x14, 0x5B, 0x5C, 0xA0, 0xA1, 0xA2, 0xA3, 0xA4, 0xA5}
KEY_STALE_NS = 5 * 10**9          # a key "down" with no "up" for this long is forgotten
RID_INPUT = 0x10000003
RIDEV_REMOVE = 0x00000001
RIDEV_INPUTSINK = 0x00000100      # receive input even when we're not focused
RIDEV_DEVNOTIFY = 0x00002000      # get device arrival/removal messages
RIDI_PREPARSEDDATA = 0x20000005
RIDI_DEVICENAME = 0x20000007
RIDI_DEVICEINFO = 0x2000000B
GIDC_ARRIVAL = 1
GIDC_REMOVAL = 2

HID_USAGE_PAGE_GENERIC = 0x01
HID_USAGE_GENERIC_MOUSE = 0x02
HID_USAGE_PAGE_DIGITIZER = 0x0D
HID_USAGE_DIGITIZER_TOUCH_PAD = 0x05

# Device classes we listen to: ordinary mice, and precision touchpads (whose
# finger-contact reports are far more accurate than the pointer movement
# Windows synthesises from them).
RAW_INPUT_TARGETS = [
    (HID_USAGE_PAGE_GENERIC, HID_USAGE_GENERIC_MOUSE),
    (HID_USAGE_PAGE_DIGITIZER, HID_USAGE_DIGITIZER_TOUCH_PAD),
]

RI_MOUSE_WHEEL = 0x0400
RI_MOUSE_HWHEEL = 0x0800

HWND_MESSAGE = -3
ERROR_CLASS_ALREADY_EXISTS = 1410

EVENT_SYSTEM_FOREGROUND = 0x0003
WINEVENT_OUTOFCONTEXT = 0x0000
WINEVENT_SKIPOWNPROCESS = 0x0002

PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
THREAD_PRIORITY_HIGHEST = 2

SPI_GETMOUSE = 0x0003
SPI_GETWHEELSCROLLLINES = 0x0068
SPI_GETMOUSESPEED = 0x0070

SM_SWAPBUTTON = 23
SM_CXDOUBLECLK = 36
SM_CYDOUBLECLK = 37
SM_XVIRTUALSCREEN = 76
SM_YVIRTUALSCREEN = 77
SM_CXVIRTUALSCREEN = 78
SM_CYVIRTUALSCREEN = 79

MONITORINFOF_PRIMARY = 1
MDT_EFFECTIVE_DPI = 0
MDT_RAW_DPI = 2


class RAWINPUTDEVICE(ctypes.Structure):
    _fields_ = [
        ("usUsagePage", wintypes.USHORT),
        ("usUsage", wintypes.USHORT),
        ("dwFlags", wintypes.DWORD),
        ("hwndTarget", wintypes.HWND),
    ]


class RAWINPUTHEADER(ctypes.Structure):
    _fields_ = [
        ("dwType", wintypes.DWORD),
        ("dwSize", wintypes.DWORD),
        ("hDevice", wintypes.HANDLE),
        ("wParam", wintypes.WPARAM),
    ]


class _RAWMOUSE_BUTTONS(ctypes.Structure):
    _fields_ = [("usButtonFlags", wintypes.USHORT), ("usButtonData", wintypes.USHORT)]


class _RAWMOUSE_UNION(ctypes.Union):
    _anonymous_ = ("s",)
    _fields_ = [("ulButtons", wintypes.ULONG), ("s", _RAWMOUSE_BUTTONS)]


class RAWMOUSE(ctypes.Structure):
    _anonymous_ = ("u",)
    _fields_ = [
        ("usFlags", wintypes.USHORT),
        ("u", _RAWMOUSE_UNION),
        ("ulRawButtons", wintypes.ULONG),
        ("lLastX", wintypes.LONG),
        ("lLastY", wintypes.LONG),
        ("ulExtraInformation", wintypes.ULONG),
    ]


class RAWHID(ctypes.Structure):
    _fields_ = [("dwSizeHid", wintypes.DWORD), ("dwCount", wintypes.DWORD)]  # report bytes follow


class RAWKEYBOARD(ctypes.Structure):
    _fields_ = [
        ("MakeCode", wintypes.USHORT),
        ("Flags", wintypes.USHORT),
        ("Reserved", wintypes.USHORT),
        ("VKey", wintypes.USHORT),
        ("Message", wintypes.UINT),
        ("ExtraInformation", wintypes.ULONG),
    ]


class _RAWINPUT_DATA(ctypes.Union):
    _fields_ = [("mouse", RAWMOUSE), ("keyboard", RAWKEYBOARD), ("hid", RAWHID)]


class RAWINPUT(ctypes.Structure):
    _anonymous_ = ("data",)
    _fields_ = [("header", RAWINPUTHEADER), ("data", _RAWINPUT_DATA)]


RAWHID_DATA_OFFSET = ctypes.sizeof(RAWINPUTHEADER) + ctypes.sizeof(RAWHID)


class RID_DEVICE_INFO_MOUSE(ctypes.Structure):
    _fields_ = [
        ("dwId", wintypes.DWORD),
        ("dwNumberOfButtons", wintypes.DWORD),
        ("dwSampleRate", wintypes.DWORD),
        ("fHasHorizontalWheel", wintypes.BOOL),
    ]


class RID_DEVICE_INFO_HID(ctypes.Structure):
    _fields_ = [
        ("dwVendorId", wintypes.DWORD),
        ("dwProductId", wintypes.DWORD),
        ("dwVersionNumber", wintypes.DWORD),
        ("usUsagePage", wintypes.USHORT),
        ("usUsage", wintypes.USHORT),
    ]


class _RID_DEVICE_INFO_UNION(ctypes.Union):
    _fields_ = [("mouse", RID_DEVICE_INFO_MOUSE), ("hid", RID_DEVICE_INFO_HID), ("_pad", ctypes.c_byte * 24)]


class RID_DEVICE_INFO(ctypes.Structure):
    _anonymous_ = ("u",)
    _fields_ = [("cbSize", wintypes.DWORD), ("dwType", wintypes.DWORD), ("u", _RID_DEVICE_INFO_UNION)]


WNDPROC = ctypes.WINFUNCTYPE(LRESULT, wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM)
WINEVENTPROC = ctypes.WINFUNCTYPE(
    None, wintypes.HANDLE, wintypes.DWORD, wintypes.HWND,
    wintypes.LONG, wintypes.LONG, wintypes.DWORD, wintypes.DWORD,
)
MONITORENUMPROC = ctypes.WINFUNCTYPE(
    wintypes.BOOL, wintypes.HMONITOR, wintypes.HDC, ctypes.POINTER(wintypes.RECT), wintypes.LPARAM,
)


class WNDCLASSEXW(ctypes.Structure):
    _fields_ = [
        ("cbSize", wintypes.UINT),
        ("style", wintypes.UINT),
        ("lpfnWndProc", WNDPROC),
        ("cbClsExtra", ctypes.c_int),
        ("cbWndExtra", ctypes.c_int),
        ("hInstance", wintypes.HINSTANCE),
        ("hIcon", wintypes.HICON),
        ("hCursor", wintypes.HICON),
        ("hbrBackground", wintypes.HBRUSH),
        ("lpszMenuName", wintypes.LPCWSTR),
        ("lpszClassName", wintypes.LPCWSTR),
        ("hIconSm", wintypes.HICON),
    ]


class MONITORINFOEXW(ctypes.Structure):
    _fields_ = [
        ("cbSize", wintypes.DWORD),
        ("rcMonitor", wintypes.RECT),
        ("rcWork", wintypes.RECT),
        ("dwFlags", wintypes.DWORD),
        ("szDevice", wintypes.WCHAR * 32),
    ]


def _proto(dll, name, restype, *argtypes):
    fn = getattr(dll, name)
    fn.restype = restype
    fn.argtypes = argtypes
    return fn


DefWindowProcW = _proto(user32, "DefWindowProcW", LRESULT, wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM)
RegisterClassExW = _proto(user32, "RegisterClassExW", wintypes.ATOM, ctypes.POINTER(WNDCLASSEXW))
UnregisterClassW = _proto(user32, "UnregisterClassW", wintypes.BOOL, wintypes.LPCWSTR, wintypes.HINSTANCE)
CreateWindowExW = _proto(
    user32, "CreateWindowExW", wintypes.HWND,
    wintypes.DWORD, wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.DWORD,
    ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
    wintypes.HWND, wintypes.HMENU, wintypes.HINSTANCE, wintypes.LPVOID,
)
DestroyWindow = _proto(user32, "DestroyWindow", wintypes.BOOL, wintypes.HWND)
RegisterRawInputDevices = _proto(user32, "RegisterRawInputDevices", wintypes.BOOL, ctypes.POINTER(RAWINPUTDEVICE), wintypes.UINT, wintypes.UINT)
GetRawInputData = _proto(user32, "GetRawInputData", wintypes.UINT, wintypes.HANDLE, wintypes.UINT, wintypes.LPVOID, ctypes.POINTER(wintypes.UINT), wintypes.UINT)
GetRawInputDeviceInfoW = _proto(user32, "GetRawInputDeviceInfoW", wintypes.UINT, wintypes.HANDLE, wintypes.UINT, wintypes.LPVOID, ctypes.POINTER(wintypes.UINT))
GetMessageW = _proto(user32, "GetMessageW", wintypes.BOOL, ctypes.POINTER(wintypes.MSG), wintypes.HWND, wintypes.UINT, wintypes.UINT)
DispatchMessageW = _proto(user32, "DispatchMessageW", LRESULT, ctypes.POINTER(wintypes.MSG))
GetMessageTime = _proto(user32, "GetMessageTime", wintypes.LONG)
PostThreadMessageW = _proto(user32, "PostThreadMessageW", wintypes.BOOL, wintypes.DWORD, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM)
GetCursorPos = _proto(user32, "GetCursorPos", wintypes.BOOL, ctypes.POINTER(wintypes.POINT))
SetWinEventHook = _proto(user32, "SetWinEventHook", wintypes.HANDLE, wintypes.DWORD, wintypes.DWORD, wintypes.HMODULE, WINEVENTPROC, wintypes.DWORD, wintypes.DWORD, wintypes.DWORD)
UnhookWinEvent = _proto(user32, "UnhookWinEvent", wintypes.BOOL, wintypes.HANDLE)
GetForegroundWindow = _proto(user32, "GetForegroundWindow", wintypes.HWND)
GetWindowThreadProcessId = _proto(user32, "GetWindowThreadProcessId", wintypes.DWORD, wintypes.HWND, ctypes.POINTER(wintypes.DWORD))
SystemParametersInfoW = _proto(user32, "SystemParametersInfoW", wintypes.BOOL, wintypes.UINT, wintypes.UINT, wintypes.LPVOID, wintypes.UINT)
GetSystemMetrics = _proto(user32, "GetSystemMetrics", ctypes.c_int, ctypes.c_int)
GetDoubleClickTime = _proto(user32, "GetDoubleClickTime", wintypes.UINT)
EnumDisplayMonitors = _proto(user32, "EnumDisplayMonitors", wintypes.BOOL, wintypes.HDC, ctypes.POINTER(wintypes.RECT), MONITORENUMPROC, wintypes.LPARAM)
GetMonitorInfoW = _proto(user32, "GetMonitorInfoW", wintypes.BOOL, wintypes.HMONITOR, ctypes.POINTER(MONITORINFOEXW))
MonitorFromWindow = _proto(user32, "MonitorFromWindow", wintypes.HMONITOR, wintypes.HWND, wintypes.DWORD)
GetWindowRect = _proto(user32, "GetWindowRect", wintypes.BOOL, wintypes.HWND, ctypes.POINTER(wintypes.RECT))
GetClipCursor = _proto(user32, "GetClipCursor", wintypes.BOOL, ctypes.POINTER(wintypes.RECT))
GetShellWindow = _proto(user32, "GetShellWindow", wintypes.HWND)


class CURSORINFO(ctypes.Structure):
    _fields_ = [("cbSize", wintypes.DWORD), ("flags", wintypes.DWORD), ("hCursor", wintypes.HANDLE),
                ("ptScreenPos", wintypes.POINT)]


GetCursorInfo = _proto(user32, "GetCursorInfo", wintypes.BOOL, ctypes.POINTER(CURSORINFO))
CURSOR_SHOWING = 0x1
MONITOR_DEFAULTTONEAREST = 2
WINDOW_STATE_INTERVAL_S = 2.0

GetModuleHandleW = _proto(kernel32, "GetModuleHandleW", wintypes.HMODULE, wintypes.LPCWSTR)
GetCurrentThreadId = _proto(kernel32, "GetCurrentThreadId", wintypes.DWORD)
GetCurrentThread = _proto(kernel32, "GetCurrentThread", wintypes.HANDLE)
SetThreadPriority = _proto(kernel32, "SetThreadPriority", wintypes.BOOL, wintypes.HANDLE, ctypes.c_int)
OpenProcess = _proto(kernel32, "OpenProcess", wintypes.HANDLE, wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
QueryFullProcessImageNameW = _proto(kernel32, "QueryFullProcessImageNameW", wintypes.BOOL, wintypes.HANDLE, wintypes.DWORD, wintypes.LPWSTR, ctypes.POINTER(wintypes.DWORD))
CloseHandle = _proto(kernel32, "CloseHandle", wintypes.BOOL, wintypes.HANDLE)


# --------------------------------------------------------------------------
# System / device information helpers
# --------------------------------------------------------------------------

def enable_dpi_awareness():
    """Make cursor coordinates real physical pixels instead of DPI-scaled ones.

    Must run before any window is created. Returns the awareness actually in
    effect, which is recorded with the session.
    """
    try:
        fn = _proto(user32, "SetProcessDpiAwarenessContext", wintypes.BOOL, wintypes.HANDLE)
        fn(wintypes.HANDLE(-4))  # DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2
    except AttributeError:
        if shcore is not None:
            shcore.SetProcessDpiAwareness(2)
    try:
        get_ctx = _proto(user32, "GetThreadDpiAwarenessContext", wintypes.HANDLE)
        get_aw = _proto(user32, "GetAwarenessFromDpiAwarenessContext", ctypes.c_int, wintypes.HANDLE)
        return {0: "unaware", 1: "system", 2: "per_monitor"}.get(get_aw(get_ctx()), "unknown")
    except AttributeError:
        return "unknown"


def _read_mouse_registry():
    """Raw values from HKCU\\Control Panel\\Mouse, including the acceleration curve."""
    import winreg
    out = {}
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Control Panel\Mouse") as key:
            i = 0
            while True:
                try:
                    name, value, _ = winreg.EnumValue(key, i)
                except OSError:
                    break
                out[name] = value.hex() if isinstance(value, bytes) else value
                i += 1
    except OSError:
        pass
    return out


def _monitors():
    monitors = []

    def callback(hmon, _hdc, _rect, _lparam):
        info = MONITORINFOEXW()
        info.cbSize = ctypes.sizeof(MONITORINFOEXW)
        if GetMonitorInfoW(hmon, ctypes.byref(info)):
            r, w = info.rcMonitor, info.rcWork
            entry = {
                "device": info.szDevice,
                "rect": [r.left, r.top, r.right, r.bottom],
                "work": [w.left, w.top, w.right, w.bottom],
                "primary": bool(info.dwFlags & MONITORINFOF_PRIMARY),
            }
            if shcore is not None:
                for label, kind in (("effective_dpi", MDT_EFFECTIVE_DPI), ("raw_dpi", MDT_RAW_DPI)):
                    dx, dy = wintypes.UINT(), wintypes.UINT()
                    if shcore.GetDpiForMonitor(hmon, kind, ctypes.byref(dx), ctypes.byref(dy)) == 0:
                        entry[label] = [dx.value, dy.value]
            monitors.append(entry)
        return True

    EnumDisplayMonitors(None, None, MONITORENUMPROC(callback), 0)
    return monitors


def system_snapshot(dpi_awareness):
    """Everything that affects how hand movement turns into cursor movement."""
    thresholds = (ctypes.c_int * 3)()
    SystemParametersInfoW(SPI_GETMOUSE, 0, thresholds, 0)
    speed = ctypes.c_int()
    SystemParametersInfoW(SPI_GETMOUSESPEED, 0, ctypes.byref(speed), 0)
    lines = wintypes.UINT()
    SystemParametersInfoW(SPI_GETWHEELSCROLLLINES, 0, ctypes.byref(lines), 0)
    return {
        "pointer": {
            "speed": speed.value,  # 1-20, Windows default 10
            "enhance_pointer_precision": bool(thresholds[2]),
            "accel_thresholds": [thresholds[0], thresholds[1]],
            "wheel_scroll_lines": lines.value,
            "buttons_swapped": bool(GetSystemMetrics(SM_SWAPBUTTON)),
            "double_click_ms": GetDoubleClickTime(),
            "double_click_rect": [GetSystemMetrics(SM_CXDOUBLECLK), GetSystemMetrics(SM_CYDOUBLECLK)],
        },
        "registry_mouse": _read_mouse_registry(),
        "monitors": _monitors(),
        "virtual_screen": [GetSystemMetrics(SM_XVIRTUALSCREEN), GetSystemMetrics(SM_YVIRTUALSCREEN),
                           GetSystemMetrics(SM_CXVIRTUALSCREEN), GetSystemMetrics(SM_CYVIRTUALSCREEN)],
        "dpi_awareness": dpi_awareness,
    }


def device_name(handle):
    size = wintypes.UINT(0)
    GetRawInputDeviceInfoW(handle, RIDI_DEVICENAME, None, ctypes.byref(size))
    if size.value == 0:
        return None
    buf = ctypes.create_unicode_buffer(size.value)
    if GetRawInputDeviceInfoW(handle, RIDI_DEVICENAME, buf, ctypes.byref(size)) in (0, 0xFFFFFFFF):
        return None
    return buf.value


def device_info(handle, name):
    info = {"name": name}
    if name:
        m = re.search(r"VID_([0-9A-F]{4}).*?PID_([0-9A-F]{4})", name, re.IGNORECASE)
        if m:
            info["vid"], info["pid"] = m.group(1).upper(), m.group(2).upper()
    rdi = RID_DEVICE_INFO()
    rdi.cbSize = ctypes.sizeof(RID_DEVICE_INFO)
    size = wintypes.UINT(rdi.cbSize)
    if GetRawInputDeviceInfoW(handle, RIDI_DEVICEINFO, ctypes.byref(rdi), ctypes.byref(size)) in (0, 0xFFFFFFFF):
        return info
    info["type"] = rdi.dwType
    if rdi.dwType == RIM_TYPEMOUSE:
        info.update(
            mouse_id=rdi.mouse.dwId,
            buttons=rdi.mouse.dwNumberOfButtons,
            sample_rate=rdi.mouse.dwSampleRate,  # often 0 for USB mice; real rate is measured from data
            horizontal_wheel=bool(rdi.mouse.fHasHorizontalWheel),
        )
    elif rdi.dwType == RIM_TYPEHID:
        info.update(
            hid_vendor_id=f"{rdi.hid.dwVendorId:04X}",
            hid_product_id=f"{rdi.hid.dwProductId:04X}",
            hid_version=rdi.hid.dwVersionNumber,
            usage_page=rdi.hid.usUsagePage,
            usage=rdi.hid.usUsage,
        )
        preparsed = device_preparsed_data(handle)
        if preparsed:
            # Needed to decode the stored raw reports later (see touchpad.py).
            info["preparsed_hex"] = preparsed.hex()
            try:
                from touchpad import TouchpadDecoder
                info["touchpad"] = TouchpadDecoder(preparsed).summary()
            except Exception as exc:
                info["touchpad_error"] = repr(exc)
    return info


def device_preparsed_data(handle):
    size = wintypes.UINT(0)
    GetRawInputDeviceInfoW(handle, RIDI_PREPARSEDDATA, None, ctypes.byref(size))
    if size.value == 0:
        return None
    buf = ctypes.create_string_buffer(size.value)
    if GetRawInputDeviceInfoW(handle, RIDI_PREPARSEDDATA, buf, ctypes.byref(size)) in (0, 0xFFFFFFFF):
        return None
    return buf.raw[: size.value]


def process_path(hwnd):
    """Full executable path of the window's process (None / 'unknown' if it can't be read)."""
    if not hwnd:
        return None
    pid = wintypes.DWORD()
    GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
    if not pid.value:
        return None
    hproc = OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid.value)
    if not hproc:
        return "unknown"
    try:
        buf = ctypes.create_unicode_buffer(1024)
        size = wintypes.DWORD(len(buf))
        if QueryFullProcessImageNameW(hproc, 0, buf, ctypes.byref(size)):
            return buf.value
        return "unknown"
    finally:
        CloseHandle(hproc)


# Install folders of game stores and launchers. Only the store's name is recorded, never the path.
GAME_STORE_FOLDERS = (
    ("steam", "\\steamapps\\common\\"), ("epic", "\\epic games\\"), ("gog", "\\gog galaxy\\games\\"),
    ("gog", "\\gog games\\"), ("riot", "\\riot games\\"), ("battle.net", "\\battle.net\\"),
    ("battle.net", "\\blizzard"), ("xbox", "\\xboxgames\\"), ("ubisoft", "\\ubisoft game launcher\\games\\"),
    ("ea", "\\ea games\\"), ("ea", "\\origin games\\"), ("itch", "\\itch\\apps\\"),
    ("rockstar", "\\rockstar games\\"), ("minecraft", "\\minecraft"), ("roblox", "\\roblox\\"),
)


def game_store(path):
    """'steam', 'epic', ... if the executable lives in a game store's install folder, else None."""
    p = (path or "").lower()
    return next((store for store, folder in GAME_STORE_FOLDERS if folder in p), None)


def window_state(hwnd):
    """How the foreground window is being used right now (no titles, no paths)."""
    state = {"fullscreen": False, "hidden": False, "clipped": False}
    if not hwnd or hwnd == GetShellWindow():
        return state
    rect, mon = wintypes.RECT(), MONITORINFOEXW()
    mon.cbSize = ctypes.sizeof(MONITORINFOEXW)
    if GetWindowRect(hwnd, ctypes.byref(rect)) and GetMonitorInfoW(
            MonitorFromWindow(hwnd, MONITOR_DEFAULTTONEAREST), ctypes.byref(mon)):
        m = mon.rcMonitor
        state["fullscreen"] = (rect.left <= m.left and rect.top <= m.top and rect.right >= m.right
                               and rect.bottom >= m.bottom)
    ci = CURSORINFO()
    ci.cbSize = ctypes.sizeof(CURSORINFO)
    if GetCursorInfo(ctypes.byref(ci)):
        state["hidden"] = not (ci.flags & CURSOR_SHOWING)
    clip = wintypes.RECT()
    if GetClipCursor(ctypes.byref(clip)):
        vw, vh = GetSystemMetrics(78), GetSystemMetrics(79)       # virtual screen size
        state["clipped"] = (clip.right - clip.left) < vw * 0.9 or (clip.bottom - clip.top) < vh * 0.9
    return state


# --------------------------------------------------------------------------
# Capture
# --------------------------------------------------------------------------

_STOP = object()


class Capture:
    """Background raw-input recorder. start() returns once recording is live."""

    def __init__(self, db_path=DEFAULT_DB, broadcast=False, keyboard=False, mask=None):
        self.db_path = db_path
        self.broadcast = broadcast
        self.mask = mask                   # (app, store) -> category stored instead of the name, or None
        self.keyboard = keyboard           # keystroke timing, opt-in
        self.targets = RAW_INPUT_TARGETS + ([(HID_USAGE_PAGE_GENERIC, HID_USAGE_GENERIC_KEYBOARD)]
                                            if keyboard else [])
        self.key_events_received = 0
        self.key_events_written = 0
        self._keys_down = {}               # transient (make code -> down info), never stored
        self._last_keydown_ns = None

        self.events_received = 0
        self.hid_reports_received = 0
        self.events_written = 0
        self.hid_reports_written = 0
        self.synthetic_moves_skipped = 0
        self.callback_errors = 0
        self.last_error = None
        self.devices = {}          # raw handle -> device name

        self._queue = queue.SimpleQueue()
        self._ready = threading.Event()
        self._start_error = None
        self._thread_id = None
        self._capture_thread = None
        self._writer_thread = None
        self._conn = None
        self.session_id = None

        # Reused per event to avoid allocations in the hot path.
        self._buf = (ctypes.c_uint64 * 512)()         # 4 KiB, 8-byte aligned
        self._raw = RAWINPUT.from_buffer(self._buf)
        self._pt = wintypes.POINT()
        self._last_fg = None
        self._raw_moves = 0            # raw mouse movements since the last window-state sample...
        self._cursor_moves = 0         # ...and how many of them actually moved the on-screen cursor
        self._last_cursor = None
        self._last_state = None
        self._last_app = None          # real name of the sampled app: in memory only when masked
        self._sampler_thread = None
        self._sampler_stop = threading.Event()
        self._sock = None
        self._last_broadcast = None

    # ---- lifecycle -------------------------------------------------------

    def start(self):
        self.dpi_awareness = enable_dpi_awareness()
        self._conn = open_db(self.db_path)

        self.start_wall_ns = time.time_ns()
        self.start_perf_ns = time.perf_counter_ns()
        self._system = system_snapshot(self.dpi_awareness)
        host = {
            "os": platform.platform(),
            "windows_version": platform.version(),
            "python": platform.python_version(),
            "machine": platform.machine(),
        }
        cur = self._conn.execute(
            "INSERT INTO sessions (start_wall_ns, end_wall_ns, capture_version, host_json, system_json)"
            " VALUES (?, ?, ?, ?, ?)",
            (self.start_wall_ns, self.start_wall_ns, CAPTURE_VERSION, json.dumps(host), json.dumps(self._system)),
        )
        self.session_id = cur.lastrowid
        self._conn.commit()

        if self.broadcast:
            self._sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)

        self._writer_thread = threading.Thread(target=self._writer_loop, name="capture-writer", daemon=True)
        self._writer_thread.start()
        self._capture_thread = threading.Thread(target=self._capture_loop, name="capture-input", daemon=True)
        self._capture_thread.start()
        self._ready.wait(5)
        if self._start_error is None:
            self._sampler_stop.clear()
            self._sampler_thread = threading.Thread(target=self._sample_windows, name="capture-windows",
                                                    daemon=True)
            self._sampler_thread.start()
        if self._start_error is not None:
            self._queue.put(_STOP)
            self._writer_thread.join()
            self._conn.close()
            raise self._start_error
        return self

    def stop(self):
        if self._capture_thread is None:
            return
        self._sampler_stop.set()
        if self._sampler_thread is not None:
            self._sampler_thread.join(5)
        if self._thread_id:
            PostThreadMessageW(self._thread_id, WM_QUIT, 0, 0)
        self._capture_thread.join(5)
        self._queue.put(_STOP)
        self._writer_thread.join(10)
        self._conn.execute("UPDATE sessions SET end_wall_ns=? WHERE id=?", (time.time_ns(), self.session_id))
        self._conn.commit()
        self._conn.close()
        if self._sock:
            self._sock.close()
        self._capture_thread = None

    def is_alive(self):
        # The writer too: if it stopped, input would pile up in memory and never be saved.
        return (self._capture_thread is not None and self._capture_thread.is_alive()
                and self._writer_thread is not None and self._writer_thread.is_alive())

    def _now_ns(self):
        return time.perf_counter_ns() - self.start_perf_ns

    # ---- input thread ----------------------------------------------------

    def _capture_loop(self):
        class_name = "ParkinsonsMouseRawCapture"
        hinst = GetModuleHandleW(None)
        hwnd = hook = None
        try:
            self._thread_id = GetCurrentThreadId()
            # Keep timestamps tight: read each report as soon as it arrives.
            SetThreadPriority(GetCurrentThread(), THREAD_PRIORITY_HIGHEST)

            self._wndproc = WNDPROC(self._wnd_proc)       # keep reference alive
            wc = WNDCLASSEXW()
            wc.cbSize = ctypes.sizeof(WNDCLASSEXW)
            wc.lpfnWndProc = self._wndproc
            wc.hInstance = hinst
            wc.lpszClassName = class_name
            if not RegisterClassExW(ctypes.byref(wc)):
                err = ctypes.get_last_error()
                if err != ERROR_CLASS_ALREADY_EXISTS:
                    raise ctypes.WinError(err)

            hwnd = CreateWindowExW(0, class_name, "raw mouse capture", 0, 0, 0, 0, 0,
                                   wintypes.HWND(HWND_MESSAGE), None, hinst, None)
            if not hwnd:
                raise ctypes.WinError(ctypes.get_last_error())

            rids = (RAWINPUTDEVICE * len(self.targets))(*[
                RAWINPUTDEVICE(page, usage, RIDEV_INPUTSINK | RIDEV_DEVNOTIFY, hwnd)
                for page, usage in self.targets])
            if not RegisterRawInputDevices(rids, len(rids), ctypes.sizeof(RAWINPUTDEVICE)):
                raise ctypes.WinError(ctypes.get_last_error())

            self._hookproc = WINEVENTPROC(self._on_foreground)  # keep reference alive
            hook = SetWinEventHook(EVENT_SYSTEM_FOREGROUND, EVENT_SYSTEM_FOREGROUND, None,
                                   self._hookproc, 0, 0, WINEVENT_OUTOFCONTEXT | WINEVENT_SKIPOWNPROCESS)
            self._record_foreground(GetForegroundWindow())
        except Exception as exc:  # surfaced to start()
            self._start_error = exc
            self._ready.set()
            return

        self._ready.set()
        msg = wintypes.MSG()
        try:
            while GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
                DispatchMessageW(ctypes.byref(msg))
        finally:
            removes = (RAWINPUTDEVICE * len(self.targets))(*[
                RAWINPUTDEVICE(page, usage, RIDEV_REMOVE, None) for page, usage in self.targets])
            RegisterRawInputDevices(removes, len(removes), ctypes.sizeof(RAWINPUTDEVICE))
            if hook:
                UnhookWinEvent(hook)
            if hwnd:
                DestroyWindow(hwnd)
            UnregisterClassW(class_name, hinst)

    def _wnd_proc(self, hwnd, msg, wparam, lparam):
        try:
            if msg == WM_INPUT:
                self._on_raw_input(lparam)
            elif msg == WM_INPUT_DEVICE_CHANGE:
                self._on_device_change(wparam, lparam)
        except Exception as exc:  # never let an exception escape into Windows
            self.callback_errors += 1
            self.last_error = repr(exc)
        # DefWindowProc must see WM_INPUT so Windows can free the report.
        return DefWindowProcW(hwnd, msg, wparam, lparam)

    def _on_raw_input(self, lparam):
        t_ns = self._now_ns()  # first thing: timestamp as close to arrival as possible
        msg_ms = GetMessageTime() & 0xFFFFFFFF
        size = wintypes.UINT(ctypes.sizeof(self._buf))
        n = GetRawInputData(lparam, RID_INPUT, self._buf, ctypes.byref(size), ctypes.sizeof(RAWINPUTHEADER))
        if n in (0, 0xFFFFFFFF):
            self.callback_errors += 1
            self.last_error = f"GetRawInputData failed ({ctypes.get_last_error()})"
            return
        raw = self._raw
        handle = raw.header.hDevice or 0   # 0 = no physical device handle (see _register_device)
        if handle not in self.devices:
            self._register_device(handle)

        if raw.header.dwType == RIM_TYPEKEYBOARD:
            if self.keyboard:
                self._on_key(t_ns, handle, raw.keyboard)
            return
        if raw.header.dwType == RIM_TYPEHID:
            size_hid, count = raw.hid.dwSizeHid, raw.hid.dwCount
            data = ctypes.string_at(ctypes.addressof(self._buf) + RAWHID_DATA_OFFSET, size_hid * count)
            for i in range(count):
                self._queue.put(("h", t_ns, handle, data[i * size_hid:(i + 1) * size_hid]))
            self.hid_reports_received += count
            return
        if raw.header.dwType != RIM_TYPEMOUSE:
            return
        m = raw.mouse

        GetCursorPos(ctypes.byref(self._pt))
        cx, cy = self._pt.x, self._pt.y
        if m.lLastX or m.lLastY:
            self._raw_moves += 1
            if (cx, cy) != self._last_cursor:
                self._cursor_moves += 1
            self._last_cursor = (cx, cy)

        bflags = m.usButtonFlags
        if handle == 0 and not bflags:
            # Movement Windows made up itself (from the touchpad, which is recorded directly,
            # or automation/remote desktop): not hand movement, so not stored. Clicks are.
            self.synthetic_moves_skipped += 1
            return
        bdata = m.usButtonData
        if bflags & (RI_MOUSE_WHEEL | RI_MOUSE_HWHEEL):
            bdata = ctypes.c_short(bdata).value

        self._queue.put(("m", t_ns, msg_ms, handle, m.usFlags, m.lLastX, m.lLastY,
                         bflags, bdata, cx, cy, m.ulExtraInformation))
        self.events_received += 1

        if self._sock is not None and (cx, cy) != self._last_broadcast:
            self._last_broadcast = (cx, cy)
            wall = (self.start_wall_ns + t_ns) / 1e9
            try:
                self._sock.sendto(f"{cx},{cy},{wall}".encode(), VISUALIZER_ADDR)
            except OSError:
                pass

    def _on_key(self, t_ns, handle, kb):
        """Pair key-down with key-up in memory; queue only the timings."""
        if kb.MakeCode == 0 and kb.VKey == 0xFF:      # fake keys some drivers inject
            return
        key = (handle, kb.MakeCode, kb.Flags & (RI_KEY_E0 | RI_KEY_E1))
        if kb.Flags & RI_KEY_BREAK:
            down = self._keys_down.pop(key, None)
            if down is not None:
                down_ns, flight_ms, is_mod = down
                self._queue.put(("k", down_ns, handle, (t_ns - down_ns) / 1e6, flight_ms, is_mod))
                self.key_events_received += 1
            return
        if key in self._keys_down:                     # auto-repeat while held
            return
        if len(self._keys_down) > 8:                   # drop keys whose release we missed
            self._keys_down = {k: v for k, v in self._keys_down.items() if t_ns - v[0] < KEY_STALE_NS}
        last = self._last_keydown_ns
        flight = (t_ns - last) / 1e6 if last is not None and t_ns - last < 2 * 10**9 else None
        self._last_keydown_ns = t_ns
        self._keys_down[key] = (t_ns, flight, int(kb.VKey in MODIFIER_VKEYS))

    def _register_device(self, handle):
        if handle == 0:
            name = "<no device handle>"
            info = {"name": name, "note": "pointer movement Windows synthesises itself: precision touchpads, "
                                          "SendInput automation, remote desktop, some VMs"}
        else:
            name = device_name(handle) or f"<unknown device {handle:#x}>"
            info = device_info(handle, name)
        self.devices[handle] = name
        self._queue.put(("d", handle, name, info))

    def _on_device_change(self, wparam, lparam):
        handle = lparam or 0
        if wparam == GIDC_ARRIVAL:
            if handle not in self.devices:
                self._register_device(handle)
            kind = "device_arrival"
        elif wparam == GIDC_REMOVAL:
            kind = "device_removal"
        else:
            return
        self._queue.put(("c", self._now_ns(), kind, self.devices.get(handle)))
        if wparam == GIDC_REMOVAL:
            # Handles can be reused by Windows; force a fresh lookup next time.
            self.devices.pop(handle, None)

    def _on_foreground(self, _hook, _event, hwnd, _id_object, _id_child, _thread, _time):
        try:
            self._record_foreground(hwnd)
        except Exception as exc:
            self.callback_errors += 1
            self.last_error = repr(exc)

    def mark(self, kind, value):
        """Record a context event now, e.g. ('gaming_mode', 'on') from the tray menu."""
        self._queue.put(("c", self._now_ns(), kind, value))

    def _sample_windows(self):
        """Every few seconds, note how the foreground window is used, recording only changes.

        'captured' means the mouse was moving but the cursor wasn't: the program (almost always a
        game) has taken over the mouse. It's kept until the app changes, since a game doesn't stop
        being one when you stop moving the mouse.
        """
        while not self._sampler_stop.wait(WINDOW_STATE_INTERVAL_S):
            try:
                hwnd = GetForegroundWindow()
                path = process_path(hwnd)
                app = os.path.basename(path).lower() if path and path != "unknown" else path
                store = game_store(path)
                state = {"app": self.mask(app, store) if self.mask else app,
                         "store": None if self.mask else store, **window_state(hwnd)}
                moves, cursor_moves = self._raw_moves, self._cursor_moves
                self._raw_moves = self._cursor_moves = 0
                previous = self._last_state or {}
                same_app = self._last_app == app
                self._last_app = app
                captured = previous.get("captured", False) if same_app else False
                hidden = previous.get("hidden", False) if same_app else False
                if moves >= 10:
                    captured = cursor_moves <= moves * 0.1 or (state["hidden"] and state["clipped"])
                    # Only a cursor hidden *while the mouse moves* is game-like; Windows also hides it
                    # while you type, which would otherwise record a change on every keystroke.
                    hidden = state["hidden"]
                state["captured"], state["hidden"] = captured, hidden
                if state != self._last_state:
                    self._last_state = state
                    self._queue.put(("c", self._now_ns(), "window_state", json.dumps(state, sort_keys=True)))
            except Exception as exc:
                self.callback_errors += 1
                self.last_error = repr(exc)

    def _record_foreground(self, hwnd):
        path = process_path(hwnd)
        name = os.path.basename(path).lower() if path and path != "unknown" else path
        if self.mask:
            name = self.mask(name, game_store(path))
        if name and name != self._last_fg:
            self._last_fg = name
            self._queue.put(("c", self._now_ns(), "foreground_app", name))

    # ---- writer thread ---------------------------------------------------

    def _writer_loop(self):
        conn = self._conn
        sid = self.session_id
        device_ids = {}
        batch = Batch(sid)          # commits only when there's something to write (see capture_common)
        last_flush = last_system_check = time.monotonic()
        stopping = False

        while True:
            timeout = max(0.0, FLUSH_INTERVAL_SEC - (time.monotonic() - last_flush))
            try:
                item = self._queue.get(timeout=timeout)
            except queue.Empty:
                item = None

            if item is _STOP:
                stopping = True
            elif item is not None:
                kind = item[0]
                try:
                    if kind == "m":
                        _, t_ns, msg_ms, handle, *rest = item
                        batch.raw.add("mouse", device_ids.get(handle), t_ns, (msg_ms, *rest))
                    elif kind == "k":
                        _, t_ns, handle, hold_ms, flight_ms, is_mod = item
                        batch.keys.append((sid, t_ns, device_ids.get(handle), hold_ms, flight_ms, is_mod))
                    elif kind == "h":
                        _, t_ns, handle, report = item
                        batch.raw.add("hid", device_ids.get(handle), t_ns, report)
                    elif kind == "c":
                        batch.contexts.append((sid, item[1], item[2], item[3]))
                    elif kind == "d":
                        _, handle, name, info = item
                        device_ids[handle] = save_device(conn, name, info)
                except Exception as exc:      # keep recording whatever happens to one item
                    self.callback_errors += 1
                    self.last_error = repr(exc)

            now = time.monotonic()
            if now - last_system_check >= SYSTEM_RECHECK_SEC:
                last_system_check = now
                try:
                    snap = system_snapshot(self.dpi_awareness)
                    if snap != self._system:
                        self._system = snap
                        batch.contexts.append((sid, self._now_ns(), "system_change", json.dumps(snap)))
                except Exception as exc:
                    self.callback_errors += 1
                    self.last_error = repr(exc)

            if stopping or now - last_flush >= FLUSH_INTERVAL_SEC:
                last_flush = now
                if stopping or batch.due(now):
                    try:
                        written = batch.commit(conn)
                        self.events_written += written.get("mouse", 0)
                        self.hid_reports_written += written.get("hid", 0)
                        self.key_events_written += written["key"]
                    except Exception as exc:  # kept and retried on the next flush
                        self.callback_errors += 1
                        self.last_error = repr(exc)

            if stopping:
                return


# --------------------------------------------------------------------------
# CLI
# --------------------------------------------------------------------------

def main():
    parser = argparse.ArgumentParser(description="Record raw mouse input to SQLite.")
    parser.add_argument("--db", default=DEFAULT_DB, help=f"database path (default: {DEFAULT_DB})")
    parser.add_argument("--broadcast", action="store_true", help="stream cursor positions to visualizer.py")
    parser.add_argument("--duration", type=float, default=None, help="stop after this many seconds")
    args = parser.parse_args()

    cap = Capture(args.db, broadcast=args.broadcast).start()
    pointer = cap._system["pointer"]
    print(f"Recording session {cap.session_id} to {args.db}")
    print(f"  pointer speed {pointer['speed']}/20, enhance pointer precision "
          f"{'ON' if pointer['enhance_pointer_precision'] else 'off'}, DPI awareness {cap.dpi_awareness}")
    print("  Ctrl+C to stop.")

    started = time.monotonic()
    last_count, last_t = 0, started
    try:
        while cap.is_alive():
            time.sleep(0.25)
            now = time.monotonic()
            if args.duration and now - started >= args.duration:
                break
            if now - last_t >= 5:
                rate = (cap.events_received - last_count) / (now - last_t)
                print(f"  {cap.events_received:>9} pointer events  ({rate:6.0f}/s last 5s)  "
                      f"{cap.hid_reports_received:>9} touchpad reports  "
                      f"devices: {len(cap.devices)}  errors: {cap.callback_errors}")
                last_count, last_t = cap.events_received, now
    except KeyboardInterrupt:
        pass
    finally:
        cap.stop()
        print(f"Stopped. {cap.events_written} pointer events and {cap.hid_reports_written} "
              f"touchpad reports written to session {cap.session_id}.")
        if cap.last_error:
            print(f"  last callback error: {cap.last_error}")


if __name__ == "__main__":
    main()

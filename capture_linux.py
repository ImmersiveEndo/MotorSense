"""Linux input recorder: reads the kernel's input devices (/dev/input/event*) directly.

Touchpads report every finger's position in their own units with the number of units per mm
(multi-touch protocol B), so movements are measured in real millimetres, as on Windows.
Mice report raw relative counts before any pointer acceleration. Event times are the kernel's.

Reading /dev/input needs permission: the user has to be in the 'input' group
(sudo usermod -aG input $USER, then sign out and in). Until then MotorSense runs, says so on
the Overview page, and checks again every few seconds. It only ever reads: other programs
receive input as normal.

Which app is in front comes from X11 (_NET_ACTIVE_WINDOW). Wayland doesn't let other programs
see that, so under Wayland every moment counts as ordinary use (games can still be left out
with Gaming mode in the tray menu).
"""

import array
import errno
import os
import select
import shutil
import struct
import subprocess
import time

from capture_common import (HWHEEL, LEFT_DOWN, LEFT_UP, MIDDLE_DOWN, MIDDLE_UP, RIGHT_DOWN, RIGHT_UP, WHEEL,
                            WHEEL_DELTA, CaptureBase, executable_name)

EVENT = struct.Struct("llHHi")           # struct input_event: timeval, type, code, value
EV_SYN, EV_KEY, EV_REL, EV_ABS = 0, 1, 2, 3
SYN_REPORT, SYN_DROPPED = 0, 3
REL_X, REL_Y, REL_HWHEEL, REL_WHEEL = 0, 1, 6, 8
BTN_LEFT, BTN_RIGHT, BTN_MIDDLE = 0x110, 0x111, 0x112
BTN_TOOL_FINGER = 0x145
ABS_MT_SLOT, ABS_MT_POSITION_X, ABS_MT_POSITION_Y, ABS_MT_TOOL_TYPE, ABS_MT_TRACKING_ID = 0x2f, 0x35, 0x36, 0x37, 0x39
MT_TOOL_PALM = 2
INPUT_PROP_DIRECT = 1                     # a touchscreen, not a touchpad
KEY_A, KEY_Z, KEY_SPACE = 30, 44, 57
MODIFIER_KEYS = {29, 42, 54, 56, 58, 97, 100, 125, 126}   # Ctrl, Shift, Alt, Caps Lock, Super
BUTTONS = {BTN_LEFT: (LEFT_DOWN, LEFT_UP), BTN_RIGHT: (RIGHT_DOWN, RIGHT_UP), BTN_MIDDLE: (MIDDLE_DOWN, MIDDLE_UP)}
RESCAN_S = 3.0
CLOCK_MONOTONIC = 1


def _ioc(direction, nr, size):
    return (direction << 30) | (size << 16) | (ord("E") << 8) | nr


def _read_ioctl(fd, nr, size):
    import fcntl
    buf = array.array("B", bytes(size))
    fcntl.ioctl(fd, _ioc(2, nr, size), buf, True)
    return buf.tobytes()


def _bits(fd, ev_type, count):
    """Set of codes the device supports for an event type (EVIOCGBIT)."""
    data = _read_ioctl(fd, 0x20 + ev_type, (count + 7) // 8)
    return {i for i in range(count) if data[i // 8] >> (i % 8) & 1}


def _props(fd):
    """Device properties (EVIOCGPROP), e.g. INPUT_PROP_DIRECT for touchscreens."""
    try:
        data = _read_ioctl(fd, 0x09, 4)
    except OSError:
        return set()
    return {i for i in range(32) if data[i // 8] >> (i % 8) & 1}


def _absinfo(fd, code):
    """(min, max, resolution) of an absolute axis (EVIOCGABS); resolution is units per mm."""
    value, lo, hi, fuzz, flat, res = struct.unpack("6i", _read_ioctl(fd, 0x40 + code, 24))
    return lo, hi, res


def describe(fd):
    """('touchpad' | 'mouse' | 'keyboard' | None, name, info) for an open event device."""
    name = _read_ioctl(fd, 0x06, 256).split(b"\0", 1)[0].decode(errors="replace")
    try:
        phys = _read_ioctl(fd, 0x07, 256).split(b"\0", 1)[0].decode(errors="replace")
    except OSError:
        phys = ""
    bus, vendor, product, version = struct.unpack("4H", _read_ioctl(fd, 0x02, 8))
    types = _bits(fd, 0, 32)
    keys = _bits(fd, EV_KEY, 0x300) if EV_KEY in types else set()
    info = {"name": name, "phys": phys, "vendor": f"{vendor:04x}", "product": f"{product:04x}", "backend": "evdev"}
    if EV_ABS in types:
        absolute = _bits(fd, EV_ABS, 64)
        props = _props(fd)
        if {ABS_MT_POSITION_X, ABS_MT_POSITION_Y} <= absolute and BTN_TOOL_FINGER in keys \
                and INPUT_PROP_DIRECT not in props:
            axes = {}
            for axis, code in (("x", ABS_MT_POSITION_X), ("y", ABS_MT_POSITION_Y)):
                lo, hi, res = _absinfo(fd, code)
                axes[axis] = {"min": lo, "max": hi, "counts_per_mm": res or None,
                              "size_mm": round((hi - lo) / res, 1) if res else None}
            info["touchpad"] = {"axes": axes}
            return "touchpad", name, info
    if EV_REL in types and {REL_X, REL_Y} <= _bits(fd, EV_REL, 16) and BTN_LEFT in keys:
        return "mouse", name, info
    if {KEY_A, KEY_Z, KEY_SPACE} <= keys:
        return "keyboard", name, info
    return None, name, info


class _Device:
    def __init__(self, path, fd, kind, name, info):
        self.path, self.fd, self.kind, self.name, self.info = path, fd, kind, name, info
        self.dx = self.dy = self.buttons = self.wheel = 0
        self.slot = 0
        self.slots = {}             # slot -> {"id", "x", "y", "palm"}
        self.ended = []             # contacts lifted in the current frame
        self.mt_changed = False


class Capture(CaptureBase):
    BACKEND = "linux-evdev"

    def _input_loop(self):
        self._open = {}                       # fd -> _Device
        self._skipped = set()                 # paths that aren't input we record
        self._denied = set()
        self._mono_offset = time.perf_counter_ns() - time.monotonic_ns()
        self._scan()
        self._ready.set()
        next_scan = time.monotonic() + RESCAN_S
        while not self._stop.is_set():
            fds = list(self._open)
            try:
                readable = select.select(fds, [], [], 0.5)[0] if fds else []
            except (OSError, ValueError):
                readable = []
            if not fds:
                self._stop.wait(0.5)
            for fd in readable:
                self._read(self._open.get(fd))
            if time.monotonic() >= next_scan:
                next_scan = time.monotonic() + RESCAN_S
                self._scan()
        for dev in list(self._open.values()):
            os.close(dev.fd)

    def _scan(self):
        try:
            paths = sorted(os.path.join("/dev/input", p) for p in os.listdir("/dev/input") if p.startswith("event"))
        except OSError:
            paths = []
        known = {d.path for d in self._open.values()}
        for path in paths:
            if path in known or path in self._skipped:
                continue
            try:
                fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK)
            except OSError as exc:
                if exc.errno in (errno.EACCES, errno.EPERM):
                    self._denied.add(path)
                continue
            self._denied.discard(path)
            try:
                kind, name, info = describe(fd)
            except OSError:
                kind = None
            if kind is None or (kind == "keyboard" and not self.keyboard):
                os.close(fd)
                self._skipped.add(path)
                continue
            try:
                import fcntl
                fcntl.ioctl(fd, _ioc(1, 0xA0, 4), struct.pack("i", CLOCK_MONOTONIC))   # EVIOCSCLOCKID
            except OSError:
                pass
            dev = _Device(path, fd, kind, name, info)
            self._open[fd] = dev
            label = f"{name} [{info['vendor']}:{info['product']}] {info.get('phys', '')}".strip()
            self.add_device(path, label, info)
            self.context("device_arrival", label)
        recording = any(d.kind in ("touchpad", "mouse") for d in self._open.values())
        if self._denied and not recording:
            self.permission_problem = (
                "MotorSense isn't allowed to read your mouse or touchpad yet. In a terminal run: "
                "sudo usermod -aG input $USER, then sign out and back in.")
        else:
            self.permission_problem = None

    def _read(self, dev):
        if dev is None:
            return
        try:
            data = os.read(dev.fd, EVENT.size * 256)
        except BlockingIOError:
            return
        except OSError:                       # unplugged
            del self._open[dev.fd]
            os.close(dev.fd)
            self.context("device_removal", self.devices.get(dev.path))
            return
        for off in range(0, len(data) - EVENT.size + 1, EVENT.size):
            sec, usec, etype, code, value = EVENT.unpack_from(data, off)
            t_ns = sec * 10**9 + usec * 1000 + self._mono_offset - self.start_perf_ns
            self._event(dev, t_ns, etype, code, value)

    def _event(self, dev, t_ns, etype, code, value):
        if etype == EV_SYN:
            if code == SYN_REPORT:
                self._frame(dev, t_ns)
            elif code == SYN_DROPPED:         # the kernel's buffer overflowed: start clean
                dev.slots.clear()
                dev.ended.clear()
                dev.dx = dev.dy = dev.buttons = dev.wheel = 0
            return
        if dev.kind == "keyboard":
            if etype == EV_KEY and value in (0, 1):
                self.key(t_ns, dev.path, code, value == 1, code in MODIFIER_KEYS)
            return
        if etype == EV_REL:
            if code == REL_X:
                dev.dx += value
            elif code == REL_Y:
                dev.dy += value
            elif code == REL_WHEEL:
                self.mouse(t_ns, dev.path, button_flags=WHEEL, button_data=value * WHEEL_DELTA)
            elif code == REL_HWHEEL:
                self.mouse(t_ns, dev.path, button_flags=HWHEEL, button_data=value * WHEEL_DELTA)
        elif etype == EV_KEY and code in BUTTONS and value in (0, 1):
            dev.buttons |= BUTTONS[code][0 if value else 1]
        elif etype == EV_ABS and dev.kind == "touchpad":
            if code == ABS_MT_SLOT:
                dev.slot = value
                return
            s = dev.slots.setdefault(dev.slot, {"id": -1, "x": 0, "y": 0, "palm": False})
            dev.mt_changed = True
            if code == ABS_MT_TRACKING_ID:
                if value < 0 and s["id"] >= 0:
                    dev.ended.append((s["id"], s["x"], s["y"], False))
                s["id"] = value
            elif code == ABS_MT_POSITION_X:
                s["x"] = value
            elif code == ABS_MT_POSITION_Y:
                s["y"] = value
            elif code == ABS_MT_TOOL_TYPE:
                s["palm"] = value == MT_TOOL_PALM

    def _frame(self, dev, t_ns):
        if dev.dx or dev.dy or dev.buttons:
            self.mouse(t_ns, dev.path, dev.dx, dev.dy, dev.buttons)
            dev.dx = dev.dy = dev.buttons = 0
        if dev.kind == "touchpad" and dev.mt_changed:
            active = [(s["id"], s["x"], s["y"], True) for s in dev.slots.values() if s["id"] >= 0 and not s["palm"]]
            self.touch_frame(t_ns, dev.path, active + dev.ended)
            dev.ended = []
            dev.mt_changed = False

    # ---- which app is in front (X11) ------------------------------------

    def _xprop(self, *args):
        if not shutil.which("xprop") or not os.environ.get("DISPLAY"):
            return ""
        try:
            return subprocess.run(["xprop", *args], capture_output=True, text=True, timeout=1).stdout
        except (OSError, subprocess.SubprocessError):
            return ""

    def _active_window(self):
        out = self._xprop("-root", "_NET_ACTIVE_WINDOW")
        wid = out.rsplit(" ", 1)[-1].strip() if "#" in out else ""
        return wid if wid not in ("", "0x0") else None

    def foreground(self):
        wid = self._active_window()
        if not wid:
            return None, None
        out = self._xprop("-id", wid, "_NET_WM_PID")
        try:
            pid = int(out.rsplit("=", 1)[-1])
            path = os.readlink(f"/proc/{pid}/exe")
        except (ValueError, OSError):
            return None, None
        return executable_name(path), path

    def window_flags(self):
        wid = self._active_window()
        state = self._xprop("-id", wid, "_NET_WM_STATE") if wid else ""
        return {"fullscreen": "_NET_WM_STATE_FULLSCREEN" in state, "hidden": False, "clipped": False}

    def system_snapshot(self):
        snap = super().system_snapshot()
        snap["session_type"] = os.environ.get("XDG_SESSION_TYPE")
        snap["desktop"] = os.environ.get("XDG_CURRENT_DESKTOP")
        return snap

"""macOS input recorder.

Trackpad: every finger's position, from Apple's MultitouchSupport framework (private, but stable
for well over a decade and used by many trackpad utilities). Positions are converted to
hundredths of a millimetre using the trackpad's own surface size, so movements are measured in
real millimetres, as on Windows and Linux.

Mouse clicks and movement, and (opt-in) keystroke timing: a listen-only Quartz event tap. That
needs the Input Monitoring permission (System Settings > Privacy & Security > Input Monitoring);
macOS asks the first time. Until it's given, trackpad recording still works, the Overview page
says what's missing, and MotorSense checks again every few seconds. Pointer movement made while a
finger is on the trackpad is the trackpad's, already recorded directly, so it isn't stored twice.
Mouse movement on macOS is the system's pointer delta, so (like a Windows mouse) it's measured in
nominal units rather than millimetres.

Which app is in front: NSWorkspace (the app's executable name only, never window titles).
"""

import ctypes
import ctypes.util
import os
import time

from capture_common import (HWHEEL, LEFT_DOWN, LEFT_UP, MIDDLE_DOWN, MIDDLE_UP, RIGHT_DOWN, RIGHT_UP, WHEEL,
                            WHEEL_DELTA, CaptureBase, executable_name)

MT_PATH = "/System/Library/PrivateFrameworks/MultitouchSupport.framework/MultitouchSupport"
TOUCHING, BREAKING = (3, 4), 5          # MTTouchState: makeTouch, touching / breakTouch
MODIFIER_KEYCODES = {54, 55, 56, 57, 58, 59, 60, 61, 62, 63}
TAP_RETRY_S = 5.0
LISTEN_EVENT = 1                         # kIOHIDRequestTypeListenEvent


class _Vector(ctypes.Structure):
    _fields_ = [("x", ctypes.c_float), ("y", ctypes.c_float), ("vx", ctypes.c_float), ("vy", ctypes.c_float)]


class _Touch(ctypes.Structure):
    _fields_ = [("frame", ctypes.c_int32), ("timestamp", ctypes.c_double), ("identifier", ctypes.c_int32),
                ("state", ctypes.c_int32), ("finger_id", ctypes.c_int32), ("hand_id", ctypes.c_int32),
                ("normalized", _Vector), ("z_total", ctypes.c_float), ("field9", ctypes.c_int32),
                ("angle", ctypes.c_float), ("major_axis", ctypes.c_float), ("minor_axis", ctypes.c_float),
                ("absolute", _Vector), ("field14", ctypes.c_int32), ("field15", ctypes.c_int32),
                ("z_density", ctypes.c_float)]


_CALLBACK = ctypes.CFUNCTYPE(ctypes.c_int, ctypes.c_void_p, ctypes.POINTER(_Touch), ctypes.c_int,
                             ctypes.c_double, ctypes.c_int)


def input_monitoring_allowed(ask=False):
    """True / False / None (unknown) for the Input Monitoring permission; ask=True shows the prompt."""
    try:
        iokit = ctypes.CDLL(ctypes.util.find_library("IOKit"))
        iokit.IOHIDCheckAccess.restype = ctypes.c_uint
        iokit.IOHIDCheckAccess.argtypes = [ctypes.c_uint]
        state = iokit.IOHIDCheckAccess(LISTEN_EVENT)          # 0 granted, 1 denied, 2 not asked yet
        if state == 2 and ask:
            iokit.IOHIDRequestAccess.restype = ctypes.c_bool
            iokit.IOHIDRequestAccess.argtypes = [ctypes.c_uint]
            return bool(iokit.IOHIDRequestAccess(LISTEN_EVENT))
        return {0: True, 1: False}.get(state)
    except (OSError, AttributeError):
        return None


class Capture(CaptureBase):
    BACKEND = "macos"

    def _input_loop(self):
        self._touching = False
        self._trackpads = []
        self._keys_held = set()
        self._start_trackpads()
        input_monitoring_allowed(ask=True)
        import Quartz
        self._Q = Quartz
        tap = self._make_tap()
        self._ready.set()
        next_try = time.monotonic() + TAP_RETRY_S
        while not self._stop.is_set():
            if tap is None:
                self._stop.wait(0.5)
                if time.monotonic() >= next_try:
                    next_try = time.monotonic() + TAP_RETRY_S
                    tap = self._make_tap()
            else:
                Quartz.CFRunLoopRunInMode(Quartz.kCFRunLoopDefaultMode, 0.5, False)
        self._stop_trackpads()
        if tap is not None:
            Quartz.CGEventTapEnable(tap, False)

    # ---- trackpad (MultitouchSupport) -----------------------------------

    def _start_trackpads(self):
        try:
            mt = ctypes.CDLL(MT_PATH)
            cf = ctypes.CDLL(ctypes.util.find_library("CoreFoundation"))
        except OSError as exc:
            self.last_error = f"Trackpad framework unavailable: {exc}"
            return
        mt.MTDeviceCreateList.restype = ctypes.c_void_p
        cf.CFArrayGetCount.argtypes = [ctypes.c_void_p]
        cf.CFArrayGetCount.restype = ctypes.c_long
        cf.CFArrayGetValueAtIndex.argtypes = [ctypes.c_void_p, ctypes.c_long]
        cf.CFArrayGetValueAtIndex.restype = ctypes.c_void_p
        mt.MTRegisterContactFrameCallback.argtypes = [ctypes.c_void_p, _CALLBACK]
        mt.MTDeviceStart.argtypes = [ctypes.c_void_p, ctypes.c_int]
        mt.MTDeviceStop.argtypes = [ctypes.c_void_p]
        mt.MTDeviceGetSensorSurfaceDimensions.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_int),
                                                          ctypes.POINTER(ctypes.c_int)]
        mt.MTDeviceIsBuiltIn.argtypes = [ctypes.c_void_p]
        mt.MTDeviceIsBuiltIn.restype = ctypes.c_bool
        self._mt = mt
        devices = mt.MTDeviceCreateList()
        if not devices:
            return
        self._callback = _CALLBACK(self._on_frame)          # keep a reference: called from MT's thread
        self._sizes = {}
        for i in range(cf.CFArrayGetCount(devices)):
            dev = cf.CFArrayGetValueAtIndex(devices, i)
            w, h = ctypes.c_int(), ctypes.c_int()
            mt.MTDeviceGetSensorSurfaceDimensions(dev, ctypes.byref(w), ctypes.byref(h))   # 1/100 mm
            if w.value <= 0 or h.value <= 0:
                continue
            built_in = mt.MTDeviceIsBuiltIn(dev)
            handle = f"trackpad:{i}"
            name = "Built-in trackpad" if built_in else f"External trackpad {i}"
            info = {"name": name, "backend": "MultitouchSupport", "built_in": built_in,
                    "touchpad": {"axes": {"x": {"counts_per_mm": 100, "size_mm": w.value / 100},
                                          "y": {"counts_per_mm": 100, "size_mm": h.value / 100}}}}
            self._sizes[dev] = (handle, w.value, h.value)
            self.add_device(handle, name, info)
            mt.MTRegisterContactFrameCallback(dev, self._callback)
            mt.MTDeviceStart(dev, 0)
            self._trackpads.append(dev)
        self._had_contacts = {}

    def _stop_trackpads(self):
        for dev in self._trackpads:
            try:
                self._mt.MTDeviceStop(dev)
            except Exception:
                pass

    def _on_frame(self, device, touches, count, timestamp, frame):
        try:
            t_ns = self._now_ns()
            handle, w, h = self._sizes.get(device, (None, 0, 0))
            if handle is None:
                return 0
            contacts = []
            for i in range(count):
                tch = touches[i]
                if tch.state in TOUCHING or tch.state == BREAKING:
                    contacts.append((tch.identifier, round(tch.normalized.x * w), round((1 - tch.normalized.y) * h),
                                     tch.state in TOUCHING))
            active = any(c[3] for c in contacts)
            self._touching = active
            if contacts or self._had_contacts.get(handle):
                self.touch_frame(t_ns, handle, contacts)
            self._had_contacts[handle] = bool(contacts)
        except Exception as exc:                 # never raise into the framework's thread
            self.callback_errors += 1
            self.last_error = repr(exc)
        return 0

    # ---- mouse and keyboard (Quartz event tap) --------------------------

    def _make_tap(self):
        Q = self._Q
        kinds = [Q.kCGEventMouseMoved, Q.kCGEventLeftMouseDown, Q.kCGEventLeftMouseUp, Q.kCGEventRightMouseDown,
                 Q.kCGEventRightMouseUp, Q.kCGEventOtherMouseDown, Q.kCGEventOtherMouseUp,
                 Q.kCGEventLeftMouseDragged, Q.kCGEventRightMouseDragged, Q.kCGEventOtherMouseDragged,
                 Q.kCGEventScrollWheel]
        if self.keyboard:
            kinds += [Q.kCGEventKeyDown, Q.kCGEventKeyUp, Q.kCGEventFlagsChanged]
        mask = 0
        for k in kinds:
            mask |= Q.CGEventMaskBit(k)
        self._tap_callback = self._on_event
        tap = Q.CGEventTapCreate(Q.kCGSessionEventTap, Q.kCGHeadInsertEventTap, Q.kCGEventTapOptionListenOnly,
                                 mask, self._tap_callback, None)
        if tap is None:
            self.permission_problem = (
                "MotorSense can't see mouse clicks and movement yet. Allow it in System Settings > Privacy & "
                "Security > Input Monitoring (then quit and reopen MotorSense). Trackpad recording works "
                "meanwhile.")
            return None
        self.permission_problem = None
        if "quartz-pointer" not in self.devices:
            self.add_device("quartz-pointer", "Pointer (Quartz)", {"name": "Pointer (Quartz)", "backend": "quartz"})
            if self.keyboard:
                self.add_device("quartz-keyboard", "Keyboard (Quartz)", {"name": "Keyboard", "backend": "quartz"})
        source = Q.CFMachPortCreateRunLoopSource(None, tap, 0)
        Q.CFRunLoopAddSource(Q.CFRunLoopGetCurrent(), source, Q.kCFRunLoopCommonModes)
        Q.CGEventTapEnable(tap, True)
        self._tap = tap
        return tap

    def _on_event(self, proxy, etype, event, refcon):
        Q = self._Q
        try:
            t_ns = self._now_ns()
            if etype in (Q.kCGEventTapDisabledByTimeout, Q.kCGEventTapDisabledByUserInput):
                Q.CGEventTapEnable(self._tap, True)
                return event
            if etype in (Q.kCGEventKeyDown, Q.kCGEventKeyUp, Q.kCGEventFlagsChanged):
                code = Q.CGEventGetIntegerValueField(event, Q.kCGKeyboardEventKeycode)
                if etype == Q.kCGEventFlagsChanged:
                    down = code not in self._keys_held
                else:
                    down = etype == Q.kCGEventKeyDown
                (self._keys_held.add if down else self._keys_held.discard)(code)
                self.key(t_ns, "quartz-keyboard", code, down, code in MODIFIER_KEYCODES)
                return event
            buttons = {Q.kCGEventLeftMouseDown: LEFT_DOWN, Q.kCGEventLeftMouseUp: LEFT_UP,
                       Q.kCGEventRightMouseDown: RIGHT_DOWN, Q.kCGEventRightMouseUp: RIGHT_UP,
                       Q.kCGEventOtherMouseDown: MIDDLE_DOWN, Q.kCGEventOtherMouseUp: MIDDLE_UP}
            if etype in buttons:
                self.mouse(t_ns, "quartz-pointer", button_flags=buttons[etype])
            elif etype == Q.kCGEventScrollWheel:
                dy = Q.CGEventGetIntegerValueField(event, Q.kCGScrollWheelEventDeltaAxis1)
                dx = Q.CGEventGetIntegerValueField(event, Q.kCGScrollWheelEventDeltaAxis2)
                if dy:
                    self.mouse(t_ns, "quartz-pointer", button_flags=WHEEL, button_data=dy * WHEEL_DELTA)
                if dx:
                    self.mouse(t_ns, "quartz-pointer", button_flags=HWHEEL, button_data=dx * WHEEL_DELTA)
            elif not self._touching:              # trackpad movement is recorded from the trackpad itself
                dx = Q.CGEventGetIntegerValueField(event, Q.kCGMouseEventDeltaX)
                dy = Q.CGEventGetIntegerValueField(event, Q.kCGMouseEventDeltaY)
                if dx or dy:
                    self.mouse(t_ns, "quartz-pointer", dx, dy)
        except Exception as exc:
            self.callback_errors += 1
            self.last_error = repr(exc)
        return event

    # ---- which app is in front ------------------------------------------

    def foreground(self):
        try:
            from AppKit import NSWorkspace
            app = NSWorkspace.sharedWorkspace().frontmostApplication()
            url = app.executableURL() if app is not None else None
            path = url.path() if url is not None else None
        except Exception:
            return None, None
        return executable_name(path), path

    def system_snapshot(self):
        snap = super().system_snapshot()
        snap["input_monitoring"] = input_monitoring_allowed()
        snap["mac_version"] = os.uname().release
        return snap

"""Decode Windows Precision Touchpad HID reports.

capture.py stores every touchpad HID report as raw bytes, plus the device's
"preparsed data" (Windows' compiled form of the HID report descriptor). This
module turns those bytes back into finger contacts using hid.dll, so decoding
can happen any time later without having lost anything at capture time.

Precision touchpad reports (HID usage page 0x0D, usage 0x05) contain:
  * contact count and a hardware scan time (100 us units)
  * one logical collection per finger slot with contact id, tip switch
    (touching or not), confidence (not a palm), and X / Y in device units
"""

import ctypes
from ctypes import wintypes

hid = ctypes.WinDLL("hid")

HIDP_INPUT = 0
HIDP_STATUS_SUCCESS = 0x00110000

PAGE_GENERIC = 0x01
PAGE_DIGITIZER = 0x0D
USAGE_X = 0x30
USAGE_Y = 0x31
USAGE_TIP_SWITCH = 0x42
USAGE_CONFIDENCE = 0x47
USAGE_CONTACT_ID = 0x51
USAGE_CONTACT_COUNT = 0x54
USAGE_SCAN_TIME = 0x56


class HIDP_CAPS(ctypes.Structure):
    _fields_ = [
        ("Usage", wintypes.USHORT),
        ("UsagePage", wintypes.USHORT),
        ("InputReportByteLength", wintypes.USHORT),
        ("OutputReportByteLength", wintypes.USHORT),
        ("FeatureReportByteLength", wintypes.USHORT),
        ("Reserved", wintypes.USHORT * 17),
        ("NumberLinkCollectionNodes", wintypes.USHORT),
        ("NumberInputButtonCaps", wintypes.USHORT),
        ("NumberInputValueCaps", wintypes.USHORT),
        ("NumberInputDataIndices", wintypes.USHORT),
        ("NumberOutputButtonCaps", wintypes.USHORT),
        ("NumberOutputValueCaps", wintypes.USHORT),
        ("NumberOutputDataIndices", wintypes.USHORT),
        ("NumberFeatureButtonCaps", wintypes.USHORT),
        ("NumberFeatureValueCaps", wintypes.USHORT),
        ("NumberFeatureDataIndices", wintypes.USHORT),
    ]


class _VALUE_CAPS_RANGE(ctypes.Structure):
    _fields_ = [(n, wintypes.USHORT) for n in (
        "UsageMin", "UsageMax", "StringMin", "StringMax",
        "DesignatorMin", "DesignatorMax", "DataIndexMin", "DataIndexMax")]


class _VALUE_CAPS_NOT_RANGE(ctypes.Structure):
    _fields_ = [(n, wintypes.USHORT) for n in (
        "Usage", "Reserved1", "StringIndex", "Reserved2",
        "DesignatorIndex", "Reserved3", "DataIndex", "Reserved4")]


class _VALUE_CAPS_UNION(ctypes.Union):
    _fields_ = [("Range", _VALUE_CAPS_RANGE), ("NotRange", _VALUE_CAPS_NOT_RANGE)]


class HIDP_VALUE_CAPS(ctypes.Structure):
    _anonymous_ = ("u",)
    _fields_ = [
        ("UsagePage", wintypes.USHORT),
        ("ReportID", ctypes.c_ubyte),
        ("IsAlias", ctypes.c_ubyte),
        ("BitField", wintypes.USHORT),
        ("LinkCollection", wintypes.USHORT),
        ("LinkUsage", wintypes.USHORT),
        ("LinkUsagePage", wintypes.USHORT),
        ("IsRange", ctypes.c_ubyte),
        ("IsStringRange", ctypes.c_ubyte),
        ("IsDesignatorRange", ctypes.c_ubyte),
        ("IsAbsolute", ctypes.c_ubyte),
        ("HasNull", ctypes.c_ubyte),
        ("Reserved", ctypes.c_ubyte),
        ("BitSize", wintypes.USHORT),
        ("ReportCount", wintypes.USHORT),
        ("Reserved2", wintypes.USHORT * 5),
        ("UnitsExp", wintypes.ULONG),
        ("Units", wintypes.ULONG),
        ("LogicalMin", wintypes.LONG),
        ("LogicalMax", wintypes.LONG),
        ("PhysicalMin", wintypes.LONG),
        ("PhysicalMax", wintypes.LONG),
        ("u", _VALUE_CAPS_UNION),
    ]


hid.HidP_GetCaps.restype = wintypes.LONG
hid.HidP_GetCaps.argtypes = [ctypes.c_void_p, ctypes.POINTER(HIDP_CAPS)]
hid.HidP_GetValueCaps.restype = wintypes.LONG
hid.HidP_GetValueCaps.argtypes = [ctypes.c_int, ctypes.POINTER(HIDP_VALUE_CAPS),
                                  ctypes.POINTER(wintypes.USHORT), ctypes.c_void_p]
hid.HidP_GetUsageValue.restype = wintypes.LONG
hid.HidP_GetUsageValue.argtypes = [ctypes.c_int, wintypes.USHORT, wintypes.USHORT, wintypes.USHORT,
                                   ctypes.POINTER(wintypes.ULONG), ctypes.c_void_p,
                                   ctypes.c_char_p, wintypes.ULONG]
hid.HidP_GetUsages.restype = wintypes.LONG
hid.HidP_GetUsages.argtypes = [ctypes.c_int, wintypes.USHORT, wintypes.USHORT,
                               ctypes.POINTER(wintypes.USHORT), ctypes.POINTER(wintypes.ULONG),
                               ctypes.c_void_p, ctypes.c_char_p, wintypes.ULONG]


def _unit_exponent(nibble):
    """HID unit exponents are a signed 4-bit value (0xE == -2)."""
    nibble &= 0xF
    return nibble - 16 if nibble >= 8 else nibble


def _mm_per_physical_unit(units, units_exp):
    system = units & 0xF
    length = (units >> 4) & 0xF
    if length != 1:
        return None
    scale = 10.0 ** _unit_exponent(units_exp)
    if system == 1:      # SI linear: centimetres
        return 10.0 * scale
    if system == 3:      # English linear: inches
        return 25.4 * scale
    return None


class TouchpadDecoder:
    """Built from a device's preparsed data (bytes)."""

    def __init__(self, preparsed: bytes):
        self._pp_buf = ctypes.create_string_buffer(preparsed, len(preparsed))
        self._pp = ctypes.cast(self._pp_buf, ctypes.c_void_p)
        caps = HIDP_CAPS()
        if hid.HidP_GetCaps(self._pp, ctypes.byref(caps)) != HIDP_STATUS_SUCCESS:
            raise ValueError("invalid preparsed data")
        self.caps = caps
        n = wintypes.USHORT(caps.NumberInputValueCaps)
        vcaps = (HIDP_VALUE_CAPS * max(1, n.value))()
        hid.HidP_GetValueCaps(HIDP_INPUT, vcaps, ctypes.byref(n), self._pp)
        self.value_caps = list(vcaps[: n.value])

        self.finger_links = sorted({c.LinkCollection for c in self.value_caps
                                    if c.UsagePage == PAGE_GENERIC and self._usage(c) == USAGE_X})
        self.contact_count_link = self._link_for(PAGE_DIGITIZER, USAGE_CONTACT_COUNT)
        self.scan_time_link = self._link_for(PAGE_DIGITIZER, USAGE_SCAN_TIME)
        self.max_buttons = 64

    @staticmethod
    def _usage(c):
        return c.Range.UsageMin if c.IsRange else c.NotRange.Usage

    def _link_for(self, page, usage):
        for c in self.value_caps:
            if c.UsagePage == page and self._usage(c) == usage:
                return c.LinkCollection
        return None

    def axis_info(self):
        """Logical/physical ranges of X and Y, and device resolution in counts per mm."""
        out = {}
        for c in self.value_caps:
            if c.UsagePage != PAGE_GENERIC or c.LinkCollection != (self.finger_links or [None])[0]:
                continue
            name = {USAGE_X: "x", USAGE_Y: "y"}.get(self._usage(c))
            if not name:
                continue
            entry = {
                "logical": [c.LogicalMin, c.LogicalMax],
                "physical": [c.PhysicalMin, c.PhysicalMax],
                "units": c.Units,
                "units_exp": c.UnitsExp,
            }
            mm = _mm_per_physical_unit(c.Units, c.UnitsExp)
            if mm and c.PhysicalMax > c.PhysicalMin:
                size_mm = (c.PhysicalMax - c.PhysicalMin) * mm
                entry["size_mm"] = round(size_mm, 2)
                entry["counts_per_mm"] = round((c.LogicalMax - c.LogicalMin) / size_mm, 3)
            out[name] = entry
        return out

    def summary(self):
        return {
            "usage_page": self.caps.UsagePage,
            "usage": self.caps.Usage,
            "input_report_bytes": self.caps.InputReportByteLength,
            "finger_slots": len(self.finger_links),
            "axes": self.axis_info(),
        }

    def _value(self, page, link, usage, report):
        v = wintypes.ULONG()
        status = hid.HidP_GetUsageValue(HIDP_INPUT, page, link, usage, ctypes.byref(v),
                                        self._pp, report, len(report))
        return v.value if status == HIDP_STATUS_SUCCESS else None

    def _buttons(self, page, link, report):
        n = wintypes.ULONG(self.max_buttons)
        usages = (wintypes.USHORT * self.max_buttons)()
        status = hid.HidP_GetUsages(HIDP_INPUT, page, link, usages, ctypes.byref(n),
                                    self._pp, report, len(report))
        return set(usages[: n.value]) if status == HIDP_STATUS_SUCCESS else set()

    def decode(self, report: bytes):
        """Returns dict(contact_count, scan_time, contacts=[{id, tip, confidence, x, y}])."""
        contacts = []
        for link in self.finger_links:
            x = self._value(PAGE_GENERIC, link, USAGE_X, report)
            y = self._value(PAGE_GENERIC, link, USAGE_Y, report)
            if x is None or y is None:
                continue
            pressed = self._buttons(PAGE_DIGITIZER, link, report)
            contacts.append({
                "id": self._value(PAGE_DIGITIZER, link, USAGE_CONTACT_ID, report),
                "tip": USAGE_TIP_SWITCH in pressed,
                "confidence": USAGE_CONFIDENCE in pressed,
                "x": x,
                "y": y,
            })
        count = (self._value(PAGE_DIGITIZER, self.contact_count_link, USAGE_CONTACT_COUNT, report)
                 if self.contact_count_link is not None else None)
        scan = (self._value(PAGE_DIGITIZER, self.scan_time_link, USAGE_SCAN_TIME, report)
                if self.scan_time_link is not None else None)
        # Only the first `contact_count` slots are meaningful in a report.
        if count is not None:
            contacts = contacts[:count]
        return {"contact_count": count, "scan_time": scan, "contacts": contacts}

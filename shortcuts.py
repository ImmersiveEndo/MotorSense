"""Keyboard shortcuts: the actions, their default keys, and turning key events into names like "Ctrl+1".

Shortcuts are stored in settings["shortcuts"] as {action: combo or None}; only the ones you've
changed are stored, so new defaults reach everyone else. A combo is written with its modifiers
in a fixed order: "Ctrl+Alt+Shift+K".
"""

import sys

# (action, label, where it works). "flags" actions only work on the Flags page.
ACTIONS = (
    ("page_overview", "Go to Overview", "any"),
    ("page_flags", "Go to Flags", "any"),
    ("page_trends", "Go to Trends", "any"),
    ("page_diary", "Go to Diary", "any"),
    ("page_apps", "Go to Apps", "any"),
    ("page_settings", "Go to Settings", "any"),
    ("refresh", "Refresh", "any"),
    ("close", "Close the window (keeps running in the tray)", "any"),
    ("review_yes", "Flag: yes, it was a tremor", "flags"),
    ("review_no", "Flag: no, it wasn't", "flags"),
    ("review_unsure", "Flag: not sure", "flags"),
    ("review_test", "Flag: I was testing", "flags"),
    ("play", "Replay: play / pause", "flags"),
    ("restart", "Replay: restart", "flags"),
)
LABEL = {a: label for a, label, _ in ACTIONS}
SCOPE = {a: scope for a, _, scope in ACTIONS}

DEFAULTS = {
    "page_overview": "Ctrl+1", "page_flags": "Ctrl+2", "page_trends": "Ctrl+3", "page_diary": "Ctrl+4",
    "page_apps": "Ctrl+5", "page_settings": "Ctrl+6", "refresh": "F5", "close": "Esc",
    "review_yes": "Y", "review_no": "N", "review_unsure": "U", "review_test": "T",
    "play": "Space", "restart": "R",
}

# Keys that already do something everywhere and can't be reassigned.
RESERVED = {
    "Tab": "moving between controls", "Shift+Tab": "moving between controls",
    "Ctrl+Tab": "switching pages", "Ctrl+Shift+Tab": "switching pages",
    "Up": "moving through lists", "Down": "moving through lists", "Left": "moving through lists",
    "Right": "moving through lists", "Enter": "pressing buttons",
    **{f"Alt+{c}": "the Alt+underlined-letter page shortcut" for c in "OFTDAS"},
}

SHIFT, CTRL = 0x0001, 0x0004
ALT = 0x20000 if sys.platform == "win32" else 0x0008     # on Windows 0x0008 is Num Lock, not Alt
MODIFIER_KEYS = {"Shift_L", "Shift_R", "Control_L", "Control_R", "Alt_L", "Alt_R", "Meta_L", "Meta_R",
                 "Super_L", "Super_R", "Win_L", "Win_R", "Caps_Lock", "Num_Lock", "ISO_Level3_Shift"}
NAMES = {"Escape": "Esc", "space": "Space", "Return": "Enter", "Prior": "PageUp", "Next": "PageDown",
         "BackSpace": "Backspace", "ISO_Left_Tab": "Tab"}


def key_name(keysym, keycode=None):
    """A readable, layout-independent name for the key itself (Shift+1 is "1", not "!")."""
    if sys.platform == "win32" and keycode is not None:
        if 0x30 <= keycode <= 0x39 or 0x41 <= keycode <= 0x5A:   # Windows virtual-key codes for 0-9, A-Z
            return chr(keycode)
    if keysym in NAMES:
        return NAMES[keysym]
    if len(keysym) == 1:
        return keysym.upper()
    return keysym[:1].upper() + keysym[1:]


def from_event(keysym, state, keycode=None):
    """"Ctrl+Shift+K" for a key event, or None for a modifier key pressed on its own."""
    if keysym in MODIFIER_KEYS:
        return None
    mods = [name for name, bit in (("Ctrl", CTRL), ("Alt", ALT), ("Shift", SHIFT)) if state & bit]
    return "+".join(mods + [key_name(keysym, keycode)])


def is_plain(combo):
    """A key you'd also type into a text box (a letter, digit or Space, with or without Shift)."""
    key = combo.split("+")[-1]
    return not combo.startswith(("Ctrl+", "Alt+")) and (len(key) == 1 or key == "Space")


def load(settings):
    """{action: combo or None} with your changes on top of the defaults."""
    keys = dict(DEFAULTS)
    for action, combo in (settings.get("shortcuts") or {}).items():
        if action in keys:
            keys[action] = combo
    return keys


def lookup(keys):
    """{combo: action} for the shortcuts that are switched on."""
    return {combo: action for action, combo in keys.items() if combo}


def problem(keys, action, combo):
    """Why combo can't be used for action, or None if it can."""
    if combo in RESERVED:
        return f"{combo} is already used for {RESERVED[combo]}."
    for other, c in keys.items():
        if c == combo and other != action:
            return f"{combo} is already used for \"{LABEL[other]}\"."
    return None


def changed(keys):
    """What to store in settings: only the shortcuts that differ from the defaults."""
    return {a: c for a, c in keys.items() if DEFAULTS.get(a) != c}


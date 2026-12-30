"""MotorSense dashboard (tkinter).

Tabs:
  Overview  current status, learning progress, today's activity
  Flags     flagged moments with a magnified replay of the finger trace and
            its 4-12 Hz component; review each as tremor / not tremor / disregard
  Trends    each feature's daily values against your usual range
  Settings  appearance (theme, text size, font, motion), start with Windows,
            notifications, data retention, delete data

All colours, fonts and sizes come from themes.py via the user's settings.
"""

import ctypes
import json
import logging
import math
import os
import time
import tkinter as tk
import tkinter.font as tkfont
from datetime import date, datetime, timedelta
from tkinter import messagebox, ttk

import numpy as np

import baseline as B
import config
import context
import db
import diary
import model as M
import report
import shortcuts
import system
import themes

HEADLINE = {
    "learning": "Learning your patterns", "ok": "No sustained changes",
    "notice": "A change was noticed", "warning": "Several changes were noticed", "paused": "Recording paused",
}
KIND_LABEL = {"hold_tremor": "Resting tremor", "movement_tremor": "Tremor while moving",
              "trend": "Sustained change", "population": "Outside typical range"}
LEVEL_LABEL = {"likely": "Likely", "uncertain": "Uncertain", "notice": "Notice", "warning": "Warning"}
REVIEW_LABEL = {"unreviewed": "New", "tremor": "Tremor", "not_tremor": "Not tremor", "disregarded": "Disregarded",
                "acknowledged": "Seen", "test": "Test"}
SHOWN = "review != 'disregarded'"           # disregarded flags only reappear under "Recently reviewed"
RECENT_HOURS = 24
# label -> (WHERE clause, parameters, ORDER BY)
FILTERS = {
    "Not reviewed": lambda: ("review = 'unreviewed'", (), "COALESCE(start_wall_ns, created_wall_ns) DESC"),
    f"Recently reviewed ({RECENT_HOURS} h)": lambda: (
        "review != 'unreviewed' AND reviewed_wall_ns >= ?",
        (time.time_ns() - RECENT_HOURS * 3600 * 10**9,), "reviewed_wall_ns DESC"),
    "All": lambda: (SHOWN, (), "COALESCE(start_wall_ns, created_wall_ns) DESC"),
    "Likely tremor": lambda: ("level = 'likely' AND " + SHOWN, (), "COALESCE(start_wall_ns, created_wall_ns) DESC"),
    "Uncertain": lambda: ("level = 'uncertain' AND " + SHOWN, (), "COALESCE(start_wall_ns, created_wall_ns) DESC"),
    "Sustained changes": lambda: ("kind IN ('trend', 'population')", (),
                                  "COALESCE(start_wall_ns, created_wall_ns) DESC"),
}
ALL_CAUGHT_UP = ("All caught up. Anything you've answered (or disregarded) in the last 24 hours is under 'Recently reviewed', "
                 "where you can change your answer.")
DISCLAIMER = ("MotorSense is not a medical device and cannot diagnose Parkinson's disease or any other "
              "condition. Changes in how you use a mouse or touchpad have many ordinary causes. If you are "
              "worried about symptoms such as shaking, stiffness or slowness, talk to a doctor.")
PAGES = (("overview", "Overview"), ("flags", "Flags"), ("trends", "Trends"), ("diary", "Diary"),
         ("apps", "Apps"), ("settings", "Settings"))
_STYLE_GEN = [0]          # ttk elements can't be redefined, so each restyle creates fresh ones
_STYLE_IMAGES = []        # keep the images of the last few generations alive
SCALE_BARS_MM = [0.005, 0.01, 0.02, 0.05, 0.1, 0.2, 0.5, 1, 2, 5, 10, 20, 50]


def _duration(seconds):
    h, m = divmod(int(seconds // 60), 60)
    return f"{h} h {m:02d} m" if h else f"{m} m"


def device_label(name, info):
    if "touchpad" in info:
        return f"Touchpad ({info.get('hid_vendor_id', '?')}:{info.get('hid_product_id', '?')})"
    if name == "<no device handle>":
        return "Touchpad / system pointer"
    if info.get("vid"):
        return f"Mouse ({info['vid']}:{info.get('pid', '?')})"
    return "Mouse"


class Dashboard(tk.Toplevel):
    def __init__(self, master, app):
        super().__init__(master)
        self.app = app
        self.dpi = self.winfo_fpixels("1i") / 96.0      # DPI scale for pixel sizes
        families = set(tkfont.families(self))
        self.theme, self.C, self.ts, self.family, self.autoplay = themes.resolve(app.settings, families)
        self.fonts_available = [f for f in themes.FONTS if f in families]

        self.title(config.APP_NAME)
        self.configure(bg=self.C["bg"])
        self.geometry(self._initial_geometry())
        self.minsize(min(self.px(820), self.winfo_screenwidth()), min(self.px(560), self.winfo_screenheight()))
        self.protocol("WM_DELETE_WINDOW", self.hide)   # closing hides it; the app keeps running

        self._style()
        self.configure(bg=self.C["card"])
        self._build_sidebar()
        # The pages are a notebook whose tab strip is hidden: the sidebar replaces it, while the
        # notebook still gives Ctrl+Tab and Alt+letter switching for free.
        self.nb = ttk.Notebook(self, style="Pages.TNotebook")
        self.nb.pack(side="left", fill="both", expand=True)
        self.tabs = {}
        for key, title in PAGES:
            frame = ttk.Frame(self.nb, padding=(self.sp(28), self.sp(22), self.sp(28), self.sp(18)),
                              style="Card.TFrame")
            self.nb.add(frame, text=title, underline=0)       # Alt+O/F/T/D/A/S
            self.tabs[key] = frame
        self.nb.bind("<<NotebookTabChanged>>", lambda e: self._on_tab())
        self.nb.enable_traversal()                               # Ctrl+Tab / Ctrl+Shift+Tab
        # Every customisable shortcut goes through one handler (see shortcuts.py). <Alt-Key> needs
        # its own binding because the notebook's Alt+letter one would otherwise take precedence.
        self.keys = shortcuts.load(app.settings)
        self._key_actions = shortcuts.lookup(self.keys)
        self._capturing_key = False
        self.bind("<Key>", self._on_key)
        self.bind("<Alt-Key>", self._on_key, add="+")

        self.flag = None          # currently selected flag row (dict)
        self.clip = None          # prepared replay data
        self.playing = False
        self.play_t = 0.0
        self._last_tick = None
        self._wrapping = []

        self._build_overview()
        self._build_flags()
        self._build_trends()
        self._build_diary()
        self._build_apps()
        self._build_settings()
        self.refresh()

    # ---- window placement ------------------------------------------------

    def _initial_geometry(self):
        """Reuse the last position (and size, if the text size hasn't changed); otherwise a default size."""
        import re
        screen_w, screen_h = self.winfo_screenwidth(), self.winfo_screenheight()
        w = min(self.px(960 * self.ts), int(screen_w * 0.92))
        h = min(self.px(740 * self.ts), int(screen_h * 0.88))
        saved = self.app.settings.get("window_geometry") or ""
        m = re.fullmatch(r"(\d+)x(\d+)\+(-?\d+)\+(-?\d+)", saved)
        if not m:
            return f"{w}x{h}"
        sw, sh, x, y = (int(v) for v in m.groups())
        if self.app.settings.get("window_text_size") == self.app.settings.get("text_size"):
            w, h = min(sw, screen_w), min(sh, screen_h)
        # Only reuse the position if the window would still be on a connected screen.
        vx, vy, vw, vh = system.virtual_screen(self)
        if not (vx - w // 2 <= x <= vx + vw - 120 and vy <= y <= vy + vh - 120):
            return f"{w}x{h}"
        return f"{w}x{h}+{x}+{y}"

    def remember_geometry(self):
        if self.winfo_exists() and self.state() == "normal":
            self.app.settings["window_geometry"] = self.geometry()
            self.app.settings["window_text_size"] = self.app.settings.get("text_size")
            config.save_settings(self.app.settings)

    def hide(self):
        self.remember_geometry()
        self.playing = False
        if getattr(self.app, "no_tray", False):
            self.iconify()               # no tray icon to bring it back from: minimise instead
        else:
            self.withdraw()

    # ---- sizing / fonts / styles ----------------------------------------

    def px(self, v):
        """Screen pixels for a size given at 96 DPI."""
        return int(round(v * self.dpi))

    def sp(self, v):
        """Like px(), but also grows with the chosen text size (spacing, click targets)."""
        return int(round(v * self.dpi * self.ts))

    def f(self, size, bold=False):
        return (self.family, int(round(size * self.ts)), "bold") if bold else (self.family, int(round(size * self.ts)))

    def _style(self):
        C = self.C
        s = ttk.Style(self)
        s.theme_use("clam")       # the only built-in ttk theme whose colours can all be set
        base = self.f(10)
        s.configure(".", font=base, background=C["card"], foreground=C["text"], bordercolor=C["border"],
                    lightcolor=C["card"], darkcolor=C["card"], troughcolor=C["bg"], focuscolor=C["accent"],
                    fieldbackground=C["field"], selectbackground=C["select_bg"], selectforeground=C["select_fg"],
                    insertcolor=C["text"], arrowcolor=C["text"])
        s.configure("Card.TFrame", background=C["card"])
        s.configure("TFrame", background=C["card"])
        s.configure("TLabel", background=C["card"], foreground=C["text"])
        s.configure("Muted.TLabel", foreground=C["muted"])
        s.configure("Head.TLabel", font=self.f(16, True))
        s.configure("Sub.TLabel", font=self.f(11, True))
        s.configure("Small.TLabel", font=self.f(9), foreground=C["muted"])
        # Rounded buttons: ordinary, accent (the main action on a page), danger, and sidebar items.
        _STYLE_GEN[0] += 1
        g = _STYLE_GEN[0]
        del _STYLE_IMAGES[:-200]
        hc = self.theme == "high_contrast"
        ring = C["accent"]
        on_accent = C["select_fg"]

        def layout(element):
            return [(element, {"sticky": "nswe", "children": [("Button.padding", {"sticky": "nswe", "children": [
                ("Button.label", {"sticky": "nswe"})]})]})]

        s.layout("TButton", layout(self._button_element(
            s, f"Round{g}.border", C["button"], C["border"], C["grid"], C["faint"], ring)))
        s.configure("TButton", background=C["card"], foreground=C["text"], padding=(self.sp(14), self.sp(6)),
                    anchor="center")
        s.map("TButton", foreground=[("disabled", C["muted"])])
        s.layout("Accent.TButton", layout(self._button_element(
            s, f"Accent{g}.border", C["accent"], C["accent"], C["select_bg"] if not hc else C["accent2"],
            C["select_bg"], C["text"])))
        s.configure("Accent.TButton", foreground=on_accent if hc else "#ffffff", font=self.f(10, True))
        s.map("Accent.TButton", foreground=[("disabled", C["muted"])])
        s.layout("Danger.TButton", layout(self._button_element(
            s, f"Danger{g}.border", C["card"], C["warning"], C["mark"], C["mark"], C["warning"])))
        s.configure("Danger.TButton", foreground=C["warning"])
        s.layout("Nav.TButton", layout(self._button_element(
            s, f"Nav{g}.border", None, None, C["grid"], C["faint"], ring)))
        s.configure("Nav.TButton", background=C["bg"], foreground=C["muted"], anchor="w", font=self.f(11),
                    padding=(self.sp(12), self.sp(7)))
        s.layout("NavOn.TButton", layout(self._button_element(
            s, f"NavOn{g}.border", C["band"], C["band"], C["band"], C["band"], ring)))
        s.configure("NavOn.TButton", background=C["bg"], foreground=C["text"], anchor="w",
                    font=self.f(11, True), padding=(self.sp(12), self.sp(7)))
        for surface, colour in (("Tile", C["bg"]), ("Hero", C["band"])):
            for kind in ("TButton", "Accent.TButton"):
                s.configure(f"{surface}.{kind}", background=colour)
            s.configure(f"{surface}.TFrame", background=colour)
            s.configure(f"{surface}.TLabel", background=colour, foreground=C["text"])
            s.configure(f"{surface}Muted.TLabel", background=colour, foreground=C["muted"], font=self.f(9))
            s.configure(f"{surface}Head.TLabel", background=colour, foreground=C["text"], font=self.f(11, True))
        s.configure("HeroTitle.TLabel", background=C["band"], foreground=C["text"], font=self.f(16, True))
        s.configure("TileValue.TLabel", background=C["bg"], foreground=C["text"], font=self.f(12, True))
        s.configure("Section.TLabel", font=self.f(12, True))
        # Pages: a notebook with the tab strip removed.
        s.layout("Pages.TNotebook.Tab", [])
        s.configure("Pages.TNotebook", background=C["card"], borderwidth=0, bordercolor=C["card"],
                    lightcolor=C["card"], darkcolor=C["card"], tabmargins=0)
        s.configure("TSeparator", background=C["grid"])
        # The built-in check box doesn't grow with the text, so draw our own.
        self._check_images = self._make_check_images(self.sp(15))
        s.element_create(f"Big{g}.Checkbutton.indicator", "image", self._check_images[0],
                         ("selected", self._check_images[1]))
        s.layout("TCheckbutton", [("Checkbutton.padding", {"sticky": "nswe", "children": [
            (f"Big{g}.Checkbutton.indicator", {"side": "left", "sticky": ""}),
            ("Checkbutton.focus", {"side": "left", "sticky": "w", "children": [
                ("Checkbutton.label", {"sticky": "nswe"})]})]})])
        s.configure("TCheckbutton", background=C["card"], foreground=C["text"], padding=self.sp(3))
        s.configure("Checkbutton.label", padding=(self.sp(6), 0))
        s.map("TCheckbutton", background=[("active", C["card"])])
        s.configure("TCombobox", fieldbackground=C["field"], foreground=C["text"], background=C["button"],
                    padding=self.sp(3), arrowsize=self.sp(13))
        s.map("TCombobox", fieldbackground=[("readonly", C["field"])], foreground=[("readonly", C["text"])],
              selectbackground=[("readonly", C["field"])], selectforeground=[("readonly", C["text"])])
        s.configure("TEntry", fieldbackground=C["field"], foreground=C["text"], padding=self.sp(3))
        s.configure("TSpinbox", fieldbackground=C["field"], foreground=C["text"], background=C["button"],
                    padding=self.sp(3), arrowsize=self.sp(11))
        s.configure("TNotebook", background=C["bg"], bordercolor=C["border"], tabmargins=0)
        s.configure("TNotebook.Tab", background=C["bg"], foreground=C["muted"], padding=(self.sp(14), self.sp(5)),
                    bordercolor=C["border"])
        s.map("TNotebook.Tab", background=[("selected", C["card"])], foreground=[("selected", C["text"])])
        s.configure("Treeview", background=C["field"], fieldbackground=C["field"], foreground=C["text"],
                    rowheight=self.sp(30), bordercolor=C["grid"], lightcolor=C["field"], darkcolor=C["field"])
        s.map("Treeview", background=[("selected", C["select_bg"])], foreground=[("selected", C["select_fg"])])
        s.configure("Treeview.Heading", background=C["card"], foreground=C["muted"], font=self.f(9, True),
                    bordercolor=C["grid"], lightcolor=C["card"], darkcolor=C["card"], relief="flat",
                    padding=(self.sp(1), self.sp(6)))
        s.map("Treeview.Heading", background=[("active", C["bg"])])
        s.configure("TProgressbar", background=C["accent"], troughcolor=C["bg"], bordercolor=C["border"])
        s.configure("TScrollbar", background=C["button"], troughcolor=C["bg"], bordercolor=C["border"],
                    arrowcolor=C["text"], arrowsize=self.sp(14))
        s.configure("TPanedwindow", background=C["card"])
        # Drop-down lists of comboboxes are plain Tk widgets.
        self.option_add("*TCombobox*Listbox.background", C["field"])
        self.option_add("*TCombobox*Listbox.foreground", C["text"])
        self.option_add("*TCombobox*Listbox.selectBackground", C["select_bg"])
        self.option_add("*TCombobox*Listbox.selectForeground", C["select_fg"])
        self.option_add("*TCombobox*Listbox.font", base)

    def _build_sidebar(self):
        C = self.C
        side = tk.Frame(self, bg=C["bg"], width=self.sp(210))
        side.pack(side="left", fill="y")
        side.pack_propagate(False)
        tk.Frame(self, bg=C["border"], width=1).pack(side="left", fill="y")
        brand = tk.Frame(side, bg=C["bg"])
        brand.pack(fill="x", padx=self.sp(18), pady=(self.sp(20), self.sp(18)))
        from PIL import ImageTk
        import icon
        self._brand_img = ImageTk.PhotoImage(icon.make_icon(self.sp(28)), master=self)
        tk.Label(brand, image=self._brand_img, bg=C["bg"]).pack(side="left")
        tk.Label(brand, text=config.APP_NAME, bg=C["bg"], fg=C["text"], font=self.f(13, True)).pack(
            side="left", padx=(self.sp(10), 0))
        self.nav = {}
        for key, title in PAGES:
            b = ttk.Button(side, text=title, style="Nav.TButton", underline=0, takefocus=True,
                           command=lambda k=key: self.nb.select(self.tabs[k]))
            b.pack(fill="x", padx=self.sp(10), pady=self.sp(1))
            b.bind("<Up>", lambda e: self._nav_step(-1))
            b.bind("<Down>", lambda e: self._nav_step(1))
            self.nav[key] = b
        foot = tk.Frame(side, bg=C["bg"])
        foot.pack(side="bottom", fill="x", padx=self.sp(18), pady=self.sp(16))
        d = self.sp(10)
        self.side_dot = tk.Canvas(foot, width=d, height=d, bg=C["bg"], highlightthickness=0)
        self.side_dot.pack(side="left")
        self.side_status = tk.Label(foot, bg=C["bg"], fg=C["muted"], font=self.f(9), anchor="w")
        self.side_status.pack(side="left", padx=(self.sp(6), 0))

    def _nav_step(self, step):
        keys = list(self.tabs)
        current = next(k for k in keys if str(self.tabs[k]) == self.nb.select())
        key = keys[(keys.index(current) + step) % len(keys)]
        self.nb.select(self.tabs[key])
        self.nav[key].focus_set()
        return "break"

    def _update_nav(self):
        current = self.nb.select()
        for key, b in self.nav.items():
            b.configure(style="NavOn.TButton" if str(self.tabs[key]) == current else "Nav.TButton")

    def _set_nav_badge(self, key, count):
        title = dict(PAGES)[key]
        self.nav[key].configure(text=f"{title}   {count}" if count else title)

    def _round_image(self, fill, outline, ring=None):
        """A rounded rectangle for a 9-slice button background (transparent corners)."""
        from PIL import Image, ImageDraw, ImageTk
        r = self.sp(6)
        k = 4
        n = 2 * r + 2 + 96        # a big centre: Tk tiles it to fill the button, and small tiles draw slowly
        S = n * k
        img = Image.new("RGBA", (S, S), (0, 0, 0, 0))
        d = ImageDraw.Draw(img)
        if fill or ring:
            d.rounded_rectangle((k // 2, k // 2, S - k // 2 - 1, S - k // 2 - 1), radius=r * k, fill=fill,
                                outline=ring or outline, width=k * (2 if ring else 1))
        out = ImageTk.PhotoImage(img.resize((n, n), Image.LANCZOS), master=self)
        _STYLE_IMAGES.append(out)
        return out

    def _button_element(self, s, name, fill, outline, hover, pressed, ring, disabled_fg=None):
        r = self.sp(6)
        normal = self._round_image(fill, outline)
        s.element_create(name, "image", normal,
                         ("disabled", self._round_image(fill, outline)),
                         ("pressed", self._round_image(pressed, pressed if outline == fill else outline)),
                         ("focus", "active", self._round_image(hover, outline, ring)),
                         ("focus", self._round_image(fill, outline, ring)),
                         ("active", self._round_image(hover, hover if outline == fill else outline)),
                         border=r + 1, sticky="nsew", width=2 * r + 2, height=2 * r + 2)
        return name

    def _make_check_images(self, size):
        from PIL import Image, ImageDraw, ImageTk
        C = self.C
        k = 4                                      # draw large, downsample for smooth edges
        S = size * k
        out = []
        for checked in (False, True):
            img = Image.new("RGBA", (S, S), (0, 0, 0, 0))
            d = ImageDraw.Draw(img)
            d.rounded_rectangle((k, k, S - k, S - k), radius=S // 6,
                                fill=C["accent"] if checked else C["field"],
                                outline=C["accent"] if checked else C["text"], width=max(k, S // 12))
            if checked:
                d.line([(S * 0.25, S * 0.52), (S * 0.43, S * 0.70), (S * 0.76, S * 0.32)],
                       fill=C["select_fg"] if self.theme == "high_contrast" else C["card"],
                       width=max(k, S // 8), joint="curve")
            out.append(ImageTk.PhotoImage(img.resize((size, size), Image.LANCZOS), master=self))
        _STYLE_IMAGES.extend(out)
        return out

    def _canvas(self, parent, **kw):
        return tk.Canvas(parent, bg=self.C["canvas"], highlightthickness=1, highlightbackground=self.C["grid"],
                         **kw)

    def _scroll_page(self, page):
        """A frame inside page that scrolls vertically when it's taller than the window."""
        canvas = tk.Canvas(page, bg=self.C["card"], highlightthickness=0, bd=0)
        bar = ttk.Scrollbar(page, orient="vertical", command=canvas.yview)
        inner = ttk.Frame(canvas, style="Card.TFrame")
        item = canvas.create_window(0, 0, window=inner, anchor="nw")
        canvas.configure(yscrollcommand=bar.set)

        def layout(_=None):
            canvas.itemconfigure(item, width=canvas.winfo_width())
            canvas.configure(scrollregion=(0, 0, canvas.winfo_width(), inner.winfo_reqheight()))
            if inner.winfo_reqheight() > canvas.winfo_height() + 2:
                if not bar.winfo_ismapped():
                    bar.pack(side="right", fill="y", before=canvas)
            elif bar.winfo_ismapped():
                bar.pack_forget()
                canvas.yview_moveto(0)

        canvas.bind("<Configure>", layout)
        inner.bind("<Configure>", layout)

        def wheel(e):
            if bar.winfo_ismapped() and str(self.nb.select()) == str(page):
                canvas.yview_scroll(int(-e.delta / 120) * 3, "units")
        self.bind("<MouseWheel>", wheel, add="+")
        canvas.pack(side="left", fill="both", expand=True)
        return inner

    def _wrap_label(self, parent, **kw):
        label = ttk.Label(parent, justify="left", **kw)
        self._wrapping.append(label)
        return label

    # ---- data helpers ----------------------------------------------------

    def _db(self):
        if not os.path.exists(config.DB_PATH):
            return None
        try:
            return db.connect(config.DB_PATH, readonly=True, timeout=10)
        except (db.Error, OSError, db.KeyMissing):
            return None

    def _query(self, sql, params=(), default=None):
        conn = self._db()
        if conn is None:
            return default
        try:
            return conn.execute(sql, params).fetchall()
        except db.Error:
            return default
        finally:
            conn.close()

    def show(self, tab=None):
        self.deiconify()
        self.lift()
        self.focus_force()
        if tab in self.tabs:
            self.nb.select(self.tabs[tab])
        self.refresh()
        self._focus_tab()

    def _on_tab(self):
        current = self.nb.select()
        self._update_nav()
        if current == str(self.tabs["trends"]):
            self._refresh_trends()
        if current != str(self.tabs["flags"]):
            self.playing = False
        self._focus_tab()

    # ---- keyboard ----------------------------------------------------------

    def _focus_tab(self):
        """Put keyboard focus where it's useful: the flag list on Flags (with a flag selected, so the
        arrow keys and review keys work straight away), otherwise the page's sidebar item."""
        if self.nb.select() == str(self.tabs["flags"]):
            items = self.flag_tree.get_children()
            if items and not self.flag_tree.selection():
                self.flag_tree.selection_set(items[0])
            sel = self.flag_tree.selection()
            if sel:
                self.flag_tree.focus(sel[0])
                self.flag_tree.see(sel[0])
            self.flag_tree.focus_set()
        else:
            key = next(k for k in self.tabs if str(self.tabs[k]) == self.nb.select())
            self.nav[key].focus_set()          # Up/Down move between pages

    REVIEWS = {"review_yes": "tremor", "review_no": "not_tremor", "review_disregard": "disregarded"}

    def _on_key(self, event):
        """Run the action bound to this key (Settings > Keyboard shortcuts)."""
        if self._capturing_key:
            return
        combo = shortcuts.from_event(event.keysym, event.state, event.keycode)
        action = self._key_actions.get(combo) if combo else None
        if action is None:
            return
        focus = self.focus_get()
        cls = focus.winfo_class() if focus is not None else ""
        if shortcuts.is_plain(combo) and cls in ("TEntry", "Entry", "TCombobox", "TSpinbox", "Text"):
            return                                   # typing, not a shortcut
        if combo.split("+")[-1] == "Space" and cls in ("TButton", "TCheckbutton"):
            return                                   # Space presses the focused button
        if action.startswith("page_"):
            self.nb.select(self.tabs[action[5:]])
        elif action == "refresh":
            self.refresh()
        elif action == "close":
            self.hide()
        elif self.nb.select() != str(self.tabs["flags"]):
            return                                   # the rest only work on the Flags page
        elif action in self.REVIEWS:
            if not (self.flag and self.flag["kind"] in ("hold_tremor", "movement_tremor")):
                return
            self._review(self.REVIEWS[action])
        elif action == "play":
            self._toggle_play()
        elif action == "restart":
            self._restart()
        return "break"

    def _flag_help(self):
        return ("Answers stay on this computer and help MotorSense learn your patterns. If you're not sure, "
                "or you were deliberately imitating a tremor, choose \"Disregard\": the flag is hidden, and it "
                "and the minutes around it are kept out of everything MotorSense learns from. It stays under "
                "'Recently reviewed' for 24 hours in case you change your mind.\n" + self._key_hint())

    def _key_hint(self):
        k = self.keys
        parts = [(k["review_yes"], "yes"), (k["review_no"], "no"), (k["review_disregard"], "disregard"),
                 (k["play"], "play/pause"), (k["restart"], "restart")]
        text = ", ".join(f"{combo} {what}" for combo, what in parts if combo)
        return f"Keys: {text}, Up/Down next flag." if text else "Up/Down: next flag."

    def refresh(self):
        self._refresh_overview()
        self._refresh_flag_list()
        self._refresh_diary()
        self._refresh_apps()
        self._refresh_settings()
        if self.nb.select() == str(self.tabs["trends"]):
            self._refresh_trends()

    # ---- Overview --------------------------------------------------------

    def _build_overview(self):
        f = self.tabs["overview"]
        hero = ttk.Frame(f, style="Hero.TFrame", padding=(self.sp(20), self.sp(14)))
        hero.pack(fill="x")
        head = ttk.Frame(hero, style="Hero.TFrame")
        head.pack(fill="x")
        d = self.sp(18)
        self.ov_dot = tk.Canvas(head, width=d, height=d, bg=self.C["band"], highlightthickness=0)
        self.ov_dot.pack(side="left", padx=(0, self.sp(10)))
        self.ov_head = ttk.Label(head, style="HeroTitle.TLabel")
        self.ov_head.pack(side="left")
        self.ov_desc = ttk.Label(hero, style="Hero.TLabel", justify="left")
        self.ov_desc.pack(fill="x", pady=(self.sp(8), 0))
        self.ov_progress = ttk.Progressbar(hero, length=self.sp(360), mode="determinate")
        self.ov_progress_label = ttk.Label(hero, style="HeroMuted.TLabel")
        self.ov_questions = ttk.Frame(f, style="Card.TFrame")     # "What kind of app is this?" cards
        self._ov_q_labels = []

        # Status tiles, three to a row.
        grid = ttk.Frame(f, style="Card.TFrame")
        grid.pack(fill="x", pady=(self.sp(14), 0))
        self.ov_values = {}
        tiles = (("recording", "Recording"), ("today", "Today"), ("flags", "Flags to review"),
                 ("analysed", "Last analysed"), ("alarms", "Sustained changes"), ("left_out", "Left out today"))
        gap = self.sp(10)
        for i, (key, label) in enumerate(tiles):
            row, col = divmod(i, 3)
            grid.columnconfigure(col, weight=1, uniform="tile")
            tile = ttk.Frame(grid, style="Tile.TFrame", padding=(self.sp(14), self.sp(10)))
            tile.grid(row=row, column=col, sticky="nsew", padx=(0 if col == 0 else gap // 2, 0 if col == 2 else gap // 2),
                      pady=gap // 2)
            ttk.Label(tile, text=label.upper(), style="TileMuted.TLabel").pack(anchor="w")
            value = ttk.Label(tile, style="TileValue.TLabel" if key == "flags" else "Tile.TLabel",
                              justify="left")
            value.pack(anchor="w", fill="x", pady=(self.sp(4), 0))
            self.ov_values[key] = value
        self._ov_grid = grid
        # Wrap tile text from the grid's width (fixed by the window), never from the tile's own size,
        # which the text itself changes: that would loop.
        grid.bind("<Configure>", lambda e: [v.configure(wraplength=max(80, e.width // 3 - self.sp(40)))
                                            for v in self.ov_values.values()])

        ttk.Label(f, text="Movement check-in", style="Section.TLabel").pack(anchor="w", pady=(self.sp(18), 0))
        check_row = ttk.Frame(f, style="Card.TFrame")
        check_row.pack(anchor="w", pady=self.sp(6))
        ttk.Button(check_row, text="Start a check-in...", style="Accent.TButton", command=self.checkin).pack(side="left")
        self.ov_checkin = ttk.Label(check_row, style="Small.TLabel")
        self.ov_checkin.pack(side="left", padx=self.sp(14))

        ttk.Label(f, text="Report for your doctor", style="Section.TLabel").pack(anchor="w", pady=(self.sp(18), 0))
        rep_row = ttk.Frame(f, style="Card.TFrame")
        rep_row.pack(anchor="w", pady=self.sp(6))
        self.report_period = ttk.Combobox(rep_row, values=list(report.PERIODS), state="readonly", width=14,
                                          font=self.f(10))
        self.report_period.set("Last 90 days")
        self.report_period.pack(side="left")
        ttk.Button(rep_row, text="Create report", style="Accent.TButton", command=self._make_report).pack(
            side="left", padx=self.sp(8))
        ttk.Label(rep_row, style="Small.TLabel", text="Opens in your browser, where you can print it or save "
                                                      "it as a PDF.").pack(side="left", padx=self.sp(6))
        disclaimer = self._wrap_label(f, text=DISCLAIMER, style="Small.TLabel")
        disclaimer.pack(side="bottom", fill="x")
        def wrap(e):
            disclaimer.configure(wraplength=max(200, e.width - self.sp(60)))
            for w in (self.ov_desc, *self._ov_q_labels):      # inside padded cards
                if w.winfo_exists():
                    w.configure(wraplength=max(200, e.width - self.sp(110)))
        f.bind("<Configure>", wrap)

    def _refresh_overview(self):
        status = self.app.status or {"state": "learning", "personal_days": 0, "ready_days": B.READY_DAYS,
                                     "alarms": []}
        state = "paused" if self.app.paused else status["state"]
        self.ov_dot.delete("all")
        d = self.sp(18)
        self.ov_dot.create_oval(2, 2, d - 2, d - 2, fill=self.C[state], outline="")
        self.side_dot.delete("all")
        sd = self.sp(10)
        self.side_dot.create_oval(1, 1, sd - 1, sd - 1, fill=self.C[state], outline="")
        self.ov_head.configure(text=HEADLINE[state])
        self.ov_desc.configure(text=B.describe(status))
        if status["state"] == "learning":
            self.ov_progress.pack(anchor="w", pady=(self.sp(10), 0), after=self.ov_desc)
            self.ov_progress_label.pack(anchor="w", after=self.ov_progress)
            self.ov_progress["value"] = 100 * min(1.0, status["personal_days"] / status["ready_days"])
            self.ov_progress_label.configure(text=f"{status['personal_days']} of {status['ready_days']} days "
                                                  "of usable history (the most recent week is held back).")
        else:
            self.ov_progress.pack_forget()
            self.ov_progress_label.pack_forget()

        cap = self.app.capture
        if self.app.paused:
            rec, side = "Paused", "Paused"
        elif cap is not None and cap.is_alive() and getattr(cap, "permission_problem", None):
            rec, side = cap.permission_problem, "Needs permission"
        elif cap is not None and cap.is_alive():
            rec = f"On: {cap.events_received:,} pointer events and {cap.hid_reports_received:,} touchpad " \
                  "reports this session"
            side = "Recording"
        else:
            rec, side = "Not running (see the log in Settings)", "Not recording"
        self.ov_values["recording"].configure(text=rec)
        self.side_status.configure(text=side)

        midnight = int(datetime.combine(date.today(), datetime.min.time()).timestamp() * 1e9)
        counts = []
        for table, col, word in (("movements", "start_wall_ns", "movements"), ("holds", "start_wall_ns", "rests"),
                                 ("clicks", "wall_ns", "clicks")):
            rows = self._query(f"SELECT COUNT(*) FROM {table} WHERE {col} >= ?", (midnight,), [[0]])
            counts.append(f"{rows[0][0]:,} {word}")
        self.ov_values["today"].configure(text="\n".join(counts))

        pending = self._query("SELECT COUNT(*) FROM flags WHERE review='unreviewed' AND kind IN "
                              "('hold_tremor','movement_tremor')", default=[[0]])[0][0]
        self.ov_values["flags"].configure(text=f"{pending}" if pending else "None")
        self._set_nav_badge("flags", pending)
        self.ov_values["analysed"].configure(
            text=datetime.fromtimestamp(self.app.last_analysis).strftime("%H:%M") if self.app.last_analysis
            else "Not yet (it runs every few minutes)")
        alarms = status.get("alarms") or []
        self.ov_values["alarms"].configure(
            text=", ".join(a["label"] for a in alarms) if alarms else "None")
        n, last = self._query("SELECT COUNT(*), MAX(started_ns) FROM checkins", default=[(0, None)])[0]
        text = "A short clicking and resting task, the same every time, to compare from day to day."
        if n:
            when = datetime.fromtimestamp(last / 1e9)
            text += f" {n} so far, last on {when.day} {when:%B}."
        self.ov_checkin.configure(text=text)
        self._refresh_context(midnight)

    def _context_conn(self):
        from schema import open_db
        try:
            conn = open_db(config.DB_PATH)
            context.ensure_schema(conn)
            return conn
        except Exception:
            return None

    def _refresh_context(self, midnight):
        """'Left out today' and the open "Is this a game?" questions."""
        conn = self._context_conn()
        left_out, questions = {}, []
        if conn is not None:
            try:
                left_out = context.Timeline(conn).excluded_seconds(midnight)
                questions = context.open_questions(conn)
            except Exception:
                logging.getLogger(__name__).exception("Could not read app context")
            finally:
                conn.close()
        parts = [f"{context.LEFT_OUT_LABEL.get(k, k).capitalize()}: {_duration(s)}"
                 for k, s in sorted(left_out.items(), key=lambda kv: -kv[1]) if s >= 60]
        self.ov_values["left_out"].configure(
            text="\n".join(parts) if parts else "Nothing so far (no games, drawing apps or remote control)")
        self._set_nav_badge("apps", len(questions))

        for w in self.ov_questions.winfo_children():
            w.destroy()
        self._ov_q_labels = []
        if not questions:
            self.ov_questions.pack_forget()
            return
        self.ov_questions.pack(fill="x", pady=(self.sp(14), 0), before=self._ov_grid)
        for app, p in questions[:3]:
            card = ttk.Frame(self.ov_questions, style="Tile.TFrame", padding=(self.sp(16), self.sp(12)))
            card.pack(fill="x", pady=self.sp(3))
            ttk.Label(card, style="TileHead.TLabel", text=f"What kind of app is {app}?").pack(anchor="w")
            width = self.tabs["overview"].winfo_width()
            explain = ttk.Label(card, style="TileMuted.TLabel", justify="left",
                                wraplength=width - self.sp(110) if width > 300 else self.px(900), text=(
                f"From how it's used (full screen, mouse taken over by the program, hidden cursor) MotorSense "
                f"thinks it's probably a game ({min(p or 0, 0.99) * 100:.0f}% sure), so until you answer its time "
                "is left out. Your answer also teaches it to recognise games."))
            explain.pack(anchor="w", fill="x", pady=(self.sp(2), 0))
            self._ov_q_labels.append(explain)
            row = ttk.Frame(card, style="Tile.TFrame")
            row.pack(anchor="w", pady=(self.sp(8), 0))
            ttk.Button(row, text="A game", style="Tile.Accent.TButton",
                       command=lambda a=app: self._answer_app(a, "game")).pack(side="left", padx=(0, self.sp(6)))
            ttk.Button(row, text="Everyday app", style="Tile.TButton",
                       command=lambda a=app: self._answer_app(a, "normal")).pack(side="left", padx=(0, self.sp(6)))
            other = ttk.Button(row, text="Something else \u25BE", style="Tile.TButton")
            other.configure(command=lambda a=app, b=other: self._kind_menu(b, lambda k, a=a: self._answer_app(a, k)))
            other.pack(side="left", padx=(0, self.sp(6)))
            ttk.Button(row, text="Ask me later", style="Tile.TButton",
                       command=lambda a=app: self._answer_app(a, None, snooze=True)).pack(
                side="left", padx=(self.sp(12), 0))

    def _kind_menu(self, widget, choose, automatic=False):
        """Drop-down list of every app kind under a button; choose(kind) is called with the pick."""
        C = self.C
        menu = tk.Menu(self, tearoff=False, font=self.f(10), bg=C["card"], fg=C["text"],
                       activebackground=C["select_bg"], activeforeground=C["select_fg"])
        groups = ((True, "Analysed as usual"), (False, "Left out of the analysis"))
        for analysed, heading in groups:
            menu.add_command(label=heading, state="disabled")
            for kind in context.KINDS:
                if (kind in context.ANALYSED) == analysed:
                    menu.add_command(label=f"   {context.KIND_LABEL[kind]}   ({context.KIND_HINT[kind]})",
                                     command=lambda k=kind: choose(k))
            menu.add_separator()
        if automatic:
            menu.add_command(label="Decide automatically", command=lambda: choose(None))
        try:
            menu.tk_popup(widget.winfo_rootx(), widget.winfo_rooty() + widget.winfo_height())
        finally:
            menu.grab_release()

    def _answer_app(self, app, kind, snooze=False):
        conn = self._context_conn()
        if conn is None:
            return
        try:
            if snooze:
                context.snooze(conn, app)
            else:
                context.set_label(conn, app, kind)
        finally:
            conn.close()
        if not snooze:
            self.app.results = None             # trends are recalculated with the new decision
            self.app.analyse_now(report=False)
        self.refresh()

    # ---- Apps ------------------------------------------------------------

    def _build_apps(self):
        f = self.tabs["apps"]
        intro = self._wrap_label(f, style="Muted.TLabel", text=(
            "Games, drawing apps and remote control move the mouse in ways that have nothing to do with "
            "everyday pointing (flicks, aim corrections, rhythm-game streams, scribbling, input meant for "
            "another computer), so time in them is kept out of tremor checks and your everyday trends. Chat, "
            "video and game launchers are ordinary pointing and analysed as usual. Change anything that's "
            "wrong here (double-click or Enter on an app)."))
        intro.pack(fill="x")
        f.bind("<Configure>", lambda e: intro.configure(wraplength=max(200, e.width - self.sp(60))), add="+")
        cols = ("app", "hours", "kind", "analysis", "source")
        self.apps_tree = ttk.Treeview(f, columns=cols, show="headings", selectmode="browse")
        for col, title, width in (("app", "App", 170), ("hours", "Used (30 days)", 105),
                                  ("kind", "Kind", 180), ("analysis", "Analysis", 85),
                                  ("source", "Decided by", 200)):
            self.apps_tree.heading(col, text=title, anchor="w")
            self.apps_tree.column(col, width=self.sp(width), stretch=col == "source", anchor="w")
        self.apps_tree.tag_configure("left_out", foreground=self.C["muted"])
        self.apps_tree.pack(fill="both", expand=True, pady=(self.sp(12), self.sp(8)))
        actions = ttk.Frame(f, style="Card.TFrame")
        actions.pack(fill="x")
        change = ttk.Button(actions, text="Change kind \u25BE", style="Accent.TButton")
        change.configure(command=lambda: self._kind_menu(change, self._set_app_kind, automatic=True))
        change.pack(side="left")
        ttk.Button(actions, text="Decide automatically", command=lambda: self._set_app_kind(None)).pack(
            side="left", padx=self.sp(6))
        for seq in ("<Double-1>", "<Return>"):
            self.apps_tree.bind(seq, lambda e: self.apps_tree.selection() and self._kind_menu(
                change, self._set_app_kind, automatic=True))
        self.apps_note = ttk.Label(f, style="Small.TLabel", justify="left")
        self.apps_note.pack(anchor="w", pady=(self.sp(6), 0))
        f.bind("<Configure>", lambda e: self.apps_note.configure(wraplength=max(200, e.width - self.sp(60))),
               add="+")

    SOURCE_LABEL = {"you": "You", "built-in": "Known app", "windows": "Windows' game list",
                    "store": "Installed by a game store", "guess": "MotorSense's guess"}

    def _refresh_apps(self):
        conn = self._context_conn()
        rows, weights = [], None
        if conn is not None:
            try:
                clf = context.Classifier(conn)
                rows, weights = context.app_overview(clf), clf.weights
            except Exception:
                logging.getLogger(__name__).exception("Could not list apps")
            finally:
                conn.close()
        selected = self.apps_tree.selection()
        self.apps_tree.delete(*self.apps_tree.get_children())
        for app, hours, kind, source, p in rows:
            src = self.SOURCE_LABEL.get(source, source)
            if source == "guess" and p is not None:
                src += f" ({min(p, 0.99) * 100:.0f}% a game)" + (", please confirm" if p >= context.ASK_P else "")
            used = f"{hours:.1f} h" if hours >= 0.1 else "< 0.1 h" if hours > 0 else "-"
            analysed = kind in context.ANALYSED
            self.apps_tree.insert("", "end", iid=app, tags=() if analysed else ("left_out",), values=(
                app, used, context.KIND_LABEL.get(kind, kind), "Included" if analysed else "Left out", src))
        if selected and self.apps_tree.exists(selected[0]):
            self.apps_tree.selection_set(selected[0])
        learned = weights is not None and not np.allclose(weights, context.PRIOR_W)
        self.apps_note.configure(text=(
            "Stretches where any program takes over the mouse (it moves but the cursor doesn't) are always "
            "left out, whatever the app: that covers a game in a browser, and Mouse Without Borders or Synergy "
            "while you control another computer. Gaming mode in the tray menu leaves out the next 3 hours for "
            "a game MotorSense doesn't recognise. " + ("The game detector has learned from your answers."
                                                        if learned else "Your answers teach the game detector.")))

    def _set_app_kind(self, kind):
        sel = self.apps_tree.selection()
        if sel:
            self._answer_app(sel[0], kind)

    def _make_report(self):
        days = report.PERIODS[self.report_period.get()]
        conn = self._db()
        if conn is None:
            messagebox.showinfo(config.APP_NAME, "There's no data to report yet.", parent=self)
            return
        try:
            path = report.create(conn, days, results=self.app.results, status=self.app.status)
        finally:
            conn.close()
        system.open_path(path)

    # ---- Flags -----------------------------------------------------------

    def _build_flags(self):
        f = self.tabs["flags"]
        bar = ttk.Frame(f, style="Card.TFrame")
        bar.pack(fill="x", pady=(0, self.sp(8)))
        ttk.Label(bar, text="Show").pack(side="left")
        self.flag_filter = ttk.Combobox(bar, values=list(FILTERS), state="readonly", width=24, font=self.f(10))
        self.flag_filter.set("Not reviewed")
        self.flag_filter.pack(side="left", padx=self.sp(6))
        self.flag_filter.bind("<<ComboboxSelected>>", lambda e: (self._clear_detail(), self._refresh_flag_list()))

        # A plain Tk paned window, because unlike ttk's it supports minimum pane sizes: neither the
        # list nor the detail panel can be dragged (or squeezed by a resize) out of sight. The
        # divider is drawn visibly so it isn't grabbed by accident when clicking near the list.
        pane = tk.PanedWindow(f, orient="horizontal", sashwidth=self.sp(6), sashrelief="flat", bd=0,
                              bg=self.C["border"], opaqueresize=True)
        pane.pack(fill="both", expand=True)

        left = ttk.Frame(pane, style="Card.TFrame")
        cols = ("when", "flag", "review")
        self.flag_tree = ttk.Treeview(left, columns=cols, show="headings", selectmode="browse")
        for col, title, width in (("when", "When", 100), ("flag", "Flag", 250), ("review", "Review", 80)):
            self.flag_tree.heading(col, text=title, anchor="w")
            self.flag_tree.column(col, width=self.sp(width), minwidth=self.sp(60), stretch=col == "flag",
                                  anchor="w")
        scroll = ttk.Scrollbar(left, orient="vertical", command=self.flag_tree.yview)
        self.flag_tree.configure(yscrollcommand=scroll.set)
        self.model_status = ttk.Label(left, style="Small.TLabel", justify="left")
        self.model_status.pack(side="bottom", fill="x", pady=(self.sp(6), 0))
        left.bind("<Configure>", lambda e: self.model_status.configure(wraplength=max(100, e.width - 10)))
        self.flag_tree.pack(side="left", fill="both", expand=True)
        scroll.pack(side="left", fill="y")
        self.flag_tree.bind("<<TreeviewSelect>>", lambda e: self._on_flag_select())
        pane.add(left, minsize=self.sp(240), stretch="always")
        self._flag_pane = pane

        right = ttk.Frame(pane, style="Card.TFrame", padding=(self.sp(12), 0, 0, 0))
        pane.add(right, minsize=self.sp(440), stretch="always")
        right_wrapping = []
        right.bind("<Configure>", lambda e: [lbl.configure(wraplength=max(100, e.width - self.sp(20)))
                                             for lbl in right_wrapping])
        self.fd_title = ttk.Label(right, style="Sub.TLabel", text="Select a flag to review it.", justify="left")
        self.fd_title.pack(anchor="w", fill="x")
        right_wrapping.append(self.fd_title)
        # Start with the detail side getting most of the width, so review buttons never get clipped.
        self._sash_placed = False

        def place_sash(_=None):
            if not self._sash_placed and pane.winfo_width() > 50:
                pane.sash_place(0, int(pane.winfo_width() * 0.4), 0)
                self._sash_placed = True
        pane.bind("<Map>", lambda e: self.after(50, place_sash))
        self.fd_info = ttk.Label(right, justify="left", style="Muted.TLabel")
        self.fd_info.pack(anchor="w", pady=(self.sp(2), self.sp(8)), fill="x")
        right_wrapping.append(self.fd_info)

        self.replay_frame = ttk.Frame(right, style="Card.TFrame")
        self.path_canvas = self._canvas(self.replay_frame, width=self.px(480), height=self.px(120))
        self.path_canvas.pack(fill="both", expand=True)
        self.strip_canvas = self._canvas(self.replay_frame, width=self.px(480), height=self.px(80))
        self.strip_canvas.pack(fill="x", pady=(self.sp(6), 0), side="bottom")
        controls = ttk.Frame(self.replay_frame, style="Card.TFrame")
        controls.pack(fill="x", pady=self.sp(6), side="bottom")
        self.play_btn = ttk.Button(controls, text="Play", width=8, command=self._toggle_play)
        self.play_btn.pack(side="left")
        ttk.Button(controls, text="Restart", width=8, command=self._restart).pack(side="left", padx=self.sp(4))
        ttk.Label(controls, text="Speed").pack(side="left", padx=(self.sp(10), self.sp(4)))
        self.speed = ttk.Combobox(controls, values=["0.25x", "0.5x", "1x"], state="readonly", width=6,
                                  font=self.f(10))
        self.speed.set("0.5x")
        self.speed.pack(side="left")

        self.trend_buttons = ttk.Frame(right, style="Card.TFrame")
        ttk.Button(self.trend_buttons, text="Got it", command=lambda: self._review("acknowledged")).pack(
            side="left", padx=(0, self.sp(6)))
        ttk.Button(self.trend_buttons, text="Show in Trends", command=self._show_flag_trend).pack(side="left")

        self.review_frame = ttk.Frame(right, style="Card.TFrame")
        self.review_question = ttk.Label(self.review_frame, text="Was this a tremor?")
        self.review_question.pack(anchor="w")
        buttons = ttk.Frame(self.review_frame, style="Card.TFrame")
        buttons.pack(anchor="w", pady=self.sp(4))
        for text, value in (("Yes, it was", "tremor"), ("No, it wasn't", "not_tremor"),
                            ("Disregard", "disregarded")):
            ttk.Button(buttons, text=text, command=lambda v=value: self._review(v)).pack(side="left",
                                                                                       padx=(0, self.sp(6)))
        note_row = ttk.Frame(self.review_frame, style="Card.TFrame")
        note_row.pack(fill="x")
        ttk.Label(note_row, text="Note").pack(side="left")
        self.note = ttk.Entry(note_row, font=self.f(10))
        self.note.pack(side="left", fill="x", expand=True, padx=self.sp(6))
        help_text = ttk.Label(self.review_frame, style="Small.TLabel", justify="left",
                              text=self._flag_help())
        self.flag_help = help_text
        help_text.pack(anchor="w", pady=(self.sp(4), 0))
        right_wrapping.append(help_text)
        self.path_canvas.bind("<Configure>", lambda e: self.clip is not None and self._draw_replay(self.play_t))

    def _refresh_flag_list(self):
        selected = self.flag["id"] if self.flag else None
        where, params, order = FILTERS[self.flag_filter.get()]()
        rows = self._query(f"SELECT id, kind, level, review, COALESCE(start_wall_ns, created_wall_ns), day, metric "
                           f"FROM flags WHERE {where} ORDER BY {order} LIMIT 500", params, default=[])
        self.flag_tree.delete(*self.flag_tree.get_children())
        for fid, kind, level, review, t, day, metric in rows:
            moment = kind in ("hold_tremor", "movement_tremor")
            when = (datetime.fromtimestamp(t / 1e9).strftime("%d %b %H:%M") if moment
                    else datetime.fromisoformat(day).strftime("%d %b"))
            what = KIND_LABEL.get(kind, kind)
            if not moment and metric in B.METRIC_BY_NAME:
                what = f"Change: {B.METRIC_BY_NAME[metric].label}"
            self.flag_tree.insert("", "end", iid=str(fid), values=(
                when, f"{what} · {LEVEL_LABEL.get(level, level)}", REVIEW_LABEL.get(review, review)))
        if selected and self.flag_tree.exists(str(selected)):
            self.flag_tree.selection_set(str(selected))
        elif selected:
            self._clear_detail()
        conn = self._db()
        if conn is not None:
            try:
                self.model_status.configure(text=M.status_text(conn))
            except db.Error:
                pass
            finally:
                conn.close()
        if not rows and self.flag is None:
            self.fd_title.configure(text=ALL_CAUGHT_UP if self.flag_filter.get() == "Not reviewed"
                                    else "Nothing to show here.")

    def _on_flag_select(self):
        sel = self.flag_tree.selection()
        if not sel:
            return
        if self.flag and str(self.flag["id"]) == sel[0]:
            return
        conn = self._db()
        if conn is None:
            return
        conn.row_factory = db.Row
        row = conn.execute("SELECT * FROM flags WHERE id=?", (int(sel[0]),)).fetchone()
        conn.close()
        if row is None:
            return
        self.flag = dict(row)
        try:
            self._show_flag()
        except Exception:
            # Never leave a half-drawn, blank panel that ignores further clicks on the same flag.
            logging.getLogger(__name__).exception("Could not show flag %s", self.flag.get("id"))
            self._clear_detail("This flag couldn't be displayed. Try selecting it again.")

    def _show_flag(self):
        fl = self.flag
        details = json.loads(fl["details_json"] or "{}")
        self.replay_frame.pack_forget()
        self.review_frame.pack_forget()
        self.trend_buttons.pack_forget()
        self.note.delete(0, "end")
        self.note.insert(0, fl["note"] or "")
        self.playing = False

        if fl["kind"] in ("hold_tremor", "movement_tremor"):
            when = datetime.fromtimestamp(fl["start_wall_ns"] / 1e9).strftime("%A %d %B, %H:%M:%S")
            what = "while your finger was resting" if fl["kind"] == "hold_tremor" else "during a slow movement"
            self.fd_title.configure(text=f"{LEVEL_LABEL[fl['level']]} tremor {what}")
            info = [when]
            if details.get("tremor_peak_hz"):
                share = details.get("tremor_rhythm")
                share = (f"{share * 100:.0f}% of the resting motion is one steady rhythm" if share is not None
                         else f"{details['tremor_band_ratio'] * 100:.0f}% of the resting motion is at 4-12 Hz")
                info.append(f"Motion of about {details['tremor_rms_mm']:.3f} mm at "
                            f"{details['tremor_peak_hz']:.1f} Hz ({share}).")
            else:
                info.append(f"About {details.get('tremor_rms_mm', 0):.3f} mm of 4-12 Hz motion while moving.")
            if details.get("simulated"):
                sim = details["simulated"]
                info.append(f"Simulated: a {sim['pp_mm']:g} mm, {sim['freq_hz']:g} Hz tremor added to your real "
                            "finger movement (Settings > Test tremor detection).")
            if details.get("app"):
                info.append(f"App in use: {details['app']}")
            if details.get("model_p") is not None:
                info.append(f"Based on your previous answers: {details['model_p'] * 100:.0f}% likely to be "
                            "a tremor.")
            self.fd_info.configure(text="\n".join(info))
            # Review buttons first, pinned to the bottom, so they're never pushed off-screen.
            answered = REVIEW_LABEL.get(fl["review"]) if fl["review"] != "unreviewed" else None
            self.review_question.configure(
                text=f"Your answer: {answered}. You can change it below." if answered else "Was this a tremor?")
            self.review_frame.pack(side="bottom", fill="x", pady=(self.sp(8), 0))
            if fl["clip_json"]:
                self._prepare_clip(json.loads(fl["clip_json"]))
                self.replay_frame.pack(fill="both", expand=True)
                self.update_idletasks()
                self.play_t = self.clip["t"][0]
                self._draw_replay(self.play_t)
                if self.autoplay:
                    self._restart()
                else:
                    self.play_btn.configure(text="Play")
            else:
                self.clip = None
                self.fd_info.configure(text=self.fd_info.cget("text") + "\n(No replay is available for this one.)")
        else:
            label = details.get("label", fl["metric"])
            if fl["kind"] == "trend":
                unit = details.get("unit") or ""
                self.fd_title.configure(text=f"Sustained change: {label}")
                direction = ""
                if details.get("value") is not None and details.get("baseline") is not None:
                    direction = "higher" if details["value"] > details["baseline"] else "lower"
                self.fd_info.configure(text=(
                    f"Starting {fl['day']}, this has been consistently {direction} than your usual level "
                    f"(around {details.get('value', 0):.3g} {unit} versus about {details.get('baseline', 0):.3g} "
                    f"{unit}, compared with your {details.get('versus', 'history')}).\n\n"
                    "Sustained changes have many ordinary causes: a new device, an injury, tiredness, a different "
                    "routine. This is not a diagnosis."))
            else:
                self.fd_title.configure(text=f"Outside the typical range: {label}")
                self.fd_info.configure(text=(
                    "This has been well above the range seen in typical users on most recent days. The typical "
                    "range is provisional (it isn't yet based on data from many people), so treat this as "
                    "information only."))
            self.trend_buttons.pack(anchor="w", pady=self.sp(6))

    def _prepare_clip(self, clip):
        import features as F
        from scipy.signal import butter
        t, x, y = (np.asarray(clip[k], float) for k in ("t", "x", "y"))
        m0, m1 = clip["mark"]
        in_mark = (t >= m0) & (t <= m1)
        sel = in_mark if in_mark.sum() >= 3 else np.ones_like(t, bool)
        band_t = band_x = band_y = None
        # Fallback for very short clips: wobble around the mean position.
        dt, dx, dy = t, x - np.median(x[sel]), y - np.median(y[sel])
        r = F.resample_uniform(t, x, y)
        if r is not None and len(r[0]) > 40:
            rt, rx, ry = r
            rt = rt + t[0]
            band_t = rt
            band_x, band_y = F._filtfilt(F._SOS_TREMOR, rx), F._filtfilt(F._SOS_TREMOR, ry)
            # For drawing, remove the touchpad's 0.03 mm steps (which look like a jagged mesh
            # when magnified) but keep everything up to 20 Hz, so tremor stays visible.
            smooth = butter(2, 20, fs=F.FS, output="sos")
            # Show the wobble *around* the finger's smoothed (< 3 Hz) path, so the view follows the
            # finger and stays centred however far it travels; tremor is exactly that wobble.
            path_x, path_y = F._filtfilt(F._SOS_SEGMENT, rx), F._filtfilt(F._SOS_SEGMENT, ry)
            dt = rt
            dx, dy = F._filtfilt(smooth, rx) - path_x, F._filtfilt(smooth, ry) - path_y
            # Don't draw lines across moments when no finger was touching.
            idx = np.searchsorted(t, dt)
            nearest = np.minimum(np.abs(t[np.clip(idx, 0, len(t) - 1)] - dt),
                                 np.abs(t[np.clip(idx - 1, 0, len(t) - 1)] - dt))
            dx, dy = np.where(nearest > 0.03, np.nan, dx), np.where(nearest > 0.03, np.nan, dy)
        in_band = (band_t >= m0) & (band_t <= m1) if band_t is not None else None
        amp = (float(np.abs(np.concatenate([band_x[in_band], band_y[in_band]])).max())
               if in_band is not None and in_band.any() else None)
        # Zoom so the flagged moment fills the view; bigger jolts elsewhere in the clip (the
        # finger landing or sliding away) are pinned to the edge instead of shrinking the tremor.
        finite = np.isfinite(dx) & np.isfinite(dy)
        focus = finite & (dt >= m0) & (dt <= m1)
        if focus.sum() < 10:
            focus = finite
        half = max(float(np.percentile(np.abs(np.concatenate([dx[focus], dy[focus]])), 99.5))
                   if focus.any() else 0.0, 0.02) * 1.15       # mm from centre to fit in view
        self.clip = {"t": dt, "x": dx, "y": dy, "mark": (m0, m1), "half": half,
                     "units": clip.get("units", "mm"), "band": (band_t, band_x, band_y), "amp": amp}

    def _restart(self):
        if not self.clip:
            return
        self.play_t = self.clip["t"][0]
        self._last_tick = time.perf_counter()
        if not self.playing:
            self.playing = True
            self.play_btn.configure(text="Pause")
            self.after(10, self._tick)

    def _toggle_play(self):
        if not self.clip:
            return
        self.playing = not self.playing
        self.play_btn.configure(text="Pause" if self.playing else "Play")
        if self.playing:
            self._last_tick = time.perf_counter()
            self._tick()

    def _tick(self):
        if not self.playing or self.clip is None or not self.winfo_viewable():
            self.playing = False
            self.play_btn.configure(text="Play")
            return
        now = time.perf_counter()
        speed = float(self.speed.get().rstrip("x"))
        self.play_t += (now - self._last_tick) * speed
        self._last_tick = now
        if self.play_t > self.clip["t"][-1] + 0.4:
            self.play_t = self.clip["t"][0]
        self._draw_replay(self.play_t)
        self.after(33, self._tick)

    def _draw_replay(self, t_now):
        C = self.C
        c, cl = self.path_canvas, self.clip
        c.delete("all")
        w, h = c.winfo_width(), c.winfo_height()
        ppm = 0.42 * min(w, h) / cl["half"]                         # canvas pixels per mm
        real_ppm = self.dpi * 96 / 25.4                             # pixels per mm at true size
        small = self.f(8)

        bar_mm = min(SCALE_BARS_MM, key=lambda b: abs(b * ppm - w * 0.2))
        step = bar_mm * ppm
        if step > 8:
            for gx in np.arange(w / 2 % step, w, step):
                c.create_line(gx, 0, gx, h, fill=C["grid"])
            for gy in np.arange(h / 2 % step, h, step):
                c.create_line(0, gy, w, gy, fill=C["grid"])
        c.create_line(w / 2 - self.px(6), h / 2, w / 2 + self.px(6), h / 2, fill=C["muted"])
        c.create_line(w / 2, h / 2 - self.px(6), w / 2, h / 2 + self.px(6), fill=C["muted"])

        t, x, y = cl["t"], cl["x"], cl["y"]
        # Rare spikes beyond the scale are pinned to the edge rather than drawn off-screen.
        X = np.clip(w / 2 + x * ppm, 2, w - 2)
        Y = np.clip(h / 2 + y * ppm, 2, h - 2)
        breaks = np.flatnonzero(np.diff(np.isnan(x).astype(int)) != 0) + 1
        i_now = int(np.searchsorted(t, t_now))
        m0, m1 = cl["mark"]
        line_w = max(2, self.sp(2))
        for seg in np.split(np.arange(len(t)), breaks):
            seg = seg[~np.isnan(x[seg])]
            if len(seg) > 1:
                c.create_line(*np.column_stack([X[seg], Y[seg]]).ravel(), fill=C["faint"], width=1)
            trail = seg[(t[seg] <= t_now) & (t[seg] >= t_now - 1.0)]
            if len(trail) > 1:
                c.create_line(*np.column_stack([X[trail], Y[trail]]).ravel(), fill=C["accent"], width=line_w)
        if 0 < i_now <= len(t) and t_now - t[i_now - 1] < 0.1 and not np.isnan(x[i_now - 1]):
            px_, py_ = X[i_now - 1], Y[i_now - 1]
            r = self.sp(5)
            in_mark = m0 <= t_now <= m1
            c.create_oval(px_ - r, py_ - r, px_ + r, py_ + r, fill=C["accent2"] if in_mark else C["accent"],
                          outline=C["canvas"])
        c.create_line(self.px(12), h - self.px(14), self.px(12) + bar_mm * ppm, h - self.px(14),
                      fill=C["text"], width=2)
        c.create_text(self.px(12), h - self.px(18), anchor="sw", fill=C["text"], font=small, text=f"{bar_mm:g} mm")
        c.create_text(w - self.px(8), self.px(8), anchor="ne", fill=C["muted"], font=small,
                      text=f"Finger wobble around its path, magnified about {ppm / real_ppm:,.0f}x")
        c.create_text(w - self.px(8), h - self.px(8), anchor="se", fill=C["muted"], font=small,
                      text=f"{t_now - t[0]:.2f} s")
        self._draw_strip(t_now)

    def _draw_strip(self, t_now):
        C = self.C
        c, cl = self.strip_canvas, self.clip
        c.delete("all")
        w, h = c.winfo_width(), c.winfo_height()
        bt, bx, by = cl["band"]
        t0, t1 = cl["t"][0], cl["t"][-1]
        if t1 <= t0:
            return
        small = self.f(8)
        sx = lambda tv: self.px(6) + (tv - t0) / (t1 - t0) * (w - self.px(12))
        m0, m1 = cl["mark"]
        c.create_rectangle(sx(m0), 0, sx(m1), h, fill=C["mark"], outline="")
        c.create_line(0, h / 2, w, h / 2, fill=C["grid"])
        if bt is not None:
            # Scale to the flagged moment, so a movement before/after can't squash it.
            amp = max(cl["amp"] or float(np.abs(np.concatenate([bx, by])).max()), 0.005) * 1.25
            for series, color in ((bx, C["accent"]), (by, C["accent2"])):
                ys = h / 2 - np.clip(series / amp, -1, 1) * (h / 2 - self.px(10))
                c.create_line(*np.column_stack([sx(bt), ys]).ravel(), fill=color, width=max(1, self.sp(1)))
            c.create_text(self.px(8), self.px(4), anchor="nw", fill=C["muted"], font=small,
                          text="4-12 Hz motion: left-right (blue), up-down (orange)")
            c.create_text(w - self.px(8), h - self.px(4), anchor="se", fill=C["muted"], font=small,
                          text=f"flagged moment (shaded): peak {cl['amp'] or 0:.3f} mm")
        else:
            c.create_text(w / 2, h / 2, fill=C["muted"], font=small, text="Clip too short for a tremor trace")
        c.create_line(sx(t_now), 0, sx(t_now), h, fill=C["text"])

    def _review(self, value):
        import flags
        from schema import open_db
        if not self.flag:
            return
        conn = open_db(config.DB_PATH)
        try:
            flags.set_review(conn, self.flag["id"], value, self.note.get().strip() or None)
        finally:
            conn.close()
        self.app._baseline_stale = True       # disregarded minutes leave the trends
        self.flag["review"] = value
        current = self.flag["id"]
        self._refresh_flag_list()
        self._refresh_overview()
        # Move on to the next unreviewed flag, or clear the panel when there are none left.
        items = self.flag_tree.get_children()
        if self.flag_filter.get() == "Not reviewed":
            self._clear_detail(ALL_CAUGHT_UP if not items else "Select a flag to review it.")
            if items:
                self.flag_tree.selection_set(items[0])
        elif self.flag_tree.exists(str(current)):
            self.flag = None                      # force a reload so the new answer shows
            self.flag_tree.selection_set(str(current))
            self._on_flag_select()
        sel = self.flag_tree.selection()
        if sel:
            self.flag_tree.focus(sel[0])
        self.flag_tree.focus_set()

    def _clear_detail(self, message="Select a flag to review it."):
        self.flag, self.clip, self.playing = None, None, False
        self.replay_frame.pack_forget()
        self.review_frame.pack_forget()
        self.trend_buttons.pack_forget()
        self.fd_title.configure(text=message)
        self.fd_info.configure(text="")

    def _show_flag_trend(self):
        if self.flag and self.flag.get("metric"):
            m = B.METRIC_BY_NAME.get(self.flag["metric"])
            if m:
                self.trend_metric.set(m.label)
            self.show("trends")

    # ---- Trends ----------------------------------------------------------

    def _build_trends(self):
        f = self.tabs["trends"]
        bar = ttk.Frame(f, style="Card.TFrame")
        bar.pack(fill="x")
        ttk.Label(bar, text="Feature").pack(side="left")
        self.trend_metric = ttk.Combobox(bar, values=[m.label for m in B.METRICS], state="readonly", width=32,
                                         font=self.f(10))
        self.trend_metric.set(B.METRICS[0].label)
        self.trend_metric.pack(side="left", padx=self.sp(6))
        ttk.Label(bar, text="Device").pack(side="left", padx=(self.sp(12), 0))
        self.trend_device = ttk.Combobox(bar, state="readonly", width=28, font=self.f(10))
        self.trend_device.pack(side="left", padx=self.sp(6))
        for cb in (self.trend_metric, self.trend_device):
            cb.bind("<<ComboboxSelected>>", lambda e: self._refresh_trends())
        self.trend_canvas = self._canvas(f, height=self.px(320))
        self.trend_canvas.pack(fill="both", expand=True, pady=self.sp(10))
        self.trend_canvas.bind("<Configure>", lambda e: self._draw_trend())
        self.trend_note = ttk.Label(f, style="Small.TLabel", justify="left")
        self.trend_note.pack(fill="x")
        f.bind("<Configure>", lambda e: self.trend_note.configure(wraplength=max(200, e.width - self.sp(60))))
        self._trend_devices = {}

    def _refresh_trends(self):
        results = self.app.results
        if results is None and os.path.exists(config.DB_PATH):
            conn = self._db()
            try:
                results = B.evaluate_db(conn)
                self.app.results = results
            finally:
                conn.close()
        self._trend_results = results
        devices = {}
        if results is not None and len(results):
            names = {i: (n, json.loads(j or "{}")) for i, n, j in
                     (self._query("SELECT id, name, info_json FROM devices", default=[]))}
            for dev in sorted(results["device_id"].unique()):
                name, info = names.get(dev, ("?", {}))
                devices[f"{device_label(name, info)} [#{dev}]"] = dev
        self._trend_devices = devices
        self.trend_device.configure(values=list(devices))
        if devices and self.trend_device.get() not in devices:
            self.trend_device.set(next(iter(devices)))
        self._draw_trend()

    def _draw_trend(self):
        C = self.C
        c = self.trend_canvas
        c.delete("all")
        w, h = c.winfo_width(), c.winfo_height()
        small = self.f(8)
        results = getattr(self, "_trend_results", None)
        metric = next((m for m in B.METRICS if m.label == self.trend_metric.get()), B.METRICS[0])
        dev = self._trend_devices.get(self.trend_device.get())
        if results is None or not len(results) or dev is None:
            c.create_text(w / 2, h / 2, fill=C["muted"], font=self.f(10), width=w - self.px(40),
                          text="Not enough data yet. Daily values appear here after a day or two of normal use.")
            self.trend_note.configure(text="")
            return
        g = results[(results["metric"] == metric.name) & (results["device_id"] == dev)].sort_values("day")
        if not len(g):
            c.create_text(w / 2, h / 2, fill=C["muted"], font=self.f(10),
                          text="No data for this feature on this device yet.")
            self.trend_note.configure(text="")
            return
        days = np.array([d.toordinal() for d in g["day"]], float)
        vals = g["value"].to_numpy(float)
        ready = g["ready"].to_numpy()
        # Each day's baseline depends on which times of day you were active; smooth it
        # over a week for display so the band shows your usual range, not that mix.
        center = g["center"].rolling(7, center=True, min_periods=1).mean().to_numpy()
        spread = g["scale"].rolling(7, center=True, min_periods=1).mean().to_numpy()
        lo_b, hi_b = np.maximum(center - 2 * spread, 0.0), center + 2 * spread
        ymin = float(np.nanmin(np.concatenate([vals, lo_b[ready]]))) if ready.any() else float(vals.min())
        ymax = float(np.nanmax(np.concatenate([vals, hi_b[ready]]))) if ready.any() else float(vals.max())
        if ymax - ymin < 1e-9:
            ymin, ymax = ymin - 1, ymax + 1
        pad = 0.08 * (ymax - ymin)
        ymin, ymax = max(ymin - pad, 0.0), ymax + pad
        L, R, T, Bm = self.sp(64), self.px(16), self.sp(16), self.sp(30)
        d0, d1 = days.min(), max(days.max(), days.min() + 1)
        X = lambda d: L + (d - d0) / (d1 - d0) * (w - L - R)
        Y = lambda v: T + (ymax - v) / (ymax - ymin) * (h - T - Bm)

        for v in np.linspace(ymin + pad, ymax - pad, 5):
            c.create_line(L, Y(v), w - R, Y(v), fill=C["grid"])
            c.create_text(L - self.px(6), Y(v), anchor="e", fill=C["muted"], font=small, text=f"{v:.3g}")
        for d in np.linspace(d0, d1, min(7, int(d1 - d0) + 1)):
            c.create_text(X(d), h - Bm + self.sp(12), fill=C["muted"], font=small,
                          text=date.fromordinal(int(round(d))).strftime("%d %b"))
        if ready.any():
            idx = np.flatnonzero(ready)
            top = [(X(days[i]), Y(hi_b[i])) for i in idx]
            bot = [(X(days[i]), Y(lo_b[i])) for i in idx[::-1]]
            if len(idx) > 1:
                c.create_polygon(*np.ravel(top + bot), fill=C["band"], outline="")
                c.create_line(*np.ravel([(X(days[i]), Y(center[i])) for i in idx]), fill=C["accent"],
                              dash=(4, 3))
        # Diary entries as labelled spans along the top (hatched = left out of change detection).
        conn = self._db()
        entries = diary.entries(conn) if conn is not None else []
        if conn is not None:
            conn.close()
        for e in entries:
            a = max(e["start"].toordinal(), d0)
            b = min((e["end"] or date.today()).toordinal(), d1)
            if a > b:
                continue
            x0, x1 = X(a - 0.4), X(b + 0.4)
            c.create_rectangle(x0, T, x1, h - Bm, outline="", fill=C["mark"],
                               stipple="gray25" if e["exclude"] else "")
            c.create_text(x0 + 2, T + 2, anchor="nw", fill=C["muted"], font=small,
                          text=e["label"].split(" ")[0])
        if len(days) > 1:
            c.create_line(*np.ravel([(X(d), Y(v)) for d, v in zip(days, vals)]), fill=C["faint"])
        r = self.sp(3)
        for d, v, alarm in zip(days, vals, g["alarm"]):
            if alarm:   # a different shape as well as colour, so it doesn't rely on colour vision
                c.create_rectangle(X(d) - r, Y(v) - r, X(d) + r, Y(v) + r, outline="", fill=C["warning"])
            else:
                c.create_oval(X(d) - r, Y(v) - r, X(d) + r, Y(v) + r, outline="", fill=C["accent"])
        c.create_text(L, self.px(2), anchor="nw", fill=C["muted"], font=small, text=metric.unit)

        last = g.iloc[-1]
        concern = "higher" if metric.direction > 0 else "lower"
        if not last["ready"]:
            note = (f"Still learning: {int(last['personal_days'])} of {B.READY_DAYS} days of usable history. The "
                    "shaded band (your usual range) appears once there is enough.")
        elif last["alarm"]:
            note = (f"Dots are daily values; the shaded band is your usual range. Values have stayed {concern} "
                    "than usual for long enough to count as a sustained change.")
        else:
            note = (f"Dots are daily values; the shaded band is your usual range. A change is noticed when "
                    f"values stay {concern} than usual for a while: evidence so far {last['cusum']:.1f} of "
                    f"{B.CUSUM_H:.0f} needed.")
        experimental = metric.group in B.EXPERIMENTAL_GROUPS
        self.trend_note.configure(text=note + " Orange squares are days within a sustained change. Shaded "
                                             "periods are diary entries (hatched ones are left out)." + (
            " EXPERIMENTAL: measured only while gaming. Getting better at a game changes this too, so it is "
            "shown for interest and never used for notifications." if experimental else ""))

    # ---- Diary -----------------------------------------------------------

    DURATIONS = {"Just that day": 0, "2 days": 1, "3 days": 2, "1 week": 6, "2 weeks": 13,
                 "Ongoing (until I end it)": None}

    def _build_diary(self):
        f = self.tabs["diary"]
        intro = self._wrap_label(f, style="Muted.TLabel", text=(
            "Note anything that might change how you move for ordinary reasons. Entries appear on the "
            "Trends charts and in the doctor report. Injuries, illness and new devices are left out of change "
            "detection by default, so they don't build up into a false 'sustained change'."))
        intro.pack(fill="x")
        f.bind("<Configure>", lambda e: intro.configure(wraplength=max(200, e.width - self.sp(60))), add="+")

        form = ttk.Frame(f, style="Card.TFrame")
        form.pack(fill="x", pady=self.sp(10))
        self.diary_cat = ttk.Combobox(form, state="readonly", width=40, font=self.f(10),
                                      values=[v[0] for v in diary.CATEGORIES.values()])
        self.diary_start = ttk.Combobox(form, state="readonly", width=16, font=self.f(10))
        self.diary_len = ttk.Combobox(form, state="readonly", width=22, font=self.f(10),
                                      values=list(self.DURATIONS))
        self.diary_note = ttk.Entry(form, font=self.f(10))
        self.var_diary_exclude = tk.BooleanVar()
        for row, (label, widget) in enumerate((("What happened", self.diary_cat), ("Starting", self.diary_start),
                                               ("For", self.diary_len), ("Note (optional)", self.diary_note))):
            ttk.Label(form, text=label).grid(row=row, column=0, sticky="w", pady=self.sp(3), padx=(0, self.sp(10)))
            widget.grid(row=row, column=1, sticky="we" if widget is self.diary_note else "w", pady=self.sp(3))
        form.columnconfigure(1, weight=1)
        ttk.Checkbutton(form, text="Leave these days out of change detection", variable=self.var_diary_exclude
                        ).grid(row=4, column=0, columnspan=2, sticky="w", pady=self.sp(3))
        ttk.Button(form, text="Add to diary", style="Accent.TButton", command=self._add_diary).grid(row=5, column=0, sticky="w",
                                                                            pady=self.sp(6))
        self.diary_cat.bind("<<ComboboxSelected>>", lambda e: self.var_diary_exclude.set(
            next(v[1] for v in diary.CATEGORIES.values() if v[0] == self.diary_cat.get())))
        self._reset_diary_form()

        cols = ("from", "until", "what", "note", "left_out")
        self.diary_tree = ttk.Treeview(f, columns=cols, show="headings", selectmode="browse", height=6)
        for col, title, width in (("from", "From", 100), ("until", "Until", 100), ("what", "What happened", 220),
                                  ("note", "Note", 150), ("left_out", "Left out", 80)):
            self.diary_tree.heading(col, text=title, anchor="w")
            self.diary_tree.column(col, width=self.sp(width), stretch=col == "note", anchor="w")
        self.diary_tree.pack(fill="both", expand=True)
        self.diary_tree.bind("<Delete>", lambda e: self._delete_diary())
        actions = ttk.Frame(f, style="Card.TFrame")
        actions.pack(fill="x", pady=(self.sp(6), 0))
        ttk.Button(actions, text="It has ended (today)", command=self._end_diary).pack(side="left")
        ttk.Button(actions, text="Delete entry", command=self._delete_diary).pack(side="left", padx=self.sp(6))

    def _reset_diary_form(self):
        today = date.today()
        self._diary_days = [today - timedelta(days=i) for i in range(60)]
        labels = ["Today", "Yesterday"] + [d.strftime("%a %d %b") for d in self._diary_days[2:]]
        self.diary_start.configure(values=labels)
        self.diary_start.current(0)
        self.diary_len.set("Just that day")
        self.diary_cat.current(0)
        self.var_diary_exclude.set(next(iter(diary.CATEGORIES.values()))[1])
        self.diary_note.delete(0, "end")

    def _diary_write(self, fn, *args):
        from schema import open_db
        conn = open_db(config.DB_PATH)
        try:
            diary.ensure_schema(conn)
            return fn(conn, *args)
        finally:
            conn.close()

    def _add_diary(self):
        cat = next(k for k, v in diary.CATEGORIES.items() if v[0] == self.diary_cat.get())
        start = self._diary_days[self.diary_start.current()]
        span = self.DURATIONS[self.diary_len.get()]
        end = None if span is None else start + timedelta(days=span)
        self._diary_write(diary.add, cat, start, end, self.diary_note.get().strip(), self.var_diary_exclude.get())
        self._reset_diary_form()
        self._after_diary_change()

    def _selected_diary(self):
        sel = self.diary_tree.selection()
        return int(sel[0]) if sel else None

    def _end_diary(self):
        entry = self._selected_diary()
        if entry is not None:
            self._diary_write(diary.end, entry)
            self._after_diary_change()

    def _delete_diary(self):
        entry = self._selected_diary()
        if entry is not None and messagebox.askyesno(config.APP_NAME, "Delete this diary entry?", parent=self):
            self._diary_write(diary.delete, entry)
            self._after_diary_change()

    def _after_diary_change(self):
        self.app.results = None             # trends are recalculated with the new diary
        self.app.analyse_now(report=False)    # recalculate quietly
        self._refresh_diary()

    def _refresh_diary(self):
        conn = self._db()
        entries = diary.entries(conn) if conn is not None else []
        if conn is not None:
            conn.close()
        self.diary_tree.delete(*self.diary_tree.get_children())
        for e in entries:
            self.diary_tree.insert("", "end", iid=str(e["id"]), values=(
                e["start"].strftime("%d %b %Y"), e["end"].strftime("%d %b %Y") if e["end"] else "ongoing",
                e["label"], e["note"] or "", "Yes" if e["exclude"] else "No"))

    # ---- Settings --------------------------------------------------------

    def _build_settings(self):
        f = self._scroll_page(self.tabs["settings"])
        ttk.Label(f, text="Appearance", style="Section.TLabel").pack(anchor="w")
        look = ttk.Frame(f, style="Card.TFrame")
        look.pack(anchor="w", pady=(self.sp(4), self.sp(10)))
        self.set_theme = ttk.Combobox(look, state="readonly", width=16, font=self.f(10),
                                      values=list(themes.THEME_LABELS.values()))
        self.set_size = ttk.Combobox(look, state="readonly", width=12, font=self.f(10),
                                     values=list(themes.TEXT_SIZE_LABELS.values()))
        self.set_font = ttk.Combobox(look, state="readonly", width=16, font=self.f(10),
                                     values=self.fonts_available)
        for col, (label, widget) in enumerate((("Theme", self.set_theme), ("Text size", self.set_size),
                                               ("Font", self.set_font))):
            ttk.Label(look, text=label).grid(row=0, column=col * 2, sticky="w",
                                             padx=(0 if col == 0 else self.sp(16), self.sp(6)))
            widget.grid(row=0, column=col * 2 + 1, sticky="w")
        self.var_autoplay = tk.BooleanVar()
        ttk.Checkbutton(look, text="Play flag replays automatically (turn off to reduce motion)",
                        variable=self.var_autoplay).grid(row=1, column=0, columnspan=6, sticky="w",
                                                         pady=(self.sp(6), 0))
        ttk.Button(look, text="Apply", style="Accent.TButton", command=self._apply_appearance).grid(
            row=2, column=0, columnspan=2, sticky="w", pady=(self.sp(8), 0))

        ttk.Separator(f).pack(fill="x", pady=(self.sp(8), self.sp(14)))
        ttk.Label(f, text="Keyboard", style="Section.TLabel").pack(anchor="w")
        keys_row = ttk.Frame(f, style="Card.TFrame")
        keys_row.pack(fill="x", pady=(self.sp(4), 0))
        ttk.Button(keys_row, text="Keyboard shortcuts...", command=self._edit_shortcuts).pack(side="left")
        self.keys_summary = ttk.Label(keys_row, style="Muted.TLabel")
        self.keys_summary.pack(side="left", padx=self.sp(12))

        ttk.Separator(f).pack(fill="x", pady=(self.sp(14), self.sp(14)))
        ttk.Label(f, text="Testing", style="Section.TLabel").pack(anchor="w")
        test_row = ttk.Frame(f, style="Card.TFrame")
        test_row.pack(fill="x", pady=(self.sp(4), 0))
        ttk.Button(test_row, text="Test tremor detection...", command=self.test_detection).pack(side="left")
        ttk.Label(test_row, style="Muted.TLabel", text="Adds a simulated tremor to your own finger movement "
                  "and checks it's caught").pack(side="left", padx=self.sp(12))

        ttk.Separator(f).pack(fill="x", pady=(self.sp(14), self.sp(14)))
        ttk.Label(f, text="Behaviour", style="Section.TLabel").pack(anchor="w")
        self.var_startup = tk.BooleanVar()
        self.var_notify = tk.BooleanVar()
        ttk.Checkbutton(f, text=f"Start MotorSense when I sign in to {system.OS_NAME} (recommended)",
                        variable=self.var_startup, command=self._set_startup).pack(anchor="w", pady=self.sp(2))
        self.startup_note = ttk.Label(f, text="", style="Muted.TLabel")
        self.startup_note.pack(anchor="w", padx=(self.sp(24), 0))
        ttk.Checkbutton(f, text="Show notifications for possible tremor moments and sustained changes",
                        variable=self.var_notify, command=self._set_notify).pack(anchor="w", pady=self.sp(2))
        self.var_notify_uncertain = tk.BooleanVar()
        ttk.Checkbutton(f, text="...including 'uncertain' moments (untick to be notified about 'likely' ones only)",
                        variable=self.var_notify_uncertain, command=self._set_notify).pack(
            anchor="w", pady=self.sp(2), padx=(self.sp(24), 0))
        cap_row = ttk.Frame(f, style="Card.TFrame")
        cap_row.pack(anchor="w", pady=self.sp(2), padx=(self.sp(24), 0))
        ttk.Label(cap_row, text="At most").pack(side="left")
        self.flag_cap = ttk.Spinbox(cap_row, from_=0, to=200, width=5, command=self._set_flag_cap, font=self.f(10))
        self.flag_cap.pack(side="left", padx=self.sp(6))
        self.flag_cap.bind("<FocusOut>", lambda e: self._set_flag_cap())
        self.flag_cap.bind("<Return>", lambda e: self._set_flag_cap())
        ttk.Label(cap_row, text="'uncertain' tremor flags a day ('likely' ones are always added; 0 = likely only)").pack(
            side="left")
        self.var_move_flags = tk.BooleanVar()
        ttk.Checkbutton(f, text="Also flag tremor while moving (experimental: expect mostly false alarms)",
                        variable=self.var_move_flags, command=self._set_notify).pack(anchor="w", pady=self.sp(2))
        self.var_keys = tk.BooleanVar()
        ttk.Checkbutton(f, text="Measure typing rhythm (key hold times only, never which keys you press)",
                        variable=self.var_keys,
                        command=lambda: self.app.set_keystroke_timing(self.var_keys.get())).pack(anchor="w",
                                                                                                 pady=self.sp(2))

        self.var_app_names = tk.BooleanVar()
        ttk.Checkbutton(f, text="Remember program names, such as chrome.exe (off: only a category, such as \"game\")",
                        variable=self.var_app_names, command=self._set_app_names).pack(anchor="w", pady=self.sp(2))

        row = ttk.Frame(f, style="Card.TFrame")
        row.pack(anchor="w", pady=(self.sp(6), self.sp(2)))
        ttk.Label(row, text="Keep raw input for").pack(side="left")
        self.retention = ttk.Spinbox(row, from_=7, to=365, width=5, command=self._set_retention, font=self.f(10))
        self.retention.pack(side="left", padx=self.sp(6))
        self.retention.bind("<FocusOut>", lambda e: self._set_retention())
        ttk.Label(row, text="days (daily summaries, flags and their replays are kept)").pack(side="left")

        ttk.Separator(f).pack(fill="x", pady=(self.sp(14), self.sp(10)))
        ttk.Label(f, text="Mouse sensitivity", style="Section.TLabel").pack(anchor="w")
        mouse_row = ttk.Frame(f, style="Card.TFrame")
        mouse_row.pack(anchor="w", pady=(self.sp(4), 0))
        self.mouse_pick = ttk.Combobox(mouse_row, state="readonly", width=30, font=self.f(10))
        self.mouse_pick.pack(side="left")
        self.mouse_pick.bind("<<ComboboxSelected>>", lambda e: self._refresh_mouse_note())
        ttk.Label(mouse_row, text="New DPI (optional)").pack(side="left", padx=(self.sp(12), self.sp(6)))
        self.mouse_dpi = ttk.Entry(mouse_row, width=7, font=self.f(10))
        self.mouse_dpi.pack(side="left")
        ttk.Button(mouse_row, text="I changed its DPI just now", command=self._record_dpi_change).pack(
            side="left", padx=self.sp(8))
        self.mouse_note = self._wrap_label(f, style="Small.TLabel", text="")
        self.mouse_note.pack(anchor="w", fill="x", pady=(self.sp(4), 0))
        self._mice = []

        buttons = ttk.Frame(f, style="Card.TFrame")
        buttons.pack(anchor="w", pady=self.sp(12))
        self.pause_btn = ttk.Button(buttons, command=lambda: self.app.ui_queue.put(("toggle_pause",)))
        self.pause_btn.pack(side="left")
        ttk.Button(buttons, text="Analyse now", command=self.app.analyse_now).pack(side="left", padx=self.sp(6))
        ttk.Button(buttons, text="Open data folder", command=lambda: system.open_path(config.DATA_DIR)).pack(
            side="left")
        ttk.Button(buttons, text="Delete all my data", style="Danger.TButton", command=self._delete_all).pack(side="left",
                                                                                     padx=self.sp(18))

        info = self._wrap_label(f, style="Small.TLabel", text=(
            f"Data folder: {config.DATA_DIR}\nLog file: {config.LOG_PATH}\n"
            f"{config.APP_NAME} {config.APP_VERSION}. Everything is stored only on this computer. Only the "
            "name of the program in the foreground is recorded (or just its category, if you turn names off), "
            "never window titles or anything you type. "
            f"The database is encrypted and can only be opened by your {system.OS_NAME} account on this computer."))
        info.pack(anchor="w", fill="x", pady=(self.sp(6), 0))
        disclaimer = self._wrap_label(f, text=DISCLAIMER, style="Small.TLabel")
        disclaimer.pack(side="bottom", anchor="w", fill="x")
        f.bind("<Configure>", lambda e: [w.configure(wraplength=max(200, e.width - self.sp(60)))
                                         for w in (info, disclaimer, self.mouse_note)])

    def _refresh_settings(self):
        s = self.app.settings
        self.set_theme.set(themes.THEME_LABELS.get(s.get("theme", "system"), "Match system"))
        self.set_size.set(themes.TEXT_SIZE_LABELS.get(s.get("text_size", "normal"), "Normal"))
        self.set_font.set(self.family)
        self.var_autoplay.set(self.autoplay)
        try:
            blocked = config.startup_disabled_in_windows()
            self.var_startup.set(config.is_startup_enabled() and not blocked)
        except OSError:
            blocked = False
            self.var_startup.set(False)
        self.startup_note.configure(text=(
            "Switched off in Windows (Task Manager > Startup apps). Tick the box to turn it back on."
            if blocked else "" if config.FROZEN else "(Running from source: start-up isn't registered.)"))
        self.var_notify.set(bool(s.get("notifications", True)))
        self.var_notify_uncertain.set(bool(s.get("notify_uncertain", True)))
        self.var_move_flags.set(bool(s.get("flag_movement", False)))
        self.var_keys.set(bool(s.get("keystroke_timing")))
        self.var_app_names.set(bool(s.get("app_names", True)))
        self.retention.set(s.get("raw_retention_days", 30))
        self.flag_cap.set(s.get("max_flags_per_day", 12))
        self._refresh_mice()
        self.pause_btn.configure(text="Resume recording" if self.app.paused else "Pause recording")
        n = len(shortcuts.changed(self.keys))
        self.keys_summary.configure(text=f"{n} shortcut{'s' if n != 1 else ''} changed from the defaults" if n
                                    else "Using the defaults (Ctrl+1 ... Ctrl+6 switch pages, F5 refreshes)")

    def _apply_appearance(self):
        self.remember_geometry()          # before the text size changes, so position carries over
        lookup = lambda labels, value: next(k for k, v in labels.items() if v == value)
        s = self.app.settings
        s["theme"] = lookup(themes.THEME_LABELS, self.set_theme.get())
        s["text_size"] = lookup(themes.TEXT_SIZE_LABELS, self.set_size.get())
        s["font"] = self.set_font.get()
        s["autoplay"] = self.var_autoplay.get()
        config.save_settings(s)
        self.app.ui_queue.put(("rebuild_dashboard", "settings"))

    # ---- keyboard shortcuts dialog ----------------------------------------

    def _edit_shortcuts(self):
        C = self.C
        win = tk.Toplevel(self)
        win.title("Keyboard shortcuts")
        win.configure(bg=C["card"])
        win.transient(self)
        win.resizable(False, False)
        body = ttk.Frame(win, style="Card.TFrame", padding=self.sp(20))
        body.pack(fill="both", expand=True)
        ttk.Label(body, style="Muted.TLabel", justify="left", wraplength=self.sp(560), text=(
            "Select an action and press Change (or Enter), then press the new keys. Ctrl, Alt and Shift "
            "combinations work, as do the F keys. Alt + the underlined letter always switches pages too."
        )).pack(anchor="w")
        tree = ttk.Treeview(body, columns=("action", "keys"), show="headings", selectmode="browse",
                            height=len(shortcuts.ACTIONS))
        tree.heading("action", text="Action", anchor="w")
        tree.heading("keys", text="Shortcut", anchor="w")
        tree.column("action", width=self.sp(380), anchor="w")
        tree.column("keys", width=self.sp(170), anchor="w")
        tree.pack(fill="both", pady=(self.sp(12), self.sp(8)))
        status = ttk.Label(body, style="Small.TLabel", justify="left", wraplength=self.sp(560))
        status.pack(anchor="w", fill="x")
        keys = dict(self.keys)

        def fill(select=None):
            tree.delete(*tree.get_children())
            for action, label, scope in shortcuts.ACTIONS:
                where = " (Flags page)" if scope == "flags" else ""
                tree.insert("", "end", iid=action, values=(label + where, keys[action] or "None"))
            tree.selection_set(select or shortcuts.ACTIONS[0][0])
            tree.focus(select or shortcuts.ACTIONS[0][0])

        def save():
            self.keys = dict(keys)
            self._key_actions = shortcuts.lookup(self.keys)
            self.app.settings["shortcuts"] = shortcuts.changed(self.keys)
            config.save_settings(self.app.settings)
            self.flag_help.configure(text=self._flag_help())
            self._refresh_settings()

        waiting = {"action": None}

        def change():
            sel = tree.selection()
            if not sel:
                return
            waiting["action"] = sel[0]
            status.configure(text=f"Press the new keys for \"{shortcuts.LABEL[sel[0]]}\" "
                                  "(Esc cancels, Backspace removes the shortcut).")
            self._capturing_key = True

        def on_key(event):
            combo = shortcuts.from_event(event.keysym, event.state, event.keycode)
            action = waiting["action"]
            if action is None:
                if combo == "Esc":
                    win.destroy()
                    return "break"
                return None                            # normal keys: lists, buttons, Tab
            if combo is None:
                return "break"                         # a modifier on its own: keep waiting
            waiting["action"] = None
            self._capturing_key = False
            if combo == "Esc":
                status.configure(text="Cancelled.")
            elif combo == "Backspace":
                keys[action] = None
                save()
                status.configure(text=f"\"{shortcuts.LABEL[action]}\" now has no shortcut.")
            else:
                why = shortcuts.problem(keys, action, combo)
                if why:
                    status.configure(text=why + " Nothing was changed.")
                else:
                    keys[action] = combo
                    save()
                    status.configure(text=f"\"{shortcuts.LABEL[action]}\" is now {combo}.")
            fill(action)
            tree.focus_set()
            return "break"

        def reset_all():
            keys.clear()
            keys.update(shortcuts.DEFAULTS)
            save()
            fill()
            status.configure(text="All shortcuts are back to their defaults.")

        buttons = ttk.Frame(body, style="Card.TFrame")
        buttons.pack(fill="x", pady=(self.sp(10), 0))
        ttk.Button(buttons, text="Change", style="Accent.TButton", command=change).pack(side="left")
        ttk.Button(buttons, text="Reset all to defaults", command=reset_all).pack(side="left", padx=self.sp(8))
        ttk.Button(buttons, text="Close", command=win.destroy).pack(side="right")
        tree.bind("<Return>", lambda e: (change(), "break")[1])
        tree.bind("<Double-1>", lambda e: change())
        # Bound on the dialog's own tag, ahead of the widget's, so a key being captured never also
        # moves the list or presses a button.
        win.bind_class("ShortcutCapture", "<Key>", on_key)
        win.bind_class("ShortcutCapture", "<Alt-Key>", on_key)
        for w in (win, tree, *buttons.winfo_children()):
            w.bindtags(("ShortcutCapture",) + w.bindtags())

        def closed(_=None):
            self._capturing_key = False
        win.bind("<Destroy>", closed)
        self._shortcut_dialog = (win, on_key, change, tree, status)       # for tests
        fill()
        win.update_idletasks()
        win.geometry(f"+{self.winfo_rootx() + self.sp(120)}+{self.winfo_rooty() + self.sp(60)}")
        tree.focus_set()

    # ---- tremor detection test (simulate.py) --------------------------------

    def checkin(self):
        """Movement check-in (checkin.py): 30 targets, then a 20 s rest hold on the touchpad, then the
        results next to your usual. Everything happens in one window."""
        import threading
        import checkin as CK
        import simulate as SIM
        from schema import open_db
        old = getattr(self, "_checkin_win", None)
        if old is not None and old.winfo_exists():
            old.lift()
            old.focus_force()
            return
        C = self.C
        win = self._checkin_win = tk.Toplevel(self)
        win.title("Movement check-in")
        win.configure(bg=C["card"])
        win.transient(self)
        win.resizable(False, False)
        # The task is the same size on every screen where it fits (Fitts' measures only depend on
        # distance / size, so shrinking it on a small screen keeps them comparable).
        scale = min(self.dpi, (self.winfo_screenwidth() - 80) / 900, (self.winfo_screenheight() - 220) / 600)
        cw, ch = int(900 * scale), int(600 * scale)
        width = cw - self.sp(40)
        body = ttk.Frame(win, style="Card.TFrame", padding=self.sp(20))
        body.pack(fill="both", expand=True)
        st = {"device": tk.StringVar(value="touchpad"), "hand": tk.StringVar(value="usual"), "label": tk.StringVar(), "trials": [], "path": [],
              "started_ns": None, "result": {}}

        def clear():
            for w in body.winfo_children():
                w.destroy()

        def export():
            from tkinter import filedialog
            path = filedialog.asksaveasfilename(parent=win, title="Export check-ins", defaultextension=".csv",
                                                initialfile=f"motorsense-checkins-{date.today():%Y-%m-%d}.csv",
                                                filetypes=[("CSV", "*.csv")])
            if not path:
                return
            conn = open_db(config.DB_PATH)
            try:
                n = CK.export_csv(conn, path)
            finally:
                conn.close()
            messagebox.showinfo("Export check-ins", f"Saved {n} check-in{'s' * (n != 1)} to\n{path}\n\n"
                                "It holds dates, labels and measures only: no names or other data.", parent=win)

        def intro():
            clear()
            conn = open_db(config.DB_PATH)
            try:
                done = conn.execute("SELECT COUNT(*) FROM checkins").fetchone()[0]
            finally:
                conn.close()
            ttk.Label(body, text="Movement check-in", style="Head.TLabel").pack(anchor="w")
            ttk.Label(body, style="Muted.TLabel", justify="left", wraplength=width, text=(
                f"About a minute. The same short task every time, so results can be compared "
                f"from day to day.\n\n"
                f"1.  Click {CK.TARGETS - 1} circles, one at a time, as fast as you can while still hitting nearly "
                f"all of them. The first circle just starts it.\n"
                f"2.  Touchpad only: rest one finger still on the touchpad for {CK.REST_S} seconds.\n\n"
                f"It's not a diagnosis and there's no score to beat: results move a little from day to day.")
            ).pack(anchor="w", pady=(self.sp(6), self.sp(12)))
            row = ttk.Frame(body, style="Card.TFrame")
            row.pack(anchor="w", pady=self.sp(4))
            ttk.Label(row, text="Using").pack(side="left")
            for value, text in (("touchpad", "Touchpad"), ("mouse", "Mouse")):
                ttk.Radiobutton(row, text=text, value=value, variable=st["device"]).pack(side="left",
                                                                                          padx=(self.sp(10), 0))
            row = ttk.Frame(body, style="Card.TFrame")
            row.pack(anchor="w", pady=self.sp(4))
            ttk.Label(row, text="With").pack(side="left")
            for value, text in (("usual", "The hand I normally use for this"), ("other", "My other hand")):
                ttk.Radiobutton(row, text=text, value=value, variable=st["hand"]).pack(side="left",
                                                                                        padx=(self.sp(10), 0))
            row = ttk.Frame(body, style="Card.TFrame")
            row.pack(anchor="w", pady=self.sp(4))
            ttk.Label(row, text="Label (optional)").pack(side="left")
            entry = ttk.Entry(row, textvariable=st["label"], width=28, font=self.f(10))
            entry.pack(side="left", padx=self.sp(10))
            ttk.Label(row, style="Small.TLabel", text="e.g. tired, after coffee").pack(side="left")
            bottom = ttk.Frame(body, style="Card.TFrame")
            bottom.pack(fill="x", pady=(self.sp(16), 0))
            ttk.Button(bottom, text="Start", style="Accent.TButton", command=clicking).pack(side="left")
            ttk.Label(bottom, style="Small.TLabel",
                      text=f"{done} check-in{'s' * (done != 1)} so far").pack(side="left", padx=self.sp(12))
            ttk.Button(bottom, text="Close", command=win.destroy).pack(side="right")
            ttk.Button(bottom, text="Export check-ins...", command=export).pack(side="right", padx=self.sp(8))

        def clicking():
            if self.app.paused and st["device"].get() == "touchpad":
                messagebox.showinfo("Movement check-in", "Recording is paused, so the rest hold can't be "
                                    "measured. Resume it first (tray menu or Settings).", parent=win)
                return
            clear()
            st["trials"], st["path"] = [], []
            hint = ttk.Label(body, style="Muted.TLabel", text="Click the circle to start.")
            hint.pack(anchor="w", pady=(0, self.sp(8)))
            canvas = tk.Canvas(body, width=cw, height=ch, bg=C["canvas"], highlightthickness=1,
                               highlightbackground=C["border"], cursor="arrow")
            canvas.pack()
            seq = CK.targets(cw, ch, scale)
            st["seq"], st["i"] = seq, 0
            st["last"] = (time.perf_counter(), None)

            def draw():
                canvas.delete("all")
                x, y, r = seq[st["i"]]
                canvas.create_oval(x - r, y - r, x + r, y + r, fill=C["accent"], outline="")

            def motion(e):
                st["path"].append((time.perf_counter(), e.x, e.y))

            def click(e):
                now = time.perf_counter()
                i = st["i"]
                t0, start = st["last"]
                if i == 0:
                    if math.hypot(e.x - seq[0][0], e.y - seq[0][1]) > seq[0][2]:
                        return                       # the start circle must actually be clicked
                    st["started_ns"] = time.time_ns()
                elif now - t0 < CK.MIN_MT_S:
                    return                           # an accidental double-click
                st["trials"].append({"start": start or (e.x, e.y), "target": seq[i], "click": (e.x, e.y),
                                     "mt": now - t0, "path": st["path"]})
                st["path"], st["last"], st["i"] = [], (now, (e.x, e.y)), i + 1
                if st["i"] >= len(seq):
                    finish_clicking()
                    return
                hint.configure(text=f"{st['i'] - 1} of {CK.TARGETS - 1}" if st["i"] > 1 else
                               f"0 of {CK.TARGETS - 1}")
                draw()

            canvas.bind("<Motion>", motion)
            canvas.bind("<ButtonPress-1>", click)
            win.bind("<Escape>", lambda e: intro())
            draw()

        def finish_clicking():
            win.unbind("<Escape>")
            st["result"] = CK.click_measures(st["trials"])
            if st["device"].get() == "touchpad":
                rest()
            else:
                save_and_show()

        def rest():
            clear()
            ttk.Label(body, text="Rest hold", style="Head.TLabel").pack(anchor="w")
            ttk.Label(body, style="Muted.TLabel", justify="left", wraplength=width, text=(
                f"Rest your hand comfortably and keep one finger still on the touchpad for {CK.REST_S} seconds. "
                f"Don't press or click.")).pack(anchor="w", pady=(self.sp(6), self.sp(12)))
            row = ttk.Frame(body, style="Card.TFrame")
            row.pack(fill="x")
            go = ttk.Button(row, text="Start (finger on the touchpad first)", style="Accent.TButton")
            go.pack(side="left")
            status = ttk.Label(row, style="Muted.TLabel")
            status.pack(side="left", padx=self.sp(12))
            skip = ttk.Button(row, text="Skip", command=save_and_show)
            skip.pack(side="right")

            def analyse(start_ns, end_ns):
                conn, out = None, {}
                try:
                    conn = open_db(config.DB_PATH)
                    out = CK.rest_measures(SIM.record(conn, start_ns, end_ns))
                except Exception:
                    logging.getLogger(__name__).exception("Check-in rest hold failed")
                finally:
                    if conn is not None:
                        conn.close()
                self.app.ui_queue.put(("call", lambda: win.winfo_exists() and rest_done(out)))

            def rest_done(out):
                if not out:
                    status.configure(text="No still finger was found. Try again, or skip.")
                    go.configure(state="normal")
                    skip.configure(state="normal")
                    return
                st["result"].update(out)
                save_and_show()

            def countdown(left, start_ns):
                if not win.winfo_exists():
                    return
                if left > 0:
                    status.configure(text=f"Keep still... {left}")
                    win.after(1000, countdown, left - 1, start_ns)
                    return
                status.configure(text="Checking...")
                end_ns = time.time_ns()
                win.after(1200, lambda: threading.Thread(target=analyse, args=(start_ns, end_ns),
                                                         name="checkin-rest", daemon=True).start())

            def start():
                go.configure(state="disabled")
                skip.configure(state="disabled")
                countdown(CK.REST_S, time.time_ns())
            go.configure(command=start)

        def save_and_show():
            device, hand = st["device"].get(), st["hand"].get()
            conn = open_db(config.DB_PATH)
            try:
                cid = CK.save(conn, st["started_ns"] or time.time_ns(), time.time_ns(), st["label"].get(),
                              device, st["result"], hand)
                usual = CK.usual(conn, cid, device, hand)
            finally:
                conn.close()
            self._refresh_overview()
            clear()
            ttk.Label(body, text="Your check-in", style="Head.TLabel").pack(anchor="w")
            cols = ("measure", "now", "usual", "change")
            tree = ttk.Treeview(body, columns=cols, show="headings", selectmode="none", height=len(CK.MEASURES))
            for col, text, w in (("measure", "Measure", 220), ("now", "This time", 120),
                                 ("usual", "Your usual", 120), ("change", "", 240)):
                tree.heading(col, text=text, anchor="w")
                tree.column(col, width=self.sp(w), anchor="w")
            res = st["result"]
            for col, label, unit, fmt, _better in CK.MEASURES:
                v, u = res.get(col), usual.get(col)
                show = (lambda x: "-" if x is None else fmt.format(x) + (f" {unit}" if unit else ""))
                tree.insert("", "end", values=(label, show(v), show(u), CK.compare(v, u, col)))
            tree.pack(fill="x", pady=(self.sp(8), self.sp(8)))
            n = usual.get("n", 0)
            note = ("This is your first check-in with this device and hand, so there's nothing to compare yet."
                    if n == 0 else
                    f"\"Your usual\" is the middle value of your last {n} check-in{'s' * (n != 1)} with this device and hand"
                    + (" (it settles after about five)." if n < 5 else ".")
                    + " Changes of 10-15% from day to day are normal.")
            missed = round((1 - res.get("accuracy", 1)) * res.get("targets", 0))
            if missed > CK.MAX_MISSES:
                note = (f"You missed {missed} of {res['targets']} circles. Go a little slower next time, so you "
                        "hit nearly all of them: speed is only comparable when accuracy is.\n\n") + note
            ttk.Label(body, style="Muted.TLabel", justify="left", wraplength=width, text=note).pack(anchor="w")
            bottom = ttk.Frame(body, style="Card.TFrame")
            bottom.pack(fill="x", pady=(self.sp(16), 0))
            ttk.Button(bottom, text="Done", style="Accent.TButton", command=win.destroy).pack(side="right")
            ttk.Button(bottom, text="Export check-ins...", command=export).pack(side="right", padx=self.sp(8))
            ttk.Button(bottom, text="Another check-in", command=intro).pack(side="left")

        intro()

    def test_detection(self):
        import threading
        import simulate as SIM
        from schema import open_db
        old = getattr(self, "_sim_win", None)
        if old is not None and old.winfo_exists():
            old.lift()
            old.focus_force()
            return
        C = self.C
        win = self._sim_win = tk.Toplevel(self)
        win.title("Test tremor detection")
        win.configure(bg=C["card"])
        win.transient(self)
        win.resizable(False, False)
        width = self.sp(600)
        body = ttk.Frame(win, style="Card.TFrame", padding=self.sp(20))
        body.pack(fill="both", expand=True)
        ttk.Label(body, text="Test tremor detection", style="Head.TLabel").pack(anchor="w")
        ttk.Label(body, style="Muted.TLabel", justify="left", wraplength=width, text=(
            "Record a few seconds of your own finger on the touchpad. MotorSense then adds a simulated "
            "tremor in several sizes and runs each one through the same detector it uses all day, with "
            "your current thresholds. Nothing is saved unless you ask for a test flag."
        )).pack(anchor="w", pady=(self.sp(6), self.sp(12)))
        mode = tk.StringVar(value="hold_tremor")
        for value, text in (("hold_tremor", "Resting: keep one finger still on the touchpad"),
                            ("movement_tremor", "Moving: rest your finger, then slowly draw a small circle, "
                                                "then rest again, without lifting it")):
            ttk.Radiobutton(body, text=text, value=value, variable=mode).pack(anchor="w", pady=self.sp(2))
        row = ttk.Frame(body, style="Card.TFrame")
        row.pack(fill="x", pady=(self.sp(12), self.sp(6)))
        start_btn = ttk.Button(row, text=f"Start recording ({SIM.RECORD_S} s)", style="Accent.TButton")
        start_btn.pack(side="left")
        status = ttk.Label(row, style="Muted.TLabel", justify="left", wraplength=width - self.sp(200))
        status.pack(side="left", padx=self.sp(12))

        cols = ("size",) + tuple(name for name, _, _ in SIM.TREMORS)
        tree = ttk.Treeview(body, columns=cols, show="headings", selectmode="none",
                            height=len(SIM.STRENGTHS_MM) + 1)
        tree.heading("size", text="Tremor size (peak to peak)", anchor="w")
        tree.column("size", width=self.sp(220), anchor="w")
        for name, _, label in SIM.TREMORS:
            tree.heading(name, text=label, anchor="w")
            tree.column(name, width=self.sp(190), anchor="w")
        tree.pack(fill="x", pady=(self.sp(6), self.sp(8)))
        summary = ttk.Label(body, style="TLabel", justify="left", wraplength=width)
        summary.pack(anchor="w", fill="x")
        bottom = ttk.Frame(body, style="Card.TFrame")
        bottom.pack(fill="x", pady=(self.sp(12), 0))
        flag_btn = ttk.Button(bottom, text="Send a test flag", state="disabled")
        flag_btn.pack(side="left")
        flag_note = ttk.Label(bottom, style="Small.TLabel", justify="left", wraplength=width - self.sp(260))
        flag_note.pack(side="left", padx=self.sp(12))
        ttk.Button(bottom, text="Close", command=win.destroy).pack(side="right")
        state = {"result": None, "kind": None}
        level_text = {None: "Missed", "uncertain": "Caught (possible)", "likely": "Caught (likely)"}

        def show(result, kind):
            tree.delete(*tree.get_children())
            alone = result["alone"]["level"]
            tree.insert("", "end", values=("None (your finger alone)",) + (
                "Nothing flagged" if alone is None else level_text[alone].replace("Caught", "Flagged"),
            ) * len(SIM.TREMORS))
            for pp in SIM.STRENGTHS_MM:
                tree.insert("", "end", values=(f"{pp:g} mm",) + tuple(
                    level_text[result["cells"][(name, pp)]["level"]] for name, _, _ in SIM.TREMORS))
            lines = []
            if kind == "movement_tremor" and not result["move_checked"]:
                lines.append("Tremor while moving isn't checked yet: MotorSense is still learning what your "
                             "normal slow movements look like, so nothing here can be caught. Try the resting test.")
            else:
                for name, _, label in SIM.TREMORS:
                    pp = SIM.smallest_caught(result, name)
                    lines.append(f"{label}: caught from {pp:g} mm." if pp else f"{label}: not caught at any size.")
                if alone:
                    lines.append("Your finger alone was flagged too, so these results say less. Keep it as still "
                                 "as you can and try again.")
                if kind == "movement_tremor" and not self.app.settings.get("flag_movement", False):
                    lines.append("Flags for tremor while moving are turned off in Settings, so in everyday use "
                                 "these wouldn't be shown.")
                lines.append("For scale: a tremor you can see is usually a millimetre or more.")
            summary.configure(text="\n".join(lines))
            caught = any(result["cells"][(n, pp)]["level"] for n, _, _ in SIM.TREMORS for pp in SIM.STRENGTHS_MM)
            flag_btn.configure(state="normal" if caught else "disabled")
            flag_note.configure(text="Saves one of these as a flag marked \"I was testing\" and sends its "
                                     "notification, so you can check both." if caught else "")

        def finished(out, kind):
            start_btn.configure(state="normal")
            if isinstance(out, Exception):
                status.configure(text=f"Something went wrong: {out}")
                return
            if out is None:
                status.configure(text="Nothing was recorded. Keep one finger on the touchpad for the whole "
                                      "recording, then try again.")
                return
            state["result"], state["kind"] = out, kind
            status.configure(text="Done. Record again, or switch test.")
            show(out, kind)

        def analyse(start_ns, end_ns, kind):
            conn = None
            try:
                conn = open_db(config.DB_PATH)
                traces = SIM.record(conn, start_ns, end_ns)
                out = SIM.run(conn, traces, kind) if traces else None
            except Exception as e:                     # shown in the window, and logged
                logging.getLogger(__name__).exception("Detection test failed")
                out = e
            finally:
                if conn is not None:
                    conn.close()
            self.app.ui_queue.put(("call", lambda: win.winfo_exists() and finished(out, kind)))

        def countdown(left, start_ns, kind):
            if not win.winfo_exists():
                return
            if left > 0:
                status.configure(text=f"Recording... {left}")
                win.after(1000, countdown, left - 1, start_ns, kind)
                return
            status.configure(text="Checking...")
            end_ns = time.time_ns()
            # The recording reaches the database every half second; give it a moment.
            win.after(1200, lambda: threading.Thread(target=analyse, args=(start_ns, end_ns, kind),
                                                     name="detection-test", daemon=True).start())

        def start():
            if self.app.paused:
                status.configure(text="Recording is paused. Resume it first (tray menu or Settings).")
                return
            start_btn.configure(state="disabled")
            flag_btn.configure(state="disabled")
            countdown(SIM.RECORD_S, time.time_ns(), mode.get())

        def send_flag():
            import flags
            cells = state["result"]["cells"]
            name, freq, _ = SIM.TREMORS[0]
            pp = 1.0
            if not cells[(name, pp)]["level"]:
                name, freq, pp = next((n, f, p) for n, f, _ in SIM.TREMORS for p in reversed(SIM.STRENGTHS_MM)
                                      if cells[(n, p)]["level"])
            conn = open_db(config.DB_PATH)
            try:
                fid = SIM.save_test_flag(conn, cells[(name, pp)], freq, pp)
                notes = flags.take_notifications(conn, self.app.settings.get("notify_uncertain", True))
            finally:
                conn.close()
            self.app.notify(notes)
            on = self.app.settings.get("notifications", True)
            flag_note.configure(text=("Saved, and its notification sent. " if on else
                                      "Saved (notifications are off in Settings, so none was sent). ") +
                                     "It's on the Flags page under \"Recently reviewed\".")
            flag_btn.configure(state="disabled")
            self.flag_filter.set(next(k for k in FILTERS if k.startswith("Recently")))
            self._clear_detail()
            self._refresh_flag_list()
            if self.flag_tree.exists(str(fid)):
                self.flag_tree.selection_set(str(fid))
                self.flag_tree.see(str(fid))

        start_btn.configure(command=start)
        flag_btn.configure(command=send_flag)
        win.bind("<Escape>", lambda e: win.destroy())
        win.update_idletasks()
        win.geometry(f"+{self.winfo_rootx() + self.sp(100)}+{self.winfo_rooty() + self.sp(40)}")
        win.focus_force()
        self._sim_parts = (win, mode, start, finished, state, send_flag, tree, summary)      # for tests

    def _set_startup(self):
        self.app.settings["start_with_windows"] = self.var_startup.get()
        config.save_settings(self.app.settings)
        try:
            config.set_startup(self.var_startup.get() and config.FROZEN)
        except OSError as exc:
            messagebox.showerror(config.APP_NAME, f"Couldn't change the start-up setting:\n{exc}", parent=self)
        self._refresh_settings()

    def _set_notify(self):
        self.app.settings["notifications"] = self.var_notify.get()
        self.app.settings["notify_uncertain"] = self.var_notify_uncertain.get()
        self.app.settings["flag_movement"] = self.var_move_flags.get()
        config.save_settings(self.app.settings)

    def _set_app_names(self):
        if self.var_app_names.get():
            self.app.set_app_names(True)
            return
        answer = messagebox.askyesnocancel(
            "Program names", "MotorSense will only note a category, such as \"game\" or \"everyday app\".\n\n"
            "Well-known games and ones you've labelled are still left out. For others, use Gaming mode in the tray "
            "menu.\n\nAlso replace the names already stored? This can't be undone. (Apps you've labelled "
            "yourself on the Apps page stay listed, so they're still recognised.)", parent=self)
        if answer is None:
            self.var_app_names.set(True)
            return
        self.app.set_app_names(False, remove_stored=answer)

    def _set_flag_cap(self):
        try:
            n = max(0, min(200, int(self.flag_cap.get())))
        except ValueError:
            n = self.app.settings.get("max_flags_per_day", 12)
        self.app.settings["max_flags_per_day"] = n
        config.save_settings(self.app.settings)
        self.flag_cap.set(n)

    def _refresh_mice(self):
        rows = self._query("SELECT d.id, d.name, d.info_json, MAX(m.start_wall_ns) FROM devices d JOIN movements m"
                           " ON m.device_id = d.id WHERE m.units = 'mm_nominal' GROUP BY d.id"
                           " ORDER BY MAX(m.start_wall_ns) DESC", default=[]) or []
        self._mice = [(dev, f"{device_label(name, json.loads(info or '{}'))}, used "
                            f"{datetime.fromtimestamp(t / 1e9):%d %b}") for dev, name, info, t in rows]
        current = self.mouse_pick.current()
        self.mouse_pick.configure(values=[label for _, label in self._mice])
        if self._mice:
            self.mouse_pick.current(current if 0 <= current < len(self._mice) else 0)
        else:
            self.mouse_pick.set("No mouse recorded yet")
        self._refresh_mouse_note()

    def _refresh_mouse_note(self):
        import scaling
        text = ("MotorSense can't read a mouse's DPI, so tell it here when you change it (on the mouse or in its "
                "software). The minutes while you get used to it are left out, and tremor-while-moving flags for "
                "that mouse wait for fresh history. Windows' own pointer speed is tracked automatically.")
        conn = self._db()
        if conn is not None:
            try:
                i = self.mouse_pick.current()
                if self._mice and i >= 0:
                    last = scaling.last_dpi(conn, self._mice[i][0])
                    t = scaling.last_change_ns(conn, self._mice[i][0])
                    if last:
                        text += f"\nLast recorded for this mouse: {last[0]} DPI on {datetime.fromtimestamp(last[1] / 1e9):%d %b %Y}."
                    elif t:
                        text += f"\nLast sensitivity change: {datetime.fromtimestamp(t / 1e9):%d %b %Y, %H:%M}."
                row = conn.execute("SELECT speed, accel FROM sensitivity_changes WHERE kind='pointer'"
                                   " ORDER BY t_ns DESC, id DESC LIMIT 1").fetchone()
                if row:
                    text += (f"\nWindows pointer speed: {row[0]} of 20, Enhance pointer precision "
                             f"{'on' if row[1] else 'off'}.")
            except db.Error:
                pass
            finally:
                conn.close()
        self.mouse_note.configure(text=text)

    def _record_dpi_change(self):
        import scaling
        from schema import open_db
        i = self.mouse_pick.current()
        if not self._mice or i < 0:
            messagebox.showinfo(config.APP_NAME, "No mouse has been recorded yet.", parent=self)
            return
        raw = self.mouse_dpi.get().strip()
        dpi = None
        if raw:
            try:
                dpi = int(raw)
                if not 50 <= dpi <= 50000:
                    raise ValueError
            except ValueError:
                messagebox.showerror(config.APP_NAME, "The DPI should be a whole number, like 800 or 1600 "
                                     "(or leave it empty).", parent=self)
                return
        conn = open_db(config.DB_PATH)
        try:
            scaling.record_dpi_change(conn, self._mice[i][0], dpi)
        finally:
            conn.close()
        self.app._baseline_stale = True
        self.mouse_dpi.delete(0, "end")
        self._refresh_mouse_note()
        messagebox.showinfo(config.APP_NAME, "Noted. The next few minutes are left out while you get used to the "
                            "new sensitivity.", parent=self)

    def _set_retention(self):
        try:
            days = max(7, min(365, int(self.retention.get())))
        except ValueError:
            days = self.app.settings.get("raw_retention_days", 30)
        self.app.settings["raw_retention_days"] = days
        config.save_settings(self.app.settings)
        self.retention.set(days)

    def _delete_all(self):
        if not messagebox.askyesno(config.APP_NAME, "Delete everything MotorSense has recorded and learned?\n\n"
                                   "This removes all raw input, measurements, flags and your reviews, and the "
                                   "learning period starts again. It can't be undone.", icon="warning",
                                   parent=self):
            return
        self.app.delete_all_data()
        self._clear_detail()
        self.refresh()
        messagebox.showinfo(config.APP_NAME, "All data was deleted.", parent=self)

# MotorSense

A background Windows app that learns how you normally use your mouse,
touchpad and (optionally) keyboard, and points out sustained changes in
movement over time, such as resting tremor, slowing, or less smooth movement.
It is not a medical device and cannot diagnose anything.

> **Platforms:** MotorSense currently runs on **Windows 10 and 11** (x64 and
> ARM64). macOS and Linux support is coming soon: most of the app already
> works there and is tested on both, and only input recording is left to
> write (see [macOS and Linux](#macos-and-linux)).

## Using it

Install with `dist\MotorSense-Setup-<version>-<arch>.exe`. It needs no
administrator rights, adds a Start menu entry, and starts MotorSense when you
sign in so it doesn't depend on anyone remembering to open it (this can be
turned off in Settings, and stays off through updates). `dist\MotorSense-portable-<arch>.exe` is a single-file version,
and `python app.py` runs it from source. Neither needs anything else
installed. MotorSense lives in the system tray; click the icon to open the
dashboard, whose pages are listed down the left:

- **Overview**: current status (for the first ~3 weeks it is learning your
  normal patterns, and nothing is reported as a trend), plus **Report for
  your doctor**, a printable summary that opens in your browser (print or
  "Save as PDF").
- **Flags**: moments that looked like tremor, with a magnified replay of
  the finger trace. Mark each one as tremor / not tremor / unsure, or
  "I was testing" if you were deliberately imitating a tremor (those moments
  are kept out of everything MotorSense learns from). Answers can be changed
  for 24 hours under "Recently reviewed". After 20 answers a **personal
  tremor model** learns what you consider tremor.
- **Trends**: each feature's daily values against your usual range, with
  diary entries marked.
- **Diary**: note injuries, illness, a new mouse, poor sleep, medication
  changes and so on. Injuries, illness and new devices are left out of
  change detection by default. Also available from the tray menu.
- **Apps**: what kind of program each one is, whether its time is analysed,
  and who decided. Change anything that's wrong.
- **Settings**: appearance (light / dark / high-contrast themes, or match
  Windows; three text sizes with bigger click targets; readable and
  dyslexia-friendly fonts; replays that don't autoplay), start with Windows,
  notifications, typing rhythm, raw-data retention, delete all data, and
  **Test tremor detection** (below).

Notifications are real Windows notifications: they stay in the notification
centre (Win+N), and clicking one opens the right tab. While something is full
screen (a video, a game, a presentation) Windows would only drop them silently
into the notification centre, so MotorSense holds them back and shows them as
soon as the screen is free.

### Testing detection

**Settings > Test tremor detection** (also in the tray menu) records 8 seconds
of your own finger on the touchpad, resting or moving slowly. It then adds a
simulated tremor of 0.05 to 2 mm (peak to peak) at 5 Hz (typical of
Parkinson's rest tremor) and 8 Hz (typical of essential tremor) and runs each
version through the same detector, thresholds and personal model the app uses
all day. The table shows which sizes would be caught. The simulated tremor
wanders in frequency, swells and fades, and moves along an ellipse, and is
rounded to the touchpad's own resolution, so it behaves like a real one would
on your hardware. "Send a test flag" saves one result as a flag (marked "I was
testing", so nothing learns from it) and sends its notification, to check the
whole path end to end. This checks the detector's sensitivity on your setup;
it is not a substitute for testing on people with real tremor.

### Keyboard

Everything works without a mouse. Open MotorSense from the Start menu (Win,
type "MotorSense", Enter) or the tray (Win+B, arrow keys, Enter; Shift+F10 or
the menu key for its menu).

Every shortcut below except Tab, the arrow keys and Alt+letter can be changed in
Settings > Keyboard shortcuts (for example if Ctrl+number is taken by PowerToys).

| Keys (default) | Action |
|---|---|
| Ctrl+1 ... Ctrl+6, Ctrl+Tab, Alt+underlined letter | Switch page |
| Up / Down in the sidebar | Previous / next page |
| Tab / Shift+Tab | Move between controls (Space or Enter presses buttons and ticks boxes) |
| Up / Down in the flag list | Previous / next flag |
| Enter or double-click on an app (Apps) | Change its kind |
| Y / N / U / T | Answer the selected flag: yes / no / not sure / I was testing |
| Space, R | Play or pause the replay, restart it |
| Delete | Delete the selected diary entry (asks first) |
| F5 | Refresh |
| Esc | Close the window (MotorSense keeps running in the tray) |

### Games and other apps

Games (flicks, aim corrections, rhythm-game streams, fidgeting while
spectating), drawing apps and remote control move the mouse in ways that
have nothing to do with everyday pointing. Time in them is still recorded,
but it is never flagged as tremor and is kept out of your everyday trends
and normal ranges. Overview shows how much was left out today.

| Kind | Examples | Analysis |
|---|---|---|
| Everyday app | browsers, documents, coding | included |
| Chat / calls | WhatsApp, Discord, Teams, Zoom | included |
| Video / music | video players, Spotify, Netflix | included |
| Game launcher / companion | Steam, Overwolf, Epic, Battle.net (their menus are ordinary pointing) | included |
| Game | anything you play | left out (and measured separately, below) |
| Drawing / design | painting, photo and video editing, 3D | left out |
| Remote control / mouse sharing | remote desktop, VMs, Mouse Without Borders, Synergy | left out |
| Leave out (other reason) | anything else whose mouse use you don't want counted | left out |

Mouse Without Borders and similar tools rarely have the foreground, so the
dependable part is that on the computer whose mouse you're using, the mouse
moves but the cursor doesn't while you control the other one: that time is
left out automatically (see below).

An app's kind comes from, in order: your own answer; built-in lists of
well-known apps; Windows' own game list (Game Bar) or a game store's install
folder (Steam, Epic, GOG, Riot, Battle.net, Xbox, ...); otherwise a small
model that estimates the chance it's a game from how it's used (full screen,
mouse taken over by the program, cursor hidden while the mouse moves). When
the model thinks an app is a game, it's treated as one and you get a
notification asking what kind of app it is (never a window popping up over
the game). Your answer is remembered and also trains the model. Any stretch where
a program takes over the mouse (it moves but the cursor doesn't, like a
browser game) is left out whatever the app, and **Gaming mode** in the tray
menu leaves out the next 3 hours by hand.

**Game analysis (experimental).** Raw input measures the hand, not the
cursor, so in-game sensitivity doesn't matter, and a game you keep playing is
a repeatable task. In game time MotorSense measures flick speed, corrections
per flick, tremor while holding aim, rapid key-press interval and variability
(the same idea as the clinical finger-tapping test), and click hold time. They
appear in Trends marked experimental and are never used for notifications,
because getting better at a game changes them too. Next steps: per-game
baselines (an FPS and a rhythm game are different tasks), separating skill
learning from decline (a slowly rising trend in a game played for months is
practice; a fall after a long plateau is not), and slowing over a burst of
presses (the "sequence effect" that clinicians look for in tapping).

### Privacy

- Everything stays on this computer: `%LOCALAPPDATA%\MotorSense` for the
  installed app, `.\data` when run from source.
- The database is encrypted (SQLCipher, AES-256). Its key is protected by
  Windows (DPAPI), so only your Windows account on this computer can open it.
  This protects copies of the file (backups, cloud sync, a lost drive). It
  can't protect against software already running as you.
- Only the name of the program in the foreground is recorded (plus whether
  it is full screen, whether the cursor is hidden or the mouse taken over,
  and which game store installed it), never window titles, file paths or
  anything you type.
- Typing rhythm is opt-in and records key hold and gap times only. Which
  keys were pressed is never stored.

## How it works

| Stage | File | What it does |
|---|---|---|
| Capture | `capture.py`, `touchpad.py` | Raw mouse reports (before pointer acceleration), precision-touchpad finger contacts (mm, hardware timestamps), optional keystroke timing |
| Storage | `schema.py`, `db.py` | Database layout; encrypted SQLite (SQLCipher, key protected by DPAPI on Windows or the system keychain on macOS / Linux), automatic encryption of older databases |
| Features | `features.py` | Splits input into movements, rests (holds) and clicks. Measures speed, smoothness, corrections and 4-12 Hz tremor |
| Baseline | `baseline.py`, `diary.py` | Daily values per time of day. A generic baseline is blended into a personal one as history builds up. CUSUM change detection against the last 7-90 days and against your first month. Diary-excluded days are left out |
| Context | `context.py` | What kind of app was in use at each moment (everyday, chat, video, launcher, game, drawing, remote, left out), the game-detection model and its questions |
| Flags | `flags.py`, `model.py` | "Likely" / "uncertain" tremor moments with replay clips, trend flags, review feedback, and a personal logistic-regression model trained on your answers |
| Testing | `simulate.py` | Simulated tremor added to a recording of your own finger, run through the real detector (Settings > Test tremor detection) |
| Report | `report.py` | Self-contained printable HTML summary for a clinician |
| App | `app.py`, `dashboard.py`, `notifier.py`, `themes.py`, `config.py`, `system.py`, `shortcuts.py`, `maintenance.py`, `icon.py` | Tray app, scheduled analysis, Windows notifications, dashboard and themes, OS differences (open files, dark mode, start at login), raw-data retention |
| Packaging | `build.py`, `installer.iss`, `requirements-app.txt`, `.github/workflows/build.yml` | Clean-environment PyInstaller build, Inno Setup installer, x64 + native ARM64 CI builds |

Debug tools: `python capture.py` (record only), `python dbstats.py` (data
quality), `python features.py --summary` (daily feature summary),
`python main.py` (record with the live visualizer).

## Development

```
pip install -r requirements.txt
python -m pytest tests          # known-answer signals, months of simulated users, encryption,
                                # diary, keystroke pairing, personal model, report, themes
python app.py --selftest        # start everything, analyse once, open the UI, exit
python build.py --test          # build the installer + portable exe; silently install,
                                # self-test and uninstall; self-test the portable exe
```

Pushing to GitHub runs `.github/workflows/build.yml`, which tests and builds
native x64 and ARM64 versions and attaches them to the run. It assumes this
folder is the repository root.

## macOS and Linux

Started, not finished. Everything except input capture is now portable: the
analysis, database (the key goes into macOS Keychain or GNOME Keyring /
KWallet), settings, start at login (a LaunchAgent / an XDG autostart entry)
and dashboard. CI runs the tests on Ubuntu and macOS as well as Windows. What
each platform still needs:

| | macOS | Linux |
|---|---|---|
| Mouse | Quartz event tap (`CGEventTapCreate`, listen-only) for deltas, buttons and timestamps; needs the Input Monitoring permission | `evdev` (`/dev/input/event*`): raw relative motion with kernel timestamps, works on X11 and Wayland; the user must be in the `input` group (or a small udev rule) |
| Touchpad | `IOHIDManager` or the private MultitouchSupport framework for finger contacts | `evdev` multitouch (`ABS_MT_*`) gives finger positions in device units with their resolution in mm |
| Keyboard timing | the same event tap (key down / up only) | `evdev` key events |
| App in front | `NSWorkspace.frontmostApplication` | X11: `_NET_ACTIVE_WINDOW`; Wayland deliberately hides it (a GNOME / KDE extension can report it) |
| Games list | Steam / Epic / GOG install folders | Steam / Lutris / Heroic folders, Proton (`steam_app_*`) process names |
| Notifications | `UNUserNotificationCenter` (needs a signed app bundle) | `notify-send` / D-Bus |
| Packaging | PyInstaller `.app` in a notarised `.dmg` (needs an Apple developer account) | AppImage or Flatpak (Flatpak's sandbox blocks `/dev/input`, so AppImage / .deb first) |

Each backend writes the same tables (`schema.py`), so features, flags and
trends need no changes. They need real Macs and Linux PCs (a laptop
touchpad and a mouse each) to develop and test on.

## Known limitations

- The thresholds (movement/hold detection, tremor flag levels, how big a
  change must be before it is reported) are reasoned starting points. Tune
  them on a few weeks of real data.
- The generic baseline values are placeholders until data from many people
  exists. For that reason the "outside the typical range" check is shown in
  the dashboard but never notified.
- In simulation, about 7% of users with no real change get one false "notice"
  per year (measured with the 10 movement features; typing adds two more).
- Mouse distances assume 800 CPI (software can't read a mouse's CPI). Each
  device is only ever compared with itself.
- The ARM64 build is produced by CI but hasn't been run on a physical ARM PC.

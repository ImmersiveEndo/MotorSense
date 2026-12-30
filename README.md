# MotorSense

A background app that learns how you normally use your mouse, touchpad and
(optionally) keyboard, and points out sustained changes in movement over
time, such as resting tremor, slowing, or less smooth movement. It is not a
medical device and cannot diagnose anything.

> **Platforms:** **Windows 10 and 11** (x64 and ARM64) is the main, fully
> tested version. **macOS** (Apple Silicon and Intel) and **Linux** (x64 and
> ARM64) builds are new and still being tested on real hardware: they are
> built and checked automatically, but please report anything that doesn't
> work (see [macOS and Linux](#macos-and-linux)).

## Download

Get the latest version from the
[Releases page](https://github.com/ImmersiveEndo/MotorSense/releases/latest):

| System | File | How to install |
|---|---|---|
| Windows (most PCs) | `MotorSense-Setup-<version>-x64.exe` | Run it. No administrator rights needed. |
| Windows on ARM | `MotorSense-Setup-<version>-arm64.exe` | Run it. |
| Windows, no install | `MotorSense-portable-x64.exe` | Run it from anywhere. |
| Mac with Apple Silicon (M1 and later) | `MotorSense-<version>-macos-arm64.dmg` | Open it and drag MotorSense into Applications. |
| Mac with Intel | `MotorSense-<version>-macos-x64.dmg` | The same. |
| Linux | `MotorSense-<version>-linux-x64.tar.gz` (or `-arm64`) | Unpack it and run `./install.sh`. |

None of them needs anything else installed. The apps aren't signed with a
paid certificate yet, so the first time:

- **Windows** may show "Windows protected your PC": click *More info*, then
  *Run anyway*.
- **macOS** says it "can't be opened" or "can't check it for malicious
  software": open *System Settings > Privacy & Security*, scroll down and
  click *Open Anyway* (or right-click the app and choose *Open*). Then allow
  MotorSense under *Input Monitoring* when asked, and quit and reopen it.
- **Linux**: MotorSense needs to read your mouse and touchpad. `install.sh`
  tells you if one more step is needed: `sudo usermod -aG input $USER`, then
  sign out and back in.

## Using it

The installer adds MotorSense to the Start menu (or Applications, or your app
menu) and starts it when you sign in, so it doesn't depend on anyone
remembering to open it (this can be turned off in Settings, and stays off
through updates). `python app.py` runs it from source. MotorSense lives in the
system tray (the menu bar on a Mac); click the icon to open the dashboard,
whose pages are listed down the left:

- **Overview**: current status (for the first ~3 weeks it is learning your
  normal patterns, and nothing is reported as a trend), plus **Report for
  your doctor**, a printable summary that opens in your browser (print or
  "Save as PDF").
- **Flags**: resting moments that looked like tremor, with a magnified replay
  of the finger trace. (Tremor while moving can be flagged too, in Settings,
  but it's off by default: see Known limitations.) Mark each one as tremor / not tremor, or
  "Disregard" if you're not sure or were deliberately imitating a tremor (those moments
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
  the system; three text sizes with bigger click targets; readable and
  dyslexia-friendly fonts; replays that don't autoplay), start at sign-in,
  notifications and how many "uncertain" tremor flags a day you want at most,
  typing rhythm, raw-data retention, **Mouse sensitivity** (tell MotorSense
  when you change a mouse's DPI), delete all data, and **Test tremor
  detection** (below).

On Windows, notifications are real Windows notifications: they stay in the
notification centre (Win+N), and clicking one opens the right tab. On macOS and
Linux they are the system's ordinary notifications. While something is full
screen (a video, a game, a presentation) Windows would only drop them silently
into the notification centre, so MotorSense holds them back and shows them as
soon as the screen is free.

### Movement check-in

Everyday use is messy: what you do with the mouse changes from day to day.
**Overview > Movement check-in** is the controlled version, about a minute long
and the same every time:

1. **Clicking**: 30 circles, one at a time (fixed sizes, distances and order),
   as fast as you can while still hitting nearly all of them. Measured: movement time,
   throughput (Fitts' law, bits per second, the standard measure of pointing
   speed for the difficulty), accuracy, path efficiency (how straight) and
   corrections per movement.
2. **Rest hold** (touchpad only): one finger still on the touchpad for 20
   seconds, measured exactly like an everyday rest (tremor size, rhythm, peak
   frequency).

Each result is shown next to your usual (the middle value of your last 10
check-ins on the same kind of device, with the same hand), with an optional
label such as "tired". **Export check-ins** saves them as a CSV with dates, labels
and measures only, for study use. Check-in minutes are left out of everyday
learning. It isn't a diagnosis and there's no score to beat.

### Testing detection
**Settings > Test tremor detection** (also in the tray menu) records 8 seconds
of your own finger on the touchpad, resting or moving slowly. It then adds a
simulated tremor of 0.05 to 2 mm (peak to peak) at 5 Hz (typical of
Parkinson's rest tremor) and 8 Hz (typical of essential tremor) and runs each
version through the same detector, thresholds and personal model the app uses
all day. The table shows which sizes would be caught. The simulated tremor
wanders in frequency, swells and fades, and moves along an ellipse, and is
rounded to the touchpad's own resolution, so it behaves like a real one would
on your hardware. "Send a test flag" saves one result as a flag (marked as a
test, so nothing learns from it) and sends its notification, to check the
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
| Y / N / D | Answer the selected flag: yes / no / disregard |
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

- Everything stays on this computer: `%LOCALAPPDATA%\MotorSense` on Windows,
  `~/Library/Application Support/MotorSense` on a Mac,
  `~/.local/share/MotorSense` on Linux, `./data` when run from source.
- The database is encrypted (SQLCipher, AES-256). Its key is protected by
  Windows (DPAPI), the macOS Keychain or the Linux keyring (GNOME Keyring /
  KWallet), so only your account on this computer can open it.
  This protects copies of the file (backups, cloud sync, a lost drive). It
  can't protect against software already running as you.
- Only the name of the program in the foreground is recorded (plus whether
  it is full screen, whether the cursor is hidden or the mouse taken over,
  and which game store installed it), never window titles, file paths or
  anything you type. Turn off **Settings > Remember program names** to store
  only a category ("game", "everyday app"...); you can also replace the names
  already stored. Lesser-known games then need Gaming mode (tray menu).
- Typing rhythm is opt-in and records key hold and gap times, and whether a
  key was a modifier such as Shift. Which keys were pressed is never stored.

### Disk space

Raw input is stored compressed, about 4 bytes per event (a touchpad reports
~125 times a second while a finger is on it): roughly 5 MB per day of normal
use. It's kept for 30 days by default (Settings > raw-data retention, 7 days
minimum). The measurements taken from it (one row per movement, rest, click
and keystroke, about 1 MB per day) are kept for 60 days; after that each day
is folded into the daily summary values the trend analysis uses, which take a
few kB. Flags, their replay clips, your reviews and the diary are always
kept. So the data folder levels off at roughly 150-200 MB instead of growing,
and the space is given back to the disk as old data is deleted. Older
versions stored about ten times as much; updating converts the existing data
automatically.

## How it works

| Stage | File | What it does |
|---|---|---|
| Capture | `capture.py` (Windows), `capture_mac.py`, `capture_linux.py`, `capture_common.py`, `touchpad.py` | Raw mouse reports (before pointer acceleration), touchpad finger contacts (mm, hardware timestamps), optional keystroke timing |
| Storage | `schema.py`, `db.py`, `rawstore.py`, `maintenance.py` | Database layout; encrypted SQLite (SQLCipher, key protected by DPAPI on Windows or the system keychain on macOS / Linux); raw input in compressed chunks; retention and giving space back |
| Features | `features.py` | Splits input into movements, rests (holds) and clicks. Measures speed, smoothness, corrections and 4-12 Hz tremor. Rests: slow drift removed (line fit + 1 Hz high-pass), multitaper spectrum, and a "rhythm" score: how much of the motion sits in one spectral peak above the background, which separates a steady tremor from random unsteadiness |
| Baseline | `baseline.py`, `diary.py` | Daily values per time of day. A generic baseline is blended into a personal one as history builds up. CUSUM change detection against the last 7-90 days and against your first month. Diary-excluded days are left out |
| Context | `context.py` | What kind of app was in use at each moment (everyday, chat, video, launcher, game, drawing, remote, left out), the game-detection model and its questions |
| Flags | `flags.py`, `model.py` | "Likely" / "uncertain" tremor moments with replay clips, trend flags, review feedback, and a personal logistic-regression model trained on your answers |
| Check-in | `checkin.py` | Fixed clicking and rest-hold task, compared with your earlier ones and exportable as CSV (Overview > Movement check-in) |
| Testing | `simulate.py` | Simulated tremor added to a recording of your own finger, run through the real detector (Settings > Test tremor detection) |
| Report | `report.py` | Self-contained printable HTML summary for a clinician |
| App | `app.py`, `analysis_worker.py`, `scaling.py`, `dashboard.py`, `notifier.py`, `themes.py`, `config.py`, `system.py`, `shortcuts.py`, `icon.py` | Tray app, scheduled analysis (in its own low-priority process, so it never stalls the window), notifications, dashboard and themes, OS differences (recorder, single instance, open files, dark mode, start at login) |
| Packaging | `build.py`, `installer.iss`, `requirements-app.txt`, `.github/workflows/build.yml` | Clean-environment PyInstaller build: Windows installer (Inno Setup) and portable exe, macOS `.dmg`, Linux `.tar.gz`; CI builds every platform natively and publishes releases |

Debug tools: `python capture.py` (record only), `python dbstats.py` (data
quality), `python features.py --summary` (daily feature summary),
`python main.py` (record with the live visualizer).

## Study

[`study/`](study/README.md) holds a small, pre-planned pilot (can the check-in
tell a person's two hands apart?), its analysis script and related research. It
isn't part of the app.

`study/sensitivity.py` tests the trend analysis with a known answer: it adds a
made-up slowdown to your own past days and reports how soon it's noticed and how
often there's a false alarm.

## Development

```
pip install -r requirements.txt
python -m pytest tests          # known-answer signals, months of simulated users, encryption,
                                # diary, keystroke pairing, personal model, report, themes
python app.py --selftest        # start everything, analyse once, open the UI, exit
python build.py --test          # build for this platform and self-test it (Windows: silently
                                # install, self-test and uninstall; self-test the portable exe)
```

Pushing to GitHub runs `.github/workflows/build.yml`, which tests and builds
every platform natively (Windows x64 / ARM64, macOS Apple Silicon / Intel,
Linux x64 / ARM64) and attaches the results to the run. Pushing a version tag
(`git tag v0.5.0 && git push --tags`) also publishes them as a GitHub release.

## macOS and Linux

New in 0.5.0. Everything apart from input recording was already shared; each
platform now has its own recorder, writing exactly the same data, so the
analysis, flags, trends and reports are identical everywhere.

| | macOS (`capture_mac.py`) | Linux (`capture_linux.py`) |
|---|---|---|
| Touchpad | Every finger's position from Apple's MultitouchSupport framework, converted to mm with the trackpad's own size | Kernel multitouch events (`/dev/input`, `ABS_MT_*`): finger positions with the device's units per mm, kernel timestamps; works on X11 and Wayland |
| Mouse | Listen-only Quartz event tap (pointer deltas, buttons, wheel) | Raw relative motion from `/dev/input`, before acceleration |
| Keyboard timing (opt-in) | The same event tap (key down / up times only) | `/dev/input` key events (times only) |
| Permission | *Input Monitoring* (asked on first start); trackpad recording works without it | Membership of the `input` group |
| App in front | `NSWorkspace` | X11 `_NET_ACTIVE_WINDOW`; Wayland hides this from other programs, so there everything counts as ordinary use (use Gaming mode for games) |
| Notifications | System notifications | `notify-send` |
| Tray | Menu bar | System tray; desktops without one (GNOME without the AppIndicator extension) keep the window open instead |

Still to do: testing on more real Macs and Linux PCs; a signed and notarised
macOS app (needs an Apple developer account); recognising full-screen and
mouse-capturing games automatically on macOS; Flatpak / .deb packages.

## Known limitations

- Tremor while moving is a weak signal: slow, careful movements contain small
  corrections in the same frequency range. In early real-world use
  every one of these flags that was reviewed was a false alarm, so they are no
  longer raised by default; the measure is still followed as a trend.
- The thresholds (movement/hold detection, tremor flag levels, how big a
  change must be before it is reported) are reasoned starting points. Tune
  them on a few weeks of real data.
- The generic baseline values are placeholders until data from many people
  exists. For that reason the "outside the typical range" check is shown in
  the dashboard but never notified.
- In simulation, about 7% of users with no real change get one false "notice"
  per year (measured with the 10 movement features; typing adds two more).
- Mouse distances assume 800 CPI (software can't read a mouse's CPI). Each
  device is only ever compared with itself. Windows' pointer speed is read
  and corrected for automatically; a DPI change on the mouse can't be detected
  reliably from the data, so it's recorded by you (Settings > Mouse
  sensitivity). After you adapt, movement measures counted against the screen
  return to normal, so nothing is rescaled; the adjustment minutes are left out
  and tremor-while-moving flags wait for fresh history at the new setting.
- The ARM64 Windows build and the macOS and Linux builds are built and
  self-tested by CI but haven't yet been run by real users on those machines.

## License

MotorSense is open source under the [Apache License 2.0](LICENSE): you can use,
change and share it, including commercially, as long as you keep the license
and copyright notices (see [NOTICE](NOTICE)). It comes with no warranty, and it
is not a medical device.

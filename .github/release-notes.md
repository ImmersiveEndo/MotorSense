MotorSense learns how you normally use your mouse, touchpad and (optionally) keyboard, and points out sustained changes in movement over time. **It is not a medical device and cannot diagnose anything.**

## Which file do I need?

| System | Download |
|---|---|
| Windows (most PCs) | `MotorSense-Setup-0.5.7-x64.exe` |
| Windows on ARM | `MotorSense-Setup-0.5.7-arm64.exe` |
| Windows, without installing | `MotorSense-portable-x64.exe` |
| Mac with Apple Silicon (M1 and later) | `MotorSense-0.5.7-macos-arm64.dmg` |
| Mac with Intel | `MotorSense-0.5.7-macos-x64.dmg` |
| Linux | `MotorSense-0.5.7-linux-x64.tar.gz` (or `-arm64`), then run `./install.sh` |

The apps aren't signed with a paid certificate yet. First-time steps for each system are in the [README](https://github.com/ImmersiveEndo/MotorSense#download).

## What's new in 0.5.7

- **More reliable check-ins.** An accidental double-click used to count as an impossibly fast movement and could double the score. It's now ignored, and earlier check-ins are corrected.
- **One odd day can't raise a "sustained change" notice any more.** It now takes at least three.
- **Clicks and typing made by programs no longer count as yours.** Auto-clickers and similar tools were mixed into click and key hold times.

## What's new in 0.5.6

- **Clearer about what is recorded.** The welcome message now says that MotorSense notes which program is in front, and what it never records.
- **You can turn program names off** (Settings > Remember program names). Only a category, such as "game" or "everyday app", is then stored, and you can replace the names already stored. Lesser-known games then need Gaming mode in the tray menu.

## What's new in 0.5.5

- **The movement check-in is now on the Overview page** instead of in Settings, and shows how many you've done and when the last one was.
- **Far fewer false alarms: tremor while moving is no longer flagged by default.** In early real-world use, every one of these flags that was reviewed was a false alarm. It's still measured and followed as a trend, and you can turn the flags back on in Settings > Behaviour. Resting tremor is flagged as before.
- **Check-ins now ask which hand you're using,** and "your usual" only uses check-ins with the same hand, so trying your other hand doesn't shift it.
- **Check-ins no longer reward rushing.** You're told if you missed too many circles, and the CSV has a new column, effective throughput, which corrects speed for accuracy.

## What's new in 0.5.4

- **Movement check-in** (Settings > Testing). A short task that's the same every time, so results can be compared from day to day: click 30 circles at your own pace, then (on a touchpad) rest one finger still for 20 seconds. You see movement time, throughput, accuracy, path efficiency, corrections and rest tremor next to your usual, with an optional label such as "left hand". **Export check-ins** saves them as a CSV with no names. Check-in minutes are left out of everyday learning.

## What's new in 0.5.3

- **Choose how many tremor flags you get.** Settings > Behaviour: "At most N 'uncertain' tremor flags a day" (default 12; 0 means only 'likely' ones). 'Likely' flags are always added.
- **Mouse sensitivity changes are handled.** Windows' pointer speed is read and corrected for automatically, so changing it no longer looks like a change in how you move. A mouse's own DPI can't be read, so when you change it, tell MotorSense in Settings > Mouse sensitivity: the minutes while you get used to it are left out, and tremor-while-moving flags for that mouse wait for fresh history instead of firing on the new setting.
- Tremor-while-moving now has its own threshold for each mouse and touchpad.
- The Settings page scrolls when the window is small.

## What's new in 0.5.2

- **The window no longer stalls.** The analysis now runs in its own low-priority background process, so opening MotorSense or switching to it is instant even while an analysis is running (or the laptop is throttling on battery).
- **"Disregard" replaces "Not sure" and "I was testing".** One button (shortcut D) hides the flag and keeps it, and the minutes around it, out of everything MotorSense learns from. It stays under "Recently reviewed" for 24 hours in case you change your mind. Earlier "not sure" and "testing" answers are converted automatically.
- **Better at telling tremor from ordinary unsteadiness.** Rests are now measured with slow drift removed more thoroughly, a multitaper spectrum (steadier on short rests) and a new *rhythm* score: how much of the motion sits in one steady peak above the background. Rest flags now need a clear rhythm as well as a minimum size, and the trend "Steady rhythm in resting motion" replaces "Rhythmic share". The last 30 days are re-measured once after updating, in the background.
- The personal tremor model uses the rhythm score too, and retrains from your answers.

## What's new in 0.5.1

- **Storage now levels off instead of growing.** The measurements MotorSense takes from your input (about 1 MB a day) were kept forever. After 60 days each day is now folded into the small daily summaries the trend analysis uses, so the data folder settles at roughly 150-200 MB. Flags, replays, reviews and the diary are always kept.
- **Your history is safe across future updates.** An update that improves the analysis used to re-calculate everything from scratch, which would have lost every day whose raw input had already been deleted (older than 30 days). Now only the days that still have raw input are re-calculated.
- **Less work while the computer is idle.** The recorder no longer writes to disk twice a second when nothing is happening, and the trend analysis only re-runs when there is something new.
- **Recording can't silently stop.** If saving ever fails (disk full, database briefly busy), the input is kept and saved on the next try, and a recorder that stops is restarted.
- Daily summaries near a daylight-saving change are no longer shifted by an hour.
- The copyright and installer now carry the author's name.

## What's new in 0.5.0

- **macOS and Linux versions (new, please report problems).** Finger positions on the trackpad / touchpad in real millimetres, mouse movement and opt-in typing rhythm, with the same analysis, flags and reports as on Windows. macOS asks for the Input Monitoring permission; on Linux you need to be in the `input` group (the installer tells you how).
- **About 10× less disk space.** Raw input is now stored compressed (~5 MB per day instead of ~50 MB), and space is given back to the disk when old raw data is deleted. Existing data is converted automatically the first time 0.5.0 starts (it takes up to a minute).
- **Test tremor detection** (Settings, or the tray menu): records a few seconds of your own finger, adds simulated tremors of different sizes, and shows which ones MotorSense would catch. "Send a test flag" checks the notification too.
- **Notifications no longer go missing behind full-screen apps.** Windows hides notification banners while a video or game is full screen; MotorSense now waits until the screen is free.
- Customisable keyboard shortcuts (Settings > Keyboard shortcuts).
- Released under the Apache License 2.0.

MotorSense learns how you normally use your mouse, touchpad and (optionally) keyboard, and points out sustained changes in movement over time. **It is not a medical device and cannot diagnose anything.**

## Which file do I need?

| System | Download |
|---|---|
| Windows (most PCs) | `MotorSense-Setup-0.5.0-x64.exe` |
| Windows on ARM | `MotorSense-Setup-0.5.0-arm64.exe` |
| Windows, without installing | `MotorSense-portable-x64.exe` |
| Mac with Apple Silicon (M1 and later) | `MotorSense-0.5.0-macos-arm64.dmg` |
| Mac with Intel | `MotorSense-0.5.0-macos-x64.dmg` |
| Linux | `MotorSense-0.5.0-linux-x64.tar.gz` (or `-arm64`), then run `./install.sh` |

The apps aren't signed with a paid certificate yet. First-time steps for each system are in the [README](https://github.com/ImmersiveEndo/MotorSense#download).

## What's new in 0.5.0

- **macOS and Linux versions (new, please report problems).** Finger positions on the trackpad / touchpad in real millimetres, mouse movement and opt-in typing rhythm, with the same analysis, flags and reports as on Windows. macOS asks for the Input Monitoring permission; on Linux you need to be in the `input` group (the installer tells you how).
- **About 10× less disk space.** Raw input is now stored compressed (~5 MB per day instead of ~50 MB), and space is given back to the disk when old raw data is deleted. Existing data is converted automatically the first time 0.5.0 starts (it takes up to a minute).
- **Test tremor detection** (Settings, or the tray menu): records a few seconds of your own finger, adds simulated tremors of different sizes, and shows which ones MotorSense would catch. "Send a test flag" checks the notification too.
- **Notifications no longer go missing behind full-screen apps.** Windows hides notification banners while a video or game is full screen; MotorSense now waits until the screen is free.
- Customisable keyboard shortcuts (Settings > Keyboard shortcuts).
- Released under the Apache License 2.0.

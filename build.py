"""Build MotorSense for the platform this runs on.

    python build.py            # build
    python build.py --test     # ...then self-test what was built

Outputs in dist/:
  Windows  MotorSense-Setup-<version>-<arch>.exe   installer (recommended): per-user, no admin
                                                   rights, Start menu entry, optional start-with-
                                                   Windows, clean uninstall (needs Inno Setup 6:
                                                   winget install JRSoftware.InnoSetup)
           MotorSense-portable-<arch>.exe          portable single file, runs from anywhere
  macOS    MotorSense-<version>-macos-<arch>.dmg   drag MotorSense into Applications
  Linux    MotorSense-<version>-linux-<arch>.tar.gz   unpack and run ./install.sh

None of them needs Python or anything else installed.

The build happens in a dedicated virtual environment containing only
requirements-app.txt. Building from your everyday Python would let
PyInstaller bundle anything that pandas/scipy *optionally* import (such as
PyTorch), making the app hundreds of MB larger for no benefit.

<arch> is that of the Python running this script (x64 or arm64). .github/workflows/build.yml
builds every platform and architecture on GitHub's runners, and publishes them as a release
when a version tag (v0.5.0, ...) is pushed.
"""

import argparse
import glob
import os
import platform
import plistlib
import shutil
import subprocess
import sys
import tarfile
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

import config  # noqa: E402

IS_WINDOWS = sys.platform == "win32"
IS_MAC = sys.platform == "darwin"
ARCH = "arm64" if platform.machine().lower() in ("arm64", "aarch64") else "x64"
TEMP = tempfile.gettempdir()
VENV = os.path.join(TEMP, f"{config.APP_NAME}-build-venv")
# PyInstaller writes paths unescaped into its generated .spec file, so a quote
# in the project path (as in "Parkinson's Mouse") breaks it: build from a copy.
STAGE = os.path.join(TEMP, f"{config.APP_NAME}-build")
DIST = os.path.join(HERE, "dist")
NAME = config.APP_NAME


def venv_python():
    py = os.path.join(VENV, "Scripts", "python.exe") if IS_WINDOWS else os.path.join(VENV, "bin", "python")
    requirements = os.path.join(HERE, "requirements-app.txt")
    stamp = os.path.join(VENV, "requirements.stamp")
    wanted = open(requirements, encoding="utf-8").read()
    if not os.path.exists(py) or not os.path.exists(stamp) or open(stamp, encoding="utf-8").read() != wanted:
        print(f"Creating clean build environment in {VENV} ...")
        shutil.rmtree(VENV, ignore_errors=True)
        subprocess.run([sys.executable, "-m", "venv", VENV], check=True)
        subprocess.run([py, "-m", "pip", "install", "--quiet", "--upgrade", "pip"], check=True)
        subprocess.run([py, "-m", "pip", "install", "--quiet", "-r", requirements], check=True)
        with open(stamp, "w", encoding="utf-8") as f:
            f.write(wanted)
    return py


def find_iscc():
    candidates = [
        os.path.join(os.environ.get("LOCALAPPDATA", ""), "Programs", "Inno Setup 6", "ISCC.exe"),
        os.path.join(os.environ.get("ProgramFiles(x86)", ""), "Inno Setup 6", "ISCC.exe"),
        os.path.join(os.environ.get("ProgramFiles", ""), "Inno Setup 6", "ISCC.exe"),
    ]
    return next((c for c in candidates if os.path.exists(c)), shutil.which("iscc"))


def stage_sources(py):
    """Copy the sources to a quote-free folder and draw the icon (.ico / .png for PyInstaller)."""
    shutil.rmtree(STAGE, ignore_errors=True)
    os.makedirs(STAGE)
    for src in glob.glob(os.path.join(HERE, "*.py")) + [os.path.join(HERE, "installer.iss"),
                                                       os.path.join(HERE, "LICENSE")]:
        if os.path.exists(src):
            shutil.copy2(src, STAGE)
    if IS_WINDOWS:
        icon = os.path.join(STAGE, "motorsense.ico")
        code = f"from icon import write_ico; write_ico(r'{icon}')"
    else:
        icon = os.path.join(STAGE, "motorsense.png")          # PyInstaller turns it into .icns on macOS
        code = f"from icon import make_icon; make_icon(512).save(r'{icon}')"
    subprocess.run([py, "-c", code], cwd=STAGE, check=True)
    return icon


def pyinstaller(py, icon, onefile=False):
    mode = "onefile" if onefile else "onedir"
    args = [
        py, "-m", "PyInstaller", os.path.join(STAGE, "app.py"),
        "--name", NAME, f"--{mode}", "--windowed", "--noconfirm", "--log-level", "WARN",
        "--icon", icon,
        "--distpath", os.path.join(STAGE, f"dist-{mode}"),
        "--workpath", os.path.join(STAGE, f"work-{mode}"),
        "--specpath", os.path.join(STAGE, f"spec-{mode}"),
        "--paths", STAGE,
        "--hidden-import", "PIL._tkinter_finder",
    ]
    # Modules the app imports only on its own platform, or lazily.
    if IS_WINDOWS:
        args += ["--hidden-import", "pystray._win32", "--hidden-import", "capture",
                 "--collect-submodules", "winrt"]                       # notifications (notifier.py)
    elif IS_MAC:
        args += ["--hidden-import", "pystray._darwin", "--hidden-import", "capture_mac",
                 "--hidden-import", "Quartz", "--hidden-import", "AppKit", "--hidden-import", "keyring.backends.macOS",
                 "--osx-bundle-identifier", "com.motorsense.app"]
    else:
        args += ["--hidden-import", "pystray._xorg", "--hidden-import", "capture_linux",
                 "--collect-submodules", "Xlib", "--collect-submodules", "keyring.backends",
                 "--add-data", f"{icon}:."]
    subprocess.run(args, cwd=STAGE, check=True)
    out = os.path.join(STAGE, f"dist-{mode}")
    if IS_MAC:
        return os.path.join(out, NAME + ".app")
    return os.path.join(out, NAME + (".exe" if onefile and IS_WINDOWS else ""))


# ---- Windows ---------------------------------------------------------------

def build_installer(onedir, icon):
    iscc = find_iscc()
    if not iscc:
        print("Inno Setup not found: skipping the installer (winget install JRSoftware.InnoSetup).")
        return None
    out = os.path.join(STAGE, "installer")
    subprocess.run([iscc, "/Q", f"/DAppVersion={config.APP_VERSION}", f"/DArch={ARCH}", f"/DSrcDir={onedir}",
                    f"/DOutDir={out}", f"/DIconFile={icon}", os.path.join(STAGE, "installer.iss")], check=True)
    name = f"{NAME}-Setup-{config.APP_VERSION}-{ARCH}.exe"
    shutil.copy2(os.path.join(out, name), os.path.join(DIST, name))
    return os.path.join(DIST, name)


def test_installer(setup):
    """Silently install to a temp folder, self-test the installed app, uninstall."""
    target = os.path.join(TEMP, f"{NAME}-install-test")
    shutil.rmtree(target, ignore_errors=True)
    subprocess.run([setup, "/VERYSILENT", "/SUPPRESSMSGBOXES", "/NORESTART", "/TASKS=", "/NOSTARTUP=1", f"/DIR={target}"],
                   check=True, timeout=300)
    try:
        ok = selftest(os.path.join(target, f"{NAME}.exe"))
    finally:
        uninstaller = os.path.join(target, "unins000.exe")
        if os.path.exists(uninstaller):
            subprocess.run([uninstaller, "/VERYSILENT", "/SUPPRESSMSGBOXES", "/NORESTART"], timeout=300)
    return ok


# ---- macOS -----------------------------------------------------------------

def finish_mac_app(app):
    """Menu-bar app (no Dock icon), version, the permission prompt's explanation; then re-sign."""
    plist_path = os.path.join(app, "Contents", "Info.plist")
    with open(plist_path, "rb") as f:
        plist = plistlib.load(f)
    plist.update({
        "CFBundleName": NAME, "CFBundleDisplayName": NAME,
        "CFBundleShortVersionString": config.APP_VERSION, "CFBundleVersion": config.APP_VERSION,
        "LSUIElement": True,                       # lives in the menu bar
        "NSHumanReadableCopyright": "Copyright 2026 Adit Sood. Apache License 2.0",
        "NSInputMonitoringUsageDescription": "MotorSense measures how your mouse and trackpad move, to notice "
                                             "changes over time. It never records what you type.",
    })
    with open(plist_path, "wb") as f:
        plistlib.dump(plist, f)
    # Editing the bundle breaks PyInstaller's ad-hoc signature; Apple Silicon won't run unsigned code.
    subprocess.run(["codesign", "--force", "--deep", "--sign", "-", app], check=True)


def build_dmg(app):
    folder = os.path.join(STAGE, "dmg")
    shutil.rmtree(folder, ignore_errors=True)
    os.makedirs(folder)
    subprocess.run(["ditto", app, os.path.join(folder, NAME + ".app")], check=True)
    os.symlink("/Applications", os.path.join(folder, "Applications"))
    shutil.copy2(os.path.join(HERE, "LICENSE"), os.path.join(folder, "LICENSE.txt"))
    out = os.path.join(DIST, f"{NAME}-{config.APP_VERSION}-macos-{ARCH}.dmg")
    if os.path.exists(out):
        os.remove(out)
    subprocess.run(["hdiutil", "create", "-volname", NAME, "-srcfolder", folder, "-ov", "-format", "UDZO", out],
                   check=True)
    return out


# ---- Linux -----------------------------------------------------------------

INSTALL_SH = """#!/bin/sh
# Installs MotorSense for the current user (no root needed): ~/.local/lib/motorsense, a menu
# entry, and the `motorsense` command. Run ./install.sh --uninstall to remove it again.
set -e
HERE="$(cd "$(dirname "$0")" && pwd)"
DEST="$HOME/.local/lib/motorsense"
APPS="$HOME/.local/share/applications"
if [ "$1" = "--uninstall" ]; then
    rm -rf "$DEST" "$APPS/motorsense.desktop" "$HOME/.local/bin/motorsense" \\
           "${XDG_CONFIG_HOME:-$HOME/.config}/autostart/motorsense.desktop"
    echo "MotorSense removed (your recorded data is kept in ~/.local/share/MotorSense)."
    exit 0
fi
rm -rf "$DEST"
mkdir -p "$DEST" "$APPS" "$HOME/.local/bin"
cp -r "$HERE/MotorSense/." "$DEST/"
ln -sf "$DEST/MotorSense" "$HOME/.local/bin/motorsense"
cat > "$APPS/motorsense.desktop" <<EOF
[Desktop Entry]
Type=Application
Name=MotorSense
Comment=Notices changes in how you use your mouse and touchpad
Exec="$DEST/MotorSense"
Icon=$DEST/_internal/motorsense.png
Categories=Utility;MedicalSoftware;
EOF
echo "MotorSense installed. Start it from your app menu, or run: motorsense"
if ! id -nG | grep -qw input; then
    echo
    echo "One more step: MotorSense needs to read your mouse and touchpad. Run"
    echo "    sudo usermod -aG input \\$USER"
    echo "then sign out and back in."
fi
"""


def build_tarball(onedir):
    out = os.path.join(DIST, f"{NAME}-{config.APP_VERSION}-linux-{ARCH}.tar.gz")
    installer = os.path.join(STAGE, "install.sh")
    with open(installer, "w", encoding="utf-8", newline="\n") as f:
        f.write(INSTALL_SH)
    os.chmod(installer, 0o755)
    top = f"{NAME}-{config.APP_VERSION}"
    with tarfile.open(out, "w:gz") as tar:
        tar.add(onedir, arcname=f"{top}/MotorSense")
        tar.add(installer, arcname=f"{top}/install.sh")
        tar.add(os.path.join(HERE, "LICENSE"), arcname=f"{top}/LICENSE")
    return out


# ---- all -------------------------------------------------------------------

def selftest(exe):
    import tempfile
    with tempfile.TemporaryDirectory(prefix="MotorSense-selftest-", ignore_cleanup_errors=True) as data:
        env = dict(os.environ, MOTORSENSE_DATA_DIR=data)
        result = subprocess.run([exe, "--selftest"], timeout=300, env=env)
    return result.returncode == 0


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--test", action="store_true", help="self-test what was built")
    parser.add_argument("--no-portable", action="store_true", help="Windows: only build the installer")
    args = parser.parse_args()

    py = venv_python()
    icon = stage_sources(py)
    os.makedirs(DIST, exist_ok=True)
    built, tests = [], []

    if IS_WINDOWS:
        setup = build_installer(pyinstaller(py, icon), icon)
        if setup:
            built.append(setup)
            tests.append(("Installer: install + self-test + uninstall", lambda: test_installer(setup)))
        if not args.no_portable:
            portable = os.path.join(DIST, f"{NAME}-portable-{ARCH}.exe")
            shutil.copy2(pyinstaller(py, icon, onefile=True), portable)
            built.append(portable)
            tests.append(("Portable exe self-test", lambda: selftest(portable)))
    elif IS_MAC:
        app = pyinstaller(py, icon)
        finish_mac_app(app)
        built.append(build_dmg(app))
        tests.append(("App self-test", lambda: selftest(os.path.join(app, "Contents", "MacOS", NAME))))
    else:
        onedir = pyinstaller(py, icon)
        built.append(build_tarball(onedir))
        tests.append(("App self-test", lambda: selftest(os.path.join(onedir, NAME))))

    print(f"\nBuilt for {sys.platform} {ARCH}:")
    for path in built:
        print(f"  {path} ({os.path.getsize(path) / 1e6:.0f} MB)")

    if args.test:
        ok = True
        for label, run in tests:
            passed = run()
            print(label, "passed" if passed else "FAILED")
            ok &= passed
        sys.exit(0 if ok else 1)


if __name__ == "__main__":
    main()

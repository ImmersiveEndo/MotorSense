"""Build MotorSense for Windows.

    python build.py            # installer + portable exe
    python build.py --test     # ...then self-test both

Outputs in dist/:
  MotorSense-Setup-<version>-<arch>.exe   installer (recommended): per-user, no admin
                                          rights, Start menu entry, optional start-with-
                                          Windows, clean uninstall
  MotorSense-portable-<arch>.exe          portable single file, runs from anywhere

Neither needs Python or anything else installed on the target PC.

The build happens in a dedicated virtual environment containing only
requirements-app.txt. Building from your everyday Python would let
PyInstaller bundle anything that pandas/scipy *optionally* import (such as
PyTorch), making the app hundreds of MB larger for no benefit.

<arch> is that of the Python running this script: x64, or arm64 for a native
Windows-on-ARM build (made by .github/workflows/build.yml on GitHub's ARM
runners). x64 builds also run on ARM through Windows' built-in emulation.
The installer needs Inno Setup 6 (winget install JRSoftware.InnoSetup).
"""

import argparse
import glob
import os
import platform
import shutil
import subprocess
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

import config  # noqa: E402

ARCH = "arm64" if platform.machine().upper() in ("ARM64", "AARCH64") else "x64"
TEMP = tempfile.gettempdir()
VENV = os.path.join(TEMP, f"{config.APP_NAME}-build-venv")
# PyInstaller writes paths unescaped into its generated .spec file, so a quote
# in the project path (as in "Parkinson's Mouse") breaks it: build from a copy.
STAGE = os.path.join(TEMP, f"{config.APP_NAME}-build")
DIST = os.path.join(HERE, "dist")


def venv_python():
    py = os.path.join(VENV, "Scripts", "python.exe")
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
    shutil.rmtree(STAGE, ignore_errors=True)
    os.makedirs(STAGE)
    for src in glob.glob(os.path.join(HERE, "*.py")) + [os.path.join(HERE, "installer.iss")]:
        shutil.copy2(src, STAGE)
    ico = os.path.join(STAGE, "motorsense.ico")
    subprocess.run([py, "-c", f"from icon import write_ico; write_ico(r'{ico}')"], cwd=STAGE, check=True)
    return ico


def pyinstaller(py, ico, onefile):
    mode = "onefile" if onefile else "onedir"
    subprocess.run([
        py, "-m", "PyInstaller", os.path.join(STAGE, "app.py"),
        "--name", config.APP_NAME,
        f"--{mode}",
        "--windowed",                 # no console window
        "--icon", ico,
        "--noconfirm",
        "--log-level", "WARN",
        "--distpath", os.path.join(STAGE, f"dist-{mode}"),
        "--workpath", os.path.join(STAGE, f"work-{mode}"),
        "--specpath", os.path.join(STAGE, f"spec-{mode}"),
        "--paths", STAGE,
        "--hidden-import", "pystray._win32",
        "--hidden-import", "PIL._tkinter_finder",
        "--collect-submodules", "winrt",      # Windows notifications (notifier.py), imported lazily
    ], cwd=STAGE, check=True)
    return os.path.join(STAGE, f"dist-{mode}", config.APP_NAME + (".exe" if onefile else ""))


def build_installer(onedir, ico):
    iscc = find_iscc()
    if not iscc:
        print("Inno Setup not found: skipping the installer (winget install JRSoftware.InnoSetup).")
        return None
    out = os.path.join(STAGE, "installer")
    subprocess.run([iscc, "/Q", f"/DAppVersion={config.APP_VERSION}", f"/DArch={ARCH}", f"/DSrcDir={onedir}",
                    f"/DOutDir={out}", f"/DIconFile={ico}", os.path.join(STAGE, "installer.iss")], check=True)
    name = f"{config.APP_NAME}-Setup-{config.APP_VERSION}-{ARCH}.exe"
    shutil.copy2(os.path.join(out, name), os.path.join(DIST, name))
    return os.path.join(DIST, name)


def selftest(exe):
    result = subprocess.run([exe, "--selftest"], timeout=300)
    return result.returncode == 0


def test_installer(setup):
    """Silently install to a temp folder, self-test the installed app, uninstall."""
    target = os.path.join(TEMP, f"{config.APP_NAME}-install-test")
    shutil.rmtree(target, ignore_errors=True)
    subprocess.run([setup, "/VERYSILENT", "/SUPPRESSMSGBOXES", "/NORESTART", "/TASKS=", "/NOSTARTUP=1", f"/DIR={target}"],
                   check=True, timeout=300)
    try:
        ok = selftest(os.path.join(target, f"{config.APP_NAME}.exe"))
    finally:
        uninstaller = os.path.join(target, "unins000.exe")
        if os.path.exists(uninstaller):
            subprocess.run([uninstaller, "/VERYSILENT", "/SUPPRESSMSGBOXES", "/NORESTART"], timeout=300)
    return ok


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--test", action="store_true", help="self-test the portable exe and the installed app")
    parser.add_argument("--no-portable", action="store_true", help="only build the installer")
    args = parser.parse_args()

    py = venv_python()
    ico = stage_sources(py)
    os.makedirs(DIST, exist_ok=True)

    setup = build_installer(pyinstaller(py, ico, onefile=False), ico)
    portable = None
    if not args.no_portable:
        portable = os.path.join(DIST, f"{config.APP_NAME}-portable-{ARCH}.exe")
        shutil.copy2(pyinstaller(py, ico, onefile=True), portable)

    print(f"\nBuilt for {platform.machine()}:")
    for path in (setup, portable):
        if path:
            print(f"  {path} ({os.path.getsize(path) / 1e6:.0f} MB)")

    if args.test:
        ok = True
        if setup:
            passed = test_installer(setup)
            print("Installer: install + self-test + uninstall", "passed" if passed else "FAILED")
            ok &= passed
        if portable:
            passed = selftest(portable)
            print("Portable exe self-test", "passed" if passed else "FAILED")
            ok &= passed
        sys.exit(0 if ok else 1)


if __name__ == "__main__":
    main()

import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import config  # noqa: E402


@pytest.fixture
def registry(monkeypatch):
    """A fake Run key, so the tests never touch the real registry."""
    state = {"value": None}
    monkeypatch.setattr(config, "FROZEN", True)
    monkeypatch.setattr(config, "startup_command", lambda: '"C:\\new\\MotorSense.exe"')
    monkeypatch.setattr(config, "_registered_command", lambda: state["value"])
    monkeypatch.setattr(config, "set_startup",
                        lambda on: state.update(value=config.startup_command() if on else None))
    monkeypatch.setattr(config, "save_settings", lambda s: None)
    return state


def test_new_install_starts_with_windows_without_asking(registry):
    s = dict(config.DEFAULT_SETTINGS)
    assert config.sync_startup(s) is True
    assert registry["value"] and s["start_with_windows"] is True
    assert config.sync_startup(s) is False                  # already right: nothing to do


def test_someone_who_said_no_in_an_older_version_stays_off(registry):
    s = dict(config.DEFAULT_SETTINGS, first_run_done=True)  # answered No: no Run entry
    config.sync_startup(s)
    assert registry["value"] is None and s["start_with_windows"] is False


def test_turning_it_off_in_settings_is_respected_on_every_launch(registry):
    registry["value"] = '"C:\\new\\MotorSense.exe"'         # e.g. an installer re-added it
    s = dict(config.DEFAULT_SETTINGS, first_run_done=True, start_with_windows=False)
    assert config.sync_startup(s) is True and registry["value"] is None


def test_moved_exe_is_repointed(registry):
    registry["value"] = '"C:\\old\\MotorSense.exe"'
    s = dict(config.DEFAULT_SETTINGS, first_run_done=True, start_with_windows=True)
    config.sync_startup(s)
    assert registry["value"] == '"C:\\new\\MotorSense.exe"'


def test_running_from_source_never_registers(registry, monkeypatch):
    monkeypatch.setattr(config, "FROZEN", False)
    s = dict(config.DEFAULT_SETTINGS)
    assert config.sync_startup(s) is False and registry["value"] is None


@pytest.mark.parametrize("mac", [True, False])
def test_mac_and_linux_autostart_files_round_trip(tmp_path, monkeypatch, mac):
    import system
    monkeypatch.setattr(system, "IS_MAC", mac)
    monkeypatch.setattr(system, "autostart_path", lambda: str(tmp_path / "entry"))
    argv = ["/Applications/Motor Sense.app/Contents/MacOS/MotorSense", "--flag=a&b"]
    assert system.autostart_command() is None
    system.set_autostart(argv)
    assert system.autostart_command() == argv
    system.set_autostart(None)
    assert system.autostart_command() is None


def test_database_key_falls_back_to_an_owner_only_file_without_a_keychain(tmp_path, monkeypatch):
    import db
    monkeypatch.setattr(db.sys, "platform", "linux")
    monkeypatch.setitem(sys.modules, "keyring", None)                  # "import keyring" fails
    path = str(tmp_path / "x.db")
    key = db.get_key(path)
    assert open(db.key_path(path), "rb").read().startswith(b"file:")
    assert db.get_key(path, create=False) == key

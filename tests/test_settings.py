"""settings.json: the file of before is read, and saving where it cannot be saved."""

from __future__ import annotations

import errno
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from tavletta import settings as config
from tavletta.backends import get_backend
from tavletta.settings import Settings


@pytest.fixture
def folder(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "CONFIG_DIR", tmp_path / "config")
    monkeypatch.setattr(config, "SETTINGS_FILE", tmp_path / "config" / "settings.json")
    monkeypatch.setattr(Settings, "_unsaved", False)
    return tmp_path / "config"


def test_the_file_is_where_it_was():
    code = "from tavletta import settings; print(settings.SETTINGS_FILE, settings.TEMPLATE_DIR)"
    env = {**os.environ, "XDG_CONFIG_HOME": "/xdg/config", "XDG_DATA_HOME": "/xdg/data"}
    run = subprocess.run(
        [sys.executable, "-c", code], env=env, capture_output=True, text=True, check=True
    )
    assert run.stdout.split() == [
        "/xdg/config/tavletta/settings.json",
        "/xdg/data/tavletta/templates",
    ]


def test_a_file_of_before_loads_and_is_saved_the_same(folder):
    data = {
        "units": "inch",
        "snap": False,
        "grid_mm": 2.5,
        "trusted_data": [["/labels/box.tavletta", "/labels/box.csv"]],
        "printers": {"vc500w": {"host": "VC-500W6382.local", "safe_mm": 1.5, "cut": "half"}},
    }
    folder.mkdir()
    file = folder / "settings.json"
    file.write_text(json.dumps(data, indent=1))
    before = file.read_text()
    settings = Settings.load()
    assert (settings.units, settings.snap, settings.grid_mm) == ("inch", False, 2.5)
    assert settings.trusts_data(Path("/labels/box.tavletta"), Path("/labels/box.csv"))
    printer = settings.printer(get_backend("vc500w"))
    assert (printer.host, printer.safe_mm, printer.cut(None)) == ("VC-500W6382.local", 1.5, "half")
    settings.save()
    assert file.read_text() == before


def test_settings_go_on_in_memory_and_it_is_told_once(folder, caplog):
    folder.write_text("a file where the folder should be")
    settings = Settings()
    settings.set_units("inch")
    settings.set_snap(False)
    assert settings.units == "inch" and not settings.snap
    assert caplog.text.count("cannot save the settings") == 1
    folder.unlink()  # saved again, and told again when it fails the next time
    settings.set_grid_mm(2)
    assert json.loads((folder / "settings.json").read_text())["units"] == "inch"
    assert not Settings._unsaved


def test_a_full_disk_keeps_the_file_saved_before(folder, monkeypatch, caplog):
    settings = Settings()
    settings.set_units("mm")

    def full(tmp, target):
        raise OSError(errno.ENOSPC, "No space left on device")

    monkeypatch.setattr(os, "replace", full)
    settings.set_units("inch")
    assert settings.units == "inch" and "No space left" in caplog.text
    assert json.loads((folder / "settings.json").read_text())["units"] == "mm"
    assert [p.name for p in folder.iterdir()] == ["settings.json"]  # no half file left


def test_two_programs_saving_at_once_do_not_take_each_others_file(folder, monkeypatch, caplog):
    """The window and the command line: the second saves while the first is
    about to put its file in place."""
    first, second = Settings({"units": "mm"}), Settings({"units": "inch"})
    replace = os.replace

    def meanwhile(tmp, target):
        monkeypatch.setattr(os, "replace", replace)
        second.save()
        replace(tmp, target)

    monkeypatch.setattr(os, "replace", meanwhile)
    monkeypatch.setattr(Path, "replace", lambda self, target: os.replace(self, target))
    first.save()
    assert not caplog.text and Settings.load().units == "mm"
    assert os.listdir(folder) == ["settings.json"]
    assert (folder / "settings.json").stat().st_mode & 0o777 == 0o600

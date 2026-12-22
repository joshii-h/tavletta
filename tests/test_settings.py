"""Saving settings.json where it cannot be saved."""

from __future__ import annotations

import errno
import json
from pathlib import Path

import pytest

from tavletta.ui import settings as config
from tavletta.ui.settings import Settings


@pytest.fixture
def folder(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "CONFIG_DIR", tmp_path / "config")
    monkeypatch.setattr(config, "SETTINGS_FILE", tmp_path / "config" / "settings.json")
    monkeypatch.setattr(Settings, "_unsaved", False)
    return tmp_path / "config"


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

    def full(self, target):
        raise OSError(errno.ENOSPC, "No space left on device")

    monkeypatch.setattr(Path, "replace", full)
    settings.set_units("inch")
    assert settings.units == "inch" and "No space left" in caplog.text
    assert json.loads((folder / "settings.json").read_text())["units"] == "mm"
    assert [p.name for p in folder.iterdir()] == ["settings.json"]  # no half file left

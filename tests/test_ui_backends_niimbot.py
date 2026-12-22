"""The GTK window in the test process: the window with a NIIMBOT: density and label type.

Real widgets, faked printer and dialogs (conftest.gui_env); config, settings
and templates live in tmp_path.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from gui import (
    combo_items,
    gtk_available,
    one,
    printed,
    pump,
    render_now,
)

pytestmark = pytest.mark.gui
if not gtk_available():
    pytest.skip("no display for GTK", allow_module_level=True)

gi = pytest.importorskip("gi")
gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw  # noqa: E402

from tavletta.backends.base import (  # noqa: E402
    PrinterInfo,
    Progress,
)
from tavletta.ui import texts  # noqa: E402
from tavletta.ui.settings import Settings  # noqa: E402
from tavletta.units import MILLIMETRES  # noqa: E402

# --- NIIMBOT: density and label type per job ---------------------------------------------


@pytest.fixture
def niimbot_env(gui_env, monkeypatch):
    """The NIIMBOT backend with faked query/print; a D110 on USB serial."""
    from tavletta.backends import get_backend

    backend = get_backend("niimbot")
    env = SimpleNamespace(info=PrinterInfo("D110", None, None, None, "IDLE"), prints=[])

    def print_label(image, host, options, progress=None):
        env.prints.append((image, host, options))
        progress(Progress(1, options.copies))

    monkeypatch.setattr(backend, "query", lambda host: env.info)
    monkeypatch.setattr(backend, "print_label", print_label)
    monkeypatch.setattr(backend, "discover", lambda timeout=3.0: [])
    monkeypatch.setattr(backend, "configured_host", lambda: "/dev/ttyACM0")
    return env


@pytest.fixture
def niimbot_window(make_window, niimbot_env):
    win = make_window()
    win.set_backend("niimbot")
    assert pump(lambda: win.printer.info is niimbot_env.info)
    render_now(win)
    return win


def test_niimbot_density_and_label_type_are_printer_settings(niimbot_window, niimbot_env):
    """The connected model's label types and density range, as printer
    settings in the printer group (the mechanism of every backend); another
    model brings other rows; the job carries what was chosen."""
    win = niimbot_window
    assert win.printer.row.get_title() == "NIIMBOT D110"
    sensor = one(win.sidebar, Adw.ComboRow, title="Label sensor")
    assert combo_items(sensor) == ["Gap between labels", "Transparent labels"]
    density = one(win.sidebar, Adw.ComboRow, title="Print density")
    assert combo_items(density) == ["Default", "1", "2", "3"]  # the model's default
    sensor.set_selected(1)
    density.set_selected(3)
    saved = Settings.load().data["printers"]["niimbot"]
    assert (saved["density"], saved["media"]) == (3, "transparent")
    win.print_flow.on_print()
    box = win.last_dialog.get_extra_child()
    assert box.get_row_at_index(0).get_title() == "Copies"
    assert box.get_row_at_index(1) is None  # nothing of the printer's own here
    win.last_dialog.emit("response", "print")
    assert printed(win)
    options = niimbot_env.prints[0][2]
    assert options.settings == {"media": "transparent", "density": 3}
    niimbot_env.info = PrinterInfo("B1", None, None, None, "IDLE")
    win.printer.found(niimbot_env.info)  # another model: its rows
    sensor = one(win.sidebar, Adw.ComboRow, title="Label sensor")
    assert combo_items(sensor) == ["Gap between labels", "Black mark", "Transparent labels"]
    assert combo_items(one(win.sidebar, Adw.ComboRow, title="Print density"))[-1] == "5"


def test_niimbot_settings_of_an_earlier_version_are_migrated(make_window, niimbot_env):
    Settings({"printers": {"niimbot": {"density": 0, "media": "black_mark"}}}).save()
    win = make_window()
    win.set_backend("niimbot")
    assert win.printer_settings.get("media") == "mark"
    assert win.printer_settings.get("density") is None


def test_serial_port_and_battery_texts():
    text = texts.code_text("serial_permission", MILLIMETRES)
    assert "“dialout”" in text and "usermod -aG dialout" in text and "“uucp”" in text
    assert texts.code_text("battery", MILLIMETRES) == (
        "The printer's battery is low – charge it or connect the power adapter."
    )
    assert texts.choice_name("transparent") == "Transparent labels"
    assert texts.choice_name("transfer") == "Thermal transfer (ribbon)"
    assert texts.choice_name("direct") == "Thermal direct"
    assert texts.setting_title("method") == "Print method"

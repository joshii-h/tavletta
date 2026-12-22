"""The GTK window in the test process: the label's settings in the sidebar: size, length, tape, units.

Real widgets, faked printer and dialogs (conftest.gui_env); config, settings
and templates live in tmp_path.
"""

from __future__ import annotations

import pytest
from gui import (
    find,
    gtk_available,
    one,
    png_file,
    render_now,
)

pytestmark = pytest.mark.gui
if not gtk_available():
    pytest.skip("no display for GTK", allow_module_level=True)

gi = pytest.importorskip("gi")
gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, Gtk  # noqa: E402

from tavletta.model import Label  # noqa: E402
from tavletta.settings import Settings  # noqa: E402
from tavletta.ui import widgets  # noqa: E402
from tavletta.units import INCHES, MILLIMETRES  # noqa: E402


def test_label_settings_widgets(window):
    lab = window.label
    auto = one(window.sidebar, Adw.SwitchRow, title="Automatic length")
    length = one(window.sidebar, Adw.SpinRow, title="Length")
    align = one(window.sidebar, Adw.ComboRow, title="Alignment")
    assert not length.get_sensitive() and not align.get_sensitive()
    auto.set_active(False)
    assert lab.auto_length is False
    assert length.get_sensitive() and align.get_sensitive()
    length.set_value(80)
    assert lab.length_mm == 80
    align.set_selected(2)
    assert lab.align == "end"
    one(window.sidebar, Adw.SpinRow, title="Spacing").set_value(4)
    one(window.sidebar, Adw.SpinRow, title="Edge spacing").set_value(1)
    border = one(window.sidebar, Adw.SpinRow, title="Border")
    border.set_value(0.5)
    one(border, Gtk.ColorDialogButton).set_rgba(widgets.hex_to_rgba("#ff0000"))
    bg = one(window.sidebar, Adw.ActionRow, title="Background colour")
    one(bg, Gtk.ColorDialogButton).set_rgba(widgets.hex_to_rgba("#ffff00"))
    window.label_group.tape_row.set_selected(0)
    assert (lab.margin_mm, lab.edge_mm, lab.border_mm) == (4, 1, 0.5)
    assert (lab.border_color, lab.background, lab.tape_mm) == ("#ff0000", "#ffff00", 9)
    assert window.document.dirty


def test_background_image(window, file_dialog, tmp_path):
    row = one(window.sidebar, Adw.ActionRow, title="Background image")
    assert row.get_subtitle() == "None"
    file_dialog.result = png_file(tmp_path / "bg.png")
    one(row, Gtk.Button, tooltip="Choose image").emit("clicked")
    assert window.label.background_image.name == "bg.png"
    row = one(window.sidebar, Adw.ActionRow, title="Background image")
    assert row.get_subtitle() == "bg.png"
    one(row, Gtk.Button, tooltip="Remove").emit("clicked")
    assert window.label.background_image is None


def test_units_switch(window, gui_env):
    assert window.unit is MILLIMETRES
    assert window.label_group.tape_row.get_model().get_string(0) == "9 mm"
    units = one(window.sidebar, Adw.ComboRow, title="Units")
    assert units.get_model().get_string(0) == "Automatic (Millimetres)"
    units.set_selected(2)
    assert Settings.load().data["units"] == "in"
    assert window.unit is INCHES
    assert window.label_group.tape_row.get_model().get_string(0) == "3/8″"
    assert one(window.sidebar, Adw.SpinRow, title="Length").get_subtitle() == "in"
    render_now(window)
    assert "″" in window.preview.status.get_text()


def test_units_automatic_follows_locale(make_window, gui_env, monkeypatch):
    monkeypatch.setenv("LC_ALL", "en_US.UTF-8")
    win = make_window()
    assert win.unit is INCHES
    units = one(win.sidebar, Adw.ComboRow, title="Units")
    assert units.get_model().get_string(0) == "Automatic (Inches)"


@pytest.mark.parametrize(
    "units, mm, step, value, digits, back",
    [
        ("mm", 25.0, 1, 25.0, 0, 30.0),
        ("mm", 1.5, 0.1, 1.5, 1, 30.0),
        ("in", 25.4, 1, 1.0, 2, 762.0),
        ("in", 1.5, 0.1, 0.06, 2, 762.0),
    ],
)
def test_length_row_converts(make_window, units, mm, step, value, digits, back):
    win = make_window(settings={"units": units})
    got = []
    row = widgets.length_row(win.unit, "Test", mm, 0, 1000, step, got.append, "%(unit)s here")
    assert row.get_value() == pytest.approx(value)
    assert row.get_digits() == digits
    assert row.get_subtitle() == ("%s here" % units)
    assert row.get_adjustment().get_step_increment() == win.unit.step(step)
    row.set_value(30.0)
    assert got == [back]
    row = widgets.length_row(win.unit, "Test", 0, 0, 1.4, 0.1, got.append)
    row.set_value(row.get_adjustment().get_upper())  # 0.06 in are 1.524 mm
    assert got[-1] == 1.4
    assert widgets.length_row(win.unit, "Plain", 1, 0, 2, 1, got.append).get_subtitle() == units


def test_length_row_is_limited_by_the_printer(window):
    length = one(window.sidebar, Adw.SpinRow, title="Length")
    adjustment = length.get_adjustment()
    assert (adjustment.get_lower(), adjustment.get_upper()) == (15, 431)


def test_length_rows_do_not_change_on_focus(window):
    """The spin button rounds to its digits when it loses focus: the value it
    shows must already be rounded, or the label would become "changed"."""
    got = []
    for mm in (15.0, 60.25):
        row = widgets.length_row(window.unit, "Length", mm, 15, 1000, 1, got.append)
        row.update()
        assert row.get_value() == round(mm)
    assert got == []


def test_no_length_rows_for_die_cut_printers(make_window, mono, monkeypatch):
    from dataclasses import replace

    monkeypatch.setattr(mono, "capabilities", replace(mono.capabilities, continuous=False))
    win = make_window()
    assert find(win.sidebar, Adw.SpinRow, title="Length")
    win.set_backend("fake-mono")
    assert not find(win.sidebar, Adw.SpinRow, title="Length")
    assert not find(win.sidebar, Adw.SwitchRow, title="Automatic length")
    assert not find(win.sidebar, Adw.ComboRow, title="Tape width")
    # no sizes of its own: 50 × 25 mm, entered by hand
    size = one(win.sidebar, Adw.ComboRow, title="Label size")
    assert size.get_model().get_n_items() == 1 and win.label.media_size() == (50, 25)


def test_switching_back_restores_the_size(window, die_cut):
    win = window
    win.label.tape_mm, win.label.auto_length, win.label.length_mm = 19, False, 80.0
    win.set_backend("fake-die-cut")
    win.label.set_media_size(76, 51)
    win.set_backend("vc500w")
    assert (win.label.tape_mm, win.label.auto_length, win.label.length_mm) == (19, False, 80.0)
    win.set_backend("fake-die-cut")
    assert win.label.media_size() == (76, 51)
    win.set_label(Label(tape_mm=25), None)  # another label: nothing to restore
    win.set_backend("fake-die-cut")
    assert win.label.media_size() == (50, 25)


def test_too_long_fixed_length_from_a_file_is_clamped_consistently(make_window):
    win = make_window()
    win.set_label(Label(auto_length=False, length_mm=1000), None)
    # the row shows the printer's maximum, and the label really uses it
    assert win.label.length_mm == pytest.approx(431, abs=1)


def test_switching_to_a_page_printer_turns_the_content_across(window, die_cut, page_printer):
    window.set_backend("fake-die-cut")
    window.label.set_orientation("along")  # chosen for the roll: content along the roll
    size = window.label.media_size()
    window.set_backend("fake-pages")
    assert window.label.orientation == "across" and window.label.media_size() == size


def test_page_printers_have_no_roll(window, die_cut, page_printer):
    window.set_backend("fake-pages")
    assert not find(window.sidebar, Adw.SpinRow, title="Gap")
    assert not find(window.sidebar, Adw.ComboRow, title="Content direction")
    width = one(window.sidebar, Adw.SpinRow, title="Width")
    assert width.get_subtitle() == "mm"  # not "across the roll"
    assert width.get_adjustment().get_upper() == 330  # A3+
    margin = one(window.sidebar, Adw.SpinRow, title="Safety margin")
    assert margin.get_adjustment().get_upper() == 10  # office printers leave 4 to 5 mm
    window.set_backend("fake-die-cut")
    assert one(window.sidebar, Adw.SpinRow, title="Gap")

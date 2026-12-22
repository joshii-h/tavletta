"""The GTK window in the test process: the window with a cab printer: die-cut labels and the loaded roll.

Real widgets, faked printer and dialogs (conftest.gui_env); config, settings
and templates live in tmp_path.
"""

from __future__ import annotations

import copy
from dataclasses import replace
from types import SimpleNamespace

import pytest
from gui import (
    combo_items,
    combo_selected,
    find,
    gtk_available,
    one,
    plain,
    printed,
    pump,
    render_now,
    respond,
    toast_titles,
    use_loaded,
)

pytestmark = pytest.mark.gui
if not gtk_available():
    pytest.skip("no display for GTK", allow_module_level=True)

gi = pytest.importorskip("gi")
gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw  # noqa: E402

from tavletta.backends.base import (  # noqa: E402
    FoundPrinter,
    PrinterInfo,
    PrinterTimeout,
    Progress,
    RibbonInDirectMode,
    RibbonOut,
)
from tavletta.model import Label  # noqa: E402
from tavletta.render import mm_to_px  # noqa: E402
from tavletta.settings import Settings  # noqa: E402

# --- cab: die-cut labels ---------------------------------------------------------------------


@pytest.fixture
def cab_env(gui_env, monkeypatch):
    """The cab backend with faked query/print/discover; a 50 × 25 mm roll with
    3 mm gaps (a label every 28 mm) in the printer."""
    from tavletta.backends import get_backend

    backend = get_backend("cab")
    env = SimpleNamespace(
        backend=backend,
        info=PrinterInfo(
            "EOS2/300", None, None, None, "IDLE", firmware="5.47.7 Jan 22, 2026", pitch_mm=28.0
        ),
        error=None,
        queries=[],
        prints=[],
    )

    def query(host):
        env.queries.append(host)
        if env.error:
            raise env.error
        return env.info

    def print_label(image, host, options, progress=None):
        env.prints.append((image, host, options))
        progress(Progress(1, options.copies))

    monkeypatch.setattr(backend, "query", query)
    monkeypatch.setattr(backend, "print_label", print_label)
    monkeypatch.setattr(
        backend,
        "discover",
        lambda timeout=3.0: [
            FoundPrinter("cab EOS2/300 (aa:bb:cc)", "cab-eos2.local", "192.0.2.21")
        ],
    )
    return env


@pytest.fixture
def cab_window(make_window, cab_env):
    win = make_window()
    model = one(win.sidebar, Adw.ComboRow, title="Printer model")
    model.set_selected(combo_items(model).index("cab EOS2, EOS5, SQUIX 4, MACH 4S"))
    assert pump(lambda: win.printer.info is cab_env.info)
    render_now(win)
    return win


def answers(win, env, **changed) -> None:
    """The printer reports something else, and the window knows it."""
    env.info = win.printer.info = replace(env.info, **changed)


def test_the_print_checks_codes_at_the_resolution_this_printer_reported(
    cab_window, cab_env, monkeypatch
):
    """The code check of the print dialog renders for the printer at its
    address (a /200 reported 8 dots per mm), not for the default."""
    win = cab_window
    monkeypatch.setattr(cab_env.backend, "reported", {win.printer.host: 8.0})
    checked = []
    real = win.renderer.render_for
    monkeypatch.setattr(
        win.renderer, "render_for", lambda options: checked.append(options) or real(options)
    )
    win.print_flow.on_print()
    respond(win.last_dialog, "print")
    assert printed(win)
    (options,) = checked
    assert options.host == win.printer.host
    assert cab_env.backend.raster(25, options).dpi == pytest.approx(8.0 * 25.4)


def test_cab_printer(cab_window, cab_env):
    win = cab_window
    assert win.label.printer == "cab" and win.document.dirty
    assert win.label.media_size() == (50, 25)
    assert win.label.orientation == "across" and not win.label.auto_length
    assert Settings.load().data["printers"]["cab"]["host"] == "cab-eos2.local"
    assert win.printer.row.get_title() == "cab EOS2/300"
    assert win.printer.row.get_subtitle() == "Ready · a label every 28.0 mm"
    size = one(win.sidebar, Adw.ComboRow, title="Label size")
    assert combo_items(size) == [
        "50 × 25 mm",
        "38 × 25 mm",
        "57 × 32 mm",
        "76 × 51 mm",
        "100 × 50 mm",
        "100 × 100 mm",
        "100 × 150 mm",
        "Custom size",
    ]
    assert combo_selected(size) == "50 × 25 mm"
    for title in ("Tape width", "Automatic length"):
        assert not find(win.sidebar, Adw.ComboRow, title=title)
        assert not find(win.sidebar, Adw.SwitchRow, title=title)
    assert one(win.sidebar, Adw.SpinRow, title="Width").get_adjustment().get_upper() == 105.6
    assert win.preview.status.get_text().startswith("50 × 25 mm")
    # the preview is the label as read: 50 mm wide, 25 mm high
    assert win.renderer.rendered.image.size == (mm_to_px(50, 305), mm_to_px(25, 305))


def test_cab_label_sizes(cab_window):
    win = cab_window
    size = one(win.sidebar, Adw.ComboRow, title="Label size")
    width = one(win.sidebar, Adw.SpinRow, title="Width")
    height = one(win.sidebar, Adw.SpinRow, title="Height")
    size.set_selected(4)
    assert win.label.media_size() == (100, 50)
    assert (width.get_value(), height.get_value()) == (100, 50)
    height.set_value(40)
    assert win.label.media_size() == (100, 40) and combo_selected(size) == "Custom size"
    height.set_value(50)
    assert combo_selected(size) == "100 × 50 mm"  # a known size again
    size.set_selected(7)  # "Custom size" alone changes nothing
    assert win.label.media_size() == (100, 50)
    one(win.sidebar, Adw.SpinRow, title="Gap").set_value(2)
    assert win.label.gap_mm == 2 and win.label.pitch_mm() == 52


def test_cab_sizes_in_inches(cab_window):
    win = cab_window
    win.set_units("in")
    size = one(win.sidebar, Adw.ComboRow, title="Label size")
    assert combo_items(size)[0] == "1.97 × 0.98″"
    one(win.sidebar, Adw.ComboRow, title="Label size").set_selected(4)
    assert win.label.media_size() == (100, 50)  # not rounded through the inch rows


def test_cab_orientation(cab_window):
    win = cab_window
    direction = one(win.sidebar, Adw.ComboRow, title="Content direction")
    assert combo_items(direction) == ["Across the roll", "Along the roll"]
    direction.set_selected(1)
    assert win.label.orientation == "along" and win.label.media_size() == (50, 25)
    render_now(win)
    # read along the roll: the preview is 25 mm long and 50 mm high
    assert win.renderer.rendered.image.size == (mm_to_px(25, 305), mm_to_px(50, 305))
    assert win.preview.status.get_text().startswith("50 × 25 mm")


def test_cab_print(cab_window, cab_env):
    win = cab_window
    win.print_flow.on_print()
    dialog = win.last_dialog
    assert dialog.get_heading() == "Print label" and dialog.get_body() == "50 × 25 mm"
    box = dialog.get_extra_child()
    assert box.get_row_at_index(0).get_title() == "Copies"
    assert box.get_row_at_index(1) is None  # no cutter, one mode
    dialog.emit("response", "print")
    assert printed(win)
    image, host, options = cab_env.prints[0]
    assert host == "cab-eos2.local" and options.gap_mm == 3
    assert image.size == (600, 300)  # printer orientation, 12 dots per mm
    assert toast_titles(win)[-1] == "Printed"


@pytest.mark.parametrize("answer, prints", [("cancel", False), ("print", True)])
def test_cab_different_labels_loaded(cab_window, cab_env, answer, prints):
    win = cab_window
    answers(win, cab_env, pitch_mm=20.0)
    win.print_flow.on_print()
    dialog = win.get_visible_dialog()
    assert dialog.get_heading() == "Different labels loaded"
    body = dialog.get_body()
    assert "50 × 25 mm" in body and "3.0 mm" in body and "28.0 mm" in body and "20.0 mm" in body
    respond(dialog, answer)
    following = win.get_visible_dialog()
    assert (following is not None and following.get_heading() == "Print label") == prints


def test_the_print_width_set_is_only_shown(cab_window, cab_env):
    """A print width set on the printer (ZPL ^PW, which each job sets too)
    is a setting, not the loaded labels: shown in the details, no warning."""
    win = cab_window
    answers(win, cab_env, width_mm=75.0)
    details = [(title, plain(value)) for title, value in win.printer.details()]
    assert ("Print width set on the printer", "75.0 mm") in details
    win.print_flow.on_print()
    assert win.get_visible_dialog().get_heading() == "Print label"


def test_an_old_label_distance_suggests_calibrating(cab_window, cab_env, monkeypatch):
    """A printer that reports the distance it measured last, maybe on an
    earlier roll (ZPL): the warning suggests calibrating it too."""
    win = cab_window
    monkeypatch.setattr(type(win.backend), "pitch_may_be_old", True)
    answers(win, cab_env, pitch_mm=20.0)
    win.print_flow.on_print()
    dialog = win.get_visible_dialog()
    assert dialog.get_heading() == "Different labels loaded"
    assert dialog.get_body().endswith(
        "Check the label size and the gap, or calibrate the printer."
    )


def test_cab_use_loaded_labels_by_the_distance(cab_window, cab_env):
    """A printer that measures only the distance: the height along the
    feed made to fit it, the gap kept, one step of undo; nothing printed,
    the label shown in the preview with a toast that undoes it."""
    win = cab_window
    before = copy.deepcopy(win.label)
    answers(win, cab_env, pitch_mm=20.0)
    win.print_flow.on_print()
    dialog = win.get_visible_dialog()
    assert [dialog.get_response_label(r) for r in ("cancel", "print", "adapt")] == [
        "Cancel",
        "Print anyway",
        "Use loaded labels",
    ]
    assert dialog.get_response_appearance("adapt") == Adw.ResponseAppearance.SUGGESTED
    assert dialog.get_response_appearance("print") == Adw.ResponseAppearance.DESTRUCTIVE
    assert dialog.get_close_response() == "cancel"
    assert dialog.get_default_response() == "adapt"
    respond(dialog, "adapt")
    assert win.get_visible_dialog() is None
    assert win.label.media_size() == (50, 17) and win.label.gap_mm == 3.0
    assert win.label.pitch_mm() == 20.0
    assert one(win.sidebar, Adw.SpinRow, title="Height").get_value() == 17
    assert win.document.dirty and win.renderer.current
    pump()
    assert cab_env.prints == [] and not win.print_flow.busy
    toast = win.toast_log[-1]
    assert toast.get_title() == "Label adapted to the loaded labels"
    assert toast.get_button_label() == "Undo"
    toast.emit("button-clicked")  # one step back: the label as it was
    assert win.label == before
    assert one(win.sidebar, Adw.SpinRow, title="Height").get_value() == 25
    win.redo()
    assert win.label.media_size() == (50, 17)
    win.print_flow.on_print()  # the loaded labels now: no warning
    assert win.get_visible_dialog().get_heading() == "Print label"


def test_the_undo_toast_of_the_loaded_labels_goes_with_another_change(cab_window, cab_env):
    win = cab_window
    answers(win, cab_env, pitch_mm=20.0)
    use_loaded(win)
    toast = win.toast_log[-1]
    dismissed = []
    toast.dismiss = lambda: dismissed.append(True)  # the test's toasts are in no overlay
    win.document.change(gap_mm=2.0)  # the toast's undo would take back this change
    win.document.change(gap_mm=2.5)
    assert dismissed == [True]  # once


def test_use_loaded_labels_warns_of_elements_outside(cab_window, cab_env):
    """Free layout: an element beyond the smaller label is named in the toast."""
    from tavletta.model import ShapeElement

    win = cab_window
    win.label.layout = "free"
    win.label.elements = [
        ShapeElement(shape="rectangle", fill="solid", x_mm=5, y_mm=18, width_mm=10, height_mm=5)
    ]
    win.rebuild_sidebar()
    win.document.changed()
    render_now(win)
    assert not any(w.key == "outside_label" for w in win.renderer.rendered.warnings)
    answers(win, cab_env, pitch_mm=20.0)
    use_loaded(win)
    assert win.label.media_size() == (50, 17)
    assert toast_titles(win)[-1] == (
        "Label adapted to the loaded labels. Some elements reach beyond its edge."
    )
    assert cab_env.prints == []


def test_use_loaded_labels_not_offered_where_they_make_no_label(cab_window, cab_env):
    """A distance shorter than the gap and the smallest label: neither the
    height nor the gap would make a label, only printing anyway is offered."""
    win = cab_window
    answers(win, cab_env, pitch_mm=6.0)
    win.print_flow.on_print()
    dialog = win.get_visible_dialog()
    assert dialog.get_heading() == "Different labels loaded"
    assert dialog.has_response("print") and not dialog.has_response("adapt")
    respond(dialog, "cancel")
    assert win.label.media_size() == (50, 25)


def test_cab_close_enough_pitch_prints_directly(cab_window, cab_env):
    answers(cab_window, cab_env, pitch_mm=28.8)  # the sensor measures in whole mm
    cab_window.print_flow.on_print()
    assert cab_window.get_visible_dialog().get_heading() == "Print label"


def test_cab_too_wide(cab_window):
    win = cab_window
    win.label.set_media_size(120, 25)
    render_now(win)
    assert "Too wide for this printer: at most 105.6 mm" in win.preview.status.get_text()


def test_cab_printer_states(make_window, cab_env):
    from tavletta.backends.base import HeadOpen

    win = make_window()
    win.set_backend("cab")
    cab_env.info = replace(cab_env.info, error="out_of_labels", state="ERROR")
    win.printer.refresh()
    assert pump(lambda: win.printer.info is cab_env.info)
    assert win.printer.row.get_title() == "Printer needs attention"
    assert win.printer.row.get_subtitle().startswith("The printer is out of labels")
    answers(win, cab_env, error="", state="BUSY")
    win.printer.update_row()
    assert win.printer.row.get_subtitle() == "Printing"
    answers(win, cab_env, state="IDLE", pitch_mm=None)
    win.printer.update_row()
    assert win.printer.row.get_subtitle() == "Ready"
    cab_env.error = HeadOpen("ESC s YD000000N")
    win.printer.refresh()
    assert pump(lambda: win.printer.row.get_title() == "Printer needs attention")
    assert win.printer.row.get_subtitle() == "The print head is open. Close it and try again."
    cab_env.error = PrinterTimeout("timed out")
    win.printer.refresh()
    assert pump(lambda: win.printer.row.get_title() == "Printer not reachable")


def test_cab_details_and_report(cab_window, cab_env):
    win = cab_window
    details = dict(win.printer.details())
    assert details["Model"] == "cab EOS2/300"
    assert details["Label distance"] == "28.0 mm"
    assert "Cassette" not in details and "Remaining tape" not in details
    assert (
        win.printer.description()
        == "cab EOS2/300, label every 28 mm, IDLE, firmware 5.47.7 Jan 22, 2026"
    )
    answers(win, cab_env, pitch_mm=None)
    assert "label every ? mm" in win.printer.description()


def test_cab_print_method(cab_window, cab_env):
    """Thermal transfer or direct per printer, kept in settings.json and
    sent with the print; the printer's own setting in the details."""
    win = cab_window
    method = one(win.sidebar, Adw.ComboRow, title="Print method")
    assert combo_items(method) == [
        "As set on the printer",
        "Thermal transfer (ribbon)",
        "Thermal direct",
    ]
    assert combo_selected(method) == "As set on the printer"
    method.set_selected(1)
    assert Settings.load().data["printers"]["cab"]["method"] == "transfer"
    win.print_flow.on_print()
    win.last_dialog.emit("response", "print")
    assert printed(win)
    assert cab_env.prints[0][2].settings == {"method": "transfer"}
    upside_down = one(win.sidebar, Adw.SwitchRow, title="Print upside down")
    assert not upside_down.get_active()
    assert "Print method set on the printer" not in dict(win.printer.details())
    answers(win, cab_env, print_method="direct")
    assert dict(win.printer.details())["Print method set on the printer"] == "Thermal direct"


@pytest.mark.parametrize(
    "error, start, hint",
    [
        (
            RibbonOut("ESC s YF000001N: out of ribbon"),
            "The printer finds no ribbon.",
            "“Thermal direct” under “Print method”",
        ),
        (
            RibbonInDirectMode("ESC s YR000001N: ribbon detected in thermal direct mode"),
            "A ribbon is loaded, but the printer prints without it",
            "“Thermal transfer (ribbon)” under “Print method”",
        ),
    ],
)
def test_cab_ribbon_errors_name_the_print_method(cab_window, error, start, hint):
    cab_window.print_flow.done(error)
    dialog = cab_window.get_visible_dialog()
    assert dialog.get_heading() == "Printing failed"
    assert dialog.get_body().startswith(start) and hint in dialog.get_body()
    assert dialog.get_extra_child().get_child().get_label() == error.details


def test_cab_back_to_tape_after_a_preset(cab_window):
    win = cab_window
    one(win.sidebar, Adw.ComboRow, title="Label size").set_selected(4)  # 100 × 50 mm
    win.set_backend("vc500w")
    assert win.label.tape_mm == 50 and isinstance(win.label.tape_mm, int)
    assert combo_selected(one(win.sidebar, Adw.ComboRow, title="Tape width")) == "50 mm"


def test_opening_a_label_for_the_other_printer(cab_window, cab_env, gui_env):
    win = cab_window
    gui_env.configured = "VC-500W.local"
    win.set_label(Label(tape_mm=25), None)  # a VC-500W label
    assert win.backend.id == "vc500w"
    assert pump(lambda: win.printer.info is gui_env.query_result)
    assert win.printer.row.get_title() == "Brother VC-500W"
    win.set_label(Label(tape_mm=25), None)  # same printer: no new query
    assert win.printer.info is gui_env.query_result


def test_cab_gap_row_allows_what_files_may_have(cab_window):
    gap = one(cab_window.sidebar, Adw.SpinRow, title="Gap")
    assert gap.get_adjustment().get_upper() == 50


def test_cab_new_label_and_back_to_tape(cab_window):
    win = cab_window
    win.label.set_media_size(100, 150)
    win.document.dirty = False
    win.files.new()
    assert win.label.printer == "cab" and win.label.media_size() == (50, 25)
    win.set_backend("vc500w")
    assert win.label.orientation == "along" and win.label.auto_length
    assert win.label.tape_mm == 25  # the nearest tape to 25 mm (label space)
    assert find(win.sidebar, Adw.ComboRow, title="Tape width")

"""The GTK window in the test process: the window with a Brother QL: continuous rolls and die-cut labels.

Real widgets, faked printer and dialogs (conftest.gui_env); config, settings
and templates live in tmp_path.
"""

from __future__ import annotations

from dataclasses import replace
from types import SimpleNamespace

import pytest
from gui import (
    combo_items,
    gtk_available,
    one,
    plain,
    printed,
    pump,
    render_now,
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
    PrintOptions,
    PrintResult,
    Progress,
)
from tavletta.settings import Settings  # noqa: E402

# --- Brother QL: continuous rolls and die-cut labels ------------------------------------


@pytest.fixture
def ql_env(gui_env, monkeypatch):
    """Both QL backends with faked query/print/discover: a QL-820NWB with the
    red and black 62 mm roll."""
    from tavletta.backends import get_backend
    from tavletta.backends.brother_ql import BLACK, QUALITIES, RED

    env = SimpleNamespace(
        info=PrinterInfo(
            "QL-820NWB", 62, None, None, "IDLE", modes=(BLACK, RED), qualities=QUALITIES
        ),
        queries=[],
        prints=[],
    )
    for backend_id in ("brother_ql", "brother_ql_diecut"):
        backend = get_backend(backend_id)

        def query(host):
            env.queries.append(host)
            return env.info

        def print_label(image, host, options, progress=None):
            env.prints.append((image, host, options))
            progress(Progress(1, options.copies))

        monkeypatch.setattr(backend, "query", query)
        monkeypatch.setattr(backend, "print_label", print_label)
        monkeypatch.setattr(
            backend,
            "discover",
            lambda timeout=3.0: [FoundPrinter("Brother QL-820NWB", "QL820.local", "192.0.2.7")],
        )
    return env


@pytest.fixture
def ql_window(make_window, ql_env):
    win = make_window()
    model = one(win.sidebar, Adw.ComboRow, title="Printer model")
    names = combo_items(model)
    assert "Brother QL, continuous rolls" in names and "Brother QL, die-cut labels" in names
    model.set_selected(names.index("Brother QL, continuous rolls"))
    assert pump(lambda: win.printer.info is ql_env.info)
    tape = win.label_group.tape_row
    tape.set_selected(combo_items(tape).index("62 mm"))  # the loaded roll: no warning
    render_now(win)
    return win


def test_ql_print_dialog_offers_cut_colours_and_quality(ql_window, ql_env):
    win = ql_window
    assert win.label.printer == "brother_ql" and win.label.tape_mm == 62
    assert combo_items(win.label_group.tape_row) == [
        "12 mm",
        "18 mm",
        "29 mm",
        "38 mm",
        "50 mm",
        "54 mm",
        "62 mm",
        "90 mm",
        "102 mm",
        "104 mm",
    ]
    assert win.printer.row.get_title() == "Brother QL-820NWB"
    win.print_flow.on_print()
    box = win.last_dialog.get_extra_child()
    copies, cut, colours, quality = (box.get_row_at_index(i) for i in range(4))
    assert box.get_row_at_index(4) is None  # no colour adjustment
    assert combo_items(cut) == ["Full cut", "Cut after the last label", "No cut"]
    assert colours.get_title() == "Colours" and combo_items(colours) == ["Black", "Red and black"]
    assert quality.get_title() == "Quality"
    assert combo_items(quality) == ["Standard", "High resolution (600 dpi)"]
    cut.set_selected(1)
    colours.set_selected(1)
    quality.set_selected(1)
    win.last_dialog.emit("response", "print")
    assert printed(win)
    options = ql_env.prints[0][2]
    assert (options.cut, options.mode, options.quality) == ("end", "red", "high")
    saved = Settings.load().data["printers"]["brother_ql"]
    assert (saved["cut"], saved["mode"], saved["quality"]) == ("end", "red", "high")
    assert win.print_flow.choices().quality == "high"


def test_ql_without_two_colours_or_high_resolution(ql_window, ql_env):
    from tavletta.backends.brother_ql import BLACK

    win = ql_window
    # what the backend reports for a QL-500 (no 600 dpi)
    ql_env.info = PrinterInfo(
        "QL-500", 62, None, None, "IDLE", modes=(BLACK,), qualities=("standard",)
    )
    win.printer.refresh()
    assert pump(lambda: win.printer.info is ql_env.info)
    win.print_flow.on_print()
    box = win.last_dialog.get_extra_child()
    # no cutter on the QL-500: no cut row
    assert box.get_row_at_index(0).get_title() == "Copies"
    assert box.get_row_at_index(1) is None


def test_ql_that_does_not_report_its_state(ql_window, ql_env):
    win = ql_window
    ql_env.info = PrinterInfo("QL", None, None, None, "UNKNOWN")
    win.printer.refresh()
    assert pump(lambda: win.printer.info is ql_env.info)
    assert win.printer.row.get_title() == "Brother QL"
    assert win.printer.row.get_subtitle() == "Reachable · the printer reports no status"


def test_ql_with_the_wrong_kind_of_roll(ql_window, ql_env):
    win = ql_window
    ql_env.info = PrinterInfo("QL-820NWB", None, None, None, "ERROR", error="wrong_media")
    win.printer.refresh()
    assert pump(lambda: win.printer.info is ql_env.info)
    assert win.printer.row.get_title() == "Printer needs attention"
    assert win.printer.row.get_subtitle().startswith("The loaded roll does not match the label.")


def test_ql_die_cut_labels(ql_window, ql_env):
    win = ql_window
    model = one(win.sidebar, Adw.ComboRow, title="Printer model")
    model.set_selected(combo_items(model).index("Brother QL, die-cut labels"))
    assert win.label.printer == "brother_ql_diecut"
    assert win.label.media_size() == (62, 29)
    size = one(win.sidebar, Adw.ComboRow, title="Label size")
    assert combo_items(size)[:3] == ["62 × 29 mm", "29 × 90 mm", "62 × 100 mm"]
    # one printer, one setup: the host found for continuous rolls is used
    assert win.printer_settings.host == "QL820.local"


def test_ql_roll_texts(ql_window, ql_env):
    win = ql_window
    assert plain(win.printer.row.get_subtitle()) == "62 mm roll"
    assert ("Roll", "62 mm") in [(t, plain(v)) for t, v in win.printer.details()]
    ql_env.info = PrinterInfo("QL-820NWB", None, None, None, "IDLE")
    win.printer.refresh()
    assert pump(lambda: win.printer.info is ql_env.info)
    assert win.printer.row.get_subtitle() == "No roll loaded"
    ql_env.info = PrinterInfo("QL-820NWB", 29, None, None, "IDLE")
    win.printer.refresh()
    assert pump(lambda: win.printer.info is ql_env.info)
    win.print_flow.on_print()
    dialog = win.last_dialog
    assert dialog.get_heading() == "Wrong roll"
    assert plain(dialog.get_body()) == (
        "The label is designed for a 62 mm roll, but a 29 mm roll is loaded. "
        "The label would be scaled to the roll."
    )


def test_ql_die_cut_labels_of_another_size(ql_window, ql_env):
    win = ql_window
    ql_env.info = PrinterInfo(
        "QL-820NWB", None, None, None, "IDLE", label_mm=(29, 90), pitch_mm=93
    )
    win.set_backend("brother_ql_diecut")
    assert pump(lambda: win.printer.info is ql_env.info)
    assert ("Roll", "29 × 90 mm") in [(t, plain(v)) for t, v in win.printer.details()]
    win.print_flow.on_print()
    dialog = win.last_dialog
    assert dialog.get_heading() == "Different labels loaded"
    assert plain(dialog.get_body()) == (
        "The label is 62 × 29 mm, but labels of 29 × 90 mm are loaded. Check the "
        "label size, or load the matching roll."
    )
    win.label.set_media_size(29, 90)  # the same size: no warning
    win.print_flow.on_print()
    assert win.last_dialog.get_heading() == "Print label"


@pytest.mark.parametrize("orientation", ["across", "along"])
def test_ql_use_loaded_labels_of_the_size_reported(ql_window, ql_env, orientation):
    """A printer that reports the size of its labels: the label takes it,
    across the print head and along the feed whichever way the content runs."""
    win = ql_window
    ql_env.info = PrinterInfo(
        "QL-820NWB", None, None, None, "IDLE", label_mm=(29, 90), pitch_mm=93
    )
    win.set_backend("brother_ql_diecut")
    assert pump(lambda: win.printer.info is ql_env.info)
    win.label.set_orientation(orientation)
    win.document.changed()
    assert win.label.media_size() == (62, 29)
    use_loaded(win)
    assert win.label.media_size() == (29, 90) and win.label.orientation == orientation
    assert (win.label.tape_mm, win.label.length_mm) == (
        (90, 29) if orientation == "across" else (29, 90)
    )
    assert ql_env.prints == []
    assert toast_titles(win)[-1] == "Label adapted to the loaded labels"
    win.undo()
    assert win.label.media_size() == (62, 29)


def test_ql_offers_the_kind_of_the_loaded_roll(ql_window, ql_env):
    win = ql_window
    ql_env.info = PrinterInfo(
        "QL-820NWB",
        None,
        None,
        None,
        "ERROR",
        error="wrong_media",
        media_backend="brother_ql_diecut",
    )
    win.toast_log.clear()
    win.printer.refresh()
    assert pump(lambda: win.printer.info is ql_env.info)
    toast = win.toast_log[-1]
    assert toast.get_title() == "The loaded roll is for “Brother QL, die-cut labels”"
    assert toast.get_button_label() == "Switch"
    toast.emit("button-clicked")
    assert win.label.printer == "brother_ql_diecut"
    # an unknown entry or the current one: nothing to offer
    count = len(win.toast_log)
    for media in ("no-such", "brother_ql_diecut"):
        ql_env.info = replace(ql_env.info, media_backend=media)
        win.printer.refresh()
        assert pump(lambda: win.printer.info is ql_env.info)
    assert len(win.toast_log) == count


def test_ql_says_when_the_roll_decided_the_colours(ql_window, ql_env, monkeypatch):
    win = ql_window
    backend = win.backend
    monkeypatch.setattr(
        backend,
        "print_label",
        lambda image, host, options, progress=None: PrintResult(mode="red", reason="roll"),
    )
    win.print_flow.start(PrintOptions(mode="black"))
    assert printed(win)
    assert toast_titles(win)[-1] == "Printed with “Red and black”, as the loaded roll needs it"


def test_the_preview_is_rendered_at_the_quality_last_printed(ql_window, ql_env):
    """A QL printed in high quality last: the preview (and its code
    warnings) at 600 dpi, as the next print."""
    win = ql_window
    assert win.renderer.print_dpi() == 300
    win.printer_settings.update(quality="high")
    render_now(win)
    assert win.renderer.print_dpi() == 600 and win.renderer.rendered_dpi == 600


def test_the_report_names_a_ql_roll_as_a_roll(ql_window, ql_env):
    line = ql_window.printer.description()
    assert "62 mm roll" in line and "cassette" not in line

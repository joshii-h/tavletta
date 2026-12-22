"""The GTK window in the test process: the printer row: search, status, details, units and address.

Real widgets, faked printer and dialogs (conftest.gui_env); config, settings
and templates live in tmp_path.
"""

from __future__ import annotations

import html
from datetime import date

import pytest
from gui import (
    find,
    gtk_available,
    idle_for,
    one,
    pump,
    render_now,
    respond,
    subtitle,
    toast_titles,
    with_cassette,
)

pytestmark = pytest.mark.gui
if not gtk_available():
    pytest.skip("no display for GTK", allow_module_level=True)

gi = pytest.importorskip("gi")
gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, Gtk  # noqa: E402

from tavletta.backends.base import (  # noqa: E402
    FoundPrinter,
    PortClosed,
    PrinterInfo,
    PrinterTimeout,
)
from tavletta.model import Label  # noqa: E402
from tavletta.settings import Settings  # noqa: E402

# --- units and printer settings ------------------------------------------------------


def test_safety_margin_is_not_part_of_the_label(window):
    assert window.printer_settings.safe_mm == 1.5
    one(window.sidebar, Adw.SpinRow, title="Safety margin").set_value(0.04)
    assert window.printer_settings.safe_mm == 0.0
    assert Settings.load().data["printers"]["vc500w"]["safe_mm"] == 0.0
    assert not window.document.dirty
    render_now(window)
    # rendered as for printing (Backend.render_label), with this margin
    options = window.renderer.options()
    backend = window.backend
    zero = backend.render_label(window.label, options, 0.0, bleed=False).image
    assert window.renderer.rendered.image.tobytes() == zero.tobytes()
    default = backend.render_label(window.label, options, bleed=False).image
    assert window.renderer.rendered.image.tobytes() != default.tobytes()


def test_host_entry(window, gui_env):
    entry = one(window.sidebar, Adw.EntryRow, title="Host name or IP address")
    assert entry.get_text() == ""
    entry.set_text("  192.0.2.5 ")
    entry.emit("apply")
    assert Settings.load().data["printers"]["vc500w"]["host"] == "192.0.2.5"
    assert pump(lambda: window.printer.info is not None)
    assert gui_env.queries == ["192.0.2.5"]


def test_host_from_labelprinter_config(make_window, gui_env):
    gui_env.configured = "VC.local"
    win = make_window()
    assert gui_env.queries == ["VC.local"] and gui_env.discovers == 0
    assert one(win.sidebar, Adw.EntryRow, title="Host name or IP address").get_text() == "VC.local"
    Settings({"host": "192.0.2.1"}).save()
    win.settings = Settings.load()
    assert win.printer.host == "192.0.2.1"  # own setting wins


# --- printer status -----------------------------------------------------------------


def test_printer_found_adopts_tape_of_new_label(make_window, gui_env):
    gui_env.configured = "p"
    win = make_window()
    assert win.label.tape_mm == 25
    assert win.label_group.tape_row.get_selected() == 3
    assert not win.document.dirty and subtitle(win) == "Unsaved label"
    assert win.printer.row.get_title() == "Brother VC-500W"
    assert win.printer.row.get_subtitle() == "\u206825 mm\u2069 cassette · 4 m of 5 m left"


def test_the_adopted_tape_is_no_step_of_undo(make_window, gui_env):
    """The label starts with the inserted tape: undo went back to the tape
    before, and after an edit and its undo the label counted as changed."""
    gui_env.configured = "p"
    win = make_window()
    assert win.label.tape_mm == 25
    assert not win.document.history.can_undo and not win.lookup_action("undo").get_enabled()
    win.document.change(margin_mm=1.0)
    win.undo()
    assert win.label.tape_mm == 25 and not win.document.dirty


@pytest.mark.parametrize("state", ["dirty", "path", "template", "undone"])
def test_printer_found_keeps_changed_or_saved_label(window, tmp_path, state):
    if state == "dirty":
        window.document.change(margin_mm=1.0)
    elif state == "path":
        window.document.path = tmp_path / "x.tavletta"
    elif state == "undone":  # what was undone can still be redone
        window.document.change(margin_mm=1.0)
        window.undo()
    else:  # a template is a new label, but its tape was chosen on purpose
        window.set_label(Label(tape_mm=50), None)
    window.printer.found(PrinterInfo("Wedge", 12, None, None, "IDLE"))
    assert window.label.tape_mm == 50
    assert window.printer.row.get_subtitle() == "\u206812 mm\u2069 cassette"
    assert window.document.history.can_redo == (state == "undone")


def test_printer_without_cassette(window):
    window.printer.found(PrinterInfo("Wedge", None, None, None, "IDLE"))
    assert window.label.tape_mm == 50
    assert window.printer.row.get_subtitle() == "No cassette inserted"


def test_printer_status_in_inches(make_window, gui_env):
    gui_env.configured = "p"
    win = make_window(settings={"units": "in"})
    assert win.printer.row.get_subtitle() == "\u20681″\u2069 cassette · 13.1 ft of 16.4 ft left"


def test_printer_failed(make_window, gui_env):
    gui_env.configured = "p"
    gui_env.query_error = PortClosed("Connection to 'p:9100' was refused.\nPossible solutions")
    win = make_window()
    assert win.printer.info is None
    assert win.printer.row.get_title() == "Printer not reachable"
    # what to do, not the host or labelprinter's English text
    # compare plain text: GLib/libadwaita versions escape the apostrophe differently
    assert html.unescape(win.printer.row.get_subtitle()) == (
        "The printer refuses the connection. Switch it off and on again. If its web interface "
        "offers a “Port 9100” option, turn it on."
    )
    assert not win.printer.details_button.get_sensitive()


def test_refresh_button(make_window, gui_env):
    gui_env.configured = "p"
    win = make_window()
    one(win.sidebar, Gtk.Button, tooltip="Refresh").emit("clicked")
    assert win.printer.row.get_title() == "Connecting…"
    assert pump(lambda: len(gui_env.queries) == 2 and win.printer.info is not None)


# --- discovery ---------------------------------------------------------------------


def found(*names):
    return [
        FoundPrinter("Brother VC-500W (%s)" % n, "VC-%s.local" % n, "192.0.2.%d" % i)
        for i, n in enumerate(names, 10)
    ]


def test_discover_none(window, gui_env):
    window.printer.discover()
    assert window.printer.row.get_title() == "Searching for printers…"
    assert pump(lambda: window.printer.row.get_title() == "No printer found")
    assert window.printer.row.get_subtitle().startswith("Make sure the printer is switched on")
    assert window.printer.host is None


def test_discover_one_is_used(window, gui_env):
    gui_env.found = found("A")
    one(window.sidebar, Gtk.Button, tooltip="Search for printers").emit("clicked")
    assert pump(lambda: window.printer.info is not None)
    assert Settings.load().data["printers"]["vc500w"]["host"] == "VC-A.local"
    assert gui_env.queries == ["VC-A.local"]
    assert toast_titles(window) == ["Found Brother VC-500W (A)"]
    entry = one(window.sidebar, Adw.EntryRow, title="Host name or IP address")
    assert entry.get_text() == "VC-A.local"


def test_discover_several_never_guesses(window, gui_env):
    # also the search on its own at the start: in an office, the first one
    # found is not necessarily the right one
    gui_env.found = found("A", "B")
    window.printer.discover()
    assert pump(lambda: window.get_visible_dialog() is not None)
    assert window.printer.host is None


def test_discover_several_lets_the_user_choose(window, gui_env):
    gui_env.found = found("A", "B")
    window.printer.discover()
    assert pump(lambda: window.get_visible_dialog() is not None)
    dialog = window.get_visible_dialog()
    assert dialog.get_heading() == "Choose a printer"
    rows = find(dialog.get_extra_child(), Adw.ActionRow)
    assert [r.get_subtitle() for r in rows] == [
        "\u2068VC-A.local\u2069 · \u2068192.0.2.10\u2069",
        "\u2068VC-B.local\u2069 · \u2068192.0.2.11\u2069",
    ]
    # no second search that would take the first printer behind the dialog
    idle_for(0.2)
    assert window.printer.host is None and gui_env.queries == []
    assert window.printer.row.get_title() == "Choose a printer"
    rows[1].emit("activated")
    assert window.printer.host == "VC-B.local"
    assert pump(lambda: "VC-B.local" in gui_env.queries)
    assert window.get_visible_dialog() is None


def test_discover_outdated_results_are_dropped(window, gui_env):
    window.printer.discover()
    first = window.printer.generation
    window.printer.discover()  # searched again before the answer came
    assert pump(lambda: window.printer.row.get_title() == "No printer found")
    assert window.printer.discovered(found("A", "B"), first) is False
    assert window.get_visible_dialog() is None and window.printer.host is None


def test_searches_of_a_closed_window_are_dropped(make_window, gui_env, monkeypatch):
    """Both answers are on their way when the window closes: nothing is
    chosen, listed, saved or asked for them."""
    win = make_window()
    gui_env.found = found("A")
    gui_env.found_all = [(gui_env.backend, found("B")[0])]
    finds, known = gui_env.finds, list(win.printer.found_all)
    win.printer.discover()
    win.printer.find_all()
    title = win.printer.row.get_title()
    win.document.dirty = False
    assert win.emit("close-request") is False
    idle_for(0.3)
    assert gui_env.finds == finds + 1 and gui_env.discovers  # both searched
    assert win.printer.found_all == known == []
    assert win.printer.row.get_title() == title and win.printer.host is None
    assert gui_env.queries == [] and win.toast_log == []
    assert Settings.load().data.get("printers", {}).get("vc500w", {}).get("host") is None


def test_discover_never_opens_two_choosers(window, gui_env):
    window.printer.discovered(found("A", "B"), window.printer.generation)
    first = window.get_visible_dialog()
    window.printer.discovered(found("A", "B", "C"), window.printer.generation)
    second = window.get_visible_dialog()
    assert second is not first and window.printer.chooser is second
    assert len(find(second.get_extra_child(), Adw.ActionRow)) == 3
    window.printer.chooser_closed(first)  # a late signal of the old one changes nothing
    assert window.printer.chooser is second
    second.force_close()
    assert pump(lambda: window.printer.chooser is None)


def test_discover_several_with_host_refreshes_current(make_window, gui_env):
    gui_env.configured = "VC-A.local"
    win = make_window()
    gui_env.found = found("A", "B")
    win.printer.discover()
    assert pump(lambda: win.get_visible_dialog() is not None and len(gui_env.queries) == 2)
    assert gui_env.queries == ["VC-A.local", "VC-A.local"]
    win.get_visible_dialog().force_close()


I = "⁨%s⁩"  # noqa: E741 - isolated text, as in the interface


# --- printer details and the cassette ------------------------------------------------------


def test_printer_details_dialog(detailed):
    assert detailed.printer.details_button.get_sensitive()
    one(detailed.sidebar, Gtk.Button, tooltip="Printer details").emit("clicked")
    dialog = detailed.get_visible_dialog()
    assert dialog is detailed.last_dialog and dialog.get_heading() == "Printer details"
    rows = find(dialog.get_extra_child(), Adw.ActionRow)
    assert {r.get_title(): r.get_subtitle() for r in rows} == {
        "Model": "Brother VC-500W",
        "Address": I % "VC.local",
        "Firmware": "2026031504",
        "Cassette": I % "25 mm",
        "Remaining tape": "4 m of 5 m left",
        "Printable width": "24.1 mm",
        "Lot number": I % "ABC123456",
        "Serial number": I % "180529-0116G",
        "Probably made": "May 2018",
    }
    assert all(r.has_css_class("property") for r in rows)
    assert dialog.get_body().startswith("This cassette seems to be from May 2018.")
    respond(dialog, "close")


def test_printer_details_only_what_is_known(window):
    window.printer.show_details()  # not connected: nothing to show
    assert window.get_visible_dialog() is None
    window.printer.info = PrinterInfo("Wedge", None, None, None, "IDLE")
    assert window.printer.details() == [("Model", "Brother VC-500W")]
    window.printer.show_details()
    assert window.get_visible_dialog().get_body() == ""
    respond(window.get_visible_dialog(), "close")


def test_old_cassette_hint_row(detailed, gui_env):
    hint = detailed.printer.hint
    assert hint.get_visible()
    assert hint.get_title() == (
        "This cassette seems to be from May 2018. Old ZINK paper prints paler colours."
    )
    gui_env.query_result = PrinterInfo("Wedge", 25, None, None, "IDLE")
    detailed.printer.refresh()
    assert pump(lambda: not hint.get_visible())
    detailed.printer.found(with_cassette(date(2018, 1, 1)))
    assert hint.get_visible()
    detailed.printer.failed(PrinterTimeout())
    assert not hint.get_visible()


def test_old_printer_answers_are_dropped(make_window, gui_env):
    gui_env.configured = "p"
    win = make_window()
    current = win.printer.generation
    win.printer.found(PrinterInfo("Wedge", 12, None, None, "IDLE"), current - 1)
    assert win.printer.info.tape_mm == 25
    win.printer.failed(PortClosed(), current - 1)
    assert win.printer.row.get_title() == "Brother VC-500W"
    win.printer.discover()  # a search makes a pending status answer outdated, too
    assert win.printer.generation == current + 1
    win.printer.found(PrinterInfo("Wedge", 12, None, None, "IDLE"), current)
    assert win.printer.info.tape_mm == 25
    assert pump(lambda: not win.printer.row.get_title().startswith("Searching"))


def test_tape_printer_reporting_a_problem(make_window, gui_env):
    gui_env.configured = "VC.local"
    gui_env.query_result = PrinterInfo("Wedge", 25, 4000, 5000, "ERROR", error="cover_open")
    win = make_window()
    assert win.printer.row.get_title() == "Printer needs attention"
    assert html.unescape(win.printer.row.get_subtitle()) == (
        "The printer's cover is open. Close it and try again."
    )


def test_choosing_the_same_model_changes_nothing(window, mono):
    window.set_backend("vc500w")
    assert not window.document.dirty

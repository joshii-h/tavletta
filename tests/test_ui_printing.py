"""The GTK window in the test process: printing: the print dialog, what the printer's capabilities offer, errors.

Real widgets, faked printer and dialogs (conftest.gui_env); config, settings
and templates live in tmp_path.
"""

from __future__ import annotations

import html
import io
import threading
import time
from types import SimpleNamespace
from urllib.parse import parse_qs, urlparse

import pytest
from gui import (
    ALL_MODES,
    combo_items,
    find,
    gtk_available,
    one,
    png_file,
    printed,
    pump,
    render_now,
    respond,
    toast_titles,
)

pytestmark = pytest.mark.gui
if not gtk_available():
    pytest.skip("no display for GTK", allow_module_level=True)

gi = pytest.importorskip("gi")
gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, Gtk  # noqa: E402

from tavletta import texts  # noqa: E402
from tavletta.backends.base import (  # noqa: E402
    ColorAdjust,
    LabelTooLong,
    PaperJam,
    PrinterInfo,
    PrintOptions,
    PrintResult,
    Progress,
)
from tavletta.model import CodeElement, Label  # noqa: E402
from tavletta.render import mm_to_px  # noqa: E402
from tavletta.settings import Settings  # noqa: E402
from tavletta.ui.print_dialog import PrintChoices  # noqa: E402
from tavletta.units import MILLIMETRES  # noqa: E402

# --- printing ------------------------------------------------------------------------


def test_print_guards(ready):
    ready.print_flow.busy = True
    ready.print_flow.on_print()
    assert ready.get_visible_dialog() is None
    ready.print_flow.busy = False
    ready.renderer.rendered = None
    ready.print_flow.dialog()  # the screenshot tool opens it directly: nothing to show
    assert ready.get_visible_dialog() is None
    ready.print_flow.on_print()  # the first render still running: rendered here first
    assert ready.renderer.rendered is not None and ready.renderer.current
    assert ready.last_dialog.get_heading() == "Print label"
    respond(ready.last_dialog, "cancel")
    ready.set_label(Label(tape_mm=25), None)
    render_now(ready)
    ready.print_flow.on_print()
    assert toast_titles(ready) == ["The label is empty"]
    assert ready.get_visible_dialog() is None


def test_print_refuses_a_code_128_too_long(ready):
    from tavletta.render import CODE128_MAX

    long_code = CodeElement(data="A" * (CODE128_MAX + 1), symbology="code128")
    ready.set_label(Label(tape_mm=25, elements=[long_code]), None)
    render_now(ready)
    ready.print_flow.on_print()
    assert "Code 128" in toast_titles(ready)[-1]
    assert ready.get_visible_dialog() is None


def test_print_decides_on_what_is_typed_not_the_last_render(ready):
    from tavletta.render import CODE128_MAX

    code = CodeElement(data="A" * CODE128_MAX, symbology="code128")
    ready.set_label(Label(tape_mm=25, elements=[code]), None)
    render_now(ready)
    code.data += "A"  # the 201st character, printed before the preview catches up
    ready.renderer.schedule()
    ready.print_flow.on_print()
    assert "Code 128" in toast_titles(ready)[-1]
    assert ready.get_visible_dialog() is None


def test_print_background_only_is_not_empty(ready, tmp_path):
    ready.set_label(
        Label(
            tape_mm=25, background_image=texts.image_from_path(str(png_file(tmp_path / "b.png")))
        ),
        None,
    )
    render_now(ready)
    ready.print_flow.on_print()
    assert ready.get_visible_dialog().get_heading() == "Print label"


@pytest.mark.parametrize("answer, prints", [("cancel", False), ("print", True)])
def test_wrong_cassette_asks(ready, answer, prints):
    ready.document.change(tape_mm=12)
    render_now(ready)
    ready.activate_action("win.print", None)
    dialog = ready.get_visible_dialog()
    assert dialog.get_heading() == "Wrong cassette"
    assert "12 mm" in dialog.get_body() and "25 mm" in dialog.get_body()
    respond(dialog, answer)
    print_dialog = ready.get_visible_dialog()
    if prints:
        assert print_dialog is ready.last_dialog
        assert print_dialog.get_heading() == "Print label"
    else:
        assert print_dialog is None


def test_print_flow(ready, gui_env):
    ready.print_flow.on_print()
    dialog = ready.last_dialog
    assert dialog.get_heading() == "Print label"
    assert dialog.get_body() == MILLIMETRES.label_size(25, ready.renderer.rendered.length_mm)
    box = dialog.get_extra_child()
    copies, cut, mode, colour = (box.get_row_at_index(i) for i in range(4))
    assert box.get_row_at_index(4) is None
    assert [mode.get_model().get_string(i) for i in range(2)] == ["Vivid", "Normal"]
    assert colour.get_title() == "Colour adjustment"
    copies.set_value(3)
    cut.set_selected(1)
    mode.set_selected(1)
    dialog.emit("response", "print")

    assert ready.print_flow.busy
    assert not ready.print_button.get_sensitive()
    assert ready.print_button.get_label() == "Printing…"
    assert Settings.load().data["printers"]["vc500w"] == {"cut": "half", "mode": "color"}

    assert printed(ready)
    assert len(gui_env.prints) == 1
    image, host, options = gui_env.prints[0]
    assert host == "VC.local"
    assert options == PrintOptions(
        copies=3, cut="half", mode="color", data_format="rawrgb", host="VC.local"
    )
    # rendered in the worker for the printer: rawrgb, 25 mm at 320 dpi with bleed
    assert image.height == 333
    assert ready.print_button.get_sensitive()
    assert ready.print_button.get_label() == "Print"
    assert toast_titles(ready) == ["Printed"]
    assert pump(lambda: len(gui_env.queries) == 2)  # status refreshed after printing

    ready.print_flow.on_print()  # last choices are the defaults now
    box = ready.last_dialog.get_extra_child()
    assert box.get_row_at_index(1).get_selected() == 1
    assert box.get_row_at_index(2).get_selected() == 1


def test_print_dialog_cancel(ready, gui_env):
    ready.print_flow.on_print()
    respond(ready.last_dialog, "cancel")
    assert not ready.print_flow.busy and gui_env.prints == []


def test_print_without_host(window, gui_env):
    window.print_flow.start(PrintOptions())
    assert toast_titles(window) == ["No printer yet – search for one or enter its address"]
    assert not window.print_flow.busy and gui_env.prints == []


def test_print_error_dialog_with_details_and_report(ready, gui_env, launched):
    gui_env.print_error = PaperJam("print_state=ERROR print_job_error=JAM")
    ready.print_flow.start(PrintOptions(copies=2))
    assert printed(ready)
    assert ready.print_button.get_label() == "Print"
    assert ready.toast_log == []  # a dialog, not a toast
    dialog = ready.get_visible_dialog()
    assert dialog is ready.last_dialog
    assert dialog.get_heading() == "Printing failed"
    assert dialog.get_body() == "The label is jammed. Open the cover, remove it and try again."
    expander = dialog.get_extra_child()
    assert isinstance(expander, Gtk.Expander) and not expander.get_expanded()
    assert expander.get_child().get_label() == "print_state=ERROR print_job_error=JAM"
    respond(dialog, "close")
    assert launched == []
    ready.print_flow.done(PaperJam("print_state=ERROR print_job_error=JAM"))
    respond(ready.get_visible_dialog(), "report")
    query = parse_qs(urlparse(launched[0]).query)
    assert query["title"] == [
        "Problem: The label is jammed. Open the cover, remove it and try again."
    ]
    body = query["body"][0]
    assert "print_job_error=JAM" in body
    assert "- Printer: Brother VC-500W, 25 mm cassette, IDLE" in body


def test_report_problem(window, launched):
    window.activate_action("win.report", None)
    url = launched[0]
    assert url.startswith("https://git.joshuahirsig.xyz/joshii/tavletta/issues/new?")
    query = parse_qs(urlparse(url).query, keep_blank_values=True)
    assert query["title"] == [""]
    body = query["body"][0]
    assert "- Printer: not connected" in body
    assert (
        "GTK %d.%d, libadwaita %d.%d"
        % (
            Gtk.get_major_version(),
            Gtk.get_minor_version(),
            Adw.get_major_version(),
            Adw.get_minor_version(),
        )
        in body
    )
    window.printer.info = PrinterInfo("Wedge", None, None, None, "ERROR", firmware="2026031504")
    window.report_problem("boom")
    body = parse_qs(urlparse(launched[1]).query)["body"][0]
    assert "- Printer: Brother VC-500W, no cassette, ERROR, firmware 2026031504" in body
    assert window.toast_log == []  # the browser opened


# --- printing: options from the capabilities -------------------------------------------------


def test_print_dialog_offers_the_printers_modes(detailed, gui_env):
    detailed.print_flow.on_print()
    box = detailed.last_dialog.get_extra_child()
    mode = box.get_row_at_index(2)
    assert [mode.get_model().get_string(i) for i in range(3)] == [
        "Vivid",
        "Normal",
        "Black and white (sharper)",
    ]
    mode.set_selected(2)
    detailed.last_dialog.emit("response", "print")
    assert printed(detailed)
    assert gui_env.prints[0][2].mode == "bw"


def test_saved_mode_the_printer_lacks_falls_back(ready):
    ready.printer_settings.update(mode="bw", cut="sideways")
    assert ready.print_flow.choices() == PrintChoices(
        copies=1,
        cut="full",
        mode="vivid",
        quality="",  # the VC-500W has no choice of quality
    )


def test_colour_adjustment(ready, gui_env):
    ready.print_flow.on_print()
    colour = ready.last_dialog.get_extra_child().get_row_at_index(3)
    assert colour.get_subtitle() == "Not adjusted"
    reset = [b for b in find(colour, Gtk.Button) if b.get_label() == "Reset"][0]
    assert not reset.get_sensitive()  # nothing to reset
    spins = find(colour, Adw.SpinRow)
    assert [s.get_title() for s in spins] == ["Brightness", "Red", "Green", "Blue"]
    assert all(s.get_adjustment().get_lower() == -3 for s in spins)
    assert all(s.get_adjustment().get_upper() == 3 for s in spins)
    spins[0].set_value(2)
    spins[2].set_value(-3)
    assert Settings.load().data["printers"]["vc500w"]["color_adjust"] == {
        "brightness": 2,
        "red": 0,
        "green": -3,
        "blue": 0,
    }
    assert colour.get_subtitle() == "Adjusted" and reset.get_sensitive()
    assert not ready.document.dirty  # a printer setting, not part of the label
    ready.last_dialog.emit("response", "print")
    assert printed(ready)
    assert gui_env.prints[0][2].color == ColorAdjust(2, 0, -3, 0)

    ready.print_flow.on_print()  # remembered; the reset button puts everything back
    colour = ready.last_dialog.get_extra_child().get_row_at_index(3)
    spins = find(colour, Adw.SpinRow)
    assert [s.get_value() for s in spins] == [2, 0, -3, 0]
    reset = [b for b in find(colour, Gtk.Button) if b.get_label() == "Reset"][0]
    assert reset.get_sensitive()
    reset.emit("clicked")
    assert [s.get_value() for s in spins] == [0, 0, 0, 0]
    assert (
        ready.printer_settings.color_adjust.is_neutral()
        and colour.get_subtitle() == "Not adjusted"
    )
    assert not reset.get_sensitive()
    respond(ready.last_dialog, "cancel")


@pytest.mark.parametrize(
    "setting, expected", [(None, "rawrgb"), ("png", "rawrgb"), ("jpeg", "jpeg")]
)
def test_data_format_setting(make_window, gui_env, setting, expected):
    gui_env.configured = "VC.local"
    printer = {} if setting is None else {"data_format": setting}
    win = make_window(settings={"printers": {"vc500w": printer}})
    win.print_flow.on_print()
    win.last_dialog.emit("response", "print")
    assert printed(win)
    image, _host, options = gui_env.prints[0]
    assert options.data_format == expected
    # rawrgb: rendered with bleed for the exact width (25 mm at 320 dpi: 333 px)
    assert image.height == (333 if expected == "rawrgb" else mm_to_px(25))


def test_print_with_another_mode_is_reported(ready, gui_env):
    gui_env.print_result = PrintResult(mode="vivid")
    ready.print_flow.start(PrintOptions(mode="bw"))
    assert printed(ready)
    assert toast_titles(ready) == [
        "Colour mode “Black and white (sharper)” is not available on this printer, "
        "printed with “Vivid”"
    ]


def test_print_result_with_the_requested_mode_is_just_printed(ready, gui_env):
    gui_env.print_result = PrintResult(mode="color")
    ready.print_flow.start(PrintOptions(mode="color"))
    assert printed(ready)
    assert toast_titles(ready) == ["Printed"]


def test_a_queued_job_is_reported_as_sent(ready, gui_env):
    gui_env.print_result = PrintResult(queued=True)
    ready.print_flow.start(PrintOptions())
    assert printed(ready)
    assert toast_titles(ready) == ["Sent to the printer – it prints when its turn comes"]


def test_a_job_the_printer_did_not_confirm_is_reported_as_sent(ready, gui_env):
    gui_env.print_result = PrintResult(unconfirmed=True)
    ready.print_flow.start(PrintOptions())
    assert printed(ready)
    assert toast_titles(ready) == ["Sent to the printer – it did not confirm printing"]


def test_bw_mode_shows_a_grey_preview(make_window, gui_env):
    from PIL import Image

    gui_env.configured = "VC.local"
    gui_env.query_result = PrinterInfo("Wedge", 25, 4000, 5000, "IDLE", modes=ALL_MODES)
    win = make_window(settings={"printers": {"vc500w": {"mode": "bw"}}})
    win.document.change(background="#ff0000")
    render_now(win)
    assert win.print_flow.mode == "bw"
    png = win.preview.picture.get_paintable().save_to_png_bytes().get_data()
    assert all(r == g == b for r, g, b, *_ in _colours(Image.open(io.BytesIO(png))))
    # choosing a colour mode in the print dialog shows colours again
    win.print_flow.on_print()
    mode = win.last_dialog.get_extra_child().get_row_at_index(2)
    mode.set_selected(0)
    assert Settings.load().data["printers"]["vc500w"]["mode"] == "vivid"
    render_now(win)
    png = win.preview.picture.get_paintable().save_to_png_bytes().get_data()
    assert (255, 0, 0) in {c[:3] for c in _colours(Image.open(io.BytesIO(png)))}
    respond(win.last_dialog, "cancel")


def test_too_long_label_is_reported(window):
    window.document.change(auto_length=False, length_mm=600)
    render_now(window)
    assert "Too long for this printer: at most 431.8 mm" in window.preview.status.get_text()
    window.document.change(length_mm=400)
    render_now(window)
    assert "Too long" not in window.preview.status.get_text()


def test_printer_stages_in_a_banner(ready, gui_env):
    banner = ready.banner
    ready.print_flow.busy = True
    ready.print_flow.progress(Progress(1, 2, "PREHEATING"))
    assert banner.get_revealed() and banner.get_title() == "Warming up…"
    assert ready.print_button.get_label() == "Printing 1/2…"
    ready.print_flow.progress(Progress(2, 2, "PRINTING"))
    assert not banner.get_revealed()
    assert ready.print_button.get_label() == "Printing 2/2…"
    ready.print_flow.progress(Progress(2, 2, "READY_FOR_CUT"))
    assert html.unescape(banner.get_title()) == ("Swipe the printer's panel to cut the label")
    ready.print_flow.done(None)
    assert not banner.get_revealed()
    ready.print_flow.progress(Progress(1, 1, "COOLDOWN"))  # late event after the end
    assert not banner.get_revealed() and ready.print_button.get_label() == "Print"

    gui_env.stages = ["COOLDOWN"]
    ready.print_flow.start(PrintOptions())
    assert printed(ready)
    assert not banner.get_revealed()
    assert toast_titles(ready)[-1] == "Printed"


def test_print_prepare_failure(ready, gui_env, monkeypatch):
    def broken(label, options, safe_mm):
        raise RuntimeError("boom")

    monkeypatch.setattr(gui_env.backend, "prepare", broken)
    ready.print_flow.start(PrintOptions())
    assert printed(ready)
    dialog = ready.get_visible_dialog()
    assert dialog.get_body() == "The label cannot be prepared for printing."
    assert dialog.get_extra_child().get_child().get_label() == "RuntimeError: boom"
    assert gui_env.prints == []
    respond(dialog, "close")


@pytest.mark.parametrize("what", ["counter", "thread"])
def test_a_print_that_cannot_begin_does_not_stay_busy(ready, gui_env, monkeypatch, what):
    """Whatever fails between the click and the print thread: the window
    said "Printing…" for good and refused to close."""

    def broken(*_args):
        raise RuntimeError("can't start new thread")

    real = threading.Thread.start
    if what == "counter":
        monkeypatch.setattr(ready.document, "sync_counter", broken)
    else:
        monkeypatch.setattr(
            threading.Thread,
            "start",
            lambda thread: broken() if thread.name == "tavletta-print" else real(thread),
        )
    ready.print_flow.start(PrintOptions())
    assert not ready.print_flow.busy and ready.print_button.get_label() == "Print"
    dialog = ready.get_visible_dialog()
    assert dialog.get_heading() == "Printing failed"
    assert dialog.get_body() == "The label cannot be prepared for printing."
    respond(dialog, "close")
    assert not gui_env.prints


def test_print_too_long(ready, gui_env):
    gui_env.print_error = LabelTooLong("17.5 in", max_mm=431.8)
    ready.print_flow.start(PrintOptions())
    assert printed(ready)
    dialog = ready.get_visible_dialog()
    assert dialog.get_body() == "The label is too long for this printer: at most 431.8 mm."
    assert dialog.get_extra_child().get_child().get_label() == "17.5 in"
    respond(dialog, "close")


def test_report_without_browser_offers_the_link(window, launched, monkeypatch):
    launched.fail = True
    window.report_problem("broken")
    toast = window.toast_log[-1]
    assert toast.get_title() == "The browser cannot be opened"
    assert toast.get_button_label() == "Copy link"
    copied = []
    monkeypatch.setattr(window, "get_clipboard", lambda: SimpleNamespace(set=copied.append))
    toast.emit("button-clicked")
    assert copied == [launched[0]]


# --- other printer models ------------------------------------------------------------------


def _colours(image):
    return {c for _n, c in image.convert("RGB").getcolors(maxcolors=1 << 24)}


def test_mono_printer(make_window, mono, gui_env):
    from PIL import Image

    win = make_window()
    model = one(win.sidebar, Adw.ComboRow, title="Printer model")
    names = combo_items(model)
    assert names[0] == "Brother VC-500W" and "Fake Mono 200" in names
    model.set_selected(names.index("Fake Mono 200"))
    assert win.label.printer == "fake-mono" and win.backend is mono
    assert win.label.tape_mm == 24 and win.document.dirty  # nearest width the printer has
    tape = win.label_group.tape_row.get_model()
    assert [tape.get_string(i) for i in range(tape.get_n_items())] == ["12 mm", "24 mm"]
    # no host for this printer yet: searched, found and remembered for it alone
    assert pump(lambda: win.printer.info is mono.info)
    assert Settings.load().data["printers"]["fake-mono"]["host"] == "mono.local"
    assert mono.queries == ["mono.local"]
    assert "host" not in Settings.load().data["printers"].get("vc500w", {})
    # no remaining tape: the printer does not report it
    assert win.printer.row.get_subtitle() == "⁨12 mm⁩ cassette"

    render_now(win)
    png = win.preview.picture.get_paintable().save_to_png_bytes().get_data()
    assert _colours(Image.open(io.BytesIO(png))) <= {(0, 0, 0), (255, 255, 255)}

    win.document.change(tape_mm=12)
    render_now(win)
    win.print_flow.on_print()
    box = win.last_dialog.get_extra_child()
    assert box.get_row_at_index(0).get_title() == "Copies"
    assert box.get_row_at_index(1) is None  # no cut, a single mode, no colour correction
    win.last_dialog.emit("response", "print")
    assert printed(win)
    image, host, options = mono.jobs[0]
    assert host == "mono.local"
    assert (options.cut, options.mode, options.data_format) == ("", "standard", "jpeg")
    assert _colours(image) <= {(0, 0, 0), (255, 255, 255)}
    assert image.height == mm_to_px(12, 203)

    win.document.dirty = False
    win.files.new()  # a new label stays with this printer
    assert win.label.printer == "fake-mono" and win.label.tape_mm == 12
    win.printer.info = None
    win.files.new()
    assert win.label.tape_mm == 24  # no 50 mm here: the widest tape


def test_printers_without_density_have_no_such_rows(ready):
    chosen = ready.print_flow.choices().settings()
    assert set(chosen) == {"cut", "mode", "quality"}  # no extras either
    ready.print_flow.on_print()
    box = ready.last_dialog.get_extra_child()
    titles = []
    index = 0
    while (row := box.get_row_at_index(index)) is not None:
        titles.append(row.get_title())
        index += 1
    assert "Print density" not in titles and "Label type" not in titles
    respond(ready.last_dialog, "cancel")


def test_printed_waits_only_for_its_own_print_thread(make_window):
    """A print thread of another window (or a stuck one of an earlier
    test) is not waited for: printed() joins its window's thread only."""
    win = make_window()
    stuck = threading.Event()
    other = threading.Thread(target=stuck.wait, name="tavletta-print", daemon=True)
    other.start()
    try:
        start = time.monotonic()
        assert printed(win, timeout=30.0)  # nothing printing in this window
        assert time.monotonic() - start < 10
    finally:
        stuck.set()

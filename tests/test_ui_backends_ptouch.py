"""The GTK window in the test process: the window with a Brother P-touch: tape widths and print settings.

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
    printed,
    pump,
    render_now,
    respond,
)

pytestmark = pytest.mark.gui
if not gtk_available():
    pytest.skip("no display for GTK", allow_module_level=True)

gi = pytest.importorskip("gi")
gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw  # noqa: E402

from tavletta.backends.base import (  # noqa: E402
    CassetteInfo,
    FoundPrinter,
    PrinterInfo,
    Progress,
)
from tavletta.model import CodeElement, TextElement  # noqa: E402
from tavletta.settings import Settings  # noqa: E402
from tavletta.ui.print_dialog import PrintChoices  # noqa: E402
from tavletta.units import MILLIMETRES  # noqa: E402

# --- Brother P-touch: tape widths, extra print settings, tape type ---------------------------


@pytest.fixture
def ptouch_env(gui_env, monkeypatch):
    """The P-touch backend with faked query/print/discover: a PT-P710BT with
    heat-shrink tube (as if; that model takes none) for the details."""
    from tavletta.backends import get_backend

    backend = get_backend("ptouch")
    env = SimpleNamespace(
        backend=backend,
        info=PrinterInfo(
            "PT-P710BT",
            12,
            None,
            None,
            "IDLE",
            cassette=CassetteInfo(printable_mm=9.3, media="heat_shrink_2"),
        ),
        prints=[],
    )

    def print_label(image, host, options, progress=None):
        env.prints.append((image, host, options))
        progress(Progress(1, options.copies))

    monkeypatch.setattr(backend, "query", lambda host: env.info)
    monkeypatch.setattr(backend, "print_label", print_label)
    monkeypatch.setattr(
        backend,
        "discover",
        lambda timeout=3.0: [
            FoundPrinter("Brother PT-P710BT (USB)", "usb://Brother/PT-P710BT", "")
        ],
    )
    return env


def test_ptouch_printer(make_window, ptouch_env):
    win = make_window()
    model = one(win.sidebar, Adw.ComboRow, title="Printer model")
    model.set_selected(combo_items(model).index("Brother P-touch"))
    assert pump(lambda: win.printer.info is ptouch_env.info)
    assert win.label.printer == "ptouch"
    tape = win.label_group.tape_row
    assert combo_items(tape) == ["3.5 mm", "6 mm", "9 mm", "12 mm", "18 mm", "24 mm", "36 mm"]
    tape.set_selected(0)
    assert win.label.tape_mm == 3.5
    tape.set_selected(3)
    assert win.label.tape_mm == 12 and isinstance(win.label.tape_mm, int)
    assert ("Tape type", "Heat-shrink tube 2:1") in win.printer.details()
    assert ("Printable width", "9.3 mm") in win.printer.details()
    assert win.printer.row.get_title() == "Brother PT-P710BT"

    win.label.elements = [TextElement(text="P")]
    render_now(win)
    win.print_flow.on_print()
    box = win.last_dialog.get_extra_child()
    rows = [box.get_row_at_index(i) for i in range(5)]
    assert [r.get_title() for r in rows] == [
        "Copies",
        "Cut",
        "Chain printing",
        "High resolution",
        "Tape feed",
    ]
    assert box.get_row_at_index(5) is None  # a single mode, no colour correction
    assert combo_items(rows[1]) == ["Full cut", "No cut"]  # no half cut on this model
    assert rows[4].get_adjustment().get_lower() == 2  # Brother: 2 mm on 128-pin models
    rows[2].set_active(True)
    rows[4].set_value(5)
    win.last_dialog.emit("response", "print")
    assert printed(win)
    _image, host, options = ptouch_env.prints[0]
    assert host == "usb://Brother/PT-P710BT"
    assert options.info is ptouch_env.info  # rendered for the model as asked
    assert (options.cut, options.chain, options.high_res, options.feed_mm) == (
        "full",
        True,
        False,
        5.0,
    )
    saved = Settings.load().data["printers"]["ptouch"]
    assert (saved["chain"], saved["high_res"], saved["feed_mm"]) == (True, False, 5.0)
    assert win.print_flow.choices() == PrintChoices(
        copies=1,
        cut="full",
        mode="standard",
        quality="",  # no choice of quality
        chain=True,
        high_res=False,
        feed_mm=5.0,
    )


def test_ptouch_feed_setting_is_checked(make_window, ptouch_env):
    win = make_window()
    win.set_backend("ptouch")
    win.printer.info = None
    for junk, expected in ((True, 2.0), ("x", 2.0), (500, 127.0), (0.5, 1.0), (3, 3.0)):
        win.printer_settings.update(feed_mm=junk, chain="yes")
        choices = win.print_flow.choices()
        assert choices.feed_mm == expected and choices.chain is False


def test_ptouch_texts():
    from tavletta.texts import code_text, media_name

    assert all(map(media_name, ("laminated", "heat_shrink_2", "heat_shrink_3")))
    for code in ("battery", "overheat", "unsupported_model", "editor_lite"):
        assert code_text(code, MILLIMETRES) != code_text("generic", MILLIMETRES)


@pytest.fixture
def ptouch_window_12mm(make_window, ptouch_env):
    win = make_window()
    model = one(win.sidebar, Adw.ComboRow, title="Printer model")
    model.set_selected(combo_items(model).index("Brother P-touch"))
    assert pump(lambda: win.printer.info is ptouch_env.info)
    win.label_group.tape_row.set_selected(3)  # 12 mm
    assert win.label.tape_mm == 12
    return win


def test_preview_and_export_show_the_whole_tape(ptouch_window_12mm, tmp_path):
    """A P-touch prints 9 of 12 mm (its pins): the preview and the PNG
    show the whole 12 mm tape, not a strip of 9 mm: the printed strip
    (with the label's background) in its middle, the tape the pins do not
    reach white at its edges."""
    win = ptouch_window_12mm
    win.label.background = "#000080"  # printed black by the mono P-touch, on the strip
    render_now(win)
    _rendered, image = win.renderer.image()
    dpi = win.renderer.print_dpi()
    assert image.height == round(12 / 25.4 * dpi)
    assert image.getpixel((image.width // 2, 0))[:3] == (255, 255, 255)  # tape, unprinted
    middle = image.getpixel((image.width // 2, image.height // 2))[:3]
    assert middle == (0, 0, 0)  # the background, where the printer puts it
    win.files.export_png(tmp_path / "x.png")
    from PIL import Image

    with Image.open(tmp_path / "x.png") as png:
        assert png.height == image.height


def test_the_code_check_renders_with_the_dialogs_high_resolution(ptouch_window_12mm, ptouch_env):
    """A Code 128 that does not fit at 180 dpi along the tape fits at the
    P-touch's high resolution (360 along): with high resolution chosen in
    the print dialog the check renders anew, so it only warns (thin
    modules) instead of refusing."""
    win = ptouch_window_12mm
    win.label.elements = [CodeElement(data="ABCDEFGH-1234", symbology="code128")]
    win.label.auto_length = False
    win.label.length_mm = 30
    render_now(win)
    assert "does not fit" in win.preview.status.get_text()
    win.print_flow.on_print()
    respond(win.last_dialog, "print")
    assert win.get_visible_dialog().get_heading() == "Printing failed"
    respond(win.get_visible_dialog(), "close")
    win.print_flow.on_print()
    one(win.last_dialog, Adw.SwitchRow, title="High resolution").set_active(True)
    respond(win.last_dialog, "print")
    assert win.get_visible_dialog().get_heading() == "Codes may not scan"
    respond(win.get_visible_dialog(), "print")
    assert printed(win)
    assert len(ptouch_env.prints) == 1 and ptouch_env.prints[0][2].high_res


def test_the_preview_follows_the_print_area_the_printer_reports(
    ptouch_window_12mm, ptouch_env, monkeypatch
):
    """Same resolution, another print area (what the printer reported makes
    the backend's raster another, e.g. fewer pins for a tube): the preview
    is rendered again for it, not only when the resolution changes."""
    win = ptouch_window_12mm
    render_now(win)
    before = win.renderer.rendered_geometry
    backend = win.backend
    real = backend.label_raster
    monkeypatch.setattr(
        backend, "label_raster", lambda label, options: replace(real(label, options), tape_px=50)
    )
    win.printer.found(ptouch_env.info)
    assert pump(lambda: win.renderer.rendered_geometry != before)
    assert win.renderer.rendered_geometry[0] == before[0]  # the same resolution
    assert win.renderer.rendered_geometry[1].tape_px == 50

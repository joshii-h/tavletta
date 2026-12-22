"""The GTK window in the test process: the window with the raw label printers (ZPL, EPL2, TSPL, ESC/POS, DYMO).

Real widgets, faked printer and dialogs (conftest.gui_env); config, settings
and templates live in tmp_path.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from gui import (
    combo_items,
    combo_selected,
    find,
    gtk_available,
    one,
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

from tavletta import texts  # noqa: E402
from tavletta.backends.base import (  # noqa: E402
    PrinterInfo,
    Progress,
)
from tavletta.settings import Settings  # noqa: E402

# --- raw label printers: their own settings --------------------------------------------------


@pytest.fixture
def raw_env(gui_env, monkeypatch):
    """ZPL and ESC/POS with faked query/print/discover."""
    from tavletta.backends import get_backend

    env = SimpleNamespace(
        info=PrinterInfo("ZD621-203dpi", None, None, None, "IDLE", firmware="V93"),
        prints=[],
        queries=[],
    )
    for backend_id in ("zpl", "escpos", "epl"):
        backend = get_backend(backend_id)

        def print_label(image, host, options, progress=None):
            env.prints.append((image, host, options))
            progress(Progress(1, options.copies))

        def query(host, backend_id=backend_id):
            env.queries.append((backend_id, host))
            return env.info

        monkeypatch.setattr(backend, "query", query)
        monkeypatch.setattr(backend, "print_label", print_label)
        monkeypatch.setattr(backend, "discover", lambda timeout=3.0: [])
    return env


def _raw_window(make_window, backend_id):
    win = make_window(
        {"printers": {"zpl": {"host": "zebra.local"}, "escpos": {"host": "pos.local"}}}
    )
    win.set_backend(backend_id)
    assert pump(lambda: win.printer.info is not None)
    return win


def test_raw_printer_settings_rows(make_window, raw_env):
    win = _raw_window(make_window, "zpl")
    resolution = one(win.sidebar, Adw.ComboRow, title="Resolution")
    assert combo_items(resolution) == [
        "As reported by the printer",
        "203 dpi",
        "300 dpi",
        "600 dpi",
    ]
    sensor = one(win.sidebar, Adw.ComboRow, title="Label sensor")
    assert combo_items(sensor) == [
        "As set on the printer",
        "Gap between labels",
        "Black mark",
        "Continuous media",
    ]
    finish = one(win.sidebar, Adw.ComboRow, title="After printing")
    assert combo_items(finish) == ["As set on the printer", "Tear off", "Peel off", "Cut off"]
    darkness = one(win.sidebar, Adw.ComboRow, title="Darkness")
    assert combo_items(darkness)[:3] == ["As set on the printer", "0 %", "10 %"]
    speed = one(win.sidebar, Adw.ComboRow, title="Speed")
    assert combo_items(speed)[1] == "1 in/s" and len(combo_items(speed)) == 13
    sensor.set_selected(2)
    darkness.set_selected(6)  # 50 %
    stored = Settings.load().data["printers"]["zpl"]
    assert stored["media"] == "mark" and stored["darkness"] == 50
    darkness.set_selected(0)
    assert Settings.load().data["printers"]["zpl"]["darkness"] is None
    # the print takes them along
    darkness.set_selected(3)
    win.print_flow.on_print()
    win.last_dialog.emit("response", "print")
    assert printed(win)
    options = raw_env.prints[0][2]
    assert options.settings == {"media": "mark", "darkness": 20}
    upside_down = one(win.sidebar, Adw.SwitchRow, title="Print upside down")
    assert not upside_down.get_active()
    upside_down.set_active(True)
    assert Settings.load().data["printers"]["zpl"]["upside_down"] is True


@pytest.mark.parametrize(
    ("sensor", "warned"),
    [(0, True), (1, True), (2, False), (3, False)],  # printer, gap, mark, continuous
)
def test_zpl_label_distance_only_for_a_job_that_senses_as_the_printer(
    make_window, raw_env, sensor, warned
):
    """The printer is set to gap labels and measured another distance: a
    job whose label sensor is another one (black mark, continuous) does
    not print on what was measured, so nothing is said."""
    raw_env.info = PrinterInfo(
        "GX420d-200dpi", None, None, None, "IDLE", pitch_mm=200.0, media_type="gap"
    )
    win = _raw_window(make_window, "zpl")
    one(win.sidebar, Adw.ComboRow, title="Label sensor").set_selected(sensor)
    win.print_flow.on_print()
    dialog = win.get_visible_dialog()
    expected = "Different labels loaded" if warned else "Print label"
    assert dialog.get_heading() == expected
    if warned:
        assert dialog.get_body().endswith("or calibrate the printer.")


def test_zpl_use_loaded_labels(make_window, raw_env):
    """The Zebra measured a label every 52.8 mm under a 57 × 32 mm label
    with a 3 mm gap: 57 × 49.8 mm. The print width it reports is what the
    last job set, not the labels': the width stays."""
    raw_env.info = PrinterInfo(
        "ZD421-203dpi", None, None, None, "IDLE", pitch_mm=52.8, width_mm=48.0, media_type="gap"
    )
    win = _raw_window(make_window, "zpl")
    win.label.set_media_size(57, 32)
    win.label.gap_mm = 3.0
    win.document.changed()
    use_loaded(win)
    assert win.label.media_size() == (57, 49.8) and win.label.gap_mm == 3.0
    assert raw_env.prints == []
    assert toast_titles(win)[-1] == "Label adapted to the loaded labels"


def test_raw_printer_settings_are_shown_as_stored(make_window, raw_env):
    win = make_window(
        {
            "printers": {
                "zpl": {
                    "host": "zebra.local",
                    "dpi": "300",
                    "speed": 4,
                    "media": 7,
                    "darkness": 55,  # off the steps of 10 %: shown as it is
                    "upside_down": True,
                }
            }
        }
    )
    win.set_backend("zpl")
    assert combo_selected(one(win.sidebar, Adw.ComboRow, title="Resolution")) == "300 dpi"
    assert combo_selected(one(win.sidebar, Adw.ComboRow, title="Speed")) == "4 in/s"
    darkness = one(win.sidebar, Adw.ComboRow, title="Darkness")
    assert combo_selected(darkness) == "55 %" and "60 %" in combo_items(darkness)
    assert one(win.sidebar, Adw.SwitchRow, title="Print upside down").get_active()
    assert combo_selected(one(win.sidebar, Adw.ComboRow, title="Label sensor")) == (
        "As set on the printer"
    )
    win.set_backend("vc500w")
    assert not find(win.sidebar, Adw.ComboRow, title="Resolution")


def test_a_printer_without_status(make_window, raw_env):
    raw_env.info = PrinterInfo("", None, None, None, "UNKNOWN")
    win = _raw_window(make_window, "zpl")
    assert win.printer.row.get_title() == "Zebra ZPL"
    assert win.printer.row.get_subtitle() == "Reachable · the printer reports no status"


def test_receipt_printers_have_paper_not_cassettes(make_window, raw_env):
    raw_env.info = PrinterInfo("", None, None, None, "IDLE")
    win = _raw_window(make_window, "escpos")
    assert win.printer.row.get_subtitle() == "Ready"
    assert combo_items(one(win.sidebar, Adw.ComboRow, title="Tape width")) == ["58 mm", "80 mm"]
    assert win.printer.description() == "ESC/POS, 58 mm paper, IDLE"
    model = one(win.sidebar, Adw.ComboRow, title="Printer model")
    assert "Receipt printer (ESC/POS)" in combo_items(model)
    win.print_flow.on_print()
    box = win.last_dialog.get_extra_child()
    assert box.get_row_at_index(1).get_title() == "Cut"


def test_setting_names():
    assert texts.choice_name("203") == "203 dpi"
    assert texts.choice_name("odd") == "odd"
    assert texts.setting_title("odd") == "odd"
    assert texts.level_name("odd", 3) == "3"
    assert texts.level_name("darkness", None) == "As set on the printer"


def test_a_print_is_rendered_again_for_another_resolution(make_window, raw_env, monkeypatch):
    from tavletta.backends import get_backend
    from tavletta.backends.base import RenderAgain

    backend = get_backend("zpl")
    win = _raw_window(make_window, "zpl")
    calls = []
    prepares = []
    real_prepare = backend.prepare

    def print_label(image, host, options, progress=None):
        calls.append((image.size, options.host))
        if len(calls) == 1:
            backend.reported[host] = 12 * 25.4  # what the printer said now
            raise RenderAgain("rendered at 203.2 dpi, the printer has 304.8 dpi")
        progress(Progress(1, options.copies))

    def prepare(label, options, safe_mm=1.0):
        prepares.append(options.host)
        return real_prepare(label, options, safe_mm)

    monkeypatch.setattr(backend, "print_label", print_label)
    monkeypatch.setattr(backend, "prepare", prepare)
    monkeypatch.setattr(backend, "reported", {})
    win.print_flow.on_print()
    win.last_dialog.emit("response", "print")
    assert printed(win)
    assert prepares == ["zebra.local", "zebra.local"]
    (first, host), (second, _host) = calls
    assert host == "zebra.local" and second[0] == first[0] * 3 // 2  # 8 -> 12 dots per mm
    assert toast_titles(win)[-1] == "Printed"


def test_the_preview_follows_a_resolution_the_printer_reports_later(
    make_window, raw_env, monkeypatch
):
    """A ZPL printer set to "as reported": the preview (and its code
    warnings) is first at the default resolution; once the printer has
    reported 300 dpi it is rendered again at that one."""
    from tavletta.backends import get_backend

    backend = get_backend("zpl")
    monkeypatch.setattr(backend, "reported", {})
    win = _raw_window(make_window, "zpl")
    render_now(win)
    assert win.renderer.rendered_dpi == pytest.approx(8 * 25.4)
    backend.reported["zebra.local"] = 12 * 25.4  # the query found out
    win.printer.found(raw_env.info)
    assert pump(lambda: win.renderer.rendered_dpi == pytest.approx(12 * 25.4))
    generation = win.renderer.generation
    win.printer.found(raw_env.info)  # nothing new: no render
    assert win.renderer.generation == generation


@pytest.mark.parametrize(
    ("chosen", "reported", "warned"),
    [
        ("203", 304.8, True),
        ("300", 304.8, False),
        ("auto", 304.8, False),
        ("203", None, False),
    ],
)
@pytest.mark.parametrize("pitch", [None, 200.0])
def test_zpl_warns_of_another_resolution(make_window, raw_env, chosen, reported, warned, pitch):
    """Before the print dialog, after the loaded labels' warning if both
    apply; the setting is kept and the label printed at it."""
    raw_env.info = PrinterInfo(
        "ZD621-300dpi", None, None, None, "IDLE", dpi=reported, pitch_mm=pitch, media_type="gap"
    )
    win = make_window({"printers": {"zpl": {"host": "zebra.local", "dpi": chosen}}})
    win.set_backend("zpl")
    assert pump(lambda: win.printer.info is not None)
    win.print_flow.on_print()
    if pitch:
        assert win.last_dialog.get_heading() == "Different labels loaded"
        win.last_dialog.emit("response", "print")
    if warned:
        assert win.last_dialog.get_heading() == "Different resolution"
        assert win.last_dialog.get_body().replace("\u2068", "").replace("\u2069", "") == (
            "The resolution is set to 203 dpi, but the printer reports 300 dpi. The label may "
            "be printed too small or too large. Check the resolution in the printer settings."
        )
        win.last_dialog.emit("response", "print")
    assert win.last_dialog.get_heading() == "Print label"
    win.last_dialog.emit("response", "print")
    assert printed(win)
    assert raw_env.prints[0][2].settings["dpi"] == chosen

"""From the window to the printer: the print dialog, the print job and the
real backend against a fake of its protocol, so that what the backend's
prepare() renders is what its print_label() takes."""

from __future__ import annotations

import base64
import io
import re
import struct

import pytest
from fake_devices import fake_cab, fake_ipp
from gui import gtk_available, printed, pump, respond, toast_titles
from PIL import Image

pytestmark = pytest.mark.gui
if not gtk_available():
    pytest.skip("no display for GTK", allow_module_level=True)

from tavletta.backends import get_backend, ipp, pwg  # noqa: E402
from tavletta.backends.base import PrintOptions  # noqa: E402
from tavletta.model import Label, TextElement  # noqa: E402
from tavletta.render import mm_to_px  # noqa: E402
from tavletta.ui.settings import Settings  # noqa: E402


def _print(win):
    """Print through the dialog and wait for the job."""
    win.print_flow.on_print()
    assert win.get_visible_dialog().get_heading() == "Print label"
    respond(win.last_dialog, "print")
    assert printed(win)
    assert toast_titles(win)[-1] == "Printed", win.get_visible_dialog()


def _connected(make_window, backend_id: str, host: str):
    """A window with that printer selected, its status read."""
    Settings({"printers": {backend_id: {"host": host}}}).save()
    win = make_window()
    win.set_backend(backend_id)
    assert pump(lambda: win.printer.info is not None and win.printer.info.state == "IDLE")
    return win


@pytest.mark.real_backends("cab")
def test_a_die_cut_label_reaches_a_cab_printer(make_window, monkeypatch):
    cab = fake_cab(monkeypatch)
    cab.device.sync = "Y0028"  # a label every 28 mm: 25 mm and a 3 mm gap
    win = _connected(make_window, "cab", "cab-eos2.local")
    assert win.printer.info.pitch_mm == 28.0
    win.label.elements[0].text = "END TO END"
    _print(win)
    (job,) = cab.device.jobs
    lines = job.decode().split("\r\n")
    assert lines[:2] == ["d PNG;TAVLETTA", "<BASE64>"]
    with Image.open(io.BytesIO(base64.b64decode(lines[2]))) as image:
        assert image.size == (600, 300)  # 50 × 25 mm at 12 dots per mm
        assert image.convert("L").getextrema() == (0, 255)  # the text is on it
    assert "S l1;0,0,25,28,50" in lines and "A 1" in lines
    assert cab.device.pending == 0


@pytest.mark.real_backends("system")
def test_a_page_reaches_the_system_printer(make_window, monkeypatch):
    """A printer that only takes PWG Raster, at 600 dpi: the page prepare()
    renders at its own resolution is rendered again for the printer's."""
    printer = fake_ipp(monkeypatch)
    printer.formats = ["image/pwg-raster"]
    printer.pwg_resolutions = [(600, 600, 3)]
    win = _connected(make_window, "system", "HP_Office")
    win.label.elements[0].text = "END TO END"
    width, height = win.label.media_size()
    _print(win)
    assert printer.operations().count(ipp.PRINT_JOB) == 1 and printer.printed == 1
    mime, document = printer.documents[0]
    assert mime == "image/pwg-raster"
    assert struct.unpack_from(">II", document, len(pwg.SYNC) + 276) == (600, 600)
    page = pwg.decode(document)
    assert page.size == (mm_to_px(width, 600), mm_to_px(height, 600))
    assert page.convert("L").getextrema() == (0, 255)


@pytest.mark.real_backends("vc500w")
@pytest.mark.parametrize("data_format", ["jpeg", "rawrgb"])
def test_endless_tape_reaches_a_vc500w(make_window, printer, data_format):
    Settings({"printers": {"vc500w": {"host": "VC.local", "data_format": data_format}}}).save()
    win = make_window()
    assert pump(lambda: win.printer.info is not None)
    win.set_label(
        Label(tape_mm=25, auto_length=False, length_mm=40, elements=[TextElement(text="E")]), None
    )
    _print(win)
    (request,) = printer.device.prints()
    (data,) = printer.device.data()
    assert "<dataformat>%s</dataformat>" % data_format in request
    assert "<datasize>%d</datasize>" % len(data) in request
    mode, lpi = re.search(r"<mode>(\w+)</mode>\n.*\n<lpi>(\d+)</lpi>", request).groups()
    raster = get_backend("vc500w").raster(25, PrintOptions(mode=mode, data_format=data_format))
    across = raster.width_px or (raster.tape_px or mm_to_px(25, raster.dpi)) + 2 * raster.bleed_px
    if data_format == "jpeg":
        with Image.open(io.BytesIO(data)) as image:
            assert image.size == (across, mm_to_px(40, raster.dpi))  # across the tape
    else:  # sent across the tape, resampled to the printer's resolutions
        width, height = map(
            int, re.search(r"<width>(\d+)</width>\n<height>(\d+)</height>", request).groups()
        )
        assert len(data) == width * height * 3
        config_dpi = int(printer.device.config["crossweb_dpi"])
        assert width == pytest.approx(across * config_dpi / raster.dpi, abs=2)
        assert height == pytest.approx(40 / 25.4 * int(lpi), abs=2)

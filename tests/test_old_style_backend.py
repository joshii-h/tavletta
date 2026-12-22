"""A printer backend from outside, written for Tavletta 1.2: its prepare()
returns a plain image with notes of its own in image.info, its
print_label() and print_pages() take that image, its query() completes the
answer after making it. It works unchanged through the job, on label
sheets, through the print server, the command line and the window; so do
the subclasses of RawBackend, as the built-in ones were in 1.2."""

from __future__ import annotations

from dataclasses import replace

import fake_raw
import pytest
from gui import printed, pump, render_now, respond
from PIL import Image
from server_helpers import call

from tavletta import cli, settings
from tavletta.backends import raw, register, unregister
from tavletta.backends.base import (
    Backend,
    Capabilities,
    CassetteInfo,
    Choice,
    FoundPrinter,
    LabelSize,
    PrinterInfo,
    PrintMode,
    PrintOptions,
    RenderAgain,
)
from tavletta.job import Job
from tavletta.model import Label, TextElement
from tavletta.sheets import find
from tavletta.sheets.layout import SheetJob
from tavletta.storage import save_label


class OldStyle(Backend):
    id = "old-style"
    name = "Old Style"
    capabilities = Capabilities(
        tape_widths_mm=(),
        dpi=300,
        modes=(PrintMode("standard", 300),),
        color_model="mono",
        cut_modes=(),
        continuous=False,
        label_sizes=(LabelSize(50, 25),),
        max_width_mm=100,
    )

    def __init__(self):
        self.jobs: list = []
        self.again = False  # the printer turns out to have another resolution

    def discover(self, timeout=3.0):
        return []

    def query(self, host):
        info = PrinterInfo("", None, None, None, "IDLE")
        info.model = self.name
        info.cassette = CassetteInfo()
        info.cassette.lot = "12"
        return info

    def prepare(self, label, options, safe_mm=1.5):
        image = super().prepare(label, options, safe_mm)
        if label.orientation == "along":
            image = image.rotate(-90, expand=True)
        image.info["old_style"] = label.media_size()
        return image

    def print_label(self, image, host, options, progress=None):
        assert isinstance(image, Image.Image)
        if self.again:
            self.again = False
            raise RenderAgain("another resolution")
        self.jobs.append((image.convert("1").size, image.info["old_style"], options.copies))


class OldPages(OldStyle):
    """A page printer: the size and how to render again in the info too."""

    id = "old-pages"
    capabilities = Capabilities(
        tape_widths_mm=(),
        dpi=300,
        modes=(PrintMode("standard", 300),),
        color_model="color",
        cut_modes=(),
        continuous=False,
        label_sizes=(LabelSize(210, 297),),
        pages=True,
    )

    def prepare(self, label, options, safe_mm=1.5):
        def at(dpi):
            image = self.render_label(label, options, safe_mm, dpi=dpi).image
            image.info.update(size_mm=label.media_size(), render_at=at)
            return image

        return at(300)

    def print_label(self, image, host, options, progress=None):
        self.jobs.append((image.size, image.info["size_mm"], options.copies))

    def print_pages(self, pages, host, options, progress=None):
        finer = pages.at_dpi(600)
        for page in [*pages, *finer]:
            assert isinstance(page, Image.Image)
            self.jobs.append((page.size, page.info["size_mm"]))


class OldRaw(raw.RawBackend):
    """A bitmap language of die-cut labels: what RawBackend.prepare() makes
    is an image, handled as one."""

    id = "old-raw"
    name = "Old Raw"
    capabilities = replace(raw.DIE_CUT, settings=(Choice("dpi", ("auto", "203", "300")),))

    def discover(self, timeout=3.0):
        found = FoundPrinter("", "old.local", "192.0.2.1")
        found.name = self.name
        return [found]

    def query(self, host):
        info = super().query(host)
        info.model = "Old 300"
        info.dpi = raw.DPI["300"]
        self.report_dpi(host, info.dpi)
        return info

    def prepare(self, label, options, safe_mm=1.5):
        image = super().prepare(label, options, safe_mm)
        assert isinstance(image, Image.Image)
        turned = image.rotate(180)
        turned.info["note"] = image.info[raw.DPI_INFO]
        return turned

    def build_job(self, image, dpi, options, host):
        return b"%d %d %d %g %d" % (*image.size, options.copies, dpi, image.info["note"] == dpi)


class OldRoll(OldRaw):
    """Endless paper, as the ESC/POS backend of 1.2: its own prepare()."""

    id = "old-roll"
    capabilities = replace(OldRaw.capabilities, tape_widths_mm=(80.0,), continuous=True)

    def prepare(self, label, options, safe_mm=1.5):
        dpi = self.dpi(options)
        image = Backend.prepare(self, label, raw.pin_dpi(options, dpi), safe_mm)
        image.info[raw.DPI_INFO] = image.info["note"] = dpi
        return image

    def check(self, image, dpi, host):
        self.checked = image.width / dpi * 25.4


@pytest.fixture(params=[OldStyle, OldPages])
def backend(request):
    backend = request.param()
    register(backend)
    yield backend
    unregister(backend.id)


def _label(backend: Backend, text: str = "No. 1") -> Label:
    label = Label(printer=backend.id, auto_length=False, elements=[TextElement(text=text)])
    label.set_media_size(50, 25)
    return label


def test_through_the_job():
    backend = OldStyle()
    backend.again = True
    label = _label(backend)
    Job(backend, label, PrintOptions(copies=2)).run("h")
    label.set_orientation("along")
    Job(backend, label, PrintOptions()).run("h")
    Job(backend, _label(backend, "{=counter}"), PrintOptions(copies=2)).run("h")
    label = ((591, 295), (50, 25))
    assert backend.jobs == [(*label, 2), (*label, 1), (*label, 1), (*label, 1)]


def test_label_sheets():
    """Copies and labels that differ (a counter), at the resolution asked
    for: rendered again at it, not enlarged."""
    sheet = find("Avery L7160")
    for text in ("No. 1", "{=counter}"):
        backend = OldPages()
        options = PrintOptions(copies=2)
        Job(backend, _label(backend, text), options, sheet=SheetJob(sheet, 2)).run("h")
        assert backend.jobs == [((2480, 3508), (210, 297)), ((4961, 7016), (210, 297))]


def test_through_the_print_server(make_server, server_env, backend):
    save_label(_label(backend), server_env.labels / "old.tavletta")
    _server, base = make_server(settings={"printers": {backend.id: {"host": "old.local"}}})
    body = {"label": "old", "view": "printer"}
    status, headers, _png = call(base, "POST", "/api/v1/preview", body=body)
    assert status == 200
    assert headers.getheader("Content-Type") == "image/png"
    body = {"label": "old", "copies": 2, "wait": 10}
    status, _headers, job = call(base, "POST", "/api/v1/print", body=body)
    assert (status, job["state"]) == (200, "done"), job
    assert backend.jobs == [((591, 295), (50, 25), 2)]


@pytest.fixture(params=[OldRaw, OldRoll])
def old_raw(request, monkeypatch):
    """A 1.2 subclass of RawBackend and its printer."""
    printer = fake_raw.FakePrinter()
    fake_raw.install(monkeypatch, printer)
    backend = request.param()
    register(backend)
    yield backend, printer
    unregister(backend.id)


def _printed_by(backend: Backend, copies: int = 1, dpi: str = "304.8") -> bytes:
    size = "300 960" if backend.capabilities.continuous else "600 300"
    return b"%s %d %s 1" % (size.encode(), copies, dpi.encode())


def _raw_label(backend: Backend, text: str = "No. 1") -> Label:
    label = _label(backend, text)
    if backend.capabilities.continuous:
        label.tape_mm, label.length_mm = 80, 25
    return label


def test_a_raw_backend(old_raw):
    """Rendered, checked and sent at one resolution: the one chosen, else
    the one the printer reported."""
    backend, printer = old_raw
    label = _raw_label(backend)
    Job(backend, label, PrintOptions(copies=2, settings={"dpi": "300"})).run("h")
    assert printer.jobs == [_printed_by(backend, 2)]
    assert backend.query("h").model == "Old 300"
    prepared = backend.prepare(label, PrintOptions(host="h"))
    backend.report_dpi("h", raw.DPI["300"])
    backend.print_label(prepared, "h", PrintOptions(host="h"))
    assert printer.jobs[1:] == [_printed_by(backend)]
    # what it reports meanwhile does not change a render under way
    assert backend.dpi(raw.pin_dpi(PrintOptions(host="h"), 203.2)) == 203.2


def test_a_raw_backend_on_the_command_line(old_raw, tmp_path, monkeypatch, capsys):
    """One label, a series, and a dry run that writes the image."""
    monkeypatch.setattr(settings, "SETTINGS_FILE", tmp_path / "settings.json")
    backend, printer = old_raw
    path, rows = tmp_path / "old.tavletta", tmp_path / "rows.csv"
    save_label(_raw_label(backend, "{Name}"), path)
    rows.write_text("Name\nA\nB\n")
    argv = ["print", str(path), "--host", "h", "--data", str(rows)]
    assert cli.main([*argv, "--dry-run", "--output", str(tmp_path / "out.png")]) == 0
    assert not printer.jobs and len(list(tmp_path.glob("out*.png"))) == 2
    assert cli.main(argv) == 0, capsys.readouterr().err
    assert printer.jobs == [_printed_by(backend)] * 2
    assert cli.main(["list-printers", "--printer", backend.id]) == 0
    assert capsys.readouterr().out.endswith("%s\told.local\t%s\n" % (backend.id, backend.name))


def test_a_raw_backend_with_a_resolution_of_its_own(old_raw):
    """One raw.DPI does not name: nothing to compare with what the printer
    reports."""
    backend, _printer = old_raw
    backend.capabilities = replace(
        backend.capabilities, settings=(Choice("dpi", ("auto", "203", "360")),)
    )
    info = backend.query("h")
    assert backend.other_resolution({"dpi": "360"}, info) is None
    assert backend.other_resolution({"dpi": "203"}, info) == ("203", "300")


@pytest.mark.gui
def test_a_raw_backend_in_the_window(gui_env, old_raw, make_window):
    """Preview, print dialog and print, for the printer as it answered."""
    backend, printer = old_raw
    win = make_window({"printers": {backend.id: {"host": "h"}}})
    win.set_label(_raw_label(backend), None)
    pump(lambda: win.printer.info is not None and win.printer.info.model == "Old 300")
    render_now(win)
    assert win.renderer.rendered.image.width == 25 * 12
    win.print_flow.on_print()
    respond(win.last_dialog, "print")
    assert printed(win)
    assert printer.jobs == [_printed_by(backend)]

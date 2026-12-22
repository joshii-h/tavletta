"""A printer backend from outside, written for Tavletta 1.2: its prepare()
returns a plain image with notes of its own in image.info, its
print_label() and print_pages() take that image. It works unchanged
through the job, on label sheets and through the print server."""

from __future__ import annotations

import pytest
from PIL import Image
from server_helpers import call

from tavletta.backends import register, unregister
from tavletta.backends.base import (
    Backend,
    Capabilities,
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
        return PrinterInfo(self.name, None, None, None, "IDLE")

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

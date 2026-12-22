"""Small black-and-white printers for tests, one per kind of medium: FakeMono
(endless tape; no cutter, one mode, no remaining tape, no colour
correction), FakeDieCut (die-cut labels on a roll) and FakePages (a page
printer). They show that the interface follows the capabilities; FakeMono's
mono output is checked to be dithered. None of them turns a die-cut label
into printer orientation: what a real backend's prepare() does is tested
with the real ones."""

from __future__ import annotations

from dataclasses import replace

from tavletta.backends.base import (
    Backend,
    Capabilities,
    FoundPrinter,
    LabelSize,
    PrinterInfo,
    PrintMode,
    PrintOptions,
    Progress,
)


class FakeMono(Backend):
    id = "fake-mono"
    name = "Fake Mono 200"
    capabilities = Capabilities(
        tape_widths_mm=(12, 24),
        dpi=203,
        modes=(PrintMode("standard", 203),),
        color_model="mono",
        cut_modes=(),
        reports_remaining=False,
        supports_color_adjust=False,
    )

    def __init__(self):
        self.jobs: list = []
        self.queries: list = []
        self.error: Exception | None = None
        self.info = PrinterInfo(self.name, 12, 1000, 2000, "IDLE")
        self.found = [FoundPrinter("Fake Mono", "mono.local", "192.0.2.200")]

    def discover(self, timeout: float = 3.0) -> list[FoundPrinter]:
        return list(self.found)

    def query(self, host: str) -> PrinterInfo:
        self.queries.append(host)
        if self.error:
            raise self.error
        return self.info

    def print_label(self, image, host, options: PrintOptions, progress=None) -> None:
        if self.error:
            raise self.error
        for n in range(1, options.copies + 1):
            if progress:
                progress(Progress(n, options.copies))
            self.jobs.append((image.copy(), host, options))


class FakeDieCut(FakeMono):
    """Die-cut labels on a roll: a gap, a direction of the roll, sizes."""

    id = "fake-die-cut"
    name = "Fake Die-Cut 300"
    capabilities = replace(
        FakeMono.capabilities,
        tape_widths_mm=(),
        dpi=300,
        modes=(PrintMode("standard", 300),),
        continuous=False,
        label_sizes=(LabelSize(50, 25), LabelSize(100, 50), LabelSize(100, 150)),
        max_width_mm=105.6,
        data_formats=("png",),
    )

    def __init__(self):
        super().__init__()
        self.info = PrinterInfo(self.name, None, None, None, "IDLE")


class FakePages(FakeDieCut):
    """A page printer: die-cut labels that are pages, so no roll."""

    id = "fake-pages"
    name = "Fake Pages 600"
    capabilities = replace(
        FakeDieCut.capabilities,
        dpi=600,
        modes=(PrintMode("standard", 600),),
        pages=True,
        label_sizes=(LabelSize(105, 148), LabelSize(210, 297)),
        max_width_mm=330,
    )

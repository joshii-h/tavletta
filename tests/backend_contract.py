"""Tests every printer backend has to pass.

For a new backend, subclass BackendContract in its test module and provide a
`harness` fixture (see test_vc500w.TestContract and test_backends.TestFakeMono):

    harness.backend   the backend instance, talking to a fake printer
    harness.fail()    make the fake printer report an error
    harness.printed() number of labels the fake printer received

The class says what a query of the healthy fake answers: query_model,
query_state ("UNKNOWN" where the language has no status query) and, on
endless tape, query_tape.

The fake must never contact a real printer or the network.
test_backends.test_every_backend_has_a_contract_test checks that each
registered backend has such a subclass.
"""

from __future__ import annotations

import pytest

from tavletta.backends.base import (
    Backend,
    FoundPrinter,
    PreparedLabel,
    PrinterError,
    PrinterInfo,
    PrintOptions,
)
from tavletta.job import Job
from tavletta.model import ImageElement, Label, TextElement
from tavletta.render import mm_to_px
from tavletta.texts import cut_items


def _label(tape_mm, png_b64) -> Label:
    return Label(
        tape_mm=tape_mm,
        background="#ff8800",
        elements=[ImageElement(data=png_b64((30, 20), "blue"))],
    )


def _sample(backend: Backend, png_b64) -> Label:
    """The narrowest tape, or the default die-cut size."""
    caps = backend.capabilities
    if caps.continuous:
        return _label(caps.tape_widths_mm[0], png_b64)
    label = _label(25, png_b64)
    label.auto_length = False
    label.orientation = "across"
    size = caps.label_sizes[0]
    label.set_media_size(size.width_mm, size.height_mm)
    return label


class BackendContract:
    backend_id = ""  # registry id of the backend under test
    query_model = ""  # what query() of the healthy fake printer answers
    query_state = "IDLE"
    query_tape: float | None = None  # endless tape: the width loaded

    def test_identity(self, harness):
        backend = harness.backend
        assert isinstance(backend, Backend)
        assert backend.id == self.backend_id
        assert backend.name and isinstance(backend.name, str)

    def test_capabilities(self, harness):
        caps = harness.backend.capabilities
        if caps.continuous:
            assert caps.tape_widths_mm
            assert list(caps.tape_widths_mm) == sorted(caps.tape_widths_mm)
            # whole millimetres as int (25, not 25.0), others such as 3.5 as float
            assert all(isinstance(w, (int, float)) and w > 0 for w in caps.tape_widths_mm)
            assert all(isinstance(w, int) for w in caps.tape_widths_mm if w == int(w))
        else:
            assert caps.label_sizes  # die-cut: sizes to choose from
            limit = caps.max_width_mm or float("inf")
            assert all(0 < s.width_mm <= limit and s.height_mm > 0 for s in caps.label_sizes)
        assert caps.dpi > 0
        assert caps.modes and len({m.id for m in caps.modes}) == len(caps.modes)
        assert all(m.lpi > 0 for m in caps.modes)
        assert caps.color_model in ("color", "mono", "two-color")
        assert set(caps.cut_modes) <= set(dict(cut_items()))
        assert caps.data_formats
        assert len(set(caps.data_formats)) == len(caps.data_formats)

    def test_prepare_matches_the_raster(self, harness, png_b64):
        backend = harness.backend
        caps = backend.capabilities
        if not caps.continuous:
            self._check_die_cut_geometry(backend, png_b64)
            return
        for tape in caps.tape_widths_mm:
            for mode in caps.modes:
                for data_format in caps.data_formats:
                    options = PrintOptions(mode=mode.id, data_format=data_format)
                    raster = backend.raster(tape, options)
                    assert raster.dpi > 0 and raster.bleed_px >= 0
                    image = PreparedLabel.of(backend.prepare(_label(tape, png_b64), options)).image
                    tape_px = raster.tape_px or mm_to_px(tape, raster.dpi)
                    expected = raster.width_px or tape_px + 2 * raster.bleed_px
                    assert image.height == expected, (tape, mode, data_format)
                    assert image.mode == "RGB"

    @staticmethod
    def _check_die_cut_geometry(backend, png_b64):
        """Die-cut labels come out in printer orientation, at their full size,
        whichever way the content runs."""
        caps = backend.capabilities
        for size in caps.label_sizes:
            for orientation in ("across", "along"):
                for data_format in caps.data_formats:
                    label = _sample(backend, png_b64)
                    label.set_orientation(orientation)
                    label.set_media_size(size.width_mm, size.height_mm)
                    options = PrintOptions(data_format=data_format)
                    dpi = backend.raster(label.tape_mm, options).dpi
                    image = PreparedLabel.of(backend.prepare(label, options)).image
                    expected = (mm_to_px(size.width_mm, dpi), mm_to_px(size.height_mm, dpi))
                    assert image.size == expected, (size, orientation, data_format)
                    assert image.mode == "RGB"

    def test_mono_printers_get_black_and_white(self, harness, png_b64):
        backend = harness.backend
        image = PreparedLabel.of(backend.prepare(_sample(backend, png_b64), PrintOptions())).image
        colours = {c for _n, c in image.getcolors(maxcolors=1 << 24)}
        if backend.capabilities.color_model == "mono":
            assert colours <= {(0, 0, 0), (255, 255, 255)}
        else:
            assert (255, 136, 0) in colours  # the background colour survives

    def test_query(self, harness):
        info = harness.backend.query("printer.invalid")
        assert isinstance(info, PrinterInfo)
        assert (info.model, info.state, info.error) == (self.query_model, self.query_state, "")
        assert info.tape_mm == self.query_tape
        assert len({m.id for m in info.modes}) == len(info.modes)
        assert all(m.lpi > 0 for m in info.modes)
        assert info.dpi is None or info.dpi > 0

    def test_endless_tape_ignores_the_orientation(self, harness, png_b64):
        """The content of endless tape runs along it; a label that says
        "across" (a file, a die-cut label's past) prints the same."""
        backend = harness.backend
        caps = backend.capabilities
        if not caps.continuous:
            return  # test_prepare_matches_the_raster turns die-cut labels
        label = _sample(backend, png_b64)
        images = []
        for orientation in ("along", "across"):
            label.orientation = orientation
            images.append(PreparedLabel.of(backend.prepare(label, PrintOptions())).image)
        along, across = images
        assert (along.size, along.tobytes()) == (across.size, across.tobytes())

    def test_print_copies_with_progress(self, harness, png_b64):
        backend = harness.backend
        caps = backend.capabilities
        options = PrintOptions(
            copies=2, cut=(caps.cut_modes or ("",))[0], mode=backend.modes(None)[0].id
        )
        prepared = backend.prepare(_sample(backend, png_b64), options)
        events = []
        backend.print_label(prepared, "printer.invalid", options, events.append)
        assert harness.printed() == 2
        assert {e.copy for e in events} == {1, 2} and {e.copies for e in events} == {2}

    def test_copies_that_differ_are_rendered_one_by_one(self, harness, png_b64):
        """A counter makes each copy its own image: the job prepares and
        sends them one at a time (Job.per_copy)."""
        backend = harness.backend
        caps = backend.capabilities
        options = PrintOptions(
            copies=2, cut=(caps.cut_modes or ("",))[0], mode=backend.modes(None)[0].id
        )
        label = _sample(backend, png_b64)
        # the text alone: on the narrowest tape there is no room beside an image
        label.elements = [TextElement(text="{=counter}")]
        job = Job(backend, label, options)
        assert job.per_copy and job.renders == 2
        first, second = (PreparedLabel.of(image).image for _copy, image in job.images())
        assert first.tobytes() != second.tobytes()
        events = []
        job.run("printer.invalid", events.append)
        assert harness.printed() == 2 and job.printed == 2
        assert {e.copy for e in events} == {1, 2} and {e.copies for e in events} == {2}

    def test_print_errors_are_printer_errors(self, harness, png_b64):
        backend = harness.backend
        prepared = backend.prepare(_sample(backend, png_b64), PrintOptions())
        harness.fail()
        with pytest.raises(PrinterError):
            backend.print_label(prepared, "printer.invalid", PrintOptions())
        assert harness.printed() == 0

    def test_discover(self, harness):
        found = harness.backend.discover(timeout=0.01)
        assert isinstance(found, list) and all(isinstance(f, FoundPrinter) for f in found)

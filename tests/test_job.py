"""Print jobs: a render per copy when the variables change, counters across
copies, progress and results, failures half-way."""

from __future__ import annotations

from dataclasses import replace
from datetime import datetime

import pytest
from fake_backends import FakeMono

from tavletta.backends.base import PaperJam, PrintOptions, PrintResult, Progress
from tavletta.job import Job, PrepareFailed, merge_results
from tavletta.model import CodeElement, Label, TextElement
from tavletta.sheets import find
from tavletta.sheets.layout import SheetJob
from tavletta.variables import Values

NOW = datetime(2026, 3, 1, 9, 30)


class Recording(FakeMono):
    """Remembers the filled-in labels it renders and fails on request."""

    def __init__(self):
        super().__init__()
        self.prepared: list[Label] = []
        self.fail_copy = 0  # the print_label call (1-based) that fails
        self.results: list[PrintResult | None] = []
        self.calls = 0

    def prepare(self, label, options, safe_mm=1.5):
        self.prepared.append(label)
        return super().prepare(label, options, safe_mm)

    def print_label(self, image, host, options, progress=None):
        self.calls += 1
        if self.calls == self.fail_copy:
            raise PaperJam("jam")
        super().print_label(image, host, options, progress)
        return self.results.pop(0) if self.results else None


def texts(labels: list[Label]) -> list[str]:
    return [label.elements[0].text for label in labels]


def make_job(template: str, copies: int, backend=None, **label_fields) -> Job:
    label = Label(tape_mm=12, elements=[TextElement(text=template)], **label_fields)
    options = PrintOptions(copies=copies, cut="")
    values = Values.for_label(label, NOW, copies)
    return Job(backend or Recording(), label, options, values=values)


def test_without_changing_variables_the_printer_makes_the_copies():
    job = make_job("Packed {=date:%d.%m.%Y}, {=copies} pieces", 5)
    assert not job.per_copy
    result = job.run("mono.local")
    backend = job.backend
    assert result is None
    assert texts(backend.prepared) == ["Packed 01.03.2026, 5 pieces"]
    assert len(backend.jobs) == 5  # the fake prints copies × the one image
    assert backend.jobs[0][2].copies == 5
    assert job.printed == 5
    assert job.next_counter() is None  # no counter on the label


def test_counter_across_copies():
    job = make_job("No. {=counter:000} ({=copy}/{=copies})", 3, counter_next=41, counter_step=2)
    assert job.per_copy
    events: list[Progress] = []
    job.run("mono.local", events.append)
    backend = job.backend
    assert texts(backend.prepared) == ["No. 041 (1/3)", "No. 043 (2/3)", "No. 045 (3/3)"]
    assert [options.copies for _image, _host, options in backend.jobs] == [1, 1, 1]
    assert [(e.copy, e.copies) for e in events] == [(1, 3), (2, 3), (3, 3)]
    assert job.printed == 3
    assert job.next_counter() == 47
    assert job.label.counter_next == 41  # the job never changes the label


def test_a_failing_copy_keeps_the_numbers_printed_before():
    backend = Recording()
    backend.fail_copy = 3
    job = make_job("{=counter}", 4, backend, counter_next=10)
    with pytest.raises(PaperJam):
        job.run("mono.local")
    assert job.printed == 2
    assert job.next_counter() == 12  # 10 and 11 are on labels now


def test_a_single_copy_is_one_render():
    job = make_job("{=counter}", 1, counter_next=5)
    assert not job.per_copy
    job.run("mono.local", None)
    assert texts(job.backend.prepared) == ["5"]
    assert job.next_counter() == 6


def test_the_same_values_in_check_images_and_listing():
    job = make_job("{=uuid}", 2)
    first = job.expanded(1)[0].elements[0].text
    assert job.check() == []
    listed = []
    for _copy, label in job.labels():  # the dry run: one label, its listing and image
        listed.append(label.elements[0].text)
        job.image(label)
    assert listed[0] == first and texts(job.backend.prepared) == listed
    assert listed[0] != listed[1]
    assert [copy for copy, _image in job.images()] == [1, 2]
    assert texts(job.backend.prepared)[2] == first  # the first label keeps its values


def test_check_reports_unknown_variables_and_render_problems():
    label = Label(
        tape_mm=12,
        elements=[TextElement(text="{=lot}"), CodeElement(data="{=copy}x", symbology="ean13")],
    )
    job = Job(Recording(), label, PrintOptions())
    assert [w.key for w in job.check()] == ["unknown_variable", "ean13_digits"]


def test_prepare_failures_are_told_apart(monkeypatch):
    backend = Recording()

    def broken(*_args, **_kwargs):
        raise RuntimeError("cairo")

    monkeypatch.setattr(backend, "prepare", broken)
    job = make_job("{=counter}", 2, backend)
    with pytest.raises(PrepareFailed) as info:
        job.run("mono.local")
    assert isinstance(info.value.__cause__, RuntimeError)
    assert job.printed == 0


def test_results_of_single_copies_are_merged():
    backend = Recording()
    backend.results = [None, PrintResult(mode="color"), PrintResult(queued=True)]
    job = make_job("{=copy}", 3, backend)
    assert job.run("mono.local") == PrintResult(mode="color", queued=True)
    assert merge_results([None, None]) is None


def test_values_default_to_now():
    label = Label(tape_mm=12, elements=[TextElement(text="{=counter}")], counter_next=3)
    job = Job(Recording(), label, PrintOptions(copies=2))
    assert job.values.counter == 3 and job.values.copies == 2
    assert abs((job.values.now - datetime.now()).total_seconds()) < 60


class PartlyPrinted(Recording):
    """Fails with the copies it printed before the problem, as the system
    printer reports them (PrinterError.params printed/copies)."""

    def __init__(self, printed, with_params=True):
        super().__init__()
        self.printed = printed
        self.with_params = with_params

    def print_label(self, image, host, options, progress=None):
        self.calls += 1
        if self.calls == self.fail_copy:
            error = PaperJam("jam")
            if self.with_params:
                error.params.update(printed=self.printed, copies=options.copies)
            raise error
        return


def test_copies_a_backend_printed_before_failing_count():
    job = make_job("{=counter}", 5, PartlyPrinted(3))
    job.label.elements[0].text = "{=date}"  # the printer makes the copies
    job.backend.fail_copy = 1
    with pytest.raises(PaperJam) as e:
        job.run("h")
    assert job.printed == 3
    assert e.value.params == {"printed": 3, "copies": 5}


def test_a_failure_after_some_copies_reports_them_all():
    job = make_job("{=counter}", 4, PartlyPrinted(0))
    job.backend.fail_copy = 3
    with pytest.raises(PaperJam) as e:
        job.run("h")
    assert job.printed == 2 and job.next_counter() == 3
    assert e.value.params == {"printed": 2, "copies": 4}
    # a backend that does not report it: the copies sent before still count
    job = make_job("{=counter}", 4, PartlyPrinted(0, with_params=False))
    job.backend.fail_copy = 3
    with pytest.raises(PaperJam) as e:
        job.run("h")
    assert e.value.params == {"printed": 2, "copies": 4}
    # nothing printed: nothing added
    job = make_job("{=counter}", 4, PartlyPrinted(0, with_params=False))
    job.backend.fail_copy = 1
    with pytest.raises(PaperJam) as e:
        job.run("h")
    assert e.value.params == {} and job.printed == 0


@pytest.mark.parametrize("printed", [99, -1, True, "2"])
def test_odd_printed_counts_are_kept_in_bounds(printed):
    job = make_job("{=date}", 3, PartlyPrinted(printed))
    job.backend.fail_copy = 1
    with pytest.raises(PaperJam):
        job.run("h")
    assert job.printed == (3 if printed == 99 else 0)


def test_interrupted_while_sending_the_label_counts_as_printed():
    """The printer may have it: a number skipped, not one printed twice."""

    class Interrupted(Recording):
        def print_label(self, image, host, options, progress=None):
            self.calls += 1
            if self.calls == 2:
                raise KeyboardInterrupt
            return

    job = make_job("{=counter}", 3, Interrupted())
    with pytest.raises(KeyboardInterrupt):
        job.run("h")
    assert job.printed == 2 and job.next_counter() == 3


def test_only_the_first_label_is_kept():
    job = make_job("{=uuid}", 3)
    first = job.expanded(1)
    assert job.expanded(1) is first
    assert job.expanded(2)[0].elements[0].text != job.expanded(2)[0].elements[0].text
    assert job.renders == 3


class SheetRecording(Recording):
    """A page printer: remembers the pages and the labels on them."""

    def __init__(self):
        super().__init__()
        self.pages: list = []
        self.fail_page = 0  # the page (1-based) that fails, its sheets before printed

    def print_pages(self, pages, host, options, progress=None):
        for n, page in enumerate(pages, 1):
            if n == self.fail_page:
                raise PaperJam("jam", printed=n - 1, copies=len(pages), pages=True)
            self.pages.append(page)
        return


def sheet_job(template: str, labels: int, backend=None) -> Job:
    sheet = find("Avery L7160")  # 21 labels per sheet
    label = Label(tape_mm=12, elements=[TextElement(text=template)])
    options = PrintOptions(copies=labels, cut="")
    values = Values.for_label(label, NOW, labels)
    return Job(
        backend or SheetRecording(), label, options, values=values, sheet=SheetJob(sheet, labels)
    )


def test_on_label_sheets_each_position_gets_its_own_number():
    job = sheet_job("No. {=counter}", 23)
    job.run("office.local")
    backend = job.backend
    assert len(backend.pages) == 2  # 21 + 2 labels
    assert texts(backend.prepared) == ["No. %d" % n for n in range(1, 24)]
    assert job.printed == 23 and job.next_counter() == 24


def test_on_label_sheets_without_changing_variables_one_render():
    job = sheet_job("Packed {=date:%d.%m.%Y}", 23)
    job.run("office.local")
    assert texts(job.backend.prepared) == ["Packed 01.03.2026"]
    assert len(job.backend.pages) == 2


def test_a_failed_sheet_counts_the_labels_of_the_sheets_printed():
    backend = SheetRecording()
    backend.fail_page = 2
    job = sheet_job("{=counter}", 30, backend)
    with pytest.raises(PaperJam):
        job.run("office.local")
    assert job.printed == 21 and job.next_counter() == 22


def test_more_labels_on_sheets_than_a_job_takes_print_nothing():
    from tavletta.sheets.layout import MAX_LABELS, TooManyLabels

    job = sheet_job("{=counter}", MAX_LABELS + 1)
    with pytest.raises(TooManyLabels):
        job.run("office.local")
    assert job.backend.pages == [] and job.printed == 0 and job.next_counter() == 1


def test_per_label_renders_on_sheets_render_again_at_another_resolution():
    from tavletta.job import _EachCopy

    class Rerendering(SheetRecording):
        def prepare(self, label, options, safe_mm=1.5):
            image = super().prepare(label, options, safe_mm)
            image.info["render_at"] = lambda dpi: image.resize((int(dpi), 1))
            return image

    job = sheet_job("{=counter}", 2, Rerendering())
    source = _EachCopy(job).at_dpi(42)
    assert source is not None and source(1).size == (42, 1)
    assert texts(job.backend.prepared)[-1] == "2"
    assert _EachCopy(sheet_job("{=counter}", 2)).at_dpi(42) is None


def test_a_printer_with_another_resolution_gets_the_label_rendered_again():
    from tavletta.backends.base import RenderAgain

    class Changing(Recording):
        def print_label(self, image, host, options, progress=None):
            if not self.prepared[1:]:  # the first image was made for another resolution
                raise RenderAgain("printer reported 300 dpi")
            return super().print_label(image, host, options, progress)

    job = make_job("{=date:%Y}", 1, Changing())
    job.run("zebra.local")
    assert texts(job.backend.prepared) == ["2026", "2026"]
    assert job.printed == 1 and job.options.host == "zebra.local"


def test_unconfirmed_copies_are_merged():
    assert merge_results([None, PrintResult(unconfirmed=True)]) == PrintResult(unconfirmed=True)
    assert merge_results([None, None]) is None


def test_the_check_renders_as_the_print(monkeypatch):
    """Job.check() renders with the backend's render_label() and the job's
    options: the printer's resolution, tape and reduction, as printed."""
    backend = Recording()
    seen = []
    real = backend.render_label
    monkeypatch.setattr(
        backend,
        "render_label",
        lambda label, options, safe_mm: seen.append(options) or real(label, options, safe_mm),
    )
    job = make_job("{=date:%Y}", 1, backend)
    assert job.check() == []
    assert seen == [job.options]


def test_an_export_renders_each_label_once(monkeypatch):
    """Job.export (the dry run's --output) draws a label once, as the
    window's export does, not once for the printer and once more."""
    from tavletta.model import TextElement

    backend = FakeMono()
    renders = []
    real = backend.render_label
    monkeypatch.setattr(
        backend, "render_label", lambda *a, **k: renders.append(1) or real(*a, **k)
    )
    label = Label(printer=backend.id, tape_mm=12, elements=[TextElement(text="{=copy}")])
    job = Job(backend, label, PrintOptions(copies=3), values=Values.for_label(label, NOW, 3))
    for _copy, each in job.labels():
        job.export(each)
    assert len(renders) == 3


def test_an_export_is_the_windows_preview_image():
    """The same function, the same cap: a page printer reporting 1200 dpi
    exports at PREVIEW_MAX_DPI, as the window does."""
    from tavletta.backends import get_backend
    from tavletta.backends.base import PrinterInfo
    from tavletta.job import PREVIEW_MAX_DPI, preview_image
    from tavletta.model import TextElement

    backend = get_backend("system")
    label = Label(printer="system", orientation="across", auto_length=False)
    label.set_media_size(100, 50)
    label.elements = [TextElement(text="Etikett")]
    options = PrintOptions(info=PrinterInfo("Office", None, None, None, "IDLE", dpi=1200))
    image, dpi = Job(backend, label, options).export(label)
    assert dpi == PREVIEW_MAX_DPI
    _rendered, window, window_dpi = preview_image(backend, label, options)
    assert window_dpi == dpi and image.tobytes() == window.tobytes()


def test_an_export_that_cannot_be_drawn_fails_as_prepare_does(monkeypatch):
    backend = FakeMono()

    def broken(*_args, **_kwargs):
        raise RuntimeError("kaputt")

    monkeypatch.setattr(backend, "render_label", broken)
    label = Label(printer=backend.id, tape_mm=12)
    with pytest.raises(PrepareFailed, match="kaputt"):
        Job(backend, label, PrintOptions()).export(label)


# --- other labels loaded than the label's (the window, the command line, the server) ----


def _die_cut(printer: str, width: float = 50, height: float = 25) -> Label:
    label = Label(printer=printer, auto_length=False, orientation="across")
    label.set_media_size(width, height)  # gap 3 mm: a new one every 28 mm
    return label


def _info(**fields):
    from tavletta.backends.base import PrinterInfo

    return PrinterInfo("Printer", None, None, None, "IDLE", **fields)


def test_other_tape_only_on_tape_printers():
    from tavletta.backends import get_backend
    from tavletta.job import other_tape

    label = Label(printer="fake-mono", tape_mm=12)
    inserted = replace(_info(), tape_mm=9)
    assert other_tape(FakeMono(), label, inserted) == 9
    assert other_tape(FakeMono(), label, replace(inserted, tape_mm=12)) is None  # the label's
    assert other_tape(FakeMono(), label, _info()) is None  # no cassette
    assert other_tape(FakeMono(), label, None) is None  # not connected
    assert other_tape(get_backend("cab"), _die_cut("cab"), inserted) is None


def test_other_labels_by_the_measured_distance():
    from tavletta.backends import get_backend
    from tavletta.job import OtherLabels, other_labels

    cab = get_backend("cab")
    label = _die_cut("cab")
    assert other_labels(cab, label, None, {}) is None  # nothing reported
    assert other_labels(cab, label, _info(), {}) is None  # not synchronised
    assert other_labels(cab, label, _info(pitch_mm=28.9), {}) is None  # within the tolerance
    assert other_labels(cab, label, _info(pitch_mm=20.0), {}) == OtherLabels(
        (50, 25), 3.0, 28.0, None, 20.0, calibrate=False
    )


def test_other_labels_by_their_size_first():
    from tavletta.backends import get_backend
    from tavletta.job import other_labels

    ql = get_backend("brother_ql_diecut")
    label = _die_cut("brother_ql_diecut", 62, 29)
    other = other_labels(ql, label, _info(label_mm=(29, 90), pitch_mm=93), {})
    assert other is not None
    assert (other.loaded_mm, other.measured_mm) == ((29, 90), None)
    label.set_media_size(29, 90)
    label.gap_mm = 3.0
    assert other_labels(ql, label, _info(label_mm=(29, 90), pitch_mm=93), {}) is None


def test_fit_loaded_by_the_distance():
    """The height along the feed from the distance, the gap kept; where
    that is no label, the gap from it, the height kept; else nothing."""
    from tavletta.backends import get_backend
    from tavletta.job import LoadedFit, fit_loaded, other_labels

    cab = get_backend("cab")
    label = _die_cut("cab")  # 50 × 25 mm, 3 mm gap

    def fit(pitch, gap=3.0):
        label.gap_mm = gap
        return fit_loaded(cab, label, other_labels(cab, label, _info(pitch_mm=pitch), {}))

    assert fit(52.8) == LoadedFit((50, 49.8), 3.0)
    assert fit(20.0) == LoadedFit((50, 17.0), 3.0)
    assert fit(6.0) is None  # 3 mm of label, and less than the label's height
    assert fit(28.0, gap=24.0) == LoadedFit((50, 25), 3.0)  # 4 mm of label: the gap
    assert fit(1100.0) is None  # longer than any label


def test_fit_loaded_by_the_size_reported():
    from tavletta.backends import get_backend
    from tavletta.job import LoadedFit, fit_loaded, other_labels

    ql = get_backend("brother_ql_diecut")
    label = _die_cut("brother_ql_diecut", 62, 29)
    other = other_labels(ql, label, _info(label_mm=(29, 90), pitch_mm=93), {})
    assert fit_loaded(ql, label, other) == LoadedFit((29, 90), 3.0)
    # the size is the label's, the distance not: the gap differs
    label.set_media_size(29, 90)
    label.gap_mm = 8.0
    other = other_labels(ql, label, _info(label_mm=(29, 90), pitch_mm=93), {})
    assert other is not None and other.size_reported
    assert fit_loaded(ql, label, other) == LoadedFit((29, 90), 3.0)
    # wider than the printer takes
    other = other_labels(ql, label, _info(label_mm=(200, 90), pitch_mm=93), {})
    assert fit_loaded(ql, label, other) is None


@pytest.mark.parametrize(
    ("media", "reported", "warned"),
    [
        (None, "gap", True),  # as set on the printer
        ("gap", "gap", True),
        ("mark", "gap", False),  # sensed otherwise than the printer reports
        ("continuous", "gap", False),  # a continuous job senses no labels at all
    ],
)
def test_other_labels_only_as_the_job_senses_them(media, reported, warned):
    from tavletta.backends import get_backend
    from tavletta.job import other_labels

    zpl = get_backend("zpl")
    info = _info(pitch_mm=20.0, media_type=reported)
    chosen = {"media": media} if media else {}
    other = other_labels(zpl, _die_cut("zpl"), info, chosen)
    assert (other is not None) == warned
    if other:
        assert other.calibrate  # a ZPL printer reports the distance it measured last


def test_no_other_labels_on_tape_and_page_printers():
    from tavletta.backends import get_backend
    from tavletta.job import other_labels

    info = _info(pitch_mm=20.0, label_mm=(10, 10))
    assert other_labels(FakeMono(), Label(printer="fake-mono", tape_mm=12), info, {}) is None
    assert other_labels(get_backend("system"), _die_cut("system"), info, {}) is None


def test_labels_reported_tells_whether_an_answer_is_of_the_loaded_labels():
    from tavletta.backends import get_backend
    from tavletta.job import labels_reported

    zpl = get_backend("zpl")
    assert labels_reported(zpl, _info(pitch_mm=20.0, media_type="gap"), {})
    assert labels_reported(get_backend("brother_ql_diecut"), _info(label_mm=(29, 90)), {})
    busy = _info(media_type="gap")  # busy, or not synchronised: no distance
    assert not labels_reported(zpl, busy, {})
    # a job that senses no labels: the answer says there is nothing to compare
    assert labels_reported(zpl, busy, {"media": "continuous"})


def test_the_text_of_other_labels_needs_a_difference():
    from tavletta.job import OtherLabels
    from tavletta.render import RenderWarning
    from tavletta.texts import OTHER_LABELS, other_labels_text, warning_text
    from tavletta.units import unit_for

    with pytest.raises(ValueError, match="neither a size nor a distance"):
        other_labels_text(OtherLabels((50, 25), 3.0, 28.0, None, None), unit_for("mm"))
    with pytest.raises(TypeError, match="without OtherLabels"):
        warning_text(RenderWarning(OTHER_LABELS, {"other": None, "units": "mm"}))


def test_a_busy_answer_is_no_sign_of_another_sensing():
    """A busy Zebra answers without a media type: for a job set to gap
    labels that is not another sensing, the answer tells nothing."""
    from tavletta.backends import get_backend
    from tavletta.job import labels_reported

    busy = _info()
    assert not labels_reported(get_backend("zpl"), busy, {"media": "gap"})
    assert labels_reported(get_backend("zpl"), _info(media_type="mark"), {"media": "gap"})


@pytest.mark.parametrize(
    ("printer", "tape"),
    [
        ("vc500w", 25),  # a raster taller than the tape
        ("vc500w", 24),  # a width the printer has no tape of
        ("ptouch", 24),  # a print head narrower than the tape: the whole tape around it
        ("ptouch", 12),
        ("brother_ql", 62),
        ("zpl", 50),
    ],
)
def test_the_previews_row_of_the_labels_top_edge(printer, tape):
    """Rendered.boxes are from the label's top edge; the preview's image
    has it at preview_top(): an element's ink lies where its box says."""
    from tavletta.backends import get_backend
    from tavletta.job import preview_image, preview_top
    from tavletta.render import px_to_mm

    label = Label(
        printer=printer,
        tape_mm=tape,
        layout="free",
        auto_length=False,
        length_mm=40,
        elements=[TextElement(text="Hx", size_pt=20, x_mm=4, y_mm=3)],
    )
    rendered, image, dpi = preview_image(get_backend(printer), label, PrintOptions())
    top = preview_top(rendered, image, label.tape_mm, dpi)
    ink = image.convert("L").point(lambda v: 255 if v < 128 else 0).getbbox()  # as ink_box()
    assert px_to_mm(ink[1] - top, dpi) == pytest.approx(rendered.boxes[0][1], abs=0.01)
    assert px_to_mm(ink[0], dpi) == pytest.approx(rendered.boxes[0][0], abs=0.01)

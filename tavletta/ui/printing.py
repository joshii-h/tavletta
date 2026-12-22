"""From the Print button to the result: what is asked in which order, what
is printed, progress and outcome (the dialog itself: ui/print_dialog.py)."""

from __future__ import annotations

import copy
import threading
from collections.abc import Callable, Sequence
from dataclasses import replace
from datetime import datetime
from functools import partial
from typing import TYPE_CHECKING

from gi.repository import GLib, Gtk

from tavletta.backends.base import (
    CodeTooLarge,
    PrinterError,
    PrintOptions,
    PrintResult,
    Progress,
)
from tavletta.i18n import _, isolate
from tavletta.job import Job, LoadedFit, OtherLabels, PrepareFailed, fit_loaded
from tavletta.merge import MergeError
from tavletta.serial import (
    Series,
    SeriesError,
    SeriesProgress,
    SeriesResult,
    UnprintableRows,
    print_series,
    row_span,
)
from tavletta.sheets.layout import MAX_LABELS, SheetJob, first_positions
from tavletta.texts import (
    data_error_text,
    error_details,
    other_labels_text,
    printed_remark,
    printed_text,
    printer_error_text,
    series_stop_text,
    stage_text,
    too_many_labels_text,
    unprintable_rows_text,
    warning_text,
)
from tavletta.ui.print_dialog import PrintChoices, PrintDialog
from tavletta.ui.sheets import numbers_text
from tavletta.variables import Values

if TYPE_CHECKING:
    from tavletta.ui.window import Window

# render warnings about codes that may not scan, or do not fit
CODE_WARNINGS = ("code_too_big", "code_quiet", "code_thin")


REFUSED_CODES = frozenset({"code128_long"})


class PrintFlow:
    """From the Print button to the result: checks, dialog, job, progress."""

    def __init__(self, window: Window):
        self.window = window
        self.busy = False
        self._printing = -1  # the document printed (Document.number)
        self._stop = threading.Event()  # serial labels: stop after the current one
        # the thread of the job running or run last (a test waits for it)
        self.thread: threading.Thread | None = None

    @property
    def mode(self) -> str:
        """The print mode of the last print (what the preview shows)."""
        return self.window.printer_settings.mode(self.window.printer.info)

    # --- checks ----------------------------------------------------------------

    def on_print(self, *_args) -> None:
        window = self.window
        if self.busy:
            return
        # an edit not rendered yet, or the first render still running: the
        # dialog shows (and the check uses) the label as it is now
        window.renderer.render_if_stale()
        if not window.renderer.rendered:  # the render failed: its message is shown
            return
        if problem := self._refusal():
            window.toast(problem)
            return
        if tape := window.printer.other_tape():
            self._wrong_cassette_dialog(tape)
        elif other := window.printer.other_labels():
            self._other_labels_dialog(other)
        else:
            self._resolution_first()

    def _refusal(self) -> str | None:
        """Why the label cannot be printed at all, if it cannot."""
        window = self.window
        if not window.label.elements and not window.label.background_image:
            return _("The label is empty")
        if window.label.sheet and not window.document.sheet:
            return _("This label sheet is unknown to this version – choose another one")
        if problem := self._data_problem():
            return problem
        # a code no scanner could read, refused as for serial labels, the
        # command line and the print server
        rendered = window.renderer.rendered
        assert rendered is not None
        refused = [w for w in rendered.warnings if w.key in REFUSED_CODES]
        return warning_text(refused[0]) if refused else None

    def _data_problem(self) -> str | None:
        """Why a linked data file cannot be printed from: a label with its
        placeholders unfilled is never what was wanted."""
        data = self.window.data
        if data.path is None or data.active:
            return None
        if data.state == "loading":
            return _("The data file is still being read. Try again in a moment.")
        if data.state == "unread":
            return data.status()
        error = data.error or MergeError("empty", "no data rows")
        return data_error_text(error, data.path.name)

    def _warn(self, heading: str, body: str, then: Callable[[], None]) -> None:
        self.window.confirm(heading, body, "print", _("Print anyway"), then)

    def _wrong_cassette_dialog(self, inserted_mm: float) -> None:
        unit, label = self.window.unit, self.window.label
        if self.window.backend.capabilities.media == "roll":
            self._warn(
                _("Wrong roll"),
                _(
                    "The label is designed for a %(label)s roll, but a %(tape)s roll is "
                    "loaded. The label would be scaled to the roll."
                )
                % {
                    "label": isolate(unit.tape_name(label.tape_mm)),
                    "tape": isolate(unit.tape_name(inserted_mm)),
                },
                self.dialog,
            )
            return
        self._warn(
            _("Wrong cassette"),
            _(
                "The label is designed for %(label)s tape, but a %(tape)s cassette is "
                "inserted. The printer would scale it to the tape."
            )
            % {
                "label": isolate(unit.tape_name(label.tape_mm)),
                "tape": isolate(unit.tape_name(inserted_mm)),
            },
            self.dialog,
        )

    def _other_labels_dialog(self, other: OtherLabels) -> None:
        """Print anyway, or, where the loaded labels make a label the model
        allows (job.fit_loaded()), take them over and print not yet."""
        window = self.window
        heading, body = _("Different labels loaded"), other_labels_text(other, window.unit)
        fit = fit_loaded(window.backend, window.label, other)
        if fit is None:
            self._warn(heading, body, self._resolution_first)
            return

        def answered(answer: str) -> None:
            if answer == "print":
                self._resolution_first()
            elif answer == "adapt":
                self.use_loaded(fit)

        answers = {"cancel": _("Cancel"), "print": _("Print anyway")}
        answers["adapt"] = _("Use loaded labels")
        window.alert(heading, body, answers, answered, "adapt", "print", default="adapt")

    def _resolution_first(self) -> None:
        """A resolution set that is not the one the printer reports: ask
        first, then the print dialog."""
        if warning := self.window.printer.other_resolution():
            self._warn(_("Different resolution"), warning_text(warning), self.dialog)
        else:
            self.dialog()

    def use_loaded(self, fit: LoadedFit) -> None:
        """The label's size and gap set to the loaded labels', one step of
        undo; not printed: the preview shows it to be checked first, with a
        warning if elements now reach beyond the label."""
        window = self.window
        window.label.set_media_size(*fit.size_mm)
        window.label.gap_mm = fit.gap_mm
        window.document.changed(rows=True)
        window.renderer.render_if_stale()
        rendered = window.renderer.rendered
        if rendered and any(w.key == "outside_label" for w in rendered.warnings):
            text = _("Label adapted to the loaded labels. Some elements reach beyond its edge.")
        else:
            text = _("Label adapted to the loaded labels")
        window.offer_undo(text)

    # --- print dialog ------------------------------------------------------------

    def choices(self) -> PrintChoices:
        """What the print dialog starts with: as last printed. On a label
        sheet as many labels as positions are chosen, with a data file all
        its rows (and one copy of each)."""
        window = self.window
        settings, info, data = window.printer_settings, window.printer.info, window.data
        copies = 1
        sheet, choice = window.document.sheet, window.label.sheet
        if sheet and choice and not data.active:
            copies = len(first_positions(sheet, choice.positions))
        return PrintChoices(
            copies=copies,
            cut=settings.cut(info),
            mode=self.mode,
            quality=settings.quality(info),
            chain=settings.extra_switch("chain", info),
            high_res=settings.extra_switch("high_res", info),
            feed_mm=settings.feed_mm(info),
            outlines=bool(settings.get("outlines", False)),
            last_row=len(data.rows),
        )

    def dialog(self) -> None:
        if self.window.renderer.rendered is not None:
            PrintDialog(self.window, self.choices(), self._chosen)

    def _chosen(self, choices: PrintChoices) -> None:
        """Print was chosen in the dialog: ask what is still to be asked,
        then print."""
        window = self.window
        settings = window.printer_settings
        chosen = choices.settings()
        settings.update(**{k: v for k, v in chosen.items() if k != "quality" or v})
        options = settings.options(
            window.printer.info,
            choices.copies,
            window.label.gap_mm,
            # the code check renders for this printer (what it reported,
            # by its address), as the preview does (renderer.options)
            host=window.printer.host or "",
            **chosen,
        )
        job = choices.sheet_job(window.document)
        if window.data.active:
            indexes = row_span(choices.first_row, choices.last_row, len(window.data.rows))
            if job:  # a position for each label of each row
                job = replace(job, count=len(indexes) * options.copies)
                if job.count > MAX_LABELS:  # one job of sheets takes no more
                    window.toast(too_many_labels_text(MAX_LABELS))
                    return
            start = partial(self.start_series, options, indexes)
        else:
            start = partial(self.start, options)
        self._codes_first(options, lambda: self._margins_first(job, start))

    def _codes_first(self, options: PrintOptions, then) -> None:
        """Codes that may not scan at the resolution of this print (the
        dialog's quality or high resolution may differ from the preview's:
        rendered anew for its options): ask first; a code that does not fit:
        say so, nothing is printed; so is a page too large for the
        printer's resolution (PageTooLarge, before anything is drawn)."""
        try:
            rendered = self.window.renderer.render_for(options)
        except PrinterError as e:
            self.failed(e, printer_error_text(e, self.window.unit))
            return
        warnings = [w for w in rendered.warnings if w.key in CODE_WARNINGS]
        too_big = [w for w in warnings if w.key == "code_too_big"]
        if too_big:
            error = CodeTooLarge("element %s" % too_big[0].params.get("n"), **too_big[0].params)
            self.failed(error, printer_error_text(error, self.window.unit))
            return
        if not warnings:
            then()
            return
        self.window.confirm(
            _("Codes may not scan"),
            "\n".join(warning_text(w) for w in warnings),
            "print",
            _("Print anyway"),
            then,
        )

    def _margins_first(self, job: SheetJob | None, start: Callable[..., None]) -> None:
        """Labels on a sheet whose content reaches into the printer's
        margins: ask first. start(job): print (a single label: start())."""
        window = self.window
        if job is None:
            start()
            return
        window.printer_settings.update(outlines=job.outlines)
        cut = window.printer.positions_in_margins({p for page in job.slots() for p in page})
        if not cut:
            start(job)
            return
        window.confirm(
            _("Labels in the printer's margin"),
            _(
                "The printer cannot print near the edges of the paper. The content of "
                "labels %(positions)s reaches into that margin and would be cut off. "
                "Increase the safety margin, or leave these positions out."
            )
            % {"positions": numbers_text(cut)},
            "print",
            _("Print anyway"),
            lambda: start(job),
        )

    # --- job ----------------------------------------------------------------------

    def _launch(self, prepare: Callable[[str], Callable[[], None]]) -> None:
        """Print in a thread of its own, the interface switched to printing;
        only a hint if there is no printer yet. prepare(printer address)
        copies what the job needs and returns the thread's work. If it
        fails, or the thread does not start, the print has failed: a window
        that stayed busy could not even be closed."""
        window = self.window
        host = window.printer.host
        if not host:
            window.toast(_("No printer yet – search for one or enter its address"))
            return
        self.busy = True
        window.print_button.set_sensitive(False)
        window.print_button.set_label(_("Printing…"))
        self._printing = window.document.number  # the counter moves on in this label only
        try:
            window.document.sync_counter()  # the command line may have printed from the file
            thread = threading.Thread(target=prepare(host), name="tavletta-print", daemon=True)
            thread.start()
        except Exception as e:  # noqa: BLE001 - a bug, or no more threads: offer a report
            self.done(e, _("The label cannot be prepared for printing."))
        else:
            self.thread = thread

    def start(self, options: PrintOptions, sheet: SheetJob | None = None) -> None:
        self._launch(lambda host: self._label_work(host, options, sheet))

    def _label_work(
        self, host: str, options: PrintOptions, sheet: SheetJob | None
    ) -> Callable[[], None]:
        window = self.window
        job = Job(
            window.backend,
            copy.deepcopy(window.label),
            options,
            window.printer_settings.safe_mm,
            sheet=sheet,
        )
        prepare_failed = _("The label cannot be prepared for printing.")

        def progress(event: Progress):
            GLib.idle_add(self.progress, event)

        def work():
            # rendering a long label takes a moment: not in the main loop
            try:
                result = job.run(host, progress)
            except PrepareFailed as e:
                cause = e.__cause__ or e
                # a code that does not fit: its own message
                message = None if isinstance(cause, PrinterError) else prepare_failed
                GLib.idle_add(self.done, cause, message, job)
            except Exception as e:  # noqa: BLE001
                GLib.idle_add(self.done, e, None, job)
            else:
                GLib.idle_add(self.done, None, None, job, result)

        return work

    def start_series(
        self, options: PrintOptions, indexes: Sequence[int], sheet: SheetJob | None = None
    ) -> None:
        """One label per row in `indexes`; a Stop button in the banner ends
        the series after the label being printed (a cab printer: after the
        job being printed, "labels_per_job"). On label sheets (`sheet`) one
        job of sheets, each position a label: it cannot be stopped."""
        window = self.window
        # the file may have been read again, with fewer rows, since the dialog
        indexes = [index for index in indexes if 0 <= index < len(window.data.rows)]
        if not indexes:
            window.toast(_("No rows to print"))
            return
        self._launch(lambda host: self._series_work(host, options, indexes, sheet))

    def _series_work(
        self, host: str, options: PrintOptions, indexes: Sequence[int], sheet: SheetJob | None
    ) -> Callable[[], None]:
        window = self.window
        backend = window.backend
        label = copy.deepcopy(window.label)
        series = Series(
            label,
            window.data.rows,
            indexes,
            options,
            window.printer_settings.safe_mm,
            Values.for_label(label, datetime.now(), options.copies),
            sheet,
        )
        self._stop.clear()
        window.banner.set_title(GLib.markup_escape_text(_("Printing serial labels")))
        window.banner.set_button_label(None if sheet else _("Stop"))
        window.banner.set_revealed(True)

        def progress(event: SeriesProgress):
            GLib.idle_add(self.series_progress, event)

        def work():
            try:
                outcome = print_series(backend, host, series, progress, self._stop)
            except UnprintableRows as e:
                GLib.idle_add(self.series_refused, e, options, series.indexes, series.sheet)
                return
            except SeriesError as e:
                GLib.idle_add(self.series_failed, e)
                return
            except Exception as e:  # noqa: BLE001 - a bug: end the job, offer a report
                GLib.idle_add(self.done, e)
                return
            GLib.idle_add(self.series_done, outcome, options)

        return work

    def stop(self) -> None:
        """Stop a series after the labels already sent to the printer."""
        if not self.busy:
            return
        self._stop.set()
        banner = self.window.banner
        banner.set_title(
            GLib.markup_escape_text(_("Stopping after the labels already sent to the printer…"))
        )
        banner.set_button_label(None)

    def series_progress(self, event: SeriesProgress) -> bool:
        if self.busy:
            window = self.window
            window.print_button.set_label(
                _("Printing %(n)d/%(total)d…") % {"n": event.label, "total": event.labels}
            )
            if not self._stop.is_set():
                text = stage_text(event.event.stage) or _("Printing serial labels")
                window.banner.set_title(GLib.markup_escape_text(text))
        return False

    def series_refused(
        self,
        error: UnprintableRows,
        options: PrintOptions,
        indexes: Sequence[int],
        sheet: SheetJob | None = None,
    ) -> bool:
        """Codes of some rows cannot be drawn: nothing printed yet. Print the
        other rows (on the same label sheet, if any), or correct the data
        file first."""
        self._finish()
        bad = set(error.rows)
        body = unprintable_rows_text(error.rows, "\n\n")
        others = [index for index in indexes if index + 1 not in bad]
        answers = {"cancel": _("Cancel")}
        if others:
            answers["skip"] = _("Print without these rows")

        def answered(answer: str) -> None:
            if answer == "skip":
                self.start_series(options, others, sheet)

        heading, suggested = _("Rows that cannot be printed"), "skip" if others else ""
        self.window.alert(heading, body, answers, answered, suggested)
        return False

    def _count_series(self, outcome: SeriesResult) -> None:
        """The numbers of the labels printed are used up, also on failure."""
        if outcome.counter is not None and outcome.labels:
            self._use_up(outcome.counter)

    def _use_up(self, counter: int) -> None:
        """The counter after a print, in the label printed (undone or edited
        meanwhile or not), not in one opened while printing."""
        if self.window.document.number == self._printing:
            self.window.document.set_counter_next(counter)

    def series_done(self, outcome: SeriesResult, options: PrintOptions) -> bool:
        self._finish()
        self._count_series(outcome)
        if not outcome.printed:  # nothing to print: print_series() was given no rows
            return False
        first, last = outcome.printed[0], outcome.printed[-1]
        remark = printed_remark(options, outcome.result)  # queued, not confirmed, other mode
        if outcome.stopped:  # with what became of the rows printed, if anything
            text = _("Stopped after row %(row)d") % {"row": last}
            text = " · ".join((text, remark)) if remark else text
        elif remark:
            text = remark
        elif first == last:
            text = _("Printed row %(row)d") % {"row": first}
        else:
            text = _("Printed rows %(first)d to %(last)d") % {"first": first, "last": last}
        self.window.toast(text)
        return False

    def series_failed(self, error: SeriesError) -> bool:
        self._finish()
        self._count_series(error.outcome)
        if error.preparing and not isinstance(error.error, PrinterError):
            message = _("The label cannot be prepared for printing.")
        else:  # also a code too large for the printer (CodeTooLarge)
            message = printer_error_text(error.error, self.window.unit)
        where = series_stop_text(error.row, error.copies_printed, error.position, error.uncertain)
        self.failed(error.error, message + "\n\n" + where)
        return False

    def progress(self, event: Progress) -> bool:
        if self.busy:
            window = self.window
            window.print_button.set_label(
                _("Printing %(n)d/%(total)d…") % {"n": event.copy, "total": event.copies}
            )
            text = stage_text(event.stage)
            window.banner.set_title(GLib.markup_escape_text(text or ""))
            window.banner.set_revealed(text is not None)
        return False

    def done(
        self,
        error: Exception | None,
        message: str | None = None,
        job: Job | None = None,
        result: PrintResult | None = None,
    ) -> bool:
        window = self.window
        self._finish()
        counter = job.next_counter() if job and job.printed else None
        if counter is not None:  # the printed numbers are used up, also on failure
            self._use_up(counter)
        if error:
            self.failed(error, message or printer_error_text(error, window.unit))
        else:
            window.toast(printed_text(job.options if job else None, result))
        return False

    def _finish(self) -> None:
        """The interface back from printing; the printer's state afresh."""
        window = self.window
        self.busy = False
        window.print_button.set_sensitive(True)
        window.print_button.set_label(_("Print"))
        window.banner.set_revealed(False)
        window.banner.set_button_label(None)
        window.printer.refresh()

    def failed(self, error: Exception, message: str) -> None:
        """A dialog: what happened and what to do, the original text on request."""
        details = getattr(error, "details", "") or error_details(error)
        expander = Gtk.Expander(label=_("Details"))
        expander.set_child(Gtk.Label(label=details, wrap=True, selectable=True, xalign=0))

        def answered(answer: str) -> None:
            if answer == "report":
                self.window.report_problem(message + "\n\n" + details)

        answers = {"report": _("Report"), "close": _("Close")}
        heading = _("Printing failed")
        self.window.alert(heading, message, answers, answered, default="close", child=expander)

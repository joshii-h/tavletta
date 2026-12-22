"""What the preview shows: the label rendered as the next print would be, in
a thread of its own, soon after each change (PreviewRenderer). The editor
on the preview's canvas, the print flow and the export ask it for renders."""

from __future__ import annotations

import copy
import os
import threading
from collections.abc import Callable
from datetime import datetime
from typing import TYPE_CHECKING, NamedTuple

from gi.repository import GLib
from PIL import Image

from tavletta.backends.base import PrintOptions
from tavletta.i18n import _
from tavletta.job import PREVIEW_MAX_DPI, PREVIEW_MAX_PIXELS, preview_image, preview_top
from tavletta.model import element_id
from tavletta.render import Rendered
from tavletta.serial import unknown_columns
from tavletta.shipping.source import clear_caches, drop_stale_documents, drop_thread_documents
from tavletta.texts import error_details, unknown_columns_text, warnings_text
from tavletta.ui.sheets import margins_note
from tavletta.variables import Values, expand_label

if TYPE_CHECKING:
    from tavletta.ui.window import Window


class PreviewRenderer:
    """The renders of the window's document for its preview."""

    def __init__(self, window: Window):
        self.window, self.document, self.view = window, window.document, window.preview
        self.rendered: Rendered | None = None
        # the elements the preview shows, by identity (model.element_id): the
        # render's boxes are theirs (the preview's editor)
        self.rendered_ids: tuple[int, ...] = ()
        # the resolution of the render the preview shows: its code
        # warnings hold for that one
        self.rendered_dpi: float | None = None
        # what the preview was rendered for: (resolution, Raster: tape,
        # print head, reductions), see geometry()
        self.rendered_geometry: tuple | None = None
        # told of each render shown (its generation), or that it failed
        self.on_shown: list[Callable[[int], None]] = []
        self._source = 0  # the timer of a render scheduled
        # each render request counts up; one done shows if it is newer than
        # what the preview shows and than _floor (a label, printer
        # model or window that is gone)
        self._generation = 0
        self._shown_generation = -1  # the generation the preview shows
        self._floor = 0
        self._closed = False
        self.worker = PreviewWorker(self.show)
        self._error: str | None = None
        # random variables ({=uuid}, {=id}) keep their preview value while editing
        self._random = os.urandom(64)
        # {=copies} in the preview: the number in the print dialog while it is open
        self.planned_copies = 1
        self.document.on_change.append(lambda _change: self.schedule())

    def size_text(self, length_mm: float | None = None) -> str:
        """ "50 × 25 mm" for the status line and the print dialog."""
        if self.window.backend.capabilities.continuous:
            length = self.document.label.length_mm if length_mm is None else length_mm
            return self.window.unit.label_size(self.document.label.tape_mm, length)
        return self.window.unit.size(*self.document.label.media_size())

    # --- what the next print would be ------------------------------------------------

    def options(self) -> PrintOptions:
        """The options the next print would have, as far as the render
        depends on them (mode, quality, high resolution, the printer's own
        settings and what it reported)."""
        return self.window.printer_settings.options(
            self.window.printer.info, host=self.window.printer.host or ""
        )

    def print_dpi(self) -> float:
        """The resolution the label is printed at (Backend.render_dpi): the
        model's, what the printer settings choose (a ZPL printer at 300
        dpi, a QL at 600 dpi in high quality, a P-touch at high resolution)
        or what a page printer reported; for the preview and the export at
        most PREVIEW_MAX_DPI (an A4 page at 1200 dpi would be 140
        megapixels, rendered on every keystroke), a page only as fine as
        it fits (Backend.label_dpi)."""
        return self.window.backend.label_dpi(
            self.document.label, self.options(), PREVIEW_MAX_DPI, PREVIEW_MAX_PIXELS
        )

    def image(self) -> tuple[Rendered, Image.Image]:
        """The label rendered for the current printer model and safety margin,
        at the resolution it is printed at (codes and thin lines differ),
        and the image of it as the printer would print it (preview, export)."""
        done = self._work()()
        return done.rendered, done.image

    def _work(self) -> Callable[[], PreviewResult]:
        """What a render needs, copied from the window now (the label filled
        in, the options, the sheet, what the backend's capabilities say),
        and a function that renders it from those copies alone: it runs in
        the preview's thread while the label is edited further."""
        backend = self.window.backend
        # the window's elements, by identity: filling in the variables makes
        # new elements of those it fills (their boxes are the window's)
        ids = tuple(element_id(e) for e in self.document.label.elements)
        label, warnings = expand_label(self.document.label, self.values(), self.window.data.row)
        label = copy.deepcopy(label)  # the window's elements change while it renders
        options = copy.deepcopy(self.options())
        self.rendered_geometry = self.geometry()
        safe_mm, choice = self.window.printer_settings.safe_mm, self.document.label.sheet
        sheet = self.document.sheet if choice else None  # round labels and CDs: their shape
        rotated = bool(choice and choice.rotated)

        def work() -> PreviewResult:
            rendered, image, dpi = preview_image(backend, label, options, safe_mm, sheet, rotated)
            rendered.warnings[:0] = warnings
            top = preview_top(rendered, image, label.tape_mm, dpi)
            return PreviewResult(rendered, image, label.tape_mm, dpi, ids, top)

        return work

    def geometry(self) -> tuple:
        """What a render for the next print depends on besides the label:
        the resolution and the raster (the tape or print area in pixels,
        the head's reductions), from the printer as last asked."""
        return self._geometry_for(self.options(), PREVIEW_MAX_PIXELS)

    def _geometry_for(self, options: PrintOptions, max_pixels: float | None) -> tuple:
        dpi = self.window.backend.label_dpi(
            self.document.label, options, PREVIEW_MAX_DPI, max_pixels
        )
        return dpi, self.window.backend.label_raster(self.document.label, options)

    def render_for(self, options: PrintOptions) -> Rendered:
        """The label (the next print's values) rendered for these options,
        for the print's code check: at the resolution it is printed at (at
        most PREVIEW_MAX_DPI, a page in full; one too large for the printer
        raises PageTooLarge before anything is drawn). The preview's render
        when it is current and was made for the same resolution and raster;
        the print dialog's choices of quality or high resolution, or a page
        the preview draws coarser, render anew."""
        shown = self.rendered if self.current else None
        if shown is not None and self._geometry_for(options, None) == self.rendered_geometry:
            return shown
        label, warnings = expand_label(self.document.label, self.values(), self.window.data.row)
        rendered = self.window.backend.render_label(
            label, options, self.window.printer_settings.safe_mm, PREVIEW_MAX_DPI, bleed=False
        )
        rendered.warnings[:0] = warnings
        return rendered

    def plan_copies(self, copies: int) -> None:
        """{=copies} in the preview: as many as the print dialog would print."""
        if copies != self.planned_copies:
            self.planned_copies = copies
            self.schedule()

    def values(self) -> Values:
        """The variables as the next print fills them in: now, the next counter."""
        return Values.for_label(
            self.document.label,
            datetime.now(),
            self.planned_copies,
            random=lambda n: self._random[:n],
        )

    def schedule(self) -> None:
        """A render soon (edits come in bursts); a render still running for
        the label before this edit is shown when it is done (the preview
        stays live while typing goes on), the one for the edit follows."""
        if self._closed:
            return
        self._generation += 1
        self.cancel()
        self._source = GLib.timeout_add(120, self.render)

    def cancel(self) -> None:
        """A render scheduled but not started does not start."""
        if self._source:
            GLib.source_remove(self._source)
            self._source = 0

    def drop_older(self) -> None:
        """No render asked for so far is shown any more (another printer
        model, another label)."""
        self._floor = self._generation

    def forget(self) -> None:
        """Another label: no render of the one before is shown, its decoded
        documents go, the preview thread's own too."""
        self.drop_older()
        clear_caches()
        self.worker.drop_documents()

    def close(self) -> None:
        """The window closes: a render still running is not shown, none
        starts any more, and the thread ends after the render it is in."""
        self._closed = True
        self._generation += 1
        self.cancel()
        self.worker.close()

    @property
    def generation(self) -> int:
        """The latest render asked for: a render shown with a greater one
        was made after it."""
        return self._generation

    @property
    def pending(self) -> bool:
        """A render is scheduled (debounced) but not started yet."""
        return bool(self._source)

    @property
    def current(self) -> bool:
        """The preview (and `rendered`) shows the label as it is now."""
        return self.rendered is not None and self._shown_generation == self._generation

    def render_if_stale(self) -> None:
        """The preview rendered here and now if an edit or a render is still
        pending (the print dialog shows the length of what it prints)."""
        if not self.current:
            self.cancel()
            self.render(wait=True)

    def render(self, wait: bool = False) -> bool:
        """Render the preview in the preview's thread (a large label at 600
        dpi takes a while; the window stays responsive), shown when it is
        done unless a newer one is shown already; `wait`: here and now."""
        self._source = 0
        if self._closed:
            return False
        self._generation += 1
        generation = self._generation
        try:
            work = self._work()
        except Exception as e:  # noqa: BLE001 - keep the app usable, offer a report
            self._shown_generation = generation  # no older render replaces the message
            self._render_failed(e)
            return False
        if wait:
            self.show(generation, *_run(work))
        else:
            self.worker.submit(generation, work)
        return False

    def show(self, generation: int, result, error: BaseException | None) -> bool:
        """A render done: shown if it is newer than what the preview shows.
        One overtaken by an edit is shown too, so that the preview follows
        continuous typing on a slow label; its failure is not (the newer
        render that follows shows it, if it still fails)."""
        if self._closed or generation <= max(self._shown_generation, self._floor):
            return False
        if error is not None and generation != self._generation:
            return False
        self._shown_generation = generation
        if error is not None:
            self._render_failed(error)
            return False
        self.rendered, self.rendered_dpi = result.rendered, result.dpi
        self.rendered_ids = result.ids
        self._error = None
        self.view.show_image(
            result.image,
            result.rendered.length_mm,
            result.tape_mm,
            self._status_text(self.rendered),
            (result.dpi, result.top_px),
        )
        self._tell(generation)
        return False

    def _tell(self, generation: int) -> None:
        for tell in self.on_shown:
            tell(generation)

    def _status_text(self, rendered: Rendered) -> str:
        parts = [self.size_text(rendered.length_mm)]
        if rendered.overflow:
            parts.append(_("content scaled down to fit"))
        parts.extend(self._limit_texts(rendered))
        if rendered.warnings:
            parts.append(_("Problem: %s") % warnings_text(rendered.warnings))
        data = self.window.data
        if unknown := unknown_columns(self.document.label, data.columns) if data.active else []:
            parts.append(unknown_columns_text(unknown))
        return " · ".join(parts) + self._sheet_status()

    def _sheet_status(self) -> str:
        """ " · Avery L7160", and the labels the printer's margins cut off."""
        if not self.document.label.sheet:
            return ""
        cut = self.window.printer.positions_in_margins()
        return " · " + self.document.label.sheet.id + (" · " + margins_note(cut) if cut else "")

    def _limit_texts(self, rendered: Rendered) -> list[str]:
        """What exceeds the printer's limits."""
        caps = self.window.backend.capabilities
        texts = []
        if caps.max_length_mm and caps.too_long(rendered.length_mm):
            limit = self.window.unit.format(caps.max_length_mm)
            texts.append(_("Too long for this printer: at most %s") % limit)
        width = self.document.label.media_size()[0]
        if not caps.continuous and caps.max_width_mm and caps.too_wide(width):
            limit = self.window.unit.format(caps.max_width_mm)
            texts.append(_("Too wide for this printer: at most %s") % limit)
        return texts

    def _render_failed(self, error: BaseException) -> None:
        self.rendered = None
        message = _("The preview cannot be drawn")
        self.view.clear(message)
        self._tell(self._generation)
        details = error_details(error)
        if details != self._error:  # once, not on every keystroke
            self._error = details
            self.window.error(message, details)


class PreviewResult(NamedTuple):
    """A render for the preview: what it shows (the image, the tape and the
    resolution it was made for, not the label's of now)."""

    rendered: Rendered
    image: Image.Image
    tape_mm: float
    dpi: float
    ids: tuple[int, ...] = ()  # its elements' identities (model.element_id)
    top_px: int = 0  # the image's row of the label's top edge (job.preview_top)


def _run(work: Callable[[], PreviewResult]) -> tuple:
    """(result, None), or (None, the exception): shown in the main loop."""
    try:
        return work(), None
    except Exception as e:  # noqa: BLE001 - shown in the main loop
        return None, e


class PreviewWorker:
    """One long-lived thread for a window's preview renders. It keeps what
    a thread builds once, Pango's font map and Poppler's documents (see
    shipping/source.py), from render to render, and takes only the latest
    request: one overtaken while another renders is dropped unstarted.
    done(generation, result, error) is called in the main loop. A request
    after stop(), or after the thread ended on a BaseException, starts a
    new thread (the one stopping ends after its render); after close()
    (the window is gone) none."""

    def __init__(self, done: Callable[..., bool]):
        self._done = done
        self._wake = threading.Condition()
        self._pending: tuple[int, Callable] | None = None
        self._stop = threading.Event()  # the current thread's
        self._drop = False  # drop_documents() asked: wake up for it
        self._closed = False
        self.thread: threading.Thread | None = None

    def submit(self, generation: int, work: Callable) -> None:
        with self._wake:
            if self._closed:
                return
            self._pending = (generation, work)  # the older request, if any, is dropped
            thread = self.thread
            if thread is None or not thread.is_alive() or self._stop.is_set():
                self._stop = threading.Event()
                self.thread = threading.Thread(
                    target=self._loop, args=(self._stop,), name="tavletta-preview", daemon=True
                )
                self.thread.start()
            self._wake.notify_all()

    def drop_documents(self) -> None:
        """The thread forgets the documents it decoded so far (the label
        before), after the render it is in, if any: not only at its next
        render, and also those that render opened after clear_caches()."""
        with self._wake:
            self._drop = True
            self._wake.notify_all()

    def stop(self, timeout: float = 5.0) -> None:
        """End the thread (after the render it is in, if any)."""
        with self._wake:
            self._stop.set()
            self._pending = None
            self._wake.notify_all()
        if self.thread is not None:
            self.thread.join(timeout)

    def close(self) -> None:
        """stop() for good: no request is taken any more."""
        with self._wake:
            self._closed = True
        self.stop(timeout=0)

    def _loop(self, stop: threading.Event) -> None:
        while True:
            with self._wake:
                while self._pending is None and not stop.is_set() and not self._drop:
                    self._wake.wait()
                if stop.is_set():
                    return
                drop, self._drop = self._drop, False
                request, self._pending = self._pending, None
            if drop:  # a new label: all of them, even one reopened meanwhile
                drop_thread_documents()
            drop_stale_documents()  # of the label before (clear_caches)
            if request is None:
                continue
            generation, work = request
            try:
                outcome = _run(work)
            except BaseException as e:  # noqa: BLE001 - SystemExit, …: the thread ends
                GLib.idle_add(self._done, generation, None, e)
                return
            GLib.idle_add(self._done, generation, *outcome)

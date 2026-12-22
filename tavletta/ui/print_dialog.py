"""The print dialog: how many labels, and how the printer prints them. What
is asked before and after it, and the job: ui/printing.py."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING

from gi.repository import Adw, Gtk

from tavletta.backends.base import ColorAdjust
from tavletta.i18n import _
from tavletta.sheets.layout import MAX_LABELS, SheetJob
from tavletta.texts import color_adjust_items, cut_items, extra_switches, mode_name, quality_name
from tavletta.ui.document import Document
from tavletta.ui.widgets import boxed_list, combo_row, length_row, spin_row

if TYPE_CHECKING:
    from tavletta.ui.window import Window


@dataclass(frozen=True)
class PrintChoices:
    """What the print dialog asks (density and label type are printer
    settings, in the printer group)."""

    cut: str
    mode: str
    quality: str  # "": the printer has no choice of it
    copies: int = 1  # on a label sheet the labels, or with rows those of each
    # None: the printer has no such extra (Capabilities.extras)
    chain: bool | None = None
    high_res: bool | None = None
    feed_mm: float | None = None
    outlines: bool = False  # label sheets
    first_row: int = 1  # serial labels: the rows of the data file
    last_row: int = 0

    def settings(self) -> dict[str, object]:
        """Those of the printer, by their names in its settings and in
        PrintOptions, without the extras it does not have."""
        names = ("cut", "mode", "quality", "chain", "high_res", "feed_mm")
        return {name: v for name in names if (v := getattr(self, name)) is not None}

    def sheet_job(self, document: Document) -> SheetJob | None:
        """The labels on the document's label sheet, if it has one."""
        sheet, choice = document.sheet, document.label.sheet
        if not sheet or not choice:
            return None
        return SheetJob(sheet, self.copies, tuple(choice.positions), choice.rotated, self.outlines)


class PrintDialog:
    """Asks for the choices, starting with these; then(choices) on Print."""

    def __init__(
        self, window: Window, choices: PrintChoices, then: Callable[[PrintChoices], None]
    ):
        self.window, self.choices, self.then = window, choices, then
        window.renderer.plan_copies(choices.copies)
        self.dialog = window.alert(
            _("Print serial labels") if window.data.active else _("Print label"),
            self._body(),
            {"cancel": _("Cancel"), "print": _("Print")},
            self._answered,
            suggested="print",
            default="print",
            child=boxed_list(self._rows()),
        )

    def _answered(self, answer: str) -> None:
        self.window.renderer.plan_copies(1)  # the preview shows a single label again
        if answer == "print":
            self.then(self.choices)

    def _choose(self, **changed) -> None:
        self.choices = replace(self.choices, **changed)

    def _set_copies(self, copies: int) -> None:
        self._choose(copies=copies)
        self.window.renderer.plan_copies(copies)

    def _on_print_mode(self, mode: str) -> None:
        self._choose(mode=mode)
        self.window.printer_settings.update(mode=mode)
        self.window.renderer.schedule()  # black and white shows grey

    def _sheet_rows(self) -> list[Gtk.Widget]:
        labels = spin_row(
            _("Labels"),
            self.choices.copies,
            1,
            MAX_LABELS,
            1,
            0,
            lambda v: self._on_labels(int(v)),
        )
        return [labels, self._outlines_row()]

    def _outlines_row(self) -> Adw.SwitchRow:
        outlines = Adw.SwitchRow(title=_("Print outlines"), subtitle=_("To test on plain paper"))
        outlines.set_active(self.choices.outlines)
        outlines.connect("notify::active", lambda r, _p: self._choose(outlines=r.get_active()))
        return outlines

    def _on_labels(self, count: int) -> None:
        self._set_copies(count)
        self.dialog.set_body(self._body())

    def _body(self) -> str:
        window = self.window
        job = self.choices.sheet_job(window.document)
        if job is None:
            rendered = window.renderer.rendered
            return window.renderer.size_text(rendered.length_mm if rendered else None)
        sheets = _("Sheets: %d") % len(job.slots())
        return " · ".join((window.renderer.size_text(), job.sheet.id, sheets))

    def _rows(self) -> list[Gtk.Widget]:
        """Only what the printer can do: no cut row for printers without a
        cutter, no mode row with a single mode, colour correction if supported;
        on a label sheet the number of labels and the outlines."""
        if self.window.document.sheet and not self.window.data.active:
            return self._sheet_rows()
        caps = self.window.backend.capabilities
        copies = _("Copies of each label") if self.window.data.active else _("Copies")
        rows: list[Gtk.Widget] = [
            spin_row(copies, 1, 1, 99, 1, 0, lambda v: self._set_copies(int(v)))
        ]
        if self.window.data.active:
            rows.extend(self._row_range())
        if self.window.document.sheet:  # serial labels on sheets: one position per label
            return [*rows, self._outlines_row()]
        info = self.window.printer.info
        if cut_modes := self.window.backend.cut_modes(info):
            cuts = [(key, name) for key, name in cut_items() if key in cut_modes]
            rows.append(combo_row(_("Cut"), cuts, self.choices.cut, lambda v: self._choose(cut=v)))
        rows += self._extra_rows()
        modes = [(m.id, mode_name(m.id)) for m in self.window.backend.modes(info)]
        if len(modes) > 1:
            rows.append(combo_row(_("Colours"), modes, self.choices.mode, self._on_print_mode))
        qualities = self.window.backend.qualities(info)
        if len(qualities) > 1:
            names = [(q, quality_name(q)) for q in qualities]
            rows.append(
                combo_row(
                    _("Quality"), names, self.choices.quality, lambda v: self._choose(quality=v)
                )
            )
        if caps.supports_color_adjust:
            rows.append(self._color_adjust_row())
        return rows

    def _row_range(self) -> list[Adw.SpinRow]:
        """From and to which row of the data file; the other end follows."""
        count = self.choices.last_row
        first = spin_row(_("From row"), 1, 1, count, 1, 0, lambda v: None)
        last = spin_row(_("To row"), count, 1, count, 1, 0, lambda v: None)

        def changed(_row, _pspec) -> None:
            self._choose(first_row=int(first.get_value()), last_row=int(last.get_value()))

        def follow(row, _pspec, other, later: bool) -> None:
            value = row.get_value()
            if (other.get_value() < value) if later else (other.get_value() > value):
                other.set_value(value)

        first.connect("notify::value", follow, last, True)
        last.connect("notify::value", follow, first, False)
        for row in (first, last):
            row.connect("notify::value", changed)
        return [first, last]

    def _extra_rows(self) -> list[Gtk.Widget]:
        """Chain printing, high resolution and tape feed, where the printer has them."""
        rows: list[Gtk.Widget] = []
        for name, title, subtitle in extra_switches():
            if (active := getattr(self.choices, name)) is not None:
                row = Adw.SwitchRow(title=title, subtitle=subtitle, active=active)
                row.connect(
                    "notify::active", lambda r, _p, n=name: self._choose(**{n: r.get_active()})
                )
                rows.append(row)
        if self.choices.feed_mm is not None:
            low, high, _default = self.window.backend.feed_mm(self.window.printer.info)
            rows.append(
                length_row(
                    self.window.unit,
                    _("Tape feed"),
                    self.choices.feed_mm,
                    low,
                    high,
                    0.5,
                    lambda v: self._choose(feed_mm=v),
                    _("%(unit)s of blank tape before and after each label"),
                )
            )
        return rows

    def _color_adjust_row(self) -> Adw.ExpanderRow:
        """Brightness and colour balance, a printer setting kept in settings.json."""
        row = Adw.ExpanderRow(title=_("Colour adjustment"))
        adjust = self.window.printer_settings.color_adjust
        spins = []
        reset = Gtk.Button(label=_("Reset"), valign=Gtk.Align.CENTER)
        for name, title in color_adjust_items():
            spin = spin_row(
                title,
                getattr(adjust, name),
                -ColorAdjust.STEPS,
                ColorAdjust.STEPS,
                1,
                0,
                lambda v, n=name: self._set_color_adjust(row, reset, n, int(v)),
            )
            spins.append(spin)
            row.add_row(spin)
        reset.add_css_class("flat")

        def reset_all(_button) -> None:
            for spin in spins:
                spin.set_value(0)

        reset.connect("clicked", reset_all)
        row.add_suffix(reset)
        self._show_color_adjust(row, reset)
        return row

    def _show_color_adjust(self, row: Adw.ExpanderRow, reset: Gtk.Button) -> None:
        neutral = self.window.printer_settings.color_adjust.is_neutral()
        row.set_subtitle(_("Not adjusted") if neutral else _("Adjusted"))
        reset.set_sensitive(not neutral)

    def _set_color_adjust(self, row, reset, name: str, value: int) -> None:
        settings = self.window.printer_settings
        settings.update(color_adjust=replace(settings.color_adjust, **{name: value}).to_dict())
        self._show_color_adjust(row, reset)

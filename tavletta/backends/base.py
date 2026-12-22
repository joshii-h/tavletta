"""The interface every printer backend implements.

A backend knows one printer family: what it can do (Capabilities), how to
find it on the network, how to ask for its state and how to print a rendered
label. The user interface only talks to this interface, so supporting a new
printer means adding one module (see CONTRIBUTING.md).
"""

from __future__ import annotations

import io
import math
import socket
import threading
from abc import ABC, abstractmethod
from collections import OrderedDict
from collections.abc import Callable, ItemsView, Iterator, KeysView, Mapping, Sequence, ValuesView
from contextlib import contextmanager
from dataclasses import KW_ONLY, dataclass, field, replace
from datetime import date
from typing import Literal, TypeVar

from PIL import Image

from tavletta.model import Label
from tavletta.render import DEFAULT_SAFE_MM, PRINT_DPI, Rendered, RenderWarning, render

ColorModel = Literal["color", "mono", "two-color"]
# rounding in unit conversions must not make a label "too long" or "too wide"
LIMIT_SLACK_MM = 0.01
# printers whose answers a backend remembers by address (HostMemory)
HOSTS_REMEMBERED = 64
_V = TypeVar("_V")
# every cut mode a backend may offer; "end": one cut after the last label of
# a job, the copies stay together
CUT_MODES = ("full", "half", "end", "none")
_DEFAULT_CUT_MODES = ("full", "half", "none")
# settings a backend may offer beyond copies, cut and mode (Capabilities.extras):
# "chain": no feed after the last label, so the next job starts without a
# blank piece; "high_res": twice the resolution along the tape; "feed": the
# blank tape before and after each label (PrintOptions.feed_mm)
_EXTRAS = ("chain", "high_res", "feed")


# --- what a printer can do --------------------------------------------------


class HostMemory(OrderedDict[str, _V]):
    """What a backend learned about printers, by address, for the last
    `size` printers used (least recently used forgotten first): a print
    server whose --allow-printer pattern admits any address cannot make
    it grow without bound. Safe to share between threads: every method
    that reads or changes it takes the lock, and iterating over it (keys,
    values, items) goes over a snapshot, so another thread may change it
    meanwhile. A copy, a pickle and `memory | other` are HostMemory of the
    same size again."""

    def __init__(self, size: int = HOSTS_REMEMBERED):
        super().__init__()
        self.size = size
        self._lock = threading.RLock()

    def __setitem__(self, host: str, value: _V) -> None:
        with self._lock:
            super().__setitem__(host, value)
            self.move_to_end(host)
            while len(self) > self.size:
                super().popitem(last=False)

    def __getitem__(self, host: str) -> _V:
        with self._lock:
            value = super().__getitem__(host)
            self.move_to_end(host)
            return value

    def __delitem__(self, host: str) -> None:
        with self._lock:
            super().__delitem__(host)

    def __contains__(self, host: object) -> bool:
        with self._lock:
            return super().__contains__(host)

    def get(self, host: str, default=None):
        with self._lock:
            try:
                return self[host]
            except KeyError:
                return default

    def pop(self, host: str, *default):
        with self._lock:
            return super().pop(host, *default)

    def popitem(self, last: bool = True) -> tuple[str, _V]:
        with self._lock:
            return super().popitem(last)

    def setdefault(self, host: str, default=None):
        with self._lock:
            if super().__contains__(host):
                return self[host]
            self[host] = default
            return default

    def take(self, host: str, other: HostMemory[_V]) -> None:
        """What `other` knows of this printer, or that it knows nothing."""
        known = [value for key, value in other.items() if key == host]
        with self._lock:
            self.pop(host, None)
            if known:
                self[host] = known[0]

    def clear(self) -> None:
        with self._lock:
            super().clear()

    def update(self, *args, **values) -> None:
        with self._lock:
            super().update(*args, **values)

    def __len__(self) -> int:
        with self._lock:
            return super().__len__()

    def __iter__(self) -> Iterator[str]:
        return iter([host for host, _value in self._items()])

    def __reversed__(self) -> Iterator[str]:
        return iter([host for host, _value in reversed(self._items())])

    def keys(self) -> KeysView[str]:  # type: ignore[override]  # a view of a snapshot
        return OrderedDict(self._items()).keys()

    def values(self) -> ValuesView[_V]:  # type: ignore[override]  # a view of a snapshot
        return OrderedDict(self._items()).values()

    def items(self) -> ItemsView[str, _V]:  # type: ignore[override]  # a view of a snapshot
        return OrderedDict(self._items()).items()

    def move_to_end(self, host: str, last: bool = True) -> None:
        with self._lock:
            super().move_to_end(host, last)

    def __eq__(self, other: object) -> bool:
        if isinstance(other, HostMemory):
            other = OrderedDict(other._items())
        return OrderedDict(self._items()) == other

    def __ne__(self, other: object) -> bool:
        # OrderedDict's own != would compare the live entries, unlocked
        return not self == other

    __hash__ = None  # type: ignore[assignment]  # mutable, as dict

    def __repr__(self) -> str:
        return "<HostMemory size=%d %r>" % (self.size, dict(self._items()))

    def _items(self) -> list[tuple[str, _V]]:
        """The entries, least recently used first, without using them."""
        with self._lock:
            return list(super().items())

    def __copy__(self) -> HostMemory[_V]:
        new: HostMemory[_V] = HostMemory(self.size)
        new.update(self._items())
        return new

    copy = __copy__

    def __reduce__(self):
        # a lock cannot be pickled: the size and the entries, the lock anew
        return (type(self), (self.size,), None, None, iter(self._items()))

    def __or__(self, other):
        if not isinstance(other, Mapping):
            return NotImplemented
        new = self.__copy__()
        new.update(other)
        return new

    def __ror__(self, other):
        if not isinstance(other, Mapping):
            return NotImplemented
        new: HostMemory[_V] = HostMemory(self.size)
        new.update(other)
        new.update(self._items())
        return new

    def __ior__(self, other):
        self.update(other)
        return self


@dataclass(frozen=True)
class PrintMode:
    id: str  # protocol name, e.g. "vivid"; the interface translates known ids
    lpi: int  # lines per inch along the tape
    speed: int = 0


@dataclass(frozen=True)
class LabelSize:
    """A die-cut label as the material is sold: width across the print head,
    height along the feed direction, in mm."""

    width_mm: float
    height_mm: float


@dataclass(frozen=True)
class Choice:
    """A printer setting chosen from a list of protocol values, e.g. the
    label sensor ("gap", "mark", "continuous"); the first is the default.
    The interface names the key and the values (texts.py)."""

    key: str  # in settings.json (printers.<id>) and PrintOptions.settings
    choices: tuple[str, ...]

    def value(self, raw: object) -> str:
        """A stored value; anything else (missing, junk) is the default."""
        return raw if isinstance(raw, str) and raw in self.choices else self.choices[0]


@dataclass(frozen=True)
class Level:
    """A printer setting in steps, e.g. darkness in per cent. None, the
    default, keeps what is set on the printer. The steps are what the
    window offers; a value between them (settings.json or printers.toml
    edited by hand) is kept as it is, within the range, and the window
    shows it too: the printers take every value of the range."""

    key: str
    lower: int
    upper: int
    step: int = 1

    def value(self, raw: object) -> int | None:
        """A stored value, clamped to the range; junk is None."""
        if isinstance(raw, bool) or not isinstance(raw, (int, float)):
            return None
        try:  # an int too large for a float, inf, nan
            number = float(raw)
        except OverflowError:
            return None
        if not math.isfinite(number):
            return None
        return int(max(self.lower, min(self.upper, round(number))))

    def steps(self) -> range:
        return range(self.lower, self.upper + 1, self.step)


@dataclass(frozen=True)
class Toggle:
    """A printer setting that is on or off; off by default."""

    key: str

    def value(self, raw: object) -> bool:
        return raw is True


@dataclass(frozen=True)
class Distance:
    """A printer setting in millimetres, e.g. how far the print is moved
    along the feed; 0 by default. The window offers it in steps of `step`
    (in its units), printers.toml and settings.json take any value within
    the range."""

    key: str
    lower: float
    upper: float
    step: float = 0.1

    def value(self, raw: object) -> float:
        """A stored value, clamped to the range; junk is 0."""
        if isinstance(raw, bool) or not isinstance(raw, (int, float)):
            return 0.0
        try:  # an int too large for a float
            number = float(raw)
        except OverflowError:
            return 0.0
        if not math.isfinite(number):
            return 0.0
        return max(self.lower, min(self.upper, number))


@dataclass(frozen=True)
class Count:
    """A printer setting that is a whole number with a default of its own,
    e.g. how many labels go to the printer as one job. The window offers
    every value of the range."""

    key: str
    lower: int
    upper: int
    default: int

    def value(self, raw: object) -> int:
        """A stored value, clamped to the range; junk is the default."""
        number = Level(self.key, self.lower, self.upper).value(raw)
        return self.default if number is None else number


Setting = Choice | Level | Toggle | Distance | Count


def shift_along(image: Image.Image, mm: float, dots_per_mm: float) -> Image.Image:
    """The image's content moved `mm` along y (positive: down), as many
    whole rows; what moves out is cut off, the rows it leaves are white
    (no ink). The same image if that is no row."""
    rows = round(mm * dots_per_mm)
    if not rows:
        return image
    shifted = Image.new(image.mode, image.size, "white")
    shifted.paste(image, (0, rows))
    shifted.info.update(image.info)
    return shifted


@dataclass(frozen=True)
class Capabilities:
    tape_widths_mm: tuple[float, ...]  # endless tape; empty for die-cut printers
    dpi: float  # resolution across the tape the preview is rendered at
    modes: tuple[PrintMode, ...]  # fallback when the printer does not report its modes
    color_model: ColorModel = "color"
    cut_modes: tuple[str, ...] = _DEFAULT_CUT_MODES  # empty: the printer does not cut
    reports_remaining: bool = False  # remaining tape in the status
    supports_color_adjust: bool = False  # brightness / colour balance per job
    # endless tape: the label grows with its content. False: die-cut labels
    # of a fixed size, chosen from label_sizes or entered by hand.
    continuous: bool = True
    # die-cut only: the labels are pages (a page printer), not on a roll, so
    # there is no gap and no direction of the roll
    pages: bool = False
    label_sizes: tuple[LabelSize, ...] = ()  # die-cut: common sizes, the first is the default
    max_width_mm: float | None = None  # die-cut: widest printable label (print head width)
    data_formats: tuple[str, ...] = ("jpeg",)  # the first one is the default
    min_length_mm: float = 0.0  # shorter labels are extended to this length
    max_length_mm: float | None = None  # longer labels are refused (LabelTooLong)
    # printer settings the interface offers in the printer group
    settings: tuple[Setting, ...] = ()
    # print qualities ("standard", "high"); empty or one: the interface offers no choice
    qualities: tuple[str, ...] = ()
    # continuous only, what the tape comes as: a "cassette" (VC-500W, P-touch)
    # or a "roll" (Brother QL) the printer recognises, or "paper" whose width
    # is the user's choice, nothing "inserted" (receipt printers); the
    # interface words and checks follow it
    media: Literal["cassette", "roll", "paper"] = "cassette"
    extras: tuple[str, ...] = ()  # of _EXTRAS: what the interface offers on top
    # endless tape: the width of a new label when no tape is known; None:
    # 50 mm if the printer takes it, else the widest
    default_tape_mm: float | None = None
    # "feed": (smallest, largest, default) in mm
    feed_mm: tuple[float, float, float] = (0.0, 0.0, 0.0)

    def too_long(self, length_mm: float) -> bool:
        return self.max_length_mm is not None and length_mm > self.max_length_mm + LIMIT_SLACK_MM

    def too_wide(self, width_mm: float) -> bool:
        return self.max_width_mm is not None and width_mm > self.max_width_mm + LIMIT_SLACK_MM

    def nearest_tape(self, width_mm: float) -> float:
        return min(self.tape_widths_mm, key=lambda w: abs(w - width_mm))


@dataclass(frozen=True)
class Raster:
    """How to render a label for printing: resolution and extra background.

    tape_px replaces the tape height computed from the nominal width; bleed_px
    extends the background beyond both tape edges; width_px is the exact
    height (across the tape) of the finished image."""

    dpi: float
    tape_px: int | None = None
    bleed_px: int = 0
    width_px: int | None = None
    # whole factors the printer reduces the render by afterwards, across the
    # tape (y) and along the label (x): a head coarser than the render (the
    # QL's 300 dpi in high quality, 600 along the feed); 0: across from
    # tape_px and width_px (the P-touch's high resolution)
    across: int = 0
    along_step: int = 1

    @property
    def across_step(self) -> int:
        """The whole factor the render is reduced by across the tape."""
        if self.across:
            return self.across
        if self.tape_px and self.width_px and self.tape_px > self.width_px:
            return max(1, round(self.tape_px / self.width_px))
        return 1


# --- printer state ----------------------------------------------------------

# FoundPrinter, CassetteInfo and PrinterInfo are not frozen: backends written
# for Tavletta 1.2 complete one after making it (info.model = ...)


@dataclass
class FoundPrinter:
    name: str  # service name, e.g. "Brother VC-500W (Kitchen)"
    host: str  # mDNS host name, e.g. "VC-500W6382.local"
    address: str  # IPv4 address


@dataclass
class CassetteInfo:
    lot: str = ""  # lot number as printed on the box
    serial: str = ""
    made: date | None = None  # production date, if the serial number reveals it
    printable_mm: float | None = None
    media: str = ""  # kind of tape, e.g. "laminated", "heat_shrink_2"; "" = not reported


@dataclass(frozen=True)
class Margins:
    """What a page printer cannot print on at the paper's edges, in mm; for
    one paper size (width, height in mm), or for any if size_mm is None."""

    top: float
    right: float
    bottom: float
    left: float
    size_mm: tuple[float, float] | None = None

    def sides(self) -> tuple[float, float, float, float]:
        return self.top, self.right, self.bottom, self.left


def margins_for(
    margins: Sequence[Margins], paper_mm: tuple[float, float], tolerance_mm: float = 1.0
) -> Margins | None:
    """The margins for this paper: the first entry of its size, else the
    first for any size, else None (unknown)."""
    for entry in margins:
        size = entry.size_mm
        if size and all(abs(a - b) <= tolerance_mm for a, b in zip(size, paper_mm, strict=True)):
            return entry
    return next((entry for entry in margins if entry.size_mm is None), None)


@dataclass
class PrinterInfo:
    model: str
    tape_mm: float | None  # nominal cassette width, None = no cassette
    remaining_mm: int | None
    total_mm: int | None
    state: str  # IDLE, BUSY, PAUSED, ERROR; UNKNOWN: reachable, but no status answer
    _: KW_ONLY  # the optional fields by name only: safe to add or remove some
    error: str = ""  # PrinterError code of a problem the printer reports; "" = none
    modes: tuple[PrintMode, ...] = ()  # reported by the printer; empty = unknown
    firmware: str = ""
    cassette: CassetteInfo | None = None
    pitch_mm: float | None = None  # die-cut: measured distance from label to label
    # page printers: unprintable margins, the paper loaded first; empty = unknown
    margins: tuple[Margins, ...] = ()
    # the resolution the label is printed at, if it is not Capabilities.dpi
    dpi: float | None = None
    qualities: tuple[str, ...] = ()  # print qualities of the connected model; empty = unknown
    # die-cut: the size of the loaded labels (width, height), if the printer knows it
    label_mm: tuple[float, float] | None = None
    # the print width set on the printer (ZPL: PRINT WIDTH, which each job
    # sets with ^PW): information only, not the width of the loaded labels
    width_mm: float | None = None
    # die-cut: how the printer is set to find the labels, "gap", "mark" or
    # "continuous"; "" = unknown
    media_type: str = ""
    # the id of another backend that fits the loaded media (e.g. die-cut
    # labels loaded while the label is for continuous rolls); "" = none
    media_backend: str = ""
    # thermal printers: the print method set on the printer, "transfer"
    # (with a ribbon) or "direct"; "" = unknown
    print_method: str = ""


# --- a print job ------------------------------------------------------------


@dataclass(frozen=True)
class ColorAdjust:
    """Brightness and colour balance in steps from -STEPS to +STEPS."""

    brightness: int = 0
    red: int = 0
    green: int = 0
    blue: int = 0

    STEPS = 3
    FIELDS = ("brightness", "red", "green", "blue")

    @classmethod
    def from_dict(cls, data) -> ColorAdjust:
        """From settings.json: junk is ignored, numbers are clamped."""
        if not isinstance(data, dict):
            return cls()
        values = {}
        for name in cls.FIELDS:
            # as a Level: NaN, infinity and other junk is 0
            value = Level(name, -cls.STEPS, cls.STEPS).value(data.get(name, 0))
            values[name] = value or 0
        return cls(**values)

    def to_dict(self) -> dict[str, int]:
        return {name: getattr(self, name) for name in self.FIELDS}

    def is_neutral(self) -> bool:
        return not any(self.to_dict().values())


@dataclass(frozen=True)
class PrintOptions:
    copies: int = 1
    cut: str = "full"
    mode: str = ""  # PrintMode.id; empty = the printer's first mode
    color: ColorAdjust = field(default_factory=ColorAdjust)
    data_format: str = "rawrgb"  # backends fall back to their own default
    gap_mm: float = 3.0  # die-cut labels: the gap to the next label (Label.gap_mm)
    # values of Capabilities.settings by key; read them with Backend.setting()
    settings: Mapping[str, object] = field(default_factory=dict)
    # the printer the job is for, so that prepare() can render for what this
    # printer reported (its resolution); "" = not known
    host: str = ""
    quality: str = ""  # one of Capabilities.qualities; empty = the first
    # Capabilities.extras: only backends that offer them look at these
    chain: bool = False
    high_res: bool = False
    feed_mm: float | None = None  # None: the backend's default
    # this job's printer as it answered, for backends whose models render
    # differently; not part of the request itself
    info: PrinterInfo | None = field(default=None, compare=False)


@dataclass(frozen=True)
class PrintResult:
    """What print_label() did differently from the request, if anything."""

    mode: str = ""  # the mode actually used, when the requested one was not available
    # the job waits in the printer's queue: it prints when its turn comes,
    # nothing went wrong (yet)
    queued: bool = False
    # the job was sent, but the printer did not confirm that it printed it
    # (it may still have): no "Printed"
    unconfirmed: bool = False
    # why the mode differs: "roll" = the loaded roll needs it; "" = the
    # printer does not have the requested mode
    reason: str = ""


@dataclass(frozen=True)
class Progress:
    copy: int  # 1-based
    copies: int
    stage: str = ""  # printer stage, e.g. "PREHEATING"; empty = printing


ProgressCallback = Callable[[Progress], None]


# --- errors -----------------------------------------------------------------


class PrinterError(Exception):
    """A problem with the printer. `code` selects the (translated) message in
    the interface, `details` is the original text for bug reports."""

    code = "generic"

    def __init__(self, details: str = "", **params):
        super().__init__(details)
        self.details = details
        self.params = params


class PrinterNotFound(PrinterError):
    code = "not_found"


class PrinterTimeout(PrinterError):
    code = "timeout"


class PrinterStalled(PrinterTimeout):
    """The printer stopped taking the data of a job (paper out, buffer
    full, a problem it shows on its own)."""

    code = "stalled"


class PortClosed(PrinterError):
    code = "port_closed"


class NoCassette(PrinterError):
    code = "no_cassette"


class CoverOpen(PrinterError):
    code = "cover_open"


class PaperJam(PrinterError):
    code = "jam"


class BadCassette(PrinterError):
    code = "bad_cassette"


class PrinterBusy(PrinterError):
    code = "busy"


class LabelTooLong(PrinterError):
    code = "too_long"  # params: max_mm


class LabelTooWide(PrinterError):
    code = "too_wide"  # params: max_mm


class OutOfLabels(PrinterError):
    code = "out_of_labels"


class HeadOpen(PrinterError):
    code = "head_open"


class LabelNotFound(PrinterError):
    code = "label_not_found"  # the sensor finds no gap: wrong sensor or material


class RibbonError(PrinterError):
    code = "ribbon"


class RibbonOut(RibbonError):
    """No ribbon (used up or not loaded) where the printer prints with one."""

    code = "ribbon_out"


class RibbonInDirectMode(RibbonError):
    """A ribbon is loaded, but the printer prints without one (thermal direct)."""

    code = "ribbon_direct"


class PrinterPaused(PrinterError):
    code = "paused"


class PrinterOutOfMemory(PrinterError):
    """The printer has no room left for the data of a job (cab: the
    images of a series' job, see "labels_per_job")."""

    code = "out_of_memory"


class OutOfPaper(PrinterError):
    code = "out_of_paper"


class MediaJam(PrinterError):
    code = "media_jam"


class SuppliesEmpty(PrinterError):
    code = "supplies"


class UnsupportedSize(PrinterError):
    """The printer takes no paper of the label's size."""

    code = "paper_size"


class NoFormat(PrinterError):
    """The printer takes none of the document formats the backend can make."""

    code = "format"


class QueuePaused(PrinterError):
    """A print queue on this computer is paused (not the printer itself)."""

    code = "queue_paused"


class JobHeld(PrinterError):
    """The queue holds the job (until released, a set time or a password)."""

    code = "job_held"


class JobCanceled(PrinterError):
    """Someone canceled the job at the printer or in the queue."""

    code = "job_canceled"


class ResolutionUnknown(PrinterError):
    """The resolution is to be taken from the printer, which does not tell it."""

    code = "resolution"


class RenderAgain(PrinterError):
    """The printer reported another resolution than the image was made
    for, by a ratio that scaling would spoil: prepare() the label again
    without options.info (the backend now renders for what the printer
    reported; the job's answer may be older) and print once more."""


def for_resolution(image: Image.Image, rendered: float, printer: float) -> Image.Image:
    """A black and white image made at the resolution `rendered`, for a
    printer of the resolution `printer` (dpi or dots per mm, both alike):
    as it is if they agree; scaled up dot by dot by a whole ratio (2, 3:
    every dot a block of dots); else RenderAgain. Scaling down drops dots
    and spoils thin lines and the bars of codes, 1.5 makes them uneven."""
    if math.isclose(printer, rendered):
        return image
    factor = printer / rendered
    if factor < 1 or not math.isclose(factor, round(factor), abs_tol=0.01):
        raise RenderAgain("rendered at %g, the printer has %g" % (rendered, printer))
    size = (max(1, round(image.width * factor)), max(1, round(image.height * factor)))
    resized = image.resize(size, Image.Resampling.NEAREST)
    resized.info.update(image.info)
    return resized


# image.info of a plain image: the resolution it was rendered at
DPI_INFO = "tavletta_dpi"


@dataclass(frozen=True, eq=False)
class PreparedLabel:
    """What prepare() hands to print_label(): the image, and what printing
    it needs to know of the label. The fields a backend's print_label()
    does not look at stay None (unknown)."""

    image: Image.Image
    dpi: float | None = None  # rendered at, along the feed
    # width and height of the image as designed: its pixels are rounded
    size_mm: tuple[float, float] | None = None
    tape_mm: float | None = None  # endless tape: the label's
    # the same label at another resolution (dpi), for a printer that turns
    # out to take pages at another one
    render_at: Callable[[float], LabelImage] | None = None

    @classmethod
    def of(cls, label: LabelImage) -> PreparedLabel:
        """A plain image, as backends written for Tavletta 1.2 make it,
        too: its info says the resolution (raw.RawBackend), a page
        printer's its size and how to render it again."""
        if isinstance(label, PreparedLabel):
            return label
        render_at = label.info.get("render_at")
        return cls(
            label,
            label.info.get(DPI_INFO),
            label.info.get("size_mm"),
            render_at=render_at if callable(render_at) else None,
        )

    @property
    def size(self) -> tuple[int, int]:
        return self.image.size

    @property
    def width(self) -> int:
        return self.image.width

    @property
    def height(self) -> int:
        return self.image.height


# what prepare() may return, and print_label() of the same backend gets
LabelImage = Image.Image | PreparedLabel


@dataclass(frozen=True, eq=False)
class PackedImage:
    """A black and white label image kept as PNG until it is sent: the
    labels of a series' job wait for it together (Backend.print_batch()).
    As an image each would take four bytes a dot (RGB), a 100 × 150 mm
    label at 300 dpi 8.6 MB; as PNG a few KB. Size and info are the
    image's, the rest the PreparedLabel's, without render_at (it would keep
    the label and its pictures); open() makes the image again."""

    png: bytes
    size: tuple[int, int]
    info: dict
    dpi: float | None = None
    size_mm: tuple[float, float] | None = None
    tape_mm: float | None = None

    @classmethod
    def of(cls, label: LabelImage | PackedImage) -> PackedImage:
        """The image in black and white (below half brightness black, no
        dithering: a mono backend's prepare() has dithered it already)."""
        if isinstance(label, PackedImage):
            return label
        label = PreparedLabel.of(label)
        image, buffer = label.image, io.BytesIO()
        image.convert("1", dither=Image.Dither.NONE).save(buffer, format="PNG", optimize=True)
        return cls(
            buffer.getvalue(),
            image.size,
            dict(image.info),
            label.dpi,
            label.size_mm,
            label.tape_mm,
        )

    @property
    def width(self) -> int:
        return self.size[0]

    @property
    def height(self) -> int:
        return self.size[1]

    def open(self) -> Image.Image:
        image = Image.open(io.BytesIO(self.png))
        image.load()
        image.info.update(self.info)
        return image


class WrongMedia(PrinterError):
    """The loaded roll is of another kind or size than the label (a
    continuous roll for a die-cut label or the other way round)."""

    code = "wrong_media"


class UsbNotFound(PrinterNotFound):
    """No such printer on USB, or it went away (unplugged, switched off,
    asleep): the advice differs from a printer in the network."""

    code = "usb_not_found"


class UsbPermission(PrinterError):
    """The printer's USB device file exists, but this user may not open it."""

    code = "usb_permission"


class PageTooLarge(PrinterError):
    """A page too large to make at the only resolutions the printer takes
    (more pixels than fit in memory)."""

    code = "page_too_large"


class CodeTooLarge(PrinterError):
    """A code does not fit in its space at the printer's resolution, not
    even at one dot per module: it would be cut off."""

    code = "code_too_large"  # params: n, the element


def check_codes(warnings: list[RenderWarning]) -> None:
    """CodeTooLarge for a code of the render that does not fit (warning
    code_too_big): printed, it would be cut off or squeezed."""
    for warning in warnings:
        if warning.key == "code_too_big":
            raise CodeTooLarge("element %s" % warning.params.get("n"), **warning.params)


class LowBattery(PrinterError):
    """A printer that runs on batteries has too little charge to print."""

    code = "battery"


class Overheated(PrinterError):
    code = "overheat"


class UnsupportedModel(PrinterError):
    """A model of the printer family that cannot print what Tavletta sends."""

    code = "unsupported_model"


class UnknownModel(PrinterError):
    """A printer of the family whose model Tavletta does not know."""

    code = "unknown_model"


class EditorLite(PrinterError):
    """A P-touch in "Editor Lite" mode: on USB it is a drive, not a printer."""

    code = "editor_lite"


class SerialPermission(PrinterError):
    """The printer's serial port (/dev/ttyACM0) exists, but this user may
    not open it: the group differs from the printer class driver's."""

    code = "serial_permission"


def error_text(error: Exception) -> str:
    return str(error) or type(error).__name__


def network_error(error: Exception) -> PrinterError | None:
    """The PrinterError for a printer error or a plain network problem; None
    for anything else, which each backend maps from its own messages."""
    if isinstance(error, PrinterError):
        return error
    if isinstance(error, socket.gaierror):
        return PrinterNotFound(error_text(error))
    if isinstance(error, ConnectionRefusedError):
        return PortClosed(error_text(error))
    if isinstance(error, TimeoutError):  # socket.timeout too
        return PrinterTimeout(error_text(error))
    return None


def map_error(error: Exception) -> PrinterError:
    """An error of a network or USB printer session as a PrinterError:
    network_error()'s mapping, else a name that cannot be resolved
    (mdns.resolve_host) or any other OSError is a printer that cannot be
    reached, anything else a generic problem."""
    mapped = network_error(error)
    if mapped:
        return mapped
    text = error_text(error)
    if isinstance(error, OSError) or "resolve" in text.lower():
        return PrinterNotFound(text)
    return PrinterError(text)


@contextmanager
def open_session(connect, wrap, map_error) -> Iterator:
    """Connect, hand out wrap(connection), close it again; every exception on
    the way, also from the caller's block, becomes a PrinterError."""
    try:
        connection = connect()
    except Exception as e:  # noqa: BLE001 - libraries raise all kinds
        raise map_error(e) from e
    try:
        yield wrap(connection)
    except PrinterError:
        raise
    except Exception as e:  # noqa: BLE001
        raise map_error(e) from e
    finally:
        connection.close()


def ink_mask(image: Image.Image) -> Image.Image:
    """What a print head makes of the image: mode "1", set where it is
    darker than mid-grey. No dithering, so codes and text keep their edges
    (render() dithered photos already, the preview shows them so)."""
    return image.convert("L").point(lambda v: 255 if v < 128 else 0, mode="1")


def report_progress(
    progress: ProgressCallback | None, n: int, copies: int, stage: str = ""
) -> None:
    """Tell the caller which copy is printing, if it asked to know."""
    if progress:
        progress(Progress(n, copies, stage))


def check_length(length_mm: float, capabilities: Capabilities) -> None:
    """Raise LabelTooLong if the label exceeds capabilities.max_length_mm."""
    limit = capabilities.max_length_mm
    if limit is not None and capabilities.too_long(length_mm):
        raise LabelTooLong("%.1f mm is longer than %.1f mm" % (length_mm, limit), max_mm=limit)


def check_width(width_mm: float, capabilities: Capabilities) -> None:
    """Raise LabelTooWide if a die-cut label exceeds capabilities.max_width_mm."""
    limit = capabilities.max_width_mm
    if limit is not None and capabilities.too_wide(width_mm):
        raise LabelTooWide("%.1f mm is wider than %.1f mm" % (width_mm, limit), max_mm=limit)


# --- the backend ------------------------------------------------------------


def apply_color_model(image: Image.Image, model: ColorModel) -> Image.Image:
    """What the printer can reproduce: mono printers get Floyd-Steinberg
    dithered black and white, so the preview shows the real result (page
    areas are black and white already, see render(mono=True))."""
    if model == "mono":
        if image.info.get("black_and_white"):  # render(mono=True) converted it already
            return image.convert("RGB")
        return image.convert("1", dither=Image.Dither.FLOYDSTEINBERG).convert("RGB")
    return image


# the job settings ("method", "media") the printer reports too, by the
# PrinterInfo field it reports them in (Backend.job_setting())
REPORTED_SETTINGS = {"method": "print_method", "media": "media_type"}


class Backend(ABC):
    id: str = ""
    name: str = ""
    capabilities: Capabilities
    # the label distance the printer reports may be from an earlier roll
    # (it measured last, not now): the hint suggests calibrating it
    pitch_may_be_old: bool = False
    # query() tells of the loaded die-cut labels (PrinterInfo.label_mm or
    # pitch_mm): the command line and the server ask it before a job, for
    # the warning of other labels loaded (job.other_labels())
    reports_labels: bool = False

    def configured_host(self) -> str | None:
        """A host configured outside Tavletta (e.g. by a CLI tool), if any."""
        return None

    def display_name(self, info: PrinterInfo | None) -> str:
        """The connected printer's name for the interface; the model family by default."""
        return self.name

    def setting(self, options: PrintOptions, key: str) -> str | int | float | bool | None:
        """The value of one of the printer's settings for a job (settings()
        of the printer in options.info): what the options carry if valid,
        else the default. KeyError for other keys."""
        for setting in self.settings(options.info):
            if setting.key == key:
                return setting.value(options.settings.get(key))
        raise KeyError(key)

    def senses_as_reported(self, chosen: Mapping[str, object], info: PrinterInfo) -> bool:
        """Whether what the printer reports of the loaded labels (their
        size, distance) is for the job: one whose "media" setting (`chosen`,
        PrintOptions.settings) leaves the sensing to the printer or sets the
        kind it reports. A continuous job on a printer set to gap labels
        senses no labels at all: nothing to compare."""
        return self.job_setting("media", chosen, info) == info.media_type

    def other_resolution(
        self, chosen: Mapping[str, object], info: PrinterInfo | None
    ) -> tuple[str, str] | None:
        """The resolution set for a job (`chosen`, PrintOptions.settings) and
        the one the printer reports, as named in the settings ("203",
        "300"), if they differ: warned of before printing, not refused.
        None where none is set or reported."""
        return None

    def job_setting(self, key: str, chosen: Mapping[str, object], info: PrinterInfo | None) -> str:
        """What a job does of a setting the printer also reports
        (REPORTED_SETTINGS: "method", "media"): the job's own choice
        (`chosen`, PrintOptions.settings) if it sends one with each job (cab
        H ...,T; ZPL ^MN), else as set on the printer, the value reported in
        `info` (also for a backend without that setting, which leaves it
        to the printer); "" = unknown."""
        reported = str(getattr(info, REPORTED_SETTINGS[key])) if info else ""
        for setting in self.settings(info):
            if isinstance(setting, Choice) and setting.key == key:
                value = setting.value(chosen.get(key))
                return reported if value == "printer" else value
        return reported

    def job_print_method(self, chosen: Mapping[str, object], info: PrinterInfo | None) -> str:
        """The print method a job prints with, "transfer" or "direct"
        (job_setting()); "" = unknown."""
        return self.job_setting("method", chosen, info)

    def job_media_type(self, chosen: Mapping[str, object], info: PrinterInfo | None) -> str:
        """How a job finds the labels, "gap", "mark", "continuous" (NIIMBOT
        also "transparent") (job_setting()); "" = unknown."""
        return self.job_setting("media", chosen, info)

    def modes(self, info: PrinterInfo | None) -> tuple[PrintMode, ...]:
        """Print modes of the connected printer, else the documented ones."""
        return (info.modes if info else ()) or self.capabilities.modes

    def render_dpi(
        self, tape_mm: float, options: PrintOptions, max_dpi: float | None = None
    ) -> float:
        """The resolution a label is rendered at for a job with these options
        (raster()): a printer without a fixed head (a page printer) at the
        resolution it reported (options.info.dpi); `max_dpi` limits those
        (the preview of an A4 page at 1200 dpi)."""
        raster = self.raster(tape_mm, options)
        dpi = raster.dpi or PRINT_DPI
        if raster.tape_px is None:
            info = options.info
            dpi = info.dpi if info and info.dpi else dpi
            dpi = min(dpi, max_dpi) if max_dpi else dpi
        return dpi

    def label_dpi(
        self,
        label: Label,
        options: PrintOptions,
        max_dpi: float | None = None,
        max_pixels: float | None = None,
    ) -> float:
        """The resolution this label is rendered at (render_dpi()); a backend
        whose pages can be large (a page printer) lowers it until the page
        takes at most `max_pixels` (the preview's budget, see job.py)."""
        return self.render_dpi(label.tape_mm, options, max_dpi)

    def label_raster(self, label: Label, options: PrintOptions) -> Raster:
        """raster() for this label; a backend whose geometry depends on more
        than the tape (the label's orientation) overrides it."""
        return self.raster(label.tape_mm, options)

    def render_label(
        self,
        label: Label,
        options: PrintOptions,
        safe_mm: float = DEFAULT_SAFE_MM,
        max_dpi: float | None = None,
        bleed: bool = True,
        dpi: float | None = None,
    ) -> Rendered:
        """The label rendered as for printing, in label space (x along the
        tape), with its warnings: resolution, tape height, the reduction
        across (Raster.across_step) as prepare() uses them. The preview and
        the command line's check render with it too, so their warnings are
        the print's. bleed=False: no background beyond the tape (preview);
        dpi: this resolution instead (a page rendered again at the one the
        printer takes, see system.py)."""
        raster = self.label_raster(label, options)
        dpi = dpi or self.label_dpi(label, options, max_dpi)
        return render(
            label,
            dpi=dpi,
            safe_mm=safe_mm,
            tape_px=raster.tape_px,
            bleed_px=raster.bleed_px if bleed else 0,
            min_length_mm=self.capabilities.min_length_mm,
            mono=self.renders_mono(options.mode),
            red=self.renders_red(options.mode),
            across_step=raster.across_step,
            along_step=raster.along_step,
        )

    @property
    def settings_id(self) -> str:
        """The key of this backend's settings; backends for the same printer
        (one per kind of media) share one."""
        return self.id

    def cut_modes(self, info: PrinterInfo | None) -> tuple[str, ...]:
        """Cut modes of the connected printer, else the documented ones."""
        return self.capabilities.cut_modes

    def qualities(self, info: PrinterInfo | None) -> tuple[str, ...]:
        """Print qualities of the connected printer, else the documented ones."""
        return (info.qualities if info else ()) or self.capabilities.qualities

    def extras(self, info: PrinterInfo | None) -> tuple[str, ...]:
        """Capabilities.extras the connected printer has, else all of them."""
        return self.capabilities.extras

    def feed_mm(self, info: PrinterInfo | None) -> tuple[float, float, float]:
        """The "feed" extra of the connected printer: smallest, largest, default."""
        return self.capabilities.feed_mm

    def settings(self, info: PrinterInfo | None) -> tuple[Setting, ...]:
        """The printer settings of the connected printer (a model may take
        fewer label types or another density range), else the documented
        ones (Capabilities.settings)."""
        return self.capabilities.settings

    def migrate_settings(self, entry: dict) -> None:
        """Bring settings.json's entry of this printer up to date in place
        (keys or values an earlier version stored); nothing by default."""
        del entry  # noqa: B027 - most backends have nothing to migrate

    def raster(self, tape_mm: float, options: PrintOptions) -> Raster:
        return Raster(self.capabilities.dpi)

    def renders_mono(self, mode: str = "") -> bool:
        """Whether a label for the given print mode is rendered in black and
        white (render(mono=True)): a mono printer."""
        return self.capabilities.color_model == "mono"

    def renders_red(self, mode: str = "") -> bool:
        """Whether a mono printer prints red too in this mode (the Brother
        QL's red and black): render(red=True) keeps red parts red."""
        return False

    def preview(self, image: Image.Image, mode: str = "") -> Image.Image:
        """What the printer makes of the image in the given print mode."""
        return apply_color_model(image, self.capabilities.color_model)

    def _to_raster_width(self, image: Image.Image, width_px: int) -> Image.Image:
        """The render brought to Raster.width_px (its height)."""
        if image.height <= width_px:
            return image
        return image.crop((0, 0, image.width, width_px))

    def _rendered_for_print(
        self,
        label: Label,
        options: PrintOptions,
        safe_mm: float = DEFAULT_SAFE_MM,
        dpi: float | None = None,
    ) -> Image.Image:
        """The label rendered as the printer makes it, in label space (x
        along the tape); CodeTooLarge for a code that does not fit. dpi:
        see render_label()."""
        raster = self.raster(label.tape_mm, options)
        rendered = self.render_label(label, options, safe_mm, dpi=dpi)
        check_codes(rendered.warnings)  # before anything is sent
        image = rendered.image
        if raster.width_px:
            image = self._to_raster_width(image, raster.width_px)
        return self.preview(image, options.mode)

    def prepare(
        self, label: Label, options: PrintOptions, safe_mm: float = DEFAULT_SAFE_MM
    ) -> LabelImage:
        """Render the label for printing, for print_label(): here the plain
        image. A backend whose print_label() needs more than the image
        returns a PreparedLabel; one of die-cut labels takes
        prepare_die_cut()."""
        return self._rendered_for_print(label, options, safe_mm)

    # die-cut labels whose content runs along the roll: turned by this many
    # degrees counterclockwise, so that their start leaves the printer
    # first (-90) or last (90)
    along_turn = -90

    def prepare_die_cut(
        self,
        label: Label,
        options: PrintOptions,
        safe_mm: float = DEFAULT_SAFE_MM,
        dpi: float | None = None,
    ) -> PreparedLabel:
        """prepare() of die-cut labels: the whole label in its fixed size,
        in printer orientation (x across the print head, y along the feed).
        dpi: rendered at this resolution, not raster()'s."""
        label = replace(label, auto_length=False)
        # read once: a printer may report another resolution meanwhile
        dpi = dpi or self.label_dpi(label, options)
        image = self._rendered_for_print(label, options, safe_mm, dpi)
        if label.orientation == "along":
            image = image.rotate(self.along_turn, expand=True)
        return PreparedLabel(image, dpi, label.media_size())

    # the render depends on what query() reports (the model's print head,
    # the loaded tape, the resolution): the command line asks first
    query_before_render: bool = False

    @abstractmethod
    def discover(self, timeout: float = 3.0) -> list[FoundPrinter]:
        """Printers announced on the local network; [] if none or no mDNS."""

    @abstractmethod
    def query(self, host: str) -> PrinterInfo:
        """Current state; raises PrinterError."""

    @abstractmethod
    def print_label(
        self,
        image: LabelImage,
        host: str,
        options: PrintOptions,
        progress: ProgressCallback | None = None,
    ) -> PrintResult | None:
        """Print what this backend's prepare() returned, an image or a
        PreparedLabel (PreparedLabel.of() takes both); raises PrinterError.
        Returns a PrintResult if something differed from the request (or
        None)."""

    def series_batch(self, options: PrintOptions) -> int:
        """How many labels of a series this backend prints as one job at
        most (print_batch()), so the printer runs them through without
        stopping between them; 0: one job per label (print_label()). Only
        for a mono backend: the images come packed in black and white. A
        job may get fewer labels (serial.BATCH_BYTES)."""
        return 0

    def print_batch(
        self,
        images: Sequence[PackedImage],
        host: str,
        options: PrintOptions,
        progress: ProgressCallback | None = None,
    ) -> PrintResult | None:
        """The labels of a series as one job, `options.copies` of each
        image (made by prepare(), PackedImage.of()); progress counts the
        labels of the whole job. A PrinterError carries params["printed"],
        the labels done before the problem. Only for a backend whose
        series_batch() is not 0."""
        raise NotImplementedError

    def print_pages(
        self,
        pages: Sequence[LabelImage],
        host: str,
        options: PrintOptions,
        progress: ProgressCallback | None = None,
    ) -> PrintResult | None:
        """Page printers (Capabilities.pages): several pages, such as label
        sheets, each of the paper's size: a PreparedLabel if prepare()
        returns one, else an image with the size in info["size_mm"]. Here
        one print_label() per page; a backend that can send them in one job
        overrides it."""
        result = None
        for n, page in enumerate(pages, 1):
            report_progress(progress, n, len(pages))
            result = self.print_label(page, host, replace(options, copies=1)) or result
        return result

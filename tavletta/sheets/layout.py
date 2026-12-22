"""The pages of a label sheet job: which label goes to which position, and
the pages themselves at the printer's resolution.

Each position gets its own label image from a source (label_at(n) for the
n-th label of the job), so that a mail merge can fill every label with
another row; printing copies of one label is the source that always
returns the same image. Pages are composed one at a time, when the printer
backend asks for them.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass
from typing import overload

from PIL import Image, ImageDraw

from tavletta.backends.base import LabelImage, PreparedLabel
from tavletta.sheets import Sheet

MAX_LABELS = 999  # one job; also keeps the number of pages sane
OUTLINE_MM = 0.2  # line width of the outlines for a test print
OUTLINE_GREY = (128, 128, 128)  # the pages are RGB: grey in every channel
MARGIN_SLACK_MM = 0.05  # rounding in the printer's hundredths of mm

# label_at(n): the n-th label of the job (0-based), rendered at the page's
# resolution in the label's size (turned on its side when the job is
# rotated: the image is then as wide as the label is high)
LabelSource = Callable[[int], LabelImage]


class Copies:
    """A label source: the same label at every position. Can render it
    again at another resolution if it says how (PreparedLabel.render_at)."""

    def __init__(self, image: LabelImage):
        self.image = image

    def __call__(self, _n: int) -> LabelImage:
        return self.image

    def at_dpi(self, dpi: float) -> Copies | None:
        render_at = PreparedLabel.of(self.image).render_at
        return Copies(render_at(dpi)) if render_at else None


def px(mm: float, dpi: float) -> int:
    return round(mm / 25.4 * dpi)


def first_positions(sheet: Sheet, positions: Iterable[int]) -> list[int]:
    """The usable positions of a choice, sorted; all of them if none is left."""
    chosen = sorted({p for p in positions if 0 <= p < sheet.count})
    return chosen or list(range(sheet.count))


class TooManyLabels(ValueError):
    """More labels than one job of sheets takes (MAX_LABELS): refused, not
    cut short, so that no label is counted as printed that was not."""

    def __init__(self, count: int):
        super().__init__("%d labels on sheets, at most %d in one job" % (count, MAX_LABELS))
        self.count = count


def page_slots(sheet: Sheet, count: int, positions: Iterable[int]) -> list[list[int]]:
    """The positions to fill, page by page, for count labels: the chosen
    positions on the first sheet (a sheet that is partly used already),
    every position on the sheets after it. TooManyLabels for more than
    MAX_LABELS."""
    if count > MAX_LABELS:
        raise TooManyLabels(count)
    every = list(range(sheet.count))
    slots, pages, left = first_positions(sheet, positions), [], max(0, count)
    while left > 0:
        page = slots[:left]
        pages.append(page)
        left -= len(page)
        slots = every
    return pages


@dataclass(frozen=True)
class SheetJob:
    sheet: Sheet
    count: int  # labels to print
    positions: tuple[int, ...] = ()  # on the first sheet; empty: all of them
    rotated: bool = False  # the label is designed turned: placed turned back
    outlines: bool = False  # draw the label outlines (a test on plain paper)

    def slots(self) -> list[list[int]]:
        return page_slots(self.sheet, self.count, self.positions)


class Pages(Sequence[LabelImage]):
    """The pages of a job, each composed when it is asked for, so that only
    one page at a time is in memory (the last one is kept: the printer
    backend looks at the first page before it sends them all). Each is
    what the labels on it are: a PreparedLabel, or an image that has its
    size in info["size_mm"]."""

    def __init__(self, job: SheetJob, label_at: LabelSource, dpi: float):
        self.job, self.label_at, self.dpi = job, label_at, dpi
        self._slots = job.slots()
        self._first = [sum(len(s) for s in self._slots[:i]) for i in range(len(self._slots))]
        self._last: tuple[int, LabelImage] | None = None
        self._fitted = FittedLabels()  # for the whole job: rendered again once

    def __len__(self) -> int:
        return len(self._slots)

    def at_dpi(self, dpi: float) -> Pages | None:
        """The same pages composed at another resolution, the labels
        rendered at it too; None if the label source cannot render again."""
        at_dpi = getattr(self.label_at, "at_dpi", None)
        source = at_dpi(dpi) if at_dpi is not None else None
        return Pages(self.job, source, dpi) if source is not None else None

    @overload
    def __getitem__(self, index: int) -> LabelImage: ...

    @overload
    def __getitem__(self, index: slice) -> Sequence[LabelImage]: ...

    def __getitem__(self, index):
        if isinstance(index, slice):
            return [self[i] for i in range(*index.indices(len(self)))]
        slots = self._slots[index]  # IndexError ends iteration
        index %= len(self)
        if self._last and self._last[0] == index:
            return self._last[1]
        n = self._first[index]
        placed = [(slot, self.label_at(n + i)) for i, slot in enumerate(slots)]
        job = self.job
        image = compose_page(job.sheet, placed, self.dpi, job.outlines, job.rotated, self._fitted)
        plain = isinstance(placed[0][1], Image.Image)
        page = image if plain else PreparedLabel(image, self.dpi, job.sheet.paper)
        self._last = (index, page)
        return page


def compose_page(
    sheet: Sheet,
    placed: Sequence[tuple[int, LabelImage]],
    dpi: float,
    outlines: bool = False,
    rotated: bool = False,
    fitted: FittedLabels | None = None,
) -> Image.Image:
    """One page: each (position, label image) at its place, exact to the
    pixel at dpi; round labels and CDs clipped to their shape. The page's
    size in mm travels with it (info["size_mm"]). fitted: the labels made
    to fit before (in a job of several pages)."""
    page = Image.new("RGB", (px(sheet.paper[0], dpi), px(sheet.paper[1], dpi)), "white")
    masks: dict[tuple[int, int], Image.Image | None] = {}
    size = (px(sheet.width, dpi), px(sheet.height, dpi))
    # the label as designed: turned on its side when the job is rotated
    designed = (size[1], size[0]) if rotated else size
    fitted = fitted if fitted is not None else FittedLabels()
    for position, label in placed:
        image = fitted.get(label, designed, dpi)
        image = image.rotate(90, expand=True) if rotated else image
        if image.size not in masks:
            masks[image.size] = shape_mask(sheet, image.size)
        left, top, _right, _bottom = sheet.rect(position)
        page.paste(image.convert("RGB"), (px(left, dpi), px(top, dpi)), masks[image.size])
    if outlines:
        draw_outlines(page, sheet, dpi)
    page.info["size_mm"] = sheet.paper
    return page


class FittedLabels:
    """The label images of a job made to fit their places, each once (the
    same image at every position when copies are printed). Only the last
    few are kept: a mail merge brings another image for every label."""

    KEEP = 4

    def __init__(self):
        self._done: list[tuple[LabelImage, tuple[int, int], Image.Image]] = []

    def get(self, label: LabelImage, size: tuple[int, int], dpi: float) -> Image.Image:
        for image, at, fitted in self._done:
            if image is label and at == size:
                return fitted
        fitted = fit_label(label, size, dpi)
        self._done = [*self._done[-(self.KEEP - 1) :], (label, size, fitted)]
        return fitted


def fit_label(label: LabelImage, size: tuple[int, int], dpi: float) -> Image.Image:
    """The label image in a box of size pixels, its shape kept (another
    shape: centred, white around it). A label of another size is rendered
    again if it says how (PreparedLabel.render_at), once, at the
    resolution at which its size in mm (size_mm) fits the box:
    areas of a PDF page and barcodes stay whole dots that a smooth resize
    would blur. Without that it is resized smoothly."""
    label = PreparedLabel.of(label)
    if abs(label.width - size[0]) <= 2 and abs(label.height - size[1]) <= 2:
        return label.image
    if label.render_at and label.size_mm:
        width_in, height_in = label.size_mm[0] / 25.4, label.size_mm[1] / 25.4
        again = label.render_at(min(size[0] / width_in, size[1] / height_in))
        image = PreparedLabel.of(again).image
    else:
        scale = min(size[0] / label.width, size[1] / label.height)
        shape = (max(1, round(label.width * scale)), max(1, round(label.height * scale)))
        image = label.image.resize(shape, Image.Resampling.LANCZOS)  # another resolution
    if image.size == size:
        return image
    fitted = Image.new(image.mode, size, "white")
    left, top = (size[0] - image.width) // 2, (size[1] - image.height) // 2
    fitted.paste(
        image.crop((max(0, -left), max(0, -top), image.width, image.height)),
        (max(0, left), max(0, top)),
    )
    fitted.info.update(image.info)
    return fitted


def shape_mask(sheet: Sheet, size: tuple[int, int]) -> Image.Image | None:
    """Where a label of this sheet is, in a box of size pixels: None for
    rectangles (printed to the edge, a little beyond the corners does no
    harm), the ellipse for round labels, the disc without its hole for CDs."""
    if sheet.shape == "rectangle":
        return None
    width, height = size
    mask = Image.new("L", size, 0)
    draw = ImageDraw.Draw(mask)
    if sheet.shape != "cd":
        draw.ellipse((0, 0, width - 1, height - 1), fill=255)
        return mask
    scale = width / sheet.width
    _circle(draw, width / 2, height / 2, sheet.disc * scale / 2, 255)
    if sheet.hole:
        _circle(draw, width / 2, height / 2, sheet.hole * scale / 2, 0)
    return mask


def _circle(draw: ImageDraw.ImageDraw, cx: float, cy: float, r: float, fill: int) -> None:
    draw.ellipse((cx - r, cy - r, cx + r - 1, cy + r - 1), fill=fill)


def draw_outlines(page: Image.Image, sheet: Sheet, dpi: float) -> None:
    """The outline of every label, as thin grey lines inside the label."""
    draw = ImageDraw.Draw(page)
    line = max(1, px(OUTLINE_MM, dpi))
    for index in range(sheet.count):
        left, top, right, bottom = (px(v, dpi) for v in sheet.rect(index))
        box = (left, top, right - 1, bottom - 1)
        if sheet.shape == "rectangle":
            radius = px(sheet.corner, dpi)
            draw.rounded_rectangle(box, radius, outline=OUTLINE_GREY, width=line)
        elif sheet.shape != "cd":
            draw.ellipse(box, outline=OUTLINE_GREY, width=line)
        else:
            _cd_outline(draw, sheet, box, dpi, line)


def _cd_outline(draw, sheet: Sheet, box, dpi: float, line: int) -> None:
    left, top, right, bottom = box
    cx, cy = (left + right + 1) / 2, (top + bottom + 1) / 2
    for diameter in (sheet.disc, sheet.hole):
        if diameter:
            r = px(diameter, dpi) / 2
            draw.ellipse(
                (cx - r, cy - r, cx + r - 1, cy + r - 1), outline=OUTLINE_GREY, width=line
            )
    if sheet.diameter:  # a business-card CD: its straight edges too
        draw.rectangle(box, outline=OUTLINE_GREY, width=line)


def clip_preview(image: Image.Image, sheet: Sheet, rotated: bool = False) -> Image.Image:
    """The label as it looks on the sheet: outside a round label's (or a
    CD's) shape white. image is the label as designed (turned if rotated)."""
    size = (image.height, image.width) if rotated else image.size
    mask = shape_mask(sheet, size)
    if mask is None:
        return image
    if rotated:
        mask = mask.rotate(-90, expand=True)
    blank = Image.new(image.mode, image.size, "white")
    return Image.composite(image, blank, mask)


def in_margins(
    sheet: Sheet,
    positions: Iterable[int],
    margins: tuple[float, float, float, float],
    inset_mm: float = 0.0,
) -> list[int]:
    """The positions whose content (the label inset by the safety margin)
    reaches into the paper's unprintable margins (top, right, bottom,
    left in mm): there it would be cut off."""
    top, right, bottom, left = (m - MARGIN_SLACK_MM for m in margins)
    width, height = sheet.paper
    found = []
    for index in sorted(set(positions)):
        if not 0 <= index < sheet.count:
            continue
        x0, y0, x1, y1 = sheet.rect(index)
        if (
            x0 + inset_mm < left
            or y0 + inset_mm < top
            or x1 - inset_mm > width - right
            or y1 - inset_mm > height - bottom
        ):
            found.append(index)
    return found

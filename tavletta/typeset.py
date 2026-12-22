"""Lay out and draw a text element with Pango and cairo: the font, line and
letter spacing, underline and strikethrough, wrapping, and what is drawn
around the letters (an outline, a shadow, a box or a frame, the text cut
out of its box when inverted). Fitting the size: tavletta.render.

Black-and-white printers get no anti-aliasing at all (crisp 1-bit text),
an outline and a shadow at least one printer dot wide, a solid shadow
kept apart from the letters by one dot (see mono_text()). Letter spacing
leaves out scripts whose letters join (CURSIVE).
"""

from __future__ import annotations

import re
import threading
from dataclasses import dataclass, replace

import cairo
import gi

gi.require_version("Pango", "1.0")
gi.require_version("PangoCairo", "1.0")
from gi.repository import GLib, Pango, PangoCairo  # noqa: E402
from PIL import Image  # noqa: E402

from tavletta import imagefx  # noqa: E402
from tavletta.model import TextElement  # noqa: E402
from tavletta.shapes import px, rounded_rect  # noqa: E402

# scripts whose letters join: letter spacing would tear them apart, so it
# is left out for their runs
CURSIVE = frozenset(
    GLib.UnicodeScript(value)
    for value in (
        GLib.UnicodeScript.ARABIC,
        GLib.UnicodeScript.SYRIAC,
        GLib.UnicodeScript.NKO,
        GLib.UnicodeScript.MONGOLIAN,
        GLib.UnicodeScript.MANDAIC,
        GLib.UnicodeScript.DEVANAGARI,
        GLib.UnicodeScript.BENGALI,
        GLib.UnicodeScript.GURMUKHI,
        GLib.UnicodeScript.GUJARATI,
        GLib.UnicodeScript.ORIYA,
        GLib.UnicodeScript.TAMIL,
        GLib.UnicodeScript.TELUGU,
        GLib.UnicodeScript.KANNADA,
        GLib.UnicodeScript.MALAYALAM,
        GLib.UnicodeScript.SINHALA,
        GLib.UnicodeScript.TIBETAN,
    )
)


NEUTRAL = frozenset(
    GLib.UnicodeScript(value)
    for value in (GLib.UnicodeScript.COMMON, GLib.UnicodeScript.INHERITED)
)


def _rgb(value: str, fallback: str = "#000000") -> tuple[float, float, float]:
    r, g, b = imagefx.rgb(value, fallback)
    return r / 255, g / 255, b / 255


def _hex(rgb: tuple[int, int, int]) -> str:
    return "#%02x%02x%02x" % rgb


def mono_text(element: TextElement, background: float = 255.0, red: bool = False) -> TextElement:
    """The element as a black-and-white printer prints it on a background
    of that brightness: each colour black or white against what lies behind
    it (imagefx.mono_ink), letters in a box and an outline always in the
    other ink than what they lie on, the shadow solid in the other ink
    than what lies behind."""
    box, behind = _mono_box(element, background, red)
    text = imagefx.mono_ink(imagefx.rgb(element.color), behind, red)
    if box and not element.inverted and _hex(text) == box:  # letters in their box's ink
        text = imagefx.opposite(text)
    outline = imagefx.mono_ink(imagefx.rgb(element.outline_color, "#ffffff"), behind, red)
    if outline == text:
        outline = imagefx.opposite(text)
    shadow = imagefx.opposite((255, 255, 255) if behind >= 128 else (0, 0, 0))
    return replace(
        element,
        color=box if element.inverted else _hex(text),
        outline_color=_hex(outline),
        box_color=box if element.box_color else "",
        shadow_color=_hex(shadow),
    )


def _mono_box(element: TextElement, background: float, red: bool) -> tuple[str, float]:
    """The box's ink ("" without a box) and the brightness behind the letters."""
    if not (element.inverted or element.box_color):
        return "", background
    colour = element.color if element.inverted else element.box_color
    ink = imagefx.mono_ink(imagefx.rgb(colour), background, red)
    return _hex(ink), imagefx.luma(ink)


@dataclass(frozen=True)
class Extras:
    """What is drawn around the letters, in printer dots."""

    outline: int = 0
    shadow: int = 0
    padding: int = 0
    frame: int = 0
    corner: int = 0
    boxed: bool = False  # a box or a frame around the text

    @property
    def pad(self) -> int:
        """Space on every side of the text's own extents."""
        return self.outline + (self.padding + self.frame if self.boxed else 0)

    def any(self) -> bool:
        return bool(self.outline or self.shadow or self.boxed)


def extras(element: TextElement, dpi: float) -> Extras:
    boxed = bool(element.inverted or element.box_color or element.frame_mm > 0)
    return Extras(
        outline=px(element.outline_mm, dpi),
        shadow=px(element.shadow_mm, dpi),
        padding=px(element.padding_mm, dpi) if boxed else 0,
        frame=px(element.frame_mm, dpi),
        corner=px(element.corner_mm, dpi),
        boxed=boxed,
    )


# pixels of an image cairo makes at most, wide or high
CAIRO_MAX = 32767

# names fontconfig always resolves to some font: never "missing"
GENERIC_FONTS = frozenset(
    {"sans", "sans-serif", "serif", "monospace", "mono", "system-ui", "cursive", "fantasy"}
)
# metric-compatible stand-ins fontconfig puts in for common office fonts
# (its 30-metric-aliases.conf): the same widths, so a label drawn with one
# looks as designed. A family resolved to one of these counts as installed.
# Only what fontconfig loads counts: a stand-in that is not installed is
# never loaded.
_SANS = frozenset({"liberation sans", "arimo", "albany amt"})
_SERIF = frozenset({"liberation serif", "tinos", "thorndale amt", "tex gyre termes"})
_MONO = frozenset({"liberation mono", "cousine", "cumberland amt", "tex gyre cursor"})
METRIC_ALIASES: dict[str, frozenset[str]] = {
    "arial": _SANS,
    "arial narrow": frozenset({"liberation sans narrow"}),
    "helvetica": _SANS | {"nimbus sans", "nimbus sans l", "tex gyre heros"},
    "times new roman": _SERIF,
    "times": _SERIF | {"nimbus roman", "nimbus roman no9 l"},
    "courier new": _MONO,
    "courier": _MONO | {"nimbus mono ps", "nimbus mono l"},
    "georgia": frozenset({"gelasio"}),
    "calibri": frozenset({"carlito"}),
    "cambria": frozenset({"caladea"}),
}
_fonts: dict[str, bool] = {}  # family (case folded) -> installed, per process
_fonts_lock = threading.Lock()


def font_installed(family: str) -> bool:
    """Whether fontconfig has the font a text asks for, or one of a list
    ("Source Sans 3, Sans"); else Pango silently draws it in another one.
    Generic names always count. Asked once per family and process: fonts
    added later count after a restart, as Pango keeps its font list."""
    names = [name.strip() for name in (family or "Sans").split(",") if name.strip()]
    return not names or any(_installed(name) for name in names)


def _installed(name: str) -> bool:
    key = name.casefold()
    if key in GENERIC_FONTS:
        return True
    with _fonts_lock:
        if key not in _fonts:
            _fonts[key] = _look_up(name)
        return _fonts[key]


def _look_up(name: str) -> bool:
    """A family of that name, or a font fontconfig finds for it whose family
    begins the name (a style named as a family: "Source Code Pro Bold") or
    is a metric-compatible stand-in for it (resolves_to)."""
    key = name.casefold()
    fontmap = PangoCairo.FontMap.get_default()
    if any(f.get_name().casefold() == key for f in fontmap.list_families()):
        return True
    desc = Pango.FontDescription()
    desc.set_family(name)
    font = fontmap.load_font(fontmap.create_context(), desc)
    if font is None:
        return False
    found = font.describe()
    family, weight = found.get_family() or "", int(found.get_weight())
    return resolves_to(key, family, weight, int(found.get_stretch()))


def resolves_to(
    asked: str, loaded: str, weight: int | None = None, stretch: int | None = None
) -> bool:
    """Whether the font fontconfig loaded for a family stands for it: the
    family itself, or a metric alias (Liberation Sans for Arial, Carlito
    for Calibri); also for a style named as a family ("Source Code Pro
    Bold", "Arial Bold", "Calibri Light"; _styled: "Arial Black" is
    another family unless the font loaded is that heavy, `weight`; "DejaVu
    Sans Condensed" counts if the font loaded is that narrow, `stretch`
    (Pango.Stretch), for the family itself only: a stand-in has the widths
    of the regular face): the alias of the longest family that begins the
    name ("Arial Narrow Bold": Arial Narrow's, not Arial's)."""
    asked, loaded = asked.casefold(), loaded.casefold()
    if not loaded:
        return False
    if _styled(asked, loaded, weight, stretch):
        return True
    families = [key for key in METRIC_ALIASES if _styled(asked, key, weight)]
    return bool(families) and loaded in METRIC_ALIASES[max(families, key=len)]


# the words of a style named as part of a family ("Arial Bold Italic",
# "Calibri Semi Bold"); not Rounded, Neue, Unicode: those are families of
# their own, of other widths
STYLE_WORDS = frozenset(
    {
        "regular",
        "normal",
        "book",
        "roman",
        "italic",
        "oblique",
        "bold",
        "semibold",
        "demibold",
        "medium",
        "light",
        "semilight",
        "thin",
        "extralight",
        "ultralight",
    }
)
# heavier than bold: Black and Heavy name families of their own too ("Arial
# Black"), so they count only when the font loaded is that heavy
HEAVY_WORDS = {"extrabold": 800, "ultrabold": 800, "black": 900, "heavy": 900}
# the width of a face ("DejaVu Sans Condensed"): counts only if the font
# loaded is narrower (-1) or wider (+1) than normal (Pango.Stretch)
WIDTH_WORDS = {
    "narrow": -1,
    "condensed": -1,
    "semicondensed": -1,
    "extracondensed": -1,
    "ultracondensed": -1,
    "expanded": 1,
    "semiexpanded": 1,
    "extraexpanded": 1,
    "ultraexpanded": 1,
}
_NORMAL_STRETCH = int(Pango.Stretch.NORMAL)
_PREFIXES = ("semi", "demi", "extra", "ultra")  # "Semi Bold" is "SemiBold"


def _style_words(rest: str) -> list[str]:
    words: list[str] = []
    for word in rest.replace("-", " ").split():
        if words and words[-1] in _PREFIXES:
            words[-1] += word
        else:
            words.append(word)
    return words


def _styled(
    asked: str, family: str, weight: int | None = None, stretch: int | None = None
) -> bool:
    """The (case folded) name is the family, or the family followed (after
    a space or a hyphen: "arial-bold") only by style words ("calibri
    light", "times new roman bold italic"): heavy ones only if `weight`
    is, width ones only if `stretch` is (None: never)."""
    if asked == family:
        return True
    if not asked.startswith(family) or asked[len(family)] not in " -":
        return False
    words = _style_words(asked[len(family) :])
    return bool(words) and all(_style_word(word, weight, stretch) for word in words)


def _style_word(word: str, weight: int | None, stretch: int | None) -> bool:
    if word in STYLE_WORDS:
        return True
    heavy = HEAVY_WORDS.get(word)
    if heavy is not None:
        return weight is not None and weight >= heavy - 50
    width = WIDTH_WORDS.get(word)
    if width is not None and stretch is not None:
        return (stretch - _NORMAL_STRETCH) * width > 0
    return False


# the weights Pango names; a font weight between them takes the nearest. By
# name: iterating over Pango.Weight needs PyGObject 3.52 (Debian 13 has 3.50)
WEIGHTS = sorted(
    int(getattr(Pango.Weight, name))
    for name in (
        "THIN",
        "ULTRALIGHT",
        "LIGHT",
        "SEMILIGHT",
        "BOOK",
        "NORMAL",
        "MEDIUM",
        "SEMIBOLD",
        "BOLD",
        "ULTRABOLD",
        "HEAVY",
        "ULTRAHEAVY",
    )
)


def weight(element: TextElement) -> Pango.Weight:
    """The element's font weight (TextElement.weight), else bold or regular."""
    if not element.weight:
        return Pango.Weight.BOLD if element.bold else Pango.Weight.NORMAL
    return Pango.Weight(min(WEIGHTS, key=lambda w: abs(w - element.weight)))


def layout(
    element: TextElement,
    size_px: float,
    antialias: bool = True,
    wrap_px: int | None = None,
    exact: bool = False,
) -> Pango.Layout:
    """exact: glyphs where the font puts them, not each on a whole pixel
    (the free layout: as wide as other label designers draw a text).
    Within limits (the print server) a text too long or of too many lines,
    as it is filled in, fails here (RenderTooLarge), before Pango sees it."""
    from tavletta.render import check_text  # render imports this module

    check_text(_shown(element))
    desc = Pango.FontDescription()
    # the family as it is: from_string() would read "Source Sans 3" as the
    # family "Source Sans" at size 3
    desc.set_family(element.font or "Sans")
    desc.set_weight(weight(element))
    desc.set_style(Pango.Style.ITALIC if element.italic else Pango.Style.NORMAL)
    desc.set_absolute_size(max(1.0, size_px) * Pango.SCALE)

    measure = cairo.ImageSurface(cairo.FORMAT_ARGB32, 1, 1)
    text = PangoCairo.create_layout(cairo.Context(measure))
    if not antialias:
        options = cairo.FontOptions()
        options.set_antialias(cairo.ANTIALIAS_NONE)
        options.set_hint_style(cairo.HINT_STYLE_FULL)
        PangoCairo.context_set_font_options(text.get_context(), options)
    if exact:
        text.get_context().set_round_glyph_positions(False)
        text.context_changed()
    text.set_font_description(desc)
    text.set_alignment(
        {
            "center": Pango.Alignment.CENTER,
            "right": Pango.Alignment.RIGHT,
        }.get(element.align, Pango.Alignment.LEFT)
    )
    attributes = _attributes(element, size_px)
    if attributes is not None:
        text.set_attributes(attributes)
    if element.line_spacing != 1.0:
        text.set_line_spacing(element.line_spacing)
    if wrap_px:
        text.set_width(max(1, wrap_px) * Pango.SCALE)
        text.set_wrap(Pango.WrapMode.WORD_CHAR)
    text.set_text(_shown(element), -1)
    return text


def _attributes(element: TextElement, size_px: float) -> Pango.AttrList | None:
    found = []
    if element.underline:
        found.append(Pango.attr_underline_new(Pango.Underline.SINGLE))
    if element.strikethrough:
        found.append(Pango.attr_strikethrough_new(True))
    if element.letter_spacing:
        spacing = round(size_px * element.letter_spacing / 100 * Pango.SCALE)
        for start, end in spaced_runs(_shown(element)):
            attribute = Pango.attr_letter_spacing_new(spacing)
            attribute.start_index, attribute.end_index = start, end
            found.append(attribute)
    if not found:
        return None
    attributes = Pango.AttrList()
    for attribute in found:
        attributes.insert(attribute)
    return attributes


def _shown(element: TextElement) -> str:
    # a trailing newline (easy to type) would add an empty line and halve the text
    return element.text.rstrip("\n") or " "


def spaced_runs(text: str) -> list[tuple[int, int]]:
    """Byte ranges (UTF-8, as Pango counts) of the text outside cursive
    scripts: only these get letter spacing."""
    runs: list[tuple[int, int]] = []
    start = position = 0
    cursive = False
    for char in text:
        size = len(char.encode())
        script = GLib.unichar_get_script(char)
        if script not in NEUTRAL:  # spaces and marks go with the letters before
            cursive = script in CURSIVE
        if cursive:
            if position > start:
                runs.append((start, position))
            start = position + size
        position += size
    if position > start:
        runs.append((start, position))
    return runs


LINE_SEPARATOR = "\u2028"  # a new line within a paragraph


def wrapped_lines(
    element: TextElement, size_px: float, antialias: bool, wrap_px: int | None
) -> list[str]:
    """The lines of the text as it is wrapped at this size."""
    return re.split("[\n%s]" % LINE_SEPARATOR, broken_text(element, size_px, antialias, wrap_px))


def broken_text(element: TextElement, size_px: float, antialias: bool, wrap_px: int | None) -> str:
    """The text with the line breaks it gets when wrapped at this size. A
    line that is wrapped ends with LINE_SEPARATOR, not a line feed: Pango
    takes the direction (and so the side and the order of the words) from
    the first letter of a paragraph, and the lines of one keep together."""
    text = layout(element, size_px, antialias, wrap_px)
    raw = _shown(element).encode()
    starts = [line.start_index for line in text.get_lines_readonly()]
    lines = []
    for start, end in zip(starts, starts[1:], strict=False):
        line = raw[start:end].decode()
        ends = "\n" if line.endswith(("\n", "\r", "\u2029")) else LINE_SEPARATOR
        lines.append(line.rstrip() + ends)
    return "".join(lines) + raw[starts[-1] :].decode().rstrip()


def size_of(element: TextElement, size_px: float, dpi: float, antialias: bool, wrap_px) -> tuple:
    """(width, height) of the block, turned as it will be printed."""
    _ink, logical = layout(element, size_px, antialias, wrap_px).get_pixel_extents()
    extra = extras(element, dpi)
    w = max(1, logical.width) + 2 * extra.pad + extra.shadow
    h = max(1, logical.height) + 2 * extra.pad + extra.shadow
    return (h, w) if element.rotation in (90, 270) else (w, h)


def block(
    element: TextElement,
    size_px: float,
    dpi: float,
    antialias: bool = True,
    wrap_px: int | None = None,
    exact: bool = False,
) -> Image.Image:
    """The text laid out into RGBA, turned as it will be printed; without
    anti-aliasing every pixel is either ink or not. exact: see layout()."""
    text = layout(element, size_px, antialias, wrap_px, exact)
    _ink, logical = text.get_pixel_extents()
    extra = extras(element, dpi)
    width = max(1, logical.width) + 2 * extra.pad + extra.shadow
    height = max(1, logical.height) + 2 * extra.pad + extra.shadow
    from tavletta.render import ElementError, check_size  # render imports this module

    # cairo cannot make the image: a line too long, or too many lines
    if width > CAIRO_MAX:
        raise ElementError("text_too_long")
    if height > CAIRO_MAX:
        raise ElementError("text_too_tall")
    check_size(width, height)  # within limits (the print server)
    surface = cairo.ImageSurface(cairo.FORMAT_ARGB32, width, height)
    ctx = cairo.Context(surface)
    if not antialias:
        ctx.set_antialias(cairo.ANTIALIAS_NONE)
    origin = (extra.pad - logical.x, extra.pad - logical.y)
    if extra.any():
        _decorate(ctx, text, element, extra, (width, height), origin)
        if extra.shadow and not extra.outline and not antialias:
            _gap(ctx, text, element, origin)
    ctx.set_source_rgb(*_rgb(element.color))
    if element.inverted:  # cut out of the box: the label shows through
        ctx.set_operator(cairo.OPERATOR_CLEAR)
    ctx.move_to(*origin)
    PangoCairo.update_layout(ctx, text)
    PangoCairo.show_layout(ctx, text)
    surface.flush()
    img = Image.frombuffer(
        "RGBA", (width, height), bytes(surface.get_data()), "raw", "BGRa", surface.get_stride(), 1
    ).copy()
    return _turned(img, element.rotation)


def _gap(ctx, text, element: TextElement, origin) -> None:
    """Black and white: one dot of what lies behind between the letters and
    their solid shadow, so the letters do not look fatter."""
    ctx.save()
    behind = element.color if element.inverted else element.box_color
    if behind:
        ctx.set_source_rgb(*_rgb(behind))
    else:  # the label shows through
        ctx.set_operator(cairo.OPERATOR_CLEAR)
    ctx.move_to(*origin)
    PangoCairo.layout_path(ctx, text)
    ctx.set_line_width(2)  # one dot outside the letters
    ctx.set_line_join(cairo.LINE_JOIN_ROUND)
    ctx.stroke()
    ctx.restore()


def _turned(img: Image.Image, rotation: int) -> Image.Image:
    turns = {
        90: Image.Transpose.ROTATE_270,  # clockwise; Pillow turns the other way
        180: Image.Transpose.ROTATE_180,
        270: Image.Transpose.ROTATE_90,
    }
    return img.transpose(turns[rotation]) if rotation in turns else img


def _decorate(ctx, text, element: TextElement, extra: Extras, size, origin) -> None:
    """Box, frame, shadow and outline, under the letters."""
    width, height = size
    box_w, box_h = width - extra.shadow, height - extra.shadow
    fill = element.color if element.inverted else element.box_color
    if fill:
        rounded_rect(ctx, 0, 0, box_w, box_h, extra.corner)
        ctx.set_source_rgb(*_rgb(fill))
        ctx.fill()
    if extra.frame and not element.inverted:
        half = extra.frame / 2
        rounded_rect(
            ctx, half, half, box_w - extra.frame, box_h - extra.frame, max(0, extra.corner - half)
        )
        ctx.set_source_rgb(*_rgb(element.color))
        ctx.set_line_width(extra.frame)
        ctx.stroke()
    if extra.shadow:
        ctx.move_to(origin[0] + extra.shadow, origin[1] + extra.shadow)
        PangoCairo.layout_path(ctx, text)
        ctx.set_source_rgb(*_rgb(element.shadow_color, "#808080"))
        ctx.fill()
    if extra.outline:
        ctx.move_to(*origin)
        PangoCairo.layout_path(ctx, text)
        ctx.set_source_rgb(*_rgb(element.outline_color, "#ffffff"))
        ctx.set_line_width(2 * extra.outline)  # half of it lies under the letters
        ctx.set_line_join(cairo.LINE_JOIN_ROUND)
        ctx.stroke()

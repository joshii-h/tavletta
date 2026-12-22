"""The GTK window in the test process: the texts of the interface: warnings, errors, names, documentation links.

Real widgets, faked printer and dialogs (conftest.gui_env); config, settings
and templates live in tmp_path.
"""

from __future__ import annotations

import ast
import errno
import os
from datetime import date, timedelta
from pathlib import Path

import pytest
from gui import (
    gtk_available,
    png_file,
    with_cassette,
)

pytestmark = pytest.mark.gui
if not gtk_available():
    pytest.skip("no display for GTK", allow_module_level=True)

gi = pytest.importorskip("gi")
gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")

from tavletta import i18n, texts  # noqa: E402
from tavletta.backends.base import (  # noqa: E402
    BadCassette,
    CoverOpen,
    LabelTooLong,
    NoCassette,
    PaperJam,
    PortClosed,
    PrinterBusy,
    PrinterError,
    PrinterInfo,
    PrinterNotFound,
    PrinterTimeout,
    PrintOptions,
    PrintResult,
    UsbNotFound,
)
from tavletta.model import CodeElement, ImageElement, ShapeElement, TextElement  # noqa: E402
from tavletta.ui import widgets  # noqa: E402
from tavletta.units import INCHES, MILLIMETRES  # noqa: E402

# --- small helpers of the interface ------------------------------------------------------


def test_colour_conversion():
    rgba = widgets.hex_to_rgba("#ff8000")
    assert widgets.rgba_to_hex(rgba) == "#ff8000"
    assert widgets.rgba_to_hex(widgets.hex_to_rgba("not a colour")) == "#000000"


def test_element_titles_and_icons():
    assert texts.element_title(TextElement(text="Erste Zeile\nzweite")) == "Erste Zeile"
    assert texts.element_title(TextElement(text="x" * 60)) == "x" * 40
    assert texts.element_title(TextElement(text="")) == "Text"
    assert texts.element_title(ImageElement(name="foto.png")) == "foto.png"
    assert texts.element_title(ImageElement()) == "Image"
    # the code content is isolated so it stays intact inside right-to-left text
    assert (
        texts.element_title(CodeElement(data="y" * 50)) == "QR code: \u2068" + "y" * 30 + "\u2069"
    )
    assert (
        texts.element_title(CodeElement(data="123", symbology="ean13"))
        == "EAN-13: \u2068123\u2069"
    )
    assert texts.element_icon(TextElement()) == "format-text-bold-symbolic"
    assert texts.element_icon(ImageElement()) == "image-x-generic-symbolic"
    assert texts.element_icon(CodeElement()) == "view-grid-symbolic"


def test_image_from_path(tmp_path):
    element = texts.image_from_path(str(png_file(tmp_path / "a.png")))
    assert element.name == "a.png" and element.raw()[:4] == b"\x89PNG"
    with pytest.raises(ValueError, match="Only local files"):
        texts.image_from_path(None)
    (tmp_path / "notes.txt").write_text("hello")
    with pytest.raises(ValueError, match="notes.txt\u2069 is not an image Tavletta can use"):
        texts.image_from_path(str(tmp_path / "notes.txt"))


def test_an_image_file_is_read_once_and_only_a_regular_one(tmp_path, monkeypatch):
    """A FIFO named like an image does not block the window; a file too
    large to embed says so, not that it is no image."""
    from tavletta import imageformats, model

    fifo = tmp_path / "pipe.png"
    os.mkfifo(fifo)  # nobody writes: an open that waits would hang
    with pytest.raises(ValueError, match="is not an image"):
        texts.image_from_path(str(fifo))
    assert not imageformats.is_image(fifo)
    path = png_file(tmp_path / "big.png")
    monkeypatch.setattr(model, "MAX_EMBEDDED_BYTES", 2**20)
    path.write_bytes(path.read_bytes() + bytes(2**20))  # a PNG with junk after it
    with pytest.raises(
        ValueError, match="big.png\u2069 is too large to put on a label: at most 1 MB"
    ):
        texts.image_from_path(str(path))
    opened = []
    real = model.read_limited
    monkeypatch.setattr(model, "read_limited", lambda *a: opened.append(a) or real(*a))
    monkeypatch.setattr(texts.Image, "open", _only_bytes(texts.Image.open))
    assert texts.image_from_path(str(png_file(tmp_path / "a.png"))).name == "a.png"
    assert len(opened) == 1  # read once, and Pillow gets what was read


def _only_bytes(real_open):
    """Image.open that refuses a file name: only what was read already."""

    def opener(source, *args, **kwargs):
        assert not isinstance(source, (str, os.PathLike)), "opened by its name again"
        return real_open(source, *args, **kwargs)

    return opener


@pytest.mark.parametrize("suffix", ["ico", "ppm", "tga", "eps"])
def test_image_formats_a_label_cannot_embed(tmp_path, suffix):
    """Formats Pillow reads but a label may not embed (the renderer would
    draw a placeholder): refused when imported, saying which can be used."""
    from PIL import Image

    path = tmp_path / ("a." + suffix)
    Image.new("RGB", (16, 16), "red").save(path)
    with pytest.raises(ValueError) as refused:
        texts.image_from_path(str(path))
    assert "PNG, JPEG, GIF, BMP, WebP, TIFF" in str(refused.value)


# --- messages ---------------------------------------------------------------------------


def test_warning_texts():
    from tavletta.render import RenderWarning

    expected = {
        "code_empty": "Element 2: the code is empty",
        "ean13_digits": "Element 2: EAN-13 needs exactly 12 digits",
        "ean13_check": "Element 2: the EAN-13 check digit is wrong",
        "code128_charset": "Element 2: Code 128 only accepts Latin letters, digits and punctuation",
        "image_unreadable": "Element 2: the image cannot be read",
        "element_failed": "Element 2 cannot be drawn",
    }
    for key, text in expected.items():
        assert texts.warning_text(RenderWarning(key, {"n": 2})) == text
    assert texts.warning_text(RenderWarning("no_room")) == (
        "Safety margin, border, its inset and edge spacing leave no room – reduce them"
    )
    assert texts.warning_text(RenderWarning("fixed_too_short")) == (
        "The fixed length is shorter than the spacing – increase it"
    )
    assert texts.warning_text(RenderWarning("background_unreadable")) == (
        "The background image cannot be read"
    )
    assert texts.warning_text(RenderWarning("from_the_future")) == "from_the_future"
    gs1 = RenderWarning("gs1_check", {"n": 1, "ai": "01"})
    assert texts.warning_text(gs1) == (
        "Element 1: the check digit of application identifier (01) is wrong"
    )
    code39 = texts.warning_text(RenderWarning("code39_charset", {"n": 3}))
    assert code39.endswith("spaces and - . $ / + %")  # %% in the message


def test_every_code_problem_has_a_text_and_every_type_help():
    from tavletta import codes, model
    from tavletta.render import RenderWarning

    keys = {key for _length, key in codes.DIGITS.values()}
    keys |= {key for _chars, key in codes.CHARSETS.values()}
    keys |= {"code_empty", "code_check", "ean13_check", "gs1_syntax", "gs1_value"}
    keys |= {"gs1_check", "code_too_long", "code_invalid", "code_unavailable"}
    keys |= set(codes.GS1_ERRORS.values())
    for key in keys:
        assert texts.warning_text(RenderWarning(key, {"n": 1, "ai": "10"})) != key
    assert sorted(key for key, _name in texts.symbology_items()) == sorted(model.SYMBOLOGIES)
    assert all(map(texts.symbology_help, model.SYMBOLOGIES))


@pytest.mark.parametrize(
    "error, start",
    [
        (PrinterNotFound(), "The printer cannot be found."),
        (PrinterTimeout(), "The printer does not answer."),
        (PortClosed(), "The printer refuses the connection."),
        (NoCassette(), "No cassette is inserted."),
        (CoverOpen(), "The printer's cover is open."),
        (PaperJam(), "The label is jammed."),
        (BadCassette(), "The cassette is not recognised."),
        (PrinterBusy(), "The printer is busy."),
        (PrinterError("SEQUENCE ERROR"), "The printer reported a problem."),
        (OSError("anything else"), "The printer reported a problem."),
    ],
)
def test_printer_error_texts(error, start):
    text = texts.printer_error_text(error, MILLIMETRES)
    assert text.startswith(start)
    assert "SEQUENCE" not in text and "anything" not in text  # details stay out


def test_printer_error_too_long_uses_the_unit():
    error = LabelTooLong("17.5 in", max_mm=431.8)
    assert texts.printer_error_text(error, MILLIMETRES) == (
        "The label is too long for this printer: at most 431.8 mm."
    )
    assert texts.printer_error_text(error, INCHES).endswith("at most 17.00 in.")


def test_stage_texts():
    assert texts.stage_text("PREHEATING") == "Warming up…"
    assert texts.stage_text("COOLDOWN") == "Cooling down…"
    assert texts.stage_text("CLEANING") == "Cleaning…"
    assert texts.stage_text("READY_FOR_CUT") == "Swipe the printer's panel to cut the label"
    assert texts.stage_text("PRINTING") is None and texts.stage_text("") is None
    # the system printer waits for these to be fixed
    assert texts.stage_text("OUT_OF_PAPER") == "Out of paper – load paper to continue"
    assert texts.stage_text("COVER_OPEN") == "Cover open – close it to continue"
    assert texts.stage_text("MEDIA_JAM") == "Paper jammed – remove it to continue"


def test_label_and_save_error_texts():
    from tavletta.model import LabelError

    assert texts.label_error_text(LabelError("not_label", "x"), "a.tavletta") == (
        "a.tavletta is not a Tavletta label"
    )
    assert texts.label_error_text(LabelError("newer", "x"), "a.tavletta") == (
        "This label needs a newer version of Tavletta"
    )
    assert texts.label_error_text(LabelError("damaged", "x"), "a.tavletta") == (
        "The file is damaged: a.tavletta"
    )
    for code in (errno.EACCES, errno.EPERM, errno.EROFS):
        assert texts.save_error_text(OSError(code, "x"), "a") == (
            "Cannot save a: no permission to write there"
        )
    for code in (errno.ENOSPC, errno.EDQUOT):
        assert texts.save_error_text(OSError(code, "x"), "a") == "Cannot save a: the disk is full"
    assert texts.save_error_text(OSError(errno.EIO, "x"), "a") == "Cannot save a"


def test_cassette_age_hint():
    today = date(2026, 11, 5)
    assert texts.cassette_age_hint(with_cassette(date(2018, 5, 29)), today) == (
        "This cassette seems to be from May 2018. Old ZINK paper prints paler colours."
    )
    assert texts.cassette_age_hint(with_cassette(today - timedelta(days=731)), today)
    assert texts.cassette_age_hint(with_cassette(today - timedelta(days=730)), today) is None
    assert texts.cassette_age_hint(with_cassette(None), today) is None
    assert texts.cassette_age_hint(PrinterInfo("Wedge", 25, None, None, "IDLE"), today) is None
    assert texts.cassette_age_hint(None, today) is None
    assert [i18n.month_name(m) for m in (1, 12)] == ["January", "December"]


def test_month_names_have_a_context(monkeypatch):
    class Catalog:
        def pgettext(self, context, message):
            return "%s|%s" % (context, message)

    monkeypatch.setattr(i18n, "TRANSLATION", Catalog())
    assert i18n.month_name(5) == "month name|May"


@pytest.mark.parametrize(
    "code, start",
    [
        ("too_wide", "The label is too wide for this printer: at most 105.6 mm."),
        ("out_of_labels", "The printer is out of labels."),
        ("head_open", "The print head is open."),
        ("label_not_found", "The printer cannot find the next label."),
        ("ribbon", "There is a problem with the ribbon."),
        ("ribbon_out", "The printer finds no ribbon. Load a ribbon and try again."),
        ("ribbon_direct", "A ribbon is loaded, but the printer prints without it"),
        ("paused", "The printer is paused."),
    ],
)
def test_die_cut_error_texts(code, start):
    assert texts.code_text(code, MILLIMETRES, 105.6).startswith(start)


def test_docs_url_follows_the_interface_language():
    class Catalog:
        def __init__(self, language):
            self._language = language

        def info(self):
            return {"language": self._language}

    site = "https://tavletta.joshuahirsig.xyz/"
    assert i18n.docs_url(Catalog("de")) == site + "de/"
    assert i18n.docs_url(Catalog("de_CH")) == site + "de/"
    assert i18n.docs_url(Catalog("ja")) == site + "ja/"
    assert i18n.docs_url(Catalog("pt_BR")) == site + "pt_BR/"
    # no documentation in that language yet: English
    assert i18n.docs_url(Catalog("sr")) == site + "en/"
    assert i18n.docs_url(object()) == site + "en/"


@pytest.mark.parametrize(
    "language, docs",
    [
        ("pt_BR", "pt_BR"),
        ("pt_PT", "pt"),
        ("pt", "pt"),
        ("zh_TW", "zh_TW"),
        ("zh_HK", "zh_HK"),
        ("zh_MO", "zh_HK"),
        ("zh_CN", "zh_CN"),
        ("zh_SG", "zh_CN"),
        ("zh", "zh_CN"),
        ("zh-Hant-TW", "zh_TW"),
        ("zh-Hant-HK", "zh_HK"),
        ("zh-Hant", "zh_TW"),
        ("zh_Hant", "zh_TW"),
        ("zh-Hans", "zh_CN"),
        ("zh-hans-SG", "zh_CN"),
        ("fr_CA.UTF-8", "fr"),
        ("de_CH", "de"),
        ("en_GB", "en"),
        ("sr@latin", "en"),
        ("", "en"),
    ],
)
def test_docs_language_knows_regions(language, docs):
    assert i18n.docs_language(language) == docs


def test_docs_languages_are_the_website_languages():
    site_po = Path(__file__).resolve().parent.parent / "site" / "po"
    website = {"en"} | {path.stem for path in site_po.glob("*.po")}
    assert len(website) >= 27
    assert website == i18n.DOCS_LANGUAGES


def test_month_year_is_one_translatable_pattern():
    assert i18n.month_year(5, 2018) == "May 2018"


def test_system_printer_has_a_translated_name_and_paper_texts():
    from tavletta.backends import get_backend

    assert texts.backend_name(get_backend("system")) == "System printer (CUPS, IPP)"
    assert texts.backend_name(get_backend("cab")) == get_backend("cab").name
    for code, start in (
        ("out_of_paper", "The printer is out of paper."),
        ("media_jam", "The paper is jammed."),
        ("supplies", "The printer is out of toner or ink."),
        ("job_held", "The print job was held in the queue"),
        ("job_canceled", "The print job was canceled at the printer or in the queue."),
    ):
        assert texts.code_text(code, MILLIMETRES).startswith(start)


def test_a_partly_printed_job_says_how_many_labels_came_out():
    error = PrinterError("aborted", printed=2, copies=5)
    assert texts.printer_error_text(error, MILLIMETRES) == (
        "The printer reported a problem. Switch it off and on again, then try once more. "
        "Labels already printed: 2 of 5."
    )
    assert "already printed" not in texts.printer_error_text(PrinterError("x"), MILLIMETRES)
    sheets = PrinterError("aborted", printed=10, copies=23, pages=True)
    assert texts.printer_error_text(sheets, MILLIMETRES).endswith(
        "Sheets already printed: 10 of 23."
    )


def test_a_busy_printer_with_canceled_queued_labels():
    error = PrinterBusy("0x0507", printed=1, copies=4, queue_canceled=True)
    assert texts.printer_error_text(error, MILLIMETRES) == (
        "The printer is busy. Wait a moment and try again. Labels already printed: 1 of 4. "
        "The labels still waiting in the queue were canceled."
    )


def test_canceled_queued_sheets_are_called_sheets():
    error = PrinterBusy("0x0507", printed=1, copies=4, pages=True, queue_canceled=True)
    assert texts.printer_error_text(error, MILLIMETRES) == (
        "The printer is busy. Wait a moment and try again. Sheets already printed: 1 of 4. "
        "The sheets still waiting in the queue were canceled."
    )


def test_usb_permission_text_says_what_to_do():
    text = texts.code_text("usb_permission", MILLIMETRES)
    assert "“lp”" in text and "usermod -aG lp" in text


def test_a_usb_printer_not_found_gets_usb_advice():
    text = texts.printer_error_text(UsbNotFound("no USB printer"), MILLIMETRES)
    assert "cable" in text and "IP address" not in text
    assert "usb_not_found" in texts.CONNECTION_ERRORS  # "Printer not reachable"


def test_a_printer_that_stopped_taking_data_needs_attention():
    from tavletta.backends.base import PrinterStalled

    text = texts.printer_error_text(PrinterStalled("stopped taking data"), MILLIMETRES)
    assert text.startswith("The printer stopped taking data.")
    assert text != texts.code_text("timeout", MILLIMETRES)  # not "does not answer"
    assert "stalled" not in texts.CONNECTION_ERRORS  # reachable: "Printer needs attention"


# --- the language of each request (the print server) -------------------------------------


def test_names_in_a_message_are_in_the_language_asked_for(monkeypatch):
    """The names of modes, settings and choices were translated when the
    module was imported: the server put those of its own language into the
    message of a request in another."""

    class Catalog(i18n.gettext.NullTranslations):
        def gettext(self, message):
            return "de|" + message

    monkeypatch.setattr(i18n, "translation_for", lambda languages: Catalog())
    options, result = PrintOptions(mode="vivid"), PrintResult(mode="bw", reason="roll")
    with i18n.language("de"):
        assert "“de|Black and white (sharper)”" in texts.printed_remark(options, result)
        ribbon = texts.code_text("ribbon_out", MILLIMETRES)
        assert "“de|Thermal direct” under “de|Print method”" in ribbon
        assert "“de|Labels per job”" in texts.code_text("out_of_memory", MILLIMETRES)
        assert "“de|Resolution”" in texts.code_text("resolution", MILLIMETRES)
        assert texts.element_title(ShapeElement(shape="line")) == "de|Line"
    assert texts.mode_name("bw") == "Black and white (sharper)"  # the system language again


def test_nothing_is_translated_when_a_module_is_imported():
    """Such a text would keep the language of the import (above)."""
    translating = ("_", "ngettext", "pgettext")

    def calls(node):
        """The translations in code that runs on import: not in functions."""
        for child in ast.iter_child_nodes(node):
            if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)):
                continue
            if isinstance(child, ast.Call) and getattr(child.func, "id", "") in translating:
                yield child.lineno
            yield from calls(child)

    package = Path(texts.__file__).parent
    found = [
        "%s:%d" % (path.relative_to(package), line)
        for path in sorted(package.rglob("*.py"))
        for line in calls(ast.parse(path.read_text(encoding="utf-8")))
    ]
    assert not found

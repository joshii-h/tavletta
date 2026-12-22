"""The shipping label dialog and its place in the window: real widgets,
faked file dialog and printer (see conftest.gui_env)."""

from __future__ import annotations

import base64
import threading

import pytest
from gui import drop, find, gtk_available, idle_for, one, pump, render_now, respond, toast_titles
from shipping_samples import A4, LABEL, a4_pdf, encode, needs_poppler, page_image

pytestmark = pytest.mark.gui
if not gtk_available():
    pytest.skip("no display for GTK", allow_module_level=True)

import cairo  # noqa: E402
from gi.repository import Adw, Gio, GLib, Gtk  # noqa: E402

from tavletta import texts  # noqa: E402
from tavletta.model import Label, PageElement, TextElement  # noqa: E402
from tavletta.shipping import detect, source  # noqa: E402
from tavletta.shipping.detect import Detection  # noqa: E402
from tavletta.shipping.source import SourceError  # noqa: E402
from tavletta.shipping.targets import TARGETS, Target  # noqa: E402
from tavletta.texts import detection_hint, target_name  # noqa: E402
from tavletta.ui import shipping  # noqa: E402
from tavletta.units import INCHES, MILLIMETRES  # noqa: E402


@pytest.fixture
def sample_pdf(tmp_path):
    path = tmp_path / "parcel.pdf"
    path.write_bytes(a4_pdf("top-left", pages=2))
    return path


@pytest.fixture
def sample_png(tmp_path):
    path = tmp_path / "parcel.png"
    path.write_bytes(encode(page_image("top", 60)))
    return path


@pytest.fixture
def die_cut_window(window, die_cut):
    window.set_backend("fake-die-cut")
    pump()
    window.document.dirty = False
    return window


def open_dialog(window, path) -> shipping.ShippingDialog:
    """The dialog for path; other dialogs the window shows meanwhile (a
    printer chooser after the search in the background) do not count."""
    shown = []
    present = window.present_dialog

    def recording(dialog):
        shown.append(dialog)
        present(dialog)

    window.present_dialog = recording
    try:
        window.files.shipping_from(path)
        pump()
    finally:
        window.present_dialog = present
    dialogs = [d for d in shown if isinstance(d, shipping.ShippingDialog)]
    assert len(dialogs) == 1
    window.last_dialog = dialogs[0]
    return dialogs[0]


def stored(dialog):
    """Wait for the background copies of the pages, then the main loop."""
    for thread in list(dialog._storage_threads.values()):
        thread.join()
    pump()


def sized(view, width=500, height=700):
    """A crop view laid out at a fixed size (the dialog is not mapped in tests)."""
    view.get_width = lambda: width
    view.get_height = lambda: height
    return view


# --- texts ----------------------------------------------------------------------------


def test_target_names():
    assert target_name(TARGETS[0], MILLIMETRES) == "4 × 6″ (101.6 × 152.4 mm)"
    assert target_name(TARGETS[1], MILLIMETRES) == "100 × 150 mm"
    assert target_name(TARGETS[3], MILLIMETRES) == "A6 (105 × 148 mm)"
    assert target_name(TARGETS[-1], MILLIMETRES) == "Endless, 62 mm wide"
    assert target_name(Target("tape", 25), INCHES) == "Endless, 1″ wide"


def test_detection_hints():
    certain = detection_hint(Detection(detect.FULL, "frame"))
    assert certain == detection_hint(None)
    assert "Several areas" in detection_hint(Detection(detect.FULL, "block", certain=False))
    assert "Several areas" in detection_hint(Detection(detect.FULL, "frame", certain=False))
    assert "Everything printed" in detection_hint(Detection(detect.FULL, "content"))
    assert "Nothing" in detection_hint(Detection(detect.FULL, "none", certain=False))


def test_source_error_texts():
    assert "Poppler" in texts.source_error_text(SourceError("no_pdf"), "a.pdf")
    assert texts.source_error_text(SourceError("unreadable"), "a.pdf") == "Cannot open a.pdf"


def test_page_element_texts():
    element = PageElement(name="parcel.pdf")
    assert texts.element_title(element) == "parcel.pdf"
    assert texts.element_title(PageElement()) == "Shipping label"
    assert texts.element_icon(element) == "x-office-document-symbolic"
    from tavletta.render import RenderWarning

    assert "cannot be read" in texts.warning_text(RenderWarning("page_unreadable", {"n": 1}))
    assert "Poppler" in texts.warning_text(RenderWarning("pdf_missing", {"n": 2}))


# --- opening ----------------------------------------------------------------------------


@needs_poppler
def test_menu_opens_the_dialog(die_cut_window, file_dialog, sample_pdf):
    file_dialog.result = sample_pdf
    die_cut_window.activate_action("win.shipping", None)
    pump()
    assert file_dialog.instances[-1].kwargs["title"] == "Open shipping label"
    dialog = die_cut_window.last_dialog
    assert isinstance(dialog, shipping.ShippingDialog)
    assert dialog.detection.how == "frame"
    dialog.close()


def test_menu_cancelled_or_not_local(window, file_dialog):
    file_dialog.result = GLib.Error("Dismissed by user")
    window.files.open_shipping()
    file_dialog.result = "https://example.org/label.pdf"
    window.files.open_shipping()
    pump()
    assert toast_titles(window) == ["Only local files can be used"]
    assert not isinstance(window.last_dialog, shipping.ShippingDialog)


def test_menu_asks_before_discarding(window, file_dialog, sample_png):
    window.document.change(margin_mm=4.0)
    file_dialog.result = sample_png
    window.files.open_shipping()
    pump()
    assert file_dialog.instances[-1].method is None
    respond(window.get_visible_dialog(), "discard")
    assert file_dialog.instances[-1].method == "open"
    window.last_dialog.close()


def test_unusable_files(window, tmp_path, monkeypatch):
    window.files.shipping_from(tmp_path / "missing.pdf")
    (tmp_path / "notes.txt").write_text("not a label")
    window.files.shipping_from(tmp_path / "notes.txt")

    def no_poppler(*_args):
        raise SourceError("no_pdf", "Poppler missing")

    monkeypatch.setattr("tavletta.ui.files.page_info", no_poppler)
    window.files.shipping_from(tmp_path / "notes.txt")
    assert toast_titles(window) == [
        "Cannot open missing.pdf",
        "Cannot open notes.txt",
        "PDF files need Poppler (poppler-glib), which is not installed",
    ]


@needs_poppler
def test_drop_pdf(die_cut_window, sample_pdf):
    assert drop(die_cut_window, Gio.File.new_for_path(str(sample_pdf))) is True
    pump()
    assert isinstance(die_cut_window.last_dialog, shipping.ShippingDialog)
    die_cut_window.last_dialog.close()


# --- the dialog -------------------------------------------------------------------------


@needs_poppler
def test_create_label_from_pdf(die_cut_window, sample_pdf):
    dialog = open_dialog(die_cut_window, sample_pdf)
    # two pages: a page row; cab: no A4
    one(dialog, Adw.SpinRow, title="Page")
    size_row = one(dialog, Adw.ComboRow, title="Label size")
    names = [size_row.get_model().get_string(i) for i in range(size_row.get_model().get_n_items())]
    assert names[0].startswith("4 × 6″") and not any(n.startswith("A4") for n in names)
    assert dialog.element.rotation == 0
    assert dialog.result.get_paintable() is not None
    dialog.done_button.emit("clicked")
    pump()
    label = die_cut_window.label
    assert label.media_size() == (101.6, 152.4)
    element = label.elements[0]
    assert isinstance(element, PageElement) and element.name == "parcel.pdf"
    # only the chosen page is in the label (and so in the saved file)
    assert source.page_info(element.data).pages == 1 and element.page == 0
    x, y, w, h = element.crop
    assert x <= 30 / A4[0] and x + w >= (30 + LABEL[0]) / A4[0]
    assert die_cut_window.document.dirty and die_cut_window.document.path is None
    render_now(die_cut_window)
    assert die_cut_window.renderer.rendered and not die_cut_window.renderer.rendered.warnings


def test_sideways_image_is_turned_upright(die_cut_window, sample_png):
    dialog = open_dialog(die_cut_window, sample_png)
    assert not find(dialog, Adw.SpinRow, title="Page")  # an image has one page
    assert dialog.detection.how == "frame"
    assert dialog.element.rotation == 90
    # rotating by hand: the detection no longer turns it
    dialog.rotate(90)
    assert dialog.element.rotation == 180
    dialog.find()
    assert dialog.element.rotation == 180
    dialog.rotate(-90)
    dialog.rotate(-90)
    dialog.rotate(-90)
    assert dialog.element.rotation == 270
    dialog.close()


def test_targets_fit_and_suggestions(window, page_printer, sample_png):
    window.set_backend("fake-pages")
    pump()
    window.document.dirty = False
    dialog = open_dialog(window, sample_png)
    size_row = one(dialog, Adw.ComboRow, title="Label size")
    keys = [t.key for t in dialog.targets]
    size_row.set_selected(keys.index("roll62"))
    assert dialog.target.key == "roll62"
    one(dialog, Adw.ComboRow, title="Scale").set_selected(1)
    assert dialog.element.fit == "fill"
    candidates = dialog.detection.candidates
    assert len(candidates) > 1 and dialog.next_button.get_sensitive()
    dialog.next_candidate()
    assert tuple(dialog.element.crop) == candidates[1]
    for _ in candidates:
        dialog.next_candidate()
    assert tuple(dialog.element.crop) == candidates[1]
    dialog.whole_page()
    assert dialog.element.crop == [0.0, 0.0, 1.0, 1.0]
    dialog.finish()
    width, height = window.label.media_size()
    assert width == 62 and height > 62
    assert window.label.elements[0].fit == "fill"


def test_next_without_suggestions(window, tmp_path):
    from PIL import Image

    path = tmp_path / "blank.png"
    Image.new("RGB", (210, 297), "white").save(path)
    dialog = open_dialog(window, path)
    assert dialog.detection.how == "none"
    assert not dialog.next_button.get_sensitive()
    dialog.next_candidate()
    assert dialog.candidate == 0
    assert dialog.hint.get_text() == "Nothing is printed on this page."
    dialog.close()


def test_tape_printer_target(window, sample_png):
    dialog = open_dialog(window, sample_png)
    assert [t.key for t in dialog.targets] == ["tape"]
    assert dialog.element.rotation == 0  # sideways already runs along the tape
    dialog.finish()
    assert window.label.auto_length and window.label.tape_mm == 50


def test_tape_printer_takes_the_inserted_tape(make_window, gui_env, sample_png):
    gui_env.configured = "VC.local"
    window = make_window()
    window.document.change(tape_mm=12)
    window.document.dirty = False
    assert window.printer.info.tape_mm == 25
    dialog = open_dialog(window, sample_png)
    assert dialog.targets == [Target("tape", 25)]
    dialog.close()


@needs_poppler
def test_page_change_finds_again(die_cut_window, sample_pdf):
    dialog = open_dialog(die_cut_window, sample_pdf)
    dialog.whole_page()
    one(dialog, Adw.SpinRow, title="Page").set_value(2)
    assert dialog.element.page == 1
    assert dialog.detection.how == "frame"
    assert dialog.element.crop != [0.0, 0.0, 1.0, 1.0]
    dialog.close()


# --- the crop view ------------------------------------------------------------------------


def test_crop_view_drag(die_cut_window, sample_png):
    dialog = open_dialog(die_cut_window, sample_png)
    view = sized(dialog.crop_view)
    view.set_crop((0.2, 0.2, 0.4, 0.4))
    px, py, w, h = view.page_box()
    assert max(w, h) == pytest.approx(684) and px + w / 2 == pytest.approx(250)
    # drag the lower right corner
    x, y = px + 0.6 * w, py + 0.6 * h
    assert view.handle_at(x, y) == "se"
    view._on_motion(None, x, y)
    view._on_begin(None, x, y)
    view._on_update(None, 0.1 * w, 0.2 * h)
    assert dialog.element.crop == pytest.approx([0.2, 0.2, 0.5, 0.6])
    turned = dialog.element.rotation
    view._on_end(None, 0, 0)
    assert view._grab is None
    assert dialog.element.rotation == 0 != turned  # portrait now: no turn needed
    # a drag that did not start on the page does nothing at the end
    view._on_update(None, 5, 5)
    view._on_end(None, 0, 0)
    dialog.close()


def test_crop_view_draws(die_cut_window, sample_png):
    dialog = open_dialog(die_cut_window, sample_png)
    view = sized(dialog.crop_view, 300, 400)
    surface = cairo.ImageSurface(cairo.FORMAT_ARGB32, 300, 400)
    view._draw(view, cairo.Context(surface), 300, 400)
    surface.flush()
    # the page is drawn; outside the area it is dimmed
    data = bytes(surface.get_data())
    assert any(data)
    dialog.close()


def test_crop_view_without_page():
    view = sized(shipping.CropView(lambda crop, final: None))
    assert view.page_box() == (0.0, 0.0, 1.0, 1.0)
    surface = cairo.ImageSurface(cairo.FORMAT_ARGB32, 10, 10)
    view._draw(view, cairo.Context(surface), 10, 10)
    view._on_motion(None, 5, 5)
    view._on_begin(None, 5, 5)
    assert view._grab is None


# --- the element on the label ---------------------------------------------------------------


def shipping_label(window, path) -> PageElement:
    dialog = open_dialog(window, path)
    dialog.finish()
    pump()
    return window.label.elements[0]


def test_sidebar_rows_and_edit(die_cut_window, sample_png):
    element = shipping_label(die_cut_window, sample_png)
    die_cut_window.document.dirty = False
    area = one(die_cut_window.sidebar, Adw.ActionRow, title="Area")
    assert area.get_subtitle() == "parcel.png"
    one(die_cut_window.sidebar, Adw.ComboRow, title="Scale").set_selected(1)
    assert element.fit == "fill" and die_cut_window.document.dirty
    button = one(area, Gtk.Button)
    button.emit("clicked")
    pump()
    dialog = die_cut_window.last_dialog
    assert isinstance(dialog, shipping.ShippingDialog) and dialog.edit
    assert dialog.done_button.get_label() == "Apply"
    assert not find(dialog, Adw.ComboRow, title="Label size")
    assert dialog.element is not element and dialog.element.crop == element.crop
    size = die_cut_window.label.media_size()
    dialog.rotate(90)
    dialog.whole_page()
    assert element.rotation == 90  # unchanged until applied
    dialog.done_button.emit("clicked")
    pump()
    assert element.rotation == 180 and element.crop == [0.0, 0.0, 1.0, 1.0]
    assert die_cut_window.label.media_size() == size  # the label keeps its size
    assert die_cut_window.label.elements[0] is element


def test_edit_with_other_elements(die_cut_window, sample_png):
    element = shipping_label(die_cut_window, sample_png)
    die_cut_window.label.elements.append(TextElement(text="Fragile"))
    die_cut_window.files.edit_area(element)
    dialog = die_cut_window.last_dialog
    label = dialog.make_label(dialog.element, None)
    assert label.elements[0] is dialog.element and label.elements[1].text == "Fragile"
    assert die_cut_window.label.elements[0] is element
    dialog.close()


def test_edit_unreadable_area(window):
    element = PageElement(data=base64.b64encode(b"junk").decode(), name="gone.pdf")
    window.label.elements = [element]
    window.files.edit_area(element)
    assert toast_titles(window) == ["Cannot open gone.pdf"]


def test_cairo_surface_of_an_image():
    from PIL import Image

    surface = shipping.cairo_surface(Image.new("RGB", (3, 2), "red"))
    assert (surface.get_width(), surface.get_height()) == (3, 2)


def test_new_label_size_matches(window, page_printer, sample_png):
    window.set_backend("fake-pages")
    window.document.label = Label.new_for("fake-pages")
    window.label.set_media_size(105, 148)
    dialog = open_dialog(window, sample_png)
    assert dialog.target.key == "a6"
    dialog.close()


@needs_poppler
def test_page_that_cannot_be_drawn(die_cut_window, sample_pdf, monkeypatch):
    dialog = open_dialog(die_cut_window, sample_pdf)
    crop = list(dialog.element.crop)

    def too_large(*_args):
        raise SourceError("too_large")

    monkeypatch.setattr(shipping, "preview", too_large)
    row = one(dialog, Adw.SpinRow, title="Page")
    row.set_value(2)
    assert dialog.element.page == 0 and dialog.element.crop == crop
    assert row.get_value() == 1  # back on the page shown
    assert toast_titles(die_cut_window)[-1] == "Cannot open parcel.pdf"
    dialog.close()


def test_shipping_file_types():
    from tavletta.ui import files

    assert "application/pdf" in files.SHIPPING_TYPES
    assert "svg" not in files.SHIPPING_SUFFIXES  # Pillow cannot read it
    assert {"png", "jpg", "tif", "webp"} <= set(files.SHIPPING_SUFFIXES)


@needs_poppler
def test_edit_keeps_only_the_page(die_cut_window, tmp_path):
    path = tmp_path / "parcel.pdf"
    path.write_bytes(a4_pdf("top-left", pages=2))
    element = PageElement.from_file(path)
    die_cut_window.label.elements = [element]
    die_cut_window.files.edit_area(element)
    dialog = die_cut_window.last_dialog
    dialog.set_page(1)
    dialog.done_button.emit("clicked")
    stored(dialog)
    assert element.page == 0 and source.page_info(element.data).pages == 1


@needs_poppler
def test_note_when_the_whole_document_is_stored(die_cut_window, sample_pdf, monkeypatch):
    dialog = open_dialog(die_cut_window, sample_pdf)
    stored(dialog)
    assert not dialog.store_note.get_visible()  # only the page is stored
    dialog.close()
    monkeypatch.setattr(shipping, "only_page", lambda data, page: (data, page))
    dialog = open_dialog(die_cut_window, sample_pdf)
    stored(dialog)
    assert dialog.store_note.get_visible()
    assert "whole document" in dialog.store_note.get_label()
    data = dialog.element.data
    dialog.finish()
    pump()
    assert die_cut_window.label.elements[0].data is data  # all pages


def test_no_note_for_one_page(die_cut_window, sample_png):
    dialog = open_dialog(die_cut_window, sample_png)
    assert not dialog.store_note.get_visible()
    dialog.close()


def test_closing_the_dialog_frees_the_document(die_cut_window, sample_png):
    dialog = open_dialog(die_cut_window, sample_png)
    assert len(source._pictures) == 1
    dialog.close()
    pump()
    assert len(source._pictures) == 0 and len(source._drawings) == 0


@needs_poppler
def test_page_copy_runs_in_the_background(die_cut_window, sample_pdf, monkeypatch):
    """The dialog does not wait for the copy of a page; Create label does."""
    started, release = threading.Event(), threading.Event()
    real = shipping.only_page

    def slow(data, page):
        started.set()
        release.wait(5)
        return real(data, page)

    monkeypatch.setattr(shipping, "only_page", slow)
    dialog = open_dialog(die_cut_window, sample_pdf)
    assert started.wait(5)  # running, and the dialog is open already
    assert not dialog.store_note.get_visible()
    dialog.finish()  # the button waits, the main loop does not
    assert dialog.busy.get_visible() and not dialog.done_button.get_sensitive()
    assert not dialog.crop_view.is_sensitive()  # nor another page, which nothing waits for
    assert not isinstance(die_cut_window.label.elements[0], PageElement)
    # the same page again: no second copy while the first is running
    threads = dict(dialog._storage_threads)
    dialog._check_storage()
    assert dialog._storage_threads == threads
    release.set()
    stored(dialog)  # done: the label is made
    assert source.page_info(die_cut_window.label.elements[0].data).pages == 1
    # a page seen before is not copied again
    calls = []
    monkeypatch.setattr(shipping, "only_page", lambda d, p: calls.append(p) or (d, p))
    dialog = open_dialog(die_cut_window, sample_pdf)
    stored(dialog)
    dialog.set_page(1)
    stored(dialog)
    dialog.set_page(0)
    assert calls == [0, 1]
    dialog.close()


@needs_poppler
def test_create_label_does_not_wait_forever(die_cut_window, sample_pdf, monkeypatch):
    """A copy that takes too long: the label keeps the whole document, and
    a message says so."""
    release = threading.Event()

    def stuck(data, page):
        release.wait(5)
        return data, page

    monkeypatch.setattr(shipping, "only_page", stuck)
    monkeypatch.setattr(shipping, "STORE_TIMEOUT", 0)
    dialog = open_dialog(die_cut_window, sample_pdf)
    data = dialog.element.data
    dialog.finish()
    for _ in range(20):
        pump()
        if isinstance(die_cut_window.label.elements[0], PageElement):
            break
    assert die_cut_window.label.elements[0].data is data  # all pages
    assert toast_titles(die_cut_window)[-1] == dialog.store_note.get_label()
    release.set()
    stored(dialog)  # the late copy changes nothing
    assert die_cut_window.label.elements[0].data is data


@needs_poppler
@pytest.mark.parametrize("ends", ["copied", "timeout"])
def test_closing_the_dialog_cancels_the_label_it_waits_for(
    die_cut_window, sample_pdf, monkeypatch, ends
):
    """Create label waits for the copy of the page; closed meanwhile (Escape),
    the dialog replaced the open label seconds later all the same."""
    release = threading.Event()

    def slow(data, page):
        release.wait(5)
        return data, page

    monkeypatch.setattr(shipping, "only_page", slow)
    monkeypatch.setattr(shipping, "STORE_TIMEOUT", 10 if ends == "copied" else 0.3)
    label = die_cut_window.label
    dialog = open_dialog(die_cut_window, sample_pdf)
    dialog.finish()
    dialog.close()
    pump()
    if ends == "timeout":
        idle_for(0.5)
    release.set()
    stored(dialog)
    assert die_cut_window.label is label
    assert dialog.store_note.get_label() not in toast_titles(die_cut_window)


@needs_poppler
def test_failed_copy_keeps_the_whole_document(die_cut_window, sample_pdf, monkeypatch):
    def broken(_data, _page):
        raise RuntimeError("no copy today")

    monkeypatch.setattr(shipping, "only_page", broken)
    dialog = open_dialog(die_cut_window, sample_pdf)
    stored(dialog)
    assert dialog.store_note.get_visible()
    dialog.close()

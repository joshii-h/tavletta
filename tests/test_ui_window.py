"""The GTK window in the test process: the window's state, closing, the application, drag and drop, settings and credits.

Real widgets, faked printer and dialogs (conftest.gui_env); config, settings
and templates live in tmp_path.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from gui import (
    cancelled,
    drop,
    find,
    gtk_available,
    idle_for,
    one,
    png_file,
    printed,
    pump,
    respond,
    subtitle,
    toast_titles,
)

pytestmark = pytest.mark.gui
if not gtk_available():
    pytest.skip("no display for GTK", allow_module_level=True)

gi = pytest.importorskip("gi")
gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, Gio, GLib, Gtk, Pango  # noqa: E402

from tavletta import app, i18n, imageformats, texts  # noqa: E402
from tavletta.model import CodeElement, ImageElement, Label, TextElement  # noqa: E402
from tavletta.storage import load_label  # noqa: E402
from tavletta.ui import preview, widgets  # noqa: E402
from tavletta.ui import window as ui_window  # noqa: E402


def test_locale_dir(tmp_path, monkeypatch):
    monkeypatch.setattr(i18n, "__file__", str(tmp_path / "pkg" / "i18n.py"))
    monkeypatch.setattr(i18n.sys, "prefix", str(tmp_path / "prefix"))
    assert i18n._locale_dir() == tmp_path / "pkg" / "locale"  # nothing found: package dir
    mo = tmp_path / "prefix" / "share" / "locale" / "de" / "LC_MESSAGES" / "tavletta.mo"
    mo.parent.mkdir(parents=True)
    mo.write_bytes(b"")
    assert i18n._locale_dir() == tmp_path / "prefix" / "share" / "locale"


# --- window state ----------------------------------------------------------------


def test_new_window(window, gui_env):
    assert subtitle(window) == "Unsaved label"
    assert not window.document.dirty
    assert window.label == Label(elements=[TextElement(text="Label")])
    assert window.renderer.rendered is not None
    assert window.preview.picture.get_paintable() is not None
    assert window.preview.status.get_text().startswith("50 × ")
    # no host configured: the printer is searched for on the network
    assert gui_env.discovers == 1
    assert window.printer.row.get_title() == "No printer found"


def test_dirty_tracking_and_title(window, tmp_path):
    window.document.change(margin_mm=3.0)
    assert window.label.margin_mm == 3.0
    assert window.document.dirty and subtitle(window) == "• Unsaved label"
    assert not window.renderer.current
    path = tmp_path / "kabel.tavletta"
    window.files.write(path)
    assert not window.document.dirty and subtitle(window) == "kabel.tavletta"
    assert toast_titles(window) == ["Saved kabel.tavletta"]
    assert load_label(path) == window.label
    window.document.changed()
    assert subtitle(window) == "• kabel.tavletta"


def test_write_failure_keeps_dirty(window, tmp_path):
    window.document.change(tape_mm=12)
    window.files.write(tmp_path / "missing" / "x.tavletta")
    assert window.document.dirty and window.document.path is None
    assert toast_titles(window) == ["Cannot save x.tavletta"]  # no path, no errno
    assert window.toast_log[0].get_button_label() == "Report"


def test_element_list_operations(window):
    first = window.label.elements[0]
    code = CodeElement(data="abc")
    window.add_element(code)
    assert window.label.elements == [first, code] and window.expand_index == 1
    assert window.document.dirty
    window.move_element(1, 0)
    assert window.label.elements == [code, first] and window.expand_index == 0
    window.remove_element(0)
    assert window.label.elements == [first] and window.expand_index == -1
    window.remove_element(0)
    rows = find(window.sidebar, Adw.ActionRow, title="No content yet")
    assert len(rows) == 1


def test_sidebar_buttons_move_and_remove(window):
    window.add_element(CodeElement(data="second"))
    down = find(window.sidebar, Gtk.Button, tooltip="Move down")
    up = find(window.sidebar, Gtk.Button, tooltip="Move up")
    assert [b.get_sensitive() for b in down] == [True, False]
    assert [b.get_sensitive() for b in up] == [False, True]
    down[0].emit("clicked")
    assert [type(e).__name__ for e in window.label.elements] == ["CodeElement", "TextElement"]
    find(window.sidebar, Gtk.Button, tooltip="Remove")[-1].emit("clicked")
    assert [type(e).__name__ for e in window.label.elements] == ["CodeElement"]


def test_text_element_widgets(window):
    element = window.label.elements[0]
    view = one(window.sidebar, Gtk.TextView)
    view.get_buffer().set_text("Neuer Text\nZeile 2")
    assert element.text == "Neuer Text\nZeile 2"
    assert window.document.dirty
    expander = one(window.sidebar, Adw.ExpanderRow, title="Neuer Text")
    toggles = {t.get_icon_name(): t for t in find(window.sidebar, Gtk.ToggleButton)}
    bold = toggles["format-text-bold-symbolic"]
    italic = toggles["format-text-italic-symbolic"]
    bold.set_active(False)
    italic.set_active(True)
    assert (element.bold, element.italic) == (False, True)
    one(window.sidebar, Adw.SpinRow, title="Size").set_value(18)
    assert element.size_pt == 18
    one(window.sidebar, Adw.ComboRow, title="Line alignment").set_selected(2)
    assert element.align == "right"
    one(window.sidebar, Gtk.FontDialogButton).set_font_desc(
        Pango.FontDescription.from_string("Serif 12")
    )
    assert element.font == "Serif"
    expander_buttons = find(expander, Gtk.ColorDialogButton)
    expander_buttons[0].set_rgba(widgets.hex_to_rgba("#00ff00"))
    assert element.color == "#00ff00"


def test_code_element_widgets(window):
    window.add_element(CodeElement(data="x"))
    element = window.label.elements[1]
    kind = one(window.sidebar, Adw.ComboRow, title="Type")
    assert kind.get_subtitle() == "Links, text, Wi-Fi access; phones read it"
    keys = [key for key, _name in texts.symbology_items()]
    kind.set_selected(keys.index("gs1_128"))
    assert element.symbology == "gs1_128"
    assert kind.get_subtitle().startswith("Application identifiers in brackets")
    kind.set_selected(keys.index("code128"))
    assert element.symbology == "code128"
    assert kind.get_subtitle() == "Latin letters, digits and punctuation"
    kind.activate()  # the list opens with a heading above each group
    pump()
    labels = find(kind, Gtk.Label)
    headings = {label.get_label() for label in labels if label.has_css_class("heading")}
    assert {"2D codes", "Linear barcodes", "GS1"} <= headings
    one(window.sidebar, Adw.EntryRow, title="Content (link, text, number)").set_text("ABC")
    assert element.data == "ABC"
    colour_row = one(window.sidebar, Adw.ActionRow, title="Colour")
    one(colour_row, Gtk.ColorDialogButton).set_rgba(widgets.hex_to_rgba("#0000ff"))
    assert element.color == "#0000ff"
    one(window.sidebar, Adw.ExpanderRow, title="Code 128: \u2068ABC\u2069")


def test_image_element_widgets(window, file_dialog, tmp_path):
    window.add_element(ImageElement(data="", name=""))
    element = window.label.elements[1]
    file_dialog.result = png_file(tmp_path / "logo.png")
    button = [b for b in find(window.sidebar, Gtk.Button) if b.get_label() == "Choose…"][0]
    button.emit("clicked")
    assert element.name == "logo.png" and element.data
    assert one(window.sidebar, Adw.ActionRow, title="Image file").get_subtitle() == "logo.png"
    assert window.document.dirty


def test_choose_image(window, file_dialog, tmp_path):
    picked = []
    file_dialog.result = cancelled()
    window.files.choose_image(picked.append)
    assert picked == [] and window.toast_log == []
    (tmp_path / "x.txt").write_text("no")
    file_dialog.result = tmp_path / "x.txt"
    window.files.choose_image(picked.append)
    assert picked == [] and toast_titles(window) == [texts.unusable_image_text("x.txt")]
    flt = file_dialog.instances[-1].kwargs["filters"].get_item(0)
    _name, rules = flt.to_gvariant().unpack()
    types = {rule for kind, rule in rules if kind == 1}  # mime types; 0: patterns
    assert types == set(imageformats.MIME_TYPES)  # not every pixbuf format
    assert len(rules) == len(imageformats.MIME_TYPES) + len(imageformats.SUFFIXES)
    file_dialog.result = png_file(tmp_path / "ok.png")
    window.activate_action("win.add-image", None)
    assert window.label.elements[-1].name == "ok.png"
    assert file_dialog.instances[-1].kwargs["title"] == "Choose image"


def test_add_actions(window):
    window.activate_action("win.add-text", None)
    window.activate_action("win.add-code", None)
    assert window.label.elements[1:] == [TextElement(text="Text"), CodeElement()]


# --- drag and drop ------------------------------------------------------------------


def test_drop_image_and_label(window, tmp_path, saved):
    assert drop(window, Gio.File.new_for_path(str(png_file(tmp_path / "d.png")))) is True
    assert window.label.elements[-1].name == "d.png"
    window.document.dirty = False
    assert drop(window, Gio.File.new_for_path(str(saved))) is True
    assert window.document.path == saved


def test_drop_rejects(window, tmp_path):
    assert drop(window, Gio.File.new_for_uri("https://example.org/x.png")) is False
    (tmp_path / "t.txt").write_text("x")
    assert drop(window, Gio.File.new_for_path(str(tmp_path / "t.txt"))) is False
    assert toast_titles(window) == [
        "Only local files can be dropped",
        texts.unknown_file_text("t.txt"),
    ]
    assert len(window.label.elements) == 1


def test_drop_an_unknown_file(window, tmp_path):
    """A file that is neither a label, an image nor data (a file of the
    old name, a document) is not taken for an image; an image in a format
    a label cannot embed says which formats it can; an image without a
    known name is one by its content."""
    from PIL import Image

    (tmp_path / "old.etiketto").write_text('{"tape_mm": 12}')
    (tmp_path / "notes.odt").write_bytes(b"PK\x03\x04")
    Image.new("RGB", (16, 16), "red").save(tmp_path / "icon.ico")
    for name in ("old.etiketto", "notes.odt", "icon.ico"):
        assert drop(window, Gio.File.new_for_path(str(tmp_path / name))) is False
    assert toast_titles(window) == [
        texts.unknown_file_text("old.etiketto"),
        texts.unknown_file_text("notes.odt"),
        texts.unusable_image_text("icon.ico"),
    ]
    assert len(window.label.elements) == 1
    Image.new("RGB", (16, 16), "red").save(tmp_path / "scan", format="PNG")  # no suffix
    assert drop(window, Gio.File.new_for_path(str(tmp_path / "scan"))) is True
    assert window.label.elements[-1].name == "scan"


def test_drop_label_on_dirty_window_asks(window, saved):
    window.document.change(margin_mm=4.0)
    assert drop(window, Gio.File.new_for_path(str(saved))) is True
    assert window.document.path is None
    respond(window.get_visible_dialog(), "discard")
    assert window.document.path == saved


# --- closing -------------------------------------------------------------------------


def test_close_request(window):
    window.print_flow.busy = True
    assert window.emit("close-request") is True
    assert toast_titles(window) == ["Please wait until printing has finished"]
    window.print_flow.busy = False
    window.document.dirty = True
    assert window.emit("close-request") is True
    dialog = window.get_visible_dialog()
    assert dialog.get_heading() == "Discard changes?"
    respond(dialog, "cancel")
    assert window.document.dirty
    window.document.dirty = False
    assert window.emit("close-request") is False


def test_close_dirty_window_after_discard(window):
    closed = []
    window.close = lambda: closed.append(window.document.dirty)  # unmapped windows ignore close()
    window.document.change(margin_mm=1.0)
    assert window.emit("close-request") is True
    assert window.get_visible_dialog() is not None and not closed
    respond(window.get_visible_dialog(), "discard")
    assert closed == [False]  # dirty flag cleared, so the second request passes
    assert window.emit("close-request") is False


# --- application -------------------------------------------------------------------


_app_ids = iter(range(1000))


@pytest.fixture
def application(gui_env):
    application = app.App()
    # a fresh id: each registered application exports its own D-Bus object
    application.set_application_id("%s.Test%d" % (app.APP_ID, next(_app_ids)))
    application.set_flags(Gio.ApplicationFlags.NON_UNIQUE | Gio.ApplicationFlags.HANDLES_OPEN)
    assert application.register(None)
    yield application
    for win in list(application.get_windows()):
        win.document.dirty = False
        win.destroy()
    pump()


def test_zoom_before_the_first_render():
    view = preview.Preview()
    view.apply_zoom()  # nothing to size yet
    assert view.picture.get_size_request() == (-1, -1)


def test_app_activate_reuses_window(application):
    application.do_activate()
    first = application.get_active_window()
    assert isinstance(first, ui_window.Window)
    application.do_activate()
    assert application.get_active_window() is first
    assert len(application.get_windows()) == 1
    assert application.get_accels_for_action("win.print") == ["<Control>p"]
    # title bar icon for decoration layouts that show one
    assert Gtk.Window.get_default_icon_name() == app.APP_ID


def test_app_open_file(application, saved):
    application.do_open([Gio.File.new_for_path(str(saved))], 1, "")
    win = application.get_active_window()
    assert win.document.path == saved and win.label.tape_mm == 19
    application.do_open([Gio.File.new_for_uri("https://example.org/a.tavletta")], 1, "")
    assert application.get_active_window() is win and win.document.path == saved
    application.do_open([], 0, "")
    assert len(application.get_windows()) == 1


def test_about_dialog(application):
    application.do_activate()
    application.activate_action("about", None)
    dialog = application.get_active_window().get_visible_dialog()
    assert isinstance(dialog, Adw.AboutDialog)
    assert dialog.get_application_name() == "Tavletta"
    assert dialog.get_version() == app.__version__
    assert dialog.get_license_type() == Gtk.License.AGPL_3_0


def test_rtl_detection_follows_the_loaded_catalog():
    class Catalog:
        def __init__(self, language):
            self._language = language

        def info(self):
            return {"language": self._language}

    assert i18n.translation_is_rtl(Catalog("ar"))
    assert i18n.translation_is_rtl(Catalog("he_IL"))
    assert not i18n.translation_is_rtl(Catalog("de"))
    assert not i18n.translation_is_rtl(Catalog(""))
    assert not i18n.translation_is_rtl(object())  # NullTranslations without info()


# --- settings, help and credits ---------------------------------------------------------


def test_settings_are_robust(window):
    window.settings.data["printers"] = "junk"
    assert window.printer_settings.get("host") is None
    assert window.settings.data["printers"] == {"vc500w": {}}
    window.settings.data["printers"]["vc500w"] = 5
    assert window.printer_settings.get("host") is None
    window.printer_settings.update(safe_mm="wide")
    assert window.printer_settings.safe_mm == 1.5


def test_no_action_reaches_the_window_behind_a_dialog(
    ready, saved, file_dialog, launched, tmp_path
):
    """The shortcuts reach the window while a dialog is open: Ctrl+P showed
    a second print dialog over the first, Ctrl+N another label behind it."""
    file_dialog.result = saved
    label = ready.label
    ready.print_flow.on_print()
    dialog = ready.get_visible_dialog()
    kept = {"help"}
    for name in sorted(set(ready.list_actions()) - kept):
        if ready.get_action_parameter_type(name) is None and name != "snap":
            ready.activate_action("win." + name, None)
    assert ready.get_visible_dialog() is dialog and ready.last_dialog is dialog
    assert ready.label is label and not file_dialog.instances and not launched
    ready.activate_action("win.help", None)
    assert len(launched) == 1
    # nor a template, nor a file dropped on the window
    template = GLib.Variant("s", str(saved))
    ready.activate_action("win.open-template", template)
    elements = list(label.elements)
    for path in (saved, png_file(tmp_path / "d.png"), tmp_path / "t.csv"):
        assert drop(ready, Gio.File.new_for_path(str(path))) is False
    assert ready.label is label and label.elements == elements and not label.data_file
    respond(dialog, "cancel")
    ready.activate_action("win.open", None)  # and again without one
    assert ready.document.path == saved
    ready.activate_action("win.open-template", template)
    assert ready.document.path is None and ready.label is not label


def test_a_file_opened_from_outside_waits_for_the_dialog(
    application, make_window, gui_env, saved, monkeypatch
):
    """Opened from the file manager with the print dialog open: the label
    the dialog is for is printed, then the file opens."""
    gui_env.configured = "VC.local"
    win = make_window()
    label = win.label
    win.print_flow.on_print()
    monkeypatch.setattr(application, "get_active_window", lambda: win)
    application.do_open([Gio.File.new_for_path(str(saved))], 1, "")
    idle_for(0.2)
    assert win.label is label and win.get_visible_dialog() is win.last_dialog
    respond(win.last_dialog, "print")
    assert printed(win) and pump(lambda: win.document.path == saved)
    ((image, _host, options),) = gui_env.prints
    assert image.size == win.backend.prepare(label, options).size  # 25 mm, not 19


def test_a_file_waiting_for_a_dialog_does_not_open_in_a_closed_window(window):
    window.alert("Heading", "", {"cancel": "Cancel"})
    called = []
    window.after_dialogs(lambda: called.append(1))
    assert window.emit("close-request") is True  # closes the dialog only
    assert window.emit("close-request") is False  # and again at once: the window
    idle_for(0.2)
    assert window.get_visible_dialog() is None and called == []


def test_help_action_opens_the_documentation(make_window, monkeypatch):
    win = make_window()
    opened = []
    monkeypatch.setattr(win, "open_url", opened.append)
    win.activate_action("win.help", None)
    assert opened == [i18n.docs_url()]


def test_third_party_notices_and_the_about_dialog_name_the_same():
    """THIRD_PARTY_NOTICES.md is the complete list: its shipped components
    are the About dialog's legal sections and its protocol sources the
    About dialog's list, both ways; labelburg is in both."""
    import re

    notices = (Path(__file__).parent.parent / "THIRD_PARTY_NOTICES.md").read_text(encoding="utf-8")
    shipped, sources = notices.split("## 2. ")
    headings = {re.sub(r" \(.*\)$", "", h) for h in re.findall(r"^### (.+)$", shipped, re.M)}
    credited = {name for name, *_rest in app.LEGAL + app.FLATPAK_LEGAL}
    assert headings == credited
    bold = set(re.findall(r"\*\*(.+?)\*\*", sources))
    documents = {name for name in bold if re.search(r"manual|Manual|References|app ", name)}
    assert bold - documents == set(app.PROTOCOL_SOURCES) | {"labelburg"}
    # CREDITS.md (once the README's credits) names them all as well
    credits = (Path(__file__).parent.parent / "CREDITS.md").read_text(encoding="utf-8")
    for name in credited | set(app.PROTOCOL_SOURCES) | {"labelburg"}:
        assert re.split(r" templates| and ", name)[0] in credits, name  # Poppler (and its data)


def test_poppler_is_credited_where_it_is_shipped(monkeypatch, tmp_path):
    monkeypatch.delenv("FLATPAK_ID", raising=False)
    monkeypatch.setattr(app, "Path", lambda _p: tmp_path / "no-flatpak-info")
    assert app.legal_sections() == app.LEGAL
    monkeypatch.setenv("FLATPAK_ID", "xyz.joshuahirsig.Tavletta")
    assert app.legal_sections() == app.LEGAL + app.FLATPAK_LEGAL

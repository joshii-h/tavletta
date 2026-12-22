"""The GTK window in the test process: opening, saving, exporting, templates and the settings file.

Real widgets, faked printer and dialogs (conftest.gui_env); config, settings
and templates live in tmp_path.
"""

from __future__ import annotations

import json
import os

import pytest
from gui import (
    cancelled,
    find,
    gtk_available,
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
from gi.repository import GLib, Gtk  # noqa: E402

from tavletta import settings as config  # noqa: E402
from tavletta.backends.base import (  # noqa: E402
    PrinterInfo,
)
from tavletta.model import Label, TextElement  # noqa: E402
from tavletta.settings import Settings  # noqa: E402
from tavletta.storage import load_label, save_label  # noqa: E402


def test_settings_roundtrip(gui_env):
    assert Settings.load().data == {}
    settings = {"units": "in", "printers": {"vc500w": {"host": "p"}}}
    Settings(settings).save()
    assert Settings.load().data == settings
    assert os.listdir(config.CONFIG_DIR) == ["settings.json"]
    config.SETTINGS_FILE.write_text("{broken")
    assert Settings.load().data == {}
    config.SETTINGS_FILE.write_text("[1, 2]")
    assert Settings.load().data == {}


def test_settings_that_cannot_be_saved_are_told_once(window, monkeypatch, tmp_path):
    monkeypatch.setattr(Settings, "_unsaved", False)
    blocked = tmp_path / "blocked"
    blocked.write_text("a file where the folder should be")
    monkeypatch.setattr(config, "CONFIG_DIR", blocked)
    monkeypatch.setattr(config, "SETTINGS_FILE", blocked / "settings.json")
    window.settings.set_snap(False)
    window.settings.set_grid_mm(2)
    pump()
    assert toast_titles(window) == [
        "The settings cannot be saved. They are kept until you quit Tavletta."
    ]
    assert not window.settings.snap


def test_settings_of_tavletta_0_1_are_migrated(gui_env):
    Settings({"host": "p", "safe_mm": 1.0, "cut": "half", "mode": "normal", "units": "mm"}).save()
    assert Settings.load().data == {
        "units": "mm",
        "printers": {"vc500w": {"host": "p", "safe_mm": 1.0, "cut": "half", "mode": "color"}},
    }


def test_migrate_settings_keeps_newer_values():
    settings = {"host": "old", "mode": "vivid", "printers": {"vc500w": {"host": "new"}}}
    assert config.migrate(settings) == {"printers": {"vc500w": {"host": "new", "mode": "vivid"}}}
    assert config.migrate({"host": "h", "printers": "junk"}) == {
        "printers": {"vc500w": {"host": "h"}}
    }
    assert config.migrate({"units": "in"}) == {"units": "in"}


# --- files -----------------------------------------------------------------------------


def test_open_file(window, saved):
    window.document.change(margin_mm=5.0)
    window.files.open_file(saved)
    assert window.label.tape_mm == 19 and window.document.path == saved
    assert not window.document.dirty and subtitle(window) == "saved.tavletta"
    assert window.expand_index == -1


def test_open_broken_file(window, tmp_path):
    for name, content in (("bad.tavletta", "{"), ("wide.tavletta", json.dumps({"tape_mm": 7}))):
        (tmp_path / name).write_text(content)
        window.files.open_file(tmp_path / name)
    (tmp_path / "new.tavletta").write_text(json.dumps({"version": 99}))
    window.files.open_file(tmp_path / "new.tavletta")
    window.files.open_file(tmp_path / "missing.tavletta")
    assert toast_titles(window) == [
        "bad.tavletta is not a Tavletta label",
        "The file is damaged: wide.tavletta",
        "This label needs a newer version of Tavletta",
        "Cannot open missing.tavletta",
    ]
    assert window.document.path is None


def test_on_open(window, file_dialog, saved):
    file_dialog.result = cancelled()
    window.activate_action("win.open", None)
    assert window.document.path is None
    file_dialog.result = saved
    window.activate_action("win.open", None)
    assert window.document.path == saved
    assert file_dialog.instances[-1].method == "open"
    filters = file_dialog.instances[-1].kwargs["filters"]
    assert filters.get_item(0).get_name() == "Tavletta labels"


def test_on_open_asks_before_discarding(window, file_dialog, saved):
    file_dialog.result = saved
    window.document.change(margin_mm=5.0)
    window.files.open()
    assert [d.method for d in file_dialog.instances] == [None]  # not shown yet
    dialog = window.get_visible_dialog()
    assert dialog.get_heading() == "Discard changes?"
    respond(dialog, "cancel")
    assert [d.method for d in file_dialog.instances] == [None] and window.document.dirty
    window.files.open()
    respond(window.get_visible_dialog(), "discard")
    assert window.document.path == saved and not window.document.dirty


def test_save_and_save_as(window, file_dialog, tmp_path):
    file_dialog.result = cancelled()
    window.activate_action("win.save", None)  # no path yet: save as
    assert file_dialog.instances[-1].initial_name == "label.tavletta"
    assert window.document.path is None
    file_dialog.result = tmp_path / "Regal 1.2"
    window.files.save()
    assert window.document.path == tmp_path / "Regal 1.2.tavletta"  # the ".2" stays in the name
    file_dialog.result = tmp_path / "neu"
    window.files.save_as()
    assert window.document.path == tmp_path / "neu.tavletta" and window.document.path.exists()
    file_dialog.result = tmp_path / "GROSS.TAVLETTA"
    window.files.save_as()
    assert window.document.path == tmp_path / "GROSS.tavletta"  # what the template menu lists
    window.document.path = tmp_path / "neu.tavletta"
    window.document.change(tape_mm=9)
    window.files.save()  # known path: no dialog
    assert len(file_dialog.instances) == 4
    assert load_label(tmp_path / "neu.tavletta").tape_mm == 9
    file_dialog.result = cancelled()
    window.activate_action("win.save-as", None)
    assert file_dialog.instances[-1].initial_name == "neu.tavletta"


def test_files_that_are_not_local_are_refused(window, file_dialog):
    file_dialog.result = "https://example.org/label"
    window.files.save_as()
    assert window.document.path is None
    window.files.open()
    assert toast_titles(window) == ["Only local files can be used"] * 2


def test_save_as_does_not_ask_twice_for_the_same_file(window, file_dialog, tmp_path):
    # a file system that ignores case: X.TAVLETTA and X.tavletta are one file
    (tmp_path / "x.tavletta").write_text("{}")
    (tmp_path / "x.TAVLETTA").hardlink_to(tmp_path / "x.tavletta")
    file_dialog.result = [tmp_path / "x.TAVLETTA"]  # overwriting it was confirmed
    window.files.save_as()
    assert window.document.path == tmp_path / "x.tavletta" and len(file_dialog.instances) == 1


def test_save_as_asks_again_before_overwriting_the_completed_name(window, file_dialog, tmp_path):
    (tmp_path / "taken.tavletta").write_text("{}")
    # typed "taken": the dialog had nothing to overwrite, but taken.tavletta exists
    file_dialog.result = [tmp_path / "taken", cancelled()]
    window.files.save_as()
    again = file_dialog.instances[-1]
    assert again.initial_name == "taken.tavletta" and again.initial_folder == str(tmp_path)
    assert window.document.path is None and (tmp_path / "taken.tavletta").read_text() == "{}"
    file_dialog.result = [tmp_path / "taken.tavletta"]  # confirmed in the dialog
    window.files.save_as()
    assert window.document.path == tmp_path / "taken.tavletta"


def test_save_template(window, file_dialog, gui_env):
    window.document.change(tape_mm=12)
    file_dialog.result = cancelled()
    window.activate_action("win.save-template", None)
    assert config.TEMPLATE_DIR.is_dir()
    assert file_dialog.instances[-1].initial_folder == str(config.TEMPLATE_DIR)
    assert file_dialog.instances[-1].kwargs["title"] == "Save as template…"
    file_dialog.result = config.TEMPLATE_DIR / "Kabel"
    window.files.save_template()
    assert load_label(config.TEMPLATE_DIR / "Kabel.tavletta").tape_mm == 12
    assert toast_titles(window) == ["Saved Kabel.tavletta"]
    assert window.document.path is None and window.document.dirty  # the open label is unchanged
    file_dialog.result = gui_env.tmp / "missing" / "x.tavletta"
    window.files.save_template()
    assert toast_titles(window)[-1] == "Cannot save x.tavletta"


def test_export_png(window, file_dialog, tmp_path):
    file_dialog.result = cancelled()
    window.activate_action("win.export", None)
    assert file_dialog.instances[-1].initial_name == "label.png"
    file_dialog.result = tmp_path / "out"
    window.files.export()
    from PIL import Image

    with Image.open(tmp_path / "out.png") as img:
        assert img.size == window.renderer.rendered.image.size
        assert round(img.info["dpi"][0]) == round(window.renderer.print_dpi())  # as printed
    assert toast_titles(window) == ["Exported"]
    file_dialog.result = tmp_path / "missing" / "x.PNG"
    window.files.export()
    assert toast_titles(window)[-1] == "Cannot save x.PNG"


def test_export_png_render_failure(window, tmp_path, monkeypatch):
    def broken(*_args, **_kwargs):
        raise RuntimeError("kaputt")

    monkeypatch.setattr(window.backend, "render_label", broken)
    window.files.export_png(tmp_path / "x.png")
    assert toast_titles(window) == ["The preview cannot be drawn"]
    assert not (tmp_path / "x.png").exists()


def test_templates_menu(window, gui_env):
    window.files.fill_templates()
    menu = window.template_menu
    assert menu.get_n_items() == 1
    label = menu.get_item_attribute_value(0, "label", GLib.VariantType("s")).get_string()
    assert label.startswith("No templates yet")
    config.TEMPLATE_DIR.mkdir(parents=True)
    for name in ("b_2", "a"):
        save_label(Label(tape_mm=9), config.TEMPLATE_DIR / ("%s.tavletta" % name))
    (config.TEMPLATE_DIR / "ignored.txt").write_text("")
    templates = [b for b in find(window, Gtk.MenuButton) if b.get_tooltip_text() == "Templates"]
    templates[0].set_active(True)  # opening the menu fills it
    templates[0].set_active(False)
    assert menu.get_n_items() == 2
    labels = [
        menu.get_item_attribute_value(i, "label", GLib.VariantType("s")).get_string()
        for i in range(2)
    ]
    assert labels == ["a", "b__2"]  # shown as "b_2": a single "_" marks a mnemonic
    target = menu.get_item_attribute_value(1, "target", GLib.VariantType("s")).get_string()
    assert target == str(config.TEMPLATE_DIR / "b_2.tavletta")


def test_open_template_starts_unsaved_label(window, gui_env, tmp_path):
    path = tmp_path / "t.tavletta"
    save_label(Label(tape_mm=9, elements=[TextElement(text="Vorlage")]), path)
    window.document.path = tmp_path / "current.tavletta"
    window.activate_action("win.open-template", GLib.Variant.new_string(str(path)))
    assert window.label.tape_mm == 9 and window.document.path is None and not window.document.dirty
    window.activate_action("win.open-template", GLib.Variant.new_string(str(tmp_path / "no")))
    assert toast_titles(window) == ["Cannot open template no"] and window.label.tape_mm == 9


def test_new_label(window):
    window.document.change(tape_mm=9)
    window.activate_action("win.new", None)
    respond(window.get_visible_dialog(), "discard")
    assert window.label == Label(tape_mm=50, elements=[TextElement(text="Label")])
    window.printer.info = PrinterInfo("Wedge", 19, None, None, "IDLE")
    window.files.new()
    assert window.label.tape_mm == 19 and not window.document.dirty


def test_settings_are_only_for_this_user(window):
    window.settings.save()
    assert config.SETTINGS_FILE.stat().st_mode & 0o777 == 0o600

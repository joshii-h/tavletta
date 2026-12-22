"""The GTK window in the test process: variables and the counter in the window.

Real widgets, faked printer and dialogs (conftest.gui_env); config, settings
and templates live in tmp_path.
"""

from __future__ import annotations

import pytest
from conftest import read_only
from gui import (
    find,
    gtk_available,
    one,
    printed,
    respond,
    toast_titles,
)

pytestmark = pytest.mark.gui
if not gtk_available():
    pytest.skip("no display for GTK", allow_module_level=True)

gi = pytest.importorskip("gi")
gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, Gtk  # noqa: E402

from tavletta import (  # noqa: E402
    i18n,
    model,  # noqa: E402
    texts,
)
from tavletta.backends.base import (  # noqa: E402
    PaperJam,
    PrintOptions,
)
from tavletta.model import CodeElement, Label, TextElement  # noqa: E402
from tavletta.storage import load_label, saved_counter, store_counter  # noqa: E402
from tavletta.ui import document  # noqa: E402

# --- variables -------------------------------------------------------------------------


def variable_popover(row):
    button = one(row, Gtk.MenuButton, tooltip="Insert variable")
    return button.get_popover()


def choose_variable(popover, title):
    rows = find(popover.get_child(), Adw.ActionRow)
    row = next(r for r in rows if r.get_title() == title)
    row.get_parent().emit("row-activated", row)


def test_insert_variable_into_a_text(window, launched):
    view = one(window.sidebar, Gtk.TextView)
    buffer = view.get_buffer()
    buffer.set_text("Packed ")
    buffer.place_cursor(buffer.get_end_iter())
    popover = variable_popover(window.elements_group)
    titles = [r.get_title() for r in find(popover.get_child(), Adw.ActionRow)]
    assert titles[:3] == ["Date", "Best before (in 30 days)", "Time"] and "UUID" in titles
    assert find(popover.get_child(), Adw.ActionRow)[0].get_subtitle() == "⁨{=date}⁩"
    choose_variable(popover, "Date")
    assert window.label.elements[0].text == "Packed {=date}"
    help_button = one(popover.get_child(), Gtk.Button, tooltip=None)
    assert help_button.get_label() == "More about variables"
    help_button.emit("clicked")
    assert launched == [i18n.docs_url() + "use/#variables"]


def test_insert_variable_into_a_code(window):
    window.add_element(CodeElement(data="https://x/"))
    entry = one(window.sidebar, Adw.EntryRow, title="Content (link, text, number)")
    entry.set_position(len("https://"))
    expander = one(window.sidebar, Adw.ExpanderRow, title="QR code: \u2068https://x/\u2069")
    choose_variable(variable_popover(expander), "Counter with leading zeros")
    assert window.label.elements[1].data == "https://{=counter:0001}x/"
    assert entry.get_position() == len("https://{=counter:0001}")


def test_the_preview_shows_the_values_of_the_next_print(window):
    window.label.elements[0].text = "{=counter:000} {=uuid} {=nope}"
    window.label.counter_next = 7
    first, _image = window.renderer.image()
    again, _image = window.renderer.image()
    assert first.image.tobytes() == again.image.tobytes()  # the UUID stays while editing
    assert first.warnings == [render_warning("unknown_variable", {"n": 1, "name": "{=nope}"})]
    assert texts.warning_text(first.warnings[0]) == "Element 1: {=nope} is not a known variable"
    values = window.renderer.values()
    assert (values.counter, values.copy, values.copies) == (7, 1, 1)


def render_warning(key, params):
    from tavletta.render import RenderWarning

    return RenderWarning(key, params)


def test_counter_group_follows_the_label(window):
    group = window.counter_group
    assert not group.get_visible()
    one(window.sidebar, Gtk.TextView).get_buffer().set_text("No. {=counter}")
    assert group.get_visible()
    next_row = one(group, Adw.SpinRow, title="Next number")
    step_row = one(group, Adw.SpinRow, title="Step")
    window.document.dirty = False
    next_row.set_value(41)
    step_row.set_value(5)
    assert (window.label.counter_next, window.label.counter_step) == (41, 5)
    assert window.document.dirty
    window.document.set_counter_next(100)
    assert next_row.get_value() == 100
    one(window.sidebar, Gtk.TextView).get_buffer().set_text("plain")
    assert not group.get_visible()


def test_element_names_for_the_command_line(window):
    window.add_element(CodeElement(data="x"))
    rows = find(window.sidebar, Adw.EntryRow, title="Name for the command line")
    assert len(rows) == 2
    rows[0].set_text(" title ")
    rows[1].set_text("link")
    assert [e.name for e in window.label.elements] == ["title", "link"]


def test_printing_moves_the_counter_on(ready, gui_env):
    ready.label.elements[0].text = "No. {=counter} {=copy}/{=copies}"
    ready.label.counter_next = 5
    ready.document.dirty = False
    ready.print_flow.start(PrintOptions(copies=3))
    assert printed(ready)
    assert len(gui_env.prints) == 3  # a render per label
    assert [options.copies for _image, _host, options in gui_env.prints] == [1, 1, 1]
    assert ready.label.counter_next == 8
    assert ready.document.dirty  # the document remembers the next number
    assert one(ready.counter_group, Adw.SpinRow, title="Next number").get_value() == 8
    assert toast_titles(ready)[-1] == "Printed"


def test_a_failed_print_keeps_the_numbers_already_printed(ready, gui_env):
    ready.label.elements[0].text = "{=counter}"
    ready.label.counter_next = 1
    calls = []
    original = gui_env.backend.print_label

    def second_fails(image, host, options, progress=None):
        calls.append(1)
        if len(calls) == 2:
            raise PaperJam("jam")
        return original(image, host, options, progress)

    gui_env.backend.print_label = second_fails
    ready.print_flow.start(PrintOptions(copies=3))
    assert printed(ready)
    assert ready.label.counter_next == 2
    respond(ready.get_visible_dialog(), "close")


def test_undo_and_redo_while_printing_keep_the_printed_numbers_used_up(ready, gui_env):
    """Undo replaces the window's label by a copy: the counter stayed where
    it was, and the next print gave the same numbers again."""
    ready.label.elements[0].text = "{=counter}"
    ready.label.counter_next = 1
    ready.document.history.reset(ready.label)
    for steps, counter in ((("undo",), 3), (("redo",), 5), (("undo", "redo"), 7)):
        if steps == ("undo",):
            ready.document.change(margin_mm=1.0)
        ready.print_flow.start(PrintOptions(copies=2))
        for step in steps:
            ready.activate_action("win." + step, None)
        assert printed(ready)
        assert ready.label.counter_next == counter
    ready.undo()  # and undo does not bring them back
    assert ready.label.counter_next == 7 and ready.document.dirty


def test_a_label_opened_while_printing_keeps_its_counter(ready, gui_env):
    ready.label.elements[0].text = "{=counter}"
    ready.label.counter_next = 1
    ready.print_flow.start(PrintOptions(copies=2))
    other = Label(tape_mm=25, elements=[TextElement(text="{=counter}")], counter_next=50)
    ready.set_label(other, None)
    assert printed(ready)
    assert ready.label.counter_next == 50


def test_printing_goes_on_from_a_counter_the_command_line_moved_on(ready, gui_env, tmp_path):
    path = tmp_path / "serial.tavletta"
    ready.label.elements[0].text = "{=counter}"
    ready.label.counter_next = 5
    ready.files.write(path)
    store_counter(path, 20)  # `tavletta print` printed 5 to 19 meanwhile
    ready.print_flow.start(PrintOptions(copies=2))
    assert printed(ready)
    assert ready.label.counter_next == 22
    ready.files.write(path)
    assert load_label(path).counter_next == 22


def test_a_counter_set_back_on_purpose_stays(ready, gui_env, tmp_path):
    path = tmp_path / "serial.tavletta"
    ready.label.elements[0].text = "{=counter}"
    ready.label.counter_next = 50
    ready.files.write(path)
    ready.document.set_counter_next(1)  # the file did not change: the window's value counts
    ready.print_flow.start(PrintOptions())
    assert printed(ready)
    assert ready.label.counter_next == 2
    ready.files.write(path)
    assert load_label(path).counter_next == 2


def test_saving_keeps_a_counter_the_command_line_moved_on(window, tmp_path):
    path = tmp_path / "serial.tavletta"
    window.label.elements[0].text = "{=counter}"
    window.files.write(path)
    store_counter(path, 9)
    window.document.change(margin_mm=3.0)
    window.files.write(path)
    assert load_label(path).counter_next == 9 and window.label.counter_next == 9
    other = tmp_path / "copy.tavletta"
    store_counter(path, 30)
    window.files.write(other)  # another file: nothing to go on from
    assert load_label(other).counter_next == 9
    window.document.set_counter_next(10**20)
    assert window.label.counter_next == model.MAX_COUNTER


def test_the_preview_counts_the_copies_of_the_print_dialog(ready):
    ready.label.elements[0].text = "{=copy}/{=copies}"
    ready.print_flow.on_print()
    spin = one(ready.last_dialog, Adw.SpinRow, title="Copies")
    spin.set_value(4)
    assert ready.renderer.planned_copies == 4 and ready.renderer.values().copies == 4
    respond(ready.last_dialog, "cancel")
    assert ready.renderer.planned_copies == 1


def test_a_next_number_typed_in_wins_over_the_file(ready, gui_env, tmp_path, monkeypatch):
    path = tmp_path / "serial.tavletta"
    ready.label.elements[0].text = "{=counter}"
    ready.label.counter_next = 5
    ready.files.write(path)
    one(ready.counter_group, Adw.SpinRow, title="Next number").set_value(3)
    assert ready.document.counter_edited
    store_counter(path, 20)  # the command line printed meanwhile
    ready.print_flow.start(PrintOptions())
    assert printed(ready)
    assert ready.label.counter_next == 4  # printed 3, as typed in
    ready.files.write(path)
    assert not ready.document.counter_edited and load_label(path).counter_next == 4


def test_the_file_is_read_only_when_it_changed(window, tmp_path, monkeypatch):
    path = tmp_path / "serial.tavletta"
    window.label.elements[0].text = "{=counter}"
    window.files.write(path)
    reads = []
    real = saved_counter
    monkeypatch.setattr(document, "saved_counter", lambda p: reads.append(p) or real(p))
    window.document.sync_counter()
    assert reads == []  # unchanged: not read
    store_counter(path, 12)
    window.document.sync_counter()
    window.document.sync_counter()
    assert len(reads) == 1 and window.label.counter_next == 12
    path.unlink()
    window.document.sync_counter()  # gone: nothing to go on from
    assert window.label.counter_next == 12


def test_a_read_only_label_is_not_saved_over(window, tmp_path):
    path = tmp_path / "locked.tavletta"
    window.files.write(path)
    with read_only(path):
        window.document.change(margin_mm=3.0)
        window.files.write(path)
        assert window.document.dirty
        assert toast_titles(window)[-1].startswith("Cannot save locked.tavletta")
        assert load_label(path).margin_mm == 2.0
        window.files.write(tmp_path / "copy.tavletta")  # Save as: works
        assert not window.document.dirty and window.document.path == tmp_path / "copy.tavletta"

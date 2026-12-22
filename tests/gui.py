"""Helpers of the tests of the GTK window: the main loop, finding widgets,
answering dialogs, faked file dialogs.

The one place to import them from; the fixtures are in conftest.py. GTK is
only imported inside the functions, so that conftest can import this module
without a display (and without GTK).
"""

from __future__ import annotations

import contextlib
import os
import threading
import time
from typing import TYPE_CHECKING

from gi.repository import Gio, GLib

from tavletta.backends.base import CassetteInfo, PrinterInfo, PrintMode

if TYPE_CHECKING:
    from gi.repository import Adw, Gtk

# --- GTK and its main loop --------------------------------------------------------

_gtk_state: dict = {}

# every mode of the VC-500W, as the printer reports them
ALL_MODES = (PrintMode("vivid", 317, 0), PrintMode("color", 264, 1), PrintMode("bw", 400, 2))


def gtk_available() -> bool:
    if "ok" not in _gtk_state:
        try:
            import gi

            gi.require_version("Gtk", "4.0")
            gi.require_version("Adw", "1")
            from gi.overrides import Gtk as GtkOverride
            from gi.repository import Adw, Gtk

            # PyGObject's own init_check() at import time is what counts:
            # without a display widgets refuse to be created (or crash)
            ok = bool(getattr(GtkOverride, "initialized", True)) and Gtk.init_check()
            if ok:
                Adw.init()
            _gtk_state["ok"] = bool(ok)
        except (ImportError, ValueError):
            _gtk_state["ok"] = False
    return _gtk_state["ok"]


def pump(condition=None, timeout=3.0) -> bool:
    """Run the GLib main loop until condition() is true (or once if None);
    AssertionError if it is not true within `timeout` seconds. Returns True,
    so that `assert pump(...)` reads as what it checks. To check that
    something does not happen, use idle_for()."""

    context = GLib.MainContext.default()
    deadline = time.monotonic() + timeout
    while True:
        while context.iteration(False):
            pass
        if condition is None or condition():
            return True
        if time.monotonic() > deadline:
            raise AssertionError("pump: the condition is still false after %g s" % timeout)
        time.sleep(0.005)


def idle_for(seconds: float) -> None:
    """Run the GLib main loop for that long: time for what must not happen
    to happen."""
    deadline = time.monotonic() + seconds
    while True:
        pump()
        if time.monotonic() > deadline:
            return
        time.sleep(0.005)


def printed(win, timeout: float = 120.0) -> bool:
    """Wait until the window's print job has ended: its thread first, as
    long as it takes (rendering a label at 600 dpi in two colours takes
    seconds on a loaded test machine, with coverage, beside the other
    xdist workers), then the main loop for its outcome; a job that starts
    another thread (the rest of a series) is waited for too. Only this
    window's threads, all within one `timeout`. pump()'s few seconds would
    measure the machine's load instead."""
    flow = win.print_flow
    deadline = time.monotonic() + timeout
    while True:
        thread = flow.thread
        if thread is not None:
            thread.join(max(0.0, deadline - time.monotonic()))
        with contextlib.suppress(AssertionError):  # still busy: said below
            pump(lambda thread=thread: not flow.busy or flow.thread is not thread)
        if not flow.busy:
            return True
        if flow.thread is thread or time.monotonic() > deadline:
            return False  # still busy, and no new thread to wait for


def cancel_pending_render(win) -> None:
    """Drop the debounced render an edit has scheduled, if any."""
    if win._render_source:
        GLib.source_remove(win._render_source)
        win._render_source = 0


def render_now(win) -> None:
    """Run the debounced preview render immediately."""
    cancel_pending_render(win)
    win.render_preview(wait=True)


def searching(win) -> bool:
    """Whether the window still looks for the printer or asks it."""
    title = win.printer.row.get_title()
    return title in ("Searching…", "Connecting…", "Searching for printers…")


def stop_window_threads(windows) -> None:
    """End what the windows of a test still run, then destroy them."""
    for win in windows:
        win.printer._next_generation()  # answers still on their way are outdated
    for thread in threading.enumerate():  # the searches and queries end with the test
        if thread.name in ("tavletta-discover", "tavletta-query"):
            thread.join(timeout=5)
    for win in windows:  # and the preview's thread, after its render
        win.preview_worker.stop()
    for win in windows:
        win.document.dirty = False
        win.print_flow.busy = False
        cancel_pending_render(win)
        win.destroy()
    pump()


# --- widgets ----------------------------------------------------------------------


def walk(widget):
    child = widget.get_first_child()
    while child:
        yield child
        yield from walk(child)
        child = child.get_next_sibling()


def find(root, cls, **props):
    found = []
    for widget in walk(root):
        if not isinstance(widget, cls):
            continue
        if "title" in props and widget.get_title() != props["title"]:
            continue
        if "tooltip" in props and widget.get_tooltip_text() != props["tooltip"]:
            continue
        found.append(widget)
    return found


def one(root, cls, **props):
    found = find(root, cls, **props)
    assert len(found) == 1, (cls, props, found)
    return found[0]


def combo_items(row) -> list[str]:
    """The texts of a combo row's items, also of one in groups."""
    model = row.get_model()
    return [model.get_item(i).get_string() for i in range(model.get_n_items())]


def combo_selected(row) -> str:
    return combo_items(row)[row.get_selected()]


def subtitle(win):
    return win.window_title.get_subtitle()


def toast_titles(win) -> list[str]:
    return [t.get_title() for t in win.toast_log]


def as_shown(markup: str) -> str:
    """The text a label shows for this markup, which must be plain text
    (escaped, not bold, no link): what is on the screen, whichever way the
    text was escaped."""
    from gi.repository import Pango

    _ok, attributes, text, _accel = Pango.parse_markup(markup, -1, "\0")
    assert attributes.get_attributes() == [], markup
    return text


def shown_subtitle(row: Adw.ActionRow) -> str:
    """The subtitle as the row shows it. Not get_subtitle(): libadwaita 1.7
    returns it without its markup, 1.8 as set."""
    from gi.repository import Gtk

    (label,) = [w for w in walk(row) if isinstance(w, Gtk.Label) and w.has_css_class("subtitle")]
    assert label.get_use_markup()
    return as_shown(label.get_label())


def button(root, label: str) -> Gtk.Button:
    """The first button with that label."""
    from gi.repository import Gtk

    return next(w for w in walk(root) if isinstance(w, Gtk.Button) and w.get_label() == label)


def plain(text: str) -> str:
    """Without the Unicode isolates around values put into translated texts."""
    return text.replace("\u2068", "").replace("\u2069", "")


def respond(dialog, response):
    """Answer an Adw.AlertDialog like a click on one of its buttons."""
    dialog.force_close()
    dialog.emit("response", response)
    pump()


# --- the elements of the sidebar and the canvas -----------------------------------


def element_row(win, title: str) -> Adw.ExpanderRow:
    from gi.repository import Adw

    return one(win.elements_group, Adw.ExpanderRow, title=title)


def open_page(win, element_title: str, page: str) -> Adw.NavigationPage:
    """Open a page of further options of an element; the page shown."""
    from gi.repository import Adw

    one(element_row(win, element_title), Adw.ActionRow, title=page).emit("activated")
    pump()
    shown = win.sidebar_nav.get_visible_page()
    assert shown.get_title() == page
    return shown


def at(win, x_mm, y_mm) -> tuple[float, float]:
    """A point of the label in the canvas's pixels."""
    return win.preview.canvas.view().to_px(x_mm, y_mm)


def px(win, mm: float) -> float:
    return mm * win.preview.canvas.view().scale


def drag(win, x_mm, y_mm, dx_mm, dy_mm, state=None, touch=False) -> None:
    """Press at a point, move by dx, dy mm (in two steps, as the pointer
    does), release; without modifier keys unless `state` says others."""
    from tavletta.ui import editor

    if state is None:
        state = editor.NO_MODIFIERS
    ed = win.editor
    ed.press(*at(win, x_mm, y_mm), state, touch)
    ed.drag(px(win, dx_mm) / 2, px(win, dy_mm) / 2, state)
    ed.drag(px(win, dx_mm), px(win, dy_mm), state)
    ed.release()


def positions(win) -> list[tuple[float, float]]:
    return [(e.x_mm, e.y_mm) for e in win.label.elements]


# --- files, drag and drop ---------------------------------------------------------


class FakeFileDialog:
    """Stands in for Gtk.FileDialog; answers immediately with `result`."""

    result = None  # path, GLib.Error or exception for *_finish
    instances: list = []

    def __init__(self, **kwargs):
        self.kwargs = kwargs
        self.initial_name = None
        self.initial_folder = None
        self.method = None
        type(self).instances.append(self)

    def set_filters(self, filters):
        self.kwargs["filters"] = filters

    def set_initial_name(self, name):
        self.initial_name = name

    def set_initial_folder(self, folder):
        self.initial_folder = folder.get_path()

    def open(self, parent, cancellable, callback):
        self.method = "open"
        callback(self, "result")

    def save(self, parent, cancellable, callback):
        self.method = "save"
        callback(self, "result")

    def _finish(self, result):
        assert result == "result"
        value = type(self).result
        if isinstance(value, list):  # one answer per dialog
            value = value.pop(0)
        if isinstance(value, BaseException):
            raise value
        if str(value).startswith("https:"):  # a file that is not local
            return Gio.File.new_for_uri(str(value))
        return Gio.File.new_for_path(str(value))

    open_finish = save_finish = _finish


def cancelled():
    return GLib.Error("Dismissed by user")


def png_file(path, size=(40, 20), color="red"):
    from PIL import Image

    Image.new("RGB", size, color).save(os.fspath(path))
    return path


def drop(window, file):
    """Drop a file on the window."""
    from gi.repository import GObject, Gtk

    controllers = window.observe_controllers()
    targets = [
        controllers.get_item(i)
        for i in range(controllers.get_n_items())
        if isinstance(controllers.get_item(i), Gtk.DropTarget)
    ]
    assert len(targets) == 1
    return targets[0].emit("drop", GObject.Value(Gio.File, file), 0.0, 0.0)


def with_cassette(made):
    """A printer with a 25 mm cassette made on that day."""
    return PrinterInfo("Wedge", 25, None, None, "IDLE", cassette=CassetteInfo(made=made))


def use_loaded(win):
    """Print, answer "Different labels loaded" with "Use loaded labels"."""
    win.print_flow.on_print()
    dialog = win.get_visible_dialog()
    assert dialog.get_heading() == "Different labels loaded"
    assert dialog.get_response_label("adapt") == "Use loaded labels"
    respond(dialog, "adapt")

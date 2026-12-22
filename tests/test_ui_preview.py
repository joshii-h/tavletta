"""The GTK window in the test process: the preview: what it shows, its zoom, and the thread that renders it.

Real widgets, faked printer and dialogs (conftest.gui_env); config, settings
and templates live in tmp_path.
"""

from __future__ import annotations

import pytest
from gui import (
    gtk_available,
    one,
    pump,
    render_now,
    toast_titles,
)

pytestmark = pytest.mark.gui
if not gtk_available():
    pytest.skip("no display for GTK", allow_module_level=True)

gi = pytest.importorskip("gi")
gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import GLib, Gtk  # noqa: E402

from tavletta.model import CodeElement, Label, TextElement  # noqa: E402
from tavletta.ui import preview  # noqa: E402

# --- preview -----------------------------------------------------------------------


def test_render_info_overflow_and_warnings(window):
    window.set_label(
        Label(
            tape_mm=25,
            auto_length=False,
            length_mm=20,
            elements=[TextElement(text="x" * 40), CodeElement(data="")],
        ),
        None,
    )
    render_now(window)
    info = window.preview.status.get_text()
    assert info.startswith("25 × 20 mm")
    assert "content scaled down to fit" in info
    assert "Problem: Element 2: the code is empty" in info


def test_render_failure_is_shown(window, monkeypatch):
    def broken(*_args, **_kwargs):
        raise RuntimeError("kaputt")

    monkeypatch.setattr(window.backend, "render_label", broken)
    render_now(window)
    assert window.rendered is None
    assert window.preview.picture.get_paintable() is None
    assert window.preview.status.get_text() == "The preview cannot be drawn"
    window.preview.apply_zoom()  # nothing rendered: no crash, no size change
    # one toast with a report button, not one per keystroke
    render_now(window)
    assert toast_titles(window) == ["The preview cannot be drawn"]
    assert window.toast_log[0].get_button_label() == "Report"


def test_debounced_render(window):
    window.rendered = None
    window.schedule_render()
    first = window._render_source
    window.schedule_render()
    assert window._render_source != first
    assert pump(lambda: window.rendered is not None, timeout=2)
    assert window._render_source == 0


def test_zoom(window):
    length = window.rendered.length_mm
    window.preview.scroller.get_hadjustment().set_page_size(656)
    window.preview.scroller.get_vadjustment().set_page_size(356)
    px_per_mm = min(600 / length, 300 / 50, preview.PREVIEW_PX_PER_MM * 4)
    assert window.preview.zoom == pytest.approx(px_per_mm / preview.PREVIEW_PX_PER_MM)
    assert window.preview.picture.get_size_request() == (
        round(length * px_per_mm),
        round(50 * px_per_mm),
    )
    window.preview.set_zoom(2)
    assert not window.preview.fit_zoom
    assert window.preview.picture.get_size_request() == (round(length * 12), 600)
    window.preview.scroller.get_hadjustment().set_page_size(200)  # no refit when zoomed
    assert window.preview.zoom == 2
    window.preview.set_zoom(100)
    assert window.preview.zoom == 8.0
    window.preview.set_zoom(0.001)
    assert window.preview.zoom == 0.1
    window.preview.set_zoom(None)
    assert window.preview.fit_zoom
    assert window.preview.zoom == pytest.approx(min(144 / length, 6) / preview.PREVIEW_PX_PER_MM)


def test_zoom_buttons(window):
    window.preview.set_zoom(1.0)
    one(window, Gtk.Button, tooltip="Zoom in").emit("clicked")
    assert window.preview.zoom == pytest.approx(1.25)
    one(window, Gtk.Button, tooltip="Zoom out").emit("clicked")
    one(window, Gtk.Button, tooltip="Zoom out").emit("clicked")
    assert window.preview.zoom == pytest.approx(0.8)
    one(window, Gtk.Button, tooltip="Fit to window").emit("clicked")
    assert window.preview.fit_zoom


# --- the preview's render thread --------------------------------------------------------


def test_the_preview_renders_in_its_thread_and_ends_with_the_latest(window):
    """render_preview() returns at once and the preview's one thread renders;
    after an edit while it renders the preview ends with the label as it
    is now (see test_a_render_overtaken_by_typing_is_still_shown); the
    thread is kept."""
    window.label.elements[0].text = "first"
    window.render_preview()
    window.label.elements[0].text = "second, much longer than the first one"
    window.schedule_render()  # the edit: the first result is not the current one
    assert not window.preview_current
    expected = window.render_image()[0].image.size
    assert pump(lambda: window.preview_current, timeout=5)
    assert window.rendered.image.size == expected
    thread = window.preview_worker.thread
    window.label.elements[0].text = "third"
    window.render_preview()
    assert pump(lambda: window.preview_current, timeout=5)
    assert window.preview_worker.thread is thread and thread.name == "tavletta-preview"


def test_a_failed_render_in_the_thread_is_shown(window, monkeypatch):
    def broken(*_args, **_kwargs):
        raise RuntimeError("kaputt")

    monkeypatch.setattr(window.backend, "render_label", broken)
    window.render_preview()
    assert pump(lambda: window.preview.status.get_text() == "The preview cannot be drawn")


def test_the_preview_worker_takes_only_the_latest_request():
    import threading

    from tavletta.ui.window import PreviewWorker

    started = threading.Event()
    release = threading.Event()
    ran, shown = [], []

    def work(name, block=False):
        def run():
            ran.append(name)
            if block:
                started.set()
                release.wait(5)
            return name

        return run

    worker = PreviewWorker(lambda generation, result, error: shown.append(result) or False)
    worker.submit(1, work("one", block=True))
    assert started.wait(5)
    worker.submit(2, work("two"))  # overtaken before it starts: dropped
    worker.submit(3, work("three"))
    release.set()
    assert pump(lambda: shown == ["one", "three"], timeout=5)
    assert ran == ["one", "three"]
    worker.stop()
    assert not worker.thread.is_alive()


def test_a_render_that_cannot_even_start_is_shown(window, monkeypatch):
    """What the render needs is taken in the main loop: a failure there
    (the printer's settings, the label) is shown like any render failure."""

    def broken():
        raise RuntimeError("kaputt")

    monkeypatch.setattr(window, "render_options", broken)
    window.render_preview()
    assert window.preview.status.get_text() == "The preview cannot be drawn"


def test_a_closed_window_ends_its_preview_thread(make_window):
    win = make_window()
    win.render_preview()
    assert pump(lambda: win.preview_current, timeout=5)
    thread = win.preview_worker.thread
    stopped = []
    real = win.preview_worker.stop
    win.preview_worker.stop = lambda timeout=5.0: stopped.append(timeout) or real(timeout)
    win.dirty = False
    assert win.emit("close-request") is False  # it closes
    win._on_destroy(win)  # and when destroyed (twice is fine)
    thread.join(5)
    assert stopped and not thread.is_alive()


def _blocking_render(win, monkeypatch):
    """The backend's render waits for the returned event (once started:
    `started` is set); the render is the real one afterwards."""
    import threading

    started, release = threading.Event(), threading.Event()
    real = win.backend.render_label

    def slow(*args, **kwargs):
        if threading.current_thread().name == "tavletta-preview" and not release.is_set():
            started.set()
            release.wait(5)
        return real(*args, **kwargs)

    monkeypatch.setattr(win.backend, "render_label", slow)
    return started, release


def test_a_render_overtaken_by_typing_is_still_shown(window, monkeypatch):
    """A slow label while typing goes on: the render running when the next
    edit comes is shown when it is done (the preview stays live), then the
    one for the label as it is now; nothing older than what is shown."""
    started, release = _blocking_render(window, monkeypatch)
    window.label.elements[0].text = "first"
    window.render_preview()
    first = window._render_generation
    assert started.wait(5)
    window.label.elements[0].text = "second, longer than the first one"
    window.schedule_render()  # typing goes on: the running render is not dropped
    shown = []
    real_show = window.preview.show_image
    monkeypatch.setattr(
        window.preview, "show_image", lambda *a: shown.append(a[0].size) or real_show(*a)
    )
    release.set()
    assert pump(lambda: window._shown_generation == first, timeout=5)
    assert not window.preview_current  # the edit's render is still to come
    assert len(shown) == 1
    assert pump(lambda: window.preview_current, timeout=5)
    assert len(shown) == 2 and shown[1][0] > shown[0][0]
    # nothing older than what is shown; a failure an edit has overtaken is
    # not shown either (the newer render shows it if it still fails)
    window._show_render(first, None, RuntimeError("old"))
    current = window._render_generation
    window._render_generation += 2  # a render requested, then an edit
    window._show_render(current + 1, None, RuntimeError("overtaken"))
    assert len(shown) == 2 and window._render_error is None and window.toast_log == []


def test_a_render_of_the_label_before_is_not_shown(window, monkeypatch):
    """Another label opened while a render of the one before runs: that
    render is not shown, not even for a moment."""
    started, release = _blocking_render(window, monkeypatch)
    window.render_preview()
    assert started.wait(5)
    shown = []
    monkeypatch.setattr(window.preview, "show_image", lambda *a: shown.append(a))
    other = Label(printer=window.label.printer, tape_mm=window.label.tape_mm)
    other.elements = [TextElement(text="other")]
    window.set_label(other, None)
    release.set()
    assert pump(lambda: window.preview_current, timeout=5)
    assert len(shown) == 1  # only the new label's


def test_a_closed_window_shows_no_render_still_running(make_window, monkeypatch):
    """Closed (win.close(): GTK does not emit destroy then) while its thread
    renders and an edit's render is pending: nothing is shown, a failure
    raises no toast, the pending render never starts, no thread is
    started again and the one running ends."""
    import threading
    import time

    def preview_threads():
        return [t for t in threading.enumerate() if t.name == "tavletta-preview"]

    win = make_window()
    win.present()
    pump()
    started, release = _blocking_render(win, monkeypatch)
    win.render_preview()
    assert started.wait(5)
    thread = win.preview_worker.thread
    before = preview_threads()
    shown = []
    monkeypatch.setattr(win.preview, "show_image", lambda *a: shown.append(a))
    win.label.elements[0].text = "edited just before closing"
    win.schedule_render()  # its timer would fire 120 ms later
    win.close()
    assert win._closed and win._render_source == 0
    release.set()
    deadline = time.monotonic() + 0.4  # past the timer, with the main loop running
    while time.monotonic() < deadline:
        pump()
        time.sleep(0.01)
    thread.join(5)
    pump()
    assert shown == [] and win.toast_log == []
    assert win.preview_worker.thread is thread and not thread.is_alive()
    assert [t for t in preview_threads() if t not in before] == []
    win._show_render(win._render_generation, None, RuntimeError("late"))
    assert win.toast_log == []
    win.preview_worker.submit(win._render_generation + 1, lambda: None)  # refused
    assert win.preview_worker.thread is thread
    generation = win._render_generation
    win.schedule_render()  # an edit after closing: nothing
    assert win.render_preview() is False
    assert win._render_source == 0 and win._render_generation == generation


def test_the_preview_worker_starts_again_after_stop_or_a_fatal_error():
    """A request after stop() (a close that did not happen) or after the
    thread ended on a BaseException is rendered by a new thread."""
    from tavletta.ui.window import PreviewWorker

    shown = []
    worker = PreviewWorker(
        lambda generation, result, error: shown.append((result, error)) or False
    )
    worker.submit(1, lambda: "one")
    assert pump(lambda: len(shown) == 1, timeout=5)
    first = worker.thread
    worker.stop()
    assert not first.is_alive()
    worker.submit(2, lambda: "two")
    assert pump(lambda: len(shown) == 2, timeout=5)
    assert shown[1] == ("two", None) and worker.thread is not first

    def fatal():
        raise SystemExit(3)

    worker.submit(3, fatal)
    assert pump(lambda: len(shown) == 3, timeout=5)
    assert shown[2][0] is None and isinstance(shown[2][1], SystemExit)
    worker.thread.join(5)
    assert not worker.thread.is_alive()  # it ended
    worker.submit(4, lambda: "four")
    assert pump(lambda: len(shown) == 4, timeout=5)
    assert shown[3] == ("four", None)
    worker.stop()


def test_the_preview_thread_drops_the_documents_of_the_label_before(window):
    """A new label: the preview's thread forgets what it decoded for the
    label before (Poppler documents) at once, not at its next render."""
    import gc
    import weakref

    from tavletta.shipping import source

    class Document:
        pass

    kept = []

    def keep():
        document = Document()
        source.drop_stale_documents()
        source._threads.pdf = ("data", document)
        kept.append(weakref.ref(document))
        return None, None

    window.preview_worker.submit(-1, keep)  # older than anything: not shown
    assert pump(lambda: bool(kept), timeout=5)
    assert kept[0]() is not None
    window.set_label(Label(printer=window.label.printer, elements=[]), None)
    if window._render_source:  # no render: the thread drops them on its own
        GLib.source_remove(window._render_source)
        window._render_source = 0
    assert pump(lambda: gc.collect() is not None and kept[0]() is None, timeout=5)


def test_print_does_nothing_more_when_the_render_fails(ready, gui_env, monkeypatch):
    """The render for the print fails: its message is shown (as for the
    preview), no dialog opens, nothing is printed."""

    def broken(*_args, **_kwargs):
        raise RuntimeError("kaputt")

    ready.label.elements[0].text = "edited"
    ready.schedule_render()
    monkeypatch.setattr(ready.backend, "render_label", broken)
    ready.print_flow.on_print()
    assert ready.rendered is None
    assert ready.preview.status.get_text() == "The preview cannot be drawn"
    assert ready.get_visible_dialog() is None and gui_env.prints == []
    assert toast_titles(ready)[-1] == "The preview cannot be drawn"


def test_a_fixed_length_in_high_quality_shows_the_users_length(window):
    """QL high quality renders pixel pairs (20.5 mm: 20.55 mm): the status
    line and the print dialog say the length set (20 mm, as at standard
    quality), not one rounded up from the pixels (21 mm)."""
    window.set_backend("brother_ql")
    window.printer_settings.update(quality="high")
    window.label.auto_length = False
    window.label.length_mm = 20.5
    render_now(window)
    assert window.rendered.image.width % 2 == 0
    assert window.rendered.length_mm == 20.5
    status = window.preview.status.get_text()
    assert window.size_text(20.5) in status and window.size_text(20.55) not in status
    body = window.print_flow._body(window.print_flow.choices())
    assert body == window.size_text(20.5)


def test_an_overtaken_render_is_shown_with_its_own_tape(window, monkeypatch):
    """The tape changes while a render runs: the render is shown for the
    tape (and resolution) it was made for, not the label's of now."""
    started, release = _blocking_render(window, monkeypatch)
    old = window.label.tape_mm
    window.render_preview()
    assert started.wait(5)
    calls = []
    real_show = window.preview.show_image
    monkeypatch.setattr(
        window.preview, "show_image", lambda *a: calls.append(a[2]) or real_show(*a)
    )
    widths = window.backend.capabilities.tape_widths_mm
    new = next(w for w in widths if w != old)
    window.label.tape_mm = new
    window.schedule_render()
    release.set()
    assert pump(lambda: window.preview_current, timeout=5)
    assert calls == [old, new]
    assert window.rendered_dpi == window.print_dpi()


def test_a_render_that_cannot_start_is_not_replaced_by_an_older_one(window, monkeypatch):
    """Preparing the render of an edit fails while an older one runs: the
    older result does not replace the failure's message."""
    started, release = _blocking_render(window, monkeypatch)
    window.render_preview()
    assert started.wait(5)

    def broken():
        raise RuntimeError("cannot expand")

    monkeypatch.setattr(window, "_render_work", broken)
    window.render_preview()
    assert window.preview.status.get_text() == "The preview cannot be drawn"
    release.set()
    window.preview_worker.thread.join(0.5)
    pump(lambda: False, timeout=0.3)
    assert window.rendered is None
    assert window.preview.status.get_text() == "The preview cannot be drawn"


def test_a_document_reopened_by_a_running_render_is_dropped_too(window):
    """A render of label A still running when B opens opens A's document
    again after clear_caches(): the thread drops it all the same."""
    import gc
    import threading
    import weakref
    from unittest import mock

    from tavletta.shipping import source

    opened = []

    class Document:
        pass

    def fake_open(_raw):
        document = Document()
        opened.append(weakref.ref(document))
        return document

    go, carry_on, done = threading.Event(), threading.Event(), threading.Event()

    def work():
        source._pdf("QUFB")  # label A's document
        go.set()
        carry_on.wait(5)
        source._pdf("QUFB")  # the render goes on after the label changed
        done.set()
        return

    with (
        mock.patch.object(source, "_open_pdf", fake_open),
        mock.patch.object(source, "_decoded", lambda data: b""),
    ):
        window.preview_worker.submit(-1, work)  # older than anything: not shown
        assert go.wait(5)
        window.set_label(Label(printer=window.label.printer, elements=[]), None)
        if window._render_source:  # no render: only the drop
            GLib.source_remove(window._render_source)
            window._render_source = 0
        carry_on.set()
        assert done.wait(5)
        assert pump(
            lambda: gc.collect() is not None and all(r() is None for r in opened), timeout=5
        )
    assert len(opened) == 2


def test_the_preview_texture_takes_the_pixels_as_they_are():
    from PIL import Image

    for mode, color in (("RGB", (1, 2, 3)), ("RGBA", (1, 2, 3, 4)), ("L", 7), ("1", 1)):
        image = Image.new(mode, (5, 3), color)
        texture = preview.texture(image)
        assert (texture.get_width(), texture.get_height()) == (5, 3), mode

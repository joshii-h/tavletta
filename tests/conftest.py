"""Shared fixtures: images, labels, a fake VC-500W and a GTK window.

The printer is never contacted: vc500w._connect (cab._connect, raw._connect)
is always replaced, either by a refusal (autouse) or by FakeVC500W, which
answers the protocol like the device does. IPP (ipp.send: CUPS on this
computer, network printers) and Avahi (the system D-Bus, raw._browse) are
refused too, unless a test brings its own fake (or is marked real_ipp: a
server on 127.0.0.1). A refusal is recorded and fails the test at its end,
also when it happened in a background thread, where an exception is lost.
Serial ports (NIIMBOT) are never opened either: serialport finds none and
os.open refuses /dev/ttyACM*. The GUI tests replace query/print/discover of
every backend, except those of a test marked real_backends.
"""

from __future__ import annotations

import base64
import contextlib
import io
import os
import re
import threading
from collections.abc import Iterator
from datetime import date
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

# The same fonts on every computer: "Sans", "Serif" and "Monospace" are DejaVu
# (tests/fonts.conf), not what this computer or its user prefers. Set before
# anything asks fontconfig (it reads the variable once), so before the imports.
os.environ["FONTCONFIG_FILE"] = str(Path(__file__).with_name("fonts.conf"))

import pytest
from fake_backends import FakeDieCut, FakeMono, FakePages
from gi.repository import Gio, GLib
from gui import (
    ALL_MODES,
    FakeFileDialog,
    gtk_available,
    pump,
    render_now,
    searching,
    stop_window_threads,
)
from PIL import Image, ImageChops

from tavletta import cli
from tavletta.backends import (
    backends,
    brother_ql,
    cab,
    get_backend,
    ipp,
    mdns,
    ptouch,
    raw,
    serialport,
    usb,
    vc500w,
)
from tavletta.backends.base import CassetteInfo, HostMemory, PrinterInfo, Progress
from tavletta.model import CodeElement, Label, TextElement
from tavletta.sheets import Sheet
from tavletta.storage import save_label

# The fake OIDC provider listens on loopback: a proxy of the environment must
# not carry the requests to it (urllib takes it from http_proxy). Debian's
# pybuild sets http_proxy to a closed port to keep a package build offline.
for _name in ("no_proxy", "NO_PROXY"):
    os.environ[_name] = ",".join(
        filter(None, (os.environ.get(_name), "127.0.0.1", "localhost", "::1"))
    )


def _png_b64(size=(20, 10), color="red", mode="RGB", fmt="PNG", exif=None) -> str:
    buf = io.BytesIO()
    img = Image.new(mode, size, color)
    if exif is not None:
        img.save(buf, format=fmt, exif=exif)
    else:
        img.save(buf, format=fmt)
    return base64.b64encode(buf.getvalue()).decode()


@pytest.fixture
def png_b64():
    """Factory: base64 encoded image file of the given size and colour."""
    return _png_b64


@pytest.fixture
def make_label():
    """Factory for labels; defaults keep renders small and font independent."""

    def factory(**kwargs) -> Label:
        kwargs.setdefault("tape_mm", 25)
        kwargs.setdefault("elements", [])
        return Label(**kwargs)

    return factory


def ink_bbox(image: Image.Image, background) -> tuple[int, int, int, int] | None:
    """Bounding box (x0, y0, x1, y1 exclusive) of everything that is not background."""
    blank = Image.new(image.mode, image.size, background)
    return ImageChops.difference(image.convert(blank.mode), blank).getbbox()


def run(*argv) -> int:
    """`tavletta ...` in this process; its exit code."""
    return cli.main([str(a) for a in argv])


class Clock:
    """A monotonic clock the test moves on."""

    def __init__(self):
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


def make_sheet(**kwargs) -> Sheet:
    """A sheet of 24 labels on A4, or with other values."""
    values = {
        "brand": "Test",
        "part": "1",
        "description": "",
        "paper": (210.0, 297.0),
        "shape": "rectangle",
        "width": 70.0,
        "height": 37.0,
        "layouts": ((3, 8, 0.0, 0.5, 70.0, 37.0),),
        "paper_name": "A4",
    }
    values.update(kwargs)
    return Sheet(**values)


def drop_instance_overrides() -> list[str]:
    """Remove methods set on the backend singletons' instances (what
    monkeypatch.setattr(get_backend(x), "query", ...) leaves when it undoes
    itself: the original bound method, which then hides any patch of the
    class); returns what it removed, as "backend.name"."""
    removed = []
    for backend in backends():
        for name, value in list(vars(backend).items()):
            if callable(value) and callable(getattr(type(backend), name, None)):
                del vars(backend)[name]
                removed.append("%s.%s" % (backend.id, name))
    return removed


@pytest.fixture(autouse=True)
def _fresh_backends():
    """Every test starts with the backends' own methods: before it, not
    after it, so the order of the fixtures' teardowns does not matter."""
    drop_instance_overrides()


@pytest.fixture(autouse=True)
def _no_network(request, monkeypatch):
    """Safety net: no test may reach a real printer, CUPS or Avahi."""
    violations: list[str] = []

    def refusal(what: str):
        def refuse(*args, **_kwargs):
            violations.append("%s %r" % (what, args[:1]))
            if what == "D-Bus":
                from gi.repository import GLib

                raise GLib.Error("system D-Bus (Avahi) in a test")
            if what == "IPP":
                raise ipp.IppError("IPP in a test")
            raise AssertionError("network access to the printer in a test")

        return refuse

    monkeypatch.setattr(vc500w, "_connect", refusal("printer"))
    monkeypatch.setattr(cab, "_connect", refusal("printer"))
    monkeypatch.setattr(cab, "_fetch_setup", refusal("printer"))  # nor its web interface
    monkeypatch.setattr(cab, "_fetch_counters", refusal("printer"))
    for backend in backends():  # nor remember one of another test
        for memory in vars(backend).values():
            if isinstance(memory, HostMemory):
                memory.clear()
    monkeypatch.setattr(brother_ql, "_connect", refusal("printer"))
    monkeypatch.setattr(ptouch, "_connect", refusal("printer"))
    monkeypatch.setattr(ptouch, "_browse", refusal("mDNS"))  # nor search the network
    monkeypatch.setattr(raw, "_connect", refusal("printer"))  # ZPL, EPL2, TSPL, ESC/POS, DYMO
    # nor search the real network for them (mDNS)
    # (raw printers: no search finds nothing; their tests rely on that)
    monkeypatch.setattr(raw, "_browse", lambda *_args, **_kwargs: [])
    # nor see the USB printers of the machine the tests run on
    monkeypatch.setattr(usb, "SYSFS", Path("/nonexistent/usbmisc"))
    monkeypatch.setattr(usb, "USB_DEVICES", Path("/nonexistent/usb-devices"))
    monkeypatch.setattr(mdns.Gio, "bus_get_sync", refusal("D-Bus"))
    if request.node.get_closest_marker("real_ipp") is None:
        monkeypatch.setattr(ipp, "send", refusal("IPP"))
    monkeypatch.setattr(serialport, "SYSFS", Path("/nonexistent/tty"))
    monkeypatch.setattr(serialport, "BY_ID", Path("/nonexistent/serial/by-id"))
    monkeypatch.setattr(os, "open", _guarded_open)
    yield
    assert not violations, "network access in a test: %s" % ", ".join(violations)


# serial ports and USB printer devices (/dev/usb/lp*) a printer (or anything
# else) may sit on: never opened in a test; the fake printers are pseudo
# terminals (/dev/pts/N) or files in tmp_path
REAL_SERIAL = re.compile(r"^/dev/(tty(ACM|USB)\d*|serial/|usb/lp\d*)")
_real_open = os.open


def _guarded_open(path, flags, *args, **kwargs):
    name = os.fsdecode(path) if isinstance(path, (str, bytes, os.PathLike)) else ""
    if name and (REAL_SERIAL.match(name) or REAL_SERIAL.match(os.path.realpath(name))):
        raise AssertionError("a test opened the printer device %s" % name)
    return _real_open(path, flags, *args, **kwargs)


# --- fake VC-500W on the protocol level ------------------------------------

XML_HEAD = '<?xml version="1.0" encoding="UTF-8"?>\n'


def answer(code=0, comment="", payload=None) -> str:
    """A status answer as the printer sends it; read answers carry a payload
    after the status block (labelprinter skips two bytes before it)."""
    head = XML_HEAD + "<status>\n<code>%d</code>\n<comment>%s</comment>\n" % (code, comment)
    if payload is None:
        return head + "</status>\n"
    return head + "<datasize>%d</datasize>\n</status>\n\n" % (len(payload) + 1) + payload


def status(state="IDLE", stage="SUCCESS", error="NONE", remain=150.0) -> dict:
    return {"state": state, "stage": stage, "error": error, "remain": remain}


class FakeVC500W:
    """Answers config/status/print requests; records everything."""

    def __init__(self):
        self.config = {
            "model_name": "Wedge",
            "serial_number": "B0123456789",
            "fw_version_number": "2026031504",
            "crossweb_dpi": "320",
            "cassette_type": "1",
            "width_inches": "1.000",
            "width_inches_media": "0.950",
            "media_id": "ABC123456XYZ",
            "cassette_sn": "180529-0116G133390-0084",
            "media_length_initial": "197",
        }
        self.modes = [("vivid", 0, 317), ("color", 1, 264), ("bw", 2, 400)]
        self.statuses = [status()]  # one per status request, the last repeats
        self.after_print = []  # statuses after the data, before turning idle again
        self.print_code = 0
        self.print_codes: list[int] = []  # answers to the next print requests, then print_code
        self.print_comment = ""
        self.log: list = []
        self.closed = 0

    def config_xml(self) -> str:
        fields = "".join("<%s>%s</%s>\n" % (k, v, k) for k, v in self.config.items())
        modes = "".join(
            "<media_mode>\n<mode>%s</mode>\n<speed>%d</speed>\n<lpi>%d</lpi>\n</media_mode>\n" % m
            for m in self.modes
        )
        return XML_HEAD + "<config>\n" + fields + modes + "</config>\n"

    def status_xml(self) -> str:
        s = self.statuses.pop(0) if len(self.statuses) > 1 else self.statuses[0]
        remain = "" if s["remain"] is None else "<remain>%s</remain>\n" % s["remain"]
        return (
            XML_HEAD
            + "<status>\n<print_state>%(state)s</print_state>\n" % s
            + "<print_job_stage>%(stage)s</print_job_stage>\n" % s
            + "<print_job_error>%(error)s</print_job_error>\n" % s
            + remain
            + "</status>\n"
        )

    def prints(self) -> list[str]:
        return [entry[1] for entry in self.log if entry[0] == "print"]

    def data(self) -> list[bytes]:
        return [entry[1] for entry in self.log if entry[0] == "data"]

    def names(self) -> list[str]:
        return [entry[0] for entry in self.log]


class FakeConnection:
    def __init__(self, device: FakeVC500W):
        self.device = device
        self.pending: list[str] = []

    def send_message(self, question):
        xml = question.get_data()
        assert xml.startswith(XML_HEAD)
        device = self.device
        if "<path>/config.xml</path>" in xml:
            device.log.append(("config",))
            self.pending.append(answer(payload=device.config_xml()))
        elif "<path>/status.xml</path>" in xml:
            device.log.append(("status",))
            self.pending.append(answer(payload=device.status_xml()))
        else:
            assert "<print>" in xml, xml
            device.log.append(("print", xml[len(XML_HEAD) :]))
            code = device.print_codes.pop(0) if device.print_codes else device.print_code
            self.pending.append(answer(code, device.print_comment))

    def get_message(self, long_timeout=False, buffer_size=4096):
        if not self.pending:
            raise TimeoutError("timed out")
        self.device.log.append(("read", long_timeout))
        return self.pending.pop(0)

    def send_file(self, handle):
        device = self.device
        device.log.append(("data", handle.read()))
        device.statuses = list(device.after_print) + [status()]
        self.pending.append(answer())

    def close(self):
        self.device.closed += 1
        self.device.log.append(("close",))


MAX_SLEEPS = 5000  # a polling loop that never ends fails instead of hanging


@pytest.fixture
def printer(monkeypatch):
    """A fake VC-500W behind vc500w._connect; no real sleeping: the fake
    clock only advances by the time vc500w sleeps."""
    device = FakeVC500W()
    calls = []
    waits = []
    sleeps = []
    now = [1000.0]

    def connect(host, port, wait=None):
        calls.append((host, port))
        waits.append(wait)
        return FakeConnection(device)

    def sleep(seconds):
        sleeps.append(seconds)
        now[0] += seconds
        if len(sleeps) > MAX_SLEEPS:
            raise AssertionError("endless polling")

    monkeypatch.setattr(vc500w, "_connect", connect)
    monkeypatch.setattr(vc500w, "_sleep", sleep)
    monkeypatch.setattr(vc500w, "_clock", lambda: now[0])
    return SimpleNamespace(device=device, calls=calls, waits=waits, sleeps=sleeps, now=now)


# --- files ------------------------------------------------------------------


@contextlib.contextmanager
def read_only(path: Path) -> Iterator[None]:
    """The file without write permission (mode 444) meanwhile. Root may
    write it all the same (the CI runs the tests as root in a container),
    so for root os.access, which Tavletta asks before it replaces a file,
    answers for it as for anyone else: no writing."""
    target = os.path.realpath(path)
    real_access = os.access

    def access(name, mode, *args, **kwargs):
        if mode & os.W_OK and os.path.realpath(name) == target:
            return False
        return real_access(name, mode, *args, **kwargs)

    path.chmod(0o444)
    try:
        with mock.patch("os.access", access) if os.geteuid() == 0 else contextlib.nullcontext():
            yield
    finally:
        path.chmod(0o644)


# --- GTK -------------------------------------------------------------------


@pytest.fixture(scope="session")
def gtk_app():
    if not gtk_available():
        pytest.skip("no display for GTK")
    from gi.repository import Adw

    application = Adw.Application(
        application_id="xyz.joshuahirsig.Tavletta.Tests",
        flags=Gio.ApplicationFlags.NON_UNIQUE,
    )
    application.register(None)
    return application


@pytest.fixture
def gui_env(request, monkeypatch, tmp_path):
    """The VC-500W backend with faked query/print/discover; config in tmp_path.
    A test marked real_backends("cab", ...) keeps those backends' query and
    print_label, to run them against a fake of their protocol."""
    if not gtk_available():
        pytest.skip("no display for GTK")
    from tavletta import settings as config

    backend = get_backend("vc500w")
    env = SimpleNamespace(
        queries=[],
        prints=[],
        discovers=0,
        query_result=PrinterInfo("Wedge", 25, 4000, 5000, "IDLE"),
        query_error=None,
        print_error=None,
        print_result=None,
        stages=[],  # printer stages reported while printing
        found=[],
        found_all=[],  # (backend, FoundPrinter) the search of all models finds
        finds=0,
        configured=None,
        tmp=tmp_path,
        backend=backend,
    )

    def query(host):
        env.queries.append(host)
        if env.query_error:
            raise env.query_error
        return env.query_result

    def print_label(image, host, options, progress=None):
        env.prints.append((image, host, options))
        for stage in [""] + env.stages:
            progress(Progress(1, options.copies, stage))
        if env.print_error:
            raise env.print_error
        return env.print_result

    def discover(timeout=3.0):
        env.discovers += 1
        return list(env.found)

    real = {name for mark in request.node.iter_markers("real_backends") for name in mark.args}
    for each in backends():  # never the real printers: CUPS, Avahi, the network
        if each.id not in real:
            monkeypatch.setattr(each, "query", query)
            monkeypatch.setattr(each, "print_label", print_label)
        monkeypatch.setattr(each, "discover", discover)
        monkeypatch.setattr(each, "configured_host", lambda: env.configured)
    from tavletta.ui import printer as ui_printer

    def find_all(timeout=3.0):
        env.finds += 1
        return list(env.found_all)

    monkeypatch.setattr(ui_printer, "find_all", find_all)
    monkeypatch.setattr(ui_printer, "_found", None)  # nothing of another test's search
    monkeypatch.setattr(config, "CONFIG_DIR", tmp_path / "config")
    monkeypatch.setattr(config, "SETTINGS_FILE", tmp_path / "config" / "settings.json")
    monkeypatch.setattr(config, "TEMPLATE_DIR", tmp_path / "templates")
    monkeypatch.delenv("TAVLETTA_SCREENSHOT", raising=False)
    monkeypatch.setenv("LC_ALL", "de_CH.UTF-8")  # units: automatic = mm
    return env


@pytest.fixture
def make_window(gtk_app, gui_env, monkeypatch):
    """Factory for windows with recorded toasts; settings can be preset."""
    from gi.repository import Adw

    from tavletta.settings import Settings
    from tavletta.ui import window as ui_window

    windows = []
    real = Adw.Dialog.present

    def present(dialog, parent):
        parent.last_dialog = dialog
        real(dialog, parent)

    monkeypatch.setattr(Adw.Dialog, "present", present)

    def factory(settings=None, settle=True):
        if settings is not None:
            Settings(settings).save()
        win = ui_window.Window(gtk_app)
        win.toast_log = []
        win.toasts.add_toast = win.toast_log.append
        win.last_dialog = None  # the dialog presented last, open or not
        windows.append(win)
        if settle:  # let the startup printer search/query finish
            pump(lambda: not searching(win))
            render_now(win)
        return win

    yield factory
    stop_window_threads(windows)


@pytest.fixture
def window(make_window):
    return make_window()


@pytest.fixture
def file_dialog(monkeypatch):
    """Gtk.FileDialog replaced by gui.FakeFileDialog; set its `result`."""
    from gi.repository import Gtk

    class Dialog(FakeFileDialog):
        instances = []

    monkeypatch.setattr(Gtk, "FileDialog", Dialog)
    return Dialog


@pytest.fixture
def launched(monkeypatch):
    """Gtk.UriLauncher replaced; the list of URLs it was asked to open
    (set `fail` to make launching fail)."""
    from gi.repository import Gtk

    class Launcher:
        @staticmethod
        def new(url):
            launcher = Launcher()
            launcher.url = url
            return launcher

        def launch(self, parent, cancellable, callback):
            urls.append(self.url)
            callback(self, "result")

        def launch_finish(self, result):
            assert result == "result"
            if urls.fail:
                raise GLib.Error("no browser")
            return True

    class Urls(list):
        fail = False

    urls = Urls()
    monkeypatch.setattr(Gtk, "UriLauncher", Launcher)
    return urls


@pytest.fixture
def ready(make_window, gui_env):
    """A window connected to a (fake) printer with a 25 mm cassette."""
    gui_env.configured = "VC.local"
    win = make_window()
    assert win.label.tape_mm == 25
    return win


@pytest.fixture
def saved(tmp_path):
    path = tmp_path / "saved.tavletta"
    save_label(Label(tape_mm=19, elements=[CodeElement(data="42")]), path)
    return path


@pytest.fixture
def detailed(make_window, gui_env):
    """Connected to a printer that reports modes, firmware and an old cassette."""
    gui_env.configured = "VC.local"
    gui_env.query_result = PrinterInfo(
        "Wedge",
        25,
        4000,
        5000,
        "IDLE",
        modes=ALL_MODES,
        firmware="2026031504",
        cassette=CassetteInfo("ABC123456", "180529-0116G", date(2018, 5, 29), 24.1),
    )
    return make_window()


@pytest.fixture
def die_cut(gui_env):
    """The fake die-cut printer, registered."""
    yield from _registered(FakeDieCut())


@pytest.fixture
def page_printer(gui_env):
    """The fake page printer, registered."""
    yield from _registered(FakePages())


def _registered(backend):
    from tavletta.backends import register, unregister

    register(backend)
    yield backend
    unregister(backend.id)


@pytest.fixture
def mono(gui_env):
    """The fake black-and-white tape printer, registered."""
    yield from _registered(FakeMono())


# --- the print server ----------------------------------------------------------


class ServerPrinter(FakeMono):
    """The fake printer of the server tests: `gate` holds a print until it
    is set, `started` tells that one began."""

    def __init__(self):
        super().__init__()
        self.gate: threading.Event | None = None
        self.started = threading.Event()

    def print_label(self, image, host, options, progress=None):
        self.started.set()
        if self.gate is not None:
            assert self.gate.wait(10), "the test never opened the gate"
        return super().print_label(image, host, options, progress)


@pytest.fixture
def server_env(monkeypatch, tmp_path):
    """A fake printer registered, the real ones unable to reach anything,
    settings and labels folder in tmp_path, a label "box" in it."""
    from tavletta import settings as config
    from tavletta.backends import backends, register, unregister

    def refuse(*_args, **_kwargs):
        raise AssertionError("a real printer was contacted in a test")

    for backend in backends():
        monkeypatch.setattr(backend, "discover", lambda timeout=3.0: [])
        monkeypatch.setattr(backend, "query", refuse)
        monkeypatch.setattr(backend, "print_label", refuse)
    monkeypatch.setattr(config, "CONFIG_DIR", tmp_path / "config")
    monkeypatch.setattr(config, "SETTINGS_FILE", tmp_path / "config" / "settings.json")
    printer = ServerPrinter()
    register(printer)
    labels = tmp_path / "labels"
    labels.mkdir()
    save_label(
        Label(
            printer="fake-mono",
            tape_mm=12,
            elements=[TextElement(text="Box {=counter}", name="title")],
        ),
        labels / "box.tavletta",
    )
    yield SimpleNamespace(printer=printer, labels=labels, tmp=tmp_path)
    unregister(printer.id)


@pytest.fixture
def make_server(server_env):
    """Factory: an HTTP server on 127.0.0.1 and a free port, in a thread;
    returns (server, base URL). Stopped after the test."""
    from tavletta.server.http import Config, Server
    from tavletta.server.service import Service
    from tavletta.settings import Settings

    servers = []

    def factory(
        token=None, mcp=True, settings=None, allowed=(), printers=None, discover=False, **config
    ):
        data = (
            settings
            if settings is not None
            else {"printers": {"fake-mono": {"host": "mono.local"}}}
        )
        service = Service(
            server_env.labels,
            allowed,
            settings=lambda: Settings(dict(data)),
            printers=printers,
            discover=discover,
        )
        server = Server(Config("127.0.0.1", 0, token, mcp, **config), service)
        thread = threading.Thread(
            target=server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True
        )
        thread.start()
        servers.append((server, thread))
        return server, "http://127.0.0.1:%d" % server.server_address[1]

    yield factory
    for server, thread in servers:
        server.shutdown()
        server.server_close()
        server.service.close(timeout=5)
        thread.join(5)


@pytest.fixture
def api(make_server):
    """A server without a token and with the settings of make_server."""
    server, base = make_server()
    port = server.server_address[1]
    return SimpleNamespace(server=server, base=base, port=port, service=server.service)


@pytest.fixture
def sysfs(tmp_path, monkeypatch):
    """A fake /sys/class/usbmisc; add(lpN, device id, usb serial)."""
    root = tmp_path / "usbmisc"
    root.mkdir()
    monkeypatch.setattr(usb, "SYSFS", root)
    monkeypatch.setattr(usb, "DEV", Path("/dev/usb"))

    def add(name, ieee1284_id=None, serial=None):
        device = root / name / "device"
        device.mkdir(parents=True)
        if ieee1284_id is not None:
            (device / "ieee1284_id").write_text(ieee1284_id)
        if serial is not None:
            (root / name / "serial").write_text(serial + "\n")  # device/../serial

    return add

"""What the server can do, for HTTP and MCP alike.

Labels come from the labels folder or as content in the request; values,
data rows and checks work as on the command line (cli.py), whose pieces
are used here: a label prints the same from the window, the command line
and the server. Messages are translated in the language of the request
(i18n.language()), errors are ApiError.
"""

from __future__ import annotations

import base64
import contextlib
import errno
import fnmatch
import functools
import hashlib
import io
import ipaddress
import json
import logging
import os
import re
import secrets
import socket
import stat
import threading
import time
from collections.abc import Callable, Iterator, Mapping
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from pathlib import Path
from types import EllipsisType
from urllib.parse import SplitResult, urlsplit, urlunsplit

from tavletta import __version__
from tavletta.backends import backends, get_backend
from tavletta.backends.base import (
    Backend,
    PreparedLabel,
    PrinterError,
    PrinterInfo,
    PrintOptions,
)
from tavletta.cli import (
    EXIT_COUNTER,
    EXIT_FILE,
    EXIT_LABEL,
    QUERY_FINISH,
    QUERY_WAIT,
    REFUSED,
    CliError,
    DataColumnSet,
    _check_rows,
    _options,
    _sheet_job,
    apply_assignments,
    ask_printer,
)
from tavletta.editing import Geometry
from tavletta.i18n import _, ngettext, plain
from tavletta.job import Job, PrepareFailed, labels_reported, other_labels, preview_image
from tavletta.merge import MergeError, limits, read_book_data, without_header
from tavletta.model import CodeElement, ImageElement, Label, LabelError, PageElement, TextElement
from tavletta.render import RenderTooLarge, RenderWarning, limited
from tavletta.serial import (
    Series,
    SeriesError,
    SeriesProgress,
    SeriesResult,
    print_series,
    read_rows,
    row_span,
    unknown_columns,
    used_columns,
)
from tavletta.server.config import LOCAL, Caller, NamedPrinter
from tavletta.server.errors import ApiError, bad_request, invalid_field, not_found
from tavletta.server.jobs import PRINTING, WAITING, Failure, JobQueue, PrintJob, QueueFull
from tavletta.server.paths import LABEL_SUFFIX, LabelsDir
from tavletta.server.requests import (
    MAX_COPIES,
    DataRequest,
    LabelRequest,
    PreviewRequest,
    PrintRequest,
)
from tavletta.settings import PrinterSettings, Settings
from tavletta.sheets.layout import MAX_LABELS, SheetJob
from tavletta.storage import (
    LockStopped,
    LockTimeout,
    data_inside,
    load_label,
    locked,
    saved_counter,
    store_counter,
    writable,
)
from tavletta.texts import (
    OTHER_LABELS,
    OTHER_RESOLUTION,
    backend_name,
    code_text,
    data_error_text,
    label_error_text,
    other_labels_warning,
    other_resolution_warning,
    printed_remark,
    printer_error_text,
    save_error_text,
    series_stop_text,
    too_many_labels_text,
    unknown_columns_text,
    warning_text,
)
from tavletta.typeset import font_installed
from tavletta.units import unit_for
from tavletta.variables import BUILTIN, Values, label_names, uses_counter

log = logging.getLogger(__name__)
DISCOVERY_SECONDS = 30.0  # printers found are remembered this long
STATUS_SECONDS = 5.0  # the state of printers in the list, as long
# other labels loaded (_printer_warnings()): the printer's last answer counts
# this long, while it is asked anew in the background; a printer not known
# yet is waited for this long by a preview or a print request (a later
# answer counts for the next one, and for the job when it prints)
KNOWN_SECONDS = 60.0
STATE_WAIT = 1.0
MAX_HOST = 512
RENDERS = 2  # renders for previews and checks at once: a large label takes much memory
RENDER_WAIT = 20.0  # seconds a request waits for one, then 503
MAX_WAITERS = 8  # requests waiting for one; more get 503 at once
MAX_PICTURES = 50  # image and code elements of a label: each takes time to draw
# what one label of a request may be: a text of thousands of lines, or
# thousands of elements, would take gigabytes and minutes to render
MAX_ELEMENTS = 200
MAX_TEXT = 5000  # characters of one text or code, filled in
MAX_LINES = 100
# of any one image made while rendering, and of all elements of a label
# drawn together; the image files of a label, decoded, get half of it
# together (render.Limits.image_pixels)
MAX_PIXELS = 40_000_000
# an upload or delete waits this long for a print of the label to end
LABEL_FREE_SECONDS = 5.0
STOP_SECONDS = 0.1  # a job waiting for its label file looks this often whether it is canceled
# an upload left in the labels folder by a server that was killed while it
# checked it (_upload()) is removed at the next start once this old
STALE_UPLOAD_SECONDS = 3600.0
# cells of a data file read for the web page (POST /data): its rows come
# back as JSON and go out again as data_rows, which --max-body limits
MAX_DATA_CELLS = 500_000
# data files read for POST /data at once, apart from the render slots (a
# preview waits for no spreadsheet), and one per client address at a time
DATA_PARSES = 1
# seconds reading one may take: a few MB of XLSX can unpack to millions of
# XML elements (merge.limits), which the app reads, but a server must not
# spend half a minute on for anyone with the role preview
DATA_SECONDS = 10.0
MAX_DATA_CHARS = 16 * 1024 * 1024  # of the answer's names and values together


@dataclass
class Prepared:
    """A label filled in and checked, ready to be previewed or printed."""

    label: Label
    path: Path | None  # the label file; None for a label sent as content
    backend: Backend
    settings: Settings
    printer: PrinterSettings
    options: PrintOptions
    values: Values
    rows: list[dict[str, str]]  # data rows; [] for a label without
    indexes: list[int]  # the rows to print
    fixed_time: bool  # "date" was set: the time is not that of printing
    fixed_counter: bool  # counter_start was given
    named: NamedPrinter | None = None  # the printer of printers.toml it is for
    # a label sheet (page printers): every label a position, as in the app
    sheet: SheetJob | None = None
    # print requests: the label file as it was read (_FileState): a job is
    # not queued for a file replaced since
    source: _FileState | None = None

    def job(self, values: Values | None = None, index: int | None = None) -> Job:
        columns = self.rows[self.indexes[0] if index is None else index] if self.rows else None
        return Job(
            self.backend,
            self.label,
            self.options,
            self.printer.safe_mm,
            values or self.values,
            columns,
            self.sheet,
        )


@dataclass
class Checked:
    """A print request filled in and checked, not queued yet."""

    request: PrintRequest
    prepared: Prepared
    warnings: list[RenderWarning]
    save: bool  # the next counter value goes into the label file
    total: int  # labels


@dataclass
class Preview:
    png: bytes
    width: int
    height: int
    warnings: list[dict[str, str]]
    # where the elements are in the image (editing.Geometry, in mm) and the
    # image's resolution; None for the printer's view (turned, cut)
    geometry: dict | None = None

    def to_dict(self) -> dict:
        return {
            "width": self.width,
            "height": self.height,
            "warnings": self.warnings,
            "png": base64.b64encode(self.png).decode(),
            "geometry": self.geometry,
        }


def _warning(key: str, message: str) -> dict[str, str]:
    return {"code": key, "message": plain(message)}


def _cli_error(error: CliError) -> ApiError:
    """The command line's errors (already translated) as API errors."""
    status, code = {
        EXIT_LABEL: (422, "label_unprintable"),
        EXIT_FILE: (422, "file_problem"),
        EXIT_COUNTER: (409, "counter_not_saved"),
    }.get(error.code, (400, "bad_request"))
    return ApiError(status, code, str(error))


# a printer on a USB serial port (serialport.device_path()): its device file
# or a stable name udev made for one, no other file
_SERIAL_PORT = re.compile(r"/dev/(?:tty(?:ACM|USB)\d+|serial/by-(?:id|path)/(?!\.\.?\Z)[^/]+)\Z")
_BARE_PORT = re.compile(r"tty(?:ACM|USB)\d+\Z")  # "ttyACM0", the same without /dev


def _ipv6(text: str) -> ipaddress.IPv6Address | None:
    try:
        return ipaddress.IPv6Address(text)
    except ValueError:
        return None


def _split(host: str) -> SplitResult:
    """The parts of a printer address, a URI or not; an IPv6 address as
    people write it ("2001:db8::5", also with a path) gets the brackets it
    needs in a URI. ValueError for one that cannot be read."""
    if "://" in host:
        return urlsplit(host)
    name, slash, path = host.partition("/")
    if _ipv6(name):
        name = "[%s]" % name
    return urlsplit("//" + name + slash + path)


def plain_address(host: str) -> str:
    """An IPv6 address in brackets without them: only a URI or a port needs
    them, and looked up as a name "[2001:db8::5]" is none."""
    inner = host[1:-1] if host.startswith("[") and host.endswith("]") else ""
    return inner if _ipv6(inner) else host


def host_name(host: str) -> str | None:
    """The host a printer address names, lower case: of "ipp://Cab.local:631/
    ipp/print" "cab.local", of "192.0.2.5" itself, of a CUPS queue name the
    name; an IPv6 address in its short form; of a USB serial port its path
    as it is ("/dev/ttyACM0"). None for no address: not printable ASCII,
    spaces, a user name or password ("user@host", which would also hide the
    real host from a pattern), or no host at all."""
    if not 0 < len(host) <= MAX_HOST or not all(33 <= ord(c) < 127 for c in host):
        return None
    if "@" in host or "\\" in host:
        return None
    if _SERIAL_PORT.match(host):
        return host
    try:
        parts = _split(host)
        parts.port  # noqa: B018 - raises for a port that is no number
    except ValueError:
        return None
    if "://" not in host and parts.netloc.endswith(":"):  # a port left out
        return None
    name = parts.hostname or ""
    return str(_ipv6(name) or name) or None


def printer_address(host: str) -> str | None:
    """An address as a printer has one (host name, IP address, printer URI,
    CUPS queue name or USB serial port), as the backends take it; None for
    anything else."""
    return plain_address(host) if host_name(host) is not None else None


def _ip_pattern(pattern: str) -> bool:
    """An address pattern: an IP address or network as ipaddress reads it
    (192.168.1.5, 192.168.1.0/24, 2001:db8::/32), or digits, dots and *
    only (192.168.1.*, 10.*, *.5). Anything with a letter, a hyphen or
    another sign is a pattern for host names (*.local, printer-?)."""
    try:
        ipaddress.ip_network(pattern, strict=False)
        return True
    except ValueError:
        return bool(re.fullmatch(r"[0-9.*]+", pattern))


_OCTET = re.compile(r"\*|0|[1-9]\d{0,2}")


def pattern_problem(pattern: str) -> bool:
    """Whether an --allow-printer pattern cannot be meant: a network that
    is none ("10.0.0.0/33"), an empty one, or an address pattern that can
    never match an address: a part over 255 or with a leading zero
    ("010"), a * that is not a whole part ("10*", "**"), more than four
    parts, or fewer than four without a * ("1.2.3", "10")."""
    if not pattern:
        return True
    if pattern.startswith("/"):  # serial ports, the only files that are addresses
        return not pattern.startswith(("/dev/tty", "/dev/serial/", "/dev/*"))
    if "/" in pattern or ":" in pattern:
        return not _network_ok(pattern)
    if not re.fullmatch(r"[0-9.*]+", pattern):
        return False  # a pattern for host names
    return _address_pattern_problem(pattern.split("."))


def _address_pattern_problem(parts: list[str]) -> bool:
    if len(parts) > 4 or not all(_OCTET.fullmatch(part) for part in parts):
        return True
    if "*" not in parts and len(parts) != 4:
        return True
    return any(part.isdigit() and int(part) > 255 for part in parts)


def _network_ok(pattern: str) -> bool:
    try:
        ipaddress.ip_network(pattern, strict=False)
    except ValueError:
        return False
    return True


def _ip_matches(address: str, pattern: str) -> bool:
    try:
        ip = ipaddress.ip_address(address)
    except ValueError:
        return False
    if "/" in pattern or ":" in pattern:
        try:
            return ip in ipaddress.ip_network(pattern, strict=False)
        except ValueError:
            return False
    return fnmatch.fnmatchcase(str(ip), pattern.lower())


def _resolved(name: str) -> list[str]:
    """The addresses of a name in the resolver's order (the first is the
    one printed on), each once."""
    try:
        infos = socket.getaddrinfo(name, None, type=socket.SOCK_STREAM)
    except OSError:
        return []
    return list(dict.fromkeys(str(info[4][0]) for info in infos))


def host_allowed(name: str, patterns: tuple[str, ...]) -> str | None:
    """The host to print on if it matches --allow-printer, else None.
    Patterns are compared with the host, never the whole address (a path
    or a user name cannot make "evil/x.printers.lan" pass "*.printers.lan").
    "*" allows everything (no lookup). Name patterns match names. Address
    patterns (192.168.1.0/24, 192.168.1.*) match IP addresses; a name only
    if every address it resolves to matches one of them, and then the
    address checked is returned, to be printed on: a name looked up again
    could point elsewhere by then (DNS rebinding)."""
    if "*" in patterns:
        return name
    if name.startswith("/"):  # a serial port: only by a pattern for its path
        paths = [p for p in patterns if p.startswith("/")]
        return name if any(fnmatch.fnmatchcase(name, p) for p in paths) else None
    is_ip = bool(_ip_matches(name, "*"))
    names = [p for p in patterns if not _ip_pattern(p)]
    if not is_ip and any(fnmatch.fnmatchcase(name, p.lower()) for p in names):
        return name
    return _address_allowed(name, is_ip, [p for p in patterns if _ip_pattern(p)])


def _address_allowed(name: str, is_ip: bool, patterns: list[str]) -> str | None:
    """The address of `name` if every address it has matches a pattern."""
    if not patterns:
        return None
    resolved = [name] if is_ip else _resolved(name)
    if resolved and all(any(_ip_matches(a, p) for p in patterns) for a in resolved):
        return resolved[0]
    return None


def with_address(host: str, address: str) -> str:
    """The printer address with its host replaced by an IP address."""
    scheme = "://" in host
    parts = _split(host)
    # brackets where they are needed: the backends look a plain one up as it is
    bracketed = ":" in address and (scheme or parts.port)
    netloc = "[%s]" % address if bracketed else address
    if parts.port:
        netloc += ":%d" % parts.port
    text = urlunsplit(parts._replace(netloc=netloc))
    return text if scheme else text[2:]


DEFAULT_PORTS = {"ipp": 631, "ipps": 631, "http": 80, "https": 443}


def queue_key(host: str) -> str:
    """The same printer however its address is written: the case of the
    name, a dot at its end, the default port given or not, an IPv6 address
    with brackets or without, an IPv4 address written as one ("::ffff:
    10.0.0.1"), a serial port by its device or udev's name."""
    path = "/dev/" + host if _BARE_PORT.match(host) else host
    if _SERIAL_PORT.match(path):
        return os.path.realpath(path)
    parts = _split(host)
    name = (parts.hostname or "").rstrip(".")
    ip = _ipv6(name)
    name = str((ip.ipv4_mapped or ip) if ip else name)
    port = parts.port or DEFAULT_PORTS.get(parts.scheme.lower()) or ""
    return "%s:%s%s" % (name, port, parts.path)


def _cost(prepared: Prepared) -> int:
    """About the bytes a waiting job holds: the label (images in it) and
    the data rows."""
    label = prepared.label
    size = sum(len(getattr(e, "data", "") or getattr(e, "text", "")) for e in label.elements)
    size += len(label.background_image.data) if label.background_image else 0
    rows = sum(len(k) + len(v) + 100 for row in prepared.rows for k, v in row.items())
    return 2 * size + rows + 4096


def redacted(host: str | None) -> str | None:
    """An address without a user name and password, for answers."""
    if not host or "@" not in host:
        return host
    scheme, sep, rest = host.rpartition("://")
    return scheme + sep + rest.rpartition("@")[2]


class Service:
    def __init__(
        self,
        labels_dir: str | Path,
        allowed_hosts: tuple[str, ...] = (),
        settings: Callable[[], Settings] = Settings.load,
        clock: Callable[[], datetime] = datetime.now,
        monotonic: Callable[[], float] = time.monotonic,
        printers: Mapping[str, NamedPrinter] | None = None,
        discover: bool = False,
        max_labels: int = 10_000,
        allow_pdf_pages: bool = False,
    ):
        self.labels = LabelsDir(labels_dir)
        # fnmatch patterns, spaces around them dropped; () allows any
        self.allowed_hosts = tuple(p.strip() for p in allowed_hosts)
        # printers.toml: only these printers, chosen by name
        self.named = dict(printers) if printers is not None else None
        self.discovery = discover  # search the network (off unless --discover)
        self.max_labels = max_labels  # copies times rows of one job
        # pages (PDFs, images) in label_content: off unless --allow-pdf-pages
        self.allow_pdf_pages = allow_pdf_pages
        self._settings = settings
        self._clock = clock
        self._monotonic = monotonic  # the ages of the printers' answers
        self.jobs = JobQueue(self._failed)
        self._found: dict[str, tuple[float, list[dict[str, str]]]] = {}
        self._found_lock = threading.Lock()
        # a lock per label file while it is used (_label_lock())
        self._label_locks: dict[str, _LabelLock] = {}
        # held while a job is queued, and while a label file is replaced or
        # deleted: a job is never queued for a label going away
        self._submitting = threading.Lock()
        self._searches: dict[str, threading.Lock] = {}
        self._states: dict[str, tuple[float, PrinterInfo | Exception]] = {}
        # the question to a printer running now, by its name (_question())
        self._asking: dict[str, Future[PrinterInfo | Exception]] = {}
        self._renders = threading.BoundedSemaphore(RENDERS)
        self._held = threading.local()  # render slots this thread holds
        self._waiting = 0  # requests waiting for a render slot
        self._waiting_lock = threading.Lock()
        self._data_parses = threading.BoundedSemaphore(DATA_PARSES)  # POST /data
        self._reading: set[str] = set()  # the client addresses reading one now
        self._remove_stale_uploads()

    def _remove_stale_uploads(self) -> None:
        """Uploads a killed server left behind (_upload()): never listed,
        but they would stay for ever."""
        now = time.time()
        with contextlib.suppress(OSError):
            for upload in self.labels.root.glob(".upload-*" + LABEL_SUFFIX):
                with contextlib.suppress(OSError):
                    if now - upload.lstat().st_mtime > STALE_UPLOAD_SECONDS:
                        upload.unlink()
                        log.info("removed %s, left by an upload that did not finish", upload.name)

    def close(self, timeout: float = 30.0) -> None:
        """Cancel the waiting jobs; printing ones stop after their label.
        Questions to printers still running are waited for, within the
        same `timeout`."""
        deadline = time.monotonic() + timeout
        self.jobs.close(timeout)
        with self._found_lock:
            asking = list(self._asking.values())
        for question in asking:
            with contextlib.suppress(TimeoutError):
                question.result(timeout=max(0.0, deadline - time.monotonic()))

    # --- printers -------------------------------------------------------------

    def health(self) -> dict:
        return {"status": "ok", "version": __version__}

    def printers(
        self, discover: bool = True, status: bool = True, caller: Caller = LOCAL
    ) -> list[dict]:
        """The printers of printers.toml (with their state), else the
        printer models with the address set in the app and those found."""
        if self.named is not None:
            return self._named_printers(status, caller)
        chosen = backends()
        settings = self._settings()
        found: dict[str, list[dict[str, str]]] = {}
        if discover and self.discovery:
            with ThreadPoolExecutor(max_workers=len(chosen)) as pool:
                found = dict(
                    zip((b.id for b in chosen), pool.map(self._discover, chosen), strict=True)
                )
        return [self._printer(b, settings, found.get(b.id, [])) for b in chosen]

    def _named_printers(self, status: bool, caller: Caller) -> list[dict]:
        assert self.named is not None
        chosen = [p for p in self.named.values() if caller.may_use(p.name)]
        if not chosen:
            return []
        states: list[dict | None] = [None] * len(chosen)
        if status:
            with ThreadPoolExecutor(max_workers=min(len(chosen), 16)) as pool:
                states = list(pool.map(self._state, chosen))
        return [
            dict(p.to_dict(), model=backend_name(get_backend(p.backend)), status=state)
            for p, state in zip(chosen, states, strict=True)
        ]

    def _probe(self, printer: NamedPrinter, errors: bool = True) -> PrinterInfo | Exception:
        """What the printer answered (or the error), remembered a few
        seconds and asked for once at a time per printer: a list asked for
        often must not keep every printer busy. Kept raw, so each answer is
        in the language of its request. errors False: an error of the last
        seconds is not taken, the printer is asked anew (a job: the printer
        may have been busy with the job before it)."""
        return self._question(printer, errors).result()

    def _question(
        self, printer: NamedPrinter, errors: bool = True
    ) -> Future[PrinterInfo | Exception]:
        """The printer's answer of the last STATUS_SECONDS (an error only
        with `errors`), else the question to it running now, else a new
        one: in a thread of its own, so a caller can stop waiting for it
        (_recent_info())."""
        with self._found_lock:
            cached = self._states.get(printer.name)
            if (
                cached
                and self._monotonic() - cached[0] < STATUS_SECONDS
                and (errors or not isinstance(cached[1], Exception))
            ):
                answered: Future[PrinterInfo | Exception] = Future()
                answered.set_result(cached[1])
                return answered
            running = self._asking.get(printer.name)
            if running is not None:
                return running
            question: Future[PrinterInfo | Exception] = Future()
            self._asking[printer.name] = question
        thread = threading.Thread(
            target=self._ask, args=(printer, question), name="tavletta-probe", daemon=True
        )
        try:
            thread.start()
        except RuntimeError as e:  # no thread to be had (TasksMax, memory): not asked
            with self._found_lock:
                del self._asking[printer.name]
            question.set_result(e)
        return question

    def _ask(self, printer: NamedPrinter, question: Future[PrinterInfo | Exception]) -> None:
        # for bug reports only: the answer shows as a generic printer problem
        outcome: PrinterInfo | Exception = PrinterError("the question ended without an answer")
        try:
            outcome = get_backend(printer.backend).query(printer.host)
        except Exception as e:  # noqa: BLE001 - the backend's errors, like in the window
            _detach(e)
            outcome = e
        finally:  # answered in any case: no one waits for ever, the next one asks anew
            with self._found_lock:
                self._states[printer.name] = (self._monotonic(), outcome)
                del self._asking[printer.name]
            question.set_result(outcome)

    def _named_state(self, printer: NamedPrinter) -> dict:
        """The state of a printer of printers.toml; ApiError if it fails."""
        settings = self._named_settings(printer)
        outcome = self._probe(printer)
        if isinstance(outcome, Exception):
            raise _printer_failed(outcome, settings)
        return self._info(get_backend(printer.backend), printer.host, outcome, settings)

    def _state(self, printer: NamedPrinter) -> dict:
        """A printer's state for the list; a problem is part of the state."""
        try:
            return self._named_state(printer)
        except ApiError as e:
            return {"state": "UNREACHABLE", "error": e.to_dict()}

    def _named_settings(self, printer: NamedPrinter) -> Settings:
        """The app's settings, with this printer's own for its model: under
        the key the model's settings are kept by (Backend.settings_id; the
        die-cut QL keeps them with the QL's)."""
        base = self._settings()
        key = get_backend(printer.backend).settings_id
        return Settings({"units": base.units, "printers": {key: dict(printer.settings)}})

    def _named(self, name: object, caller: Caller) -> NamedPrinter:
        assert self.named is not None
        printer = self.named.get(name) if isinstance(name, str) else None
        # a printer the token may not use is as unknown as one that is not
        # there: the names of the others are none of its business
        if printer is None or not caller.may_use(printer.name):
            raise not_found("printer_not_found", _("Unknown printer: %s") % name)
        return printer

    def _choose(self, name: str | None, caller: Caller, required: bool) -> NamedPrinter | None:
        """The printer a request names, else the default one, else the only one."""
        assert self.named is not None
        if name is not None:
            return self._named(name, caller)
        chosen = _default_printer([p for p in self.named.values() if caller.may_use(p.name)])
        if chosen is not None:
            return chosen
        if required:
            raise bad_request(_("Choose a printer by its name"), "no_printer")
        return None

    def _printer(self, backend: Backend, settings: Settings, found: list[dict]) -> dict:
        caps = backend.capabilities
        kind = "tape" if caps.continuous else ("pages" if caps.pages else "labels")
        return {
            "id": backend.id,
            "name": backend_name(backend),
            "kind": kind,
            "dpi": api_dpi(caps.dpi),
            "color_model": caps.color_model,
            "tape_widths_mm": list(caps.tape_widths_mm),
            "label_sizes_mm": [[s.width_mm, s.height_mm] for s in caps.label_sizes],
            "configured_host": redacted(settings.printer(backend).host),
            "found": found,
        }

    def _discover(self, backend: Backend) -> list[dict[str, str]]:
        """The printers found, remembered for a while; one search at a time
        per model, the others wait for its result."""
        with self._found_lock:
            searching = self._searches.setdefault(backend.id, threading.Lock())
        with searching:
            with self._found_lock:
                cached = self._found.get(backend.id)
            if cached and time.monotonic() - cached[0] < DISCOVERY_SECONDS:
                return cached[1]
            return self._search(backend)

    def _search(self, backend: Backend) -> list[dict[str, str]]:
        try:
            found = [
                {"name": p.name, "host": redacted(p.host) or "", "address": p.address}
                for p in backend.discover()
            ]
        except Exception:  # noqa: BLE001 - a broken plugin must not break the list
            found = []
        with self._found_lock:
            self._found[backend.id] = (time.monotonic(), found)
        return found

    def _backend(self, backend_id: object) -> Backend:
        if not isinstance(backend_id, str):
            raise invalid_field("printer")
        try:
            return get_backend(backend_id)
        except KeyError:
            raise not_found(
                "printer_not_found", _("Unknown printer model: %s") % backend_id
            ) from None

    def status(self, printer: object, host: object = None, caller: Caller = LOCAL) -> dict:
        """The state of a printer: by name with printers.toml, else a
        printer model and an address."""
        if host is not None and not isinstance(host, str):
            raise invalid_field("host")
        if self.named is not None:
            if host is not None:
                raise _host_given()
            named = self._named(printer, caller)
            return dict(self._named_state(named), name=named.name)
        if host is not None and not caller.may("print"):
            # a preview token must not make the server contact any address
            raise ApiError(403, "forbidden", _("This access token may not do this"))
        backend = self._backend(printer)
        settings = self._settings()
        return self._query(backend, self._host(host or settings.printer(backend).host), settings)

    def _query(self, backend: Backend, host: str, settings: Settings) -> dict:
        try:
            info = backend.query(host)
        except Exception as e:  # noqa: BLE001 - the backend's errors, like in the window
            raise _printer_failed(e, settings) from None
        return self._info(backend, host, info, settings)

    def _info(self, backend: Backend, host: str, info: PrinterInfo, settings: Settings) -> dict:
        unit = unit_for(settings.units)
        cassette = info.cassette
        chosen = settings.printer(backend).backend_settings()  # its jobs' settings
        return {
            "printer": backend.id,
            "host": host,
            "model": info.model or backend.display_name(info),
            "state": info.state,
            "error": (
                {"code": info.error, "message": code_text(info.error, unit)}
                if info.error
                else None
            ),
            "dpi": api_dpi(backend.capabilities.dpi),
            "firmware": info.firmware or None,
            "modes": [m.id for m in backend.modes(info)],
            "media": {
                "tape_mm": info.tape_mm,
                "remaining_mm": info.remaining_mm,
                "total_mm": info.total_mm,
                "pitch_mm": info.pitch_mm,
                "label_mm": list(info.label_mm) if info.label_mm else None,
                # settings on the printer, not the loaded labels (ZPL, cab)
                "width_mm": info.width_mm,
                "print_method": info.print_method or None,
                # what this server's jobs do: the printer's settings
                # (printers.toml, else the app's) may set it for each job
                "job_print_method": backend.job_print_method(chosen, info) or None,
                "media_type": info.media_type or None,  # how the printer finds the labels
                "job_media_type": backend.job_media_type(chosen, info) or None,
                "cassette": (
                    {
                        "lot": cassette.lot,
                        "serial": cassette.serial,
                        "made": cassette.made.isoformat() if cassette.made else None,
                        "printable_mm": cassette.printable_mm,
                    }
                    if cassette
                    else None
                ),
            },
        }

    def _host(self, host: str | None) -> str:
        if not host:
            raise bad_request(_("No printer address: give it as host"), "no_host")
        name = host_name(host)
        if name is None:
            raise invalid_field("host")
        host = plain_address(host)
        if not self.allowed_hosts:
            return host
        checked = host_allowed(name, self.allowed_hosts)
        if checked is None:
            raise ApiError(
                403, "host_not_allowed", _("This printer address is not allowed: %s") % host
            )
        return host if checked == name else with_address(host, checked)

    def _print_host(self, request: PrintRequest, prepared: Prepared) -> str:
        """The address asked for, the one set in the app, or the only
        printer found."""
        if prepared.named is not None:
            if request.host is not None:
                raise _host_given()
            return prepared.named.host
        host = request.host or prepared.printer.host
        if not host and self.discovery:
            found = self._discover(prepared.backend)
            host = found[0]["host"] if len(found) == 1 else None
        return self._host(host)

    # --- labels ---------------------------------------------------------------

    def list_labels(self) -> list[dict]:
        result = []
        for path in self.labels.labels():
            with contextlib.suppress(OSError):
                result.append(self._label_file(path))
        return result

    def _label_file(self, path: Path) -> dict:
        info = path.stat()
        return {
            "name": self.labels.name_of(path),
            "bytes": info.st_size,
            "modified": datetime.fromtimestamp(info.st_mtime, UTC).isoformat(timespec="seconds"),
        }

    def save_label(
        self, name: object, content: bytes, replace_it: bool = False, caller: Caller = LOCAL
    ) -> tuple[dict, bool]:
        """Put an uploaded label file into the folder (admin only): checked
        as the app opens a file (storage.load_label() of the very bytes, in a
        hidden file beside it), held to the limits of a label sent with a
        request, then moved into place in one step. An existing file only
        with `replace_it`. Returns the file as GET /labels lists it and
        whether it is new."""
        _require(caller, "admin")
        path = self.labels.new_label(name)
        shown = self.labels.name_of(path)
        if not replace_it and os.path.lexists(path):
            raise _label_exists(shown)
        with self._upload(content) as upload:
            self._check_upload(upload, shown)
            with self._label_free(path, shown):
                created = _place(upload, path, shown, replace_it)
        log.info("label %s %s by %s", shown, "added" if created else "replaced", caller.name)
        return self._label_file(path), created

    @contextlib.contextmanager
    def _upload(self, content: bytes) -> Iterator[Path]:
        """The uploaded bytes in a hidden file of the folder (never listed,
        never a name a request can give), removed afterwards if still there."""
        name = ".upload-%s%s" % (secrets.token_hex(8), LABEL_SUFFIX)
        upload = self.labels.root / name
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
        try:
            fd = os.open(upload, flags, 0o644)
            with open(fd, "wb") as file:
                file.write(content)
                file.flush()
                os.fsync(file.fileno())
        except OSError as e:
            with contextlib.suppress(OSError):
                upload.unlink()
            raise _not_saved(e) from None
        try:
            yield upload
        finally:
            with contextlib.suppress(FileNotFoundError):
                upload.unlink()

    def _check_pages(self, label: Label) -> None:
        if not self.allow_pdf_pages and any(isinstance(e, PageElement) for e in label.elements):
            raise ApiError(
                422,
                "pages_not_allowed",
                _("Document pages in label_content are not allowed (--allow-pdf-pages)"),
            )

    def _check_upload(self, upload: Path, shown: str) -> None:
        label = self._load(upload, shown)
        self._check_pages(label)
        _check_limits(label, [])

    @contextlib.contextmanager
    def _label_lock(self, path: Path) -> Iterator[threading.Lock]:
        """The lock of a label file of this server: one for each file while
        someone uses it, gone once nobody does."""
        key = os.path.realpath(path)
        with self._found_lock:
            entry = self._label_locks.setdefault(key, _LabelLock())
            entry.users += 1
        try:
            yield entry.lock
        finally:
            with self._found_lock:
                entry.users -= 1
                if not entry.users:
                    del self._label_locks[key]

    @contextlib.contextmanager
    def _label_free(
        self, path: Path, shown: str, problem: Callable[[OSError], ApiError] | None = None
    ) -> Iterator[None]:
        """The label file while no job of this server prints it or waits to
        print it (409 label_in_use: it would print a label deleted, or the
        layout replaced and then save its counter into the new file) and no
        other program prints it (409 label_locked after a few seconds). No
        job of it is queued meanwhile. An OSError becomes `problem`'s
        answer (not saved, else)."""
        busy = ApiError(
            409, "label_locked", _("%s is still locked by another print – try again later") % shown
        )
        in_use = ApiError(
            409,
            "label_in_use",
            _("%s has print jobs waiting or printing – try again when they are done") % shown,
        )
        if self.jobs.uses_label(shown):  # at once, not after waiting for a print's lock
            raise in_use
        with self._label_lock(path) as lock:
            if not lock.acquire(timeout=LABEL_FREE_SECONDS):
                raise busy
            try:
                # and the file lock: a print of the window or the command line
                with locked(path, timeout=LABEL_FREE_SECONDS), self._submitting:
                    if self.jobs.uses_label(shown):
                        raise in_use
                    yield
            except LockTimeout:
                raise busy from None
            except OSError as e:
                raise (problem or _not_saved)(e) from None
            finally:
                lock.release()

    def delete_label(self, name: object, caller: Caller = LOCAL) -> None:
        """Remove a label file of the folder (admin only); its data file stays."""
        _require(caller, "admin")
        path = self.labels.label(name)
        shown = self.labels.name_of(path)
        with self._label_free(path, shown, _not_deleted):
            try:
                path.unlink()
            except FileNotFoundError:
                raise not_found("label_not_found", _("No such label: %s") % shown) from None
        log.info("label %s deleted by %s", shown, caller.name)

    def read_data(self, request: DataRequest, client: str = "") -> dict:
        """The rows of a data file sent with the request (POST /data), as
        the app reads one: every cell as the text it shows (leading zeros
        and number formats kept). Read in a slot of its own (DATA_PARSES,
        one for each client address at a time; 503 busy), not a render
        slot: previews and prints do not wait for a large spreadsheet.
        Within DATA_SECONDS, else 413."""
        name = request.name or "data"
        try:
            with self._data_slot(client):
                book = _read_within(request.content, request.sheet, DATA_SECONDS)
                table = book.table if request.header else without_header(book.table)
        except MergeError as e:
            if e.code == "cancelled":
                raise ApiError(
                    413, "too_large", _("Reading the file takes too long – send a smaller one")
                ) from None
            raise ApiError(422, "data_problem", data_error_text(e, name)) from None
        # the rows go back as JSON: no more than a print request could send,
        # counted in cells and in characters (a long cell or column name in
        # every row: a small file, a huge answer)
        if len(table.rows) * max(1, len(table.columns)) > MAX_DATA_CELLS:
            raise ApiError(413, "too_large", _("Too many cells: at most %d") % MAX_DATA_CELLS)
        if _answer_chars(table.rows) > MAX_DATA_CHARS:
            raise ApiError(413, "too_large", _("The request is too large"))
        return {
            "kind": book.kind,
            "delimiter": table.delimiter or None,
            "sheets": book.sheets,
            "sheet": book.sheet or None,
            "columns": table.columns,
            "rows": table.rows,
        }

    @contextlib.contextmanager
    def _data_slot(self, client: str) -> Iterator[None]:
        with self._waiting_lock:
            if client in self._reading:
                raise _busy()
            self._reading.add(client)
        try:
            if not self._data_parses.acquire(timeout=RENDER_WAIT):
                raise _busy()
            try:
                yield
            finally:
                self._data_parses.release()
        finally:
            with self._waiting_lock:
                self._reading.discard(client)

    def limits(self) -> dict:
        """What a request may ask for at most, for the web page to tell
        before it is refused."""
        return {
            "max_labels": self.max_labels,
            "max_sheet_labels": min(self.max_labels, MAX_LABELS),
            "max_copies": MAX_COPIES,
            "max_rows": limits.MAX_ROWS,
            "max_columns": limits.MAX_COLUMNS,
            "max_cells": limits.MAX_CELLS,
        }

    def describe(self, name: object) -> dict:
        path = self.labels.label(name)
        label = self._load(path)
        names = label_names(label)
        backend = self._backend(label.printer)
        width, height = label.media_size()
        data_file = label.data_file
        own_data = (
            bool(data_file) and self.labels.contains(data_file) and data_inside(data_file, path)
        )
        return {
            "name": self.labels.name_of(path),
            "printer": {"id": label.printer, "name": backend_name(backend)},
            "size": {
                "tape_mm": label.tape_mm,
                "length_mm": None if label.auto_length else label.length_mm,
                "auto_length": label.auto_length,
                "orientation": label.orientation,
                "width_mm": width,
                "height_mm": height,
                "gap_mm": label.gap_mm,
            },
            "elements": [_element(n, e) for n, e in enumerate(label.elements, 1)],
            "variables": sorted(names - BUILTIN),
            "builtin_variables": sorted(names & BUILTIN),
            "columns": used_columns(label),
            "data_file": self.labels.name_of(data_file) if own_data else None,
            "data_file_unusable": bool(data_file) and not own_data,
            "data_file_missing": own_data and not Path(data_file).is_file(),
            "data_sheet": label.data_sheet or None,
            "counter": {
                "used": uses_counter(label),
                "next": label.counter_next,
                "step": label.counter_step,
            },
            "features": label.features(),
            "on_sheet": _sheet_job(label, backend, self._settings().printer(backend), 1)
            is not None,
        }

    def _load(self, path: Path, name: str | None = None) -> Label:
        name = name or self.labels.name_of(path)
        try:
            return load_label(path)
        except OSError:
            raise ApiError(422, "file_problem", _("Cannot open %s") % name) from None
        except LabelError as e:
            raise ApiError(422, "label_" + e.code, label_error_text(e, name)) from None

    def _content(self, content: dict) -> Label:
        try:
            label = Label.from_dict(content)
        except LabelError as e:
            raise ApiError(422, "label_" + e.code, label_error_text(e, "label_content")) from None
        except (TypeError, ValueError, RecursionError):  # e.g. a field of the wrong kind
            raise ApiError(
                422, "label_damaged", _("The file is damaged: %s") % "label_content"
            ) from None
        # a label sent along may name any file: its data come with the request
        label.data_file, label.data_sheet = "", ""
        self._check_pages(label)
        return label

    # --- filling in -----------------------------------------------------------

    def prepare(
        self,
        request: LabelRequest,
        copies: int = 1,
        rows=None,
        caller: Caller = LOCAL,
        printing: bool = False,
    ) -> Prepared:
        """The label of a request with its values and data rows, checked
        as the command line checks before printing. With printers.toml
        `printer` names one of its printers (printing needs one)."""
        named = None
        if self.named is not None:
            named = self._choose(request.printer, caller, printing)
        path = self.labels.label(request.label) if request.label is not None else None
        # before it is read: a file replaced in between is found changed
        file_id = _file_id(path) if path and printing else None
        model = named.backend if named else request.printer
        label, layout = self._label(request, path, model, file_id is not None)
        source = _FileState(file_id, layout) if file_id and layout else None
        backend = self._backend(label.printer)
        settings = self._named_settings(named) if named else self._settings()
        printer = settings.printer(backend)
        if request.counter_start is not None:
            label.counter_next = request.counter_start
        table, indexes = self._rows(request, label, path, rows)
        try:
            overrides = apply_assignments(label, request.assignments, bool(table))
        except DataColumnSet as e:
            if e.given:  # with data_rows or data_file: their rows fill it
                raise bad_request(str(e), "data_column") from None
            text = _("%(name)s is a data column ({%(name)s}) – send it in data_rows")
            raise bad_request(text % {"name": e.name}, "data_column") from None
        except CliError as e:
            raise _cli_error(e) from None
        _check_limits(label, table)
        options = _options(backend, printer, copies, label.gap_mm)
        if named:  # its check renders for what is known of this printer
            options = replace(options, host=named.host)
        values = Values.for_label(
            label, overrides.now or self._clock(), copies, custom=overrides.custom
        )
        sheet = _sheet_job(label, backend, printer, copies * max(1, len(indexes)))
        return Prepared(
            label,
            path,
            backend,
            settings,
            printer,
            options,
            values,
            table,
            indexes,
            overrides.now is not None,
            request.counter_start is not None,
            named,
            sheet,
            source,
        )

    def _label(
        self, request: LabelRequest, path: Path | None, model: str | None, layout: bool = False
    ) -> tuple[Label, bytes | None]:
        """The label of the request, moved to the printer model asked for;
        with `layout`, its layout as read (_layout())."""
        label = self._load(path) if path else self._content(request.content or {})
        read = _layout(label) if layout else None
        if model and model != label.printer:
            self._backend(model)
            label.switch_printer(model)
        return label, read

    def _rows(self, request: LabelRequest, label: Label, path: Path | None, span):
        """The data rows: given inline, a data file of the labels folder,
        or the label's own data file if it lies beside it in the folder."""
        if request.data_rows is not None:
            table = request.data_rows
        else:
            data = self._data_path(request, label, path)
            if data is None:
                return [], []
            try:
                table = read_rows(label, data, request.sheet)
            except (OSError, MergeError) as e:
                raise ApiError(422, "data_problem", data_error_text(e, data.name)) from None
        first, last = span or (1, len(table))
        indexes = list(row_span(first, last, len(table)))
        if not indexes:
            raise bad_request(_("No rows to print"), "no_rows")
        return table, indexes

    def _data_path(self, request: LabelRequest, label: Label, path: Path | None) -> Path | None:
        if request.data_file is not None:
            return self.labels.data(request.data_file)
        if not label.data_file or path is None:
            if request.sheet:
                raise bad_request(_("A sheet needs a data file"), "no_data")
            return None
        if not (self.labels.contains(label.data_file) and data_inside(label.data_file, path)):
            raise ApiError(
                422,
                "data_outside",
                _("The label uses a data file outside the labels folder: send its rows along"),
            )
        return Path(label.data_file)

    # --- preview --------------------------------------------------------------

    def preview(self, request: PreviewRequest, caller: Caller = LOCAL) -> Preview:
        prepared = self.prepare(request, caller=caller)
        index = request.row - 1
        if index >= max(1, len(prepared.rows)):  # without data the label itself is row 1
            raise invalid_field("row")
        job = prepared.job(index=index if prepared.rows else None)
        geometry = None
        with self._rendering(prepared):
            label, warnings = job.expanded(1)
            if request.view == "printer":
                # the print's own render tells what would print wrongly
                warnings = warnings + self._print_warnings(job, label)
                image = self._printer_image(job, label)
            else:
                # as the window's preview: the one render path (mono inks,
                # the printer's raster and reduction, the label sheet)
                rendered, image, dpi = self._preview_image(prepared, job, label)
                warnings = warnings + rendered.warnings
                geometry = _geometry(label, rendered, dpi, prepared.sheet)
            buffer = io.BytesIO()
            image.save(buffer, format="PNG")
        warnings += font_warnings(prepared.label)
        # after the render: an answer changes what the backend renders for
        # this printer (a raw printer's resolution)
        warnings += self._printer_warnings(prepared)
        texts = [_warning(w.key, warning_text(w)) for w in warnings]
        if prepared.rows and (unknown := unknown_columns(prepared.label, list(prepared.rows[0]))):
            texts.append(_warning("unknown_column", unknown_columns_text(unknown)))
        return Preview(buffer.getvalue(), image.width, image.height, texts, geometry)

    @contextlib.contextmanager
    def _rendering(self, prepared: Prepared) -> Iterator[None]:
        """Render for a request: in a render slot, within the limits."""
        caps = prepared.backend.capabilities
        with self.render_slot(RENDER_WAIT):
            try:
                with limited(MAX_PIXELS, caps.max_length_mm):
                    yield
            except RenderTooLarge:
                raise _too_large() from None

    @contextlib.contextmanager
    def render_slot(self, timeout: float | None | EllipsisType = ...) -> Iterator[None]:
        """One of the RENDERS slots every render takes: previews, checks and
        print jobs alike. Held by this thread already: nothing more to take
        (the HTTP server takes it before it parses a request). With
        MAX_WAITERS requests waiting already, the next one gets 503 at once,
        as one that waits `timeout` seconds (by default RENDER_WAIT, as it
        is when asked); print jobs (timeout None) wait their turn."""
        if getattr(self._held, "count", 0):
            self._held.count += 1
            try:
                yield
            finally:
                if self._held.count:  # 0: given back meanwhile (slot_released)
                    self._held.count -= 1
            return
        self._take(RENDER_WAIT if timeout is ... else timeout)
        self._held.count = 1
        try:
            yield
        finally:
            if self._held.count:  # not given back meanwhile
                self._held.count = 0
                self._renders.release()

    @contextlib.contextmanager
    def slot_released(self) -> Iterator[None]:
        """Give back the render slot this thread holds, for good: what
        follows needs none (it waits for a job or asks a printer). A render
        afterwards takes a slot anew, with the same timeout and waiting
        limit as any; the render_slot() that took this one does not give it
        back a second time."""
        if getattr(self._held, "count", 0):
            self._held.count = 0
            self._renders.release()
        yield

    def _take(self, timeout: float | None) -> None:
        if timeout is None:
            self._renders.acquire()
            return
        with self._waiting_lock:
            if self._waiting >= MAX_WAITERS:
                raise _busy()
            self._waiting += 1
        try:
            if not self._renders.acquire(timeout=timeout):
                raise _busy()
        finally:
            with self._waiting_lock:
                self._waiting -= 1

    @staticmethod
    def _preview_image(prepared: Prepared, job: Job, label: Label):
        """The label as the window's preview shows it (job.preview_image())."""
        sheet = prepared.sheet
        try:
            rendered, image, dpi = preview_image(
                prepared.backend,
                label,
                job.options,
                job.safe_mm,
                sheet.sheet if sheet else None,
                sheet.rotated if sheet else False,
            )
        except RenderTooLarge:
            raise
        except Exception:  # noqa: BLE001 - whatever went wrong while drawing
            raise ApiError(
                422, "prepare_failed", _("The label cannot be prepared for printing.")
            ) from None
        return rendered, image, dpi

    @staticmethod
    def _print_warnings(job: Job, label: Label) -> list[RenderWarning]:
        """What the print's render of this label points out (Job.check())."""
        try:
            rendered = job.backend.render_label(label, job.options, job.safe_mm)
        except RenderTooLarge:
            raise
        except Exception:  # noqa: BLE001 - told by the printer image that follows
            return []
        return rendered.warnings

    @staticmethod
    def _printer_image(job: Job, label: Label):
        try:
            return PreparedLabel.of(job.image(label)).image
        except PrepareFailed as e:
            if isinstance(e.__cause__, RenderTooLarge):
                raise _too_large() from None
            raise ApiError(
                422, "prepare_failed", _("The label cannot be prepared for printing.")
            ) from None

    # --- printing -------------------------------------------------------------

    def submit(self, request: PrintRequest, caller: Caller = LOCAL) -> PrintJob:
        """Check the request and queue the job; ApiError if it cannot print."""
        return self.queue_print(self.check_print(request, caller), caller)

    def check_print(self, request: PrintRequest, caller: Caller = LOCAL) -> Checked:
        """Fill in the label and check it (the part that renders: in a
        render slot); queue_print() then finds the printer and queues it,
        outside the slot (a name lookup or a search can take seconds)."""
        _require(caller, "print")
        prepared = self.prepare(request, request.copies, request.rows, caller, printing=True)
        _check_copies(prepared, request.copies)
        total = request.copies * (len(prepared.indexes) if prepared.rows else 1)
        # a job of label sheets takes no more than MAX_LABELS (TooManyLabels)
        limit = min(self.max_labels, MAX_LABELS) if prepared.sheet else self.max_labels
        if total > limit:
            raise ApiError(413, "too_many_labels", too_many_labels_text(limit))
        with self._rendering(prepared):
            warnings = self._check(prepared) + font_warnings(prepared.label)
        save = self._saves(prepared, request.no_save_counter)
        return Checked(request, prepared, warnings, save, total)

    def queue_print(self, checked: Checked, caller: Caller = LOCAL) -> PrintJob:
        prepared, save = checked.prepared, checked.save
        host = self._print_host(checked.request, prepared)
        name = self.labels.name_of(prepared.path) if prepared.path else ""

        def run(job: PrintJob):
            return self._print(job, prepared, save)

        warnings = checked.warnings + self._printer_warnings(prepared)
        job = PrintJob(prepared.backend.id, host, name, checked.total, run, warnings=warnings)
        job.owner = caller.name
        job.limited = caller.named
        job.printer_name = prepared.named.name if prepared.named else ""
        job.key = queue_key(host)
        job.cost = _cost(prepared)
        try:
            # not for a label deleted or replaced since it was checked
            # (_label_free()): it would print the layout before and save its
            # counter into the new file
            source = prepared.source
            now = source.now(prepared.path) if source and prepared.path else None
            with self._submitting:
                if prepared.path is not None:
                    if not os.path.lexists(prepared.path):
                        raise not_found("label_not_found", _("No such label: %s") % name)
                    if source and prepared.path and not source.same(now, prepared.path):
                        raise ApiError(
                            409,
                            "label_changed",
                            _("%s was changed while the request was checked – send it again")
                            % name,
                        )
                self.jobs.submit(job)
        except QueueFull:
            raise ApiError(
                429, "queue_full", _("Too many print jobs are waiting – try again later")
            ) from None
        log.info(
            "job %s by %s: %s on %s (%s), %d labels",
            job.id,
            caller.name,
            name or "label_content",
            job.printer_name or job.printer,
            host,
            checked.total,
        )
        return job

    def _printer_warnings(self, prepared: Prepared) -> list[RenderWarning]:
        """other_labels_loaded and other_resolution, if the printer of
        printers.toml a request is for has other labels loaded than the
        label's, or another resolution than the one set (_recent_info());
        nothing without one, for printers that do not report the labels
        (Backend.reports_labels), and while nothing is known of them.
        Printed anyway, as from the command line."""
        named = prepared.named
        if named is None or not prepared.backend.reports_labels:
            return []
        info = self._recent_info(named)
        return _reported_warnings(prepared, prepared.options.settings, info) if info else []

    def _recent_info(self, printer: NamedPrinter) -> PrinterInfo | None:
        """What the printer reported lately, for a request's warning: its
        latest outcome, asked anew in the background once it is older than
        STATUS_SECONDS. An answer of KNOWN_SECONDS counts; an error (of any
        age) is nothing known, the roll may have changed meanwhile. With
        nothing known (or an answer older than that), its answer within
        STATE_WAIT seconds (waited for without a render slot); a printer
        whose latest outcome is an error is not waited for again. Not asked
        while a job of this server prints on it: the job asks it itself, and
        a USB printer would keep the question waiting for it."""
        now = self._monotonic()
        printing = self.jobs.printing(queue_key(printer.host))
        with self._found_lock:
            state = self._states.get(printer.name)
        question = None
        if not printing and (state is None or now - state[0] >= STATUS_SECONDS):
            question = self._question(printer)  # a refresh, or the first question
        if state is not None:
            outcome = state[1]
            if isinstance(outcome, Exception):
                return None
            if now - state[0] <= KNOWN_SECONDS:
                return outcome
        if question is None:
            return None
        if not question.done():
            with self.slot_released(), contextlib.suppress(TimeoutError):
                question.result(timeout=STATE_WAIT)
        if not question.done():
            return None
        outcome = question.result()
        return None if isinstance(outcome, Exception) else outcome

    def _saves(self, prepared: Prepared, no_save: bool) -> bool:
        """Whether the job saves the next counter value into the label
        file; refused if it would have to and cannot."""
        save = prepared.path is not None and not no_save
        if save and prepared.path and prepared.job().next_counter() is not None:
            self._check_writable(prepared.path)
        return save

    def _check(self, prepared: Prepared) -> list[RenderWarning]:
        label = prepared.label
        if not label.elements and not label.background_image:
            raise ApiError(422, "label_unprintable", _("The label is empty"))
        warnings = prepared.job().check()
        for warning in warnings:
            if warning.key in REFUSED:
                raise ApiError(422, "label_unprintable", warning_text(warning))
        if prepared.rows:
            series = Series(
                label,
                prepared.rows,
                prepared.indexes,
                prepared.options,
                values=prepared.values,
                sheet=prepared.sheet,
            )
            try:
                _check_rows(series)
            except CliError as e:
                raise _cli_error(e) from None
        return warnings

    @staticmethod
    def _check_writable(path: Path) -> None:
        if not writable(path):
            error = PermissionError(errno.EACCES, os.strerror(errno.EACCES), str(path))
            raise ApiError(
                409,
                "counter_not_saved",
                save_error_text(error, path.name)
                + " – "
                + _("nothing was printed: the next counter value could not be saved"),
            )

    @contextlib.contextmanager
    def _exclusive(self, path: Path | None, stop: threading.Event) -> Iterator[None]:
        """The label file for one job at a time, from reading its counter
        until the next one is saved: other jobs of this server wait here,
        other programs (the command line) through the file lock. LockStopped
        if the job is canceled while it waits. For a job of this server it
        waits without a limit, as in the queue of a printer: that job ends,
        however long its series is, and can be canceled too."""
        if path is None:
            yield
            return
        with self._label_lock(path) as lock:
            while not lock.acquire(timeout=STOP_SECONDS):
                if stop.is_set():
                    raise LockStopped
            try:
                with locked(path, stopped=stop.is_set):
                    yield
            finally:
                lock.release()

    def _print(self, job: PrintJob, prepared: Prepared, save: bool):
        caps = prepared.backend.capabilities
        prepared = self._for_the_printer(job, prepared)
        if save:
            job.state = WAITING  # until the label file is free
        # every render of the job takes a render slot (waits for it): print
        # jobs share the two with previews, the memory stays bounded
        slot = functools.partial(self.render_slot, None)
        try:
            with (
                limited(MAX_PIXELS, caps.max_length_mm, slot),
                self._exclusive(prepared.path if save else None, job.stop),
            ):
                job.state = PRINTING
                if job.stop.is_set():  # canceled just as the file was free
                    return None
                values = self._fresh_values(prepared, save)
                if prepared.rows:
                    return self._print_series(job, prepared, values, save)
                return self._print_one(job, prepared, values, save)
        except LockStopped:  # canceled while it waited for the file
            return None

    def _for_the_printer(self, job: PrintJob, prepared: Prepared) -> Prepared:
        """The job's options for this printer and what it reports, as the
        command line asks before printing (cli._for_the_printer): rendered
        for its model, tape and resolution, with the extras it has. A
        printer of printers.toml is asked through _probe() (an answer of
        the last seconds counts); one that does not answer prints with
        what is known of it."""
        info = None
        backend = prepared.backend
        if backend.query_before_render or backend.reports_labels:
            if prepared.named is not None:
                # an error of the last seconds may be of the job before (busy)
                outcome = self._probe(prepared.named, errors=False)
                info = None if isinstance(outcome, Exception) else outcome
            else:
                # waits as the command line does, all of it at once: a
                # question left behind asks a copy of the backend
                info = ask_printer(backend, job.host, QUERY_WAIT + QUERY_FINISH, 0.0)
        options = prepared.options
        options = prepared.printer.options(info, options.copies, options.gap_mm, host=job.host)
        if info is not None:
            # the labels loaded and the resolution now: what the job prints
            # with (a printer that tells nothing of one now, busy or not
            # synchronised, leaves the warning of the request as it is)
            told = set()
            if labels_reported(backend, info, options.settings):
                told.add(OTHER_LABELS)
            if info.dpi:
                told.add(OTHER_RESOLUTION)
            now = _reported_warnings(prepared, options.settings, info)
            job.warnings = [w for w in job.warnings if w.key not in told] + [
                w for w in now if w.key in told
            ]
        return replace(prepared, options=options)

    def _fresh_values(self, prepared: Prepared, save: bool) -> Values:
        """The values when the job prints: the time of printing (unless
        set) and the counter as saved now, after the jobs before it."""
        values = prepared.values
        if not prepared.fixed_time:
            values = replace(values, now=self._clock())
        if save and prepared.path and not prepared.fixed_counter:
            saved = saved_counter(prepared.path)
            if saved is not None:
                values = replace(values, counter=saved)
        return values

    def _print_one(self, job: PrintJob, prepared: Prepared, values: Values, save: bool):
        print_job = prepared.job(values)

        def progress(event) -> None:
            # the copy printing: those before it are out (on sheets it
            # counts sheets, printed counts once a sheet is done)
            done = event.copy - 1 if print_job.sheet is None else 0
            job.printed = max(job.printed, print_job.printed, done)

        printed = False
        try:
            result = print_job.run(job.host, progress, job.stop)
            printed = True
        finally:
            job.printed = print_job.printed
            job.unsure = print_job.unsure
            if save:
                counter = print_job.next_counter()
                labels = print_job.printed + print_job.unsure
                self._save_counter(prepared, counter, labels, printed)
        options = prepared.options  # not `prepared`: the finished job keeps this
        return lambda: printed_remark(options, result)

    def _print_series(self, job: PrintJob, prepared: Prepared, values: Values, save: bool):
        outcome = SeriesResult()
        series = Series(
            prepared.label,
            prepared.rows,
            prepared.indexes,
            prepared.options,
            prepared.printer.safe_mm,
            values,
            prepared.sheet,
        )

        def progress(event: SeriesProgress) -> None:
            # label by label, also within a row's copies and a job of
            # several labels (a cab printer's job of up to labels_per_job)
            job.printed = max(job.printed, outcome.labels, event.printed)
            job.rows_printed = len(outcome.printed)

        printed = False
        try:
            print_series(
                prepared.backend, job.host, series, progress, job.stop, outcome, check=False
            )
            printed = True
        finally:
            job.printed = outcome.labels
            job.unsure = outcome.unsure
            job.rows_printed = len(outcome.printed)
            if save:
                labels = outcome.labels + outcome.unsure
                self._save_counter(prepared, outcome.counter, labels, printed)
        options, result = prepared.options, outcome.result
        return lambda: printed_remark(options, result)

    @staticmethod
    def _save_counter(prepared: Prepared, counter: int | None, labels: int, fail: bool) -> None:
        """Save the next counter value, also after a printer problem: the
        labels printed used their numbers. A problem saving it fails the
        job, unless the job failed already (that problem is told then)."""
        if counter is None or not labels or prepared.path is None:
            return
        try:
            store_counter(prepared.path, counter)
        except (OSError, ValueError) as e:
            log.warning("cannot save the counter of %s: %s", prepared.path.name, e)
            if fail:
                raise CounterNotSaved(prepared.path.name, e) from e

    def _failed(self, job: PrintJob, error: Exception) -> None:
        """What a failed job tells: kept as a function, translated when the
        job is asked for."""
        units = self._settings().units
        _detach(error)
        if isinstance(error, CounterNotSaved):
            job.failure = Failure("counter_not_saved", error.text)
        elif isinstance(error, LockTimeout):
            job.failure = Failure(
                "label_locked",
                lambda: _("%s is still locked by another print – try again later") % job.label,
            )
        elif isinstance(error, SeriesError):
            job.failure = Failure(*_series_failure(error, units))
        elif isinstance(error, PrepareFailed):
            job.failure = Failure(
                "prepare_failed", lambda: _("The label cannot be prepared for printing.")
            )
        else:
            code = error.code if isinstance(error, PrinterError) else "generic"
            job.failure = Failure(
                "printer_" + code, lambda: printer_error_text(error, unit_for(units))
            )

    def job(self, job_id: object, caller: Caller = LOCAL) -> PrintJob:
        """A job; others' jobs only for admin tokens (for the rest they are
        not there)."""
        _require(caller, "print")
        job = self.jobs.get(job_id) if isinstance(job_id, str) else None
        if job is not None and not caller.may("admin") and job.owner != caller.name:
            job = None
        if job is None:
            raise not_found("job_not_found", _("No such print job: %s") % job_id)
        return job

    @staticmethod
    def job_dict(job: PrintJob) -> dict:
        data = job.to_dict()
        data["warnings"] = [_warning(w.key, warning_text(w)) for w in job.warnings]
        return data

    def cancel(self, job_id: object, caller: Caller = LOCAL) -> PrintJob:
        job = self.job(job_id, caller)
        if job.done.is_set():
            raise ApiError(409, "job_finished", _("The print job has already finished"))
        self.jobs.cancel(job)
        return job


def _geometry(label: Label, rendered, dpi: float, sheet: SheetJob | None) -> dict | None:
    """Where the elements are in the preview image (editing.Geometry, mm)
    and its resolution (dots per inch: mm * dpi / 25.4 are its pixels).
    None for a label turned onto its sheet: the image is turned then, the
    boxes are not."""
    if sheet is not None and sheet.rotated:
        return None
    try:
        geometry = Geometry.of(label, rendered)
    except ValueError:  # a backend whose render does not tell the boxes
        return None
    return dict(geometry.to_dict(), dpi=api_dpi(dpi))


def _read_within(content: bytes, sheet: str, seconds: float):
    """read_book_data(), stopped (MergeError "cancelled") after `seconds`."""
    stop = threading.Event()
    timer = threading.Timer(seconds, stop.set)
    timer.daemon = True
    timer.start()
    try:
        return read_book_data(content, sheet, stop)
    finally:
        timer.cancel()


def _answer_chars(rows: list[dict[str, str]]) -> int:
    """About the characters of rows as JSON: names and values, a few more each."""
    total = 0
    for row in rows:
        total += sum(len(name) + len(value) + 6 for name, value in row.items())
        if total > MAX_DATA_CHARS:  # enough to know
            break
    return total


def _place(upload: Path, path: Path, shown: str, replace_it: bool) -> bool:
    """Move the checked upload to its name; True if the name was free. A
    name taken (also just now) is replaced only with `replace_it`, and only
    if it is a file: a folder or a link of that name stays."""
    try:
        _link(upload, path)
        return True
    except FileExistsError:
        pass
    if not replace_it or not stat.S_ISREG(os.lstat(path).st_mode):
        raise _label_exists(shown)
    os.replace(upload, path)
    return False


def _link(upload: Path, path: Path) -> None:
    """A second name for the upload, failing if the name exists: in one
    step, so a label never shows half written. A file system without hard
    links: the name is taken (an empty file, for a moment) and replaced."""
    try:
        os.link(upload, path)
    except FileExistsError:
        raise
    except OSError as e:
        if e.errno not in (errno.EPERM, errno.ENOTSUP, errno.EOPNOTSUPP, errno.EMLINK):
            raise
        os.close(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644))
        os.replace(upload, path)


def _label_exists(name: str) -> ApiError:
    return ApiError(409, "label_exists", _("A label named %s exists already") % name)


def _file_id(path: Path) -> tuple[int, int, int] | None:
    """Which file is there now: inode, modification time and size."""
    try:
        info = os.stat(path)
    except OSError:
        return None
    return info.st_ino, info.st_mtime_ns, info.st_size


def _layout(label: Label) -> bytes:
    """The SHA-256 of a label's content but its counter, which a print
    saves into the file (storage.store_counter())."""
    data = label.to_dict()
    data.pop("counter_next", None)
    return hashlib.sha256(json.dumps(data, sort_keys=True).encode()).digest()


@dataclass(frozen=True)
class _FileState:
    """A label file as a print request read it: which file (_file_id(),
    taken before it was read) and its layout (_layout())."""

    file_id: tuple[int, int, int] | None
    layout: bytes

    def now(self, path: Path) -> _FileState | None:
        """The file now, read again only if it is another file (or was
        written: a print's counter); None if it cannot be read. Outside
        the lock of queuing: reading a large file takes a while."""
        file_id = _file_id(path)
        if file_id == self.file_id:
            return self
        try:
            return _FileState(file_id, _layout(load_label(path)))
        except (OSError, LabelError):
            return None

    def same(self, now: _FileState | None, path: Path) -> bool:
        """Whether the file is still the one read, but for its counter: by
        `now` if no other file came since it was looked at, else read again."""
        if now is not None and _file_id(path) != now.file_id:
            now = self.now(path)  # changed meanwhile: rare, read within the lock
        return now is not None and now.layout == self.layout


def _not_deleted(error: OSError) -> ApiError:
    log.warning("cannot delete a label: %s", error)
    return ApiError(500, "not_deleted", _("The label could not be deleted from the labels folder"))


@dataclass
class _LabelLock:
    lock: threading.Lock = field(default_factory=threading.Lock)
    users: int = 0


def _not_saved(error: OSError) -> ApiError:
    log.warning("cannot save an uploaded label: %s", error)
    problem = ApiError(500, "not_saved", _("The label could not be saved in the labels folder"))
    if error.errno in (errno.ENOSPC, errno.EDQUOT):
        problem.status = 507  # Insufficient Storage
    return problem


def font_warnings(label: Label) -> list[RenderWarning]:
    """Texts in a font this computer does not have (a server or container
    without the fonts of the designer's computer): drawn in another one."""
    return [
        RenderWarning("font_missing", {"n": n, "font": element.font})
        for n, element in enumerate(label.elements, 1)
        if isinstance(element, TextElement) and not font_installed(element.font)
    ]


def _reported_warnings(
    prepared: Prepared, chosen: Mapping[str, object], info: PrinterInfo
) -> list[RenderWarning]:
    """The warnings from what the printer reports, as the window and the
    command line give them: other labels loaded than the label's
    (job.other_labels()), another resolution than the one set."""
    other = other_labels(prepared.backend, prepared.label, info, chosen)
    warnings = [other_labels_warning(other, prepared.settings.units)] if other else []
    resolution = other_resolution_warning(prepared.backend, info, chosen)
    return [*warnings, resolution] if resolution else warnings


def _require(caller: Caller, role: str) -> None:
    if not caller.may(role):
        raise ApiError(403, "forbidden", _("This access token may not do this"))


def _detach(error: BaseException | None) -> None:
    """Drop the traceback (and what it holds: the request, the label, the
    rows) from an error a finished job keeps."""
    seen = set()
    while error is not None and id(error) not in seen:
        seen.add(id(error))
        inner = getattr(error, "error", None)
        error.__traceback__ = None
        error.__context__ = error.__cause__ = None
        error = inner if isinstance(inner, BaseException) else None


def api_dpi(dpi: float) -> float:
    """A resolution as the API shows it: 12 dots per mm is 304.8 dpi, not
    the 304.79999999999995 of 12 * 25.4."""
    return round(dpi, 2)


def _printer_failed(error: Exception, settings: Settings) -> ApiError:
    code = error.code if isinstance(error, PrinterError) else "generic"
    return ApiError(502, "printer_" + code, printer_error_text(error, unit_for(settings.units)))


def _busy() -> ApiError:
    return ApiError(503, "busy", _("The server is busy – try again later"))


def _too_large() -> ApiError:
    return ApiError(413, "label_too_large", _("The label is too large to render"))


def _too_long(text: str) -> bool:
    return len(text) > MAX_TEXT or text.count("\n") >= MAX_LINES  # lines: one more


def _check_pictures(label: Label) -> None:
    """Images, codes and pages take long to draw: at most MAX_PICTURES of them."""
    pictures = sum(isinstance(e, (ImageElement, CodeElement, PageElement)) for e in label.elements)
    if pictures > MAX_PICTURES:
        raise ApiError(
            413,
            "label_too_large",
            _("The label is too large: at most %d images and codes") % MAX_PICTURES,
        )


def _check_limits(label: Label, rows: list[dict[str, str]]) -> None:
    """Refuse what would take too long or too much memory to render: many
    elements, long texts, long cells of the columns the label uses."""
    columns = used_columns(label) if rows else []
    cells = (row.get(name, "") for row in rows for name in columns)
    if (
        len(label.elements) > MAX_ELEMENTS
        or any(map(_too_long, label.contents()))
        or any(map(_too_long, cells))
    ):
        raise ApiError(
            413,
            "label_too_large",
            _(
                "The label is too large: at most %(elements)d elements and %(chars)d characters in a text"
            )
            % {"elements": MAX_ELEMENTS, "chars": MAX_TEXT},
        )
    _check_pictures(label)  # after the general limits: those are told first


def _default_printer(usable: list[NamedPrinter]) -> NamedPrinter | None:
    """The default among the printers a token may use, else the only one."""
    defaults = [p for p in usable if p.default]
    if defaults:
        return defaults[0]
    return usable[0] if len(usable) == 1 else None


def _check_copies(prepared: Prepared, copies: int) -> None:
    named = prepared.named
    if named and copies > named.max_copies:
        most = named.max_copies
        text = ngettext(
            "At most %d copy on this printer", "At most %d copies on this printer", most
        )
        raise bad_request(text % most, "too_many_copies")


def _host_given() -> ApiError:
    return bad_request(_("Printers are chosen by name: leave out host"), "host_given")


class CounterNotSaved(Exception):
    def __init__(self, name: str, error: Exception):
        super().__init__(str(error))
        self.name = name
        self.error = error

    def text(self) -> str:
        error = self.error
        reason = (
            save_error_text(error, self.name)
            if isinstance(error, OSError)
            else _("Cannot save %s") % self.name
        )
        return (
            reason + " – " + _("the labels were printed, but the next counter value was not saved")
        )


def _series_failure(error: SeriesError, units: str | None) -> tuple[str, Callable[[], str]]:
    def message() -> str:
        if error.preparing:
            text = _("The label cannot be prepared for printing.")
        else:
            text = printer_error_text(error.error, unit_for(units))
        where = series_stop_text(error.row, error.copies_printed, uncertain=error.uncertain)
        return text + " " + where

    if error.preparing:
        return "prepare_failed", message
    code = error.error.code if isinstance(error.error, PrinterError) else "generic"
    return "printer_" + code, message


def _element(index: int, element) -> dict:
    """An element as the API shows it; `name` is what "set" fills in."""
    data: dict = {"index": index, "kind": element.kind}
    if isinstance(element, TextElement):
        data.update(name=element.name or None, text=element.text)
    elif isinstance(element, CodeElement):
        data.update(name=element.name or None, data=element.data, symbology=element.symbology)
    elif isinstance(element, ImageElement):
        data["file"] = element.name or None  # the image's file name, for display only
    return data

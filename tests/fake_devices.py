"""Protocol fakes of printers, for the tests of the backends and the
end-to-end tests of the window. (The fake VC-500W is in conftest.py, the
fake raw printers in fake_raw.py.)"""

from __future__ import annotations

import json
import re
import socket
import struct
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from types import SimpleNamespace

from tavletta.backends import cab, ipp, mdns, pwg, system, urf

MAX_SLEEPS = 5000  # a polling loop that never ends fails instead of hanging


@contextmanager
def on_tcp(device) -> Iterator[int]:
    """The device (feed(data), its answers in `out`) behind a TCP port of
    127.0.0.1, never the LAN, one connection at a time; yields the port."""
    server = socket.create_server(("127.0.0.1", 0))
    server.settimeout(0.05)
    stop = threading.Event()

    def serve():
        while not stop.is_set():
            try:
                conn, _addr = server.accept()
            except TimeoutError:
                continue
            with conn:
                conn.settimeout(0.05)
                while not stop.is_set():
                    try:
                        data = conn.recv(65536)
                    except TimeoutError:
                        data = None
                    if data == b"":
                        break
                    if data:
                        device.feed(data)
                    if device.out:
                        out, device.out = device.out, type(device.out)()
                        conn.sendall(out)

    thread = threading.Thread(target=serve, daemon=True)
    thread.start()
    yield server.getsockname()[1]
    stop.set()
    thread.join(5)
    server.close()


# --- cab (JScript on TCP or USB) ----------------------------------------------------


class FakeCab:
    """Answers ESC s, ESC l and qv; counts the labels of a job down, one per
    status request, like a printer that prints one label per poll. With
    `counter` set, its web interface tells the labels printed (cmd=3).
    `per_block`: ESC s tells the labels to print of the A being printed,
    not of the whole job (what docs/cab.md marks as not confirmed)."""

    def __init__(self):
        self.version = "5.47.7 Jan 22, 2026 (EOS2/300)"
        self.sync = "Y0020"
        self.error = "-"
        self.online = True
        self.busy_polls = 0  # status requests that still show another job
        self.jobs: list[bytes] = []
        self.requests: list[bytes] = []
        self.pending = 0
        self.blocks: list[int] = []  # the labels of each A of the job printing
        self.per_block = False
        self.closed = 0
        self.cancelled = 0
        self.silent = False  # never answer
        self.setup: bytes | None = None  # the web interface's setup tree; None: no answer
        self.web: list[str] = []  # hosts whose web interface was asked
        self.counter: int | None = None  # labels printed in its life; None: no web interface
        self.serial = "000000000001"
        self.counted: list[str] = []  # hosts whose counters were asked
        self.alone = False  # printing on without the connection (lose())
        # what the web interface tells of the counter (None: the counter);
        # a counter whose timing is not known: late, in blocks, at the end
        self.view = None
        self.job_start = 0  # the counter when the labels of the last job came
        self.job_total = 0  # and their number

    def counters(self) -> bytes | None:
        if self.counter is None:
            return None
        if self.alone:  # the connection is gone: it prints on, a label a request
            self.print_one()
        shown = self.counter if self.view is None else self.view(self)
        return json.dumps(
            {"printerModel": "EOS2/300", "serialno": self.serial, "labels": [shown, "-"]}
        ).encode()

    def shown_pending(self) -> int:
        """ESC s's labels to print: the job's, or (per_block) its A's."""
        if not self.per_block:
            return self.pending
        left = self.pending
        for block in reversed(self.blocks):
            if left <= block:
                return left
            left -= block
        return left

    def status(self) -> bytes:
        if self.busy_polls:
            self.busy_polls -= 1
            return b"Y-000001Y"
        running = self.pending > 0
        answer = "%s%s%06d%s" % (
            "Y" if self.online else "N",
            self.error,
            self.shown_pending(),
            "Y" if running else "N",
        )
        if running:
            self.print_one()
        return answer.encode()

    def print_one(self) -> None:
        if self.pending:
            self.pending -= 1
            if self.counter is not None:
                self.counter += 1

    def printed(self) -> int:
        return sum(int(n) for job in self.jobs for n in re.findall(rb"\nA (\d+)", job))


class FakeSocket:
    def __init__(self, device: FakeCab):
        self.device = device
        self.out = b""
        self.timeouts: list[float] = []

    def settimeout(self, timeout: float) -> None:
        self.timeouts.append(timeout)

    def sendall(self, data: bytes) -> None:
        device = self.device
        device.requests.append(data)
        if data == b"\x1bs":
            self.out += device.status()
        elif data == b"\x1bl":
            self.out += device.sync.encode()
        elif data == b"qv\r\n":
            self.out += device.version.encode() + b"\r"
        elif data == b"\x1bc":
            device.cancelled += 1
            device.pending = 0
        elif data.startswith(b"m m\r\n"):  # the labels' part of the job
            device.requests.pop()
            device.requests[-1] += data
            device.jobs[-1] = device.requests[-1]
            # all labels of the job: a series' job has an A for each label
            device.blocks = [int(n) for n in re.findall(rb"\nA (\d+)", device.jobs[-1])]
            device.pending = sum(device.blocks)
            device.job_start = device.counter or 0
            device.job_total = device.pending
        else:
            assert data.startswith(b"d PNG;"), data[:40]
            device.jobs.append(data)

    def recv(self, size: int) -> bytes:
        if self.device.silent:
            raise TimeoutError("timed out")
        chunk, self.out = self.out[:size], self.out[size:]
        return chunk

    def close(self) -> None:
        self.device.closed += 1


def fake_cab(monkeypatch) -> SimpleNamespace:
    """A FakeCab behind the cab backend's connection, web interface and clock."""
    device = FakeCab()
    calls = []
    waits = []
    sleeps = []
    now = [1000.0]

    sockets = []

    def connect(host, port, wait=None):
        calls.append((host, port))
        waits.append(wait)
        sockets.append(FakeSocket(device))
        return sockets[-1]

    def sleep(seconds):
        sleeps.append(seconds)
        now[0] += seconds
        if len(sleeps) > MAX_SLEEPS:
            raise AssertionError("endless polling")

    def fetch_setup(host):
        device.web.append(host)
        return device.setup

    def fetch_counters(host):
        device.counted.append(host)
        return device.counters()

    monkeypatch.setattr(cab, "_connect", connect)
    monkeypatch.setattr(cab, "_fetch_setup", fetch_setup)
    monkeypatch.setattr(cab, "_fetch_counters", fetch_counters)
    monkeypatch.setattr(cab, "_sleep", sleep)
    monkeypatch.setattr(cab, "_clock", lambda: now[0])
    return SimpleNamespace(
        device=device, calls=calls, waits=waits, sleeps=sleeps, now=now, sockets=sockets
    )


# --- IPP (the system printer) -------------------------------------------------------

A4 = {"x-dimension": [21000], "y-dimension": [29700]}
CUSTOM = {"x-dimension": [(7620, 21590)], "y-dimension": [(12700, 35560)]}  # like the HP


class FakeIpp:
    """Answers what system.py asks; records operations and job attributes."""

    def __init__(self):
        self.state = system.IDLE
        self.reasons = ["none"]
        self.formats = ["application/pdf", "image/pwg-raster"]
        self.pwg_types = ["srgb_8", "sgray_8"]
        self.pwg_resolutions = [(300, 300, 3), (600, 600, 3)]
        self.urf: list[str] | None = None  # urf-supported, None: not said
        self.resolution = (600, 600, 3)  # printer-resolution-default
        self.sizes = [A4, CUSTOM]
        self.scaling = ["auto", "fit", "none"]
        # processing, then completed; or (state, pages done); None: no such attribute
        self.job_states: list = [5, 9]
        self.job_reasons = ["none"]
        self.job_errors: list = []  # IPP status (or exception) of the next job queries
        self.copies_supported: tuple[int, int] | None = (1, 999)
        self.ignored: list[str] = []  # Print-Job answers 0x0001 with these unsupported
        self.operations_supported = [0x0002, 0x0004, 0x0008, 0x0009, 0x000B]
        self.validate_status: int | None = None  # Validate-Job: else as Print-Job
        self.print_errors: list[int] = []  # IPP status of the next Print-Jobs (0: fine)
        self.canceled: list[int] = []
        self.later: dict = {}  # printer state and reasons once a job was sent
        self.now = 0.0  # the clock system.py sees; each poll is a second
        self.job_id = 11
        self.status = 0  # IPP status of every answer
        self.queues = [
            ("HP_Office", "HP LaserJet (Office)", "ipp://localhost:631/printers/HP_Office")
        ]
        self.extra: list[ipp.Attribute] = []  # more printer attributes (margins)
        self.requests: list[tuple[int, str, dict, dict]] = []
        self.printed = 0
        self.documents: list[tuple[str, bytes]] = []

    def send(self, uri, body, timeout):
        request = ipp.decode(body)  # the status field carries the operation
        operation = request.status
        ops = request.group(ipp.OPERATION_GROUP)
        job = request.group(ipp.JOB_GROUP)
        self.requests.append((operation, uri, ops, job))
        if self.status:
            message = [ipp.Attribute(ipp.TEXT, "status-message", ["refused"])]
            return ipp_answer(self.status, [(ipp.OPERATION_GROUP, message)])
        return getattr(self, "_op_%04x" % operation)(body, ops, job)

    def _op_000b(self, _body, _ops, _job):  # Get-Printer-Attributes
        sizes = [_size(s) for s in self.sizes]
        attrs = [
            ipp.Attribute(ipp.ENUM, "printer-state", [self.state]),
            ipp.Attribute(ipp.KEYWORD, "printer-state-reasons", self.reasons),
            ipp.Attribute(ipp.TEXT, "printer-make-and-model", ["HP LaserJet Pro 4002"]),
            ipp.Attribute(ipp.TEXT, "printer-firmware-string-version", ["6.21"]),
            ipp.Attribute(ipp.MIME_TYPE, "document-format-supported", self.formats),
            ipp.Attribute(ipp.KEYWORD, "print-scaling-supported", self.scaling),
            ipp.Attribute(ipp.KEYWORD, "pwg-raster-document-type-supported", self.pwg_types),
            ipp.Attribute(
                ipp.RESOLUTION, "pwg-raster-document-resolution-supported", self.pwg_resolutions
            ),
            ipp.Attribute(ipp.RESOLUTION, "printer-resolution-default", [self.resolution]),
        ]
        if self.copies_supported:
            attrs.append(
                ipp.Attribute(ipp.RANGE_OF_INTEGER, "copies-supported", [self.copies_supported])
            )
        if sizes:
            attrs.append(ipp.Attribute(ipp.BEGIN_COLLECTION, "media-size-supported", sizes))
        attrs.append(ipp.Attribute(ipp.ENUM, "operations-supported", self.operations_supported))
        if self.urf is not None:
            attrs.append(ipp.Attribute(ipp.KEYWORD, "urf-supported", self.urf))
        return ipp_answer(0, [(ipp.PRINTER_GROUP, attrs + self.extra)])

    def _unsupported(self) -> list:
        if not self.ignored:
            return []
        attributes = [ipp.Attribute(0x10, name, [b""]) for name in self.ignored]
        return [(ipp.UNSUPPORTED_GROUP, attributes)]

    def _op_0004(self, _body, _ops, _job):  # Validate-Job
        if self.validate_status is not None:
            return ipp_answer(
                self.validate_status, [(ipp.OPERATION_GROUP, []), *self._unsupported()]
            )
        return ipp_answer(
            1 if self.ignored else 0, [(ipp.OPERATION_GROUP, []), *self._unsupported()]
        )

    def _op_0002(self, body, ops, job):  # Print-Job
        status = self.print_errors.pop(0) if self.print_errors else 0
        if status:
            return ipp_answer(status, [(ipp.OPERATION_GROUP, [])])
        mime = ops["document-format"][0]
        starts = {"application/pdf": b"%PDF", "image/pwg-raster": pwg.SYNC, "image/urf": urf.SYNC}
        document = body[body.find(starts.get(mime, b"\xff\xd8")) :]
        self.documents.append((mime, document))
        copies = 1 if "copies" in self.ignored else job.get("copies", [1])[0]
        pages = document.count(b"PwgRaster")
        if mime == "image/urf":
            pages = struct.unpack_from(">I", document, len(urf.SYNC))[0]
        self.printed += copies * max(1, pages)
        self.job_id += 1
        groups = [(ipp.JOB_GROUP, [ipp.Attribute(ipp.INTEGER, "job-id", [self.job_id])])]
        groups += self._unsupported()
        self.state = self.later.get("state", self.state)
        self.reasons = self.later.get("reasons", self.reasons)
        return ipp_answer(1 if self.ignored else 0, groups)

    def _op_0009(self, _body, ops, _job):  # Get-Job-Attributes
        assert ops["job-id"] == [self.job_id]
        if self.job_errors:
            error = self.job_errors.pop(0)
            if isinstance(error, Exception):
                raise error
            return ipp_answer(error, [(ipp.OPERATION_GROUP, [])])
        state = self.job_states.pop(0) if len(self.job_states) > 1 else self.job_states[0]
        state, done = state if isinstance(state, tuple) else (state, 1)
        attrs = [ipp.Attribute(ipp.KEYWORD, "job-state-reasons", self.job_reasons)]
        if state is not None:
            attrs.append(ipp.Attribute(ipp.ENUM, "job-state", [state]))
        if done is not None:
            attrs.append(ipp.Attribute(ipp.INTEGER, "job-impressions-completed", [done]))
        return ipp_answer(0, [(ipp.JOB_GROUP, attrs)])

    def _op_0008(self, _body, ops, _job):  # Cancel-Job
        self.canceled += ops["job-id"]
        return ipp_answer(0, [])

    def _op_4002(self, _body, _ops, _job):  # CUPS-Get-Printers
        groups = [
            (
                ipp.PRINTER_GROUP,
                [
                    ipp.Attribute(ipp.NAME, "printer-name", [name]),
                    ipp.Attribute(ipp.TEXT, "printer-info", [info]),
                    ipp.Attribute(ipp.URI, "printer-uri-supported", [uri]),
                ],
            )
            for name, info, uri in self.queues
        ]
        return ipp_answer(0, groups)

    def operations(self) -> list[int]:
        return [op for op, *_rest in self.requests]

    def job(self) -> dict:
        return next(r[3] for r in self.requests if r[0] == ipp.PRINT_JOB)


def _size(size: dict) -> dict:
    return {
        name: ipp.Attribute(
            ipp.RANGE_OF_INTEGER if isinstance(values[0], tuple) else ipp.INTEGER, name, values
        )
        for name, values in size.items()
    }


def ipp_answer(status, groups):
    out = struct.pack(">BBHi", 2, 0, status, 1)
    for tag, attributes in groups:
        out += bytes([tag]) + b"".join(ipp._attribute(a) for a in attributes)
    return ipp.decode(out + bytes([ipp.END_OF_ATTRIBUTES]))


def fake_ipp(monkeypatch) -> FakeIpp:
    """A FakeIpp behind ipp.send and the system backend's clock."""
    printer = FakeIpp()
    monkeypatch.setattr(ipp, "send", printer.send)
    monkeypatch.setattr(system, "_clock", lambda: printer.now)

    def sleep(seconds):
        printer.now += seconds

    monkeypatch.setattr(system, "_sleep", sleep)
    monkeypatch.setattr(mdns, "browse_services", lambda service_type, match, timeout: [])
    return printer

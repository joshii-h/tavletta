"""The audit of 1.1.2, the print server's part: a test for each finding
(the renderer's are in test_design_render.py)."""

from __future__ import annotations

import contextlib
import http.client
import json
import logging
import socket
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import urlsplit

import pytest
from server_helpers import ASK, TOKEN, call, label_file, wait_for, write

from tavletta import cli
from tavletta.model import TextElement
from tavletta.server import http as server_http
from tavletta.server import jobs as jobs_module
from tavletta.server import main as server_main
from tavletta.server import service as service_module
from tavletta.server.config import load_printers
from tavletta.server.mcp import CAPABILITIES_KEY, MODERN, VERSION_KEY, Mcp
from tavletta.server.paths import LabelsDir
from tavletta.server.service import (
    Service,
    host_allowed,
    host_name,
    pattern_problem,
    printer_address,
    queue_key,
    with_address,
)
from tavletta.storage import load_label, locked, save_label

ROOT = Path(__file__).resolve().parent.parent
BY_ID = "/dev/serial/by-id/usb-NIIMBOT_B1_G123-if00"


def raw_request(base: str, data: bytes) -> bytes:
    """The whole answer to bytes sent as they are."""
    url = urlsplit(base)
    with socket.create_connection((url.hostname, url.port), timeout=10) as sock:
        sock.sendall(data)
        answer = b""
        while part := sock.recv(65536):
            answer += part
    return answer


# --- B4: the addresses printers have ------------------------------------------------------


@pytest.mark.parametrize("path", ["/dev/ttyACM0", "/dev/ttyUSB12", BY_ID])
def test_serial_ports_are_printer_addresses(path):
    assert host_name(path) == path


@pytest.mark.parametrize(
    "path",
    [
        "/dev/sda",
        "/dev/tty1",
        "/dev/ttyS0",
        "/dev/ttyACM0/../sda",
        "/dev/serial/by-id/../../sda",
        "/dev/serial/by-id/..",
        "/dev/serial/by-id/",
        "/etc/passwd",
        "//evil/x",
    ],
)
def test_other_paths_are_none(path):
    assert host_name(path) in (None, "evil")
    assert not (host_name(path) or "").startswith("/")


@pytest.mark.parametrize(
    ("host", "name"),
    [
        ("2001:db8::5", "2001:db8::5"),
        ("2001:DB8:0::5", "2001:db8::5"),
        ("[2001:db8::5]", "2001:db8::5"),
        ("[2001:db8::5]:9100", "2001:db8::5"),
        ("ipp://[2001:db8::5]:631/ipp/print", "2001:db8::5"),
        ("2001:db8::5/ipp/print", "2001:db8::5"),
        ("::1", "::1"),
        ("fe80::1%eth0", "fe80::1%eth0"),
        ("192.0.2.5:9100", "192.0.2.5"),
        ("cafe:9100", "cafe"),  # a name and a port
        ("2001:db8::zz", None),
    ],
)
def test_ipv6_addresses_need_no_brackets(host, name):
    assert host_name(host) == name


@pytest.mark.parametrize("host", ["[::1]:", "10.0.0.1:", "printer.local:", "printer.local:/x"])
def test_an_address_with_its_port_left_out_is_none(host):
    assert host_name(host) is None and printer_address(host) is None


def test_one_queue_for_each_printer():
    assert queue_key("2001:db8::5") == queue_key("[2001:DB8:0::5]")
    assert queue_key("ipp://[2001:db8::5]/x") == queue_key("ipp://[2001:db8::5]:631/x")
    for port in ("", ":9100"):
        mapped = "[::ffff:10.0.0.1]" + port if port else "::ffff:10.0.0.1"
        assert queue_key(mapped) == queue_key("10.0.0.1" + port)
    assert queue_key("ttyACM0") == queue_key("/dev/ttyACM0")
    assert queue_key("/dev/ttyACM0") != queue_key("/dev/ttyACM1")


def test_allowed_addresses_of_serial_ports_and_ipv6():
    assert host_allowed("/dev/ttyACM0", ("/dev/ttyACM*",)) == "/dev/ttyACM0"
    assert host_allowed("/dev/ttyACM0", ("*",)) == "/dev/ttyACM0"
    assert host_allowed("/dev/ttyUSB0", ("/dev/ttyACM*",)) is None
    assert host_allowed("/dev/ttyACM0", ("*.local", "*.*", "*0")) is None
    assert host_allowed("2001:db8::5", ("2001:DB8:0::5",)) == "2001:db8::5"
    assert not pattern_problem("/dev/ttyACM*") and not pattern_problem(BY_ID)
    assert pattern_problem("/etc/*") and pattern_problem("/dev/sda")


def test_a_checked_ipv6_address_is_one_the_printers_take():
    assert with_address("printer.lan", "2001:db8::1") == "2001:db8::1"
    assert with_address("printer.lan:9100", "2001:db8::1") == "[2001:db8::1]:9100"
    assert with_address("ipp://p.lan/x", "2001:db8::1") == "ipp://[2001:db8::1]/x"


def test_printers_file_with_a_serial_port_and_ipv6(tmp_path):
    text = '[printers.a]\nbackend = "niimbot"\nhost = "%s"\n' % BY_ID
    text += '[printers.b]\nbackend = "cab"\nhost = "2001:db8::5"\n'
    text += '[printers.c]\nbackend = "cab"\nhost = "[2001:db8::5]"\n'
    printers = load_printers(write(tmp_path / "p.toml", text))
    # without brackets: the backends look the address up as it is
    assert [p.host for p in printers.values()] == [BY_ID, "2001:db8::5", "2001:db8::5"]


@pytest.mark.parametrize("host", ["/dev/ttyACM0", "2001:db8::5"])
def test_printing_on_a_serial_port_or_ipv6(api, server_env, host):
    body = {"label": "box", "host": host, "wait": 10}
    status, _r, job = call(api.base, "POST", "/api/v1/print", body=body)
    assert (status, job["state"]) == (200, "done")
    assert server_env.printer.jobs[-1][1] == host


# --- B5: a sheet saved with a label whose data file is a CSV now ----------------------------


def test_the_sheet_saved_with_a_csv_file_is_ignored(api, server_env):
    (server_env.labels / "names.csv").write_text("Name\nAda\nBob\n", encoding="utf-8")
    path = label_file(server_env.labels, "names.tavletta", TextElement(text="{Name}"))
    label = load_label(path)
    label.data_file, label.data_sheet = str(server_env.labels / "names.csv"), "Sheet1"
    save_label(label, path)
    status, _r, _b = call(api.base, "POST", "/api/v1/preview", body={"label": "names"})
    assert status == 200
    # asked for with the request it is still refused
    body = {"label": "names", "sheet": "Sheet1"}
    status, _r, answer = call(api.base, "POST", "/api/v1/preview", body=body)
    assert (status, answer["error"]["code"]) == (422, "data_problem")


# --- B19: answers before the body is read -----------------------------------------------------


@pytest.mark.parametrize(
    ("path", "headers", "status"),
    [
        ("/api/v1/print", {}, 401),
        ("/api/v1/print", {"Authorization": "Bearer " + TOKEN, "Content-Type": "text/x"}, 415),
        ("/api/v1/print", {"Authorization": "Bearer " + TOKEN}, 413),
        ("/api/v1/nothing", {"Authorization": "Bearer " + TOKEN}, 404),
    ],
)
def test_a_client_still_sending_gets_the_early_answer(make_server, path, headers, status):
    _server, base = make_server(token=TOKEN)
    url = urlsplit(base)
    connection = http.client.HTTPConnection(url.hostname, url.port, timeout=20)
    headers = {"Content-Type": "application/json"} | headers
    connection.request("POST", path, body=b" " * 6_000_000, headers=headers)
    assert connection.getresponse().status == status
    connection.close()


def test_the_rest_of_a_refused_body_is_read_for_a_while_only(make_server, monkeypatch):
    monkeypatch.setattr(server_http, "LINGER_SECONDS", 0.3)
    _server, base = make_server(token=TOKEN)
    url = urlsplit(base)
    with socket.create_connection((url.hostname, url.port), timeout=10) as sock:
        sock.sendall(
            b"POST /api/v1/print HTTP/1.1\r\nHost: localhost\r\nContent-Length: 99999\r\n\r\n"
        )
        start = time.monotonic()
        while sock.recv(65536):  # the answer, then the end once the server gave up
            pass
        with contextlib.suppress(OSError):  # it does not wait for the body any more
            for _n in range(200):
                sock.sendall(b"x")
                time.sleep(0.01)
            pytest.fail("the connection stayed open")
        assert time.monotonic() - start < 2


def test_a_silent_client_does_not_keep_its_connection(make_server, monkeypatch):
    """A proxy that got the answer to a request with a body nobody read, and
    keeps the connection open without sending on."""
    monkeypatch.setattr(server_http, "LINGER_SILENCE", 0.2)
    server, base = make_server(token=TOKEN)
    url = urlsplit(base)
    with socket.create_connection((url.hostname, url.port), timeout=10) as sock:
        sock.sendall(
            b"POST /api/v1/print HTTP/1.1\r\nHost: localhost\r\nContent-Length: 99999\r\n\r\n"
        )
        while sock.recv(65536):
            pass
        wait_for(lambda: not server._clients, timeout=3)


# --- B20: a labels folder behind a link --------------------------------------------------------


def test_a_data_file_named_through_a_link_to_the_folder(tmp_path):
    real = tmp_path / "real"
    (real / "sub").mkdir(parents=True)
    link = tmp_path / "link"
    link.symlink_to(real)
    (real / "names.csv").write_text("Name\nAda\n", encoding="utf-8")
    path = label_file(real, "names.tavletta", TextElement(text="{Name}"), printer="vc500w")
    data = json.loads(path.read_text(encoding="utf-8"))
    data["data_file"] = str(link / "names.csv")  # an absolute path, through the link
    data["features"], data["version"] = ["serial"], 2
    path.write_text(json.dumps(data), encoding="utf-8")
    service = Service(link)
    assert service.describe("names")["data_file"] == "names.csv"
    assert LabelsDir(link).name_of(link / "sub" / ".." / "names.csv") == "names.csv"
    service.close(timeout=1)


# --- B21, B22, B44: requests that cannot be read ------------------------------------------------


def test_too_many_query_fields_are_a_bad_request(api, caplog):
    query = "&".join("a%d=1" % n for n in range(30))
    status, _r, answer = call(api.base, "GET", "/api/v1/printers?" + query, headers=ASK)
    assert (status, answer["error"]["code"]) == (400, "bad_request")
    assert "Traceback" not in caplog.text


def test_an_address_that_is_none_is_answered(api, caplog):
    answer = raw_request(api.base, b"GET http://[x/ HTTP/1.1\r\nHost: localhost\r\n\r\n")
    assert answer.split()[1] == b"404", answer


def test_control_characters_do_not_reach_the_log(api, caplog):
    caplog.set_level(logging.DEBUG, logger="tavletta.server.http")
    raw_request(api.base, b"GET /\x1b[31mred\x9b2J\\x HTTP/1.1\r\nHost: localhost\r\n\r\n")
    raw_request(api.base, b"G\x1bT /x HTTP/1.1\r\nHost: localhost\r\n\r\n")
    wait_for(lambda: " 501" in caplog.text)
    logged = "".join(r.getMessage() for r in caplog.records)
    assert "\x1b" not in logged and "\x9b" not in logged
    assert "/\\x1b[31mred\\x9b2J\\\\x" in logged and "G\\x1bT" in logged


@pytest.mark.parametrize(
    ("line", "status", "code"),
    [
        (b"BREW / HTTP/1.1", b"501", "method_not_allowed"),
        (b"GET / HTTP/one", b"400", "bad_request"),
        (b"GET /" + b"a" * 70000 + b" HTTP/1.1", b"414", "bad_request"),
        (b"GET / HTTP/1.1\r\nX: " + b"a" * 70000, b"431", "bad_request"),
    ],
)
def test_http_servers_own_answers_are_json(api, line, status, code):
    answer = raw_request(api.base, line + b"\r\nAccept-Language: de\r\n\r\n")
    head, _sep, body = answer.partition(b"\r\n\r\n")
    assert head.split()[1] == status, answer
    assert b"application/json" in head
    assert json.loads(body)["error"]["code"] == code


def test_a_row_without_data_rows_is_refused(api):
    status, _r, _b = call(api.base, "POST", "/api/v1/preview", body={"label": "box", "row": 1})
    assert status == 200  # the label itself is the first
    status, _r, answer = call(api.base, "POST", "/api/v1/preview", body={"label": "box", "row": 2})
    assert (status, answer["error"]["code"]) == (400, "invalid_field")


# --- B23: cancelling a request of the modern protocol over HTTP ----------------------------------


def _modern(name, **arguments):
    meta = {VERSION_KEY: MODERN[0], CAPABILITIES_KEY: {}}
    params = {"name": name, "arguments": arguments, "_meta": meta}
    body = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": params}
    headers = {
        "Content-Type": "application/json",
        "MCP-Protocol-Version": MODERN[0],
        "Mcp-Method": "tools/call",
        "Mcp-Name": name,
    }
    return json.dumps(body).encode(), headers


def test_a_client_that_goes_away_ends_the_wait(api, server_env):
    held = threading.Event()
    real = server_env.printer.print_label
    server_env.printer.print_label = lambda *a, **k: held.wait(20) and None or real(*a, **k)
    try:
        url = urlsplit(api.base)
        connection = http.client.HTTPConnection(url.hostname, url.port, timeout=20)
        body, headers = _modern("print_label", label="box", wait=20)
        connection.request("POST", "/mcp", body=body, headers=headers)
        slots = api.server.requests
        wait_for(lambda: slots._value < server_http.MAX_CONNECTIONS and api.service.jobs._jobs)
        time.sleep(0.2)
        assert slots._value < server_http.MAX_CONNECTIONS  # it waits for the job
        connection.close()
        wait_for(lambda: slots._value == server_http.MAX_CONNECTIONS, timeout=3)
        job = next(iter(api.service.jobs._jobs.values()))
        assert not job.done.is_set() and not job.stop.is_set()  # the job goes on
    finally:
        held.set()
        del server_env.printer.print_label


# --- B24, B25: the workers of the queue ---------------------------------------------------------


def _job(run, key="k"):
    return jobs_module.PrintJob("p", key, "", 1, run, key=key)


def test_a_failure_that_cannot_be_told_ends_the_job_only(caplog):
    def broken(_job, _error):
        raise RuntimeError("no settings")

    def boom(_job):
        raise ValueError("boom")

    jobs = jobs_module.JobQueue(broken)
    job = jobs.submit(_job(boom))
    assert job.done.wait(5)
    assert job.state == "failed" and job.to_dict()["error"]["code"] == "internal"
    after = jobs.submit(_job(lambda job: None))
    assert after.done.wait(5) and after.state == "done"
    jobs.close(timeout=5)


def test_a_done_job_no_longer_counts(monkeypatch):
    monkeypatch.setattr(jobs_module, "MAX_QUEUES", 1)
    jobs = jobs_module.JobQueue(lambda job, error: None)
    seen = []

    class Done(threading.Event):
        def set(self):  # what a request waiting for the job finds at the earliest
            seen.append(dict(jobs._load))
            super().set()

    job = _job(lambda job: None)
    job.done = Done()
    jobs.submit(job)
    assert job.done.wait(5) and seen == [{("p", "k"): 0}]
    for n in range(100):
        job = jobs.submit(_job(lambda job: None, key=str(n)))
        assert job.done.wait(5)  # and at once room for the next printer: no QueueFull
    jobs.close(timeout=5)


# --- B26: the arguments of the MCP tools ----------------------------------------------------------


@pytest.mark.parametrize(
    ("name", "arguments", "code"),
    [
        ("list_printers", {"discover": "no"}, "invalid_field"),
        ("list_printers", {"status": 0}, "invalid_field"),
        ("list_printers", {"discovery": False}, "unknown_field"),
        ("printer_status", {"printer": "fake-mono", "adress": "x"}, "unknown_field"),
        ("printer_status", {}, "invalid_field"),
        ("list_labels", {"folder": "x"}, "unknown_field"),
        ("describe_label", {"label": "box", "x": 1}, "unknown_field"),
        ("describe_label", {}, "invalid_field"),
        ("job_status", {"job_id": 5}, "invalid_field"),
        ("job_status", {"job_id": "x", "wait": "5"}, "invalid_field"),
        ("cancel_job", {"id": "x"}, "unknown_field"),
        ("cancel_job", {}, "invalid_field"),
    ],
)
def test_mcp_tools_check_their_arguments(server_env, name, arguments, code):
    service = Service(server_env.labels)
    answer = Mcp(service).call({"name": name, "arguments": arguments})
    assert answer["isError"] and answer["structuredContent"]["error"]["code"] == code
    service.close(timeout=1)


def test_mcp_arguments_left_out_or_null(server_env, monkeypatch):
    service = Service(server_env.labels)
    asked = []
    monkeypatch.setattr(service, "printers", lambda *a: asked.append(a[:2]) or [])
    mcp = Mcp(service)
    for arguments in ({}, {"discover": None}, {"discover": False, "status": True}):
        assert not mcp.call({"name": "list_printers", "arguments": arguments})["isError"]
    assert asked == [(True, True), (True, True), (False, True)]
    service.close(timeout=1)


# --- B27: a job waiting for its label file ----------------------------------------------------------


@pytest.mark.parametrize("held_by", ["job", "program"])
def test_a_job_waiting_for_the_label_file_is_canceled_at_once(server_env, held_by):
    service = Service(server_env.labels)
    path = server_env.labels / "box.tavletta"
    job = _job(None)
    outcome = []

    def wait():
        try:
            with service._exclusive(path, job.stop):
                outcome.append("in")
        except service_module.LockStopped:
            outcome.append("stopped")

    with contextlib.ExitStack() as held:
        if held_by == "job":
            held.enter_context(held.enter_context(service._label_lock(path)))
        else:
            held.enter_context(locked(path))
        thread = threading.Thread(target=wait)
        thread.start()
        time.sleep(0.3)
        assert not outcome
        job.stop.set()
        thread.join(2)
        assert outcome == ["stopped"]
    service.close(timeout=1)


def test_canceling_a_waiting_job_frees_its_printer(api, server_env):
    path = server_env.labels / "box.tavletta"
    body = {"label": "box", "host": "a.local"}
    with api.service._label_lock(path) as lock, lock:
        _s, _r, job = call(api.base, "POST", "/api/v1/print", body=body)
        url = "/api/v1/jobs/" + job["id"]
        wait_for(lambda: call(api.base, "GET", url)[2]["state"] == "waiting")
        call(api.base, "DELETE", url)
        wait_for(lambda: call(api.base, "GET", url)[2]["state"] == "canceled", timeout=3)
        # its printer goes on with the next job
        other = dict(body, no_save_counter=True, wait=5)
        assert call(api.base, "POST", "/api/v1/print", body=other)[2]["state"] == "done"


# --- B41: --allow-origin -------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("given", "origin"),
    [
        ("https://app.example", "https://app.example"),
        ("https://App.Example:443/", "https://app.example"),
        ("http://localhost:3000", "http://localhost:3000"),
        ("http://[2001:DB8::1]:80", "http://[2001:db8::1]"),
        ("chrome-extension://abcdef", "chrome-extension://abcdef"),
        ("null", "null"),
    ],
)
def test_allowed_origins_as_browsers_send_them(given, origin):
    args = cli.parser().parse_args(["serve", "--allow-origin", given])
    assert args.allow_origin == [origin]


@pytest.mark.parametrize(
    "given",
    [
        "https://app.example/labels",
        "https://app.example?x",
        "https://app.example#x",
        "https://user@app.example",
        "https://app.example:99999",
        "https://bücher.example",
        "https://*.example",
        "https://",
        "app.example",
        "*",
        "",
    ],
)
def test_an_origin_that_never_matches_stops_the_start(given, capsys):
    with pytest.raises(SystemExit):
        cli.parser().parse_args(["serve", "--allow-origin", given])
    assert "https://app.example" in capsys.readouterr().err


# --- B42: the thread that ends slow connections ---------------------------------------------------


def test_the_reaper_ends_with_the_server(make_server):
    server, base = make_server()
    assert call(base, "GET", "/api/v1/health")[0] == 200
    thread = server.reaper._thread
    assert thread is not None and thread.is_alive()
    server.shutdown()
    server.server_close()
    thread.join(3)
    assert not thread.is_alive()


def test_a_closed_reaper_still_ends_the_connections_it_watches():
    reaper = server_http.Reaper(interval=0.02)
    ours, theirs = socket.socketpair()
    with ours, theirs:
        reaper.watch(ours, 0.2)
        reaper.close()
        ours.settimeout(3)
        assert ours.recv(1) == b""  # cut off at its deadline
        assert reaper.expired(ours)
    wait_for(lambda: reaper._thread is None)


# --- B43: folders linked within the labels folder ---------------------------------------------------


def test_labels_of_linked_folders_are_listed(tmp_path):
    root = tmp_path / "labels"
    label_file(root, "2026/box.tavletta", TextElement(text="x"), printer="vc500w")
    label_file(root, ".old/gone.tavletta", TextElement(text="x"), printer="vc500w")
    label_file(tmp_path, "outside/no.tavletta", TextElement(text="x"), printer="vc500w")
    (root / "current").symlink_to("2026")
    (root / "2026" / "up").symlink_to(root)  # a circle
    (root / "2026" / "self").symlink_to(".")
    (root / "out").symlink_to(tmp_path / "outside")
    (root / "hidden").symlink_to(".old")
    (root / "broken").symlink_to("nowhere")
    labels = LabelsDir(root)
    names = [labels.name_of(p) for p in labels.labels()]
    assert names == ["2026/box.tavletta", "current/box.tavletta"]
    for name in names:
        assert labels.label(name)


def test_folders_linked_to_each_other_are_listed_once_more_at_most(tmp_path):
    """12 folders, each with links to all: over ten thousand ways to them."""
    for n in range(12):
        label_file(tmp_path, "d%02d/x.tavletta" % n, TextElement(text="x"), printer="vc500w")
        for other in range(12):
            (tmp_path / ("d%02d" % n) / ("to%02d" % other)).symlink_to(
                tmp_path / ("d%02d" % other)
            )
    labels = LabelsDir(tmp_path)
    names = [labels.name_of(p) for p in labels.labels()]
    assert {n for n in names if "to" not in n} == {"d%02d/x.tavletta" % n for n in range(12)}
    through = [n for n in names if "to" in n]
    assert through == ["d00/to%02d/x.tavletta" % n for n in range(1, 12)] + ["d01/to00/x.tavletta"]
    # a link found before the folder it leads to: that keeps its own name
    (tmp_path / "two" / "zdir" / "sub").mkdir(parents=True)
    label_file(tmp_path, "two/zdir/x.tavletta", TextElement(text="x"), printer="vc500w")
    label_file(tmp_path, "two/zdir/sub/y.tavletta", TextElement(text="y"), printer="vc500w")
    labels = LabelsDir(tmp_path / "two")
    own = ["zdir/sub/y.tavletta", "zdir/x.tavletta"]
    link = tmp_path / "two" / "alias"
    link.symlink_to(tmp_path / "two" / "zdir")  # next to it
    listed = [labels.name_of(p) for p in labels.labels()]
    assert listed == ["alias/sub/y.tavletta", "alias/x.tavletta", *own]
    link.unlink()
    (tmp_path / "two" / "0link").symlink_to(tmp_path / "two" / "zdir" / "sub")  # above it
    assert [labels.name_of(p) for p in labels.labels()] == ["0link/y.tavletta", *own]


def test_the_folders_looked_into_are_limited(tmp_path, monkeypatch):
    from tavletta.server import paths

    monkeypatch.setattr(paths, "MAX_FOLDERS", 3)
    for n in range(5):
        label_file(tmp_path, "d%d/x.tavletta" % n, TextElement(text="x"), printer="vc500w")
    assert len(list(LabelsDir(tmp_path).labels())) == 2  # the folder itself and two below


# --- B46: --max-body and the memory limit -----------------------------------------------------------


@pytest.mark.parametrize(
    ("megabytes", "limit", "warned"),
    [(4, 2**30, False), (64, 2**30, True), (64, 8 * 2**30, False), (64, None, False)],
)
def test_a_body_too_large_for_the_memory_limit_is_warned_about(
    monkeypatch, caplog, megabytes, limit, warned
):
    monkeypatch.setattr(server_main, "memory_limit", lambda: limit)
    args = SimpleNamespace(max_body=megabytes, trusted_proxy=[])
    server_main._warn(args, None, None)
    assert ("--max-body" in caplog.text) is warned


def test_the_memory_limit_of_the_control_group(tmp_path):
    group = tmp_path / "sys" / "a.slice" / "b.service"
    group.mkdir(parents=True)
    own = write(tmp_path / "cgroup", "0::/a.slice/b.service\n")
    root = tmp_path / "sys"
    assert server_main.memory_limit(own, root) is None  # no such file: not limited
    write(group / "memory.max", "max\n")
    assert server_main.memory_limit(own, root) is None
    write(root / "a.slice" / "memory.max", "2000\n")
    assert server_main.memory_limit(own, root) == 2000  # a folder above limits it too
    write(group / "memory.max", "1000\n")
    assert server_main.memory_limit(own, root) == 1000
    write(own, "0::/\n")
    write(root / "memory.max", "500\n")
    assert server_main.memory_limit(own, root) == 500  # a container
    assert server_main.memory_limit(tmp_path / "none", root) is None


# --- B15: USB printers with the unit and the container ------------------------------------------------


def test_usb_with_the_unit_and_the_container():
    guide = (ROOT / "site/docs/server-install.md").read_text(encoding="utf-8")
    for line in (
        "PrivateDevices=no",
        "DeviceAllow=char-usb rw",
        "DeviceAllow=char-ttyACM rw",
        "DeviceAllow=char-ttyUSB rw",  # a printer on a USB serial adapter
        "SupplementaryGroups=lp dialout",
    ):
        assert line in guide, line
    assert "server-install/#usb" in (ROOT / "packaging/systemd/tavletta-server.service").read_text(
        encoding="utf-8"
    )
    host = (ROOT / "packaging/docker/compose.host.yaml").read_text(encoding="utf-8")
    # numbers of the host: a name is looked up in the image
    assert '"${TAVLETTA_LP_GID:-7}"' in host and '"${TAVLETTA_DIALOUT_GID:-20}"' in host
    assert "/dev/ttyACM0" in host

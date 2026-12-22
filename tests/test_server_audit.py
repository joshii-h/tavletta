"""The audit of 1.1.2, the print server's part: a test for each finding
(the renderer's are in test_design_render.py)."""

from __future__ import annotations

import contextlib
import http.client
import json
import socket
import time
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import urlsplit

import pytest
from test_server import TOKEN, call, label_file
from test_server_config import write

from tavletta.model import Label, TextElement
from tavletta.server import http as server_http
from tavletta.server.config import load_printers
from tavletta.server.paths import LabelsDir
from tavletta.server.service import (
    Service,
    host_allowed,
    host_name,
    pattern_problem,
    queue_key,
    with_address,
)

ROOT = Path(__file__).resolve().parent.parent
BY_ID = "/dev/serial/by-id/usb-NIIMBOT_B1_G123-if00"


@pytest.fixture
def api(make_server):
    server, base = make_server()
    return SimpleNamespace(server=server, base=base, service=server.service)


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


def test_one_queue_for_each_printer():
    assert queue_key("2001:db8::5") == queue_key("[2001:DB8:0::5]")
    assert queue_key("ipp://[2001:db8::5]/x") == queue_key("ipp://[2001:db8::5]:631/x")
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
    label = Label.load(path)
    label.data_file, label.data_sheet = str(server_env.labels / "names.csv"), "Sheet1"
    label.save(path)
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


def test_folders_linked_to_each_other_are_walked_within_a_limit(tmp_path, monkeypatch):
    from tavletta.server import paths

    monkeypatch.setattr(paths, "MAX_FOLDERS", 50)
    for n in range(8):
        (tmp_path / str(n)).mkdir()
        for other in range(8):
            (tmp_path / str(n) / ("to%d" % other)).symlink_to(tmp_path / str(other))
    start = time.monotonic()
    assert list(LabelsDir(tmp_path).labels()) == []
    assert time.monotonic() - start < 2

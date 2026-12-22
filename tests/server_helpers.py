"""What the tests of the print server share: requests to the server that
conftest's make_server starts, label files, printers.toml and tokens.toml."""

from __future__ import annotations

import http.client
import json
import time
from pathlib import Path
from urllib.parse import urlsplit

from tavletta.model import Label
from tavletta.server import config as cfg
from tavletta.storage import save_label

JSON = {"Content-Type": "application/json"}
TOKEN = "s3cret-token-for-tests"
ASK = {"X-Tavletta-Request": "1"}  # without a token, asking printers needs it


def call(base, method, path, body=None, headers=None, token=None, raw=None):
    """(status, headers, JSON or bytes) of one request."""
    url = urlsplit(base)
    connection = http.client.HTTPConnection(url.hostname, url.port, timeout=20)
    headers = dict(headers or {})
    if token:
        headers["Authorization"] = "Bearer " + token
    data = raw
    if body is not None:
        data = json.dumps(body).encode()
        headers.setdefault("Content-Type", "application/json")
    connection.request(method, path, body=data, headers=headers)
    response = connection.getresponse()
    payload = response.read()
    connection.close()
    kind = response.getheader("Content-Type", "")
    parsed = json.loads(payload) if kind.startswith("application/json") else payload
    return response.status, response, parsed


def label_file(labels: Path, name: str, *elements, **fields) -> Path:
    fields.setdefault("printer", "fake-mono")
    fields.setdefault("tape_mm", 12)
    path = labels / name
    path.parent.mkdir(parents=True, exist_ok=True)
    save_label(Label(elements=list(elements), **fields), path)
    return path


def wait_for(condition, timeout=10.0):
    deadline = time.monotonic() + timeout
    while not condition():
        assert time.monotonic() < deadline, "timed out"
        time.sleep(0.01)


def content(*elements, **fields):
    fields.setdefault("printer", "fake-mono")
    fields.setdefault("tape_mm", 12)
    return Label(elements=list(elements), **fields).to_dict()


PRINTERS = """
[printers.lager]
backend = "fake-mono"
host = "lager.local"
description = "Warehouse"
location = "Gate 2"
media = "12 mm tape"
default = true
max_copies = 3
mode = "standard"
safe_mm = 2.0
data_format = "jpeg"

[printers.office]
backend = "fake-mono"
host = "office.local"
"""


def write(path, text):
    path.write_text(text, encoding="utf-8")
    return path


def tokens_text(**entries):
    """entries: name -> (token, role, extra lines)."""
    parts = []
    for name, (token, role, extra) in entries.items():
        parts.append(
            '[tokens.%s]\nhash = "%s"\nrole = "%s"\n%s\n'
            % (name, cfg.hash_token(token), role, extra)
        )
    return "\n".join(parts)


TOKENS = {
    "viewer": ("tav_viewer-token-0123456789", "preview", ""),
    "terminal": ("tav_terminal-token-0123456789", "print", 'printers = ["lager"]'),
    "other": ("tav_other-token-0123456789", "print", ""),
    "boss": ("tav_boss-token-0123456789", "admin", ""),
}


def token(name):
    return TOKENS[name][0]


ACCEPT = {"Accept": "application/json, text/event-stream"}


def request(method, params=None, ident=1):
    message = {"jsonrpc": "2.0", "id": ident, "method": method}
    if params is not None:
        message["params"] = params
    return message


def post(base, message, token=None, headers=None):
    """An MCP message over HTTP (call())."""
    return call(base, "POST", "/mcp", message, dict(ACCEPT, **(headers or {})), token)

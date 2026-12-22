"""The layers: the core, the backends, the command line and the server work
without the window (tavletta.ui, tavletta.app) and without GTK."""

from __future__ import annotations

import ast
import subprocess
import sys
from collections.abc import Iterator
from pathlib import Path

PACKAGE = Path(__file__).parent.parent / "tavletta"
WINDOW = ("tavletta.ui", "tavletta.app")
TOOLKIT = ("Gtk", "Gdk", "Gsk", "Adw")


def imported(source: str) -> Iterator[str]:
    """Every module or name imported anywhere in the source, by its full
    name, also inside functions and for type checking."""
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Import):
            yield from (name.name for name in node.names)
        elif isinstance(node, ast.ImportFrom):
            assert not node.level, "relative import"  # the package has none
            yield from ("%s.%s" % (node.module, name.name) for name in node.names)


def above(name: str) -> bool:
    """Whether an imported name belongs to the window or its toolkit."""
    window = any(name == module or name.startswith(module + ".") for module in WINDOW)
    return window or name.removeprefix("gi.repository.") in TOOLKIT


def test_nothing_below_the_window_imports_it():
    found = {
        (str(path.relative_to(PACKAGE)), name)
        for path in PACKAGE.rglob("*.py")
        if path.parent.name != "ui" and path.name != "app.py"
        for name in imported(path.read_text(encoding="utf-8"))
        if above(name)
    }
    # `tavletta` without a subcommand opens the window: imported only then
    assert found == {("cli.py", "tavletta.app.main")}


def test_the_document_knows_no_toolkit():
    """The label being edited is tested without a window (test_document.py)."""
    source = (PACKAGE / "ui" / "document.py").read_text(encoding="utf-8")
    assert [name for name in imported(source) if above(name)] == []


def test_the_server_runs_without_gtk():
    """gi itself is needed: Pango and PangoCairo set the text, GLib and Gio
    know the folders and find printers. The Docker image has no GTK."""
    code = (
        "import sys, tavletta.server.main, tavletta.server.http\n"
        "print(*(name for name in sys.modules if name.startswith(('gi.repository.', 'tavletta.'))))"
    )
    run = subprocess.run(
        [sys.executable, "-c", code],
        cwd=PACKAGE.parent,
        capture_output=True,
        text=True,
        check=True,
    )
    loaded = run.stdout.split()
    assert "tavletta.server.service" in loaded and "gi.repository.Pango" in loaded
    assert [name for name in loaded if above(name)] == []


def test_nothing_uses_imagemath():
    """The dependency audit ignores a crash in Pillow's ImageMath because
    Tavletta does not use it."""
    found = [
        str(path.relative_to(PACKAGE))
        for path in PACKAGE.rglob("*.py")
        if "ImageMath" in path.read_text(encoding="utf-8")
    ]
    assert not found, (
        "PIL.ImageMath is used, but tools/audit.sh ignores its vulnerability "
        "GHSA-rr9w-vmjp-9cg9 (CVE-2026-137940) because it is not: do without it, or "
        "remove that exception"
    )

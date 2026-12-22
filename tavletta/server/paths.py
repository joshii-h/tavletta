"""The labels folder: the only place the server reads label and data files.

A name from a request is a path relative to the folder ("shelf/box.tavletta").
It is refused unless it stays inside the folder: no absolute path, no "..",
no hidden file or folder (".ssh"), no NUL, and after following symbolic
links the file must still lie inside the folder (os.path.realpath), so a
link to /etc/passwd placed in the folder is refused too. Label files end
in .tavletta, data files are tables (storage.TABLE_SUFFIXES).
"""

from __future__ import annotations

import contextlib
import os
import re
import stat
from collections import deque
from collections.abc import Iterator
from pathlib import Path, PurePosixPath

from tavletta.i18n import _
from tavletta.server.errors import ApiError, invalid_field, not_found
from tavletta.storage import TABLE_SUFFIXES

LABEL_SUFFIX = ".tavletta"
MAX_NAME = 1024  # characters of a name in a request
MAX_DEPTH = 8  # folders below the labels folder that are listed
MAX_LISTED = 10_000  # files listed at most
MAX_FOLDERS = 10_000  # folders looked into for them at most
# the name of a label uploaded (PUT /labels/{name}): one file in the folder
# itself, letters (of any script), digits, spaces and . _ - ( ) + , ; not
# starting with a dot or a space, not ending with one
MAX_FILE_NAME = 255  # bytes, in most file systems
DEVICE = re.compile(r"(?i)(con|prn|aux|nul|com\d|lpt\d)(\..*)?\Z")
NEW_NAME = re.compile(r"[^\W_](?:[\w .()+,-]{0,98}[\w)])?\Z")


class LabelsDir:
    def __init__(self, root: str | Path):
        self.root = Path(os.path.realpath(root))

    def label(self, name: object) -> Path:
        """The label file `name` (".tavletta" may be left out); 404 if
        there is none, 400 for a name that leaves the folder."""
        if isinstance(name, str) and not name.endswith(LABEL_SUFFIX):
            name += LABEL_SUFFIX
        path = self._inside(name, "label", (LABEL_SUFFIX,))
        if path is None:
            raise not_found("label_not_found", _("No such label: %s") % name)
        return path

    def new_label(self, name: object) -> Path:
        """Where a label uploaded under `name` goes (".tavletta" may be left
        out): a file in the folder itself, with a name that is safe in any
        file system and shell. 400 for any other name; the file may exist."""
        if not isinstance(name, str) or len(name) > MAX_NAME:
            raise invalid_field("name")
        stem = name[: -len(LABEL_SUFFIX)] if name.endswith(LABEL_SUFFIX) else name
        # as given (GET and DELETE find it by the same name), within the 255
        # bytes of a file name, no name Windows keeps for devices
        too_long = len((stem + LABEL_SUFFIX).encode()) > MAX_FILE_NAME
        if not NEW_NAME.match(stem) or too_long or DEVICE.match(stem):
            raise invalid_field("name")
        return self.root / (stem + LABEL_SUFFIX)

    def data(self, name: object) -> Path:
        """The data file `name`, a table in the folder."""
        path = self._inside(name, "data_file", TABLE_SUFFIXES)
        if path is None:
            raise ApiError(404, "data_not_found", _("No such data file: %s") % name)
        return path

    def contains(self, path: str | Path) -> bool:
        """Whether a file lies in the folder, also after following links,
        and in no hidden folder."""
        real = Path(os.path.realpath(path))
        if not real.is_relative_to(self.root) or real == self.root:
            return False
        return not any(part.startswith(".") for part in real.relative_to(self.root).parts)

    def name_of(self, path: str | Path) -> str:
        """The name of a file in the folder, as the API shows it. A link in
        the folder keeps its own name; only a path written another way (a
        label's data file, through a link to the folder or with "..") is
        followed to the file."""
        path = Path(path).absolute()
        if ".." in path.parts or not path.is_relative_to(self.root):
            path = Path(os.path.realpath(path))
        return path.relative_to(self.root).as_posix()

    def _inside(self, name: object, field: str, suffixes: tuple[str, ...]) -> Path | None:
        relative = _relative(name, field)
        if relative.suffix.lower() not in suffixes:
            raise invalid_field(field)
        path = self.root / relative
        if not self.contains(path):  # a link out of the folder: as if not there
            return None
        try:
            regular = stat.S_ISREG(os.stat(path).st_mode)
        except OSError:
            return None
        return path if regular else None

    def labels(self) -> Iterator[Path]:
        """The label files in the folder and its subfolders, sorted by name;
        hidden ones and links that lead out of the folder are left out.
        Folders linked within the folder are looked into, as label() finds
        their files too, each once besides its own name: folders full of
        links to each other would be found by more ways than can be walked."""
        found: list[Path] = []
        for folder in self._folders():
            with contextlib.suppress(OSError):  # gone, or not for this user
                found += (path for path in sorted(folder.iterdir()) if self._listed(path))
            if len(found) >= MAX_LISTED:
                break
        yield from sorted(found[:MAX_LISTED], key=self.name_of)

    def _folders(self) -> Iterator[Path]:
        """The folder and those below it, the upper ones first: each by its
        own name and, if links lead to it, by the shortest way through one,
        but not again below itself."""
        # each with the real folders on the way to it, itself the last
        first: tuple[Path, tuple[str, ...]] = (self.root, (str(self.root),))
        waiting = deque([first])
        linked: set[str] = set()  # real folders found through a link
        for _n in range(MAX_FOLDERS):
            if not waiting:
                return
            folder, way = waiting.popleft()
            yield folder
            if len(way) > MAX_DEPTH:
                continue
            with contextlib.suppress(OSError):
                for path in sorted(p for p in folder.iterdir() if self._enters(p)):
                    real = os.path.realpath(path)
                    through = real != str(path)  # a link, or below one
                    if real in way or (through and real in linked):
                        continue
                    if through:
                        linked.add(real)
                    waiting.append((path, (*way, real)))

    def _enters(self, path: Path) -> bool:
        return not path.name.startswith(".") and path.is_dir() and self.contains(path)

    def _listed(self, path: Path) -> bool:
        name = path.name
        labels = name.endswith(LABEL_SUFFIX) and not name.startswith(".")
        return labels and self.contains(path) and not path.is_dir()


def _relative(name: object, field: str) -> PurePosixPath:
    if not isinstance(name, str) or not name or len(name) > MAX_NAME or "\x00" in name:
        raise invalid_field(field)
    if "\\" in name:  # no Windows paths, nothing a check could miss
        raise invalid_field(field)
    relative = PurePosixPath(name)
    if relative.is_absolute() or any(
        part in ("..", ".") or part.startswith(".") for part in relative.parts
    ):
        raise invalid_field(field)
    return relative

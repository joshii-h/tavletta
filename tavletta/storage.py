"""Label files on the disk: loading, saving and locking them, and the data
file a label names. What is in them: tavletta.model."""

from __future__ import annotations

import contextlib
import errno
import fcntl
import json
import os
import secrets
import stat
import time
from collections.abc import Callable, Iterator
from pathlib import Path

from tavletta.model import FORMAT_VERSION, MAX_COUNTER, Label, LabelError, read_file

# --- labels -------------------------------------------------------------------


def load_label(path: str | Path) -> Label:
    """OSError if the file cannot be read, LabelError for its content."""
    raw = read_file(path)
    try:
        data = json.loads(raw.decode("utf-8"))
    except (ValueError, RecursionError) as e:  # no JSON, not UTF-8, absurdly nested
        raise LabelError("not_label", str(e) or type(e).__name__) from e
    label = Label.from_dict(data)
    label.data_file = resolved_data_path(label.data_file, Path(path).parent)
    return label


def save_label(label: Label, path: str | Path) -> None:
    path = Path(path)
    data = label.to_dict()
    data["data_file"] = stored_data_path(label.data_file, path.parent)
    write_file(path, json.dumps(data, indent=1, ensure_ascii=False).encode())


def store_counter(path: str | Path, counter_next: int) -> None:
    """Write a new counter_next into a saved label and change nothing else
    (the command line prints with overrides that must not be saved)."""
    data = json.loads(read_file(path).decode("utf-8"))
    if not isinstance(data, dict):
        raise LabelError("not_label", "not a Tavletta file")
    data["counter_next"] = min(max(counter_next, 0), MAX_COUNTER)
    features = data.get("features")
    features = list(features) if isinstance(features, list) else []
    if "variables" not in features:  # see FEATURES
        data["features"] = features + ["variables"]
    version = data.get("version", 1)
    if not isinstance(version, int) or isinstance(version, bool) or version < FORMAT_VERSION:
        data["version"] = FORMAT_VERSION
    write_file(path, json.dumps(data, indent=1, ensure_ascii=False).encode())


def saved_counter(path: str | Path) -> int | None:
    """counter_next as saved in the file; None if it cannot be read."""
    try:
        data = json.loads(read_file(path).decode("utf-8"))
    except (OSError, ValueError, RecursionError):
        return None
    value = data.get("counter_next", 1) if isinstance(data, dict) else None
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    return min(max(value, 0), MAX_COUNTER)


# --- the link to a data file --------------------------------------------------


def stored_data_path(data_file: str, directory: Path) -> str:
    """How a label file in `directory` refers to the data file: relative if
    the data file lies in that directory or below (both can be moved or
    shared together), else absolute."""
    if not data_file:
        return ""
    target = Path(data_file).absolute()
    if target.is_relative_to(directory.absolute()):
        return target.relative_to(directory.absolute()).as_posix()
    return str(target)


# what a data file is called; a label names one of these or is asked about
TABLE_SUFFIXES = (".csv", ".tsv", ".txt", ".ods", ".xlsx")


def data_inside(data_file: str, label_file: Path | None) -> bool:
    """May the data file be read without asking when the label is opened?
    Only a table (by its suffix) in the label file's folder or below, also
    after following links, and not in a hidden folder: a label from
    elsewhere could name any file ("../../.ssh/id_rsa", "/etc/passwd", a
    link to them) and show its lines as rows."""
    if not data_file or label_file is None:
        return False
    folder = label_file.absolute().parent.resolve()
    target = Path(data_file).resolve()
    if not target.is_relative_to(folder) or target.suffix.lower() not in TABLE_SUFFIXES:
        return False
    return not any(part.startswith(".") for part in target.relative_to(folder).parts)


def resolved_data_path(data_file: str, directory: Path) -> str:
    """The absolute path of a data file named in a label file in `directory`."""
    if not data_file:
        return ""
    return os.path.normpath(directory.absolute() / data_file)


# --- files ------------------------------------------------------------------


def write_file(path: str | Path, data: bytes) -> None:
    """Replace the file at `path` with `data` in one step: a crash leaves the
    old or the new file, never half of one.

    - A symbolic link stays a link: the file it points to is replaced.
    - The file keeps its permissions and, where allowed, its owner and group.
    - The temporary file next to it has a random name and is created
      exclusively (O_EXCL, O_NOFOLLOW): a link planted under a predictable
      name cannot redirect the write, and the window and the command line
      writing the same label at once do not share one temporary file.
    - File and directory are flushed to the disk before and after the rename.

    Flatpak: a file opened through the document portal lives on its FUSE
    file system (/run/user/…/doc/). The portal handles the rename of a file
    within its directory, but only that file is exported, not its folder;
    should a portal version refuse the temporary file, saving fails with an
    error and the label stays unchanged. Not testable outside the sandbox.
    """
    target = Path(os.path.realpath(path))
    try:
        old: os.stat_result | None = os.stat(target)
    except FileNotFoundError:
        old = None
    if old and not os.access(target, os.W_OK):  # replacing would get round it
        raise PermissionError(errno.EACCES, os.strerror(errno.EACCES), str(path))
    fd, tmp = create_temporary(target, 0o600 if old else 0o666)  # new: the umask applies
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
            f.flush()
            if old:
                _keep_owner_and_mode(f.fileno(), old)
            with contextlib.suppress(OSError):  # EINVAL/ENOTSUP: no fsync there
                os.fsync(f.fileno())
        os.replace(tmp, target)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        raise
    _sync_directory(target.parent)


def writable(path: str | Path) -> bool:
    """Whether write_file(path) can work: it refuses a file without write
    permission, and makes the new file in the folder, so both have to be
    writable. Owner, mode and fsync are best effort, not needed."""
    target = os.path.realpath(path)
    if os.path.exists(target) and not os.access(target, os.W_OK):
        return False
    return os.access(os.path.dirname(target), os.W_OK | os.X_OK)


def create_temporary(target: Path, mode: int) -> tuple[int, str]:
    """A new file next to target, open for writing, under a name no other
    program uses, and its path: to be renamed to target."""
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
    for _attempt in range(100):
        tmp = str(target.with_name(".%s.%s.tmp" % (target.name, secrets.token_hex(6))))
        try:
            return os.open(tmp, flags, mode), tmp
        except FileExistsError:  # pragma: no cover - 48 random bits
            continue
    raise FileExistsError("no free temporary name next to %s" % target.name)  # pragma: no cover


def _keep_owner_and_mode(fd: int, old: os.stat_result) -> None:
    if (old.st_uid, old.st_gid) != (os.getuid(), os.getgid()):
        # only root may give a file away; a group of one's own works for all
        with contextlib.suppress(OSError):
            os.fchown(fd, old.st_uid, old.st_gid)
        with contextlib.suppress(OSError):
            os.fchown(fd, -1, old.st_gid)
    # best effort: on vfat/NTFS mounts (fixed owner and mode) changing them
    # fails, and the file gets the mount's mode anyway, like a new file
    with contextlib.suppress(OSError):
        os.fchmod(fd, stat.S_IMODE(old.st_mode))


def _sync_directory(directory: Path) -> None:
    """The rename itself on the disk; not every file system can do this."""
    with contextlib.suppress(OSError):
        fd = os.open(directory, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
        try:
            os.fsync(fd)
        finally:
            os.close(fd)


@contextlib.contextmanager
def locked(
    path: str | Path,
    waiting: Callable[[], None] | None = None,
    timeout: float = 60.0,
    stopped: Callable[[], bool] | None = None,
) -> Iterator[None]:
    """Hold an exclusive lock (flock) on the label file: two command line
    prints of the same label run one after the other, so no counter value
    is printed twice. write_file() replaces the file, a waiting process
    would then hold a lock on the old one: it checks that the locked file
    is still the one at `path`, else it locks the new one. Without a lock
    (no such file, a file system without flock) it goes on unlocked.

    waiting() is called once if another process holds the lock; after
    `timeout` seconds LockTimeout is raised, LockStopped as soon as
    stopped() is true meanwhile. The file is opened for
    writing where allowed (flock over NFS needs that), else for reading.
    Anything but a regular file (a FIFO would block the open) is not
    opened here: the load that follows refuses it."""
    target = os.path.realpath(path)
    deadline = time.monotonic() + timeout
    while True:
        fd = _open_for_lock(target)
        if fd is None:
            yield  # the load that follows says what is wrong
            return
        try:
            _lock(fd, waiting, deadline, stopped)
            waiting = None
            if _same_inode(fd, target):
                break
        except (LockTimeout, LockStopped):
            os.close(fd)
            raise
        except OSError:  # no flock on this file system
            os.close(fd)
            yield
            return
        os.close(fd)  # replaced meanwhile: lock the new file
    try:
        yield
    finally:
        os.close(fd)  # closing releases the lock


class LockTimeout(OSError):
    """Another process held the label file longer than the timeout."""


class LockStopped(Exception):
    """Told to stop waiting for the label file (a canceled print job)."""


def _open_for_lock(target: str) -> int | None:
    try:
        if not stat.S_ISREG(os.stat(target).st_mode):
            return None
    except OSError:
        return None
    for flags in (os.O_RDWR, os.O_RDONLY):
        try:
            return os.open(target, flags | os.O_NONBLOCK | getattr(os, "O_NOFOLLOW", 0))
        except OSError as e:
            if isinstance(e, PermissionError) or e.errno == errno.EROFS:
                continue  # not for writing: for reading then
            return None
    return None


def _lock(
    fd: int,
    waiting: Callable[[], None] | None,
    deadline: float,
    stopped: Callable[[], bool] | None,
) -> None:
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return
    except BlockingIOError:
        if waiting:
            waiting()
    while True:  # poll: flock itself has no timeout
        if stopped and stopped():
            raise LockStopped
        time.sleep(0.1)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return
        except BlockingIOError:
            if time.monotonic() >= deadline:
                raise LockTimeout(errno.EWOULDBLOCK, "label file locked") from None


def _same_inode(fd: int, path: str) -> bool:
    try:
        now = os.stat(path)
    except OSError:
        return False
    mine = os.fstat(fd)
    return (mine.st_dev, mine.st_ino) == (now.st_dev, now.st_ino)

"""Label files on the disk: replaced in one step without following planted
links or losing permissions, read with a size limit, locked while printing."""

from __future__ import annotations

import base64
import fcntl
import json
import os
import stat

import pytest
from conftest import read_only

from tavletta import model, storage
from tavletta.model import (
    FORMAT_VERSION,
    CodeElement,
    ImageElement,
    Label,
    LabelError,
    PageElement,
    TextElement,
)
from tavletta.storage import load_label, save_label, saved_counter, store_counter


def test_save_through_a_symbolic_link_replaces_the_file_it_points_to(tmp_path):
    real = tmp_path / "real"
    real.mkdir()
    (real / "a.tavletta").write_text("{}")
    link = tmp_path / "link.tavletta"
    link.symlink_to(real / "a.tavletta")
    save_label(Label(tape_mm=12), link)
    assert link.is_symlink()
    assert load_label(real / "a.tavletta").tape_mm == 12
    store_counter(link, 9)
    assert link.is_symlink() and load_label(real / "a.tavletta").counter_next == 9
    assert sorted(p.name for p in real.iterdir()) == ["a.tavletta"]


def test_save_keeps_the_permissions(tmp_path):
    path = tmp_path / "a.tavletta"
    save_label(Label(), path)
    path.chmod(0o600)
    save_label(Label(tape_mm=12), path)
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    path.chmod(0o640)
    store_counter(path, 3)
    assert stat.S_IMODE(path.stat().st_mode) == 0o640


def test_a_new_file_gets_the_usual_permissions(tmp_path):
    old = os.umask(0o022)
    try:
        save_label(Label(), tmp_path / "new.tavletta")
    finally:
        os.umask(old)
    assert stat.S_IMODE((tmp_path / "new.tavletta").stat().st_mode) == 0o644


def test_the_owner_is_kept_where_allowed(tmp_path, monkeypatch):
    path = tmp_path / "a.tavletta"
    save_label(Label(), path)
    calls = []
    monkeypatch.setattr(storage.os, "getuid", lambda: os.stat(path).st_uid + 1)  # someone else's
    monkeypatch.setattr(storage.os, "fchown", lambda fd, uid, gid: calls.append((uid, gid)))
    save_label(Label(tape_mm=12), path)
    owner = os.stat(path)
    assert calls[0] == (owner.st_uid, owner.st_gid)


def test_a_planted_link_at_a_temporary_name_is_not_followed(tmp_path, monkeypatch):
    victim = tmp_path / "victim.txt"
    victim.write_text("precious")
    path = tmp_path / "a.tavletta"
    save_label(Label(), path)
    (tmp_path / "a.tavletta.tmp").symlink_to(victim)  # the name earlier versions used
    save_label(Label(tape_mm=12), path)
    store_counter(path, 5)
    assert victim.read_text() == "precious"
    assert load_label(path).counter_next == 5
    # even a link at the random name itself is not followed: a new name is drawn
    names = iter(["planted", "fresh"])
    monkeypatch.setattr(storage.secrets, "token_hex", lambda _n: next(names))
    (tmp_path / ".a.tavletta.planted.tmp").symlink_to(victim)
    save_label(Label(tape_mm=25), path)
    assert victim.read_text() == "precious"
    assert load_label(path).tape_mm == 25


def test_the_names_scripts_use_on_the_label(tmp_path):
    path = tmp_path / "a.tavletta"
    label = Label(counter_next=5, data_file=str(tmp_path / "rows.csv"))
    label.save(path)
    assert Label.load(path) == load_label(path) == label
    Label.store_counter(path, 7)
    assert Label.saved_counter(path) == saved_counter(path) == 7


def test_store_counter_clamps_and_marks_the_version(tmp_path):
    path = tmp_path / "a.tavletta"
    save_label(Label(), path)
    store_counter(path, model.MAX_COUNTER + 10)
    data = json.loads(path.read_text())
    assert data["counter_next"] == model.MAX_COUNTER and data["version"] == 2
    assert saved_counter(path) == model.MAX_COUNTER
    assert saved_counter(tmp_path / "missing") is None
    path.write_text('{"counter_next": "x"}')
    assert saved_counter(path) is None
    path.write_text("[]")
    assert saved_counter(path) is None
    with pytest.raises(LabelError):
        store_counter(path, 1)


@pytest.mark.parametrize(
    "label",
    [
        Label(elements=[TextElement(text="{=date}")]),
        Label(elements=[CodeElement(data="x{=uuid}")]),
        Label(counter_next=4),
        Label(counter_step=2),
    ],
)
def test_variables_and_counters_need_format_2(label):
    """An older Tavletta refuses such a file instead of printing "{=date}"."""
    assert label.to_dict()["version"] == 2 == FORMAT_VERSION
    assert Label.from_dict(label.to_dict()) == label


def test_reading_stops_at_the_size_limit(tmp_path, monkeypatch):
    monkeypatch.setattr(model, "MAX_FILE_BYTES", 10)
    path = tmp_path / "big.tavletta"
    path.write_text("x" * 11)
    with pytest.raises(LabelError) as e:
        load_label(path)
    assert e.value.code == "damaged"


@pytest.mark.parametrize("element", [ImageElement, PageElement])
def test_a_file_to_embed_is_read_within_its_limit(tmp_path, monkeypatch, element):
    """Embedded in base64 it takes 4/3: no larger than a label file can
    hold and open again; and only a regular file, checked as opened."""
    assert model.MAX_EMBEDDED_BYTES * 4 // 3 < model.MAX_FILE_BYTES
    path = tmp_path / "file.png"
    path.write_bytes(b"x" * 11)
    monkeypatch.setattr(model, "MAX_EMBEDDED_BYTES", 11)
    assert base64.b64decode(element.from_file(path).data) == b"x" * 11
    monkeypatch.setattr(model, "MAX_EMBEDDED_BYTES", 10)
    with pytest.raises(LabelError) as info:
        element.from_file(path)
    assert info.value.code == "damaged"
    fifo = tmp_path / "fifo"
    os.mkfifo(fifo)  # nobody writes: an open that waits would hang
    with pytest.raises(LabelError) as info:
        element.from_file(fifo)
    assert info.value.code == "not_label"


def test_a_data_file_is_checked_as_opened(tmp_path, monkeypatch):
    """Not by its name before opening it: swapped for a FIFO in between,
    the read would block."""
    from tavletta import readfile
    from tavletta.merge import MergeError, read_book

    fifo = tmp_path / "rows.csv"
    os.mkfifo(fifo)
    with pytest.raises(MergeError) as info:
        read_book(fifo)
    assert info.value.code == "not_table"
    opened = []
    real = readfile.os.open
    monkeypatch.setattr(readfile.os, "open", lambda *a: opened.append(a) or real(*a))
    with pytest.raises(MergeError):
        read_book(fifo)
    assert opened and opened[0][1] & os.O_NONBLOCK


@pytest.mark.parametrize("special", ["/dev/zero", "fifo", "dir"])
def test_only_regular_files_are_read(tmp_path, special):
    if special == "fifo":
        special = tmp_path / "fifo"
        os.mkfifo(special)  # nobody writes: an open that waits would hang
    elif special == "dir":
        special = tmp_path
    try:
        load_label(special)
    except LabelError as e:
        assert e.code == "not_label"
    except IsADirectoryError:
        assert special == tmp_path
    else:
        raise AssertionError("read %s" % special)
    with storage.locked(special):  # nothing to lock
        pass


def test_a_lock_on_the_label_file(tmp_path):
    path = tmp_path / "a.tavletta"
    save_label(Label(), path)
    with storage.locked(path):
        fd = os.open(path, os.O_RDONLY)
        try:
            with pytest.raises(BlockingIOError):  # another process has to wait
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        finally:
            os.close(fd)
        store_counter(path, 2)  # replaces the file under the lock
    with storage.locked(tmp_path / "missing"):  # nothing to lock: goes on
        pass


def test_a_waiting_lock_follows_the_replaced_file(tmp_path, monkeypatch):
    path = tmp_path / "a.tavletta"
    save_label(Label(), path)
    real_flock = fcntl.flock
    calls = []

    def flock(fd, operation):
        calls.append(fd)
        real_flock(fd, operation)
        if len(calls) == 1:  # meanwhile another process saved the label
            save_label(Label(tape_mm=12), path)

    monkeypatch.setattr(storage.fcntl, "flock", flock)
    with storage.locked(path):
        pass
    assert len(calls) == 2  # locked again, the new file


def _opened_for_lock(monkeypatch) -> list[tuple[int, tuple[int, int]]]:
    """The descriptors locked() opens, each with its file (device, inode)."""
    opened = []
    real = storage._open_for_lock

    def recording(target):
        fd = real(target)
        if fd is not None:
            info = os.fstat(fd)
            opened.append((fd, (info.st_dev, info.st_ino)))
        return fd

    monkeypatch.setattr(storage, "_open_for_lock", recording)
    return opened


def _still_open(fd: int, file: tuple[int, int]) -> bool:
    """Whether the descriptor still refers to that file (a closed number
    may have been given to another file meanwhile)."""
    try:
        info = os.fstat(fd)
    except OSError:
        return False
    return (info.st_dev, info.st_ino) == file


def test_without_flock_it_goes_on(tmp_path, monkeypatch):
    path = tmp_path / "a.tavletta"
    save_label(Label(), path)
    tried, inside = [], []

    def unsupported(*args):
        tried.append(args[1])
        raise OSError("not supported")

    monkeypatch.setattr(storage.fcntl, "flock", unsupported)
    opened = _opened_for_lock(monkeypatch)
    with storage.locked(path):
        inside.extend(_still_open(*each) for each in opened)
    assert tried and len(opened) == 1 and inside == [False]  # went on unlocked, closed at once


def test_a_read_only_file_is_not_replaced(tmp_path):
    path = tmp_path / "a.tavletta"
    save_label(Label(), path)
    with read_only(path):
        assert not storage.writable(path)
        with pytest.raises(PermissionError):
            save_label(Label(tape_mm=12), path)
    assert load_label(path).tape_mm == 50
    assert storage.writable(path) and storage.writable(tmp_path / "new.tavletta")


def test_a_lock_on_a_file_removed_meanwhile(tmp_path, monkeypatch):
    path = tmp_path / "a.tavletta"
    save_label(Label(), path)
    real_flock = fcntl.flock

    def flock(fd, operation):
        real_flock(fd, operation)
        if path.exists():
            path.unlink()  # gone after the lock: try again, then go on without

    locks = []

    def counting(fd, operation):
        locks.append(fd)
        flock(fd, operation)

    monkeypatch.setattr(storage.fcntl, "flock", counting)
    opened = _opened_for_lock(monkeypatch)
    with storage.locked(path):
        inside = [_still_open(*each) for each in opened]
    assert len(locks) == 1 and not path.exists()  # locked once, then the file was gone
    assert len(opened) == 1 and inside == [False]  # nothing left open
    assert not _still_open(*opened[0])


def test_the_file_lists_the_features_it_needs(tmp_path):
    label = Label(elements=[TextElement(text="{=date}")])
    data = label.to_dict()
    assert (data["version"], data["features"]) == (2, ["variables"])
    assert "features" not in Label().to_dict()
    assert Label.from_dict(dict(data, features=[])).elements == label.elements
    with pytest.raises(LabelError) as e:
        Label.from_dict(dict(data, features=["variables", "teleport"]))
    assert e.value.code == "newer"
    with pytest.raises(LabelError) as e:
        Label.from_dict(dict(data, features="variables"))
    assert e.value.code == "damaged"
    path = tmp_path / "a.tavletta"
    path.write_text('{"version": 1, "features": ["other"]}')
    with pytest.raises(LabelError):  # an unknown feature is refused in any version
        load_label(path)
    path.write_text('{"version": 1, "tape_mm": 12, "printer": "vc500w"}')
    store_counter(path, 7)
    data = json.loads(path.read_text())
    assert (data["version"], data["features"], data["counter_next"]) == (2, ["variables"], 7)
    store_counter(path, 8)
    assert json.loads(path.read_text())["features"] == ["variables"]


def test_mode_and_fsync_are_best_effort(tmp_path, monkeypatch):
    """vfat or NTFS: fixed owner and mode, fsync maybe refused; saving works."""
    path = tmp_path / "a.tavletta"
    save_label(Label(), path)

    def refuse(*_args):
        raise PermissionError("operation not permitted")

    def unsupported(*_args):
        raise OSError(22, "invalid argument")

    monkeypatch.setattr(storage.os, "fchmod", refuse)
    monkeypatch.setattr(storage.os, "fsync", unsupported)
    save_label(Label(tape_mm=12), path)
    store_counter(path, 4)
    assert load_label(path).counter_next == 4


def test_the_lock_opens_for_writing_where_it_can(tmp_path, monkeypatch):
    path = tmp_path / "a.tavletta"
    save_label(Label(), path)
    opened = []
    real_open = os.open

    def record(target, flags, *args):
        opened.append(flags & (os.O_RDWR | os.O_WRONLY))
        return real_open(target, flags, *args)

    monkeypatch.setattr(storage.os, "open", record)
    with storage.locked(path):
        pass
    assert opened == [os.O_RDWR]
    path.chmod(0o444)
    try:
        opened.clear()
        with storage.locked(path):
            pass
    finally:
        path.chmod(0o644)
    assert opened == [os.O_RDWR, os.O_RDONLY] or opened == [os.O_RDWR]  # root may write


def test_the_lock_gives_up_after_the_timeout(tmp_path, monkeypatch):
    path = tmp_path / "a.tavletta"
    save_label(Label(), path)
    waited = []
    monkeypatch.setattr(storage.time, "sleep", lambda _s: None)
    with (
        storage.locked(path),
        pytest.raises(storage.LockTimeout),
        storage.locked(path, lambda: waited.append(1), timeout=0),
    ):
        pass
    assert waited == [1]


def test_reading_a_folder_leaves_no_open_file(tmp_path):
    before = len(os.listdir("/proc/self/fd"))
    for _n in range(5):
        with pytest.raises(LabelError):
            load_label(tmp_path)
    assert len(os.listdir("/proc/self/fd")) == before


def test_a_read_only_file_system_is_locked_for_reading(tmp_path, monkeypatch):
    import errno

    path = tmp_path / "a.tavletta"
    save_label(Label(), path)
    real_open = os.open
    opened = []

    def read_only_fs(target, flags, *args):
        if flags & os.O_RDWR:
            raise OSError(errno.EROFS, "read-only file system")
        opened.append(flags)
        return real_open(target, flags, *args)

    monkeypatch.setattr(storage.os, "open", read_only_fs)
    with storage.locked(path):
        assert len(opened) == 1  # locked, opened for reading

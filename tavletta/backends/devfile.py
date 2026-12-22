"""A printer's device file (/dev/usb/lpN, /dev/ttyACMn): taking turns,
opening it, waiting for it. What usb.py and serialport.py share."""

from __future__ import annotations

import errno
import os
import select
import threading
import time
from contextlib import suppress
from pathlib import Path

from tavletta.backends.base import PrinterBusy, PrinterError, UsbNotFound

SLICE = 1.0  # waits are cut into pieces this long, to notice an unplugged printer
GONE = (errno.ENOENT, errno.ENODEV, errno.ENXIO)

# one open file uses a printer at a time (EBUSY for the next); in Tavletta
# the status query and printing run in threads of their own, so they take
# turns here instead of failing
_locks: dict[str, threading.Lock] = {}
_locks_guard = threading.Lock()


def device_lock(device: Path) -> threading.Lock:
    with _locks_guard:
        return _locks.setdefault(str(device), threading.Lock())


def device_error(device: Path, error: OSError) -> PrinterError:
    """An OS error of the device file: unplugged (UsbNotFound), or a failing
    transfer (EIO; it also comes with unplugging) as a generic problem."""
    text = "%s: %s" % (device, error)
    if error.errno in GONE or not device.exists():
        return UsbNotFound(text)
    return PrinterError(text)


def open_device(device: Path, deadline: float, denied: type[PrinterError]) -> int:
    """The device file, non-blocking: every wait goes through wait_ready().
    Retries while another program has it open (EBUSY); `denied` is raised
    without the permission."""
    while True:
        try:
            return os.open(device, os.O_RDWR | os.O_NOCTTY | os.O_NONBLOCK)
        except PermissionError as e:
            raise denied("%s: %s" % (device, e)) from e
        except OSError as e:
            if e.errno != errno.EBUSY:
                raise device_error(device, e) from e
            if time.monotonic() >= deadline:
                raise PrinterBusy("%s: %s" % (device, e)) from e
        time.sleep(0.1)


def claim(device: Path, wait: float, denied: type[PrinterError]) -> tuple[int, threading.Lock]:
    """The device file opened, and its lock, held until close_device().
    One `wait` for both: another session here (the lock), then another
    program (EBUSY)."""
    deadline = time.monotonic() + wait
    lock = device_lock(device)
    if not lock.acquire(timeout=wait):
        raise PrinterBusy("%s is in use by another session" % device)
    try:
        return open_device(device, deadline, denied), lock
    except BaseException:
        lock.release()
        raise


def close_device(fd: int, lock: threading.Lock) -> None:
    """Close a claimed device file and let the next session have it, also
    when closing fails (EIO of an unplugged printer): Linux has closed the
    file all the same."""
    try:
        with suppress(OSError):
            os.close(fd)
    finally:
        lock.release()


def wait_ready(fd: int, device: Path, writing: bool, deadline: float) -> bool:
    """Until the device can be read or written; False at the deadline,
    UsbNotFound as soon as the device file is gone."""
    fds = [fd]
    while (remaining := deadline - time.monotonic()) > 0:
        ready = select.select(
            [] if writing else fds, fds if writing else [], [], min(remaining, SLICE)
        )
        if ready[1 if writing else 0]:
            return True
        if not device.exists():
            raise UsbNotFound("%s is gone" % device)
    return False

"""The 32-byte status packet of Brother's raster printers (ESC i S), the
same for the QL label printers (brother_ql.py) and the P-touch (ptouch.py).
What the error bits and media types mean differs between the two."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Self

from tavletta.backends.base import PrinterError

STATUS_REQUEST = b"\x1biS"
STATUS_SIZE = 32
STATUS_HEAD = b"\x80\x20B"  # print head mark, size 32, "B"rother
# status type (byte 18) and phase (byte 19)
REPLY, COMPLETED, ERROR, TURNED_OFF = 0x00, 0x01, 0x02, 0x04
PHASE_WAITING, PHASE_PRINTING = 0x00, 0x01


@dataclass(frozen=True)
class BrotherStatus:
    """What the printer sends on ESC i S and on its own: after a page,
    after a phase change and on errors."""

    raw: bytes
    model_code: int
    error1: int
    error2: int
    media_width: int  # mm, 0 without media; 4 for 3.5 mm tape
    media_type: int
    media_length: int  # mm, 0 for endless media
    status_type: int
    phase: int

    @classmethod
    def parse(cls, data: bytes) -> Self:
        """PrinterError for anything but a status packet."""
        if len(data) != STATUS_SIZE or not data.startswith(STATUS_HEAD):
            raise PrinterError("unexpected status answer %s" % data[:STATUS_SIZE].hex())
        return cls(bytes(data), data[4], *data[8:12], *data[17:20])

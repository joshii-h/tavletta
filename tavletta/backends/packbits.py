"""TIFF PackBits, the compression of Brother's raster lines (QL, P-touch)."""

from __future__ import annotations

_MAX_PIECE = 128  # bytes a run or a literal piece stands for


def packbits(data: bytes, min_run: int = 2) -> bytes:
    """Runs of min_run to 128 equal bytes as (257 - n, byte), the rest as
    literal pieces of 1 to 128 bytes (n - 1, bytes). With min_run=3 pairs
    stay in the literal: a line never grows by more than one byte per 128."""
    out = bytearray()
    begin = 0
    while begin < len(data):
        end = _run_end(data, begin)
        if end - begin >= min_run:
            out += bytes((257 - (end - begin), data[begin]))
        else:
            end = _literal_end(data, begin)
            out.append(end - begin - 1)
            out += data[begin:end]
        begin = end
    return bytes(out)


def _run_end(data: bytes, begin: int) -> int:
    """Where the equal bytes from begin on end."""
    limit = min(begin + _MAX_PIECE, len(data))
    end = begin + 1
    while end < limit and data[end] == data[begin]:
        end += 1
    return end


def _literal_end(data: bytes, begin: int) -> int:
    """Where the literal piece from begin on ends: at the next three equal
    bytes, which a run packs better (a run of two would cost as much as it
    saves)."""
    limit = min(begin + _MAX_PIECE, len(data))
    end = begin + 1
    while end < limit and data[end : end + 3] != data[end : end + 1] * 3:
        end += 1
    return end

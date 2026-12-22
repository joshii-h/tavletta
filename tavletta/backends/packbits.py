"""TIFF PackBits, the compression of Brother's raster lines (QL, P-touch)."""

from __future__ import annotations


def packbits(data: bytes, min_run: int = 2) -> bytes:
    """Runs of min_run to 128 equal bytes as (257 - n, byte), the rest as
    literal pieces of 1 to 128 bytes (n - 1, bytes). With min_run=3 pairs
    stay in the literal: a line never grows by more than one byte per 128."""
    out = bytearray()
    i, size = 0, len(data)
    while i < size:
        run = 1
        while i + run < size and run < 128 and data[i + run] == data[i]:
            run += 1
        if run >= min_run:
            out += bytes((257 - run, data[i]))
            i += run
            continue
        begin = i
        i += 1
        # up to the next three equal bytes, which a run packs better (a
        # run of two would cost as much as it saves)
        while i < size and i - begin < 128 and data[i : i + 3] != bytes((data[i],)) * 3:
            i += 1
        out.append(i - begin - 1)
        out += data[begin:i]
    return bytes(out)

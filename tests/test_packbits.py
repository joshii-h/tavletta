"""PackBits: P-touch packs runs from two bytes on, the QL from three."""

from __future__ import annotations

import pytest
from hypothesis import given
from hypothesis import strategies as st
from packbits_ref import unpackbits

from tavletta.backends.packbits import packbits

MIN_RUNS = pytest.mark.parametrize("min_run", [2, 3])


@MIN_RUNS
def test_like_apple_tn1023(min_run):
    raw = bytes.fromhex("aaaaaa80002aaaaaaaaa80002a22aaaaaaaaaaaaaaaaaaaa")
    packed = bytes.fromhex("feaa0280002afdaa0380002a22f7aa")
    assert packbits(raw, min_run) == packed
    assert unpackbits(packed) == raw


@MIN_RUNS
def test_long_runs_and_literals(min_run):
    assert packbits(b"", min_run) == b""
    assert packbits(b"\x07", min_run) == b"\x00\x07"
    assert packbits(bytes(16), min_run) == b"\xf1\x00"
    # at most 128 bytes per run or literal piece
    assert packbits(b"\x05" * 300, min_run) == b"\x81\x05\x81\x05\xd5\x05"
    literal = bytes(range(130))
    assert packbits(literal, min_run) == b"\x7f" + literal[:128] + b"\x01" + literal[128:]


def test_pairs():
    assert packbits(bytes(130), 2) == b"\x81\x00\xff\x00"
    assert packbits(bytes(130), 3) == b"\x81\x00\x01\x00\x00"


@MIN_RUNS
@given(data=st.binary(max_size=600))
def test_roundtrip(min_run, data):
    packed = packbits(data, min_run)
    assert unpackbits(packed) == data
    assert len(packed) <= len(data) + (len(data) + 127) // 128  # never much longer


@MIN_RUNS
@given(values=st.lists(st.sampled_from([0, 0xFF, 0x0F]), max_size=70))
def test_roundtrip_runs(min_run, values):
    data = bytes(values)
    assert unpackbits(packbits(data, min_run)) == data


@given(st.binary(min_size=162, max_size=162))
def test_packed_lines_fit_the_length_byte(row):
    assert len(packbits(row, 3)) <= 164 < 256


def test_the_reference_takes_0x80_as_no_operation():
    assert unpackbits(b"\x80\x00\x41") == b"A"


@pytest.mark.parametrize("data", [b"\x02AB", b"\xfe"])
def test_unpackbits_refuses_cut_off_data(data):
    with pytest.raises(ValueError):
        unpackbits(data)

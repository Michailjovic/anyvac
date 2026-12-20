"""Raw map block framing and the block 34 nonce table (docs/57 §14)."""

from __future__ import annotations

import struct

import pytest

from custom_components.anyvac import mapblocks


def _block(btype: int, payload: bytes, extra: bytes = b"") -> bytes:
    return struct.pack("<HHI", btype, 8 + len(extra), len(payload)) + extra + payload


def _map(*blocks: bytes) -> bytes:
    header = b"rr" + struct.pack("<H", 0x14) + b"\x00" * 0x10
    return header + b"".join(blocks)


def _nonce_block(entries: list[tuple[int, int]]) -> bytes:
    payload = b"".join(struct.pack("<BI", i, n) for i, n in entries)
    return _block(34, payload, struct.pack("<I", len(entries)))


RAW = _map(
    _block(2, b"\x01" * 12, b"\x00" * 4),       # image-like block with extra header
    _nonce_block([(35, 0xDEADBEEF), (3, 7), (24, 4_000_000_000)]),
    _block(1024, b"digest"),
)


def test_block_types_of_a_map() -> None:
    assert mapblocks.block_types(RAW) == [2, 34, 1024]


def test_nonce_table_splits_map_and_element_nonces() -> None:
    nt = mapblocks.nonce_table(RAW)
    assert nt == {"map": 0xDEADBEEF, "elements": {3: 7, 24: 4_000_000_000}}


def test_map_without_nonce_table() -> None:
    assert mapblocks.nonce_table(_map(_block(2, b"x"))) is None


def test_not_a_map_or_truncated() -> None:
    assert mapblocks.block_types(b"") == []
    assert mapblocks.block_types(b"xx" + RAW[2:]) == []
    # a block that runs past the end stops the scan, earlier blocks stay
    assert mapblocks.block_types(RAW[:-3]) == [2, 34]


def test_nonce_table_shorter_than_declared() -> None:
    bad = _map(_block(34, struct.pack("<BI", 35, 1), struct.pack("<I", 3)))
    assert mapblocks.nonce_table(bad) is None


def test_matches_the_library_parser_when_present() -> None:
    db = pytest.importorskip("roborock.map.dynamic_blocks")
    blocks = list(db.iter_blocks(RAW, struct.unpack_from("<H", RAW, 2)[0]))
    table = db.decode_nonce_table(next(b for b in blocks if b.block_type == 34))
    nt = mapblocks.nonce_table(RAW)
    assert (nt["map"], nt["elements"]) == (table.map_nonce, table.element_nonces)

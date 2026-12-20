"""Block framing of a raw Roborock V1 map (docs/57 §14).

A V1 map file is ``b"rr"`` + a u16 header length + blocks. Every block starts
with an eight-byte common header: u16 type, u16 header length H (including the
eight bytes), u32 payload length P; the payload follows the header and the next
block starts H + P bytes later. All fields are little-endian.

Block 34 is the nonce table: the identity of the base map (entry 35) and of
each dynamic element. ``get_dynamic_map_diff`` takes the map nonce so the robot
can answer relative to that map (python-roborock 7.26.1 `map/dynamic_blocks.py`,
`data/v1/dynamic_map.py`). Older firmware may not carry the block at all.

Own parser on purpose: AnyVac must read this on every python-roborock version
the official integration ships, and the library only has it since 7.26.
Diagnostics only — nothing in the pipeline depends on it.
"""

from __future__ import annotations

import struct
from typing import Any

MAP_FILE_MAGIC = b"rr"
COMMON_HEADER_LEN = 8
NONCE_TABLE_BLOCK_TYPE = 34
MAP_NONCE_ENTRY_ID = 35

_COMMON = struct.Struct("<HHI")
_U16 = struct.Struct("<H")
_U32 = struct.Struct("<I")
_ENTRY = struct.Struct("<BI")


def iter_blocks(raw: bytes) -> list[tuple[int, int, int]]:
    """``(type, offset, header_length)`` of each block of a raw map, in order.
    Stops quietly at the first malformed header (a truncated blob still lists
    what it has)."""
    if not isinstance(raw, (bytes, bytearray)) or len(raw) < 4 or raw[:2] != MAP_FILE_MAGIC:
        return []
    out: list[tuple[int, int, int]] = []
    pos = _U16.unpack_from(raw, 2)[0]
    while pos + COMMON_HEADER_LEN <= len(raw):
        btype, hlen, plen = _COMMON.unpack_from(raw, pos)
        if hlen < COMMON_HEADER_LEN or pos + hlen + plen > len(raw):
            break
        out.append((btype, pos, hlen))
        pos += hlen + plen
    return out


def block_types(raw: bytes) -> list[int]:
    """Sorted distinct block types of a raw map."""
    return sorted({t for t, _, _ in iter_blocks(raw)})


def nonce_table(raw: bytes) -> dict[str, Any] | None:
    """Decoded block 34: ``{"map": int | None, "elements": {id: nonce}}``,
    ``None`` when the map has no nonce table. Nonces are unsigned 32-bit."""
    for btype, pos, hlen in iter_blocks(raw):
        if btype != NONCE_TABLE_BLOCK_TYPE:
            continue
        if hlen < COMMON_HEADER_LEN + _U32.size:
            return None
        (num,) = _U32.unpack_from(raw, pos + COMMON_HEADER_LEN)
        start = pos + hlen
        plen = _COMMON.unpack_from(raw, pos)[2]
        if num * _ENTRY.size > plen:
            return None
        map_nonce: int | None = None
        elements: dict[int, int] = {}
        for i in range(num):
            eid, nonce = _ENTRY.unpack_from(raw, start + i * _ENTRY.size)
            if eid == MAP_NONCE_ENTRY_ID:
                map_nonce = nonce
            else:
                elements[eid] = nonce
        return {"map": map_nonce, "elements": elements}
    return None

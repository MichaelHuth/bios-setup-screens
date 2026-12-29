"""
The diskette in Dell's Windows update programs of about 2003-05 ("DELL_LZ_00000": PowerEdge
2300 A15, Precision 340 A07).

The magic and a zero byte, the diskette's size (32 bits), then blocks: a 16-bit packed size and
the packed bytes. A block's first byte is 80h (stored) or 40h (LZ). In the latter, flag bytes
give eight items each from the top bit down: 0 a byte as it is, 1 a copy (16 bits, low byte
first: the distance in the upper 12, the length less 2 in the lower 4) or, if its first byte is
0, a run (the length in 16 bits, then the byte).
"""

from __future__ import annotations

import struct

MAGIC = b"DELL_LZ_00000\0"
DISKETTES = (1228800, 1474560)
MAX_BLOCK = max(DISKETTES)


def _block(data: bytes) -> bytes:
    """One block unpacked."""
    if data[:1] == b"\x80":
        return data[1:]
    if data[:1] != b"\x40":
        raise ValueError("not a DELL_LZ block")
    out, at, flags, left = bytearray(), 1, 0, 0
    while at < len(data):
        if not left:
            flags, left, at = data[at], 8, at + 1
            continue
        if not flags & 0x80:
            out.append(data[at])
            at += 1
        elif data[at]:
            word = data[at] | data[at + 1] << 8
            distance, at = word >> 4, at + 2
            if not 0 < distance <= len(out):
                raise ValueError("DELL_LZ data that point before their start")
            for _ in range((word & 15) + 2):
                out.append(out[-distance])
        else:
            out += data[at + 3 : at + 4] * struct.unpack_from("<H", data, at + 1)[0]
            at += 4
            if len(out) > MAX_BLOCK:  # (runs of 64 KB: 4 bytes in a crafted file)
                raise ValueError("a DELL_LZ block larger than a diskette")
        flags, left = flags << 1, left - 1
    return bytes(out)


def disk_image(raw: bytes) -> bytes | None:
    """The diskette packed in such a program, or None if there is none that is whole."""
    at = raw.find(MAGIC + b"\0")  # (the size's low byte: the program's own text has none behind)
    while at >= 0:
        try:
            size, pos, out = struct.unpack_from("<I", raw, at + len(MAGIC))[0], at + 18, bytearray()
            while size in DISKETTES and len(out) < size:
                packed = struct.unpack_from("<H", raw, pos)[0]
                out += _block(raw[pos + 2 : pos + 2 + packed])
                pos += 2 + packed
            if size and len(out) == size:
                return bytes(out)
        except (ValueError, IndexError, struct.error):
            pass
        at = raw.find(MAGIC + b"\0", at + 1)
    return None

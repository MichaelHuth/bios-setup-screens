"""
The UEFI image in Dell's update programs of about 2012 on (Inspiron 3670: the EXE and its
BIOS_IMG.rcv, the same program under another name).

Behind the program lies a section with a header of 16 bytes (its packed size, then AA EE AA 76
1B EC BB 20 F1 E6 51 and a checksum) and a zlib stream. That is a "PFS.HDR." container: version,
size of the entries, then the entries, each with a GUID, a version, the sizes of its data, its
data's signature, its metadata and their signature, then these four. The BIOS is an entry that
is such a container again: chunks of 64 KB behind a header of 248h bytes, whose metadata begin
with the chunk's address below 4 GB.
"""

from __future__ import annotations

import re
import struct
import zlib
from typing import Iterator

SECTION = re.compile(rb"\xaa\xee\xaa\x76\x1b\xec\xbb\x20\xf1\xe6\x51.(?=\x78)", re.S)
PFS = b"PFS.HDR."
CHUNK_HEADER = 0x248
METADATA = 25  # a chunk's metadata bytes
FOUR_GB = 1 << 32
MAX_IMAGE = 32 << 20


def _entries(pfs: bytes) -> Iterator[tuple[bytes, bytes]]:
    """(data, metadata) of a container's entries."""
    at, end = 16, 16 + struct.unpack_from("<I", pfs, 12)[0]
    while at < min(end, len(pfs)):
        version = struct.unpack_from("<I", pfs, at + 16)[0]
        size, signature, metadata, signed = struct.unpack_from("<4I", pfs, at + 40)
        start = at + (72 if version == 1 else 88)
        behind = start + size + signature
        yield pfs[start : start + size], pfs[behind : behind + metadata]
        at = behind + metadata + signed


def _from_chunks(pfs: bytes) -> bytes | None:
    """The image from a container of chunks, each at its address, FFh between them; None if
    they are not such chunks."""
    chunks = {}
    for data, metadata in _entries(pfs):
        if len(metadata) != METADATA or len(data) <= CHUNK_HEADER:
            return None
        address = struct.unpack_from("<Q", metadata)[0]
        if not FOUR_GB - MAX_IMAGE <= address <= FOUR_GB - (len(data) - CHUNK_HEADER):
            return None
        chunks[address] = data[CHUNK_HEADER:]
    if not chunks:
        return None
    size = 0x100000
    while FOUR_GB - size > min(chunks):
        size *= 2
    whole = bytearray(b"\xff" * size)
    for address, data in chunks.items():
        at = address - (FOUR_GB - size)
        whole[at : at + len(data)] = data
    return bytes(whole)


def image(raw: bytes) -> bytes | None:
    """The BIOS image in such an update program, or None: assembled from its chunks, else the
    largest entry with firmware volumes in it."""
    for section in SECTION.finditer(raw):
        try:
            pfs = zlib.decompressobj().decompress(raw[section.end() :], 4 * MAX_IMAGE)
            if not pfs.startswith(PFS):
                continue
            whole = [data for data, _ in _entries(pfs)]
            for data in whole:
                if data.startswith(PFS) and (found := _from_chunks(data)) is not None:
                    return found
        except (zlib.error, struct.error):
            continue
        volumes = [d for d in whole if b"_FVH" in d and 0x100000 <= len(d) <= MAX_IMAGE]
        if volumes:
            return max(volumes, key=len)
    return None

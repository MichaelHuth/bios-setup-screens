"""
InstallShield 5 and 6 cabinets (data1.hdr with data1.cab, data2.cab ...; "ISc("): the files of
a setup, among them the flash images of HP's and Dell's update packages.

The header file holds a descriptor (its offset at 0Ch) with the place of the file table and the
counts of directories and files. Version 5 has a table of offsets, first the directories' names,
then one per file to its record; version 6 has the records one after the other, 57h bytes each.
A record gives the file's name, sizes, flags (4: packed, 8: not there) and place in its volume.
A packed file is a chain of chunks, each a 16-bit size and raw deflate data.
"""

from __future__ import annotations

import struct
import zlib
from typing import NamedTuple

MAGIC = b"ISc("
PACKED, ABSENT, SCRAMBLED = 4, 8, 2  # flags of a file
RECORD6 = 0x57  # bytes of a file's record in version 6
MAX_FILES = 20000


class Member(NamedTuple):
    """A file of the setup and where its data are."""

    name: str
    flags: int
    size: int
    packed: int
    offset: int
    volume: int  # (1: data1.cab)


def _u32(data: bytes, at: int) -> int:
    return struct.unpack_from("<I", data, at)[0]


def _name(header: bytes, at: int) -> str:
    return header[at : header.index(b"\0", at)].decode("latin-1")


def members(header: bytes) -> list[Member]:
    """The files the cabinet's header (data1.hdr) lists, without those it says are not there;
    ValueError if it cannot be read."""
    if not header.startswith(MAGIC):
        raise ValueError("not an InstallShield cabinet")
    try:
        version = _u32(header, 4) >> 12 & 0xF
        descriptor = _u32(header, 0xC)
        table = descriptor + _u32(header, descriptor + 0xC)
        directories, files = _u32(header, descriptor + 0x1C), _u32(header, descriptor + 0x28)
        if files > MAX_FILES:
            raise ValueError("an InstallShield cabinet with too many files")
        found = []
        for n in range(files):
            if version >= 6:
                at = table + _u32(header, descriptor + 0x2C) + n * RECORD6
                flags, size, packed, offset = struct.unpack_from("<HQQQ", header, at)
                name = _u32(header, at + 0x3A)
                volume = struct.unpack_from("<H", header, at + 0x55)[0]
            else:
                at = table + _u32(header, table + 4 * (directories + n))
                name, _, flags, size, packed = struct.unpack_from("<IIHII", header, at)
                offset, volume = _u32(header, at + 0x26), 1
            if size and not flags & ABSENT:
                found.append(
                    Member(_name(header, table + name), flags, size, packed, offset, volume)
                )
        return found
    except struct.error as e:
        raise ValueError("an InstallShield cabinet cut short") from e


def extract(member: Member, volume: bytes) -> bytes:
    """The file's bytes out of its volume; ValueError if they are not whole there."""
    if member.flags & SCRAMBLED or not volume.startswith(MAGIC):
        raise ValueError("an InstallShield file that cannot be read here")
    data = volume[member.offset : member.offset + member.packed]
    if member.flags & PACKED:
        out, at = bytearray(), 0
        while at + 2 <= len(data) and len(out) < member.size:
            end = at + 2 + struct.unpack_from("<H", data, at)[0]
            try:
                out += zlib.decompressobj(-15).decompress(data[at + 2 : end], member.size)
            except zlib.error as e:
                raise ValueError("a damaged InstallShield file") from e
            at = end
        data = bytes(out)
    if len(data) != member.size:
        raise ValueError("an InstallShield file that is not whole in its volume")
    return data

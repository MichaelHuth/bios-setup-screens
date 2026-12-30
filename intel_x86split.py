"""
The x86 filter Intel's EFI firmware (2006-2010) puts under LZMA.

Intel's own compression section (type 2) holds a 32-bit length whose top byte says what is
under the LZMA data: 0 = the output of this filter, 19h = the data as they are. The filter sorts
machine code by kind before it is packed: the opcodes with their short operands stay together,
the 32-bit displacements, immediates and branch targets (made absolute) go to a stream of their
own. It takes everything in a module's code section for instructions, tables and the setup's
forms (IFR) too, so without undoing it those have holes.

Read from the decoder in the firmware's own PEI module (MQ96510J: file
6C7490F1-C790-4D61-83C7-7D8229F4DBF9, a 32-bit PE of 10A4h bytes). The unpacked data:

    00 the length of all of it         10 offset of the code stream
    04 the length of the result        14 offset of the 32-bit operands
    08 offset of the opcode tables,    18 offset of the second plain stream
       flags in the top byte           1C the code's length in the result
    0C offset of the first plain stream
    20 lengths of what the result is made of, in turn from the first plain stream, the code,
       the first plain stream again and the second one, up to 01000000h

Tables: 256 words for the one-byte opcodes, 256 for those behind 0Fh, then groups of eight by
the ModRM byte's reg field. Low byte: 01 not an instruction, 02 has a ModRM byte, 04 (with 02)
look into the group, 08 its memory operand counts, 10 immediate, 20 branch target, 40 address,
80 far pointer. High byte: the group's number, or 4-5 the immediate's and 6-7 the target's kind.
"""

from __future__ import annotations

import struct

END = 0x1000000
HEADER = 0x20
IMAGE_BASE = 0x10000000  # (added to a branch's target, so that it is a stream value of its own)
OPERAND16, ADDRESS16 = 1, 2
PREFIXES = {
    0x66: OPERAND16,
    0x67: ADDRESS16,
    **dict.fromkeys((0x26, 0x2E, 0x36, 0x3E, 0x64, 0x65, 0xF0, 0xF2, 0xF3), 0),
}


def is_filtered(data: bytes) -> bool:
    """Whether unpacked data start with the filter's header."""
    if len(data) < HEADER + 0x800:
        return False
    total, _, tables, plain, code, operands, second, _ = struct.unpack_from("<8I", data)
    tables &= 0xFFFFFF
    return total == len(data) and HEADER < plain <= code <= operands <= second <= tables < total


def _memory(code: bytes, at: int, flags: int) -> tuple[int, int]:
    """(bytes of ModRM and SIB, bytes of displacement) of the operand at code[at]."""
    mod, rm = code[at] >> 6, code[at] & 7
    if mod == 3:
        return 1, 0
    if flags & ADDRESS16:
        return 1, (2 if rm == 6 else 0) if mod == 0 else mod
    size = 1
    if rm == 4:
        size, rm = 2, code[at + 1] & 7
    if mod == 0:
        return size, 4 if rm == 5 else 0
    return size, 1 if mod == 1 else 4


def _join_code(data: bytes, start: int, operands: int, length: int) -> bytes:
    """The code with its 32-bit operands back in place."""
    tables = struct.unpack_from("<I", data, 8)[0] & 0xFFFFFF
    count = (len(data) - tables) // 2
    table = struct.unpack_from(f"<{count}H", data, tables)
    # (room behind the end: the last "instruction" may be cut off data)
    code = data[start:operands] + bytes(16)
    out = bytearray()
    at, op32 = 0, operands
    while len(out) < length:
        p, flags = at, 0
        while p < at + 5 and code[p] in PREFIXES:
            flags |= PREFIXES[code[p]]
            p += 1
        op = code[p]
        p += 1
        near = immediate = 0  # (displacement or address, then the immediate)
        branch = False
        if 0xD8 <= op <= 0xDF:
            modrm, near = _memory(code, p, flags)
            p += modrm
        else:
            if op == 0x0F:
                entry = table[0x100 + code[p]]
                p += 1
            else:
                entry = table[op]
            kind, sizes = entry & 0xFF, entry >> 8
            if kind & 6 == 6:
                entry = table[0x200 + (sizes & 15) * 8 + (code[p] >> 3 & 7)]
                kind, sizes = kind | entry & 0xFF, entry >> 8
            if kind & 1:  # (not an instruction: one byte as it is)
                out.append(code[at])
                at += 1
                continue
            word = 2 if flags & OPERAND16 else 4
            if kind & 2:
                modrm = 1
                if kind & 8:
                    modrm, near = _memory(code, p, flags)
                p += modrm
            if kind & 0x10:
                immediate = 3 if op == 0xC8 else (0, 1, 2, word)[sizes >> 4 & 3]
            if kind & 0x20:
                near = (0, 1, 0, word)[sizes >> 6]
                branch = near == 4
            if kind & 0x40:
                near = 2 if flags & ADDRESS16 else 4
            if kind & 0x80:
                near = word + 2
        out += code[at:p]
        at = p
        if near >= 4:
            if branch:
                target = struct.unpack_from("<I", data, op32)[0]
                # (the immediate, if any, was counted before the target)
                after = len(out) + immediate + 4
                out += struct.pack("<I", (target - after - IMAGE_BASE) & 0xFFFFFFFF)
            else:
                out += data[op32 : op32 + 4]
            op32 += 4
            near -= 4
        out += code[at : at + near]
        at += near
        if immediate == 4:
            out += data[op32 : op32 + 4]
            op32 += 4
        else:
            out += code[at : at + immediate]
            at += immediate
    return bytes(out[:length])


def undone(size_field: bytes, data: bytes) -> bytes:
    """LZMA data of a compression section, without the filter if they went through it.
    size_field: Intel's 32-bit length in front of the LZMA data (empty with AMI's)."""
    if size_field[3:4] == b"\0" and is_filtered(data):
        return undo(data)
    return data


def undo(data: bytes) -> bytes:
    """The data as they were before the filter."""
    if not is_filtered(data):
        raise ValueError("not the output of Intel's x86 filter")
    _, size, _, plain, code, operands, second, length = struct.unpack_from("<8I", data)
    streams = [data, _join_code(data, code, operands, length), data, data]
    cursors = {0: plain, 1: 0, 3: second}
    out = bytearray()
    at, turn = HEADER, 0
    while at + 4 <= plain:
        part = struct.unpack_from("<I", data, at)[0]
        if part == END:
            break
        which = 0 if turn == 2 else turn
        start = cursors[which]
        out += streams[which][start : start + part]
        cursors[which] = start + part
        at, turn = at + 4, (turn + 1) % 4
    if len(out) != size:
        raise ValueError("Intel's x86 filter: the parts do not add up to the result's length")
    return bytes(out)

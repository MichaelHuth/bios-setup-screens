"""Tests for Intel's own firmware with the BIOS Configuration Manager: its packing, its core's
load records, and the VGA planes the setup draws into."""

from __future__ import annotations

import struct

import pytest
from unicorn import UC_ARCH_X86, UC_MODE_32, Uc

import intel_cm_setup as cm


def lzari(symbols: list[int | tuple[int, int]]) -> bytes:
    """Packs bytes and (distance, length) pairs with the coder that unlzari() undoes."""
    count = 256 - cm.THRESHOLD + cm.LOOKAHEAD
    freq = [1] * count  # by symbol; the decoder's order only matters among equal counts
    order = list(range(count))
    place = [0] * (cm.WINDOW + 1)
    for i in range(cm.WINDOW, 0, -1):
        place[i - 1] = place[i] + 10000 // (i + 200)
    low, high, waiting, bits = 0, 4 * cm.QUARTER, 0, ""

    def put(above: int, below: int, total: int) -> None:
        nonlocal low, high, waiting, bits
        span = high - low
        low, high = low + span * below // total, low + span * above // total
        while True:
            if high <= 2 * cm.QUARTER:
                bits += "0" + "1" * waiting
                waiting = shift = 0
            elif low >= 2 * cm.QUARTER:
                bits += "1" + "0" * waiting
                waiting, shift = 0, 2 * cm.QUARTER
            elif low >= cm.QUARTER and high <= 3 * cm.QUARTER:
                waiting += 1
                shift = cm.QUARTER
            else:
                return
            low, high = 2 * (low - shift), 2 * (high - shift)

    for item in symbols:
        char = item if isinstance(item, int) else item[1] + 255 - cm.THRESHOLD
        at = order.index(char)
        put(sum(freq[at:]), sum(freq[at + 1 :]), sum(freq))
        first = freq.index(freq[at])
        order[first], order[at] = order[at], order[first]
        freq[first] += 1
        if not isinstance(item, int):
            put(place[item[0] - 1], place[item[0]], place[0])
    bits += ("0" + "1" * (waiting + 1)) if low < cm.QUARTER else ("1" + "0" * (waiting + 1))
    bits += "0" * (-len(bits) % 8)
    return int(bits, 2).to_bytes(len(bits) // 8, "big")


def packed_object(name: bytes, packed: bytes, size: int) -> bytes:
    """An object as in the flash chip: the data, its length unpacked, the name and the header."""
    body = packed.ljust(-(-len(packed) // 16) * 16, b"\xff")
    length = b"\x01\x00\x01\x00" + struct.pack("<I", size)
    paragraphs = len(body) // 16 + 1
    header = cm.HEADER + struct.pack("<HBBII", paragraphs, len(name), 0xFF, 0x201, len(packed))
    return body + length.ljust(16, b"\xff") + name.ljust(16, b"\xff") + header


def test_lzari_is_unpacked() -> None:
    text = b"Serial Port 1 (COM): Auto. "
    assert cm.unlzari(lzari([*text, (27, 27), (54, 40)])).startswith(text * 3)
    assert cm.unlzari(lzari([*b"abc", (3 + 5, 4)])).startswith(b"abc" + b"    ")  # (the window)
    many = bytes(i * i % 251 for i in range(3000))
    assert cm.unlzari(lzari([*many])).startswith(many)


def test_objects_are_found_by_their_headers() -> None:
    text = b"BIOS Configuration Manager"
    rom = bytes(64) + packed_object(b"CMHelpFile", lzari([*text]), len(text)) + bytes(64)
    assert cm.objects(rom) == {"CMHelpFile": text}


def test_the_core_is_loaded_by_its_records() -> None:
    piece = b"\x02" + struct.pack("<IH", cm.CORE + 0x100, 4) + b"code"
    fill = b"\x03" + struct.pack("<IIB", 0xEA370, 0x800, 1) + b"\x00"
    rom = bytes(0x80003) + piece * 100 + fill + b"\xff" * 100
    records = cm.load_records(rom)
    assert len(records) == 101 and records[0] == (cm.CORE + 0x100, b"code")
    assert records[-1][0] == 0xEA370 and len(records[-1][1]) == 0x800
    with pytest.raises(ValueError):
        cm.load_records(bytes(0x100000))


def test_the_setup_draws_into_four_planes() -> None:
    uc = Uc(UC_ARCH_X86, UC_MODE_32)
    uc.mem_map(0, 0x100000)
    planes = cm.Planes(uc)
    # write mode 2 and a bit mask: color 5 in the left half of the first 8 pixels
    for port, value in ((0x3CE, 5), (0x3CF, 2), (0x3CE, 8), (0x3CF, 0xF0)):
        planes.port(port, value)
    planes._write(uc, 0, 0xA0000, 1, 5, None)
    assert [p[0] for p in planes.planes] == [0xF0, 0, 0xF0, 0]
    palette = bytes(15) + b"\x3f\x20\x00" + bytes(30)
    image = planes.image(palette)
    assert image.getpixel((0, 0)) == (255, 129, 0) and image.getpixel((4, 0)) == (0, 0, 0)
    # write mode 1 copies what was read
    planes._read(uc, 0, 0xA0000, 1, 0, None)
    planes.port(0x3CE, 5)
    planes.port(0x3CF, 1)
    planes._write(uc, 0, 0xA0010, 1, 0, None)
    assert [p[16] for p in planes.planes] == [0xF0, 0, 0xF0, 0]


def test_other_roms_are_not_intels() -> None:
    assert not cm.is_intel_cm(b"\0CDB_FMM_OBJECT\0" + bytes(100))
    with pytest.raises(ValueError):
        cm.IntelCm(bytes(0x100000))

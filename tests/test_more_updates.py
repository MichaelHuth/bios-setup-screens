"""Update packages and boards added in December 2026 (AST, Intel's x86 filter, Phoenix images of
1.5 MB and with an inverted A16, Acer's server board), on images made here of our own bytes."""

from __future__ import annotations

import struct

import pytest

import acer_server
import ast_setup
import award_ext_setup
import bios_emu
import intel_x86split
import intelbio
import phoenix
import screen_tools
from builders import PhoenixModule, lha_module, phoenix_image, top
from minirom import DS0, HALT, OUT, rom, store_al

# --- AST's diskette and its packed modules -------------------------------------------------------


def ast_module(fields: list[tuple[int, int]], zeros: int) -> bytes:
    """A module of (value, bits) fields, with the end code behind them."""
    fields = fields + [(0b011, 3), (0xFFF, 12)]
    bits = "".join(f"{value:0{count}b}" for value, count in fields)
    bits += "0" * (-len(bits) % 8)
    packed = bytes(int(bits[i : i + 8], 2) for i in range(0, len(bits), 8))
    return b"\x03" + struct.pack("<H", zeros) + packed


def literals(data: bytes) -> list[tuple[int, int]]:
    return [(0x100 | byte, 9) for byte in data]


def test_asts_modules_have_bytes_copies_and_absolute_calls() -> None:
    copy = [(0b00, 2), (3, 7), (0b110010, 6)]  # 4 back (3 + 1), 5 + 2 bytes
    module = ast_module(literals(b"SETU") + copy + literals(b"\xe8\x20\x00"), zeros=3)
    data, end = ast_setup.unpack(b"?" + module + b"behind", 1)
    # (the call at 0Bh went to 20h: 12h behind its end)
    assert data == b"SETUSETUSET" + b"\xe8\x12\x00" + b"\0" * 3
    assert end == 1 + len(module)


def test_a_damaged_ast_module_is_an_error() -> None:
    module = ast_module(literals(b"SETUP"), zeros=0)
    for wrong in (module[:-3], b"\x04" + module[1:], ast_module([(0, 2), (9, 7), (0, 1)], 0)):
        with pytest.raises(ValueError):
            ast_setup.unpack(wrong, 0)


def test_asts_diskette_holds_the_image_in_15_sectors_a_track() -> None:
    image = bytearray(i * 7 >> 8 & 0xFF for i in range(ast_setup.FLASH))
    loader = ast_setup.UNPACKER + ast_setup.NAME
    image[ast_setup.LOADER_AT : ast_setup.LOADER_AT + len(loader)] = loader
    data = ast_setup.MARK.ljust(ast_setup.HEADER, b"\0") + bytes(image)
    diskette = bytearray(b"^" * 1474560)
    for i in range(0, len(data), ast_setup.TRACK_DATA):
        at = (ast_setup.FIRST_TRACK + i // ast_setup.TRACK_DATA) * ast_setup.TRACK
        piece = data[i : i + ast_setup.TRACK_DATA]
        diskette[at : at + len(piece)] = piece
    assert ast_setup.flash_image(bytes(diskette)) == bytes(image)
    assert screen_tools._from_disk(b"\x40\x0b\x01\0" + bytes(diskette)) == bytes(image)
    assert ast_setup.flash_image(bytes(1474560)) is None


def test_the_global_release_bit_calls_the_smm_handler() -> None:
    pm = 0xFF00
    handler = (
        b"\x2e\xa0\x00\x81" + b"\x40" + b"\x2e\xa2\x00\x81" + b"\x0f\xaa"
    )  # inc cs:[8100]; rsm
    code = DS0 + b"\xb8\x00\x30\x8e\xc0"  # mov ax,3000h / mov es,ax
    for i, byte in enumerate(handler + bytes(0x100 - len(handler)) + b"\x41"):
        if byte or i == 0x100:
            code += b"\x26\xc6\x06" + struct.pack("<HB", 0x8000 + i, byte)  # mov es:[..],byte
    code += b"\xba" + struct.pack("<H", pm + 4) + b"\xb8\x04\x00\xef"  # GBL_RLS
    code += b"\xba" + struct.pack("<H", pm + 0x18) + b"\xec" + store_al(OUT)  # GLBSTS
    code += b"\x26\xa0\x00\x81" + store_al(OUT + 1) + HALT
    piix4 = bios_emu.pci_config(0x8086, 0x7113, 0x068000)
    piix4[0x40:0x44], piix4[0x80] = struct.pack("<I", pm | 1), 1
    emu = bios_emu.BiosEmulator(rom(code), devices={(1, 3): piix4})
    emu.release_smi = True
    emu.run(0xF000, 0xFFF0)
    assert bytes(emu.uc.mem_read(OUT, 2)) == b"\x01\x42"


# --- Intel's EFI updates ---------------------------------------------------------------------------


def filtered(first: bytes, code: bytes, operands: bytes, second: bytes, length: int) -> bytes:
    """Output of the x86 filter: only E8h (call) is an instruction in its tables."""
    tables = [1] * 0x200
    tables[0xE8] = 0xC0 << 8 | 0x20
    parts = struct.pack("<4I", len(first), length, 0, len(second))
    parts += struct.pack("<I", intel_x86split.END)
    plain = 0x20 + len(parts)
    offsets = [plain, plain + len(first)]
    offsets += [offsets[1] + len(code)]
    offsets += [offsets[2] + len(operands)]
    at = offsets[3] + len(second)
    total = at + 0x400 + 0x400
    size = len(first) + length + len(second)
    header = struct.pack("<8I", total, size, at, *offsets, length)
    body = first + code + operands + second + struct.pack("<512H", *tables)
    return (header + parts + body).ljust(total, b"\0")


def test_intels_x86_filter_is_undone() -> None:
    target = intel_x86split.IMAGE_BASE + 0x105
    packed = filtered(b"MZ", b"\x90\xe8\xc3", struct.pack("<I", target), b"IFR", 7)
    plain = b"MZ" + b"\x90\xe8" + struct.pack("<I", 0x105 - 6) + b"\xc3" + b"IFR"
    assert intel_x86split.is_filtered(packed)
    assert intel_x86split.undo(packed) == plain
    assert intel_x86split.undone(b"\x0c\0\0\0", packed) == plain
    # (19h in the length's top byte, or AMI's sections without a length: as they are)
    assert intel_x86split.undone(b"\x0c\0\0\x19", packed) == packed
    assert intel_x86split.undone(b"", packed) == packed


def test_intels_x86_filter_checks_the_lengths() -> None:
    packed = bytearray(filtered(b"MZ", b"\xc3", b"", b"", 1))
    packed[4] += 1
    with pytest.raises(ValueError):
        intel_x86split.undo(bytes(packed))
    with pytest.raises(ValueError):
        intel_x86split.undo(bytes(0x1000))


def test_intels_update_program_holds_the_bio_as_a_resource() -> None:
    bio = intelbio.BIO_MAGIC + struct.pack("<III", 0x50, 0, 0x20000)
    bio = bio.ljust(0x20000, b"\x11")
    # (its code names the GUID too, with something else behind it)
    program = b"MZ" + bytes(98) + intelbio.BIO_MAGIC + b"\xff" * 0x400 + bio + b"end"
    assert intelbio.embedded(program) == bio
    assert intelbio.embedded(program[:0x5000]) is None


def test_intels_filtered_bio_is_told_by_its_two_lengths() -> None:
    lzma = b"\x5d\0\0\x80\0"
    for flag, is_it in ((b"\0", True), (b"\x19", False)):
        bio = intelbio.BIO_MAGIC + bytes(64) + b"\x34\x12\x07\0\x02\x34\x12\x07" + flag + lzma
        assert intelbio.is_filtered(bio) is is_it
    assert not intelbio.is_filtered(b"no update")


# --- PhoenixBIOS images ----------------------------------------------------------------------------

SETUP = b"PhoenixBIOS Setup Utility " * 40


def with_reset_vector(image: bytes) -> bytes:
    return image[:-16] + b"\xea\x5b\xe0\x00\xf0" + image[-11:]


def test_a_phoenix_image_of_1_5_mb_is_read_whole() -> None:
    modules = [PhoenixModule("B", b"a" * 50, comp=0), PhoenixModule("E", SETUP)]
    image = with_reset_vector(phoenix_image(modules, 0x180000))
    found = phoenix.extract(image)[1]
    assert [m["name"] for m in found] == ["setup", "bioscode"]
    assert found[0]["data"] == SETUP


def language_image() -> bytes:
    """256 KB: the texts in a flash block of their own at the start, outside the chain."""
    image = bytearray(phoenix_image([PhoenixModule("E", SETUP)], 0x40000))
    image[0x10000:0x20000], image[:0x10000] = image[:0x10000], b"\xff" * 0x10000
    body = b"STRPACK of our own"
    header = phoenix.LANGUAGE[:4] + b"\x0011" + struct.pack("<BBBB", 0, ord("S"), 27, 0)
    header += struct.pack("<HHIII", 0, 0, len(body), len(body), 0)
    image[: len(header + body)] = header + body
    system = image.index(b"BCPSYS")
    struct.pack_into("<I", image, system + 0x77, top(0x40000) + 0x10400)
    return with_reset_vector(bytes(image))


def test_phoenix_texts_in_a_flash_block_of_their_own_are_found() -> None:
    found = phoenix.extract(language_image())[1]
    assert [m["name"] for m in found] == ["setup", "strings"]
    assert found[1]["offset"] == 0 and found[1]["data"] == b"STRPACK of our own"


def test_a_split_update_of_a_flash_with_an_inverted_a16() -> None:
    image = language_image()
    blocks = [image[at : at + 0x10000] for at in range(0, 0x40000, 0x10000)]

    def part(number: int, data: bytes) -> bytes:
        header = bytearray(160)
        header[0x20], header[0x52] = 1, number
        header[0x54:0x58] = struct.pack("<I", len(data))
        header[0x5A:0x5F] = b"FLASH"
        return bytes(header) + data

    parts = [part(n, blocks[n ^ 1]) for n in range(4)]
    assert screen_tools._intel_split(parts) == image


# --- Award's menus in the extension module -----------------------------------------------------------


def test_award_menus_in_the_extension_module_are_told_by_their_title() -> None:
    texts = b"\0CMOS SETUP UTILITY\0" + b"STANDARD CMOS SETUP\0" * 9
    assert award_ext_setup.has_menus(lha_module(b"awardext.rom", texts) + bytes(64))
    assert not award_ext_setup.has_menus(lha_module(b"awardext.rom", texts[6:]) + bytes(64))
    assert not award_ext_setup.has_menus(lha_module(b"original.tmp", texts) + bytes(64))


# --- Acer's server board ---------------------------------------------------------------------------


def test_acers_server_board_is_known_by_the_registers_post_writes() -> None:
    written = {
        (0, 0): {0x74, 0x75, 0x76, 0x77, 0x92, 0x93, 0xE7},
        (0, 1): {4},
        (0, 2): {4},
        (15, 0): {0x90},
        (16, 0): {4},
        (17, 0): {4},
    }
    chips = acer_server.devices(written)
    assert chips is not None and acer_server.is_board(chips)
    assert not acer_server.is_board(None) and not acer_server.is_board({})
    assert acer_server.devices({**written, (15, 0): {0x41}}) is None
    del written[(17, 0)]
    assert acer_server.devices(written) is None


def test_the_csb5s_power_management_registers_read_back() -> None:
    index, data = acer_server.PM_PORTS
    code = b""
    for value in (0x3A, 0x12):
        code += b"\xba" + struct.pack("<H", index) + b"\xb0" + bytes((value,)) + b"\xee"
        code += b"\xba" + struct.pack("<H", data)
        code += b"\xec" + store_al(OUT + (value == 0x12)) if value == 0x3A else b"\xb0\x77\xee\xec"
    code = DS0 + code + store_al(OUT + 1) + HALT
    emu = bios_emu.BiosEmulator(rom(code))
    acer_server.fit(emu, bytes(0x20000))
    emu.run(0xF000, 0xFFF0)
    assert bytes(emu.uc.mem_read(OUT, 2)) == b"\0\x77"


def test_a_vesa_mode_can_be_set_where_the_video_bios_has_one() -> None:
    code = DS0 + b"\xb8\x02\x4f\xbb\x01\x01\xcd\x10" + b"\xa3" + struct.pack("<H", OUT) + HALT
    emu = bios_emu.BiosEmulator(rom(code))
    emu.vbe_info = True
    emu.run(0xF000, 0xFFF0)
    assert bytes(emu.uc.mem_read(OUT, 2)) == b"\x4f\x00"

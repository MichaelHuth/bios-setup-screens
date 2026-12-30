"""Compaq's and HP's setup programs (compaq_setup, compaq_portable), on images and screens made
here of our own bytes."""

from __future__ import annotations

import struct

import pytest

import bios_emu
import compaq_portable
import compaq_setup
import screen_tools
from encoders import lzss
from minirom import HALT, rom
from textscreen import Screen

# our own text, packed by an LZARI encoder written for this test
TEXT = b"Computer Setup, Computer Setup and more of Computer Setup: " + b"-" * 70 + b" end"
LZARI = bytes.fromhex(
    "c9157443a25225c1e58eabadd40a47d76c75d6ccfc9b3a30c6dd07fc3f1bdc9a6c964e77573a77ff957300"
)
SERVICE_AT = 0x80DE
SERVICE = (
    b"\x66\x81\xe4\xff\xff\0\0\x0e\x68\0\0\x68" + struct.pack("<H", SERVICE_AT) + b"\x68\0\xf0"
)


def packed(number: int, segment: int, size: int, data: bytes) -> bytes:
    head = compaq_setup.HEADER.pack(number * 4, segment, size, len(data))
    return compaq_setup.MAGIC + head[len(compaq_setup.MAGIC) :] + data


def screen_of(*lines: str) -> Screen:
    screen = Screen()
    for row, line in enumerate(lines):
        screen.write(0, row, line.encode("cp437"), 0x07)
    return screen


def test_the_modules_of_both_generations_are_unpacked() -> None:
    new = packed(1, 0x4000, len(TEXT), struct.pack("<I", len(TEXT)) + LZARI)
    old = packed(2, 0xE000, len(TEXT), lzss(TEXT))
    image = b"\xff" * 0x100 + new + old + b"\xff" * 0x100 + old
    chains = compaq_setup.chains(image)
    assert [[m[1:3] for m in chain] for chain in chains] == [
        [(1, 0x4000), (2, 0xE000)],
        [(2, 0xE000)],
    ]
    assert [m.data for m in compaq_setup.modules(image, chains[0])] == [TEXT, TEXT]


def test_a_module_that_claims_too_much_is_passed_over() -> None:
    image = bytearray(packed(1, 0x4000, 0x100, bytes(0x40)))
    struct.pack_into("<I", image, 15, 0x10000)  # (the packed size)
    assert not compaq_setup.chains(bytes(image))


def test_posts_table_of_defaults_keeps_copies_and_masks() -> None:
    code = b"\xbe\x40\0\xb9\0\x90\x8e\xc1\xbf\0\x10\xbb\0\x20\xb9\0\x01\x8a\x04\x46\x3c\xff\x74\x2d"
    records = b"\xff\0" + b"\0\x12" + b"\x55\0" + b"\xaa\xf0\x05" + b"\0\0" * 252
    module = compaq_setup.Module(0, 1, 0x9000, code.ljust(0x40, b"\x90") + records)
    new = compaq_setup.table_defaults([module], bytes(range(0x77, 0x7B)) + b"\xee" * 252)
    assert new is not None and new[:4] == b"\x77\x12\x77\x75" and not any(new[4:])
    assert compaq_setup.table_defaults([module._replace(data=b"")], b"") is None


def test_the_open_list_and_its_dialog_are_found() -> None:
    screen = screen_of(
        "            Setup Utility",
        "  File  Storage  Security  ",
        "  ┌───────────┐",
        "  │ One Thing │",
        "  ├───────────┤",
        "  │ Other   ╒═ One Thing ═╕",
        "  └─────────│ Lamp   On   │",
        "            └─────────────┘",
    )
    assert compaq_setup.menu_entries(screen)[0] == (3, "One Thing")
    box = compaq_setup.find_box(screen)
    assert box is not None and (box.title, box.top, box.bottom) == ("One Thing", 5, 7)


def test_only_the_roms_own_values_stay_in_a_dialog() -> None:
    measured = compaq_setup.measured
    assert not measured("System Information", "  System BIOS   686Z9 v1.23 ")
    assert measured("System Information", "  Memory   64 MB ") == [(8, 17)]
    assert measured("System Information", "  System BIOS   \xa0  \xa0 ") == [(13, 21)]
    assert measured("System IDs", " Tag [abc]") == [(6, 9)]
    assert not measured("Power-On Options", "  POST Mode   QuickBoot ")


def test_the_portables_windows_and_measured_values_are_found() -> None:
    text = screen_of(
        "  Date . . . . . .  01-01-94",
        "  Diskette Boot  .  Enabled",
        " ╔═══════════════╗",
        " ║ Parallel Port ║",
        " ╟───────────────╢",
        " ║   LPT1        ║",
        " ║ Enter  Esc    ║",
        " ╚═══════════════╝",
    ).text()
    assert compaq_portable.measured(text) == [(0, 20, 28)]
    (box,) = compaq_portable.boxes(text)
    assert (box.title, box.entries, box.top, box.bottom) == ("Parallel Port", ["LPT1"], 2, 7)
    assert not compaq_portable.is_portable(rom(HALT))


def utility_image() -> bytes:
    """A server's ROM: the runtime BIOS, its boot block, and our small menu as a module."""
    lines = b" ROM Based Setup Utility \r\nSystem State Settings\0", b"[ ] Our Switch\0"
    code = b"\x8c\xc8\x8e\xd8\x8e\xc0\x68\0\xf0\x0f\xa1\xfe\x06\0\x08"
    code += b"\xb8\x03\0\xcd\x10"  # mov ax,3 ; int 10h
    code += b"\xbe\0\x01\xe8\x15\0"  # mov si,first text ; call print
    code += b"\xb4\0\xcd\x16\x80\xfc\x1c\x75\xf7"  # (until Enter)
    code += b"\xbe\x80\x01\xe8\x06\0"  # mov si,second text ; call print
    code += b"\xb4\0\xcd\x16\xeb\xfa"
    code += b"\xac\x08\xc0\x74\x06\xb4\x0e\xcd\x10\xeb\xf5\xc3"  # print: lodsb ... int 10h ; ret
    module = code.ljust(0x100, b"\0") + lines[0].ljust(0x80, b"\0") + lines[1].ljust(0x80, b"\0")
    module += SERVICE
    block = bytearray(rom(HALT))
    block[compaq_setup.MARK_AT : compaq_setup.MARK_AT + 8] = compaq_setup.MARK
    block[SERVICE_AT] = 0xCB
    head = packed(1, 0xE000, len(module), lzss(module))
    return head.ljust(0x10000, b"\xff") + bytes(block) * 2


def test_a_servers_small_utility_is_run() -> None:
    image = utility_image()
    assert compaq_setup.is_compaq(image) == "utility"
    screens = {name: s.text() for name, s, _ in compaq_portable.ServerUtility(image).screens()}
    assert list(screens) == ["ROM Based Setup Utility", "System State Settings"]
    assert "Our Switch" in screens["System State Settings"]


def test_a_compaq_rom_without_a_setup_is_named() -> None:
    image = utility_image()[0x10000:]
    assert not compaq_setup.is_compaq(image)
    with pytest.raises(ValueError):
        compaq_setup.ComputerSetup(image)
    assert "no setup program was found" in screen_tools._unsupported_family(image)


def test_the_vga_planes_are_read_back_and_drawn_with_a_pitch() -> None:
    emu = bios_emu.BiosEmulator(rom(b"\xb8\x12\0\xcd\x10" + HALT))  # mode 12h
    emu.run(0xF000, 0xFFF0)
    emu.planes_read_back = True
    emu.vga_planes[2][0x100] = 0x5A
    emu.vga_gc[4] = 2
    emu._vga_read(emu.uc, 0, 0xA0100, 1, 0, None)
    assert emu.uc.mem_read(0xA0100, 1) == b"\x5a"


def test_a_page_of_the_dac_changes_the_colors() -> None:
    # INT 10h AX=1013h: BL=0 BH=1 (16 pages of 16 colors), BL=1 BH=1 (the second page)
    pages = b"\xb8\x13\x10\xbb\0\x01\xcd\x10\xb8\x13\x10\xbb\x01\x01\xcd\x10"
    plain = bios_emu.BiosEmulator(rom(b"\xb8\x03\0\xcd\x10" + HALT))
    paged = bios_emu.BiosEmulator(rom(b"\xb8\x03\0\xcd\x10" + pages + HALT))
    for emu in (plain, paged):
        emu.run(0xF000, 0xFFF0)
    assert (paged.dac_pages, paged.dac_page) == (True, 1)
    assert paged._palette() != plain._palette()

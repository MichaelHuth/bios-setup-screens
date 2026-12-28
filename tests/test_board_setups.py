"""The setups of single boards' own BIOSes (Fujitsu ICL, Apricot Trent, Dimension XPS Pro) and the
readers of Whizpro's, Insyde's and HP's setup tables, on images made here of our own bytes."""

from __future__ import annotations

import struct

import pytest

import bios_emu
import icl_setup
import screen_tools
from minirom import DS0, HALT, OUT, rom, store_al

ICL = bios_emu.ICL_MARK


def image_of(size: int, code: bytes = HALT, start: bytes = b"", mark: bytes = b"") -> bytes:
    """An image of a size with the code in its last 64 KB, bytes at its start and a mark."""
    image = bytearray(b"\xff" * (size - 0x10000) + rom(code))
    image[: len(start)] = start
    image[0x1000 : 0x1000 + len(mark)] = mark
    return bytes(image)


# --- the emulator: the boards' hardware --------------------------------------------------------


def test_two_reads_of_port_61h_in_a_row_see_the_same_refresh_bit() -> None:
    pair = bios_emu.PORT61_PAIR
    code = DS0 + pair + store_al(OUT) + pair + store_al(OUT + 1) + HALT
    emu = bios_emu.BiosEmulator(rom(code))
    emu.run(0xF000, 0xFFF0)
    first, second = emu.uc.mem_read(OUT, 2)
    assert (first ^ second) & 0x10  # (with a toggle for each read the second never changed)




def test_icls_flash_takes_commands_and_its_mode_set_notes_a_color_display() -> None:
    code = DS0 + b"\xc7\x06\x10\x04\x30\x00" + b"\xb8\x03\x00\xcd\x10" + HALT
    # (mov word [410h],30h: a monochrome card ; mov ax,3 ; int 10h)
    emu = bios_emu.BiosEmulator(image_of(0x20000, code, ICL))
    assert emu.intel_flash
    emu.run(0xF000, 0xFFF0)
    assert emu.uc.mem_read(0x410, 1)[0] & 0x30 == 0x20
    other = bios_emu.BiosEmulator(image_of(0x20000, code))
    assert not other.intel_flash
    other.run(0xF000, 0xFFF0)
    assert other.uc.mem_read(0x410, 1)[0] & 0x30 == 0x30


def test_icls_long_loops_without_interrupts_run_without_the_timers_hook(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    parked: list[str] = []
    park = bios_emu.BiosEmulator._park

    def noted(self: bios_emu.BiosEmulator, name: str) -> None:
        parked.append(name)
        park(self, name)

    monkeypatch.setattr(bios_emu.BiosEmulator, "_park", noted)
    code = b"\xb0\x36\xe6\x43\xb0\x00\xe6\x40\xe6\x40"  # (the timer's channel 0 runs)
    code += b"\xfa\x66\xb9" + struct.pack("<I", 100_000) + b"\x66\x49\x75\xfc" + HALT
    # (cli ; mov ecx,100000 ; dec ecx ; jnz)
    for start, expected in ((ICL, True), (b"", False)):
        parked.clear()
        emu = bios_emu.BiosEmulator(image_of(0x20000, code, start), timer_irq=True)
        emu.timer_slice = 20_000
        emu.run(0xF000, 0xFFF0)
        while emu.stopped_reason == "instruction limit reached":
            emu.resume()
        assert emu.uc.reg_read(bios_emu.UC_X86_REG_ECX) == 0
        assert ("irq0_hook" in parked) == expected


# --- images out of diskettes and programs ------------------------------------------------------


def test_an_ergopro_diskette_gives_the_image_whose_post_runs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    small, large = image_of(0x20000, start=ICL), image_of(0x40000, start=ICL)
    files = {"B56.BIN": large, "B58.BIN": small}
    monkeypatch.setattr(screen_tools, "_fat_files", lambda img: files)
    assert screen_tools._from_disk(b"") == small
    files["B56.BIN"] = image_of(0x40000)  # (not ICL's: the largest, as on any diskette)
    assert screen_tools._from_disk(b"") == files["B56.BIN"]








































def test_icl_is_told_by_its_first_bytes() -> None:
    assert icl_setup.is_icl(image_of(0x20000, start=ICL))
    assert not icl_setup.is_icl(image_of(0x20000, mark=ICL))

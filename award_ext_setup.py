"""
Capture the setup of an Award BIOS 4.51PG whose menus are in its extension module (AOpen's boards
of 1998-99 in several languages: AX5T), by running the whole ROM in the x86 emulator.

awardext.rom holds every text of the setup as a group of three - English, Chinese (Big5), German
- and the menu tables with them; the system BIOS, where award_setup reads the tables, has only the
interpreter. POST asks for DEL at its CMOS error pause; the main menu is walked as in the early
versions (award_emu_setup). F9 switches the language: it starts in English.
"""

from __future__ import annotations

import ami_setup
import award_emu_setup
import bios_emu
import lzh
from award_emu_setup import DEL, ESC

EXTENSION = "awardext.rom"
TITLE = b"CMOS SETUP UTILITY\0"


def _modules(rom: bytes) -> dict[str, bytes]:
    out = {}
    for m in lzh.find_modules(rom):
        packed = rom[m["data_start"] : m["data_start"] + m["packed"]]
        try:
            out[m["name"].lower()] = lzh.decompress(packed, m["size"], m["method"].encode())
        except (ValueError, IndexError):
            continue
    return out


def has_menus(rom: bytes) -> bool:
    """Whether the extension module has the setup's title."""
    return TITLE in _modules(rom).get(EXTENSION, b"")


class AwardExtSetup(award_emu_setup.AwardEmu):
    def __init__(self, rom: bytes):  # pylint: disable=super-init-not-called
        self.kind = "menu"
        emu = bios_emu.BiosEmulator(
            rom,
            cmos=ami_setup.default_cmos(),
            max_instructions=900_000_000,
            hints=b"".join(_modules(rom).values()),
            timer_irq=True,
        )
        if not emu.pci_devices:
            raise ValueError(f"this board's chipset is not emulated ({bios_emu.EMULATED})")
        emu.kbc_reset_in_place = True  # (POST leaves protected mode by a CPU reset)
        emu.max_seconds = 240
        emu.press_keys(ESC, when_text="Memory Test")
        screen = emu.run(0xF000, 0xFFF0)
        for _ in range(3):
            text = screen.text()
            if "SAVE & EXIT SETUP" in text or emu.stopped_reason not in award_emu_setup.WAITING:
                break
            emu.press_keys(DEL)
            screen = emu.resume()
        if "SAVE & EXIT SETUP" not in screen.text() or award_emu_setup.cursor(screen) is None:
            raise ValueError(f"the Award setup did not start (stopped: {emu.stopped_reason})")
        emu.max_instructions = 50_000_000
        self.emu, self.start, self.main = emu, emu.snapshot(), screen
        self.states = {}

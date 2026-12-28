"""
Capture the setup screens of Fujitsu ICL's own BIOS (ErgoPro PCs of 1996-97; the image starts with
"OKICL1", everything but POST's first part is packed) by running the whole ROM in the x86 emulator.

Worked out on the ErgoPro e452/e652 (BIOS B58, version 1.21: 430VX, PIIX3, Intel 28F001BX flash):
- the ROM names no PCI ID; bios_emu gives it the chipset POST programs (ICL_MARK);
- it reads port 61h twice in a row and looks at the second value (PORT61_PAIR), and finds the
  memory's size by the RAM seen again within a DRAM row;
- POST unpacks its modules in protected mode, writes its settings to the flash's parameter block
  and offers setup by itself, as the CMOS is empty;
- the setup has a menu "User Admin Info" and below it tabs, reached with Down and then Right.
The larger image of the ErgoPro x453/x653 (B56) stops with a POST error: it reads the size of its
memory modules over a serial bus on pins of the Super I/O chip, which is not modelled.
"""

from __future__ import annotations

import ami_setup
import bios_emu
from textscreen import Screen

SPACE = [0x39, 0xB9]
RIGHT = [0xE0, 0x4D, 0xE0, 0xCD]
DOWN = [0xE0, 0x50, 0xE0, 0xD0]
PROMPT, MENUS = "to enter setup mode", ["User", "Admin", "Info"]
WAITING = ("waiting for a key", "polling the keyboard")


def is_icl(rom: bytes) -> bool:
    return rom.startswith(bios_emu.ICL_MARK)


def _words(screen: Screen, row: int) -> list[str]:
    return screen.text().split("\n")[row].split()


class IclSetup:
    def __init__(self, rom: bytes):
        if not is_icl(rom):
            raise ValueError("not Fujitsu ICL's own BIOS")
        emu = bios_emu.BiosEmulator(
            rom,
            cmos=ami_setup.default_cmos(),
            max_instructions=3_000_000_000,
            timer_irq=True,
            ram_mb=8,
        )
        emu.hooking_video_rom()
        emu.kbc_reset_in_place = True
        screen = emu.run(0xF000, 0xFFF0)
        if PROMPT in screen.text():
            emu.press_keys(SPACE, paced=True)
            screen = emu.resume()
        if _words(screen, 0)[:3] != MENUS:
            raise ValueError(
                f"Fujitsu ICL's setup did not start (stopped: {emu.stopped_reason}); this board's "
                "POST needs hardware the emulator does not have"
            )
        self.emu, self.start, self.main = emu, emu.snapshot(), screen

    def screens(self) -> list[tuple[str, Screen, str]]:
        """[(menu and tab, screen, stop reason)]: every tab of every menu."""
        out = []
        for number, menu in enumerate(MENUS):
            self.emu.restore(self.start)
            screen = self._press(RIGHT * number) if number else self.main
            tabs = _words(screen, 1)
            for n, tab in enumerate(tabs):
                if n:
                    screen = self._press(DOWN + RIGHT if n == 1 else RIGHT)
                out.append((f"{menu} - {tab}", screen, self.emu.stopped_reason))
            if not tabs:
                out.append((menu, screen, self.emu.stopped_reason))
        return out

    def _press(self, keys: list[int]) -> Screen:
        self.emu.press_keys(keys, paced=True)
        return self.emu.resume()

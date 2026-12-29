"""
Capture the setup screens of Microtec's own BIOS (BIOS286S V1.3 of 1992, the Brazilian maker's 286
"MF286 S", in Portuguese) by running the whole ROM in the x86 emulator.

- POST's stack lies in the ROM while it adds up the ROM's bytes: what it pushes there is lost;
- its timer test waits for a tick within 65536 passes of a short loop;
- it wants the keyboard's own AAh (its power-on test passed) once it has enabled it;
- with an invalid CMOS it stops at a prompt: F2 opens the "Menu de Utilitarios" with a setup of
  the system and one of the hardware.
"""

from __future__ import annotations

import ami_setup
import bios_emu
from textscreen import Screen

MARK = b"Microtec Sistemas Ind. e Com. S.A."
F2 = [0x3C, 0xBC]
DOWN = [0xE0, 0x50, 0xE0, 0xD0]
ENTER = [0x1C, 0x9C]
PROMPT, MENU = "[F2]", "MENU DE UTILITARIOS"
PAGES = (("Setup do Sistema", 2), ("Setup de Hardware", 3))  # and their place in the menu
CHECKSUM = 0x2E  # the CMOS checksum's high byte
KEYBOARD_ENABLE, TEST_PASSED = 0xAE, 0xAA


def is_microtec(rom: bytes) -> bool:
    return MARK in rom and MENU.encode() in rom


class _Emulator(bios_emu.BiosEmulator):
    """With a keyboard whose power-on answer waits until the controller lets it send."""

    test_sent = False

    def _kbc_command(self, cmd: int) -> None:
        super()._kbc_command(cmd)
        if cmd == KEYBOARD_ENABLE and not self.test_sent:
            self.kbc_queue, self.test_sent = [TEST_PASSED], True


class MicrotecSetup:
    def __init__(self, rom: bytes):
        if not is_microtec(rom):
            raise ValueError("not Microtec's own BIOS")
        cmos = bytearray(ami_setup.default_cmos())
        cmos[CHECKSUM] ^= 0xFF
        emu = _Emulator(
            rom, cmos=bytes(cmos), max_instructions=2_000_000_000, timer_irq=True, ram_mb=2
        )
        emu.kbc_reset_in_place = True
        emu.protect_socket = True
        emu._protect()  # pylint: disable=protected-access
        emu.timer_slice = 60_000
        emu.max_seconds = 200
        screen = emu.run(0xF000, 0xFFF0)
        if PROMPT in screen.text():
            emu.press_keys(F2, paced=True)
            screen = emu.resume()
        if MENU not in screen.text():
            raise ValueError(f"Microtec's setup did not start (stopped: {emu.stopped_reason})")
        self.emu, self.start, self.main = emu, emu.snapshot(), screen

    def screens(self) -> list[tuple[str, Screen, str]]:
        """[(title, screen, stop reason)]: the menu and its two setups."""
        out = [("Menu de Utilitarios", self.main, self.emu.stopped_reason)]
        for title, place in PAGES:
            self.emu.restore(self.start)
            self.emu.press_keys(DOWN * place + ENTER, paced=True)
            screen = self.emu.resume()
            if title in screen.text():
                out.append((title, screen, self.emu.stopped_reason))
        return out

"""
Capture the built-in setup of Olivetti's own BIOS (PCS-11, a 386SX "Book Size" PC with the TOPCAT
chipset, Resident Diagnostics 2.07 of 1993) by running the whole ROM in the x86 emulator.

- the keyboard controller answers command 80h with the board's switches: bit 3 clear starts the
  factory's test over the serial port, bit 7 clear is the locked key;
- POST waits for F1 at an error by reading the keyboard's port itself, and with an empty CMOS
  opens the setup after a second F1;
- the setup is one page of pictures, each with its key.
"""

from __future__ import annotations

import ami_setup
import bios_emu
from textscreen import Screen

MARK, DIAGNOSTICS = b"Book Size 386 TOPCAT - SETUP", b"Resident Diagnostics"
READ_SWITCHES, SWITCHES = 0x80, 0x88
KEYBOARD_ENABLE = 0xAE
F1 = [0x3B, 0xBB]
PROMPT, TITLE = "Press F1 to continue", "B U I L T - I N"
WAITING = ("waiting for a key", "polling the keyboard")


def is_olivetti(rom: bytes) -> bool:
    return MARK in rom and DIAGNOSTICS in rom


class _Emulator(bios_emu.BiosEmulator):
    """With the board's switches in the keyboard controller, and F1 pressed at an error of
    POST's, which enables the keyboard and then polls the controller."""

    answered = False

    def _kbc_command(self, cmd: int) -> None:
        super()._kbc_command(cmd)
        if cmd == READ_SWITCHES:
            self.kbc_queue = [SWITCHES]
        elif cmd == KEYBOARD_ENABLE and not self.answered and PROMPT in self.screen().text():
            self.kbc_queue, self.answered = list(F1), True


class OlivettiSetup:
    def __init__(self, rom: bytes):
        if not is_olivetti(rom):
            raise ValueError("not Olivetti's own BIOS of the PCS-11")
        emu = _Emulator(
            rom,
            cmos=ami_setup.default_cmos(),
            max_instructions=3_000_000_000,
            timer_irq=True,
            ram_mb=2,
        )
        emu.hooking_video_rom()
        emu.kbc_reset_in_place = True
        emu.max_seconds = 300  # (its memory test waits for the refresh again and again)
        screen = emu.run(0xF000, 0xFFF0)
        if TITLE not in screen.text() and emu.stopped_reason in WAITING:
            emu.press_keys(F1, paced=True)
            screen = emu.resume()
        if TITLE not in screen.text():
            raise ValueError(f"Olivetti's setup did not start (stopped: {emu.stopped_reason})")
        self.emu, self.screen = emu, screen

    def screens(self) -> list[tuple[str, Screen, str]]:
        return [("Built-in Set-up", self.screen, self.emu.stopped_reason)]

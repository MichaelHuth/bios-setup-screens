"""
Capture the security options of Wang's PCs (Wang Exec, 386SX, 1991; a Phoenix "ROM BIOS PLUS"
1.10) by running the whole ROM in the x86 emulator. The setup of drives and memory was a program
on a diskette, but two screens are in the ROM. POST offers them without a word: before its error
messages it waits for a moment, and F3 opens the system administrator's options, F4 the user's.
Esc saves and lets POST wait again.
"""

from __future__ import annotations

import ami_setup
import bios_emu
from textscreen import Screen

MAKER = b"Wang Laboratories, Inc."
SCREENS = (  # title and key
    ("System Administrator Security Options", [0x3D, 0xBD]),
    ("System User Security Options", [0x3E, 0xBE]),
)
ESC = [0x01, 0x81]
MAX_POLLS = 6  # (POST looks for a key elsewhere, too)


def is_wang(rom: bytes) -> bool:
    return MAKER in rom and all(title.encode() in rom for title, _ in SCREENS)


class SecurityChip:
    """The chip that holds the passwords and options: a command at port 32h and its value at
    33h. 2Ah sets the number of a register, 2Ch reads or writes it; the others are its state."""

    COMMAND, DATA = 0x32, 0x33
    NUMBER, VALUE = 0x2A, 0x2C

    def __init__(self) -> None:
        self.registers = bytearray(256)  # empty: no password
        self.command = self.number = 0

    def connect(self, emu: bios_emu.BiosEmulator) -> None:
        emu.board_chips.update({self.COMMAND: self, self.DATA: self})

    def read(self, port: int) -> int:
        if port == self.COMMAND:
            return self.command
        return self.registers[self.number] if self.command == self.VALUE else 0

    def write(self, port: int, value: int) -> None:
        if port == self.COMMAND:
            self.command = value
        elif self.command == self.NUMBER:
            self.number = value
        elif self.command == self.VALUE:
            self.registers[self.number] = value


class WangSetup:
    def __init__(self, rom: bytes):
        if not is_wang(rom):
            raise ValueError("not a Wang BIOS with its security options")
        emu = bios_emu.BiosEmulator(
            rom,
            devices={},
            cmos=ami_setup.bad_cmos(),
            ram_mb=4,
            timer_irq=True,
            max_instructions=1_000_000_000,
        )
        emu.kbc_reset_in_place = True
        emu.max_seconds = 120
        SecurityChip().connect(emu)
        emu.run(0xF000, 0xFFF0)
        self.emu = emu
        self.pages = [self._open(title, key) for title, key in SCREENS]

    def _open(self, title: str, key: list[int]) -> tuple[str, Screen, str]:
        emu = self.emu
        for _ in range(MAX_POLLS):
            emu.press_keys(key)
            screen = emu.resume()
            if title in screen.text():
                reason = emu.stopped_reason
                emu.press_keys(ESC)
                emu.resume()
                return title, screen, reason
        raise ValueError(f"Wang's options did not open (stopped: {emu.stopped_reason})")

    def screens(self) -> list[tuple[str, Screen, str]]:
        return self.pages

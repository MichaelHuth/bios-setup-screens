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
And on the ErgoPro x453/x653 (B56, version 1.33, 256 KB):
- POST reads what its memory modules are from their SPD EEPROMs, over an I2C bus on two pins of
  the Super I/O chip (MemoryBus); without them it stops with three beeps;
- a controller in the power supply, on pins of the chip's other port, is not there: POST says so
  and goes on.

Before that ICL had another one of its own (Icl1992Setup; board AC41224, "ROM BIOS #18", version
2.15 of 1992): not packed, a menu bar of five pages. Its POST tests the memory above 1 MB without
opening the A20 gate it had closed at the keyboard controller, so on its board the gate is open
from elsewhere; behind a closed one the test overwrites POST's own stack.
"""

from __future__ import annotations

import ami_setup
import bios_emu
from textscreen import Screen

GPIO = 0x820  # where POST puts the Super I/O chip's general purpose pins: data, direction
CLOCK, DATA = 0x01, 0x04  # the I2C bus on the first port's pins 0 and 2
FIRST_MODULE = 0x50  # its address on the bus
SPACE = [0x39, 0xB9]
RIGHT = [0xE0, 0x4D, 0xE0, 0xCD]
DOWN = [0xE0, 0x50, 0xE0, 0xD0]
INS = [0xE0, 0x52, 0xE0, 0xD2]
MARK_1992, PROMPT_1992 = b"International Computers Limited 1992", "<Ins> for setup mode"
PAGES_1992 = ["Basic", "User", "Enhanced", "Security", "Info"]
PROMPT, MENUS = "to enter setup mode", ["User", "Admin", "Info"]
WAITING = ("waiting for a key", "polling the keyboard")


def is_icl(rom: bytes) -> bool:
    return rom.startswith(bios_emu.ICL_MARK)


def is_icl_1992(rom: bytes) -> bool:
    return MARK_1992 in rom and PROMPT_1992.encode() in rom


def _words(screen: Screen, row: int) -> list[str]:
    return screen.text().split("\n")[row].split()


class MemoryBus:
    """The Super I/O chip's first port of general purpose pins (as on National's PC87307: data
    and, one port up, a direction bit for each, 1 for output) and on it the I2C bus with the
    SPD EEPROM of one memory module. Pins that are inputs or open read as 1."""

    PORTS = (GPIO, GPIO + 1)

    def __init__(self, spd: bytes) -> None:
        self.spd = spd
        self.pins, self.direction = 0xFF, 0xFF
        self.clock, self.data = True, True  # the lines as the BIOS drives them
        self.answer = True  # and the data line as the EEPROM does
        # a byte is coming in ("address", "offset"), going out ("read") or nothing is for it
        self.state, self.bits, self.shift, self.offset = "idle", 0, 0, 0

    def read(self, port: int) -> int:
        if port != GPIO:
            return self.direction
        lines = 0xFF if self.answer else 0xFF & ~DATA
        return self.pins & self.direction | lines & ~self.direction & 0xFF

    def write(self, port: int, value: int) -> None:
        if port == GPIO:
            self.pins = value
        else:
            self.direction = value
        level = self.pins | ~self.direction
        clock, data = bool(level & CLOCK), bool(level & DATA)
        if self.clock and clock and data != self.data and self.answer:  # a start or stop
            self.state, self.bits = "idle" if data else "address", -1
        elif clock and not self.clock:
            self.shift = self.shift << 1 | data
        elif self.clock and not clock and self.state != "idle":
            self._next_bit()
        self.clock, self.data = clock, data

    def _next_bit(self) -> None:
        """The clock went low (after a start or an acknowledge before the first bit): eight
        bits and then the acknowledge."""
        reading = self.state == "read"
        if reading and self.bits == 8 and self.shift & 1:  # (not acknowledged: no more bytes)
            self.state, self.answer = "idle", True
            return
        self.bits += 1
        if self.bits == 8 and not reading:
            byte = self.shift & 0xFF
            if self.state == "address" and byte >> 1 != FIRST_MODULE:
                self.state = "idle"
                return
            self.answer = False
            if self.state == "address" and byte & 1:
                self.state, self.bits = "read", -1  # (the acknowledge, then its first bit)
            elif self.state == "address":
                self.state, self.bits = "offset", -1
            else:
                self.offset, self.bits = byte, -1
            return
        if self.bits == 9:  # (read on: the next byte)
            self.offset, self.bits = self.offset + 1, 0
        sends = reading and 0 <= self.bits < 8
        byte = self.spd[self.offset % len(self.spd)]
        self.answer = bool(byte >> 7 - self.bits & 1) if sends else True


class IclSetup:
    def __init__(self, rom: bytes):
        if not is_icl(rom):
            raise ValueError("not Fujitsu ICL's own BIOS")
        emu = bios_emu.BiosEmulator(
            rom,
            cmos=ami_setup.default_cmos(),
            max_instructions=3_000_000_000,
            timer_irq=True,
            ram_mb=8 if len(rom) == 0x20000 else 16,  # (the x453's module: at least 16 MB)
        )
        emu.board_chips.update(dict.fromkeys(MemoryBus.PORTS, MemoryBus(emu.spd[FIRST_MODULE])))
        emu.hooking_video_rom()
        emu.kbc_reset_in_place = True
        screen = emu.run(0xF000, 0xFFF0)
        if PROMPT in screen.text():
            emu.press_keys(SPACE, paced=True)
            screen = emu.resume()
        if _words(screen, 0)[:3] != MENUS:
            raise ValueError(
                f"Fujitsu ICL's setup did not start (stopped: {emu.stopped_reason}); its "
                "POST may need hardware the emulator does not have"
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


class Icl1992Setup:
    def __init__(self, rom: bytes):
        if not is_icl_1992(rom):
            raise ValueError("not ICL's own BIOS of 1992")
        emu = bios_emu.BiosEmulator(
            rom,
            cmos=ami_setup.default_cmos(),
            max_instructions=2_000_000_000,
            timer_irq=True,
            ram_mb=4,
        )
        emu.a20_fast = True
        emu.hooking_video_rom()
        emu.kbc_reset_in_place = True
        screen = emu.run(0xF000, 0xFFF0)
        if PROMPT_1992 in screen.text():
            emu.press_keys(INS, paced=True)
            screen = emu.resume()
        if _words(screen, 0)[: len(PAGES_1992)] != PAGES_1992:
            raise ValueError(f"ICL's setup did not start (stopped: {emu.stopped_reason})")
        self.emu, self.main = emu, screen

    def screens(self) -> list[tuple[str, Screen, str]]:
        """[(page, screen, stop reason)]: the pages of the menu bar."""
        out = [(PAGES_1992[0], self.main, self.emu.stopped_reason)]
        for page in PAGES_1992[1:]:
            self.emu.press_keys(RIGHT, paced=True)
            out.append((page, self.emu.resume(), self.emu.stopped_reason))
        return out

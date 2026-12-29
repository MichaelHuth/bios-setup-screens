"""
Capture the "Configuration Utility" of IBM's own BIOS of its home PCs (PS/1, Aptiva) by running the
whole ROM in the x86 emulator.

Worked out on a PS/1 2133A (BIOS 65G9499, 09/01/93, VLSI VL82C48x chipset) and an Aptiva 2144
(96G0926, 08/15/94, a chipset with registers at FC20h):
- without a valid CMOS POST writes the BIOS's own defaults, lists its errors in a window and
  offers the setup there: "Press Enter to run the Configuration Utility or Esc to continue";
- the setup's ports are those POST could switch on in the board's I/O chip and found to answer
  (IoPorts);
- its timer test waits less than half a second for the first interrupt;
- the PS/1's protected-mode test waits for two faults that Unicorn does not raise ("104 System
  Board Failure" stood in that window): ProtectionTest does.
"""

from __future__ import annotations

import re

from unicorn import UC_HOOK_CODE, Uc
from unicorn.x86_const import (
    UC_X86_REG_CR0,
    UC_X86_REG_DI,
    UC_X86_REG_ES,
    UC_X86_REG_GDTR,
)

import ami_setup
import bios_emu
from textscreen import Screen
from winbios_setup import SCANCODES

PROMPT = "Press Enter to run the"
TITLE = "Configuration Utility"
PAGE = re.compile(r"Page (\d+) of (\d+)")
TICK = 100_000  # instructions in a timer tick
MAX_PAGES = 9
RAM_MB = 4  # (POST tests all of it several times)


def is_ibm(rom: bytes) -> bool:
    """IBM's own BIOS on one of the two chipsets the emulator knows its shadow RAM of."""
    chipset = bios_emu.VL48X_IBM in rom or bios_emu.IBM_FC2F in rom
    return b"(C) COPYRIGHT IBM CORPORATION 1981, 199" in rom and chipset


class IoPorts:
    """The serial and parallel ports of an I/O chip, at the addresses its registers give them.
    They only hold what is written to them, as POST's tests for them ask (the serial ones as
    with their loopback switched on)."""

    SERIAL, PARALLEL = (0x3F8, 0x2F8, 0x3E8, 0x2E8), (0x378, 0x3BC, 0x278)
    INDEX = 0  # its index port; the data port follows
    PORTS = (
        *(base + i for base in SERIAL for i in range(8)),
        *(base + i for base in PARALLEL for i in range(3)),
    )

    def __init__(self) -> None:
        self.index = 0
        self.registers = bytearray(256)
        self.latches: dict[tuple[int, int], int] = {}

    def connect(self, emu: bios_emu.BiosEmulator) -> None:
        ports = (self.INDEX, self.INDEX + 1, *self.PORTS)
        emu.board_chips.update(dict.fromkeys(ports, self))

    def bases(self) -> tuple[int, int, int]:
        """The addresses of the parallel port and the two serial ports (0: switched off)."""
        raise NotImplementedError

    def _latch(self, port: int) -> tuple[int, int] | None:
        """(device, register) that answers at a port."""
        for device, base in enumerate(self.bases()):
            if base and base <= port < base + (8 if device else 3):
                register = port - base
                if device and register < 2 and self.latches.get((device, 3), 0) & 0x80:
                    register += 8  # (the divisor in place of data and interrupt enable)
                return device, register
        return None

    def read(self, port: int) -> int:
        if port == self.INDEX:
            return self.index
        if port == self.INDEX + 1:
            return self.registers[self.index]
        latch = self._latch(port)
        if latch is None:
            return 0xFF
        if latch[0] and latch[1] == 5:  # a serial port's line status: nothing left to send
            return 0x60
        return self.latches.get(latch, 0)

    def write(self, port: int, value: int) -> None:
        if port == self.INDEX:
            self.index = value
        elif port == self.INDEX + 1:
            self.registers[self.index] = value
        elif (latch := self._latch(port)) is not None:
            # (the interrupt enable register has four bits: the Aptiva's POST looks)
            self.latches[latch] = value & 0x0F if latch[0] and latch[1] == 1 else value


class Pc8733x(IoPorts):
    """National's PC8733x (PS/1): register 0 switches the ports on (bit 0 parallel, 1 and 2
    serial), register 1 places them (bits 0-1, 2-3 and 4-5)."""

    INDEX = 0x398

    def bases(self) -> tuple[int, int, int]:
        on, where = self.registers[0], self.registers[1]
        return (
            (*self.PARALLEL, 0)[where & 3] if on & 1 else 0,
            self.SERIAL[where >> 2 & 3] if on & 2 else 0,
            self.SERIAL[where >> 4 & 3] if on & 4 else 0,
        )


class AptivaIo(IoPorts):
    """The Aptiva 2144's chip as its BIOS uses it: opened by AAh and closed by 55h at the index
    port; register C0h switches the ports on (bits 1 and 2 serial, 3 parallel), the same bits
    of C1h choose the first or second address of each."""

    INDEX = 0x108

    def bases(self) -> tuple[int, int, int]:
        on, first = self.registers[0xC0], self.registers[0xC1]
        return (
            (0x378 if first & 8 else 0x278) if on & 8 else 0,
            (0x3F8 if first & 2 else 0x3E8) if on & 2 else 0,
            (0x2F8 if first & 4 else 0x2E8) if on & 4 else 0,
        )


class ProtectionTest:
    """Two steps of the protected-mode test provoke a fault through the descriptor 48h, which
    the CPU raises and Unicorn does not (it checks neither limits nor read-only segments), and
    wait for the exception handler's answer (in al,8Ah / and al,al / loopne): a word read above
    a segment's limit (mov ax,es:[di]) and a write to a read-only one (mov byte es:[si],0)."""

    READ = bytes.fromhex("268b052bc9e48a22c0e0fa"), 2  # (its size)
    WRITE = bytes.fromhex("26c604002bc9e48a22c0e0fa"), 0

    def __init__(self, rom: bytes):
        self.rom = rom[-0x10000:]

    def connect(self, emu: bios_emu.BiosEmulator) -> None:
        for code, size in (self.READ, self.WRITE):
            if self.rom.count(code) == 1:
                pc = 0xF0000 + self.rom.find(code)
                emu.uc.hook_add(UC_HOOK_CODE, self._access, (emu, size), pc, pc)

    @staticmethod
    def _access(uc: Uc, _pc: int, _size: int, user: tuple[bios_emu.BiosEmulator, int]) -> None:
        emu, read = user
        selector = uc.reg_read(UC_X86_REG_ES)
        if not uc.reg_read(UC_X86_REG_CR0) & 1 or selector & 4:
            return
        entry = uc.mem_read(uc.reg_read(UC_X86_REG_GDTR)[1] + (selector & ~7), 8)
        above = uc.reg_read(UC_X86_REG_DI) + read - 1 > (entry[0] | entry[1] << 8)
        if above if read else not entry[5] & 2:  # (a 286's limit: 16 bits; bit 1: writable)
            emu.protection_fault()


class NoDisk:
    """An IDE connector without a drive: data line 7 is pulled down, so that no drive seems to
    be busy (POST waits up to half a minute for a busy one)."""

    PORTS = (*range(0x1F0, 0x1F8), 0x3F6)

    def read(self, port: int) -> int:
        return 0x7F

    def write(self, port: int, value: int) -> None:
        pass


class IbmSetup:
    def __init__(self, rom: bytes):
        if not is_ibm(rom):
            raise ValueError("not an IBM PS/1 BIOS with its Configuration Utility")
        emu = bios_emu.BiosEmulator(
            rom,
            cmos=ami_setup.bad_cmos(),
            ram_mb=RAM_MB,
            timer_irq=True,
            max_instructions=3_000_000_000,
        )
        emu.kbc_reset_in_place, emu.timer_slice, emu.fdc_drives = True, TICK, 1
        emu.max_seconds = 240  # (the instructions decide, not how busy the machine is)
        (AptivaIo if bios_emu.IBM_FC2F in rom else Pc8733x)().connect(emu)
        emu.board_chips.update(dict.fromkeys(NoDisk.PORTS, NoDisk()))
        ProtectionTest(rom).connect(emu)
        screen = emu.run(0xF000, 0xFFF0)
        if PROMPT in screen.text():
            screen = self._key(emu, "enter")
        if TITLE not in screen.text() or not PAGE.search(screen.text()):
            raise ValueError(f"IBM's setup did not start (stopped: {emu.stopped_reason})")
        self.emu, self.screen = emu, screen

    @staticmethod
    def _key(emu: bios_emu.BiosEmulator, name: str) -> Screen:
        emu.press_keys(SCANCODES[name])
        return emu.resume()

    def screens(self) -> list[tuple[str, Screen, str]]:
        """Its pages, one after the other with Page Down."""
        found: list[tuple[str, Screen, str]] = []
        screen = self.screen
        for _ in range(MAX_PAGES):
            page = PAGE.search(screen.text())
            if page is None or len(found) >= int(page[1]):
                break
            title = TITLE if page[1] == "1" else f"{TITLE} ({page[1]})"
            found.append((title, screen, self.emu.stopped_reason))
            if page[1] == page[2]:
                break
            screen = self._key(self.emu, "pgdn")
        return found

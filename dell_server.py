"""
Dell's PowerEdge 1600SC (ServerWorks Grand Champion SL, about 2003-04) as far as its Phoenix "ROM
BIOS PLUS" uses the board: a latch, the south bridge's power management registers and its SMBus.
The setup itself is that of the OptiPlex (dell_setup).
"""

from __future__ import annotations

import bios_emu

MARK = bios_emu.DELL_SERVER
# "mov eax,80000174h", the PCI address of the DDR training engine (0:0.1 74h): a boot block that
# sets up this host bridge (the ROM names no PCI IDs in the clear)
GRAND_CHAMPION_CODE = bytes.fromhex("66B874010080")
LATCH = 0xF0
PM_PORTS = (0xCD6, 0xCD7)


def devices(rom: bytes) -> dict[tuple[int, int], bytearray] | None:
    """The chipset of a PowerEdge BIOS, None if the ROM is not one or its chipset not known."""
    if MARK in rom and GRAND_CHAMPION_CODE in rom:
        return bios_emu.grand_champion_devices()
    return None


class ServerChips:
    """Registers that read back as written, 0 at first:
    - the latch at F0h, bit 7 set by POST once it has set up the chipset (a hard reset clears it:
      see bios_emu's CF9h; found set at the start, POST resets the board, over and over);
    - the south bridge's power management registers behind CD6h/CD7h (14h and 15h carry the
      values of Dell's SMI services, B0h = 67h reads the NVRAM: 0 is an empty one)."""

    def __init__(self) -> None:
        self.latch = self.index = 0
        self.registers = bytearray(256)

    def read(self, port: int) -> int:
        if port == LATCH:
            return self.latch
        return self.index if port == PM_PORTS[0] else self.registers[self.index]

    def write(self, port: int, value: int) -> None:
        if port == LATCH:
            self.latch = value
        elif port == PM_PORTS[0]:
            self.index = value
        else:
            self.registers[self.index] = value


def fit(emu: bios_emu.BiosEmulator) -> None:
    """Makes the emulated PC the server board."""
    emu.board_chips.update(dict.fromkeys((LATCH, *PM_PORTS), ServerChips()))
    emu.serverworks = True  # (shadow control in the host's 73h)
    # the south bridge's SMBus host (its base: 0Fh.0 90h) is that of the PIIX4: a block goes
    # through a buffer and ends with INTR, no BYTE_DONE in between
    emu.smbus[0x0D] |= 0x02
    emu.cf9_resets_in_place = 3  # (it sets up its PCI-X bridge, then resets once)
    # an input: a processor is in socket 1 (low; "not installed" and a halt otherwise)
    emu.io_reads[0x887] = 0xFD

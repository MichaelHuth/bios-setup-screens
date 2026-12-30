"""
Acer's server board with ServerWorks' Grand Champion LE (sold by AOpen as the M51SLG, 2002-03),
whose BIOS has Acer's "Setup Utility": what acer_setup's emulated PC needs to be that board.

- the host at 0:0 (three functions) with its DDR training engine, two PCI-X bridges at 0:10h and
  0:11h, the CSB5 south bridge at 0:0Fh. The ROM addresses them by their numbers: the IDs are
  those of public PCI ID lists;
- its memory is a pair of registered DDR DIMMs with ECC (beeps and a halt without them), 32 MB
  each at least;
- the boot block starts its diskette recovery when bit 6 of the CSB5's power management register
  3Ah (behind CD6h/CD7h) is set;
- the main BIOS asks the local APIC's base register whether its processor is the one that boots,
  and halts the others. The emulated CPU reads 0 there.
"""

from __future__ import annotations

import re
from typing import Any

from unicorn import UC_HOOK_CODE, Uc
from unicorn.x86_const import (
    UC_X86_REG_EAX,
    UC_X86_REG_EDX,
    UC_X86_REG_IP,
)

import bios_emu

RAM_MB = 128
HOST = 0x0014
PM_PORTS = (0xCD6, 0xCD7)
APIC_BASE = bytes.fromhex("66B91B0000000F32")  # mov ecx,1Bh / rdmsr
BOOT_PROCESSOR = 0xFEE00900  # (enabled, bit 8: the bootstrap processor)


def devices(
    written: dict[tuple[int, int], set[int]],
) -> dict[tuple[int, int], bytearray] | None:
    """The chipset by the registers POST wrote (see acer_setup.chipset_devices): the training
    engine's, DRAM and buffer registers of the host, the CSB5's SMBus base, both bridges."""
    host = written.get((0, 0), set())
    if not ({*range(0x74, 0x78), 0x92, 0x93, 0xE7} <= host and 0x90 in written.get((15, 0), set())):
        return None
    if not {(0, 1), (0, 2), (16, 0), (17, 0)} <= written.keys():
        return None
    chips = {
        (0, fn): bios_emu.pci_config(0x1166, HOST, 0x060000, 0x33, header=0 if fn else 0x80)
        for fn in range(3)
    }
    chips[(2, 0)] = bios_emu.pci_config(0x1234, 0x1111, 0x030000)  # (QEMU's standard VGA)
    chips[(15, 0)] = bios_emu.pci_config(0x1166, 0x0201, 0x060100, 0x93, header=0x80)
    chips[(15, 1)] = bios_emu.pci_config(0x1166, 0x0212, 0x01018A, 0x93)
    chips[(15, 2)] = bios_emu.pci_config(0x1166, 0x0220, 0x0C0310, 5)
    chips[(15, 3)] = bios_emu.pci_config(0x1166, 0x0225, 0x060100, 0)
    for bridge in (16, 17):
        chips[(bridge, 0)] = bios_emu.pci_config(0x1166, 0x0101, 0x060000, 5, header=0x80)
    return chips


def is_board(chips: dict[tuple[int, int], bytearray] | None) -> bool:
    ids = bytes(chips.get((0, 0), b"")[0:4]) if chips is not None else b""
    return ids == b"\x66\x11" + HOST.to_bytes(2, "little")


class PowerManagement:
    """The CSB5's power management registers: they read back as written, 0 at first."""

    def __init__(self) -> None:
        self.index, self.registers = 0, bytearray(256)

    def read(self, port: int) -> int:
        return self.index if port == PM_PORTS[0] else self.registers[self.index]

    def write(self, port: int, value: int) -> None:
        if port == PM_PORTS[0]:
            self.index = value & 0xFF
        else:
            self.registers[self.index] = value & 0xFF


def _boot_processor(uc: Uc, _address: int, _size: int, _user: Any) -> None:
    """In place of the RDMSR."""
    uc.reg_write(UC_X86_REG_EAX, BOOT_PROCESSOR)
    uc.reg_write(UC_X86_REG_EDX, 0)
    uc.reg_write(UC_X86_REG_IP, uc.reg_read(UC_X86_REG_IP) + 2 & 0xFFFF)


def fit(emu: bios_emu.BiosEmulator, rom: bytes) -> None:
    """Makes the emulated PC the server board."""
    emu.serverworks = emu.csb5 = True
    emu.board_chips.update(dict.fromkeys(PM_PORTS, PowerManagement()))
    spd = bios_emu.registered_ddr_spd(RAM_MB // 2)
    emu.spd, emu.spd_asked = {0x50: spd, 0x51: spd}, True
    for found in re.finditer(re.escape(APIC_BASE), rom[-0x20000:]):
        at = 0xE0000 + found.end() - 2
        emu.uc.hook_add(UC_HOOK_CODE, _boot_processor, None, at, at)

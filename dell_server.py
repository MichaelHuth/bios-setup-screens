"""
Dell's PowerEdge servers of about 2000-04 with ServerWorks chipsets (PowerEdge 2500, 1600SC), as
far as their Phoenix "ROM BIOS PLUS" uses the board: a latch, the south bridge's power management
registers, the Super I/O's and the memory. The setup itself is that of the OptiPlex (dell_setup).
The PowerEdge 840/860 (Intel 3000), the Dimension 5000 (945G) and the XPS (P965) are in dell_3000.
"""

from __future__ import annotations

import bios_emu
from bios_emu import pci_config
import dell_3000

MARK = bios_emu.DELL_SERVER
# "mov eax,<PCI address>" for a register of the host bridge that only this chipset's boot block
# sets up: the DDR training engine of the Grand Champion SL (0:0.1 74h) and 0:0.2 74h of the
# CNB20HE (the PowerEdge 2500 names no PCI IDs in the clear)
GRAND_CHAMPION_CODE = bytes.fromhex("66B874010080")
CNB20HE_CODE = bytes.fromhex("66B874020080")
LATCH = 0xF0
PM_PORTS = (0xCD6, 0xCD7)
SUPER_IO_PORTS = (0x500, 0x501)


def _cnb20he_devices() -> dict[tuple[int, int], bytearray]:
    """The CNB20HE as four host bridges, the CSB5 south bridge at 0Fh and a PCI VGA card. The IDs
    are those of public PCI ID lists, not of the ROM; the revisions and the VGA card are guesses."""
    chips = {}
    for fn in range(4):
        host = pci_config(0x1166, 0x0008, 0x060000, 0x23 if fn == 0 else 1, 0x80 if fn == 0 else 0)
        chips[(0, fn)] = host
    chips[(2, 0)] = pci_config(0x1234, 0x1111, 0x030000)  # (QEMU's standard VGA)
    chips[(15, 0)] = pci_config(0x1166, 0x0201, 0x060100, 0x92, header=0x80)
    chips[(15, 1)] = pci_config(0x1166, 0x0212, 0x01018A, 0x92)
    chips[(15, 2)] = pci_config(0x1166, 0x0220, 0x0C0310, 5)
    chips[(15, 3)] = pci_config(0x1166, 0x0225, 0x060100, 0)
    return chips


def devices(rom: bytes) -> dict[tuple[int, int], bytearray] | None:
    """The chipset of a PowerEdge BIOS, None if the ROM is not one or its chipset not known."""
    if (board := dell_3000.board_of(rom)) is not None:
        return dell_3000.devices(board)
    if MARK not in rom:
        return None
    if CNB20HE_CODE in rom:
        return _cnb20he_devices()
    if GRAND_CHAMPION_CODE in rom:
        return bios_emu.grand_champion_devices()
    return None


def ram_mb(server: dict[tuple[int, int], bytearray] | None) -> int:
    """(64 MB: with less POST still sizes 64 MB and reports memory errors)"""
    return dell_3000.RAM_MB if _is_3000(server) else 64


def _is_3000(server: dict[tuple[int, int], bytearray] | None) -> bool:
    hosts = [board.host.to_bytes(2, "little") for board in dell_3000.BOARDS.values()]
    return server is not None and server[(0, 0)][2:4] in hosts


class ServerChips:
    """Registers that read back as written, 0 at first:
    - the latch at F0h, bit 7 set by POST once it has set up the chipset (a hard reset clears it:
      see bios_emu's CF9h; found set at the start, POST resets the board, over and over);
    - the CSB5's power management registers behind CD6h/CD7h (14h and 15h carry the values of
      Dell's SMI services, B0h = 67h reads the NVRAM: 0 is an empty one);
    - the power management device of the PC97317 Super I/O, at 500h/501h: bit 7 of PMC2 (index
      3), "valid multiplier clock status", reads 1: the clock is stable."""

    def __init__(self) -> None:
        self.latch = 0
        self.index = dict.fromkeys((PM_PORTS[0], SUPER_IO_PORTS[0]), 0)
        self.registers = {PM_PORTS[0]: bytearray(256), SUPER_IO_PORTS[0]: bytearray(256)}

    def read(self, port: int) -> int:
        if port == LATCH:
            return self.latch
        if port in self.index:
            return self.index[port]
        index = self.index[port - 1]
        status = 0x80 if port == SUPER_IO_PORTS[1] and index == 3 else 0
        return self.registers[port - 1][index] | status

    def write(self, port: int, value: int) -> None:
        if port == LATCH:
            self.latch = value
        elif port in self.index:
            self.index[port] = value
        else:
            self.registers[port - 1][self.index[port - 1]] = value


def fit(emu: bios_emu.BiosEmulator) -> None:
    """Makes the emulated PC the server board."""
    if _is_3000(emu.pci_devices):
        dell_3000.fit(emu)
        return
    ports = (LATCH, *PM_PORTS, *SUPER_IO_PORTS)
    emu.board_chips.update(dict.fromkeys(ports, ServerChips()))
    emu.serverworks = True  # (shadow control in the host's 73h)
    # the CSB5's SMBus host (its base: 0Fh.0 90h) is that of the PIIX4: a block goes through a
    # buffer and ends with INTR, no BYTE_DONE in between
    emu.smbus[0x0D] |= 0x02
    emu.cf9_resets_in_place = 3  # (the 1600SC sets up its PCI-X bridge, then resets once)
    # an input of the Super I/O tells that a processor is in socket 1 (low; "not installed" and
    # a halt otherwise): 887h bit 1 (PowerEdge 1600SC), 834h bit 0 (PowerEdge 2500)
    if bytes(emu.pci_devices[(0, 0)][2:4]) != b"\x08\x00":
        emu.io_reads[0x887] = 0xFD
    else:
        emu.io_reads[0x834] = 0xFE
        # the CNB20HE's memory is interleaved: a pair of registered PC133 DIMMs with ECC, each
        # half of the RAM
        spd = bios_emu.registered_sdram_spd(emu.ram_top >> 21)
        emu.spd, emu.spd_asked = {0x50: spd, 0x51: spd}, True

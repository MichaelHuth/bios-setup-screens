"""The board of the PowerEdge 2100 (PhoenixBIOS 4.05 by Dell, 1998): 440FX with Intel's 82375
EISA bridge, a chip of Dell's behind the ports E8h (index) and E9h (data)."""

from __future__ import annotations

import bios_emu

# "mov ecx,4000h / mov esi,FFFC0000h / mov edi,70000h / rep movsd": POST runs the lower 64 KB of
# the BIOS from RAM; the setup, at FFFB0000h, follows to 40000h
COPY_TO_RAM = bytes.fromhex("66B90040000066BE0000FCFF66BF00000700F3676626A5")
CPU_JUMPERS = 0xE4  # bits 6 and 7: 10 is 180 MHz, 01 200 MHz, any other stops POST
PENTIUM_PRO = 0x619  # (POST stops at one below sA1, 617h)


class Registers:
    """Dell's chip: what is written stays (register 7, bit 4 set: the power was lost, POST
    clears it and resets)."""

    PORTS = (0xE8, 0xE9)

    def __init__(self) -> None:
        self.index, self.values = 0, bytearray(256)

    def read(self, port: int) -> int:
        return self.values[self.index] if port == 0xE9 else self.index

    def write(self, port: int, value: int) -> None:
        if port == 0xE9:
            self.values[self.index] = value
        else:
            self.index = value


class Jumpers:
    def read(self, port: int) -> int:
        del port
        return 0x80

    def write(self, port: int, value: int) -> None:
        pass


def whole_flash(data: bytes, end: int) -> bytes:
    """The 512 KB below 4 GB from the 384 KB (video and SCSI BIOS, setup, BIOS) that end there in
    Dell's flash program: they start at FFF80000h, as the BIOS names them; its last 128 KB, with
    the reset vector, show at the top as well."""
    return data[end - 0x60000 : end] + data[end - 0x20000 : end]


def is_poweredge_2100(rom: bytes) -> bool:
    return len(rom) == 0x80000 and COPY_TO_RAM in rom


def emulator(rom: bytes, cmos: bytes) -> bios_emu.BiosEmulator:
    emu = bios_emu.BiosEmulator(
        rom,
        cmos=cmos,
        max_instructions=600_000_000,
        timer_irq=True,
        ram_mb=16,
        devices={
            (0, 0): bios_emu.pci_config(0x8086, 0x1237, 0x060000, 2),
            (15, 0): bios_emu.pci_config(0x8086, 0x0482, 0x060200, 5),
        },
    )
    emu.reset_edx = PENTIUM_PRO
    emu.intel_flash = True  # (POST erases and fills its EISA data, and waits for the status)
    emu.board_chips.update(dict.fromkeys(Registers.PORTS, Registers()))
    emu.board_chips[CPU_JUMPERS] = Jumpers()
    return emu

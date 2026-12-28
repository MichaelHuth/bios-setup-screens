"""
Dell's PowerEdge 840 and 860 (Intel 3000 with an ICH7; one BIOS for both, 2008) as far as their
Phoenix "ROM BIOS PLUS" uses the board. Straps tell it the model; here it is the 860, whose
riser slot may be empty (the 840 stops without a device on the bus behind it).

The PCI IDs are those of public lists (the ROM names none in the clear); the registers follow
Linux's i3000_edac and coreboot's i945, the closest documented relative.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from unicorn import UC_HOOK_MEM_READ, UC_HOOK_MEM_WRITE, UC_MEM_WRITE, Uc

import bios_emu

if TYPE_CHECKING:
    from bios_emu import BiosEmulator

HOST = 0x2778
# "mov eax,0FED14001h", the memory controller's registers (0:0.0 44h): the boot block sets it
HOST_CODE = bytes.fromhex("66B80140D1FE")
RAM_MB = 256  # (one small DDR2 DIMM)
MCH, MCH_SIZE = 0xFED14000, 0x4000
CLOCK_START = MCH + 0xC09  # bit 1 starts a frequency change
STROBE_DELAYS = (MCH + 0x340, MCH + 0x3C0)  # a byte per group of data lines, channel 0 and 1
STROBE_RESULT = MCH + 0x4EC
CHIPSET_SPACE, TPM, TPM_SIZE = 0xFED00000, 0xFED40000, 0x1000
# the status ports of the two KCS interfaces of the management controller (BMC): for POST, SMM
KCS_STATUS = (0xCAC, 0xCA4)
# GPIO inputs (base 880h, set by the boot block): 38h bits 7-6 (0) and 0Fh bit 6 (1) say 860
MODEL_STRAPS = {0x8B8: 0x00, 0x88F: 0x40}
MARKERS = range(0xE8, 0xEC)


def devices() -> dict[tuple[int, int], bytearray]:
    """The host bridge with its PCI Express port and the ICH7's functions that POST sets up."""
    pci = bios_emu.pci_config
    return {
        (0, 0): pci(0x8086, HOST, 0x060000),
        (1, 0): pci(0x8086, 0x2779, 0x060400, header=1),
        (28, 0): pci(0x8086, 0x27D0, 0x060400, header=0x81),
        (28, 4): pci(0x8086, 0x27E0, 0x060400, header=0x81),
        (28, 5): pci(0x8086, 0x27E2, 0x060400, header=0x81),
        (30, 0): pci(0x8086, 0x244E, 0x060401, header=1),
        (31, 0): pci(0x8086, 0x27B8, 0x060100),
        (31, 1): pci(0x8086, 0x27DF, 0x01018A),
        (31, 3): pci(0x8086, 0x27DA, 0x0C0500),
    }


def ddr2_spd() -> bytes:
    """An unbuffered DDR2-533 DIMM with ECC, 256 MB in one rank (13 rows, 10 columns, 4 banks,
    x8 chips), with JEDEC's usual timings."""
    spd = bytearray(256)
    spd[:46] = bytes.fromhex(
        "80 08 08 0D 0A 60 48 00 05 3D 50 02 82 08 08 00 0C 04 38 01 02 00 03 3D 50 50 60"
        "3C 1E 3C 2D 40 25 37 10 22 3C 1E 1E 00 00 3C 4B 80 1E 28"
    )
    spd[62] = 0x12
    spd[63] = sum(spd[:63]) & 0xFF
    return bytes(spd)


class PostMarkers:
    """Ports E8h-EBh, where POST writes the name of each step ("iMP "): its code is unpacked by
    then. The step that reads the processor's clock comes too early for the POST codes."""

    def __init__(self, emu: BiosEmulator) -> None:
        self.emu = emu

    def __deepcopy__(self, _memo: dict[int, object]) -> PostMarkers:
        return self  # (nothing to keep in a snapshot, and the emulator cannot be copied)

    def read(self, _port: int) -> int:
        return 0xFF

    def write(self, port: int, _value: int) -> None:
        if port == MARKERS[-1] and self.emu.msr_patches:
            self.emu._patch_msr_reads()


def _controller_access(
    uc: Uc, access: int, addr: int, size: int, value: int, _user: object
) -> None:
    """The memory controller's registers that do something; the others keep what is written."""
    if access != UC_MEM_WRITE:
        if addr <= CLOCK_START < addr + size:  # (done: the start bit clears itself)
            uc.mem_write(CLOCK_START, bytes([uc.mem_read(CLOCK_START, 1)[0] & ~0x02]))
        return
    if any(base <= addr < base + 8 for base in STROBE_DELAYS):
        # The boot block looks for the delay at which the strobe is sampled high, for each group
        # of data lines and channel by itself. (All of them at half of the range: a guess.)
        uc.mem_write(STROBE_RESULT, (b"\xff" if value & 0xFF >= 0x80 else b"\x00") * 4)


def fit(emu: BiosEmulator) -> None:
    """Makes the emulated PC the server board."""
    uc = emu.uc
    uc.mem_map(CHIPSET_SPACE, 0x100000)
    # no TPM: its page floats (POST waits for bit 7 of the access register)
    uc.mem_write(TPM, b"\xff" * TPM_SIZE)
    access = UC_HOOK_MEM_READ | UC_HOOK_MEM_WRITE
    uc.hook_add(access, _controller_access, None, MCH, MCH + MCH_SIZE - 1)
    emu.spd = {0x50: ddr2_spd()}
    emu.board_chips.update(dict.fromkeys(MARKERS, PostMarkers(emu)))
    # The processor: one of those the ROM has microcode for (a Pentium 4 of 3.0 GHz; which one a
    # board has is a guess). POST keeps the brand index of an older one for an APIC ID.
    emu.pentium_4 = bios_emu.PRESCOTT
    emu.pit2_one_shot = True  # (it times 10 ms by it, for the clock it shows)
    emu.smm = True  # (its handler moves SMBASE and waits for the processors by itself)
    emu.io_reads.update(MODEL_STRAPS)
    # no answer from the BMC: neither a command taken (bit 1) nor one ready (bit 0) for ever; with
    # a floating port POST and the SMI handler wait minutes for bit 1 to clear
    emu.io_reads.update(dict.fromkeys(KCS_STATUS, 0x00))

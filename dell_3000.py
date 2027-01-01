"""
Dell's boards with Intel's 3000, 945G or P965 and an ICH7 or ICH8, as far as their Phoenix
"ROM BIOS PLUS" uses them:
- the PowerEdge 840 and 860 (3000; one BIOS for both, 2008). Straps tell it the model; here it is
  the 860, whose riser slot may be empty (the 840 stops without a device on the bus behind it);
- the Dimension 5000 (945G, 2005) and the Dimension XPS "DXP061" (P965 with an ICH8, 2007), whose
  boot blocks reach the PCI Express ports through their memory-mapped configuration space. Their
  setup is a graphical one, in a VESA mode.

The PCI IDs are those of public lists (the ROM names none in the clear); the registers follow
Linux's i3000_edac and coreboot's i945, the closest documented relative.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, NamedTuple

from unicorn import UC_HOOK_CODE, UC_HOOK_MEM_READ, UC_HOOK_MEM_WRITE, UC_MEM_WRITE, Uc
from unicorn.x86_const import UC_X86_REG_EBX, UC_X86_REG_EDI, UC_X86_REG_XMM0

import bios_emu
import ich_usb

if TYPE_CHECKING:
    from bios_emu import BiosEmulator

RAM_MB = 256  # (one small DDR2 DIMM)
MCH_SIZE = 0x4000
# offsets into the memory controller's registers
CLOCKS = 0xC00  # bits 2-0 strap the bus clock (1: 533 MHz)
CLOCK_START = 0xC09  # bit 1 starts a frequency change
STROBE_DELAYS = (0x340, 0x3C0)  # a byte per group of data lines, channel 0 and 1
STROBE_RESULT = 0x4EC
P965 = 0x29A0
STROBE_SAMPLES = range(0x54C, 0x5DC, 0x10)  # (P965) bit 6, for each group of data lines
PREAMBLE = 40  # quarters of a clock
CHIPSET_SPACE, TPM, TPM_SIZE = 0xFED00000, 0xFED40000, 0x1000
# the status ports of the two KCS interfaces of the management controller (BMC): for POST, SMM
KCS_STATUS = (0xCAC, 0xCA4)
INTERRUPT_PIN = 0x3D
OWN_FLASH = 0xFFF80000  # the 64 KB of the chip below the image: POST's own (empty: a new board)
MARKERS, MARKERS_XPS = range(0xE8, 0xEC), range(0xE0, 0xE4)
# "movntdq [edi],xmm0 / add edi,16 / cmp edi,ebx / jne": how POST clears the memory
FILL_LOOP = bytes.fromhex("660FE70783C7103BFB75F5")


class Board(NamedTuple):
    """host: the host bridge's device ID; mch: where the boot block puts the memory controller's
    registers; config: the same of the memory-mapped configuration space (0: not used before the
    memory works); straps: inputs of the ICH7's GPIO; started: registers of the memory controller
    whose given bits start something and clear themselves."""

    host: int
    mch: int
    config: int
    ecc: bool
    straps: dict[int, int]
    started: dict[int, int]


# C6Ah: the Super I/O's fan controller has answered (bit 0) and is not busy (bit 1); 88Dh bit 6:
# low with the chipset's heat sink fitted
XPS_STRAPS = {0xC6A: 0x01, 0x88D: 0xBF}
BOARDS = {
    # "mov eax,0FED14001h" (0:0.0 44h); GPIO 38h bits 7-6 (0) and 0Fh bit 6 (1) say 860
    bytes.fromhex("66B80140D1FE"): Board(
        0x2778,
        0xFED14000,
        0,
        ecc=True,
        straps={0x8B8: 0x00, 0x88F: 0x40},
        started={CLOCK_START: 0x02},
    ),
    b"Dell System 5000\0": Board(
        0x2770, 0xFEDA0000, 0xE0000000, ecc=False, straps={}, started={CLOCK_START: 0x02}
    ),
    # (the Dimension XPS)
    b"Dell System DXP061\0": Board(
        P965, 0xFEDA0000, 0xE0000000, ecc=False, straps=XPS_STRAPS, started={0x130: 0x01}
    ),
}


def board_of(rom: bytes) -> Board | None:
    if bios_emu.DELL_SERVER not in rom and len(rom) != 0x70000:
        return None
    return next((board for mark, board in BOARDS.items() if mark in rom), None)


def _board_with(host: int) -> Board:
    return next(board for board in BOARDS.values() if board.host == host)


def devices(board: Board) -> dict[tuple[int, int], bytearray]:
    """The host bridge with its PCI Express port and the ICH7's functions that POST sets up."""
    pci = bios_emu.pci_config
    found = {
        (0, 0): pci(0x8086, board.host, 0x060000),
        (1, 0): pci(0x8086, board.host + 1, 0x060400, header=1),
        (28, 0): pci(0x8086, 0x27D0, 0x060400, header=0x81),
        (28, 4): pci(0x8086, 0x27E0, 0x060400, header=0x81),
        (28, 5): pci(0x8086, 0x27E2, 0x060400, header=0x81),
        (30, 0): pci(0x8086, 0x244E, 0x060401, header=1),
        (31, 0): pci(0x8086, 0x27B8, 0x060100),
        (31, 1): pci(0x8086, 0x27DF, 0x01018A),
        (31, 2): pci(0x8086, 0x27C0, 0x01018A),  # (no drive present: 92h bits 7-4)
        (31, 3): pci(0x8086, 0x27DA, 0x0C0500),
    }
    if board.config:  # (the SMI handler takes them for granted)
        for fn, chip in enumerate(ich_usb.UHCI):
            found[(29, fn)] = pci(0x8086, chip, 0x0C0300, header=0 if fn else 0x80)
            found[(29, fn)][INTERRUPT_PIN] = 1 + fn
        found[ich_usb.EHCI_SLOT] = pci(0x8086, ich_usb.EHCI, 0x0C0320)
        # (without an interrupt of its own the SATA controller's drives get IRQ 0, and POST
        # takes the timer's vector away)
        if board.host == P965:  # (the ICH8's second SATA controller, 93h bits 1-0: no drive)
            found[(31, 5)] = pci(0x8086, 0x2825, 0x010185)
            found[(31, 5)][INTERRUPT_PIN] = 2
        found[(31, 0)][0x0E], found[(31, 2)][INTERRUPT_PIN] = 0x80, 2
    return found


def ddr2_spd(ecc: bool = True) -> bytes:
    """An unbuffered DDR2-533 DIMM, 256 MB in one rank (13 rows, 10 columns, 4 banks, x8 chips),
    with JEDEC's usual timings."""
    spd = bytearray(256)
    spd[:46] = bytes.fromhex(
        "80 08 08 0D 0A 60 48 00 05 3D 50 02 82 08 08 00 0C 04 38 01 02 00 03 3D 50 50 60"
        "3C 1E 3C 2D 40 25 37 10 22 3C 1E 1E 00 00 3C 4B 80 1E 28"
    )
    if not ecc:
        spd[6], spd[11], spd[14] = 64, 0, 0
    spd[62] = 0x12
    spd[63] = sum(spd[:63]) & 0xFF
    return bytes(spd)


class PostMarkers:
    """Ports E8h-EBh (E0h-E3h on the Dimension XPS), where POST writes the name of each step
    ("iMP "): its code is unpacked by then. The step that reads the processor's clock comes too
    early for the POST codes."""

    def __init__(self, emu: BiosEmulator) -> None:
        self.emu, self.fill_hook = emu, 0

    def __deepcopy__(self, _memo: dict[int, object]) -> PostMarkers:
        return self  # (nothing to keep in a snapshot, and the emulator cannot be copied)

    def read(self, _port: int) -> int:
        return 0xFF

    def write(self, port: int, _value: int) -> None:
        if port == MARKERS[-1] and self.emu.msr_patches:
            self.emu._patch_msr_reads()
        if port == MARKERS_XPS[0]:
            self.find_fill()

    def find_fill(self) -> None:
        """(at each POST code, until the code that clears the memory is unpacked)"""
        uc = self.emu.uc
        at = -1 if self.fill_hook else bytes(uc.mem_read(0x10000, 0x20000)).find(FILL_LOOP)
        if at >= 0:
            self.fill_hook = uc.hook_add(UC_HOOK_CODE, _fill, self.emu, 0x10000 + at, 0x10000 + at)


def _fill(uc: Uc, _addr: int, _size: int, emu: BiosEmulator) -> None:
    """Does POST's clearing of the memory at once, all but the last 16 bytes (256 MB of it took
    two minutes)."""
    at, end = uc.reg_read(UC_X86_REG_EDI), uc.reg_read(UC_X86_REG_EBX) - 16
    if at < end and not (end - at) % 16 and not uc.reg_read(UC_X86_REG_XMM0):
        while at < end:
            size = min(end - at, 1 << 20)
            if at not in (emu.tseg_guarded or ()):
                uc.mem_write(at, bytes(size))
            at += size
        uc.reg_write(UC_X86_REG_EDI, end)


def _strobe_level(uc: Uc, channel: int) -> int:
    """The P965's strobe as sampled after the delay set: high, one clock low (the preamble), then
    a pulse each clock. Where the preamble starts is a guess."""
    clocks = uc.mem_read(channel + 0x24A, 1)[0] & 0x0F
    quarters = uc.mem_read(channel + 0x53D, 1)[0] >> 2 & 3
    fine = uc.mem_read(channel + 0x52C, 1)[0] & 0x0F
    after = (4 * clocks + quarters - PREAMBLE - 4) * 15 + fine
    return int(after < -60 or after >= 0 and after % 60 < 30)


def _controller_access(uc: Uc, access: int, addr: int, size: int, value: int, board: Board) -> None:
    """The memory controller's registers that do something; the others keep what is written."""
    mch = board.mch
    if access != UC_MEM_WRITE:
        for reg, bits in board.started.items():  # (done at once)
            if addr <= mch + reg < addr + size:
                uc.mem_write(mch + reg, bytes([uc.mem_read(mch + reg, 1)[0] & ~bits]))
        for channel in (mch, mch + 0x400) if board.host == P965 else ():
            if addr - channel in STROBE_SAMPLES:
                sample = uc.mem_read(addr, 1)[0] & ~0x40
                uc.mem_write(addr, bytes([sample | _strobe_level(uc, channel) << 6]))
        return
    if any(base <= addr - mch < base + 8 for base in STROBE_DELAYS):
        # The boot block looks for the delay at which the strobe is sampled high, for each group
        # of data lines and channel by itself. (All of them at half of the range: a guess.)
        uc.mem_write(mch + STROBE_RESULT, (b"\xff" if value & 0xFF >= 0x80 else b"\x00") * 4)


def map_config(emu: BiosEmulator, base: int) -> None:
    """The memory-mapped configuration space of bus 0 (PCI Express Base Specification 7.2.2);
    registers from 100h on keep what is written."""

    def access(uc: Uc, kind: int, addr: int, size: int, value: int, _user: object) -> None:
        key, reg = (addr - base >> 15, addr - base >> 12 & 7), addr & 0xFFF
        config = emu.pci_devices.get(key)
        if kind == UC_MEM_WRITE:
            if config is not None and reg < 0x100:
                address = emu.pci_addr
                emu.pci_addr = 1 << 31 | (addr - base) >> 4 & 0xFF00 | reg & 0xFC
                emu._pci_write(0xCFC + (reg & 3), size, value)
                emu.pci_addr = address
        elif config is None:
            uc.mem_write(addr, b"\xff" * size)
        elif reg < 0x100:
            uc.mem_write(addr, bytes(config[reg : reg + size]))

    emu.uc.mem_map(base, 0x100000)
    emu.kept_space = range(base, base + 0x100000)
    kinds = UC_HOOK_MEM_READ | UC_HOOK_MEM_WRITE
    emu.uc.hook_add(kinds, access, None, base, base + 0xFFFFF)


def fit(emu: BiosEmulator) -> None:
    """Makes the emulated PC the board its host bridge says."""
    uc = emu.uc
    board = _board_with(int.from_bytes(emu.pci_devices[(0, 0)][2:4], "little"))
    uc.mem_map(CHIPSET_SPACE, 0x100000)
    # no TPM: its page floats (POST waits for bit 7 of the access register)
    uc.mem_write(TPM, b"\xff" * TPM_SIZE)
    access = UC_HOOK_MEM_READ | UC_HOOK_MEM_WRITE
    uc.hook_add(access, _controller_access, board, board.mch, board.mch + MCH_SIZE - 1)
    uc.mem_write(board.mch + CLOCKS, b"\x01")
    if board.config:  # (the Dimensions)
        emu.svga = bytearray(0x80000)
        emu.usb = ich_usb.UsbHosts(emu)
        emu.ich_smi_status, emu.tseg_guarded = True, range(0)
        # with SMIs POST writes its event log to the flash chip (one of those it knows; a guess)
        emu.firmware_hub = bios_emu.FirmwareHub()
        uc.mem_write(OWN_FLASH, b"\xff" * 0x10000)
        map_config(emu, board.config)
    emu.spd = {0x50: ddr2_spd(board.ecc)}
    markers = PostMarkers(emu)
    emu.board_chips.update(dict.fromkeys((*MARKERS, *MARKERS_XPS), markers))
    emu.on_post_step = markers.find_fill
    # The processor: one of those the ROM has microcode for (a Pentium 4 of 3.0 GHz; which one a
    # board has is a guess). POST keeps the brand index of an older one for an APIC ID.
    emu.pentium_4 = bios_emu.PRESCOTT
    emu.pit2_one_shot = True  # (it times 10 ms by it, for the clock it shows)
    emu.smm = True  # (its handler moves SMBASE and waits for the processors by itself)
    emu.io_reads.update(board.straps)
    # no answer from the BMC: neither a command taken (bit 1) nor one ready (bit 0) for ever; with
    # a floating port POST and the SMI handler wait minutes for bit 1 to clear
    emu.io_reads.update(dict.fromkeys(KCS_STATUS, 0x00))

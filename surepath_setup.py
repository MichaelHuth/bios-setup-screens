"""
Capture the "IBM SurePath Setup" of Apricot's Trent (1998, "Apricot VT/GTB+ BIOS", IBM's core)
and of IBM's own PCs of 1996-2002 (PC 300, PC 365, IntelliStation, NetVista A21i: "IBM PC Co.
BIOS") by running the whole ROM in the x86 emulator.

Worked out on Trent BIOS 7.08:
- the image is the flash's contents: per board variant 256 KB, whose upper 128 KB only start the
  recovery from a diskette; the BIOS and its reset vector are in the lower 128 KB (board_image);
- the ROM names no PCI ID; bios_emu gives it the chipset POST programs (TRENT_MARK);
- POST turns the shadow RAM of F0000 off to unpack the setup (LZSS with its own bit codes) to
  1000:0 when F1 was pressed;
- IBM's PCs: the image of a flash diskette ($IMAGExx.USF) has the BIOS and its reset vector in the
  lower 128 KB too (pc_image). POST copies the whole flash to 50000-8FFFF and unpacks its parts
  from there; which board it is, the ROM only shows by the ports its code uses (fit_pc): an
  82440LX with the PIIX4 at device 2 and the memory modules' SPD EEPROMs on its SMBus, or an
  82440FX and a flash whose upper address line is bit 4 of port 78h, one of them with the
  EEPROMs on two pins at ports 7Ch/7Dh;
- the NetVista A21i (512 KB, reset vector at the end): an 82810E whose shadow RAM register is
  51h, with the ICH2. Its boot block has its stack in the CPU's cache until the memory works;
- the PS/ValuePoint 3246 and the PS/1 2133 of 1994 ("SurePath(tm) BIOS Version 1.2", 128 KB) have
  its first version, "SurePath BIOS Setup", packed at 08000h of the image. It draws each window
  on a text page of its own. The PS/1's POST looks the processor up by its signature at reset
  (its table has no end) and runs a speed loop in the 486's cache;
- the Aptiva 2144/2168 of 1995-98 ("BG2US0M", "BO3US0I", 128 KB) have "IBM SurePath Setup Utility"
  at 7000:0, with the first version's drawing code and text pages. POST starts it when the CMOS is
  empty. BG2 is a board for a Pentium with PCI, BO3 one for a 486 (its POST names no PCI);
- setup is a stack of windows: Enter opens the window of a line with a marker in front of it, Esc
  closes it; a CMOS it did not write itself brings windows with error messages first.
"""

from __future__ import annotations

import re
from itertools import product

import ami_setup
import bios_emu
import ibm_setup
import icl_setup
from textscreen import Screen

F1 = [0x3B, 0xBB]
ENTER = [0x1C, 0x9C]
DOWN = [0xE0, 0x50, 0xE0, 0xD0]
RECOVERY = b"@(#)Apricot Trent Recovery Code"
MAIN = "Configuration/Setup Utility"
CONTINUE, RECONFIGURE = "Continue.", "Automatically reconfigure system"
BOARD, HALF = 0x40000, 0x20000
WHITE = 0x0F
LAST_ROW = 22  # the last row of windows, below are the key hints
# a window's corners (top left and right, bottom left and right), double or single lines
CORNERS = ((0xC9, 0xBB, 0xC8, 0xBC), (0xDA, 0xBF, 0xC0, 0xD9))
SIDES = (0xBA, 0xC7, 0xB3, 0xC3)  # its left side, and where a line starts there
MARKERS = (0x07, 0x10)  # opens a window; the same with a value setup corrected
# setup's routine for a line of text (CX spaces, the string at [bp+4], spaces up to the width in
# [bp+8]; row and column in DX, color in BL) calls INT 10h twice per character, about 100,000 times
# per key as it redraws all windows. The same, written to the text memory, runs without leaving
# the emulated CPU: from the start of its loops to where it restores its registers
SETUP_AT = 0x10000
DRAW_LINE = bytes.fromhex(
    "51eb14b02050b402cd105851b90100b409cd105949fec20bc975e8598b76048b7e082bf9b90100aceb0e50"
    "b402cd1058b409cd10fec24fac0ac075eeeb0db402cd10b409b020cd10fec24f83ff0077ee"
)
DRAW_LINE_DIRECT = bytes.fromhex(
    "066800b807"  # push es; push B800h; pop es
    "b050f6e632f603c2d1e08bf8"  # di = (dh * 80 + dl) * 2
    "8b56082bd1"  # dx = the width without the spaces in front
    "8ae3b020f3ab"  # ah = color; the spaces in front
    "8b7604ac0ac07404ab4aebf7"  # the string
    "8bca85d27e04b020f3ab"  # spaces up to the width
    "07"
)
# the same in IBM's own PCs: the strings are in segment 3000h (the setup's unpacked texts)
DRAW_LINE_PC = DRAW_LINE.replace(
    bytes.fromhex("b90100aceb0e"), bytes.fromhex("b901001e50b800308ed858aceb0e")
).replace(bytes.fromhex("75eeeb0d"), bytes.fromhex("75ee1feb0d"))
DRAW_LINE_PC_DIRECT = DRAW_LINE_DIRECT.replace(
    bytes.fromhex("8b7604ac0ac07404ab4aebf7"),
    bytes.fromhex("8b76041e6800301fac0ac07404ab4aebf71f"),  # push ds; ds = 3000h; ...; pop ds
)
# and in the NetVista: the strings' segment is a variable, at 0105h
DRAW_LINE_NETVISTA = DRAW_LINE_PC.replace(
    bytes.fromhex("50b800308ed858"), bytes.fromhex("678e1d05010000")
)
DRAW_LINE_NETVISTA_DIRECT = DRAW_LINE_PC_DIRECT.replace(
    bytes.fromhex("6800301f"), bytes.fromhex("678e1d05010000")
)
# in the first version of 1993-94: page in BH, color in BL, row and column in DX, width in DI
DRAW_LINE_1993 = bytes.fromhex(
    "aceb0e50b402cd1058b409cd10fec24fac0ac075eeeb0db402cd10b409b020cd10fec24f83ff0077ee"
)
DRAW_LINE_1993_DIRECT = bytes.fromhex(
    "068ae732c00500b88ec0"  # push es; es = B800h + 100h * page
    "8bcfb050f6e632f603c2d1e08bf8"  # cx = the width; di = (dh * 80 + dl) * 2
    "8ae3ac0ac07404ab49ebf7"  # the string in the color
    "b020f3ab07"  # spaces up to the width; pop es
)
DRAW_LINES = (
    (DRAW_LINE, DRAW_LINE_DIRECT),
    (DRAW_LINE_PC, DRAW_LINE_PC_DIRECT),
    (DRAW_LINE_NETVISTA, DRAW_LINE_NETVISTA_DIRECT),
)
DRAW_LINES_PAGED = ((DRAW_LINE_1993, DRAW_LINE_1993_DIRECT),)  # (also a part of the first one)
EARLY_TITLE, EARLY_MAIN = b"SurePath BIOS Setup", "Main Menu"
EARLY_SIZE, EARLY_AT = 0x20000, 0x8000  # where its packed setup is
EARLY_PROMPT = b"F2 to run the setup utility"
# the Aptiva's: its level (BG2US0M), IBM's copyright, and the reset vector at the end
APTIVA_CORE = re.compile(
    rb"[A-Z0-9]{7} \(C\) COPYRIGHT IBM CORPORATION .{65482}\xea\x54\x00\x00\xf0", re.DOTALL
)
APTIVA_TITLE, APTIVA_SETUP_AT = b"IBM SurePath Setup Utility", 0x70000
PNP_IO = bytes.fromhex("ba7003b055eeee")  # mov dx,370h ; mov al,55h ; out dx,al (twice)
# its signature, and the speed in units of 33 MHz at which the loop POST measures the clock with
# gives a value its table has for 133 MHz (a loop turn takes fewer cycles here than there)
PENTIUM_133 = 0x052C, 2.1
I486DX2 = 0x0435  # (its signature; at 66 MHz: the PS/1's setup shows the half as the clock)
MAX_LINES, MAX_DIALOGS = 40, 6
Window = tuple[int, int, int, int]  # left, top, right, bottom
# IBM's PCs: what stands before the reset vector, and the vector
PC_CORE = re.compile(rb"IBM PC Co\. BIOS[ \xb0]\xea\xd4\x00\x00\xf0")
PIIX4_DEVICE_2 = bytes.fromhex("66bb40130080")  # mov ebx,80001340h (its power management base)
FLASH_HALF = re.compile(rb"\xe4\x78\x0c[\x10\x1f]\xe6\x78")  # in al,78h ; or al,10h ; out 78h,al
MODULE_BUS = bytes.fromhex("e47c0c02e67c")  # in al,7Ch ; or al,2 (the clock) ; out 7Ch,al
FIRST_SOCKET = 0x50
# the NetVista: the reset vector, the 8 digits behind it, and IBM's filler somewhere in the ROM
NETVISTA_CORE = re.compile(rb"\xea\x60\xff\x00\xf0BOOT[0-9A-Z]{5}\x00", re.DOTALL)
NETVISTA_SIZE, FILLER = 0x80000, b"IBM PC Co. BIOS "
# the end of its routine that turns the cache into RAM: "rep lodsd" fills it, then CR0 bit 30 is
# set (no more lines are taken up); the INVD that ends it stands a little further on
CACHE_FILLED = bytes.fromhex("f366ad0f20c0660d000000400f22c0")
INVD, CACHE_CODE = b"\x0f\x08", 0x60
# Unicorn crashes in the PC 365's memory test when it runs 100,000 instructions or more at once
PC_TIMER_SLICE = 20_000


class ModuleBus(icl_setup.MemoryBus):
    """The I2C bus with a memory module's SPD EEPROM at ports 7Ch (bit 0 data, bit 1 clock) and
    7Dh (their directions, 1 for output)."""

    PORTS = (0x7C, 0x7D)

    def __init__(self, spd: bytes) -> None:
        super().__init__(spd)
        self.latch, self.outputs = 0xFF, 0xFF

    def read(self, port: int) -> int:
        if port == 0x7D:
            return self.outputs
        return self.latch if self.outputs & 1 else self.latch & 0xFE | self.answer

    def write(self, port: int, value: int) -> None:
        if port == 0x7D:
            self.outputs = value
        else:
            self.latch = value
        level = self.latch | ~self.outputs
        clock, data = icl_setup.CLOCK, icl_setup.DATA
        super().write(icl_setup.GPIO, (level >> 1 & 1) * clock | (level & 1) * data)


class BusClock:
    """Ports EAh/EBh of the Aptiva for a Pentium: bits 0-1 of register 2 are the jumpers for the
    bus clock (0: 66 MHz, 2: 60 MHz, 3: 50 MHz); without them setup shows a speed of 0 MHz."""

    PORTS = (0xEA, 0xEB)

    def __init__(self) -> None:
        self.index = 0

    def read(self, port: int) -> int:
        return 0xFC if port == 0xEB and self.index == 2 else 0xFF

    def write(self, port: int, value: int) -> None:
        if port == 0xEA:
            self.index = value


class FlashHalf:
    """Port 78h: bit 4 set shows the other half of the flash (the image's upper 128 KB)."""

    def __init__(self, emu: bios_emu.BiosEmulator) -> None:
        self.emu, self.value = emu, 0xEF

    def __deepcopy__(self, _memo: object) -> FlashHalf:  # (for the emulator's snapshots)
        copy = FlashHalf(self.emu)
        copy.value = self.value
        return copy

    def read(self, _port: int) -> int:
        return self.value

    def write(self, _port: int, value: int) -> None:
        self.value = value
        self.emu.show_flash_half(not value & 0x10)


def board_image(rom: bytes) -> bytes | None:
    """The first board's 256 KB with the BIOS at their end, or None: not a Trent's image."""
    start = len(rom) % BOARD  # (the recovery file's header)
    board = rom[start : start + BOARD]
    if RECOVERY in board[HALF:] and bios_emu.TRENT_MARK in board[:HALF]:
        return board[HALF:] + board[:HALF]
    return None


def pc_image(rom: bytes) -> bytes | None:
    """An IBM PC's 256 KB with the BIOS at their end, or None: not such an image."""
    if len(rom) == BOARD and PC_CORE.match(rom, HALF - 0x20):
        return rom[HALF:] + rom[:HALF]
    return None


def is_netvista(rom: bytes) -> bool:
    return (
        len(rom) == NETVISTA_SIZE
        and NETVISTA_CORE.match(rom, NETVISTA_SIZE - 0x10) is not None
        and FILLER in rom
        and CACHE_FILLED in rom
    )


def is_ibm_pc(rom: bytes) -> bool:
    return pc_image(rom) is not None or is_netvista(rom)


def is_early(rom: bytes) -> bool:
    """IBM's BIOS of 1993-94 with the first version of the setup."""
    return (
        len(rom) == EARLY_SIZE
        and ibm_setup.VALUEPOINT in rom[EARLY_SIZE // 2 :]
        and b"SurePath" in rom
        and EARLY_PROMPT in rom
        and rom[EARLY_AT : EARLY_AT + 2] == b"\x04\x00"  # (the block's data follow its size)
    )


def is_aptiva(rom: bytes) -> bool:
    """The BIOS of an Aptiva 2144 or 2168 with IBM SurePath Setup (1995-98)."""
    return len(rom) == EARLY_SIZE and APTIVA_CORE.match(rom, EARLY_SIZE // 2) is not None


def is_surepath(rom: bytes) -> bool:
    return board_image(rom) is not None or is_ibm_pc(rom) or is_early(rom) or is_aptiva(rom)


def _invd_addresses(rom: bytes) -> list[int]:
    """Where the INVD of each copy of the cache routine runs: the ROM's last 128 KB are
    E0000-FFFFF."""
    found = []
    for match in re.finditer(re.escape(CACHE_FILLED), rom):
        at = rom.find(INVD, match.end(), match.end() + CACHE_CODE)
        if at >= len(rom) - HALF:
            found.append(at - len(rom) + 0x100000)
    return found


def netvista_board(rom: bytes) -> bios_emu.BiosEmulator:
    """The emulator with the NetVista A21i's chipset; the ROM names no PCI ID."""
    pci = bios_emu.pci_config
    emu = bios_emu.BiosEmulator(
        rom,
        cmos=ami_setup.bad_cmos(),
        max_instructions=3_000_000_000,
        devices={
            (0, 0): pci(0x8086, 0x7124, 0x060000, 3),
            (1, 0): pci(0x8086, 0x7125, 0x030000, 3),
            (30, 0): pci(0x8086, 0x244E, 0x060400, 2, 0x01),
            (31, 0): pci(0x8086, 0x2440, 0x060100, 2, 0x80),
            (31, 1): pci(0x8086, 0x244B, 0x010180),
            (31, 2): pci(0x8086, 0x2442, 0x0C0300),
            (31, 3): pci(0x8086, 0x2443, 0x0C0500),
            (31, 4): pci(0x8086, 0x2444, 0x0C0300),
            (31, 5): pci(0x8086, 0x2445, 0x040100),
        },
        timer_irq=True,
        ram_mb=64,
    )
    emu.fdc_drives = 1
    emu.cf9_resets_in_place = 4
    emu.cache_as_ram(_invd_addresses(rom))
    return emu


def _pc_devices(image: bytes) -> dict[tuple[int, int], bytearray]:
    pci = bios_emu.pci_config
    if PIIX4_DEVICE_2 in image:
        return {
            (0, 0): pci(0x8086, 0x7180, 0x060000, 3),
            (1, 0): pci(0x8086, 0x7181, 0x060400, 3, 0x01),
            (2, 0): pci(0x8086, 0x7110, 0x060100, 2, 0x80),
            (2, 1): pci(0x8086, 0x7111, 0x010180),
            (2, 2): pci(0x8086, 0x7112, 0x0C0300),
            (2, 3): pci(0x8086, 0x7113, 0x068000),
        }
    return {
        (0, 0): pci(0x8086, 0x1237, 0x060000, 2),
        (1, 0): pci(0x8086, 0x7000, 0x060100, 1, 0x80),
        (1, 1): pci(0x8086, 0x7010, 0x010180),
        (1, 2): pci(0x8086, 0x7020, 0x0C0300),
    }


def pc_board(image: bytes) -> bios_emu.BiosEmulator:
    """The emulator with what an IBM PC's POST expects on its board."""
    emu = bios_emu.BiosEmulator(
        image,
        cmos=ami_setup.default_cmos(),
        max_instructions=3_000_000_000,
        devices=_pc_devices(image),
        timer_irq=True,
        ram_mb=8,
    )
    emu.timer_slice = PC_TIMER_SLICE
    emu.fdc_drives = 1
    emu.cf9_resets_in_place = 4
    # an ECC module in the first socket (the IntelliStation halts with POST code 88h on others,
    # and the memory is only counted in the first three sockets, where POST asks from the fourth)
    ((_, module),) = emu.spd.items()
    spd = bytearray(module)
    spd[3], spd[4], spd[13], spd[17], spd[31] = 11, 8, 16, 2, 0x02  # 8 MB: 1M x 16 chips
    spd[6], spd[11] = 72, 2  # 72 bits wide, ECC
    spd[63] = sum(spd[:63]) & 0xFF
    emu.spd, emu.spd_asked = {FIRST_SOCKET: bytes(spd)}, True
    if MODULE_BUS in image:
        emu.board_chips.update(dict.fromkeys(ModuleBus.PORTS, ModuleBus(bytes(spd))))
    if FLASH_HALF.search(image):
        emu.board_chips[0x78] = FlashHalf(emu)
    return emu


def early_board(rom: bytes) -> bios_emu.BiosEmulator:
    emu = bios_emu.BiosEmulator(
        rom,
        cmos=ami_setup.bad_cmos(),
        max_instructions=3_000_000_000,
        devices={},
        timer_irq=True,
        ram_mb=ibm_setup.RAM_MB,
    )
    emu.timer_slice, emu.fdc_drives = ibm_setup.TICK, 1
    emu.max_seconds = 240  # (POST takes most of a minute on an idle machine)
    emu.text_pages = emu.cached_code = True
    emu.rom_services = frozenset((0x11, 0x12))
    if is_aptiva(rom):  # (its POST writes to the ROM before it adds up its checksum)
        emu.protect_socket = emu.protect_e000 = True
        emu._protect()  # pylint: disable=protected-access
    if PNP_IO in rom:  # (the Aptiva's board for a Pentium)
        ibm_setup.Fdc37c93x().connect(emu)
        emu.board_chips.update(dict.fromkeys(BusClock.PORTS, BusClock()))
        signature, speed = PENTIUM_133
    else:
        ibm_setup.Fdc37c665().connect(emu)
        signature, speed = I486DX2, 2.0
    emu.use_processor((signature, False))
    emu.pit_ticks_per_cycle = bios_emu.PIT_TICKS_PER_CYCLE / speed
    return emu


def _trent_board(image: bytes) -> bios_emu.BiosEmulator:
    return bios_emu.BiosEmulator(
        image, cmos=ami_setup.default_cmos(), max_instructions=3_000_000_000, ram_mb=8
    )


def opened(before: Screen, after: Screen) -> Window | None:
    """The window that is new on a screen: around all characters that changed."""
    cells = [
        (col, row)
        for row in range(1, LAST_ROW + 1)
        for col in range(after.cols)
        if before.chars[row][col] != after.chars[row][col]
    ]
    if not cells:
        return None
    cols, rows = [c for c, _ in cells], [r for _, r in cells]
    return min(cols), min(rows), max(cols), max(rows)


def frames(screen: Screen) -> dict[Window, bytes]:
    """The windows whose frame is whole, with their title lines."""
    chars, found = screen.chars, {}
    for top in range(1, LAST_ROW):
        for left, corners in product(range(screen.cols), CORNERS):
            if chars[top][left] != corners[0]:
                continue
            right = next((c for c in range(left, screen.cols) if chars[top][c] == corners[1]), 0)
            bottom = next((r for r in range(top, LAST_ROW + 1) if chars[r][left] == corners[2]), 0)
            if (
                right
                and bottom
                and chars[bottom][right] == corners[3]
                and all(chars[r][left] in SIDES for r in range(top + 1, bottom))
            ):
                found[left, top, right, bottom] = bytes(chars[top + 1][left:right])
    return found


def framed(before: Screen, after: Screen) -> Window | None:
    """The new window on a screen that shows only the open ones (text_pages)."""
    old = frames(before)
    new = [window for window, title in frames(after).items() if old.get(window) != title]
    return new[0] if new else None


def selected(screen: Screen, window: Window) -> int | None:
    """The row of a window's selected line: its text is bright white."""
    left, top, right, bottom = window
    for row in range(top + 3, bottom):
        for col in range(left + 1, right):
            if 0x20 < screen.chars[row][col] < 0x7F:  # the line's first character
                if screen.attrs[row][col] & 0x0F == WHITE:
                    return row
                break
    return None


def exit_selected(screen: Screen) -> bool:
    """A message's line "Exit Setup" is the selected one."""
    for row in range(LAST_ROW + 1):
        at = bytes(screen.chars[row]).find(b"Exit Setup")
        if at >= 0 and screen.attrs[row][at] & 0x0F == WHITE:
            return True
    return False


def line(screen: Screen, window: Window, row: int) -> tuple[str, bool]:
    """A window line's text, and whether it opens a window: a marker in front, no value field."""
    left, _top, right, _bottom = window
    cells = screen.chars[row][left + 1 : right]
    text = " ".join(bytes(c for c in cells if 0x20 <= c < 0x7F).decode("ascii").split())
    return text, any(c in MARKERS for c in cells[:4]) and "[" not in text


class SurePathSetup:
    def __init__(self, rom: bytes):
        if (image := board_image(rom)) is not None:
            emu = _trent_board(image)
        elif (image := pc_image(rom)) is not None:
            emu = pc_board(image)
        elif is_netvista(rom):
            emu = netvista_board(rom)
        elif is_early(rom) or is_aptiva(rom):
            emu = early_board(rom)
        else:
            raise ValueError("not a BIOS with IBM SurePath Setup")
        emu.kbc_reset_in_place = True
        self.emu = emu
        self.setup_at = APTIVA_SETUP_AT if is_aptiva(rom) else SETUP_AT
        self.opened, self.main_title = (framed, EARLY_MAIN) if emu.text_pages else (opened, MAIN)
        screen = emu.run(0xF000, 0xFFF0)
        before = Screen()
        heading = bytes(screen.chars[0])  # (the PS/1's and Aptiva's POST: without a key)
        entered = EARLY_TITLE in heading or APTIVA_TITLE in heading
        self._draw_directly()
        for keys in [F1] * (not entered) + [ENTER] * MAX_DIALOGS:
            if keys == ENTER and exit_selected(screen):
                # (the PC 365's setup goes one line down with its first key, whatever it is)
                screen = self._press(DOWN)
            before, screen = screen, self._press(keys)
            if self._in_main_menu(screen):
                break
            self._draw_directly()
        else:
            raise ValueError(f"IBM SurePath Setup did not start (stopped: {emu.stopped_reason})")
        self.before, self.main = before, screen
        self._draw_directly()  # (when F1 opened the main menu at once)

    def _in_main_menu(self, screen: Screen) -> bool:
        if not self.emu.text_pages:
            return self.main_title in screen.text()
        # (the Aptiva's message about the CMOS names the menu in its text)
        return any(EARLY_MAIN.encode() in title for title in frames(screen).values())

    def _draw_directly(self) -> None:
        """Put the direct code in the place of setup's own loops, filled up with NOPs."""
        uc = self.emu.uc
        setup = bytes(uc.mem_read(self.setup_at, 0x1000))
        for loops, direct in DRAW_LINES_PAGED if self.emu.text_pages else DRAW_LINES:
            if (at := setup.find(loops)) >= 0:
                code = direct.ljust(len(loops), b"\x90")
                uc.mem_write(self.setup_at + at, code)
                uc.ctl_remove_cache(self.setup_at + at, self.setup_at + at + len(code))

    def screens(self) -> list[tuple[str, Screen, str]]:
        """[(title, screen, stop reason)]: the main menu and all windows below it."""
        out = [(self.main_title, self.main, self.emu.stopped_reason)]
        window = self.opened(self.before, self.main)
        if window is not None:
            self._walk(self.main, window, "", out)
        return out

    def _walk(
        self, screen: Screen, window: Window, path: str, out: list[tuple[str, Screen, str]]
    ) -> None:
        rows = range(window[1] + 3, window[3])
        left = {text for row in rows for text, opens in [line(screen, window, row)] if opens}
        for _ in range(MAX_LINES):
            row = selected(screen, window)
            if row is None or not left:
                return
            text, opens = line(screen, window, row)
            if opens and text in left:
                left.remove(text)
                state = self.emu.snapshot()
                inner = self._press(ENTER)
                new = self.opened(screen, inner)
                if new is not None:
                    out.append((f"{path}{text}", inner, self.emu.stopped_reason))
                    self._walk(inner, new, f"{path}{text} - ", out)
                self.emu.restore(state)
            screen = self._press(DOWN)

    def _press(self, keys: list[int]) -> Screen:
        self.emu.press_keys(keys, paced=True)
        return self.emu.resume()

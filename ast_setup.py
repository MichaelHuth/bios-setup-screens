"""
Capture the System Setup of AST's own BIOS (Bravo MS and LC, 1997-98: "A S T BIOS Rel. 1.06") by
running the flash image of its update diskette in the x86 emulator.

How it works:
- the update is a boot diskette (FLASH.AST takes all of it): from track 4 on each track holds
  15 sectors of data, the other three are padded with "^". 131 bytes ("AST FLASH UPDATE ...")
  stand in front of the image, 224 KB: the top 32 KB of the flash, its boot block, stay on the
  board and are not in the update. The boot block only calls the loader at F000:00C5;
- the loader unpacks the modules, one after the other from the start of the flash: a video ROM,
  the end of the F000 segment, the SMM handler, the setup, the runtime BIOS and POST;
- by the registers they use the board has a 430TX and a PIIX4 (at device 1). POST calls services
  of its SMM handler (global release bit of PM1 control) and halts if they do not answer;
- the loader sizes a row of memory by the addresses above its end, which reach its start again;
- the PIIX4's inputs (low here) tell what the board has; the hardware monitor at E5h/E6h (an
  LM78) notes that the case was opened;
- POST loses no time without the settings: "Press <F1> to continue, or <Ctrl+Alt+Esc> to run
  System Setup", and the setup loads its defaults. Its main menu lists the pages.
"""

from __future__ import annotations

import re

import ami_setup
import bios_emu
from bios_emu import UC_HOOK_CODE, UC_HOOK_MEM_WRITE, UC_X86_REG_CS, UC_X86_REG_EDX
from textscreen import Screen

TRACK, TRACK_DATA, FIRST_TRACK = 18 * 512, 15 * 512, 4
MARK, HEADER = b"AST FLASH UPDATE", 0x83
FLASH, BOOT_BLOCK = 0x38000, 0x8000
# the loader: "cmp byte [si],3 / jne / mov es,ax / mov di,0 / cld / push bp / push di /
# push word [si+1] / lea si,[si+3] / lodsd / mov edx,eax / bswap edx"
UNPACKER = bytes.fromhex("803c030f8511018ec0bf0000fc5557ff74018d740366ad668bd0660fca")
NAME = b"A S T BIOS Rel."
LOADER_AT, LOADER = 0x30000, 0x00C5
END = 0x147F  # the distance that ends a module
RUNTIME, RUNTIME_AT = 4, 0xF1A30  # (the module with INT 13h, and where the loader puts it)
# "test al,0 / loope / pop cx / in al,61h / popf / and al,ah / cmp al,cl": INT 13h counts how
# often it can read the diskette controller in each of 8 refresh periods. The refresh bit here
# changes with every look at it, not with time
CALIBRATION = bytes.fromhex("a800e1fb59e4619d22c43ac1")
READS_PER_REFRESH = 15
RAM_MB = 16
PENTIUM_MMX = 0x0543  # (one of the processors its setup knows)
PROMPT = "<Ctrl+Alt+Esc> to run System Setup"
CTRL_ALT_ESC = [0x1D, 0x38, 0x01, 0x81, 0xB8, 0x9D]
ENTER, DOWN = [0x1C, 0x9C], [0xE0, 0x50, 0xE0, 0xD0]
WAITING = ("waiting for a key", "polling the keyboard")
MAIN = "System Setup:  Main Menu"
ENTRY = re.compile(r"\s*<([^>]+)>")
CURSOR, PANEL = 0x07, slice(1, 49)  # the selected entry's colours; the columns of the entries
MAX_ENTRIES, SETTLE = 24, 60


def flash_image(diskette: bytes) -> bytes | None:
    """The image on AST's update diskette, or None if it is not one."""
    start = FIRST_TRACK * TRACK
    if diskette[start : start + len(MARK)] != MARK:
        return None
    data = b"".join(
        diskette[at : at + TRACK_DATA] for at in range(start, len(diskette) - TRACK + 1, TRACK)
    )
    image = data[HEADER : HEADER + FLASH]
    return image if is_ast(image) else None


def is_ast(rom: bytes) -> bool:
    return len(rom) == FLASH and rom.find(UNPACKER, LOADER_AT) >= 0 and NAME in rom[LOADER_AT:]


def unpack(data: bytes, at: int) -> tuple[bytes, int]:
    """(one module, the offset behind it). 03h, a word with the number of zero bytes at the
    module's end, then bits from the top: 1 and a byte as it is; or 0, a distance (0 and 7 bits;
    10 and 10 bits; 11 and 12 bits) and a length (0: 2; 10 and 1 bit: 3-4; 11 and 4 bits: 5-20).
    Calls and jumps hold absolute addresses instead of relative ones."""
    if data[at] != 3:
        raise ValueError("no module of AST's BIOS")
    zeros = int.from_bytes(data[at + 1 : at + 3], "little")
    position = (at + 3) * 8

    def bits(count: int) -> int:
        nonlocal position
        byte = position >> 3
        if byte >= len(data):
            raise ValueError("a module of AST's BIOS is cut off")
        word = int.from_bytes(data[byte : byte + 4].ljust(4, b"\0"), "big")
        value = word >> 32 - (position & 7) - count & (1 << count) - 1
        position += count
        return value

    out = bytearray()
    while True:
        if bits(1):
            out.append(bits(8))
            continue
        if not bits(1):
            distance = bits(7)
        else:
            distance = 0x480 + bits(12) if bits(1) else 0x80 + bits(10)
        if distance == END:
            break
        if not bits(1):
            length = 2
        else:
            length = 5 + bits(4) if bits(1) else 3 + bits(1)
        if distance >= len(out):
            raise ValueError("a module of AST's BIOS points before its start")
        for _ in range(length):
            out.append(out[-1 - distance])
    out += bytes(zeros)
    at = 0
    while at < len(out) - 2:
        at += 1
        if out[at - 1] in (0xE8, 0xE9):
            at += 2
            target = int.from_bytes(out[at - 2 : at], "little") - at & 0xFFFF
            out[at - 2 : at] = target.to_bytes(2, "little")
    return bytes(out), (position + 7) // 8


def modules(rom: bytes) -> list[bytes]:
    out, at = [], 0
    while at < LOADER_AT and rom[at] == 3:
        module, at = unpack(rom, at)
        out.append(module)
    return out


def _board() -> dict[tuple[int, int], bytearray]:
    config = bios_emu.pci_config
    return {
        (0, 0): config(0x8086, 0x7100, 0x060000, 1),
        (1, 0): config(0x8086, 0x7110, 0x060100, 1, 0x80),
        (1, 1): config(0x8086, 0x7111, 0x010180, 1),
        (1, 2): config(0x8086, 0x7112, 0x0C0300, 1),
        (1, 3): config(0x8086, 0x7113, 0x068000, 1),
    }


def _calibrated(uc, _address, _size, _user) -> None:  # type: ignore[no-untyped-def]
    """At "cmp al,cl": whether the refresh bit has changed after BX reads."""
    period = 9 - uc.reg_read(bios_emu.UC_X86_REG_ECX) // 0x100 % 0x100
    waited_for = uc.reg_read(bios_emu.UC_X86_REG_ECX) & 0x10
    over = uc.reg_read(bios_emu.UC_X86_REG_EBX) & 0xFFFF >= READS_PER_REFRESH * period
    eax = uc.reg_read(bios_emu.UC_X86_REG_EAX) & ~0xFF
    uc.reg_write(bios_emu.UC_X86_REG_EAX, eax | (waited_for if over else waited_for ^ 0x10))


def _row_wraps(uc, _access, address, size, value, _user) -> None:  # type: ignore[no-untyped-def]
    """A write above the memory's end while the loader (protected mode, CS 8) sizes it."""
    offset = address % (RAM_MB << 20)
    if uc.reg_read(UC_X86_REG_CS) == 8 and offset < 2 and size == 1:
        uc.mem_write(offset, bytes([value & 0xFF]))


def selected(screen: Screen) -> tuple[int, str] | None:
    """(row, name) of the menu entry under the cursor; name "" for a field."""
    for row in range(2, screen.rows - 1):
        if CURSOR in screen.attrs[row][PANEL]:
            text = bytes(screen.chars[row][PANEL]).decode("cp437")
            name = ENTRY.match(text)
            return row, name[1] if name else ""
    return None


class AstSetup:
    def __init__(self, rom: bytes):
        if not is_ast(rom):
            raise ValueError("not AST's own BIOS of 1997-98")
        # (what POST looks for in the boot block: the reset vector, to tell how the flash is seen)
        boot = bytes(BOOT_BLOCK - 16) + bytes.fromhex("ea5be000f0") + bytes(11)
        emu = bios_emu.BiosEmulator(
            rom + boot,
            cmos=ami_setup.default_cmos(),
            max_instructions=8 * bios_emu.TIMER_SLICE,
            timer_irq=True,
            ram_mb=RAM_MB,
            devices=_board(),
        )
        emu.max_seconds = 120
        emu.release_smi = emu.irq0_rests = True
        emu.piix4_gpi = 0
        emu.io_reads[0xE6] = 0
        emu.reset_edx = PENTIUM_MMX
        emu.uc.reg_write(UC_X86_REG_EDX, PENTIUM_MMX)
        at = RUNTIME_AT + modules(rom)[RUNTIME].index(CALIBRATION) + len(CALIBRATION) - 2
        emu.uc.hook_add(UC_HOOK_CODE, _calibrated, None, at, at)
        emu.uc.hook_add(UC_HOOK_MEM_WRITE, _row_wraps, None, RAM_MB << 20, 0x4000001)
        self.emu = emu
        screen = self._settled(emu.run(0xF000, LOADER))
        if PROMPT not in screen.text():
            raise ValueError(f"AST's POST did not offer its setup (stopped: {emu.stopped_reason})")
        emu.post_screen = screen
        screen = self._press(CTRL_ALT_ESC)
        if MAIN not in screen.text():  # ("Configuration was lost ... will use default settings")
            screen = self._press(ENTER)
        if MAIN not in screen.text():
            raise ValueError(f"AST's setup did not start (stopped: {emu.stopped_reason})")
        self.main = screen

    def _settled(self, screen: Screen) -> Screen:
        """The screen once the program waits for a key and draws nothing more."""
        text, still = "", 0
        for _ in range(SETTLE):
            if self.emu.stopped_reason in WAITING:
                still = still + 1 if screen.text() == text else 0
                if still == 2:
                    break
            elif self.emu.stopped_reason != "instruction limit reached":
                break
            text = screen.text()
            screen = self.emu.resume()
        return screen

    def _press(self, key: list[int]) -> Screen:
        self.emu.press_keys(key, paced=True)
        return self._settled(self.emu.resume())

    def screens(self) -> list[tuple[str, Screen, str]]:
        """[(title, screen, stop reason)]: the main menu and the page of each of its entries."""
        out = [("Main Menu", self.main, self.emu.stopped_reason)]
        screen, rows = self.main, set()
        for _ in range(MAX_ENTRIES):
            entry = selected(screen)
            if entry is None or entry[0] in rows:
                break
            rows.add(entry[0])
            here = self.emu.snapshot()
            if entry[1] and not re.match("OVERVIEW|Update BIOS|Exit ", entry[1]):
                page = self._press(ENTER)
                if MAIN not in page.text():
                    out.append((entry[1], page, self.emu.stopped_reason))
                self.emu.restore(here)
            screen = self._press(DOWN)
        return out

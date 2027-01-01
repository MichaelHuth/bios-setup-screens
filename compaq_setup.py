"""
Run Computer Setup (F10), the setup program in the ROM of Compaq's and HP's PCs of about 1998-2015,
in the x86 emulator, without POST. (Compaq's older ones: see compaq_portable.)

Worked out on an Evo D510's ROM (SP18790, 2002) and checked on the others of the family:
- the flash chip holds the runtime BIOS (a 64 KB block that ends like a ROM, with "03COMPAQ" at
  FFE8h), below the boot block of the same form, and a chain of packed modules: "BC" D6h F1h, a
  word 0, 12h, the module's number * 4, the segment it belongs at, its unpacked and packed
  sizes (32 bits each), then the data: the unpacked size once more and Okumura's LZARI
  (LZSS with a 4 KB ring and adaptive arithmetic coding), before 1998 his plain LZSS;
- the module for segment FFFFh is the BIOS code above 1 MB, one for segment 4000h Computer Setup
  itself, one for 5000h its texts in the other languages, keyboard tables and font; the English
  texts are in the SMM module, which gives them to setup programs under Windows too, and are
  copied behind the languages by POST;
- Computer Setup draws in the 640 x 480 graphics mode, with its own letters; until about 1999
  in text mode;
- its own "Set Defaults and Exit" writes the defaults, but in 1998, when POST did, from a table.
"""

from __future__ import annotations

import contextlib
import functools
import re
import struct
from collections.abc import Iterator
from typing import Any, NamedTuple

from unicorn import UC_HOOK_BLOCK, UC_HOOK_CODE
from unicorn.x86_const import (
    UC_X86_REG_AX,
    UC_X86_REG_CH,
    UC_X86_REG_CS,
    UC_X86_REG_DX,
    UC_X86_REG_EIP,
    UC_X86_REG_SP,
    UC_X86_REG_SS,
)

import ami_setup
import bios_emu
import lzari
import phoenix
from textscreen import Screen

MAGIC = b"BC\xd6\xf1\0\0\x12"
HEADER = struct.Struct("<7xBHII")


class Module(NamedTuple):
    at: int  # in the ROM
    number: int
    segment: int
    data: bytes


def chains(rom: bytes) -> list[list[tuple[int, int, int, int, int]]]:
    """The chains of packed modules: (place, number, segment, size, packed size) of each."""
    out: list[list[tuple[int, int, int, int, int]]] = []
    end = -1
    at = rom.find(MAGIC)
    while at >= 0:
        number, segment, size, packed = HEADER.unpack_from(rom, at)
        if not 4 < packed <= len(rom) - at - HEADER.size or not 0 < size <= 0x40000:
            at = rom.find(MAGIC, at + 1)
            continue
        if at != end:
            out.append([])
        out[-1].append((at, number >> 2, segment, size, packed))
        end = at + HEADER.size + packed
        at = rom.find(MAGIC, end)
    return out


def modules(rom: bytes, chain: list[tuple[int, int, int, int, int]]) -> list[Module]:
    """A chain's modules, unpacked."""
    out = []
    for at, number, segment, size, packed in chain:
        data = rom[at + HEADER.size : at + HEADER.size + packed]
        if int.from_bytes(data[:4], "little") == size:
            out.append(Module(at, number, segment, lzari.unpack(data[4:], size)))
        else:
            with contextlib.suppress(ValueError):
                out.append(Module(at, number, segment, phoenix.lzss_decode(data)[:size]))
    return out


# Computer Setup's entry: "sub sp, its variables / movzx ebp, sp", or in 1999, still in text mode,
# "xor ebp, ebp / sub sp, its variables / mov bp, sp"
ENTRY = re.compile(rb"\x81\xec..\x66\x0f\xb7\xec|\x66\x33\xed\x81\xec..\x8b\xec", re.S)
ENTRY_WITHIN = 0x200
# the program of 1998 and the BIOS's lower part: their segments, the BIOS's boot block, the call
LOW_1998, SETUP_1998, BOOT_1998, NAME = 0x2000, 0x3000, 0xE800, b" Setup Utility\0"
CALL_1998 = re.compile(rb"\x9a(..)\0\x30\xc3", re.S)
# the Presario's program, within the module of POST's late part, starts with the question whether
# it may: "mov cx, 70h (CMOS RAM) / mov ah, 0 / mov al, FBh / clc / push / call ... test al, 4"
PRESARIO = re.compile(
    rb"\xb9\x70\0\xb4\0\xb0\xfb\xf8\x68..(?:\xe8..){4}\xb9\x70\0\xf8\x68..\xe8..\xa8\x04\x0f\x85",
    re.S,
)
# POST's defaults of 1998 for each of the CMOS RAM's 256 bytes: "mov si, table / mov cx, 9000h /
# mov es, cx / mov di, new / mov bx, old / mov cx, 100h / mov al, [si] / inc si / cmp al, FFh / je"
TABLE = re.compile(
    rb"\xbe(..)\xb9\0\x90\x8e\xc1\xbf..\xbb..\xb9\0\x01\x8a\x04\x46\x3c\xff\x74", re.S
)
# the Deskpro of early 1998 reaches the CMOS RAM's upper half by a bit in the chipset, set here
# from CH: "pushad / mov al, ch / and al, 1 / shl al, 3 / push ax"
BANK = re.compile(rb"\x66\x60\x8a\xc5\x24\x01\xc0\xe0\x03\x50")
# the 32-bit place of a language's keyboard, texts and font, 14 or 15 bytes for each: "mov
# ebx, cs:[bx+"
LANGUAGES = re.compile(rb"\xb0[\x0e\x0f]\xf6\xe3\x8b\xd8\x66\x2e\x8b\x9f(..)", re.S)
# at that place: the offset of the texts, and at another one the font's: "mov cx,[si] / mov dx,[si+"
FONT_AT = re.compile(rb"\x8b\x0c\x8b\x54(.)\x03\xce\x03\xd6", re.S)
ENGLISH = re.compile(rb"\0\0(--\0[^\0]{0,60}\0English\0.*?\0)\xff\xff", re.S)
# a service of the BIOS in segment F000h: the number pushed is its place, F000:xxxx a RETF
SERVICE = re.compile(rb"\x66\x81\xe4\xff\xff\0\0\x0e\x68..\x68(..)\x68\x00\xf0", re.S)
# the BIOS's Plug and Play devices, walked: "mov si, first / jmp / cmp si, end"
NODES = re.compile(rb"\x0b\xf6\x75.\xbe(..)\xeb.\x81\xfe(..)\x73", re.S)
# its calls of POST's memory manager for a window's background: "push 2 (extended memory) / push
# -1 (twice: no handle) / push ecx (paragraphs) / push 0 (allocate) / call far"
ALLOCATE = re.compile(
    rb"\x6a\x02(?:\x6a\xff\x6a\xff|\x68\xff\xff\x68\xff\xff)\x66\x51\x6a\0\x9a(..)(..)", re.S
)
# "hlt" between two looks at the keyboard (int 16h, AH = 11h)
IDLE = b"\xf4\xb4\x11\xcd\x16"
# the settings behind the CMOS RAM's 256 bytes: kept in the flash chip through the SMM code, or, if
# the chipset is not set up for it (yet), in the BIOS's own copy: "push ds / push si / push its
# segment / pop ds / mov si, its place"
EXTENDED = re.compile(
    rb"(?:\xe8..\x74\x1f.{31}|\x52\xba..\xed\x5a\xa9\x01\0\x74\x07.{7})"
    rb"\x1e\x56\x68(..)\x1f\xbe(..)\x03",
    re.S,
)
# whether they are there, asked of the SMM code: "push ax / mov ax, 80Eh / call SMI / pop ax / ret"
EXTENDED_THERE = re.compile(rb"\x50\xb8\x0e\x08\xe8..\x58\xc3", re.S)
YES = b"\x0b\xe4\xc3".ljust(9, b"\x90")  # "or sp, sp / ret"
# the flash sector with the BIOS's version, defaults and tables, in the RAM below the BIOS
SECTOR = re.compile(rb"_ROM_ [0-9A-Z]{5} v\d\d\.\d\d ")
# a delay by the chipset's microsecond counter: "imul edi, 3FFh / mov dx, port / in eax, dx"
# (3EBh on a dc7900: it counts a little slower there)
COUNTER = re.compile(rb"\x66\x69\xff.\x03\0\0\xba(..)\x66\xed", re.S)
MARK = b"03COMPAQ"
SMALL = b" ROM Based Setup Utility "
MARK_AT = 0xFFE8


def _word(found: re.Match[bytes], group: int = 1) -> int:
    return int.from_bytes(found.group(group), "little")


def table_defaults(mods: list[Module], old: bytes) -> bytes | None:
    """The 256 bytes of the CMOS RAM after POST's table of 1998: two bytes for each, FFh: keep
    it, 55h: copy the byte with this number, AAh (three): and, or; else the value."""
    for m in mods:
        if (found := TABLE.search(m.data)) is None:
            continue
        at, out = _word(found), bytearray(old)
        for i in range(0x100):
            kind, value = m.data[at : at + 2]
            at += 2
            if kind == 0xAA:
                value = old[i] & value | m.data[at]
                at += 1
            elif kind == 0x55:
                value = old[value]
            if kind != 0xFF:
                out[i] = value
        return bytes(out)
    return None


def runtime(rom: bytes, retf: int) -> bytes | None:
    """The 64 KB of the BIOS at F0000h after POST: with a RETF at the place Computer Setup's
    calls return to. (The boot block, the last such block, is another build of it.)"""
    ends = [m.start() - MARK_AT for m in re.finditer(MARK, rom)]
    blocks = [rom[at : at + 0x10000] for at in ends if at >= 0]
    fitting = [b for b in blocks if len(b) == 0x10000 and b[retf] == 0xCB]
    return fitting[-2] if len(fitting) > 1 else fitting[0] if fitting else None


HIGH, LOW_TOP = 0xFFFF, 0xA0000
# segments of its stack and where it returns
STACK, STACK_TOP, RETURN = 0x1000, 0xFF00, 0x2000
VECTORS = {0x09: 0xE987, 0x15: 0xF859, 0x16: 0xE82E, 0x1A: 0xFE6E}  # (those of the AT's BIOS)
FONT_HEAD = 8  # bytes before the letters
ROW_TOP, PITCH = 3, 19  # the first row's first line, lines from a row to the next
FREE = 0x800000  # the memory given to it: where the free part begins, then the memory itself
MENU_BAR = re.compile(r"  Storage  (Security|Input Devices)  ")
WAITING = ("polling the keyboard", "waiting for a key")
ENTER, SPACE, F10, DOWN, RIGHT = 0x1C0D, 0x3920, 0x4400, 0x5000, 0x4D00
EXTENDED_SIZE = 0x90
RUN_SECONDS = 20
DEFAULTS = re.compile(r"Defaults and Exit$")
# entries that do something at once, or list the devices found
ACTIONS = re.compile(
    r"and Exit$|(to|from) (Diskette|Floppy)$|^Flash |Self-test$|Memory Test$|^Save Master"
    r"|Temperatures$|^(PCI Devices|Boot Order)$"
)
VERSION = re.compile(r"^\d{3}[0-9A-Z]{2} v\d+\.\d\d")


class Counter(bios_emu.BoardChip):
    """The microseconds since the start, as the program sees them pass while it asks."""

    def __init__(self) -> None:
        self.microseconds = 0

    def read(self, _port: int) -> int:
        self.microseconds = (self.microseconds + 0x40) & 0xFFFFFFFF
        return self.microseconds

    def write(self, port: int, value: int) -> None:
        pass


class ClockAlias:
    """Intel's ICH answers for the clock's ports 70h-73h at 74h-77h too, where the index can be
    read back: this BIOS writes the index to the one pair and moves the data by the other."""

    PORTS = range(0x74, 0x78)

    def __init__(self, emu: bios_emu.BiosEmulator):
        self.emu = emu

    def __deepcopy__(self, _memo: object) -> ClockAlias:  # (for snapshots: nothing of its own)
        return self

    def read(self, port: int) -> int:
        if port == 0x76:
            return self.emu.cmos_hi_index
        return self.emu._in(self.emu.uc, port - 4, 1, None)

    def write(self, port: int, value: int) -> None:
        self.emu._out(self.emu.uc, port - 4, 1, value, None)


class Program(NamedTuple):
    """Computer Setup and what it runs with."""

    modules: list[Module]
    setup: Module
    entry: int  # its offset in the module
    bios: bytes  # segment F000h


@functools.lru_cache(maxsize=2)
def find_program(rom: bytes) -> Program | None:
    """The chain of modules with Computer Setup in it."""
    for chain in chains(rom):
        mods = modules(rom, chain)
        for m in mods:
            entry = ENTRY.search(m.data[:ENTRY_WITHIN])
            service = SERVICE.search(m.data)
            if entry is not None and service is not None:
                bios = runtime(rom, _word(service))
                return Program(mods, m, entry.start(), bios) if bios is not None else None
        # (the one of 1998: called by the module of POST's late part, and the lower part of the
        # BIOS's segment is a module as well)
        low = next((m for m in mods if m.segment == LOW_1998 and len(m.data) <= BOOT_1998), None)
        if low is None:
            continue
        bios = low.data.ljust(BOOT_1998, b"\xff") + rom[BOOT_1998 - 0x10000 :]
        for m in mods:
            if (presario := PRESARIO.search(m.data)) is not None:
                return Program(mods, m, presario.start(), bios)
        setup = next((m for m in mods if m.segment == SETUP_1998 and NAME in m.data), None)
        calls = (CALL_1998.search(m.data) for m in mods if m is not setup)
        call = next((c for c in calls if c is not None), None)
        if setup is not None and call is not None:
            return Program(mods, setup, _word(call), bios)
    return None


class ComputerSetup:
    def __init__(self, rom: bytes):
        program = find_program(rom)
        if program is None:
            raise ValueError("Computer Setup was not found among the modules of this ROM")
        mods, setup, entry, bios = program
        hints = b"".join(m.data for m in mods)
        emu = bios_emu.BiosEmulator(
            rom, cmos=ami_setup.default_cmos(), max_instructions=60_000_000, hints=hints
        )
        self.emu, uc = emu, emu.uc
        emu._set_a20(True)
        emu.shadow_open = True  # (it has switches in the BIOS's segment)
        emu._protect()
        uc.mem_write(0xE0000, bytes(0x10000))
        self.extended: int | None = None
        uc.mem_write(0xF0000, self._with_extended(rom, bios))
        for m in mods:
            if m.segment == HIGH:  # (its first 16 bytes are the reset vector's)
                uc.mem_write(0x100000, m.data[16:])
            elif 0xE000 <= m.segment < 0xF000:
                uc.mem_write(m.segment << 4, m.data)
        uc.mem_write(setup.segment << 4, setup.data.replace(IDLE, b"\x90" + IDLE[1:]))
        end = (setup.segment << 4) + len(setup.data)
        if (languages := LANGUAGES.search(setup.data)) is not None:
            end = self._languages(program, _word(languages))
        for i, node in enumerate(self._nodes(bios)):  # (POST numbers them)
            uc.mem_write(0xF0000 + node + 2, bytes([i]))
        for vector, offset in VECTORS.items():
            uc.mem_write(vector * 4, struct.pack("<HH", offset, 0xF000))
        emu.board_chips.update(dict.fromkeys(ClockAlias.PORTS, ClockAlias(emu)))
        for counter in COUNTER.finditer(bios):
            emu.board_chips[_word(counter)] = Counter()
        for low, high in ((0, (setup.segment << 4) - 1), (end, LOW_TOP - 1)):
            uc.hook_add(UC_HOOK_BLOCK, self._absent, None, low, high)
        if (call := ALLOCATE.search(setup.data)) is not None:
            place = (_word(call, 2) << 4) + _word(call)
            uc.hook_add(UC_HOOK_CODE, self._memory_manager, None, place, place)
            uc.mem_write(FREE, struct.pack("<I", FREE + 4))
        uc.mem_write((STACK << 4) + STACK_TOP, struct.pack("<HH", 0, RETURN))
        uc.mem_write(RETURN << 4, b"\xf4")
        self.upper_shown = False
        if (bank := BANK.search(bios)) is not None:
            place = 0xF0000 + bank.start()
            uc.hook_add(UC_HOOK_CODE, self._bank, None, place, place)
        self.start = setup.segment, entry
        self.table = table_defaults(mods, bytes(emu.cmos) + bytes(emu.cmos_hi))
        emu.max_seconds = RUN_SECONDS
        self.fresh = emu.snapshot()

    def _with_extended(self, rom: bytes, bios: bytes) -> bytes:
        """The BIOS with the settings behind the CMOS RAM in its own copy, and the flash sector
        with their defaults around it."""
        if (path := EXTENDED.search(bios)) is None:
            return bios
        jump = path.start(1) - 3 - path.start() - 2  # (to the "push ds")
        bios = bios[: path.start()] + bytes((0xEB, jump)) + bios[path.start() + 2 :]
        segment = _word(path) << 4
        self.extended = segment + _word(path, 2) + 0x100
        if (sector := SECTOR.search(rom)) is not None:
            self.emu.uc.mem_write(segment, rom[sector.start() :][: 0xF0000 - segment])
        return EXTENDED_THERE.sub(YES, bios)

    def _languages(self, program: Program, table: int) -> int:
        """The module with the languages, the English texts put behind it, and the letters of the
        graphics screen; the end of all that."""
        uc, setup = self.emu.uc, program.setup
        texts = next((m for m in program.modules if m.segment == setup.segment + 0x1000), None)
        english = next((e for m in program.modules if (e := ENGLISH.search(m.data))), None)
        if texts is None or english is None:
            raise ValueError("Computer Setup's texts were not found in this ROM")
        uc.mem_write(texts.segment << 4, texts.data)
        first = int.from_bytes(setup.data[table : table + 4], "little")
        font = FONT_AT.search(setup.data)
        texts_at, font_at = (
            first + int.from_bytes(uc.mem_read(first + at, 2), "little")
            for at in (0, _word(font) if font else 8)
        )
        uc.mem_write(texts_at, english.group(1) + b"\xff\xff")
        self.emu.graphics_font = bytes(uc.mem_read(font_at + FONT_HEAD, 0x1000)), 16
        self.emu.graphics_pitch, self.emu.planes_read_back = PITCH, True
        return max(texts_at + len(english.group(1)) + 2, (texts.segment << 4) + len(texts.data))

    @staticmethod
    def _nodes(bios: bytes) -> Iterator[int]:
        if (table := NODES.search(bios)) is not None:
            for at in range(_word(table), _word(table, 2), 2):
                yield int.from_bytes(bios[at : at + 2], "little")

    def _absent(self, uc: Any, address: int, _size: int, _user: object) -> None:
        """A far call to a service POST puts into the RAM (Computer Setup asks one to switch the
        caches), which is not there: back to the caller."""
        if not any(uc.mem_read(address, 16)):
            self._return(uc)

    @staticmethod
    def _return(uc: Any) -> None:
        sp = uc.reg_read(UC_X86_REG_SP)
        ip, cs = struct.unpack("<HH", uc.mem_read((uc.reg_read(UC_X86_REG_SS) << 4) + sp, 4))
        uc.reg_write(UC_X86_REG_SP, (sp + 4) & 0xFFFF)
        uc.reg_write(UC_X86_REG_CS, cs)
        uc.reg_write(UC_X86_REG_EIP, ip)

    def _bank(self, uc: Any, _address: int, _size: int, _user: object) -> None:
        """The CMOS RAM's other half, but for the clock (each access goes back to the lower)."""
        if (upper := bool(uc.reg_read(UC_X86_REG_CH) & 1)) != self.upper_shown:
            self.upper_shown = upper
            low, high = bytes(self.emu.cmos), bytes(self.emu.cmos_hi)
            self.emu.cmos[0x0E:], self.emu.cmos_hi[0x0E:] = high[0x0E:], low[0x0E:]

    def _memory_manager(self, uc: Any, _address: int, _size: int, _user: object) -> None:
        """POST's memory manager (the BIOS's own has no memory to give without POST): windows
        are opened and closed in turn, so memory from a given one on is free again."""
        stack = (uc.reg_read(UC_X86_REG_SS) << 4) + uc.reg_read(UC_X86_REG_SP)
        function, value = struct.unpack("<HI", uc.mem_read(stack + 4, 6))
        (free,) = struct.unpack("<I", uc.mem_read(FREE, 4))
        if function == 0:
            place, free = free, free + 16 * value
        else:  # (2: give back)
            place, free = 0, min(free, value) if value > FREE else free
        uc.mem_write(FREE, struct.pack("<I", free))
        uc.reg_write(UC_X86_REG_AX, place & 0xFFFF)
        uc.reg_write(UC_X86_REG_DX, place >> 16)
        self._return(uc)

    def run(self) -> Screen:
        """The first menu (English is the first language offered)."""
        screen = self.emu.run(*self.start, STACK, STACK_TOP)
        return screen if MENU_BAR.search(screen.text()) else self.press(ENTER)

    def press(self, *keys: int) -> Screen:
        self.emu.keys = list(keys)
        return self.emu.resume()

    def set_defaults(self) -> None:
        """Its own "Set Defaults and Exit": the BIOS writes its defaults and restarts, here to the
        first menu again. (The one of 1998 only asks POST for them, which has a table.)"""
        if self.table is not None:
            self.emu.cmos[0x0E:], self.emu.cmos_hi[:] = self.table[0x0E:0x80], self.table[0x80:]
            return
        self.emu.cmos_hi[5] |= 4  # (POST's note that there are defaults: the 1999 one asks)
        entries = [name for _, name in menu_entries(self.run())]
        item = next((i for i, name in enumerate(entries) if DEFAULTS.search(name)), None)
        if item is None:
            raise ValueError("Computer Setup did not show its File menu")
        extended, before = None, bytes(self.emu.cmos[0x0E:])
        for key in (DOWN,) * item + (ENTER, F10):
            self.press(key)
        cmos, cmos_hi = bytes(self.emu.cmos), bytes(self.emu.cmos_hi)
        if cmos[0x0E:] == before:
            raise ValueError("Computer Setup did not set its defaults")
        if self.extended is not None:
            extended = bytes(self.emu.uc.mem_read(self.extended, EXTENDED_SIZE))
        self.emu.restore(self.fresh)
        self.emu.cmos[0x0E:] = cmos[0x0E:]  # (the clock is not the defaults' business)
        self.emu.cmos_hi[:] = cmos_hi
        if self.extended is not None and extended is not None:
            self.emu.uc.mem_write(self.extended, extended)

    def screens(self) -> list[tuple[str, Screen, str]]:
        """The menus with what each entry opens, but for those that act at once or show what the
        hardware is asked for."""
        self.set_defaults()
        screen = self.run()
        out = []
        first = self.emu.snapshot()
        for number, menu in enumerate(re.split("  +", screen.text().splitlines()[1].strip())):
            if number:
                self.emu.restore(first)
                screen = self.press(*[RIGHT] * number)
            out.append((menu, screen, self.emu.stopped_reason or ""))
            opened = self.emu.snapshot()
            for item, (_, name) in enumerate(menu_entries(screen)):
                if ACTIONS.search(name):
                    continue
                self.emu.restore(opened)
                dialog = self._dialog(item)
                if dialog is not None:
                    out.append((f"{menu} - {name}", dialog, self.emu.stopped_reason or ""))
        return out

    def _dialog(self, item: int) -> Screen | None:
        """What a menu's entry opens, or None: nothing, or a list only POST could fill."""
        if item:
            self.press(*[DOWN] * item)
        screen = self.press(ENTER)
        if (box := find_box(screen)) is not None and box.title == "Help":  # (shown first)
            screen = self.press(SPACE)
            box = find_box(screen)
        if box is None or self.emu.stopped_reason not in WAITING:
            return None
        lines = screen.text().splitlines()
        rows = {y: lines[y][box.left + 1 : box.right] for y in range(box.top + 1, box.bottom)}
        if not any(re.search(r"\w", row) for row in rows.values()):
            return None
        for y, row in rows.items():
            for first, last in measured(box.title, row):
                self._blank(y, box.left + 1, first, last)
        return self.emu.screen()

    def _blank(self, row: int, left: int, first: int, last: int) -> None:
        """Clear a part of a dialog's row, as its first column is."""
        if self.emu.graphics_font is None:  # (text mode)
            for col in range(left + first, left + last):
                self.emu.uc.mem_write(0xB8000 + 2 * (row * 80 + col), b" ")
            return
        for line in range(row * PITCH + ROW_TOP, row * PITCH + ROW_TOP + 16):
            for plane in self.emu.vga_planes:
                at = line * 80 + left
                plane[at + first : at + last] = plane[at : at + 1] * (last - first)


class Box(NamedTuple):
    title: str
    left: int
    top: int
    right: int
    bottom: int


def find_box(screen: Screen) -> Box | None:
    """The dialog on the screen: a double line above it, with its title."""
    lines = screen.text().splitlines()
    for top, line in enumerate(lines):
        if (head := re.search("╒═+ (.+?) ═+╕", line)) is not None:
            left, right = head.start(), head.end() - 1
            for bottom in range(top + 1, len(lines)):
                if lines[bottom][left : left + 1] == "└":
                    return Box(head[1], left, top, right, bottom)
    return None


def menu_entries(screen: Screen) -> list[tuple[int, str]]:
    """The entries of the open pull-down list: (row, name)."""
    lines = screen.text().splitlines()
    out: list[tuple[int, str]] = []
    head = re.search("┌─+┐", lines[2]) if len(lines) > 2 else None
    if head is None:
        return out
    for row, line in enumerate(lines[3:], start=3):
        if line[head.start() : head.start() + 1] == "└":
            break
        if line[head.start() : head.start() + 1] == "│":
            out.append((row, line[head.start() + 1 : head.end() - 1].strip()))
    return out


def measured(title: str, row: str) -> list[tuple[int, int]]:
    """The parts of a dialog's row (columns from, to) that are not the ROM's but what POST found
    or the machine's own data: here only what the emulated memory held."""
    if title == "System IDs":
        return [(m.start(1), m.end(1)) for m in re.finditer(r"\[([^\]]*)\]", row)]
    if title == "System Information":  # (all behind the label: an empty version has odd signs)
        label = re.match(r"\s*\S.*?(?=\s{2})", row)
        if label is None or VERSION.search(row[label.end() :].strip()):
            return []
        return [(label.end(), len(row))]
    value = re.match(r"\s*(\S.*?)\s{2,}(\S.*?)\s*$", row)
    if value is None:
        return []
    return [value.span(2)] if value[1].startswith("<") else []


def is_compaq(rom: bytes) -> str:
    """Which program is in this ROM: "setup" (Computer Setup), "utility" (a server's small menu,
    see compaq_portable) or none ("")."""
    if MARK not in rom or MAGIC not in rom:
        return ""
    if find_program(rom) is not None:
        return "setup"
    return "utility" if any(SMALL in m.data for c in chains(rom) for m in modules(rom, c)) else ""

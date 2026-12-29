"""
Read the setup pages of Whizpro's BIOS (about 2002; Broadcom RX815 server boards with an Intel
815 chipset) from the ROM without running it.

Worked out on two BCM RX815 images, from the ROM's own unpacker and drawing code:
- the image starts with a chain of modules: a word, "{NAME}", then from +8 flags (8000h: packed),
  the unpacked size, the address, the packed size, the byte sum of what it unpacks to and the
  offset of the next module; the data follows at +20h, packed with LZHUF (a window of spaces);
- STPT holds the setup's texts and tables, each behind a mark of eight bytes: $SUTEXTA (number and
  offset of each text), $SUPAGES (14 bytes a page), $SUFIELD (20 bytes a field, the values' defaults
  included) and $SUDRAWA (texts drawn beside a page's fields); STPK is the program, with its eight
  colors;
- a field's type: 1 shown but not to be changed, 2 placed freely, 4 not shown on this board, 40h
  a number, 100h the value at its own column.
"""

from __future__ import annotations

import re
import struct

import sxd
from textscreen import Screen

HEADER, MODULE = 0x20, re.compile(rb"..\{[A-Z0-9_]{4}\}", re.S)
MARKS = (b"$SUTEXTA", b"$SUPAGES", b"$SUFIELD", b"$SUDRAWA")
END = 0xFFFF
PACKED, MAX_SIZE = 0x8000, 0x20000
COLORS = re.compile(rb"\x83\xe3\x0f\x2e\x8a\x87(..)", re.S)  # and bx,0Fh; mov al,cs:[bx+table]
DEFAULT_COLORS = bytes.fromhex("7117757871174717")
NORMAL, SELECTED, FIXED, HELP, KEYS, TITLE = 0, 1, 2, 4, 5, 7  # (numbers in the color table)
LOCKED, FREE, HIDDEN, NUMBER, OWN_COLUMN = 0x01, 0x02, 0x04, 0x40, 0x100
BAR, LINE, VALUES, TOP = 0x2B, 0x13, 0x1D, 4


def modules(rom: bytes) -> dict[str, tuple[int, int, int, int]]:
    """{name: (offset, flags, unpacked size, packed size)} of the chain at the image's start."""
    found: dict[str, tuple[int, int, int, int]] = {}
    at = 0
    while MODULE.match(rom, at) and at + HEADER <= len(rom):
        flags, size, _address, packed, _sum, after = struct.unpack_from("<HIIIHI", rom, at + 8)
        found.setdefault(rom[at + 3 : at + 7].decode("ascii"), (at, flags, size, packed))
        if after <= at:
            break
        at = after
    return found


def is_whizpro(rom: bytes) -> bool:
    return bool(MODULE.match(rom)) and {"STPT", "STPK", "POST"} <= modules(rom).keys()


def module(rom: bytes, name: str) -> bytes:
    at, flags, size, packed = modules(rom)[name]
    data = rom[at + HEADER : at + HEADER + packed]
    if not flags & PACKED:
        return data
    if size > MAX_SIZE:
        raise ValueError(f"a module of {size} bytes")
    return sxd.lzhuf(data, size, 0x20)


def _word(data: bytes, at: int) -> int:
    return int(struct.unpack_from("<H", data, at)[0])


class _Field:
    def __init__(self, data: bytes, at: int):
        self.number, self.type, self.row, self.col = struct.unpack_from("<HHBB", data, at)
        self.default = data[at + 10]
        self.label, self.values, self.help = struct.unpack_from("<3H", data, at + 14)


class WhizproStatic:
    def __init__(self, rom: bytes):
        if not is_whizpro(rom):
            raise ValueError("not a Whizpro BIOS")
        self.data = data = module(rom, "STPT")
        marks = [data.find(mark) for mark in MARKS]
        if min(marks) < 0:
            raise ValueError("the Whizpro setup's tables are missing")
        texts, pages, _fields, drawn = (mark + 8 for mark in marks)
        self.texts = {}
        while _word(data, texts) != END:
            start = _word(data, texts + 2)
            self.texts[_word(data, texts)] = data[start : data.index(b"\0", start)]
            texts += 4
        self.pages = []
        while _word(data, pages) != END:
            self.pages.append(struct.unpack_from("<7H", data, pages))
            pages += 14
        self.drawn = {}
        while _word(data, drawn) != END:
            self.drawn[_word(data, drawn)] = _word(data, drawn + 2)
            drawn += 4
        program = module(rom, "STPK")
        found = COLORS.search(program)
        table = _word(found[1], 0) if found else len(program)
        self.colors = program[table : table + 8]
        if len(self.colors) < 8:
            self.colors = DEFAULT_COLORS

    def screens(self) -> list[tuple[str, Screen, str]]:
        """[(title, screen, "")]: the main menu, then each of its pages that has fields."""
        out = []
        for page in self.pages:
            _number, flags, title, _help, _keys, first, end = page
            name = self.texts.get(title, b"").decode("cp437")
            if page is self.pages[0]:
                out.append((name, self._menu(), ""))
            elif first < end and not flags & HIDDEN:
                out.append((name, self._page(page), ""))
        return out

    def _frame(self, title: int, keys: int) -> Screen:
        """The empty screen: BIOS name, page title in its box, the two panels at the right."""
        s, color = Screen(), self.colors
        name = self.texts.get(1, b"")
        s.fill(0, 0, 79, 0, color[TITLE])
        s.write((80 - len(name)) // 2, 0, name, color[TITLE])
        s.fill(0, 1, 79, 24, color[NORMAL])
        s.fill(BAR, 1, BAR, 24, color[NORMAL], 0xB3)
        s.write(BAR, LINE, b"\xc3" + b"\xc4" * (79 - BAR), color[NORMAL])
        text = self.texts.get(title, b"")
        s.write(2, 1, b"\xda" + b"\xc4" * len(text) + b"\xbf", color[NORMAL])
        s.write(2, 2, b"\xb3" + text + b"\xb3", color[NORMAL])
        s.write(2, 3, b"\xc0" + b"\xc4" * len(text) + b"\xd9", color[NORMAL])
        s.fill(BAR + 2, LINE + 1, 79, 24, color[KEYS])
        for i, line in enumerate(self.texts.get(keys, b"").split(b"\r")[:5]):
            s.write(BAR + 2, LINE + 1 + i, line[: 78 - BAR], color[KEYS])
        return s

    def _help(self, s: Screen, number: int) -> None:
        """A help text in the upper panel, wrapped between words as the program does it."""
        s.fill(BAR + 2, 2, 79, LINE - 1, self.colors[HELP])
        row, col = 2, BAR + 2
        for word in re.findall(rb"[^ \t\r]+|[ \t\r]", self.texts.get(number, b"")):
            if word in b"\t\r" or (word != b" " and col > 79 - len(word)):
                row, col = row + 1, BAR + 2
            if row >= LINE:
                return
            if word not in b"\t\r":
                s.write(col, row, word, self.colors[HELP])
                col += len(word)

    def _menu(self) -> Screen:
        s = self._frame(self.pages[0][2], self.pages[0][4])
        shown = [page for page in self.pages[1:] if not page[1] & HIDDEN]
        for i, page in enumerate(shown):
            color = self.colors[NORMAL if i else SELECTED]
            if not i:
                s.fill(3, TOP, 28, TOP, color)
                self._help(s, page[3])
            s.write(3, TOP + i, self.texts.get(page[2], b""), color)
        return s

    def _page(self, page: tuple[int, ...]) -> Screen:
        number, _flags, title, _help, keys, first, end = page
        s = self._frame(title, keys)
        at = self.drawn.get(number, 0)
        while at and _word(self.data, at) != END:
            row, col, _color, text = struct.unpack_from("<4H", self.data, at)
            s.write(col, row, self.texts.get(text, b""), self.colors[NORMAL])
            at += 8
        fields = [_Field(self.data, at) for at in range(first, end, 20)]
        chosen = next((f for f in fields if not f.type & (LOCKED | HIDDEN)), None)
        for field in fields:
            if not field.type & HIDDEN:
                self._field(s, field, field is chosen)
        if chosen:
            self._help(s, chosen.help)
        return s

    def _field(self, s: Screen, field: _Field, chosen: bool) -> None:
        label, value = self.texts.get(field.label, b""), self._value(field)
        if field.type & FREE:
            row, col = field.row, field.col
            s.write(col, row, label, self.colors[NORMAL])
            col += len(label) + 2 if label else 0
        else:
            row = field.row + TOP
            start = field.col if not field.number else VALUES - 1 - len(label)
            s.write(start, row, label, self.colors[NORMAL])
            col = VALUES + (field.col if field.type & OWN_COLUMN else 0)
        color = self.colors[FIXED if field.type & LOCKED else SELECTED if chosen else NORMAL]
        if chosen:
            s.fill(
                col, row, col + (max(len(value), 1) - 1 if field.type & NUMBER else 12), row, color
            )
        s.write(col, row, value, color)

    def _value(self, field: _Field) -> bytes:
        """The manufacturer's default; empty for what only exists at run time (date, voltages)."""
        if field.type & NUMBER:
            return b"%02d" % field.default
        values = self.texts.get(field.values, b"").split(b"\t")
        return values[field.default] if field.default < len(values) else b""

"""
Read the menus and dialogues of Insyde's (before 1999 SystemSoft's) "BIOS SCU", the setup program
of notebook BIOSes, from the ROM without running it.

Worked out on Relisys TR3230 (SiS chipset, SCU 4.00.05 of 02/25/03):
- a module: EEh 88h, a name of eight characters, 0Ch, 88h, the packed size, three bytes, the
  segment, a checksum; the packed data at +14h, behind one 33-byte block (DDh 88h, name, version,
  date) for each 1 in the upper half of the byte at +0Ah;
- packed: a byte 0nh is followed by n + 1 literal bytes, a byte ldh (l > 0) with the next one is a
  match of l + 1 bytes at a distance of 12 bits;
- RSM_ENGL holds the resources: a list of (offset, number) pairs, ended by FFFFh, for texts (20xxh,
  30xxh: several lines), menus (40xxh), dialogues (50xxh) and controls (80xxh);
- a menu: offsets of the lists of its entries' numbers (FFFEh: a line), titles and help texts;
- a dialogue: number, column and row, width and height of each control, FFFFh twice, then its size;
- a control: kind (1 text, 2 button, 3 one of a list, 4 a drop-down list, 5 check boxes, 6 number,
  7 password), a width, the setting's number, title, help, and for a list the offsets of the
  options' texts and of their values.
The program's colors and frames are drawn here as such programs of the time looked, not read.
"""

from __future__ import annotations

import re
import struct

from textscreen import Screen

MODULE, HEADER, BLOCK = b"\xee\x88", 0x14, 0x21
ENGLISH = MODULE + b"RSM_ENGL"
VERSION = b"RCTEXT: Version"
END, SEPARATOR = 0xFFFF, 0xFFFE
MAX_SIZE = 0x10000
MAIN_MENU = 0x4011
BACK, BAR, BOX, CHOSEN, KEY, STATUS = 0x17, 0x70, 0x70, 0x1F, 0x74, 0x30
RADIO, DROP_DOWN, CHECK, NUMBER, PASSWORD, BUTTON, TEXT = 3, 4, 5, 6, 7, 2, 1


def is_insyde_scu(rom: bytes) -> bool:
    return MODULE + b"BIOS SCU" in rom and ENGLISH in rom


def unpack(data: bytes) -> bytes:
    out, at = bytearray(), 0
    while at + 1 < len(data) and len(out) < MAX_SIZE:
        control = data[at]
        if control < 0x10:
            out += data[at + 1 : at + 2 + control]
            at += 2 + control
            continue
        distance = (control & 0x0F) << 8 | data[at + 1]
        if not 0 < distance <= len(out):
            raise ValueError("bad packed data in the SCU")
        for _ in range((control >> 4) + 1):
            out.append(out[-distance])
        at += 2
    return bytes(out)


def module(rom: bytes, start: int) -> bytes:
    size = int(struct.unpack_from("<H", rom, start + 12)[0])
    first = start + HEADER + BLOCK * (rom[start + 10] >> 4)
    return unpack(rom[first : start + HEADER + size])


class InsydeScu:
    def __init__(self, rom: bytes):
        if not is_insyde_scu(rom):
            raise ValueError("not an Insyde SCU")
        self.data = module(rom, rom.index(ENGLISH))
        self.items = self._index()
        if MAIN_MENU not in self.items:
            raise ValueError("the SCU's menus were not found")

    def _word(self, at: int) -> int:
        return int(struct.unpack_from("<H", self.data, at)[0])

    def _index(self) -> dict[int, int]:
        """{number: offset}: the pairs in front of the resource compiler's version text."""
        end = self.data.find(VERSION)
        items: dict[int, int] = {}
        at = self.data.rfind(b"\xff\xff\xff\xff", 0, max(end, 0)) - 4
        while at > 0:
            offset, number = struct.unpack_from("<2H", self.data, at)
            if number < 0x2000 or number >= SEPARATOR or offset >= len(self.data):
                break
            items.setdefault(number, offset)
            at -= 4
        return items

    def _words(self, at: int) -> list[int]:
        out = []
        while at + 2 <= len(self.data) and self._word(at) != END:
            out.append(self._word(at))
            at += 2
        return out

    def _text(self, at: int) -> bytes:
        return self.data[at : self.data.index(b"\0", at)] if at else b""

    def _menu(self, number: int) -> list[tuple[int, bytes, bytes]]:
        """[(number, title, help)] of a menu's entries; number FFFEh is a line."""
        lists = (self._words(self._word(self.items[number] + 2 * i)) for i in range(3))
        return [(n, self._text(title), self._text(help_)) for n, title, help_ in zip(*lists)]

    def screens(self) -> list[tuple[str, Screen, str]]:
        """[(title, screen, "")]: each pull-down menu, and behind it the dialogues it opens."""
        out = []
        bar = self._menu(MAIN_MENU)
        for number, title, _help in bar:
            entries = self._menu(number) if number in self.items else []
            menu = _plain(title)
            out.append((menu, self._pull_down(bar, number, entries), ""))
            for entry, name, help_ in entries:
                if entry >> 8 == 0x50 and entry in self.items:
                    page = self._dialogue(bar, number, entry, name, help_)
                    out.append((f"{menu} - {_plain(name).rstrip('. ')}", page, ""))
        return out

    def _desk(self, bar: list[tuple[int, bytes, bytes]], chosen: int, status: bytes) -> Screen:
        s = Screen()
        s.fill(0, 0, 79, 24, BACK)
        s.fill(0, 0, 79, 0, BAR)
        col = 2
        for number, title, _help in bar:
            _label(s, col, 0, b" " + title + b" ", CHOSEN if number == chosen else BAR)
            col += len(_bare(title)) + 3
        s.fill(0, 22, 79, 24, STATUS)
        for i, line in enumerate(_wrapped(status, 78)[:3]):
            s.write(1, 22 + i, line, STATUS)
        return s

    def _pull_down(self, bar: list[tuple[int, bytes, bytes]], number: int, entries: list) -> Screen:
        s = self._desk(bar, number, entries[0][2] if entries else b"")
        col = 2
        for entry, title, _help in bar:
            if entry == number:
                break
            col += len(_bare(title)) + 3
        width = max((len(_bare(e[1])) for e in entries), default=0) + 4
        _frame(s, col, 1, width, len(entries) + 2)
        for i, (entry, title, _help) in enumerate(entries):
            if entry == SEPARATOR:
                s.write(col, 2 + i, b"\xc3" + b"\xc4" * (width - 2) + b"\xb4", BOX)
                continue
            if not i:
                s.fill(col + 1, 2, col + width - 2, 2, CHOSEN)
            _label(s, col + 2, 2 + i, title, BOX if i else CHOSEN)
        return s

    def _dialogue(
        self,
        bar: list[tuple[int, bytes, bytes]],
        menu: int,
        number: int,
        title: bytes,
        status: bytes,
    ) -> Screen:
        words = self._words(self.items[number])
        size = self._word(self.items[number] + 2 * len(words) + 4)
        width, height = min(size & 0xFF, 80), min(size >> 8, 21)
        controls = [tuple(words[i : i + 3]) for i in range(0, len(words) - 2, 3)]
        known = [c for c in controls if c[0] in self.items]
        lists = [line for c in known for line in self._options(self.items[c[0]], c[0])]
        left, top = (80 - width) // 2, max(1, min((22 - height) // 2, 22 - height - len(lists)))
        if known and known[0][0] >> 8 == 0x80:  # (the first control has the focus: its help)
            help_ = self._text(self._word(self.items[known[0][0]] + 6))
            status = help_ or status
        s = self._desk(bar, menu, status)
        for i, choices in enumerate(lists[: max(0, 22 - top - height)]):
            s.write(1, top + height + i, choices, BACK)
        _frame(s, left, top, width, height, b" " + _bare(title).rstrip(b". ") + b" ")
        for control, place, room in known:
            col, row = left + (place & 0xFF), top + (place >> 8)
            if control >> 8 == 0x30:  # some lines of text
                for i, line in enumerate(self._words(self.items[control])):
                    s.write(col, row + i, self._text(line), BOX)
            else:
                self._control(s, self.items[control], (col, row), room)
        return s

    def _options(self, at: int, number: int) -> list[bytes]:
        """What can be chosen in a drop-down list, as lines for below the dialogue."""
        if number >> 8 != 0x80 or self.data[at] != DROP_DOWN:
            return []
        options = [_bare(self._text(o)).strip() for o in self._words(self._word(at + 8))]
        title = _bare(self._text(self._word(at + 4))).strip(b" :")
        return _wrapped(title + b": " + b", ".join(options), 78)

    def _control(self, s: Screen, at: int, place: tuple[int, int], room: int) -> None:
        (col, row), width, height = place, room & 0xFF, room >> 8
        kind = self.data[at]
        title = self._text(self._word(at + 4))
        if kind == BUTTON:
            s.write(col, row, b"[" + _bare(title).center(max(width - 2, 0)) + b"]", BOX)
            return
        options = []
        if kind in (RADIO, DROP_DOWN, CHECK):
            options = [self._text(o) for o in self._words(self._word(at + 8))]
        if kind in (RADIO, CHECK) and height > 1:
            _frame(s, col, row, width, height, _bare(title))
            mark = b"[ ] " if kind == CHECK else b"( ) "
            rows = height - 2
            cell = (width - 2) // max(1, -(-len(options) // rows))
            for i, option in enumerate(options):
                x, y = col + 1 + i // rows * cell, row + 1 + i % rows
                _label(s, x, y, mark + option, BOX)
            return
        if kind == CHECK:
            _label(s, col, row, b"[ ] " + b" ".join(options or [title]), BOX)
            return
        _label(s, col, row, title, BOX)
        if kind == TEXT:
            return
        # (empty: the ROM does not say which option of a drop-down list is the default)
        box = max(width - len(_bare(title)) - 3, 2)
        s.write(col + len(_bare(title)) + 1, row, b"[" + b" " * box + b"]", BOX)


def _bare(title: bytes) -> bytes:
    return title.replace(b"&", b"")


def _plain(title: bytes) -> str:
    return _bare(title).decode("cp437").strip()


def _label(s: Screen, col: int, row: int, text: bytes, attr: int) -> None:
    """A text whose key letter (behind "&") has its own color."""
    s.write(col, row, _bare(text), attr)
    key = text.find(b"&")
    if 0 <= key < len(text) - 1:
        s.put(col + key, row, text[key + 1], attr & 0xF0 | (KEY if attr == BOX else 0x0E) & 0x0F)


def _frame(s: Screen, col: int, row: int, width: int, height: int, title: bytes = b"") -> None:
    inner = max(width - 2, 0)
    s.fill(col, row, col + width - 1, row + height - 1, BOX)
    s.write(col, row, b"\xda" + b"\xc4" * inner + b"\xbf", BOX)
    for y in range(row + 1, row + height - 1):
        s.write(col, y, b"\xb3", BOX)
        s.write(col + width - 1, y, b"\xb3", BOX)
    s.write(col, row + height - 1, b"\xc0" + b"\xc4" * inner + b"\xd9", BOX)
    if title:
        s.write(col + 2, row, title[: max(width - 4, 0)], BOX)


def _wrapped(text: bytes, width: int) -> list[bytes]:
    lines = [b""]
    for word in re.split(rb"\s+", text.strip()):
        if lines[-1] and len(lines[-1]) + 1 + len(word) > width:
            lines.append(b"")
        lines[-1] = (lines[-1] + b" " + word).strip()
    return lines

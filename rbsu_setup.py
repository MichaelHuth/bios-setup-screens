"""
Read the pages of HP's ROM-Based Setup Utility (RBSU, ProLiant servers) from the ROM without
running it: POST needs the server's chipset, management processor and memory modules.

Worked out on the ProLiant ML310 G3 (system ROM W02 of 08/03/2007, RBSU 2.10):
- the ROM holds its modules as LHA members with the method name "-dc5-", which is -lh5- (the
  headers' CRC-16 agrees); RBSU is "rbsu.bin";
- a text record is 01, its length, the item number, the option number (0: the item itself), the
  language (1: English), the kind of text, the text's length and the text with a 0 behind it
  (items: kind 5, options: 6, an item's help: 36h, key hints: 8, a page's title: its own kind);
- in front of an item's texts is its record: the number of the page, its length, a tag of four
  letters stored backwards, the item number, where the value is kept, the number of options and
  for each option the register, mask and value;
- the ROM does not say which option is the default: all of an item's options are listed.
The order of the main menu's entries is that of such servers' screens, not read from the ROM.
"""

from __future__ import annotations

import struct
import textwrap

import lzh
from textscreen import Screen

METHOD, MODULE = b"-dc5-", b"rbsu.bin\0"
ENGLISH, NO_ITEM = 1, 0
ITEM, OPTION, HINT, TITLE, HELP = 5, 6, 8, 1, 0x36
# the main menu: (kind of its text, the number of the page's items or None: no list in the ROM)
MAIN = (
    (0x0B, 2),
    (0x09, None),
    (0x65, None),
    (0x0A, None),
    (0x15, None),
    (0x1D, 4),
    (0x1F, 12),
    (0x6D, 14),
    (0x20, None),
    (0x21, 7),
    (0x04, None),
)
# pages below them: (kind of the title or the number of the item that opens it, items, parent)
BELOW = ((0x2A, 6, 0x20), (0x2D, 9, 0x20), (0x2B, 10, 0x20))
PROCESSOR_PAGE, PAGE_ITEM = 17, 11  # the items behind "Processor Options"; "opens a page"
MAX_OPTIONS = 16
BLUE, BRIGHT, VALUE, BAR = 0x17, 0x1F, 0x1E, 0x70
TOP, LEFT, WIDTH, VALUE_COL, LAST = 4, 2, 76, 42, 20


def module(rom: bytes) -> bytes | None:
    """RBSU unpacked, or None: not in this ROM, or damaged."""
    at = rom.find(METHOD)
    while at >= 2:
        head = at - 2
        size, name_length = rom[head], rom[head + 21]
        if rom[head + 22 : head + 22 + name_length] == MODULE:
            packed, full = struct.unpack_from("<II", rom, head + 7)
            (crc,) = struct.unpack_from("<H", rom, head + 22 + name_length)
            start = head + 2 + size
            try:
                data = lzh.decompress(rom[start : start + packed], full, b"-lh5-")
            except ValueError:
                return None
            return data if lzh.crc16(data) == crc else None
        at = rom.find(METHOD, at + 1)
    return None


def is_rbsu(rom: bytes) -> bool:
    return METHOD in rom and MODULE in rom and module(rom) is not None


class Rbsu:
    def __init__(self, rom: bytes):
        data = module(rom)
        if data is None:
            raise ValueError("no ROM-Based Setup Utility in this ROM")
        self.texts: dict[tuple[int, int, int], str] = {}  # (item, option, kind) -> text
        self.title = ""
        self.pages: dict[int, list[tuple[int, bool]]] = {}  # page -> (item, opens a page)
        self._read(data)
        if not self.title or 2 not in self.pages:
            raise ValueError("the ROM-Based Setup Utility's tables were not found")

    def _read(self, data: bytes) -> None:
        records = []
        at = 0
        while at < len(data) - 10:
            size = int.from_bytes(data[at + 1 : at + 3], "little")
            record = data[at : at + size]
            if self._is_text(record, size):
                item, option, language, kind = record[3:7]
                text = record[8:-1].decode("cp437")
                if language == ENGLISH:
                    if item == NO_ITEM and option == 0 and kind == TITLE and "Setup" in text:
                        self.title = text
                    self.texts.setdefault((item, option, kind), text)
                at += size
            elif 9 <= size < 0x200 and 0 < data[at] < 0x20 and self._is_tag(record[3:7]):
                records.append((data[at], record[7], record[8]))
                at += size
            else:
                at += 1
        for page, item, place in records:
            entry = (item, place == PAGE_ITEM)
            if (item, 0, ITEM) in self.texts and entry not in self.pages.setdefault(page, []):
                self.pages[page].append(entry)

    @staticmethod
    def _is_text(record: bytes, size: int) -> bool:
        return (
            9 <= size == len(record)
            and record[0] == 1
            and record[7] == (size - 8) & 0xFF
            and record[-1] == 0
            and 0 not in record[8:-1]
        )

    @staticmethod
    def _is_tag(tag: bytes) -> bool:
        return len(tag) == 4 and all(c in b"0123456789" or 0x41 <= c <= 0x5A for c in tag)

    def _text(self, kind: int) -> str:
        """The text of a kind that only one item has (a page's title)."""
        return next((t.strip() for (_, o, k), t in self.texts.items() if k == kind and not o), "")

    def screens(self) -> list[tuple[str, Screen, str]]:
        """[(title, screen, "")]: the main menu, then the pages whose items are in the ROM."""
        names = [(self._text(kind), page) for kind, page in MAIN]
        entries = [(name, "") for name, _ in names if name]
        out = [("Main menu", self._draw("", entries, ""), "")]
        below = [(self._text(kind), page, self._text(up)) for kind, page, up in BELOW]
        for name, page in names:
            if name and page is not None and self.pages.get(page):
                out.append((name, self._page(name, page), ""))
                if any(opens for _, opens in self.pages[page]) and PROCESSOR_PAGE in self.pages:
                    item = next(item for item, opens in self.pages[page] if opens)
                    inner = self.texts[item, 0, ITEM].strip(" .")
                    path = f"{name} - {inner}"
                    out.append((path, self._page(path, PROCESSOR_PAGE), ""))
            for inner, inner_page, parent in below:
                if name and parent == name and self.pages.get(inner_page):
                    path = f"{name} - {inner}"
                    out.append((path, self._page(path, inner_page), ""))
        return out

    def _page(self, title: str, page: int) -> Screen:
        entries = []
        for item, _ in self.pages[page]:
            options = [self.texts.get((item, n, OPTION), "") for n in range(1, MAX_OPTIONS)]
            entries.append((self.texts[item, 0, ITEM].strip(), " / ".join(filter(None, options))))
        return self._draw(title, entries, self.texts.get((self.pages[page][0][0], 0, HELP), ""))

    def _draw(self, title: str, entries: list[tuple[str, str]], note: str) -> Screen:
        s = Screen(attr=BLUE)
        for row, text in enumerate(self.title.split("\r\n")[:2]):
            s.write(LEFT, row, text.encode("cp437", "replace")[:WIDTH], BRIGHT)
        s.write(LEFT, 2, title.encode("cp437", "replace")[:WIDTH], VALUE)
        # (an item's options over as many lines as they need, if the page has the room)
        width, room = LEFT + WIDTH - 1 - VALUE_COL, LAST - TOP - 1
        rows = [
            (name if not n else "", line)
            for name, value in entries
            for n, line in enumerate(textwrap.wrap(value, width) or [""])
        ]
        if len(rows) > room:
            rows = [(n, textwrap.shorten(v, width, placeholder=" ...")) for n, v in entries[:room]]
        right, bottom = LEFT + WIDTH - 1, TOP + len(rows) + 1
        for row, (first, middle, last) in {TOP: b"\xda\xc4\xbf", bottom: b"\xc0\xc4\xd9"}.items():
            s.write(LEFT, row, bytes([first, *[middle] * (WIDTH - 2), last]), BLUE)
        for n, (name, value) in enumerate(rows):
            row = TOP + 1 + n
            s.write(LEFT, row, b"\xb3", BLUE)
            s.write(right, row, b"\xb3", BLUE)
            line = (" " + name).ljust(VALUE_COL - LEFT - 1) if value else f" {name} "
            s.write(LEFT + 1, row, line.encode("cp437", "replace"), BLUE if n else BAR)
            s.write(VALUE_COL, row, value.encode("cp437", "replace")[: right - VALUE_COL], VALUE)
        for n, text in enumerate(note.split("\r\n")[: 24 - bottom - 1]):
            s.write(LEFT, bottom + 1 + n, text.encode("cp437", "replace")[:WIDTH], BLUE)
        return s

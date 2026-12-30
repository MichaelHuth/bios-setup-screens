"""
Intel's own firmware of its workstation boards (OR840, 2000): the "BIOS Configuration Manager".

The setup is a 32-bit Windows program (PE, drawn with the PEG window library in 640x480 with 16
colors), kept as one of the packed objects of the flash chip beside its fonts, its help file, the
start picture and the configuration database with all settings. It is run here in an emulator: the
firmware's core is loaded as its own load records say, the core's own service table and database
functions are used, and the setup's windows are the pictures.

An object is packed data (LZARI: LZSS with an arithmetic coder, H. Okumura, 1989), a name of up to
16 characters and a header F0 F6 23 01 with the number of 16-byte paragraphs before the name.
"""

from __future__ import annotations

import collections
import re
import struct
from typing import Any, Callable

from PIL import Image
from unicorn import UC_ARCH_X86, UC_HOOK_CODE, UC_HOOK_INSN, UC_HOOK_MEM_READ, UC_HOOK_MEM_WRITE
from unicorn import UC_MODE_32, Uc, UcError
from unicorn.x86_const import (
    UC_X86_INS_IN,
    UC_X86_INS_OUT,
    UC_X86_REG_EAX,
    UC_X86_REG_ECX,
    UC_X86_REG_EDX,
    UC_X86_REG_EIP,
    UC_X86_REG_ESP,
)

MARK = b"CDB_FMM_OBJECT"
HEADER = b"\xf0\xf6\x23\x01"
WINDOW, LOOKAHEAD, THRESHOLD = 4096, 60, 2
QUARTER = 1 << 15
CORE = 0xFC000000  # the core's RAM, below it the memory given out here
HEAP, STACK, STOP = 0xFB800000, 0x700F0000, 0x70000000
WIDTH, HEIGHT = 640, 480
# the core's services (offsets in its table) that are answered here
LOAD, SIZE, MALLOC, FREE, KEY, MOUSE, MOUSE_START = 0xA0, 0xB4, 0x54, 0x58, 0xD8, 0xF4, 0xF0
CLOCK, BIOS_INT, DATABASE, SET_VALUE = 0x154, 0x148, 0x15C, 0x7C
NOT_FOUND = 0x2D
DRAW_TEXT = 25  # the screen driver's virtual function: a point, the text, its colors
RIGHT = 0x4D00
TABS = range(40, 60)  # the lines the tabs' names are in, below the window's title


def is_intel_cm(rom: bytes) -> bool:
    return MARK in rom and b"PIMdHdr\0" in rom and b"CM_PIM" in rom


def unlzari(data: bytes) -> bytes:
    """Everything the arithmetic coder's data holds (it has no end mark: see objects())."""
    count = 256 - THRESHOLD + LOOKAHEAD
    freq = [0] + [1] * count
    cum = list(range(count, -1, -1))
    symbols = [0, *range(count)]
    place = [0] * (WINDOW + 1)
    for i in range(WINDOW, 0, -1):
        place[i - 1] = place[i] + 10000 // (i + 200)
    low, high, bits = 0, 4 * QUARTER, len(data) * 8
    value, at = int.from_bytes(data[:3], "big") >> 7, 17
    out = bytearray()
    window, r = bytearray(b" " * WINDOW), WINDOW - LOOKAHEAD

    def narrow(table: list[int], size: int) -> int:
        """The symbol the value lies in, and the coder's next interval."""
        nonlocal low, high, value, at
        span = high - low
        x = ((value - low + 1) * table[0] - 1) // span
        i, j = 1, size
        while i < j:
            k = (i + j) // 2
            if table[k] > x:
                i = k + 1
            else:
                j = k
        high = low + span * table[i - 1] // table[0]
        low += span * table[i] // table[0]
        while True:
            if low >= 2 * QUARTER:
                shift = 2 * QUARTER
            elif low >= QUARTER and high <= 3 * QUARTER:
                shift = QUARTER
            elif high > 2 * QUARTER:
                return i
            else:
                shift = 0
            low, high = 2 * (low - shift), 2 * (high - shift)
            bit = data[at >> 3] >> (7 - (at & 7)) & 1 if at < bits else 0
            value = 2 * (value - shift) + bit
            at += 1

    while at < bits + 17:
        i = narrow(cum, count)
        char = symbols[i]
        if cum[0] >= QUARTER - 1:  # the model's counts are halved
            total = 0
            for k in range(count, 0, -1):
                cum[k] = total
                freq[k] = (freq[k] + 1) >> 1
                total += freq[k]
            cum[0] = total
        k = i
        while freq[k] == freq[k - 1]:
            k -= 1
        if k < i:
            symbols[k], symbols[i] = symbols[i], symbols[k]
        freq[k] += 1
        for n in range(k):
            cum[n] += 1
        if char < 256:
            chunk = bytes([char])
        else:
            start = r - narrow(place, WINDOW)
            chunk = b""
            for n in range(char - 255 + THRESHOLD):
                chunk += window[(start + n) % WINDOW :][:1]
                window[(r + n) % WINDOW] = chunk[n]
        for c in chunk:
            window[r] = c
            r = (r + 1) % WINDOW
        out += chunk
    return bytes(out)


def objects(rom: bytes) -> dict[str, bytes]:
    """The packed objects of the flash chip by name. (The length unpacked, before the name, only
    cuts off what the coder's last bits still give.)"""
    found: dict[str, bytes] = {}
    for m in re.finditer(re.escape(HEADER), rom):
        at = m.start()
        paragraphs, letters = struct.unpack_from("<HB", rom, at + 4)
        size = struct.unpack_from("<I", rom, at + 12)[0]
        start = at - 16 - 16 * paragraphs
        name = rom[at - 16 : at - 16 + letters]
        if 0 < size <= 16 * paragraphs and start >= 0 and name.isascii():
            data = unlzari(rom[start : start + size])
            if info := re.search(rb"\x01\x00\x01\x00(.{4})\xff*$", rom[at - 40 : at - 16], re.S):
                data = data[: int.from_bytes(info[1], "little")]
            found.setdefault(name.decode(), data)
    return found


def load_records(rom: bytes) -> list[tuple[int, bytes]]:
    """The core's load records: 02h, address, length and data, or 03h, address, length, value."""
    for start in range(0x80000, min(0x80100, len(rom))):
        at, records = start, []
        while at + 14 <= len(rom) and rom[at] in (2, 3):
            address = struct.unpack_from("<I", rom, at + 1)[0]
            if rom[at] == 2:
                size = struct.unpack_from("<H", rom, at + 5)[0]
                records.append((address, rom[at + 7 : at + 7 + size]))
                at += 7 + size
            else:
                size, _, value = struct.unpack_from("<IIB", rom, at + 5)
                records.append((address, bytes([value]) * min(size, 0x10000)))
                at += 14
        if len(records) > 100:
            return records
    raise ValueError("the load records of Intel's firmware core were not found")


class Planes:
    """The VGA's four planes behind A0000-AFFFF, as far as the setup's screen driver uses them."""

    def __init__(self, uc: Uc) -> None:
        self.planes = [bytearray(0x10000) for _ in range(4)]
        self.latch = [0] * 4
        self.sequencer = bytearray(b"\0\0\x0f\0\0\0\0\0")
        self.graphics = bytearray(16)
        self.graphics[8] = 0xFF
        self.index = [0, 0]
        uc.hook_add(UC_HOOK_MEM_WRITE, self._write, None, 0xA0000, 0xAFFFF)
        uc.hook_add(UC_HOOK_MEM_READ, self._read, None, 0xA0000, 0xAFFFF)

    def port(self, port: int, value: int) -> None:
        if port in (0x3C4, 0x3CE):
            self.index[port == 0x3CE] = value
        elif port == 0x3C5:
            self.sequencer[self.index[0] & 7] = value
        elif port == 0x3CF:
            self.graphics[self.index[1] & 15] = value

    def _read(self, uc: Uc, _access: int, address: int, size: int, _value: int, _: Any) -> None:
        data = bytearray()
        for at in range(address - 0xA0000, address - 0xA0000 + size):
            self.latch = [p[at & 0xFFFF] for p in self.planes]
            data.append(self.latch[self.graphics[4] & 3])
        uc.mem_write(address, bytes(data))

    def _write(self, _uc: Uc, _access: int, address: int, size: int, value: int, _: Any) -> None:
        reset, enable, _, function, _, mode = self.graphics[:6]
        for k in range(size):
            at, byte = (address - 0xA0000 + k) & 0xFFFF, value >> 8 * k & 0xFF
            for i, plane in enumerate(self.planes):
                if not self.sequencer[2] >> i & 1:
                    continue
                old, mask = self.latch[i], self.graphics[8]
                full = 0xFF if reset >> i & 1 else 0
                if mode & 3 == 1:
                    plane[at] = old
                    continue
                if mode & 3 == 3:
                    new, mask = full, mask & byte
                elif mode & 3 == 2:
                    new = 0xFF if byte >> i & 1 else 0
                else:
                    new = full if enable >> i & 1 else byte
                new = (new, new & old, new | old, new ^ old)[function >> 3 & 3]
                plane[at] = new & mask | old & ~mask & 0xFF

    def image(self, palette: bytes) -> Image.Image:
        """The picture; `palette` has three 6-bit values per color."""
        pixels = bytearray(WIDTH * HEIGHT)
        for i, plane in enumerate(self.planes):
            layer = Image.frombytes("1", (WIDTH, HEIGHT), bytes(plane[: WIDTH * HEIGHT // 8]))
            bit = layer.convert("L").point([0] * 255 + [1 << i]).tobytes()
            pixels = bytearray(a | b for a, b in zip(pixels, bit))
        image = Image.frombytes("P", (WIDTH, HEIGHT), bytes(pixels))
        image.putpalette([min(v, 63) * 255 // 63 for v in palette[:48]])
        return image.convert("RGB")


class IntelCm:
    """The setup, run on the firmware's core; screens() goes through its tabs."""

    def __init__(self, rom: bytes) -> None:
        if not is_intel_cm(rom):
            raise ValueError("no Intel firmware with the BIOS Configuration Manager")
        self.objects = objects(rom)
        program = self.objects.get("CM_PIM", b"")
        if program[:2] != b"MZ" or MARK.decode() not in self.objects:
            raise ValueError("the packed setup program of Intel's firmware was not found")
        self.uc = uc = Uc(UC_ARCH_X86, UC_MODE_32)
        for start, size in ((0, 0x1000000), (HEAP, 0x900000), (STOP, 0x100000)):
            uc.mem_map(start, size)
        uc.mem_map(2**32 - len(rom), len(rom))
        uc.mem_write(2**32 - len(rom), rom)
        core = bytearray(0x100000)
        for address, data in load_records(rom):
            if CORE <= address < CORE + len(core) - len(data):
                core[address - CORE : address - CORE + len(data)] = data
            elif address < 0x100000:
                uc.mem_write(address, data)
        uc.mem_write(CORE, bytes(core))
        self.core = bytes(core)
        self.planes = Planes(uc)
        self.heap, self.blocks = HEAP, {}  # type: int, dict[int, int]
        self.keys: list[int] = []
        self.idle, self.ticks, self.cmos_index, self.refresh = 0, 0, 0, 0
        self.texts: list[tuple[int, int, str]] = []
        self.actions: collections.deque[Callable[[], None]] = collections.deque()
        self.mouse, self.pointer = (0, 0, 0), (WIDTH // 2, HEIGHT // 2)
        self.shown: list[tuple[str, Image.Image, str]] = []
        uc.hook_add(UC_HOOK_INSN, self._in, None, 1, 0, UC_X86_INS_IN)
        uc.hook_add(UC_HOOK_INSN, self._out, None, 1, 0, UC_X86_INS_OUT)
        self.table = self._service_table()
        self._serve()
        self.version = self._start_database()
        self.main, self.image = self._load_program(program)

    # the emulated machine
    def _dword(self, address: int) -> int:
        return struct.unpack("<I", self.uc.mem_read(address, 4))[0]

    def _text(self, address: int) -> str:
        """The text at an address, or nothing if there is no memory or no text."""
        try:
            raw = bytes(self.uc.mem_read(address, 128)).split(b"\0")[0]
        except UcError:
            return ""
        return raw.decode("latin-1")

    def _argument(self, number: int) -> int:
        return self._dword(self.uc.reg_read(UC_X86_REG_ESP) + 4 * number)

    def _return(self, value: int) -> None:
        stack = self.uc.reg_read(UC_X86_REG_ESP)
        self.uc.reg_write(UC_X86_REG_EAX, value & 0xFFFFFFFF)
        self.uc.reg_write(UC_X86_REG_EIP, self._dword(stack))
        self.uc.reg_write(UC_X86_REG_ESP, stack + 4)

    def _call(self, function: int, *arguments: int, seconds: int = 10) -> int:
        stack = struct.pack(f"<{len(arguments) + 1}I", STOP, *arguments)
        self.uc.mem_write(STACK, stack)
        self.uc.reg_write(UC_X86_REG_ESP, STACK)
        self.uc.reg_write(UC_X86_REG_ECX, 0)
        try:
            self.uc.emu_start(function, STOP, seconds * 1_000_000)
        except UcError as e:
            at = self.uc.reg_read(UC_X86_REG_EIP)
            raise ValueError(f"Intel's setup program stopped at {at:X}h: {e}") from e
        return self.uc.reg_read(UC_X86_REG_EAX)

    def _in(self, _uc: Uc, port: int, size: int, _: Any) -> int:
        if port == 0x71:  # the clock: noon on 2000-01-01, a Saturday
            clock = b"\0\0\0\0\x12\0\x06\x01\x01\0\x26\x02\0\x80"
            if self.cmos_index < len(clock):
                return clock[self.cmos_index]
            return 0x20 if self.cmos_index == 0x32 else 0
        if port == 0x61:
            self.refresh ^= 0x30
            return self.refresh
        return 0 if port == 0x64 else 0xFFFFFFFF >> (32 - 8 * size)

    def _out(self, _uc: Uc, port: int, size: int, value: int, _: Any) -> None:
        if port == 0x70:
            self.cmos_index = value & 0x7F
        for k in range(size):
            self.planes.port(port + k, value >> 8 * k & 0xFF)

    def _service_table(self) -> int:
        """The core's function that fills its service table, run; the table's address."""
        store = rb"\xc7\x05(....)(...\xfc)"
        found = (
            m
            for m in re.finditer(rb"\x55\x8b\xec(?=" + store * 8 + b")", self.core, re.S)
            if len(set(re.findall(store, self.core[m.end() : m.end() + 800], re.S))) > 60
        )
        if (first := next(found, None)) is None:
            raise ValueError("the service table of Intel's firmware core was not found")
        table = min(
            struct.unpack_from("<I", self.core, first.end() + 2 + 10 * k)[0] for k in (0, 1)
        )
        self._call(CORE + first.start())
        return table

    def _service(self, offset: int, answer: Callable[[], None]) -> None:
        address = self._dword(self.table + offset)
        self.uc.hook_add(UC_HOOK_CODE, lambda *_: answer(), None, address, address)

    def _serve(self) -> None:
        self._service(MALLOC, self._malloc)
        self._service(FREE, self._free)
        self._service(SIZE, self._object_size)
        self._service(LOAD, self._load_object)
        self._service(KEY, self._key)
        self._service(MOUSE, self._mouse)
        self._service(CLOCK, self._clock)
        for offset in (BIOS_INT, MOUSE_START):  # (INT 10h: the mode and the colors)
            self._service(offset, lambda: self._return(0))

    def _malloc(self) -> None:
        size = self._argument(1)
        address, self.heap = self.heap, self.heap + (size + 31 & ~15)
        if self.heap >= CORE:
            raise ValueError("Intel's setup program used up its memory")
        self.blocks[address] = size
        self._return(address)

    def _free(self) -> None:
        """The memory is not given out again, but cleared: what is left are the live objects."""
        address = self._argument(1)
        self.uc.mem_write(address, bytes(self.blocks.pop(address, 0)))
        self._return(0)

    def _object_size(self) -> None:
        data = self.objects.get(self._text(self._argument(1)))
        if data is not None:
            self.uc.mem_write(self._argument(2), struct.pack("<I", len(data)))
        self._return(NOT_FOUND if data is None else 0)

    def _load_object(self) -> None:
        data = self.objects.get(self._text(self._argument(1)))
        if data is not None:
            self.uc.mem_write(self._argument(2), data)
        self._return(NOT_FOUND if data is None else 0)

    def _clock(self) -> None:
        self.ticks += 20_000
        self.uc.reg_write(UC_X86_REG_EDX, self.ticks >> 32)
        self._return(self.ticks)

    def _key(self) -> None:
        """The setup asks for a key whenever it has nothing to do."""
        self.idle += 1
        if not self.keys and self.idle >= 5:
            self.idle = 0
            if self.actions:
                self.actions.popleft()()
            else:
                self.uc.emu_stop()
        self._return(self.keys.pop(0) if self.keys else -1)

    def _mouse(self) -> None:
        for n, value in enumerate(self.mouse, 1):  # the buttons, the way to the right and down
            self.uc.mem_write(self._argument(n), struct.pack("<I", value & 0xFF))
        self.mouse = (self.mouse[0], 0, 0)
        self._return(0)

    def _start_database(self) -> str:
        """The core opens its database; its own function then stores the BIOS version there."""
        if self._call(self._dword(self.table + DATABASE), 0):
            raise ValueError("the configuration database of Intel's firmware could not be opened")
        setter = self._dword(self.table + SET_VALUE)
        names = [CORE + m.end() for m in re.finditer(rb"\0(?=BiosVersion\0)", self.core)]
        pushes = b"|".join(re.escape(b"\x68" + struct.pack("<I", name)) for name in names)
        for m in re.finditer(pushes, self.core):
            start = self.core.rindex(b"\x55\x8b\xec", 0, m.start())
            if setter not in self._calls(m.end(), m.end() + 24):
                continue
            for call in re.finditer(rb"\x68(...\xfc)\xe8(....)", self.core, re.S):
                target = call.end() + struct.unpack("<i", call[2])[0]
                if target == start:
                    text = struct.unpack("<I", call[1])[0]
                    self._call(CORE + start, text)
                    return self._text(text)
        return ""

    def _calls(self, start: int, end: int) -> list[int]:
        """The targets of the call instructions in a stretch of the core."""
        found = re.finditer(rb"\xe8(?=(....))", self.core[start:end], re.S)
        offsets = [(start + m.start() + 5, struct.unpack("<i", m[1])[0]) for m in found]
        return [(CORE + at + offset) & 0xFFFFFFFF for at, offset in offsets]

    def _load_program(self, program: bytes) -> tuple[int, bytes]:
        """The setup program in memory at its own base address; its main function."""
        header = struct.unpack_from("<I", program, 60)[0]
        sections, optional = (struct.unpack_from("<H", program, header + n)[0] for n in (6, 20))
        entry = struct.unpack_from("<I", program, header + 40)[0]
        base = struct.unpack_from("<I", program, header + 52)[0]
        size = struct.unpack_from("<I", program, header + 80)[0]
        image = bytearray(size)
        for n in range(sections):
            at = header + 24 + optional + 40 * n
            _, address, length, start = struct.unpack_from("<4I", program, at + 8)
            data = program[start : start + length][: max(0, size - address)]
            image[address : address + len(data)] = data
        self.uc.mem_map(base, (size + 0xFFF) & ~0xFFF)
        self.base = base
        self.uc.mem_write(base, bytes(image))
        # the import of the core's services: the pointer to the table is before their name
        slot = image.index(b"CoreSvc\0") - 4
        self.uc.mem_write(base + slot, struct.pack("<I", self.table))
        module = self._call(base + entry)
        return self._dword(self._dword(module + 12)), bytes(image)

    # the setup's windows
    def _on_screen(self) -> None:
        """The screen driver draws a text: DrawText(point, text, colors...)"""
        point, text = self._argument(1), self._text(self._argument(2))
        x, y = point & 0xFFFF, point >> 16
        if y < TABS.start:  # the title of a new window
            self.texts.clear()
        self.texts = [t for t in self.texts if t[:2] != (x, y)]
        self.texts.append((x, y, text))

    def _parents(self, window: int) -> list[int]:
        """The windows around a window object (parent at +2Ch), the innermost first."""
        found: list[int] = []
        while len(found) < 20 and HEAP <= (window := self._dword(window + 0x2C)) < CORE:
            found.append(window)
        return found

    def _controls(self) -> tuple[list[tuple[int, int, bool]], list[tuple[int, int, list[str]]]]:
        """The check boxes (left, top, checked) and the drop-down boxes (left, top, choices) of
        the open page. All pages exist all the time, but only the open one hangs in the main
        window. A window object has its corners at +8 and +Ch and its style at +20h. An entry of
        a list has its text's address and its length (with the final 0) at +48h, and it lies below
        the drop-down box; the box's value is another such object, inside it."""
        checks, lists = [], collections.defaultdict(list)
        for address, size in self.blocks.items():
            if size not in (0x50, 0x54):
                continue
            words = struct.unpack("<20I", self.uc.mem_read(address, 0x50))
            left, top = words[2] & 0xFFFF, words[2] >> 16
            wide, high = (words[3] & 0xFFFF) - left, (words[3] >> 16) - top
            around = self._parents(address)
            if len(around) < 4:
                continue
            if words[19] == len(self._text(words[18])) + 1 > 1:
                lists[around[0]].append((top, self._text(words[18])))
            elif wide == 12 and 12 <= high <= 20:
                checks.append((left, top, bool(words[8] & 4)))
        boxes = []
        for box, entries in lists.items():
            corner, end = (self._dword(box + at) for at in (8, 12))
            choices = [text for top, text in sorted(entries) if top > end >> 16]
            if choices and (end >> 16) - (corner >> 16) < 24:
                boxes.append((corner & 0xFFFF, corner >> 16, choices))
        return checks, boxes

    def _rows(self) -> str:
        """The page's texts, row by row, with its check boxes and the choices of its lists."""
        checks, boxes = self._controls()
        texts = [t for t in self.texts if t[1] >= TABS.stop and t[2].strip()]
        texts += [(x, y, "[x]" if checked else "[ ]") for x, y, checked in checks]
        rows: list[list[tuple[int, int, str]]] = []
        for item in sorted(texts, key=lambda t: t[1]):
            if rows and item[1] - rows[-1][0][1] < 9:
                rows[-1].append(item)
            else:
                rows.append([item])
        lines = []
        for row in rows:
            line = "  ".join(t.strip() for _, _, t in sorted(row))
            for left, top, choices in boxes:
                if any(0 <= x - left < 20 and 0 <= y - top < 9 for x, y, _ in row):
                    line += f"  (choices: {', '.join(choices)})"
            lines.append(line)
        return "\n".join(lines)

    def _shoot(self, title: str) -> None:
        palette = self.objects.get("ColorPalette", b"")[2:50].ljust(48, b"\0")
        self.shown.append((title, self.planes.image(palette), self._rows()))

    def _point(self, x: int, y: int) -> None:
        """The mouse on its way to a point, in steps a mouse can report."""
        dx, dy = (max(-100, min(100, to - at)) for to, at in zip((x, y), self.pointer))
        if dx or dy:
            self.pointer = (self.pointer[0] + dx, self.pointer[1] + dy)
            self.mouse = (0, dx, dy)
            self.actions.appendleft(lambda: self._point(x, y))

    def _button(self, pressed: int) -> None:
        self.mouse = (pressed, 0, 0)

    def _enter(self) -> None:
        """The start screen: a click on its button, then the arrow goes to the corner."""
        button = next((t for t in self.texts if "Enter Setup" in t[2]), None)
        if button is None:
            raise ValueError("the start screen of Intel's setup did not come up")
        self._shoot("Start screen")
        self.texts.clear()
        self.actions.extend(
            (
                lambda: self._point(button[0] + 20, button[1] + 4),
                lambda: self._button(1),
                lambda: self._button(0),
                lambda: self._point(WIDTH - 2, HEIGHT - 2),
                self._page,
            )
        )

    def _page(self) -> None:
        """A tab is open: its name is drawn a little higher than the others'."""
        tabs = [(y, text.strip()) for x, y, text in self.texts if y in TABS]
        title = min(tabs)[1] if tabs else ""
        if not title or title in (t for t, _, _ in self.shown):
            return
        self._shoot(title)
        self.texts.clear()
        self.keys.append(RIGHT)
        self.actions.append(self._page)

    def screens(self) -> list[tuple[str, Image.Image, str]]:
        """(title, picture, text) of the start screen and of every tab."""
        driver = self._screen_driver()
        self.uc.hook_add(UC_HOOK_CODE, lambda *_: self._on_screen(), None, driver, driver)
        self.actions.append(self._enter)
        self._call(self.main, seconds=100)
        if len(self.shown) < 3:
            raise ValueError("Intel's setup program did not show its pages")
        return self.shown

    def _screen_driver(self) -> int:
        """The text function of the screen driver, whose constructor is the one that names the
        graphics memory at A0000: it stores the table of virtual functions before that."""
        memory = self.image.index(b"\x00\x00\x0a\x00", self.image.index(b"\x55\x8b\xec"))
        stores = re.finditer(rb"\xc7[\x00-\x03\x06\x07](....)", self.image[:memory], re.S)
        table = [struct.unpack("<I", m[1])[0] for m in stores][-1]
        return struct.unpack_from("<I", self.image, table - self.base + 4 * DRAW_TEXT)[0]

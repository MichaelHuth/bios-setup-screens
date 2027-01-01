"""Compaq's setup programs in the ROM before Computer Setup (compaq_setup).

The portables of 1991-92: SETUP is in their 64 KB ROM, a program of its own (F10 during POST). It
asks for a language and shows the "System Configuration Summary", F4 opens "Change Configuration"
with a list for each option. It is started where POST calls it, with the BIOS at F0000h and no POST
before it, and its own "Set Default Configuration" is chosen first, so that the values are its
defaults. What it asks the hardware for (memory, drives, switches) is cleared.

A server of 1998 (SP8434): the "ROM Based Setup Utility", a small menu in one of the ROM's packed
modules, with which POST's F10 begins. Its switches act once, so there are no defaults."""

from __future__ import annotations

import re
import struct
from typing import NamedTuple

import ami_setup
import bios_emu
import compaq_setup
from textscreen import Screen

# "mov ax, 1000h (its variables) / mov ds, ax / mov es, ax / mov [], ss / mov [], sp / mov ss, ax"
ENTRY = re.compile(rb"\xb8\0\x10\x8e\xd8\x8e\xc0\x8c\x16..\x89\x26..\x8e\xd0\xbc", re.S)
# (the BIOSes with only the list of what POST has updated start it the same way)
TEXTS = b"English:  Select this line", b"System Configuration Summary"
# protected mode is left by a reset of the processor: "mov al, 8Fh / out 70h, al / ... mov al,
# 0Ah / out 71h, al / (wait for the keyboard controller) / mov al, FEh / out 64h, al / hlt"
RESET = re.compile(
    rb"\xb0\x8f\xe6\x70\xeb\0\xeb\0\xb0\x0a\xe6\x71\xe4\x64\xa8\x02\x75\xfa\xb0\xfe\xe6\x64\xf4"
)
REAL_MODE = (
    b"\x0f\x20\xc0\x24\xfe\x0f\x22\xc0\xea"  # mov eax, cr0 / and al, FEh / mov cr0, eax / jmp
)
# the board's switch that forbids changes: "and al, 20h / xor al, 20h / shr al, 5 / mov [si+3Ah]"
SWITCH = re.compile(rb"(\x24\x20)\x34(\x20\xc0\xe8\x05\x88\x44\x3a)")
VECTORS = {0x09: 0xE987, 0x0E: 0xEF57, 0x15: 0xF859, 0x16: 0xE82E, 0x1A: 0xFE6E}  # (the AT's)
STACK, STACK_TOP = 0x2000, 0xFF00
VIDEO = 0xB8000
RUN_SECONDS = 20
ENTER, ESC, F4, UP, DOWN, PAGE_DOWN = 0x1C0D, 0x011B, 0x3E00, 0x4800, 0x5000, 0x5100
WAITING = ("polling the keyboard", "waiting for a key")
SUMMARY, CHANGE, DEFAULTS = TEXTS[1].decode(), "Change Configuration", "Set Default Configuration"
# lists that only a user, or the drives, can fill
LEFT_OUT = re.compile(r"^(Date/Time|Fixed Disk Drives|Custom Drive Definition|Set Default .*)$")
VALUE = re.compile(r"^ *(\S.*?) *(?:\. )+ *(?=\S)")  # "label . . . . value"
MEASURED = re.compile(
    r"^(Date|Time|Numeric Coprocessor|Diskette Drive( [AB]:)?|Fixed Disk (\d|Drive)|Base Memory"
    r"|Additional Built-In User Memory|COMPAQ Reserved Memory|Extended Memory|Total Memory|Bank \d"
    r"|Primary monitor attached to|[1-6] .*|Serial Number|System Board ID|System VGA ROM"
    r"|Keyboard Controller|Option ROMs)$"
)


class Box(NamedTuple):
    left: int
    top: int
    right: int
    bottom: int
    title: str
    entries: list[str]


def boxes(text: str) -> list[Box]:
    """The windows on the screen, from the first line to the last."""
    lines = text.splitlines()
    out = []
    for top, line in enumerate(lines):
        for head in re.finditer("╔═+╗", line):
            left, right = head.start(), head.end() - 1
            rows = []
            for bottom in range(top + 1, len(lines)):
                if lines[bottom][left : left + 1] == "╚":
                    break
                rows.append(lines[bottom][left + 1 : right])
            else:
                bottom = len(lines)  # (over the last line)
            entries = [row.strip() for row in rows[1:] if re.search(r"\w", row)]
            title = rows[0].strip() if rows else ""
            out.append(Box(left, top, right, bottom, title, entries[:-1]))  # (the last: its keys)
    return out


def measured(text: str) -> list[tuple[int, int, int]]:
    """Row, first and last column + 1 of the summary's values that the hardware gave."""
    out = []
    for y, line in enumerate(text.splitlines()):
        if (value := VALUE.match(line)) is not None and MEASURED.match(value[1]):
            out.append((y, value.end(), len(line.rstrip())))
    return out


def is_portable(rom: bytes) -> bool:
    return len(rom) == 0x10000 and all(t in rom for t in TEXTS) and bool(ENTRY.search(rom))


def _real_mode(reset: re.Match[bytes]) -> bytes:
    """Back to real mode without the reset, to the instruction behind it."""
    code = REAL_MODE + struct.pack("<HH", reset.end(), 0xF000)
    return code.ljust(len(reset[0]), b"\x90")


class PortableSetup:
    def __init__(self, rom: bytes):
        entry = ENTRY.search(rom)
        if entry is None or not is_portable(rom):
            raise ValueError("the portables' SETUP was not found in this ROM")
        self.start = entry.start()
        self.emu = bios_emu.BiosEmulator(
            rom, cmos=ami_setup.default_cmos(), max_instructions=60_000_000
        )
        uc = self.emu.uc
        self.emu._set_a20(True)
        self.emu.shadow_open = True
        self.emu._protect()
        uc.mem_write(0xF0000, SWITCH.sub(b"\\1\x0c\\2", RESET.sub(_real_mode, rom)))
        for vector, offset in VECTORS.items():
            uc.mem_write(vector * 4, struct.pack("<HH", offset, 0xF000))
        self.emu.max_seconds = RUN_SECONDS

    def press(self, *keys: int) -> Screen:
        self.emu.keys = list(keys)
        return self.emu.resume()

    def _summary(self, screen: Screen) -> Screen:
        """Close the windows with what was updated and those that ask for a drive's type."""
        for _ in range(8):
            if not (opened := boxes(screen.text())):
                break
            screen = self.press(ENTER if opened[-1].title == "Updates" else ESC)
        if SUMMARY not in screen.text() or self.emu.stopped_reason not in WAITING:
            raise ValueError("SETUP did not show its summary")
        return screen

    def _change(self) -> tuple[Screen, list[str]]:
        """The menu "Change Configuration", with its entries."""
        screen = self.press(F4)
        menu = next((b for b in boxes(screen.text()) if b.title == CHANGE), None)
        if menu is None or DEFAULTS not in menu.entries:
            raise ValueError("SETUP did not open its menu")
        return screen, menu.entries

    def _cleared(self, spans: list[tuple[int, int, int]]) -> Screen:
        """The screen without these values, where no window covers them."""
        covers = boxes(self.emu.screen().text())
        for y, first, last in spans:
            for x in range(first, last):
                if not any(b.top <= y <= b.bottom and b.left <= x <= b.right for b in covers):
                    self.emu.uc.mem_write(VIDEO + 2 * (80 * y + x), b" ")
        return self.emu.screen()

    def screens(self) -> list[tuple[str, Screen, str]]:
        self.emu.run(0xF000, self.start, STACK, STACK_TOP)  # (asks for the language)
        self._summary(self.press(ENTER))
        _, entries = self._change()
        for key in (DOWN,) * entries.index(DEFAULTS) + (ENTER, UP):  # (to "Yes")
            self.press(key)
        screen = self._summary(self.press(ENTER))
        home = self.emu.snapshot()
        out: list[tuple[str, Screen, str]] = []
        spans = measured(screen.text())
        page, shown = spans, ""
        while (text := "\n".join(screen.text().splitlines()[3:])) != shown and len(out) < 8:
            here, shown = self.emu.snapshot(), text
            out.append((f"{SUMMARY} {len(out) + 1}", self._cleared(page), ""))
            self.emu.restore(here)
            screen = self.press(PAGE_DOWN)
            page = measured(screen.text())
        self.emu.restore(home)
        _, entries = self._change()
        opened = self.emu.snapshot()
        out.append((CHANGE, self._cleared(spans), ""))
        for number, name in enumerate(entries):
            if LEFT_OUT.match(name):
                continue
            self.emu.restore(opened)
            for _ in range(number):
                self.press(DOWN)
            screen = self.press(ENTER)
            if self.emu.stopped_reason in WAITING and len(boxes(screen.text())) > 1:
                out.append((name, self._cleared(spans), ""))
        return out


# "mov ax, cs / mov ds, ax / mov es, ax / push F000h / pop fs / inc its count of lines"
UTILITY = re.compile(rb"\x8c\xc8\x8e\xd8\x8e\xc0\x68\0\xf0\x0f\xa1\xfe\x06")
STATES = "System State Settings"


class ServerUtility:
    def __init__(self, rom: bytes):
        for chain in compaq_setup.chains(rom):
            mods = compaq_setup.modules(rom, chain)
            for module in mods:
                entry, service = UTILITY.search(module.data), compaq_setup.SERVICE.search(
                    module.data
                )
                if compaq_setup.SMALL in module.data and entry is not None and service is not None:
                    bios = compaq_setup.runtime(rom, int.from_bytes(service[1], "little"))
                    if bios is not None:
                        self._load(rom, bios, mods)
                        self.start = module.segment, entry.start()
                        return
        raise ValueError("the ROM Based Setup Utility was not found in this ROM")

    def _load(self, rom: bytes, bios: bytes, mods: list[compaq_setup.Module]) -> None:
        self.emu = bios_emu.BiosEmulator(
            rom, cmos=ami_setup.default_cmos(), max_instructions=60_000_000
        )
        self.emu._set_a20(True)
        self.emu.shadow_open = True
        self.emu._protect()
        self.emu.uc.mem_write(0xF0000, bios)
        for module in mods:
            if module.segment >= 0xE000:
                self.emu.uc.mem_write(module.segment << 4, module.data)
        for vector, offset in VECTORS.items():
            self.emu.uc.mem_write(vector * 4, struct.pack("<HH", offset, 0xF000))
        self.emu.max_seconds = RUN_SECONDS

    def screens(self) -> list[tuple[str, Screen, str]]:
        screen = self.emu.run(*self.start, STACK, STACK_TOP)
        if STATES not in screen.text():
            raise ValueError("the ROM Based Setup Utility did not show its menu")
        out = [(compaq_setup.SMALL.decode().strip(), screen, "")]
        self.emu.keys = [DOWN, ENTER]  # (the first entry lists the boot devices POST found)
        out.append((STATES, self.emu.resume(), ""))
        return out

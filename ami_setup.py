"""
Capture AMI BIOS setup screens (classic AMIBIOS setup, about 1988-1994) by running the BIOS's
own setup code in the emulator (bios_emu): start at the setup entry, let it draw the main menu,
and feed keys (Down/Enter, F2 for other color schemes) to open the sub-pages.

The setup entry is found by its first instructions (save SS:SP to 0040:0067/0069, the same in
all versions seen): xor ax,ax / mov ds,ax / mov [0469],ss / mov [0467],sp.
"""

from __future__ import annotations

import re
from collections.abc import Callable

from bios_emu import KEYS, BiosEmulator
from textscreen import Screen

ENTRY = re.compile(
    rb"\xfc\x33\xc0\x8e\xd8\x8c\x16\x69\x04\x89\x26\x67\x04|"
    rb"\x33\xc0\x8e\xd8\x8c\x16\x69\x04\x89\x26\x67\x04"
)
# Older AMI (about 1988-1990, menu "RUN CMOS SETUP / RUN XCMOS SETUP / RUN DIAGNOSTICS"):
# call / cli / push bp / mov cx,N / sub sp,cx / mov bp,sp / mov sp,FD00h
ENTRY_OLD = re.compile(rb"\xe8..\xfa\x55\xb9.\x00\x2b\xe1\x8b\xec\xbc\x00\xfd", re.S)
# the same without the call and CLI before it (04/09/90 core, menu "RUN DIAGNOSTICS / RUN CMOS
# SETUP / EXIT FOR BOOT", Laser 386SX)
ENTRY_OLD2 = re.compile(rb"\x55\xb9.\x00\x2b\xe1\x8b\xec\xbc\x00\xfd", re.S)
F2 = 0x3C00


def _bcd(n: int) -> int:
    return (n // 10) << 4 | n % 10


def default_cmos() -> bytes:
    """A plausible CMOS: running clock (12:00:00, 01/01/1994), one 1.44 MB floppy, VGA,
    640 KB base + 3 MB extended memory, valid checksum."""
    c = bytearray(128)
    c[0x00], c[0x02], c[0x04] = 0, 0, _bcd(12)
    c[0x06], c[0x07], c[0x08], c[0x09] = 7, _bcd(1), _bcd(1), _bcd(94)  # Saturday 01/01/94
    c[0x0A], c[0x0B], c[0x0D] = 0x26, 0x02, 0x80
    c[0x10] = 0x40  # drive A: 1.44 MB
    c[0x14] = 0x4D  # one floppy; AMI: bit 2 keyboard installed, bit 3 VGA/EGA display
    c[0x15], c[0x16] = 0x80, 0x02  # 640 KB
    c[0x17], c[0x18] = 0x00, 0x0C  # 3072 KB extended
    c[0x30], c[0x31] = 0x00, 0x0C
    c[0x32] = 0x19
    checksum = sum(c[0x10:0x2E])
    c[0x2E], c[0x2F] = checksum >> 8, checksum & 0xFF
    return bytes(c)


def bad_cmos() -> bytes:
    """The same with a wrong checksum: POST then puts the BIOS's own defaults in. (With a valid
    one it keeps what the setup's "optimal settings" leave alone too: no drives.)"""
    c = default_cmos()
    return c[:0x2F] + bytes((c[0x2F] ^ 0xFF,)) + c[0x30:]


def start_setup(start: Callable[[bytes], None]) -> None:
    """start(CMOS) with bad_cmos(), so that the setup shows the BIOS's own defaults, and with
    default_cmos() where the setup does not start that way."""
    try:
        start(bad_cmos())
    except ValueError:
        start(default_cmos())


def find_entry(rom: bytes) -> int:
    m = ENTRY.search(rom) or ENTRY_OLD.search(rom) or ENTRY_OLD2.search(rom)
    if not m:
        raise ValueError(
            "no AMI setup entry found (supported: classic AMIBIOS setup, about 1988-1994)"
        )
    return (m.start() - len(rom)) & 0xFFFF  # offset in segment F000


def capture(rom: bytes, keys: list[int]) -> tuple[Screen, str]:
    # what POST leaves for the setup, which runs here without it: the 1985-1990 cores (the
    # older entry) show base memory from 0:467h, drive A from its media state at 0:490h
    # (07h: "other", the CMOS type applies; 00h is no drive) and keyboard and display from
    # CMOS 37h bits 0 and 1 (anix, 386SX16 Zymos: base memory 0 KB, the rest "Not
    # Installed"). The later cores save SS:SP at 0:467h themselves and use CMOS 37h for
    # something else (vlsi-scamp-with-io's title came out as garbage)
    old = ENTRY.search(rom) is None
    cmos = bytearray(default_cmos())
    if old:
        cmos[0x37] = 0x03  # (AMI's POST: keyboard and display found)
    # the setup in the 64 KB below the BIOS runs at E000 (s87bios, 05/05/92: 128 KB, its menu
    # and entry in the lower half)
    m = ENTRY.search(rom) or ENTRY_OLD.search(rom) or ENTRY_OLD2.search(rom)
    low = m is not None and len(rom) - m.start() > 0x10000 and len(rom) >= 0x20000
    image = rom[-0x20000:] if low else rom[-0x10000:] if len(rom) >= 0x10000 else rom
    emu = BiosEmulator(image, keys=keys, cmos=bytes(cmos))
    if old:
        emu.uc.mem_write(0x467, (640).to_bytes(2, "little"))
        emu.uc.mem_write(0x490, b"\x07\x00")
    screen = emu.run(0xE000 if low else 0xF000, find_entry(rom))
    return screen, emu.stopped_reason


def menu_items(screen: Screen) -> list[str]:
    """Main menu entries: the centered lines between the title block and the help area."""
    lines = screen.text().splitlines()
    items = []
    for line in lines[4:18]:
        text = line.strip(" ║│")
        if text and text == text.upper() and any(ch.isalpha() for ch in text):
            items.append(text)
    return items


LOAD_DEFAULTS = {"bios": 0x4000, "power-on": 0x4100}  # F6 / F7 on pages that offer them
YES = 0x1559
SPACE = 0x3920


def setup_screens(
    rom: bytes, pages: list[int] | None = None, color: int = 0, defaults: str = "bios"
) -> tuple[list[tuple[str, Screen, str]], list[str]]:
    """Returns [(title, screen, stop reason)]: the main menu, then the chosen sub-pages
    (by menu position, 1-based; default: every entry containing SETUP). On pages whose key
    bar offers F6/F7, the BIOS Setup or Power-On defaults are loaded first (defaults="cmos"
    shows the values of the emulated, mostly empty CMOS instead)."""
    colors = [F2] * max(0, color)
    main, reason = capture(rom, colors)
    if TABBED in main.text():
        return _tab_screens(rom, colors, main, reason, defaults)
    out = [("MAIN MENU", main, reason)]
    items = menu_items(main)
    if pages is None:
        pages = [i + 1 for i, t in enumerate(items) if "SETUP" in t]
    for p in pages:
        if 1 <= p <= len(items):
            keys = colors + [KEYS["down"]] * (p - 1) + [KEYS["enter"]]
            screen, reason = capture(rom, keys)
            for _ in range(3):  # confirm prompts like the WARNING INFORMATION screen
                text = screen.text().lower()
                if "any other key to continue" not in text and "press any key" not in text:
                    break
                keys = keys + [KEYS["enter"]]
                screen, reason = capture(rom, keys)
            key = LOAD_DEFAULTS.get(defaults)
            label = {"bios": "F6:", "power-on": "F7:"}.get(defaults, "")
            if key and label and label in screen.text():
                loaded, r2 = capture(rom, keys + [key, YES, KEYS["enter"]])
                if r2 == "waiting for a key":
                    screen, reason = loaded, r2
            out.append((items[p - 1], screen, reason))
    return out, items


# a menu-bar setup on a classic core (BUBios 2.1 of 2026 on AMIBIOS 11/11/92: Summary,
# Standard, Advanced, Chipset, Tools, Exit; Tab moves to the next page, Esc back to Summary)
TABBED = "Tab/Shift-Tab:Page"
DEFAULT_ITEMS = {"bios": "Load BIOS Setup Defaults", "power-on": "Load Power-On Defaults"}


def _tab_screens(
    rom: bytes, colors: list[int], main: Screen, reason: str, defaults: str
) -> tuple[list[tuple[str, Screen, str]], list[str]]:
    lines = main.text().splitlines()
    bar = next((line for line in lines[1:4] if "Summary" in line), "")
    tabs = [t for t in re.split(r"\s{2,}", bar.strip(" ║│")) if t]
    shots = [capture(rom, colors + [KEYS["tab"]] * n) for n in range(1, len(tabs))]
    # the defaults are loaded on their tool page (Enter, Y, Enter, a key for "Default values
    # loaded. Press any key to continue", Esc back to Summary), then the pages are read again
    item = DEFAULT_ITEMS.get(defaults)
    for n, (screen, _) in enumerate(shots, 1):
        entries = [line.strip(" ║") for line in screen.text().splitlines()[4:20]]
        entries = [e for e in entries if e]
        if item and item in entries:
            start = colors + [KEYS["tab"]] * n + [KEYS["down"]] * entries.index(item)
            start += [KEYS["enter"], YES, KEYS["enter"], SPACE, KEYS["esc"]]
            again, r2 = capture(rom, start)
            if r2 == "waiting for a key" and "Default values loaded" not in again.text():
                main, reason = again, r2
                shots = [capture(rom, start + [KEYS["tab"]] * k) for k in range(1, len(tabs))]
            break
    out = [("MAIN MENU", main, reason)]
    out += [(tab, screen, r) for tab, (screen, r) in zip(tabs[1:], shots)]
    return out, tabs

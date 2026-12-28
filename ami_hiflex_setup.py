"""
Capture the setup screens of AMIBIOS with the text-mode Simple Setup / Hi-Flex setup (AMIBIOS
core 07/15/95, about 1996-99: "AMIBIOS SIMPLE SETUP UTILITY", "AMIBIOS HIFLEX SETUP UTILITY")
by running the whole ROM in the x86 emulator.

Worked out on a PCChips M572 BIOS (02/24/1999, Intel 430TX + PIIX4):
- the image is in AMI's compressed module format ("AMIBIOSC0626"); the chipset's PCI IDs are
  in the modules (passed to the emulator as hints);
- with an empty CMOS POST goes into setup by itself (otherwise DEL is pressed);
- the main menu has the layout of Award's (two columns, the selected entry in another color)
  and is walked the same way (award_emu_setup): Down to each entry, Load Optimal Settings
  confirmed with Y, Enter on the entries that open pages.
"""

from __future__ import annotations

import re
import time
from collections.abc import Callable
from typing import Any

from unicorn import UC_HOOK_BLOCK
from unicorn.x86_const import (
    UC_X86_REG_EAX,
    UC_X86_REG_EBP,
    UC_X86_REG_EBX,
    UC_X86_REG_ECX,
    UC_X86_REG_EDI,
    UC_X86_REG_EDX,
    UC_X86_REG_ESI,
    UC_X86_REG_ESP,
)

import ami
import ami_setup
import award_emu_setup
import bios_emu
from textscreen import Screen

SPIN_REGS = (
    UC_X86_REG_EAX,
    UC_X86_REG_EBX,
    UC_X86_REG_ECX,
    UC_X86_REG_EDX,
    UC_X86_REG_ESI,
    UC_X86_REG_EDI,
    UC_X86_REG_EBP,
    UC_X86_REG_ESP,
)

# (Aaeon SBC-570's says "HIFLEX SETUP UTILTY")
# (Biostar MB-8500TUR, AMIBIOS 0622: "AMIBIOS SETUP - BIOS SETUP UTILITIES", the second part
# a string of its own after the \H of the title line)
TITLES = (
    b"SIMPLE SETUP UTILITY",
    b"HIFLEX SETUP UTILITY",
    b"HIFLEX SETUP UTILTY",
    rb"\HBIOS SETUP UTILITIES",
)
DEL, F1, ESC = [0x53, 0xD3], [0x3B, 0xBB], [0x01, 0x81]
F5, ENTER = [0x3F, 0xBF], [0x1C, 0x9C]
DOWN = [0xE0, 0x50, 0xE0, 0xD0]
I810_IDS = (b"\x86\x80\x20\x71", b"\x86\x80\x22\x71", b"\x86\x80\x24\x71")  # (810, 810-DC100, 810E)
# hosts that take no 16 MB DIMM (2 banks of 16 Mbit chips): the 810s and the 845 (hs470010:
# POST error EEh, the geometry B92h not in its table)
# (and the RDRAM boards, 820 and 850: rdram.TOTAL_MB)
RAM64_IDS = I810_IDS + (
    b"\x86\x80\x30\x11",
    b"\x86\x80\x30\x1a",
    b"\x86\x80\x00\x25",
    b"\x86\x80\x30\x25",
)
# "mov dx, 100Dh / in al, dx / and al, 68h": the 3388-1 tablet's button inputs, 0 when none is
# pressed (all of them pressed, POST takes no key for the setup)
TABLET_BUTTONS = bytes.fromhex("BA0D10ECEB00EB002468")
# "mov ax,C513h / out 22h,al": unlocks the registers of an ALi M1217 or M6117 (386SX, ISA only:
# 1374s, whose POST runs without any PCI device)
M1217_UNLOCK = bytes.fromhex("B813C5E622")


ARROW = bytes([0x10]).decode("cp437")
MAX_TABS, MAX_DOWNS = 8, 24
SCROLL_STEP, SCROLL_STEPS = 4, 20
# (some draw the blanks of the row with the cursor as 00h or FFh)
NO_SCROLL_BAR = bytes.maketrans(b"\x18\x19\x1e\x1f\xb0\xb1\xb2\xdb\x00\xff", b" " * 10)


def selected_tab(screen: Screen) -> str:
    """The entry of the menu bar in row 1 with the page's own background, "" without a bar."""
    if not bytes(screen.chars[1]).decode("cp437").lstrip().startswith("Main  "):
        return ""
    cells = zip(screen.chars[1], screen.attrs[1])
    return bytes(c for c, a in cells if a == screen.attrs[3][0]).decode("cp437").strip()


def _entry(line: str) -> str:
    """The name of an entry: its row up to the value or the frame."""
    return re.split(r"\s{2,}|\s*:|│", line.replace(ARROW, " ").strip("│ "))[0].strip()


def _panel(screen: Screen) -> list[bytes]:
    """The rows of a page's list, without the frame, the scroll bar some have and the help
    panel at the right (which the oldest pages set off by a blank only); none where the page
    has no list (Standard CMOS Setup)."""
    lines = screen.chars[3 : screen.rows - 1]
    bars = [c for c in range(15, 65) if sum(line[c] == 0xB3 for line in lines) >= len(lines) // 2]
    if bars:
        right = bars[0] if len(bars) == 1 and bars[0] >= 35 else screen.cols - 1
    elif any(b"Available Options" in bytes(line[48:]) for line in lines):
        right = 47
    else:
        return []
    return [bytes(line[1:right]).translate(NO_SCROLL_BAR) for line in lines]


def _overlaps(above: list[bytes], below: list[bytes]) -> bool:
    """The list of the second screen begins at a row that the first one shows (their first and
    last rows may be a heading and a key help, which stay)."""
    pairs = list(zip(above, below))
    top = next((i for i, (a, b) in enumerate(pairs) if a != b), 0)
    end = len(pairs) - next((i for i, (a, b) in enumerate(reversed(pairs)) if a != b), 0)
    for a, b in ((above, below), (above[top:end], below[top:end])):
        if any(a[s:] == b[: len(b) - s] for s in range(len(a))):
            return True
    return False


def further_screens(
    label: str, page: Screen, grab: Callable[[int], tuple[Screen, str]]
) -> list[tuple[str, Screen, str]]:
    """A page with more rows than its panel (PCI / Plug and Play, Power Management) goes on
    with Down past the last one, a row at a time and without any mark. The screens that show
    all its rows between them; grab(n) is the page after n Down presses."""
    out: list[tuple[str, Screen, str]] = []
    # (the pages of an Award look, with their names in capitals, have two columns instead)
    first = kept = _panel(page)
    if not first or label.isupper() or label.startswith("Standard"):
        return []
    rows = sum(bool(row.strip()) for row in first)
    before: tuple[Screen, str] = (page, "")
    looks = [(page.chars, page.attrs)]
    for step in range(1, SCROLL_STEPS + 1):
        here, reason = grab(SCROLL_STEP * step)
        unmoved = _panel(here) == _panel(before[0]) == first
        if (here.chars, here.attrs) in looks or unmoved and SCROLL_STEP * step > rows:
            break  # (at the end, or round to where it was)
        looks.append((here.chars, here.attrs))
        if _panel(here) == first and _panel(before[0]) != first:
            break  # (round to the top)
        if _panel(before[0]) != kept and not _overlaps(kept, _panel(here)):
            out.append((f"{label} ({len(out) + 2})", *before))
            kept = _panel(before[0])
        before = here, reason
    if _panel(before[0]) != kept:
        out.append((f"{label} ({len(out) + 2})", *before))
    return out


def _pause_key(text: str, unchanged: bool) -> list[int]:
    """The key for POST's error pause: F1 or ESC where it says so ("Press ESC to Run SETUP":
    Gateway-built AMIBIOS 6 of MSI's A5189), F1 when DEL changed nothing, else DEL."""
    upper = text.upper()
    if "ESC TO RUN SETUP" in upper:
        return ESC
    return F1 if "F1 TO RUN SETUP" in upper or unchanged else DEL


# "mov esi,0FFFD4000h / mov edi,70000h": POST copies the setup's texts and letters (32 KB) from
# the lower half of the 256 KB flash chip
LANGUAGE_COPY = bytes.fromhex("66be0040fdff66bf00000700")


def language_block_missing(rom: bytes) -> bool:
    """Whether the file lacks that block: an update that leaves the lower half empty (Zida
    BXi98-ATX), whose setup then draws solid blocks for letters."""
    if len(rom) != 0x40000 or rom[0x14000:0x1C000].strip(b"\xff"):
        return False
    try:
        return any(LANGUAGE_COPY in (m.get("data") or b"") for m in _modules(rom))
    except ValueError:
        return False


class PostStopped(ValueError):
    """POST did not get to setup; what it had set up by then: the PCI configuration (devices),
    the VT82C686A's hardware-monitor registers (via_hwmon) and the 295h monitor's layout,
    start bit and fan divisors (hwmon)."""

    def __init__(self, message: str, emu: bios_emu.BiosEmulator) -> None:
        super().__init__(message)
        self.devices, self.via_hwmon = emu.pci_devices, bytes(emu.via_hwmon)
        self.hwmon = (emu.hwmon_winbond, emu.hwmon_started, dict(emu.hwmon_divisors))


ITE_MONITOR_INDEX = re.compile(rb"\xba\x05([\x04-\x0f])\xee")


def enable_ite_monitor(emu: bios_emu.BiosEmulator, server: bytes) -> None:
    """An ITE environment controller the Setup Server (module 1) reads at its own base (mov
    dx,805h ; out dx,al: PCChips' ITE boards at 800h), which a real chip has in logical device
    4: set there where POST did not (it was skipped, or leaves the device as it is: PCChips's
    810 boards)."""
    ite = ITE_MONITOR_INDEX.search(server)
    if ite and not emu.ite_monitor:
        for reg, value in ((0x60, ite.group(1)[0]), (0x61, 0x00), (0x30, 0x01)):
            emu.sio_regs[(0x2E, 4, reg)] = value
        emu._ite_monitor_base(0x2E)


def _modules(rom: bytes) -> list[dict]:
    try:
        return ami.extract(rom)[1]
    except Exception:
        return []


def _spinning(emu: bios_emu.BiosEmulator) -> bool:
    """POST stopped at its instruction limit in a loop that never ends: in a few thousand more
    instructions a block starts again with the same registers (dkf2111's MTRR sizing, EAX
    shifted to 0). A slow POST's waits (7ZXH at F000:04FEh, 011226s) count something and
    go on as they are."""
    if emu.stopped_reason != "instruction limit reached":
        return False
    seen: set[tuple[int, ...]] = set()
    repeated = [False]

    def block(uc: Any, address: int, _size: int, _user: object) -> None:
        state = (address, *(uc.reg_read(r) for r in SPIN_REGS))
        repeated[0] = repeated[0] or state in seen
        seen.add(state)

    hook = emu.uc.hook_add(UC_HOOK_BLOCK, block)
    bios_emu._flush_tb(emu.uc)  # (code translated before the hook would not call it)
    limit, emu.max_instructions = emu.max_instructions, 20_000
    try:
        emu.resume()
    finally:
        emu.max_instructions = limit
        emu.uc.hook_del(hook)
    return repeated[0]


def is_hiflex(rom: bytes) -> bool:
    texts = rom + b"".join(m.get("data") or b"" for m in _modules(rom))
    return any(t in texts.upper() for t in TITLES)


class AmiHiFlex(award_emu_setup.AwardEmu):
    DEFAULTS = ("LOAD OPTIMAL SETTINGS", "AUTO CONFIGURATION WITH OPTIMAL")
    ACTIONS = (
        "LOAD",
        "SAVE",
        "EXIT",
        "PASSWORD",
        "AUTO-DETECT",
        "DETECT",
        "CHANGE",
        "AUTO CONFIGURATION",
    )

    def __init__(self, rom: bytes):
        modules = _modules(rom)
        hints = b"".join(m.get("data") or b"" for m in modules)
        if not any(t in hints.upper() or t in rom.upper() for t in TITLES):
            raise ValueError("not an AMIBIOS with the Simple/Hi-Flex setup")
        cmos, cmos_hi, spoils = ami_setup.bad_cmos(), None, 0
        # PCChips M768VMR (VIA 691/586): its RAM sizing looks for the RAM again
        # above its end (as on DIMMs of fewer rows), and POST waits for a device at I/O 5F00h
        # (unknown) to read 02h, ready; POST takes long
        m768 = b"$PCCHIPSM768VMR" in rom + hints
        signature = ami.cpu_signature(modules)  # (a processor POST knows: see ami)
        # a 64 MB DIMM on the 810 (its 16 MB one has two banks of 16 Mbit chips, which the 810
        # does not take: Gigabyte 6CMC7's POST stops with error 09h; the 815 has no size for a
        # row of 16 MB alone either, and W1641's boot block beeps)
        host = bios_emu._pci_devices(rom + hints).get((0, 0), b"\0\0\0\0")
        ram_mb = 64 if bytes(host[0:4]) in RAM64_IDS else 16
        tapped, mono = "", False
        for _ in range(7):  # some boards reset early in POST (Zida LX98: after setting the
            # CPU ratio in the CMOS): POST again with the CMOS they left. One that boots
            # without an error pause: again, with DEL tapped once POST offers it
            emu = bios_emu.BiosEmulator(
                rom, cmos=cmos, max_instructions=100_000_000, hints=hints, ram_mb=ram_mb
            )
            emu.use_processor(signature)
            if not emu.pci_devices and M1217_UNLOCK not in rom:
                raise ValueError(
                    f"this board's chipset is not emulated ({bios_emu.EMULATED}), "
                    "so its POST cannot run"
                )
            if bios_emu.SERVERWORKS_TABLE in rom + hints:  # (qre6c04; as in ami7_setup)
                emu.serverworks, emu.smbus_base = True, 0x580
            if m768:
                emu.row_aliased, emu.io_reads = emu.ram_top * 12, {0x5F00: 0x02}
                emu.max_instructions = 500_000_000
            if cmos_hi is not None:
                emu.cmos_hi[:] = cmos_hi
            if TABLET_BUTTONS in rom + hints:
                emu.io_reads = {0x100D: 0x00}
            if mono:
                emu._video_rom(hook_int10=True)
            if tapped:
                emu.press_keys(DEL, when_text=tapped)
            screen = emu.run(0xF000, 0xFFF0)
            if emu.on_mono_page() and not mono:
                mono = True  # (a9622d; its setup has no colours there to find the cursor by)
            elif (
                ram_mb == 64
                and bytes(host[0:4]) in I810_IDS
                and emu.stopped_reason == "instruction limit reached"
                and not emu.pci_devices[(0, 0)][0x52]
            ):
                # PCChips's 810 boards (M766, M770, M771) size a row by where the RAM is seen
                # again below 128 MB, or by a byte kept just there: with less, no row was
                # found ("0KB OK", then a clear of memory without end)
                ram_mb = 128
            elif "SYSTEM HALTED" in screen.text() and not tapped:
                # ser770: no error pause, no "Hit DEL" either, and "GPNV Failure" at the end
                tapped = "System Health Monitoring"
            elif signature is not None and (
                emu.stopped_reason.startswith(("emulation error", "halted")) or _spinning(emu)
            ):
                # POST lost in the processor's own set-up (dkf2111: its MTRR sizing loops on
                # a memory size still 0; code for that processor the emulator cannot run):
                # again as an unknown processor - on an 810 board first with 16 MB (i81020-g,
                # t8se222e halt with the processor and more memory, but not with 16 MB)
                if ram_mb != 16:
                    ram_mb = 16
                else:
                    signature = None
            elif emu.stopped_reason == "reset":
                cmos, cmos_hi = bytes(emu.cmos), bytes(emu.cmos_hi)
            elif emu.stopped_reason.startswith("booting") and spoils < 2:
                # the CMOS the reset left is valid: spoil its checksum, so that POST stops at
                # "CMOS checksum bad" and goes into setup as with an empty CMOS; where 2Eh is
                # not the checksum (PCChips M768VMR), all of 0Eh-7Fh
                spoilt = bytearray(cmos)
                for i in ((0x2E,), range(0x0E, 0x80))[spoils]:
                    spoilt[i] ^= 0xFF
                spoils += 1
                cmos = bytes(spoilt)
            elif emu.stopped_reason.startswith("booting") and not tapped:
                tapped = "DEL"  # (3388-1: no error pause with any CMOS)
            else:
                break
        before, slow = None, False
        for _ in range(4):
            if (
                emu.video_mode in bios_emu.PLANAR_MODES
                and emu.graphics_font is None
                and bios_emu.PLANAR_MODES[emu.video_mode] == (640, 480)
                and "AMERICAN" not in screen.text().upper()
            ):
                # POST drawn in graphics with AMI's own font (Gigabyte GA-7ZXE; where the
                # screen reads well as it is, GA-7VKMP, a guessed font would spoil the setup)
                emu.graphics_font = bios_emu.guess_graphics_font(emu.vga_planes, rom + hints)
                screen = emu.screen()
            if "SETUP UTIL" in screen.text() and award_emu_setup.cursor(screen) is not None:
                break
            if emu.stopped_reason not in award_emu_setup.WAITING:
                break
            # the error pause: "Press F1 to RUN SETUP" (Zida LX98), otherwise DEL - and F1
            # when DEL changed nothing (Zida BXi98: a full-screen logo hides the error list)
            text = screen.text()
            if text == before and emu.stopped_reason == "instruction limit reached" and slow:
                break  # (busy for long, not waiting: more keys would only cost minutes)
            emu.press_keys(_pause_key(text, text == before))
            before = text
            started = time.monotonic()
            screen = emu.resume()
            if emu.on_mono_page() and not mono:  # (a9622d: its setup, after the error pause)
                mono, before = True, None
                emu = bios_emu.BiosEmulator(
                    rom, cmos=cmos, max_instructions=100_000_000, hints=hints, ram_mb=ram_mb
                )
                emu.use_processor(signature)
                emu._video_rom(hook_int10=True)
                screen = emu.run(0xF000, 0xFFF0)
            slow = time.monotonic() - started > 20  # (PCChips M748LMRT: 3 s a run, it gets there)
        if "SETUP UTIL" not in screen.text():
            # with the timer interrupt running and DEL pressed when POST offers it (Top Star
            # TM-845GL: POST waits for a timer tick after copying its SMM handler, and
            # boots without an error pause); it gets the error pause's keys too (6351v20: with
            # the timer running POST waits 170 ticks, then pauses with "Press F1 to Run SETUP",
            # about 500 M instructions in)
            retry = bios_emu.BiosEmulator(
                rom,
                cmos=ami_setup.default_cmos(),
                max_instructions=600_000_000,
                hints=hints,
                timer_irq=True,
                ram_mb=ram_mb,
            )
            retry.max_seconds = 400
            # (no signature here: 2k1127s, 771lmr and 810et123 waited the whole 400 s with it,
            # where without it the retry resets at once and the direct start follows)
            retry.use_processor(None)
            # (400 s for all rounds: each one after an instruction limit would run another
            # 600 M instructions, and a board the retry does not help took 1270 s, s08-11)
            deadline = time.monotonic() + retry.max_seconds
            hits = bios_emu.time_limits_hit.get()
            hits_before = len(hits) if hits is not None else 0
            if emu.stopped_reason.startswith("booting") and "DEL" not in screen.text():
                # 6vmml-f3: it waited with its logo up, which hides POST's text, and DEL there
                # only booted. The memory test takes it (it polls port 60h): typed before that
                retry.press_keys(DEL, when_code=0x37)
            else:
                retry.press_keys(DEL, when_text="DEL")
            again, before = retry.run(0xF000, 0xFFF0), screen.text()
            for _ in range(3):
                if "SETUP UTIL" in again.text() and award_emu_setup.cursor(again) is not None:
                    break
                if retry.stopped_reason not in award_emu_setup.WAITING:
                    break
                if (left := deadline - time.monotonic()) <= 1:
                    break
                if retry.stopped_reason == "instruction limit reached" and again.text() == before:
                    # busy where the POST without the timer was, not waiting for a key: more
                    # keys only cost minutes (Gigabyte 030808: 300 s, then the start without
                    # POST anyway)
                    break
                before = again.text()
                retry.max_seconds = int(left)
                retry.press_keys(_pause_key(again.text(), False))
                again = retry.resume()
            if "SETUP UTIL" in again.text() and award_emu_setup.cursor(again) is not None:
                emu, screen = retry, again
            elif hits is not None:  # (a retry whose result is not used cuts nothing short)
                del hits[hits_before:]
        if "SETUP UTIL" not in screen.text():
            raise PostStopped(
                f"AMIBIOS Simple/Hi-Flex setup did not start (stopped: " f"{emu.stopped_reason})",
                emu,
            )
        emu.max_instructions = 50_000_000
        for m in modules:
            if m["id"] == 1:
                enable_ite_monitor(emu, m.get("data") or b"")
        self.kind = "tabs" if selected_tab(screen) else "menu"
        self.emu, self.start, self.main = emu, emu.snapshot(), screen
        self.states = {}

    def _further(self, label: str, keys: list[int], page: Screen) -> list[tuple[str, Screen, str]]:
        return further_screens(label, page, lambda downs: self.capture(0, keys + DOWN * downs))

    def screens(self) -> list[tuple[str, Screen, str]]:
        return self._tabs() if self.kind == "tabs" else super().screens()

    def _tabs(self) -> list[tuple[str, Screen, str]]:
        """The setup with a menu bar: each tab, and with Enter the pages of its entries marked
        with a triangle that the cursor gets to."""
        self.main, _reason = self.capture(0, F5 + ENTER)  # "Load Optimal Defaults?" [OK]
        self.emu.rtc_frozen = True  # (a ticking System Time line looks like another screen)
        self.start, self.states = self.emu.snapshot(), {}
        out: list[tuple[str, Screen, str]] = []
        for n in range(MAX_TABS):
            screen, reason = self.capture(n)
            title = selected_tab(screen)
            if not title or title in [name for name, _screen, _reason in out]:
                break
            out.append((title, screen, reason))
            if title == "Exit":
                continue
            rows: set[int] = set()
            first: tuple[int, int] | None = None
            for downs in range(MAX_DOWNS):
                here, _reason = self.capture(n, DOWN * downs)
                cells = [
                    (r, c) for r in range(3, 22) for c in range(55) if here.attrs[r][c] == 0x7F
                ]
                if not cells or cells[0] == first:
                    break
                first = first or cells[0]
                row = cells[0][0]
                entry = bytes(here.chars[row][:55]).decode("cp437")
                if ARROW not in entry or row in rows or "Password" in entry:
                    continue
                rows.add(row)
                page, reason = self.capture(n, DOWN * downs + ENTER)
                if page.chars[:2] != here.chars[:2]:  # (its title, only its tab in the bar)
                    out.append((f"{title} > {_entry(entry)}", page, reason))
        return out

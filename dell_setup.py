"""
Capture the setup screens of Dell's Phoenix "ROM BIOS PLUS Version 1.10" of about 2003-04
(Dimension 3000, OptiPlex GX270: a Pentium 4 with an ICH5; Dell's own text-mode System Setup)
by running the whole image in the x86 emulator.

Worked out on the Dimension 3000 (A03):
- POST sends an SMI to its own CPU through the local APIC (to move SMBASE) and waits for the
  handler's flag; there is no SMM here, so bios_emu leaves the wait out (DELL_SMI_WAIT);
- its shutdown test resets the CPU through the 8042 and comes back through the ROM's reset
  code at 4 GB, not through the shadowed F000 segment (bios_emu's _reset_alias);
- the memory test polls the keyboard; F2 pressed there starts setup once POST is done;
- the setup is one list ("↑↓ to select") in a frame that scrolls with Down; an entry
  showing <ENTER> opens a box of its own, Esc closes it;
- the PowerEdge 1600SC has the same setup in a single frame (its board: dell_server);
- the OptiPlex GX270 stops with "Chipset heat sink not detected" unless port C50h (a Super
  I/O input) reads 0.
"""

from __future__ import annotations

import re

import ami_setup
import bios_emu
import dell_server
from textscreen import Screen

SPACE = [0x39, 0xB9]
F2 = [0x3C, 0xBC]
DOWN = [0xE0, 0x50, 0xE0, 0xD0]
ENTER = [0x1C, 0x9C]
IN_SETUP = "to select"
ERROR_PROMPT = "F2 to run the setup utility"
WAITING = ("waiting for a key", "polling the keyboard")
SCROLLBAR = "▲▼█░"
MAX_ENTRIES = 60
HOST_440FX = 0x1237
CTRL_ALT_ENTER = [0x1D, 0x38, 0x1C, 0x9C, 0xB8, 0x9D]
ALT_P = [0x38, 0x19, 0x99, 0xB8]
PAGED_PROMPT = "for System Setup"
ALT_P_HELP = b"Alt-P next"  # in the paged setup's help line, where it is not packed
ALT_P_PACKED = b"Alt-P nex"  # and as the packer leaves it in the PowerEdge 2300 (1998-2003)
PAGES = re.compile(r"Page 1 of (\d+)")


def is_dell_phoenix(rom: bytes) -> bool:
    """(WorkStation 610 has the version string packed, as the paged ones, but this setup;
    OptiPlex E1 of 1998 has Dell's mark packed too, not its system name)"""
    if dell_server.devices(rom) is not None:  # (its version string is packed)
        return True
    whole = b"Phoenix ROM BIOS PLUS Version 1.10" in rom or bios_emu.BX_BOOT_ACCESS in rom
    dell = bios_emu.DELL_MARK in rom or b"Dell System " in rom
    return whole and dell and ALT_P_PACKED not in rom


def list_rows(screen: Screen) -> list[str]:
    """The rows of the setup's list: the lines inside the double frame (scroll bar left out), or
    the single one of the PowerEdge below the two boxes with the processor and the version."""
    lines = screen.text().split("\n")
    start = next(
        (
            i + 1
            for i, line in enumerate(lines)
            if line.startswith("╔") or line.startswith("┌") and "┬" not in line
        ),
        len(lines),
    )
    rows = []
    for line in lines[start:]:
        if line.startswith(("╚", "└")):
            break
        rows.append(line.strip("║│ ").rstrip(SCROLLBAR).strip())
    return rows


def is_dell_paged(rom: bytes) -> bool:
    """The older PLUS images (WorkStation 400 of 1997): the version string lies in the BIOS's
    packed text, with the packer's control bytes in it, so only its first words are whole.
    (PowerEdge EL of 1996: nothing packed; PowerEdge 2300: that string packed too)"""
    if bios_emu.BX_BOOT_ACCESS in rom and b"Dell System " in rom and ALT_P_PACKED in rom:
        return True
    at = rom.find(b"Phoenix ROM BIOS")
    return bios_emu.DELL_MARK in rom and at >= 0 and b"PLUS" in rom[at + 16 : at + 24]


class DellPagedSetup:
    """The setup of the older PLUS images: "Page 1 of 2", Alt-P for the next. Ctrl-Alt-Enter
    at POST's prompt starts it; the board's 440FX is named nowhere in the packed code (the
    PowerEdge 2300's 440BX is known by its boot block)."""

    def __init__(self, rom: bytes):
        ami_setup.start_setup(lambda cmos: self._start(rom, cmos))

    def _start(self, rom: bytes, cmos: bytes) -> None:
        plain, bx = ALT_P_HELP in rom, bios_emu.BX_BOOT_ACCESS in rom
        emu = bios_emu.BiosEmulator(
            rom,
            cmos=cmos,
            max_instructions=900_000_000,
            timer_irq=True,
            ram_mb=16 if plain or bx else 64,  # (the 440BX one counts it twice, slowly)
            host_id=0 if plain or bx else HOST_440FX,
        )
        emu.kbc_reset_in_place = True
        if bx:  # (as in DellSetup: a hard reset in the boot block, the power button, the tags)
            emu.cf9_resets_in_place = 4
            emu.pm_regs[1] |= 0x01
            emu.dell_nvram = True
        emu.max_seconds = 200
        if plain:  # (no prompt: POST takes the keys from the memory test on)
            emu.press_keys(CTRL_ALT_ENTER, when_text="Extended Memory")
        screen = emu.run(0xF000, 0xFFF0)
        if PAGED_PROMPT in screen.text():
            emu.press_keys(CTRL_ALT_ENTER, paced=True)
        elif not plain:
            raise ValueError(f"the Dell System Setup did not start (stopped: {emu.stopped_reason})")
        for _ in range(40):
            if PAGES.search(screen.text()) or emu.stopped_reason not in WAITING:
                break
            if ERROR_PROMPT in screen.text():
                emu.press_keys(F2, paced=True)
            screen = emu.resume()
        if (pages := PAGES.search(screen.text())) is None:
            raise ValueError(f"the Dell System Setup did not start (stopped: {emu.stopped_reason})")
        self.emu, self.main, self.pages = emu, screen, int(pages[1])

    def screens(self) -> list[tuple[str, Screen, str]]:
        out = [("Page 1", self.main, self.emu.stopped_reason)]
        for page in range(2, self.pages + 1):
            self.emu.press_keys(ALT_P, paced=True)
            for _ in range(40):
                screen = self.emu.resume()
                if f"Page {page} of" in screen.text():
                    out.append((f"Page {page}", screen, self.emu.stopped_reason))
                    break
        return out


class DellSetup:
    def __init__(self, rom: bytes):
        if not is_dell_phoenix(rom):
            raise ValueError("not Dell's Phoenix ROM BIOS PLUS 1.10")
        server = dell_server.devices(rom)
        # (64 MB: with less POST still sizes 64 MB and reports memory errors)
        emu = bios_emu.BiosEmulator(
            rom,
            cmos=ami_setup.default_cmos(),
            max_instructions=900_000_000,
            timer_irq=True,
            ram_mb=64,
            devices=server,
        )
        if server is not None:
            dell_server.fit(emu)
        emu.kbc_reset_in_place = True  # (the shutdown test resets the CPU)
        emu.cf9_resets_in_place = 4  # (WorkStation 610: a hard reset in the boot block)
        # PM1 status bit 8, the power button: the WorkStation 610 switches itself off again
        # when it is not the reason of the power-up
        emu.pm_regs[1] |= 0x01
        emu.dell_nvram = True  # (the service and asset tags: empty)
        # a Pentium 4 board looks the processor up by its signature and its L2 cache by
        # CPUID 2: a Northwood (Unicorn's own: "Intel Unknown Processor", "unknown")
        if emu.cpu_brand is not None and "Pentium(R) 4" in emu.cpu_brand:
            emu.cpu_p4_signature = emu.msr_patches = True
        emu.io_reads[0xC50] = 0x00  # the chipset heat sink is fitted (OptiPlex GX270)
        emu.max_seconds = 150
        screen = emu.run(0xF000, 0xFFF0)
        if server is None:
            emu.press_keys(F2)
        else:  # (Space skips the rest of the memory test, a minute or more)
            emu.press_keys(F2 + SPACE, paced=True)
        for _ in range(40):
            if emu.stopped_reason not in WAITING or IN_SETUP in screen.text():
                break
            if ERROR_PROMPT in screen.text() and emu.stopped_reason == WAITING[0]:
                emu.press_keys(F2)
            screen = emu.resume()
        if IN_SETUP not in screen.text():
            raise ValueError(f"the Dell System Setup did not start (stopped: {emu.stopped_reason})")
        emu.max_instructions = 60_000_000
        # (its System Time line ticks on every page: a clock running through INT 1Ah made
        # the scrolled pages and the event log look changed and lost - d3000a03, gx270a07)
        emu.rtc_frozen = True
        self.emu, self.start, self.main = emu, emu.snapshot(), screen

    def _keys(self, keys: list[list[int]]) -> Screen:
        screen = self.emu.screen()
        for key in keys:
            self.emu.press_keys(key, paced=True)
            screen = self.emu.resume()
        return screen

    def _scroll(self) -> tuple[list[Screen], list[str]]:
        """The list's pages (screens that together show every row) and all its rows, from
        the top with Down until the selection is on the last entry."""
        pages, rows = [self.main], list_rows(self.main)
        first, page_first = 0, 0  # (index in rows of the top row shown; of the last page's)
        shown, screen, still = rows, self.main, 0
        for _ in range(MAX_ENTRIES):
            screen = self._keys([DOWN])
            now = list_rows(screen)
            if now == shown:
                still += 1  # the selection moved within the frame (or stays on the last)
                if still > len(now):
                    break
                continue
            still = 0
            shift = next((k for k in range(1, len(now)) if now[: len(now) - k] == shown[k:]), 0)
            if not shift:
                break  # back at the top, or not a scroll
            first += shift
            rows += now[len(now) - shift :]
            shown = now
            if first - page_first >= len(now) - 1:  # a new page: the last one's rows all gone
                pages.append(screen)
                page_first = first
        if first != page_first:
            pages.append(screen)  # the list's end
        return pages, rows

    def screens(self) -> list[tuple[str, Screen, str]]:
        """[(title, screen, stop reason)]: the list's pages, then each <ENTER> entry's box."""
        pages, rows = self._scroll()
        out = [
            (f"System Setup ({n}/{len(pages)})" if len(pages) > 1 else "System Setup", page, "")
            for n, page in enumerate(pages, 1)
        ]
        entries = [row for row in rows if row]  # (the selection skips the empty rows)
        for index, entry in enumerate(entries):
            if not entry.endswith("<ENTER>"):
                continue
            self.emu.restore(self.start)
            selected = self._keys([DOWN] * index).text()
            screen = self._keys([ENTER])
            # (nothing opens for a list without entries: Boot Sequence with no drive)
            if screen.text() not in (selected, self.main.text()):
                out.append((entry.split(" ..")[0].strip(), screen, self.emu.stopped_reason))
        return [(title, screen, reason or "waiting for a key") for title, screen, reason in out]

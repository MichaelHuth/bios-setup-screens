"""
Capture the setup of BIOSes that keep it simple: POST stops at an error and names the key for
the setup, which
is then one screen. Found by running the whole ROM in the x86 emulator;
each family is a line in FAMILIES.
"""

from __future__ import annotations

from typing import NamedTuple

import ami_setup
import bios_emu
import schneider
from textscreen import Screen

CTRL_ALT_ESC = [0x1D, 0x38, 0x01, 0x81, 0xB8, 0x9D]
WAITING = ("waiting for a key", "polling the keyboard")
MAX_PAGES = 8


class Family(NamedTuple):
    name: str  # what the result calls it
    mark: bytes  # in the ROM: its own name for itself
    prompt: str  # what POST shows when it waits
    key: list[int]
    title: str  # what the setup's screen shows
    next_page: list[int] | None = None  # the key to the next page
    during: bool = False  # POST offers it in passing, without stopping
    # memory; 5 MB is more than the CMOS's 640 KB + 3 MB, so a POST that offers its setup only
    # after an error stops at "MEMORY SIZE ERROR", with the CMOS values kept
    ram_mb: int = 4
    first: tuple[list[int], ...] = ()  # keys in the setup before its first page is taken
    board: type[schneider.EuroXt] | None = None  # its own chips; such a board has no PCI


PGDN, UP, PLUS = [0x51, 0xD1], [0x48, 0xC8], [0x4E, 0xCE]
FAMILIES = (
    Family(
        "Philips' ROM BIOS of 1992 (386SX, VLSI SCAMP) with its SETUP",
        b"Philips ROM BIOS Version",
        "to enter SETUP",
        [0x3D, 0xBD],
        "<F3>",
        PGDN,
        first=(UP, PLUS),  # (its line of languages: from German to English)
    ),
    Family(
        "TriGem's TG286 BIOS with its CMOS SETUP",
        b"TG286 CMOS SETUP",
        "FOR SETUP",
        CTRL_ALT_ESC,
        "TG286 CMOS SETUP",
        ram_mb=5,
    ),
    Family(
        "AST's BIOS of the Premium 386SX with its CMOS SETUP UTILITY",
        b"AST Premium 386SX/16 CMOS SETUP UTILITY",
        "CTRL-ALT-ESC",
        CTRL_ALT_ESC,
        "CMOS SETUP UTILITY",
        [0x3C, 0xBC],
        True,
    ),
    Family(
        "Schneider's EURO XT BIOS with its SETUP",
        b"EURO XT BIOS V",
        "[Alt-Ctrl-Esc] to run SETUP",
        CTRL_ALT_ESC,
        "SETUP Ver ",
        board=schneider.EuroXt,
    ),
)


def family(rom: bytes) -> Family | None:
    return next((f for f in FAMILIES if f.mark in rom), None)


class PromptSetup:
    def __init__(self, rom: bytes):
        found = family(rom)
        if found is None:
            raise ValueError("not a BIOS of the families with a simple setup")
        rom = bios_emu.without_own_vga(rom)
        emu = bios_emu.BiosEmulator(
            rom,
            devices={} if found.board else None,
            cmos=ami_setup.default_cmos(),
            max_instructions=1_500_000_000,
            timer_irq=True,
            ram_mb=found.ram_mb,
        )
        emu.kbc_reset_in_place = True
        emu.max_seconds = 240
        if found.board:
            found.board().connect(emu)
        if found.during:
            emu.press_keys(found.key, when_text=found.prompt)
        screen = emu.run(0xF000, 0xFFF0)
        if not found.during:
            for _ in range(12):  # (Philips: beeps for its errors first, asking for a key)
                if emu.stopped_reason not in WAITING or found.prompt in screen.text():
                    break
                screen = emu.resume()
            if emu.stopped_reason not in WAITING or found.prompt not in screen.text():
                raise ValueError(f"POST did not offer the setup (stopped: {emu.stopped_reason})")
            for _ in range(2):  # (Philips' POST loses the first key)
                emu.press_keys(found.key, paced=True)
                screen = emu.resume()
                if found.prompt not in screen.text():
                    break
        if found.title not in screen.text():
            raise ValueError(f"the setup did not start (stopped: {emu.stopped_reason})")
        for key in found.first:
            emu.press_keys(key, paced=True)
            screen = emu.resume()
        self.emu, self.screen, self.next_page = emu, screen, found.next_page

    def screens(self) -> list[tuple[str, Screen, str]]:
        emu, screen = self.emu, self.screen
        out = [("Setup", screen, emu.stopped_reason)]
        if self.next_page is None:
            return out
        seen = {screen.text()}
        for n in range(2, MAX_PAGES + 1):
            emu.press_keys(self.next_page, paced=True)
            screen = emu.resume()
            if screen.text() in seen or emu.stopped_reason not in WAITING:
                break
            seen.add(screen.text())
            out.append((f"Page {n}", screen, emu.stopped_reason))
        return out

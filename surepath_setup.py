"""
Capture the setup screens of Apricot's Trent (1998, "Apricot VT/GTB+ BIOS", IBM's core with "IBM
SurePath Setup") by running the whole ROM in the x86 emulator.

Worked out on Trent BIOS 7.08:
- the image is the flash's contents: per board variant 256 KB, whose upper 128 KB only start the
  recovery from a diskette; the BIOS and its reset vector are in the lower 128 KB (board_image);
- the ROM names no PCI ID; bios_emu gives it the chipset POST programs (TRENT_MARK);
- POST turns the shadow RAM of F0000 off to unpack the setup (LZSS with its own bit codes) to
  1000:0 when F1 was pressed;
- setup is a stack of windows: Enter opens the window of a line with a marker in front of it, Esc
  closes it; a CMOS it did not write itself brings windows with error messages first.
"""

from __future__ import annotations

import ami_setup
import bios_emu
from textscreen import Screen

F1 = [0x3B, 0xBB]
ENTER = [0x1C, 0x9C]
DOWN = [0xE0, 0x50, 0xE0, 0xD0]
RECOVERY = b"@(#)Apricot Trent Recovery Code"
TITLE, MAIN = "IBM SurePath Setup", "Configuration/Setup Utility"
CONTINUE, RECONFIGURE = "Continue.", "Automatically reconfigure system"
BOARD, HALF = 0x40000, 0x20000
WHITE = 0x0F
LAST_ROW = 22  # the last row of windows, below are the key hints
MARKERS = (0x07, 0x10)  # opens a window; the same with a value setup corrected
# setup's routine for a line of text (CX spaces, the string at [bp+4], spaces up to the width in
# [bp+8]; row and column in DX, color in BL) calls INT 10h twice per character, about 100,000 times
# per key as it redraws all windows. The same, written to the text memory, runs without leaving
# the emulated CPU: from the start of its loops to where it restores its registers
SETUP_AT = 0x10000
DRAW_LINE = bytes.fromhex(
    "51eb14b02050b402cd105851b90100b409cd105949fec20bc975e8598b76048b7e082bf9b90100aceb0e50"
    "b402cd1058b409cd10fec24fac0ac075eeeb0db402cd10b409b020cd10fec24f83ff0077ee"
)
DRAW_LINE_DIRECT = bytes.fromhex(
    "066800b807"  # push es; push B800h; pop es
    "b050f6e632f603c2d1e08bf8"  # di = (dh * 80 + dl) * 2
    "8b56082bd1"  # dx = the width without the spaces in front
    "8ae3b020f3ab"  # ah = color; the spaces in front
    "8b7604ac0ac07404ab4aebf7"  # the string
    "8bca85d27e04b020f3ab"  # spaces up to the width
    "07"
)
MAX_LINES, MAX_DIALOGS = 40, 6
Window = tuple[int, int, int, int]  # left, top, right, bottom


def board_image(rom: bytes) -> bytes | None:
    """The first board's 256 KB with the BIOS at their end, or None: not a Trent's image."""
    start = len(rom) % BOARD  # (the recovery file's header)
    board = rom[start : start + BOARD]
    if RECOVERY in board[HALF:] and bios_emu.TRENT_MARK in board[:HALF]:
        return board[HALF:] + board[:HALF]
    return None


def is_surepath(rom: bytes) -> bool:
    return board_image(rom) is not None


def opened(before: Screen, after: Screen) -> Window | None:
    """The window that is new on a screen: around all characters that changed."""
    cells = [
        (col, row)
        for row in range(1, LAST_ROW + 1)
        for col in range(after.cols)
        if before.chars[row][col] != after.chars[row][col]
    ]
    if not cells:
        return None
    cols, rows = [c for c, _ in cells], [r for _, r in cells]
    return min(cols), min(rows), max(cols), max(rows)


def selected(screen: Screen, window: Window) -> int | None:
    """The row of a window's selected line: its text is bright white."""
    left, top, right, bottom = window
    for row in range(top + 3, bottom):
        for col in range(left + 1, right):
            if 0x20 < screen.chars[row][col] < 0x7F:  # the line's first character
                if screen.attrs[row][col] & 0x0F == WHITE:
                    return row
                break
    return None


def line(screen: Screen, window: Window, row: int) -> tuple[str, bool]:
    """A window line's text, and whether it opens a window: a marker in front, no value field."""
    left, _top, right, _bottom = window
    cells = screen.chars[row][left + 1 : right]
    text = " ".join(bytes(c for c in cells if 0x20 <= c < 0x7F).decode("ascii").split())
    return text, any(c in MARKERS for c in cells[:4]) and "[" not in text


class SurePathSetup:
    def __init__(self, rom: bytes):
        image = board_image(rom)
        if image is None:
            raise ValueError("not an Apricot Trent BIOS")
        emu = bios_emu.BiosEmulator(
            image, cmos=ami_setup.default_cmos(), max_instructions=3_000_000_000, ram_mb=8
        )
        emu.kbc_reset_in_place = True
        self.emu = emu
        screen = emu.run(0xF000, 0xFFF0)
        before = Screen()
        for keys in [F1] + [ENTER] * MAX_DIALOGS:
            before, screen = screen, self._press(keys)
            if MAIN in screen.text():
                break
        else:
            raise ValueError(f"IBM SurePath Setup did not start (stopped: {emu.stopped_reason})")
        self.before, self.main = before, screen
        self._draw_directly()

    def _draw_directly(self) -> None:
        """Put DRAW_LINE_DIRECT in the place of setup's own loops, filled up with NOPs."""
        uc = self.emu.uc
        at = bytes(uc.mem_read(SETUP_AT, 0x1000)).find(DRAW_LINE)
        if at >= 0:
            code = DRAW_LINE_DIRECT.ljust(len(DRAW_LINE), b"\x90")
            uc.mem_write(SETUP_AT + at, code)
            uc.ctl_remove_cache(SETUP_AT + at, SETUP_AT + at + len(code))

    def screens(self) -> list[tuple[str, Screen, str]]:
        """[(title, screen, stop reason)]: the main menu and all windows below it."""
        out = [(MAIN, self.main, self.emu.stopped_reason)]
        window = opened(self.before, self.main)
        if window is not None:
            self._walk(self.main, window, "", out)
        return out

    def _walk(
        self, screen: Screen, window: Window, path: str, out: list[tuple[str, Screen, str]]
    ) -> None:
        rows = range(window[1] + 3, window[3])
        left = {text for row in rows for text, opens in [line(screen, window, row)] if opens}
        for _ in range(MAX_LINES):
            row = selected(screen, window)
            if row is None or not left:
                return
            text, opens = line(screen, window, row)
            if opens and text in left:
                left.remove(text)
                state = self.emu.snapshot()
                inner = self._press(ENTER)
                new = opened(screen, inner)
                if new is not None:
                    out.append((f"{path}{text}", inner, self.emu.stopped_reason))
                    self._walk(inner, new, f"{path}{text} - ", out)
                self.emu.restore(state)
            screen = self._press(DOWN)

    def _press(self, keys: list[int]) -> Screen:
        self.emu.press_keys(keys, paced=True)
        return self.emu.resume()

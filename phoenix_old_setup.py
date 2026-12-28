"""
Capture the setup screens of Phoenix BIOSes before PhoenixBIOS 4.0 (PhoenixBIOS 1.x, "ROM
BIOS PLUS", about 1988-1994: "Phoenix SETUP Utility") by running the whole ROM in the x86
emulator.

Worked out on an ALR PhoenixBIOS 1.02.07m (Phoenix SETUP Utility 1.00.01):
- POST returns from protected mode by resetting the CPU through the keyboard controller (CMOS
  shutdown code), so the emulator resets the CPU in place;
- with an empty CMOS POST stops at "Press the F1 key to continue, F2 to run the setup
  utility"; F2 starts setup, which first lists the errors it corrected ("<Press any Key>");
- the setup has pages ("Page 1 of 4", a "** title **" line), PgDn goes to the next.

Phoenix 80386 ROM BIOS PLUS 1.10 (Micronics G19-2W, "System Configuration Setup 4.03") has
one main page instead, and PgUp switches to the chipset's "special options" page and back.
Others (DTK PEM, 1.10.01) have only the main page. Its POST waits for the RTC's
update-in-progress bit and writes the setup with INT 10h AH=13h,
CR LF inside the strings.
"""

from __future__ import annotations

import re

import ami_setup
import bios_emu
import phoenix_setup
from textscreen import Screen

F1, F2, SPACE = [0x3B, 0xBB], [0x3C, 0xBC], [0x39, 0xB9]
CTRL_ALT_S = [0x1D, 0x38, 0x1F, 0x9F, 0xB8, 0x9D]
# (at the error pause; JC-ISC's banner "Press Ctrl-Alt-S for system setup" is for the time before
# it, its pause takes F2)
CTRL_ALT_S_HINT = re.compile(r"(?i)\[ctrl\] ?\[alt\] ?\[s\]|\bctrl-alt-s to enter setup")
ALT_ESC = [0x1D, 0x38, 0x01, 0x81, 0xB8, 0x9D]  # Ctrl-Alt-Esc (Commodore PC 50 says so)
ENTER = [0x1C, 0x9C]
# Quadtel's setup in Phoenix's XT BIOS 1.13 (Emerson, 1989): Ctrl-Alt-Esc, though POST names
# only F1; its menu (Setup, Diagnostics) opens one page "XT  Setup V1.02". (Its texts are
# packed: the ROM is known by its POST lines.)
XT_ROM = (b"Quadtel Setup/Diagnostics", b"XT Bios version")
XT_MENU = "XT ROM Setup / Diagnostics"
XT_SETUP = re.compile(r"\bXT +Setup V[\d.]+")
PGDN = [0xE0, 0x51, 0xE0, 0xD1]
PGUP = [0x49, 0xC9]
# 1.10: a main page and the pages its frame names ("PgUp for special options"; ALR's
# "PgUp for EMS and RAM/ROM SWAP options" and "PgDn for SOFT SWITCH options"; WD76C10 boards'
# 'PgUp/PgDn for "Memory Options Control "')
HINT = r"(?:/PgDn)? for (?:\"(?P<page>[^\"]{1,40}?) *\"|(?P<what>.{1,40}?) options)"
SPECIAL = "PgUp for special options"
ONE_PAGE = "System Configuration Setup"  # 1.10 without special options: just this page
PAGE = re.compile(r"Page +(\d+) +of +(\d+)")  # (DEC PC400MT: "Page 1   of 3")
# Dell's own setup on Phoenix 1.10 (System 325SX, m27c1001): "Screen 1 of 2  <title>", Alt-N
# goes to the next screen
DELL_SCREEN = re.compile(r"Screen (\d+) of (\d+) +(\S.*?)\s*$", re.M)
ALT_N = [0x38, 0x31, 0xB1, 0xB8]
# Siemens Nixdorf's (PCD-5T): "CMOS Setup", the page's name on the next line; the grey PgUp turns
# them, in a ring (Num Lock is on: the other one types a 9)
SNI_PAGE = re.compile(r"(?m)^ *CMOS Setup *\n *(\S.*?) *$")
GREY_PGUP = [0xE0, 0x49, 0xE0, 0xC9]
# Hewlett-Packard's own (Vectra VL series 3): "HP VECTRA PC      Setup D.08.005", one long page
# that PgDn scrolls; a note of what it corrected comes first
HP_SETUP = re.compile(r"HP VECTRA .*\bSetup [A-Z]\.[\d.]+")
HP_NOTE = "Press <Enter> to continue"
# a setup page that names itself on a line of its own ("COMMODORE SETUP UTILITY") or in a
# box next to its values ("D386WB Configuration Utility"); a POST prompt does neither
TITLE_LINE = re.compile(
    r"(?m)^[\s║]*[A-Za-z][A-Za-z0-9 ./-]*\b(SETUP|Configuration) (UTILITY|Utility)[\s║]*$"
)
BOX_TITLE = re.compile(r"║[^║\n]*\b(SETUP|Configuration) (UTILITY|Utility)[^║\n]*║")
TITLE = re.compile(r"\*\* *([^*\s][^*\n]*?) *\*\*")
WAITING = ("waiting for a key", "polling the keyboard")
MAX_PAGES = 12
ANY_KEY = re.compile(r"(?i)<?(press|hit) any key")
NUMBER = re.compile(r"\bPage \d+\b")  # (a page number without "of n")
# a page named by its function key in the frame: "F3...... Advanced CPU Setup", "<F1>  :
# secondary SETUP window", "F2 ...... Shadow Option ROMS"
FKEY = re.compile(r"<?F(\d{1,2})>?\s*(?:\.{2,}|:)\s*([A-Za-z][^║│\n]*?)\s*(?=[║│]|$)", re.M)
FKEY_PAGE = re.compile(
    r"(?i)setup|options|window|assignment|selection|definition|interface|table|configuration"
    r"|menu|shadow|rom"
)
# NEC's Phoenix (PowerMate 486): "Auto Setup" runs once the bootstrap has found no disk; a
# summary page whose menu line opens a window for each word (Alt and its first letter)
AUTO_SETUP = "Auto Setup Summary"
AUTO_SETUP_PROMPT = "F1 to run Auto Setup"
AUTO_SETUP_MENU = re.compile(r"(?m)^ *Exit  +(Comms .*?) *$")
LETTERS = dict(zip("QWERTYUIOP", range(0x10, 0x1A))) | dict(zip("ASDFGHJKL", range(0x1E, 0x27)))
LETTERS |= dict(zip("ZXCVBNM", range(0x2C, 0x33)))
FKEY_SKIP = re.compile(r"(?i)help|save|exit|reboot|abort|return|colou?r|park|quit|default")


# what later Phoenix families (SecureCore, Dell's own, the VGA BIOS) say of themselves
NOT_OLD = (b"SecureCore", b"mrcHostSetup", b"Enhanced VGA BIOS", b"Copyright 1988-200")


# what only a setup page in the ROM prints
MENU_WORDS = re.compile(
    rb"SETUP UTILITY|Configuration Setup|F1 for help|F10 to exit|Boot Sequence|Esc to reboot"
    rb"|to run the setup|to enter setup|Page [0-9]",
    re.I,
)


def setup_on_diskette(rom: bytes) -> bool:
    """Phoenix's 286 and early 386 ROM BIOS: POST asks to run SETUP, a program on a diskette,
    and the ROM holds no menu (Essex MB286VE, NEC 819-074, FT-286-12)."""
    return (
        len(rom) <= 0x20000
        and b"Phoenix" in rom
        and b"please run SETUP program" in rom
        and not MENU_WORDS.search(rom)
    )


def micro_channel_setup_disk(rom: bytes) -> bool:
    """A Micro Channel PC's Phoenix (NCR 3421): it is configured from its setup disk, as a PS/2;
    the ROM has only a prompt for the numbers (POS) of one adapter card for want of it."""
    return b"Phoenix" in rom and b"only when the setup disk cannot be used" in rom


def auto_setup_missing(rom: bytes) -> bool:
    """NEC's Phoenix with only the 64 KB of POST: "Auto Setup" is in the flash chip's other
    half, which POST shows in place of itself to copy it out (NEC Ready 325)."""
    return AUTO_SETUP_PROMPT.encode() in rom and AUTO_SETUP.encode() not in rom


def is_old_phoenix(rom: bytes) -> bool:
    return (
        b"Phoenix Technologies" in rom
        and not any(s in rom for s in NOT_OLD)
        and b"SETUP" in rom.upper()
        and not setup_on_diskette(rom)
        and not micro_channel_setup_disk(rom)
        and not auto_setup_missing(rom)
        and not phoenix_setup.is_phoenix_setup(rom)
    )


def _images(rom: bytes) -> list[bytes]:
    """The image as it is, then its other 64 KB blocks that end with a far jump into segment
    F000, from the end: a dump whose last block is a flash boot block or has no reset
    vector has its BIOS in another one (Dell Dimension XPS, Emerson XT). When the image's own
    end has no reset vector, the whole image turned so that such a block is last comes first
    of those: its halves were stored the other way round (Intel's 1992 Premiere update, whose
    E000 half the BIOS needs too)."""
    out = [rom]
    ends_with_vector = rom[-16] == 0xEA and rom[-13:-11] == b"\x00\xf0"
    for end in range(len(rom) // 0x10000 * 0x10000 - 0x10000, 0, -0x10000):
        v = rom[end - 16 : end - 11]
        if v[0] == 0xEA and v[3:5] == b"\x00\xf0":
            if not ends_with_vector and len(out) == 1:
                out.append(rom[end:] + rom[:end])
            out.append(rom[end - 0x10000 : end])
    return out


def in_setup(text: str) -> bool:
    return (
        bool(PAGE.search(text))
        or bool(DELL_SCREEN.search(text))
        or bool(SNI_PAGE.search(text))
        or SPECIAL in text
        or ONE_PAGE in text
        or bool(TITLE_LINE.search(text))
        or bool(BOX_TITLE.search(text))
        or bool(XT_SETUP.search(text))
        or AUTO_SETUP in text
        or (bool(HP_SETUP.search(text)) and HP_NOTE not in text)
    )


def frame_title(screen: Screen) -> str:
    """1.10: the page's name on the line below "Phoenix Technologies Ltd." (version left out)."""
    if m := TITLE.search(screen.text()):  # ("** Standard System Parameters **": CompuAdd)
        return m.group(1)
    lines = [l.strip(" ║") for l in screen.text().split("\n")]
    for i, line in enumerate(lines[:-1]):
        if "Phoenix Technologies" in line:
            return re.sub(r"\s+[\d.]+(\s+\d+)?$", "", lines[i + 1].strip())
    for line in lines:
        if TITLE_LINE.match(line):
            return line.strip(" ║")
    if m := BOX_TITLE.search(screen.text()):
        return m.group(0).strip("║ ")
    if m := XT_SETUP.search(screen.text()):
        return re.sub(r" +", " ", m.group(0)).rsplit(" V", 1)[0]  # "XT Setup"
    return ""


class PhoenixOld:
    def __init__(self, rom: bytes):
        if not is_old_phoenix(rom):
            raise ValueError("not a Phoenix BIOS before 4.0")
        screen: Screen | None = None
        emu: bios_emu.BiosEmulator | None = None
        spoilt = bytearray(ami_setup.default_cmos())
        spoilt[0x2E] ^= 0xFF  # a bad CMOS checksum: POST stops at its error and offers setup
        attempts = [
            (False, ami_setup.default_cmos()),
            (True, ami_setup.default_cmos()),
            (False, bytes(spoilt)),
            (True, bytes(spoilt)),
            # (bytes 10h-7Fh reading FFh, its configuration invalid: Intel 301 v1.10)
            (False, ami_setup.default_cmos()[:0x10] + b"\xff" * 0x70),
        ]
        for image in _images(rom):  # (the image as it is first)
            booted = False
            for k, (timer, cmos) in enumerate(attempts):  # some POSTs only go on with the timer
                # interrupt running; one that boots without an error pause is tried again with a
                # bad CMOS checksum (Chaintech ELT-286B 120GM)
                if k >= 2 and not booted:
                    break
                # (4 MB, as on boards of that time: POST's memory test of 16 MB took 40 s on the
                # Chaintech ELT-286B and ran out of time under load)
                # (Intel's 403E sizes its banks through an attribute RAM: 2 or 8 MB, two to a bank)
                intel_403e = bios_emu.ATTRIBUTE_RAM in image
                ram_mb, limit = (16, 300_000_000) if intel_403e else (4, 100_000_000)
                if bios_emu.NX_EISA_ACCESS in image:
                    limit = 300_000_000  # (long delay loops)
                emu = bios_emu.BiosEmulator(
                    image, cmos=cmos, max_instructions=limit, timer_irq=timer, ram_mb=ram_mb
                )
                emu.kbc_reset_in_place = True  # back from protected mode through a CPU reset
                emu.dma_pages_ext = True  # (the 4.03 M1 POST tests 40xh/4Cxh as page ports)
                emu.max_seconds = 40
                # (both offer their setup after that)
                emu.boot_without_disk = AUTO_SETUP.encode() in image or intel_403e
                screen = emu.run(0xF000, 0xFFF0)
                if (
                    emu.stopped_reason.startswith("booting")
                    and "F2 to run the setup" in screen.text()
                ):
                    # POST offered F2 while it ran and then booted (4.03 M1): again, with
                    # F2 pressed during POST (F1, its continue key, would boot)
                    emu = bios_emu.BiosEmulator(
                        image, cmos=cmos, max_instructions=100_000_000, timer_irq=timer, ram_mb=4
                    )
                    emu.kbc_reset_in_place, emu.dma_pages_ext = True, True
                    emu.max_seconds = 40
                    emu.press_keys(F2, paced=True)
                    screen = emu.run(0xF000, 0xFFF0)
                for _ in range(6):
                    text = screen.text()
                    if emu.boot_without_disk and AUTO_SETUP_PROMPT in text and not in_setup(text):
                        emu.press_keys(F1, paced=True)  # (F2 there: factory settings)
                        screen = emu.resume()
                        continue
                    if emu.boot_without_disk and "to retry boot" in text and "F2" not in text:
                        booted = True  # (and no setup offered)
                        break
                    if ANY_KEY.search(text) and emu.stopped_reason in WAITING:
                        # (ALR Evolution, Texas Microsystems N286: the errors SETUP corrected,
                        # in its frame, which counted as the setup)
                        emu.press_keys(SPACE, paced=True)  # SETUP's corrections (J-Bond)
                        screen = emu.resume()
                        continue
                    if AUTO_SETUP in text and "Press ENTER to Continue" in text:
                        emu.press_keys(ENTER, paced=True)  # (its note on the bad CMOS checksum)
                        screen = emu.resume()
                        continue
                    if in_setup(text) or emu.stopped_reason not in WAITING:
                        break
                    if HP_SETUP.search(text):
                        emu.press_keys(ENTER, paced=True)
                        screen = emu.resume()
                        continue
                    if "any key" in text.lower():  # the corrected errors (ALR: no word of
                        # setup on that page)
                        emu.press_keys(SPACE, paced=True)
                    elif CTRL_ALT_S_HINT.search(text):  # (J-Bond E450C-D, Intel M4PE)
                        emu.press_keys(CTRL_ALT_S, paced=True)
                    elif "ctrl-alt-esc" in text.lower().replace(" ", "") or (
                        all(s in image for s in XT_ROM) and "Press F1 key to continue" in text
                    ):
                        emu.press_keys(ALT_ESC, paced=True)  # Commodore PC 50, Emerson XT
                    elif XT_MENU in text:
                        emu.press_keys(ENTER, paced=True)  # (its first entry: Setup)
                    elif (
                        "F2" in text
                    ):  # "Press the F1 key to continue, F2 to run the setup utility"
                        emu.press_keys(F2, paced=True)
                    elif "to enter setup press" in text.lower() and "[f1]" in text.lower().replace(
                        " ", ""
                    ):
                        emu.press_keys(F1, paced=True)  # DEC DECpc 400 MT (Esc goes on)
                    else:
                        break
                    screen = emu.resume()
                if in_setup(screen.text()):
                    break
                booted = booted or emu.stopped_reason.startswith("booting")
            if screen is not None and in_setup(screen.text()):
                break
        assert screen is not None and emu is not None
        if not in_setup(screen.text()):
            raise ValueError(
                f"the Phoenix SETUP Utility did not start (stopped: {emu.stopped_reason})"
            )
        emu.max_instructions = 30_000_000
        self.emu, self.start, self.main = emu, emu.snapshot(), screen

    def _keys(self, keys: list[list[int]]) -> Screen:
        """The screen after these keys from the main page, each on its own."""
        self.emu.restore(self.start)
        screen = self.main
        for key in keys:
            self.emu.press_keys(key, paced=True)
            screen = self.emu.resume()
        return screen

    def _fkey_pages(
        self,
        text: str,
        path: list[list[int]],
        parent: str,
        seen: set,
        out: list,
        below: frozenset = frozenset(),
    ) -> None:
        """Pages a setup names by function key in its frame ("F3...... Advanced CPU Setup":
        Texas Microsystems D386WB, whose page lists F2-F7 for its own; "<F1> : secondary SETUP
        window": Commodore PC 60), two levels deep; actions (help, save, exit, colours, the
        hard disk's parking) are left alone."""
        named = [(int(m.group(1)), " ".join(m.group(2).split())) for m in FKEY.finditer(text)]
        for n, name in named:
            if not 1 <= n <= 10 or FKEY_SKIP.search(name) or not FKEY_PAGE.search(name):
                continue
            if (n, name) in below:  # (the page under this window shows through)
                continue
            if len(out) >= MAX_PAGES:
                return
            code = 0x3A + n
            keys = path + [[code, code | 0x80]]
            screen = self._keys(keys)
            if screen.text() in seen or self.emu.stopped_reason not in WAITING:
                continue
            seen.add(screen.text())
            title = f"{parent} > {name}" if parent else name
            out.append((title, screen, self.emu.stopped_reason))
            if not path:
                self._fkey_pages(screen.text(), keys, title, seen, out, frozenset(named))

    def capture(self, pages: int, key: list[int] | None = None) -> tuple[Screen, str]:
        key = PGDN if key is None else key
        if not pages:
            return self.main, "waiting for a key"
        emu = self.emu
        emu.restore(self.start)
        emu.press_keys(key * pages, paced=True)
        return emu.resume(), emu.stopped_reason

    def _auto_setup_windows(self) -> list[tuple[str, Screen, str]]:
        """NEC's Auto Setup: the summary, then the window of each word in its menu line."""
        out, seen = [("Summary", self.main, "waiting for a key")], {self.main.text()}
        menu = AUTO_SETUP_MENU.search(self.main.text())
        for name in menu.group(1).split() if menu else ():
            code = LETTERS[name[0].upper()]
            screen = self._keys([[0x38, code, code | 0x80, 0xB8]])
            if screen.text() not in seen and self.emu.stopped_reason in WAITING:
                seen.add(screen.text())
                out.append((name, screen, self.emu.stopped_reason))
        return out

    def screens(self) -> list[tuple[str, Screen, str]]:
        """[(page title, screen, stop reason)], from page 1 with PgDn to the last."""
        if AUTO_SETUP in self.main.text():
            return self._auto_setup_windows()
        if dell := DELL_SCREEN.search(self.main.text()):  # Alt-N through Dell's screens
            out, count = [], int(dell.group(2))
            for n in range(min(count, MAX_PAGES)):
                screen, reason = self.capture(n, ALT_N)
                m = DELL_SCREEN.search(screen.text())
                if not m or int(m.group(1)) != n + 1:
                    break
                out.append((f"{m.group(3)} ({n + 1}/{count})", screen, reason))
            return out
        if HP_SETUP.search(self.main.text()):
            out = []
            entries: set[str] = set()
            for n in range(MAX_PAGES):
                screen, reason = self.capture(n)
                shown = {line for line in screen.text().split("\n") if " . " in line}
                if shown <= entries:  # (its end: the last line alone)
                    break
                entries |= shown
                out.append(("HP Vectra PC Setup" + (f" ({n + 1})" if n else ""), screen, reason))
            return out
        if SNI_PAGE.search(self.main.text()):
            out, titles = [], set()
            for n in range(MAX_PAGES):
                screen, reason = self.capture(n, GREY_PGUP)
                page = SNI_PAGE.search(screen.text())
                if not page or page.group(1) in titles:
                    break
                titles.add(page.group(1))
                out.append((page.group(1), screen, reason))
            return out
        if not PAGE.search(self.main.text()):  # 1.10: the main page and those it names
            out = [(frame_title(self.main) or "Main", self.main, "waiting for a key")]
            text = self.main.text()
            seen, titles = {text}, {frame_title(self.main)}
            if first_number := NUMBER.search(text):
                titles.add(first_number.group(0))
            for key, word in ((PGUP, "PgUp"), (PGDN, "PgDn")):
                hint = re.search(word + HINT, text)
                # ("PgUp=Next Menu" and "Page 1" in the frame: Texas Microsystems N286)
                numbered = re.search(word + r"\s*=\s*Next", text) and NUMBER.search(text)
                # ("PgUp/Dn" in the menu line, no page number: CompuAdd LP486MS)
                turned = key is PGDN and "PgUp/Dn" in text and TITLE.search(text)
                if not hint and not numbered and not turned:
                    continue
                for n in range(1, MAX_PAGES):  # (the pages form a ring: ALR)
                    self.emu.restore(self.start)
                    self.emu.press_keys(key * n, paced=True)
                    screen = self.emu.resume()
                    framed = frame_title(screen)
                    number = NUMBER.search(screen.text())
                    if screen.text() in seen or (not numbered and framed and framed in titles):
                        break
                    if numbered and (not number or number.group(0) in titles):
                        break
                    seen.add(screen.text())
                    titles.add(number.group(0) if numbered and number else framed)
                    if numbered and number:
                        name = f"{framed or 'Setup'} ({number.group(0)})"
                    else:
                        what = hint and (hint["page"] or f"{hint['what']} options")
                        name = framed or (what or f"{word} options").title()
                    out.append((name, screen, self.emu.stopped_reason))
            self._fkey_pages(text, [], "", seen, out)
            return out
        out, seen = [], set()
        for n in range(MAX_PAGES):
            screen, reason = self.capture(n)
            m = PAGE.search(screen.text())
            if not m or m.group(1) in seen:
                break
            seen.add(m.group(1))
            title = TITLE.search(screen.text())
            out.append((title.group(1) if title else f"Page {m.group(1)}", screen, reason))
            if m.group(1) == m.group(2):
                break
        return out

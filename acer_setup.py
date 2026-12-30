"""
Capture the setup screens of Acer's own BIOS of the mid 1990s ("BIOS Utility" with "Basic
System Configuration", "Advanced System Configuration", ...) by running the whole ROM in the
x86 emulator.

Worked out on an Acer V30L (BIOS V2.0, ACR9AE00, 1995):
- POST stops at its configuration errors with "Press Ctrl_Alt_Esc key to enter SETUP or F1
  key to continue..."; Ctrl-Alt-Esc is caught in INT 15h AH=4Fh (keyboard intercept) and
  calls the setup, which lives in E800;
- the setup asks for the password first when bit 2 of the 8042's input port (command C0h,
  a jumper on the board) is set: the emulator answers with it clear;
- the setup first lists the POST errors it has configured ("Press any key to continue"),
  then shows its main menu: entries chosen with Down and Enter, Esc back; the pages of an
  entry ("Page 1/2") turned with PgDn;
- "Load Setup Default Settings" (confirmed with Enter, [Yes] is preselected) loads the
  defaults before the pages are captured.
"""

from __future__ import annotations

import re

import acer_server
import ami_setup
import bios_emu
from textscreen import Screen

CTRL_ALT_ESC = [0x1D, 0x38, 0x01, 0x81, 0xB8, 0x9D]
SPACE, ENTER, ESC = [0x39, 0xB9], [0x1C, 0x9C], [0x01, 0x81]
F1, F2, F5 = [0x3B, 0xBB], [0x3C, 0xBC], [0x3F, 0xBF]
DELETE = [0x53, 0xD3]
DOWN, UP, PGDN, LEFT = [0x50, 0xD0], [0x48, 0xC8], [0x51, 0xD1], [0x4B, 0xCB]
LOAD_DEFAULTS = "Load Setup Default Settings"
# Acer's later "Setup Utility" (about 2000: Acer 815 boards, s58mf2s1): a framed list of entries
# ("• System Information", ...), "Load Default Settings" asking [Yes]/[No] with [No] chosen,
# each entry one page scrolled with PgDn, its title in the frame of row 1
UTILITY = "Setup Utility"
LOAD_DEFAULT = "Load Default Settings"
FIRST_MENU = re.compile(r"╒═+╕ *\n│ +BIOS Setup Utility +│ *\n╞")
# the prompts for setup and their keys: Acer's own, Fujitsu's boards by Acer (r01-f1f2), Acer's
# server board dx34r111, IBM's board by Acer (v72en2d, after the errors of a CMOS never set)
PROMPTS = {
    "Ctrl_Alt_Esc": CTRL_ALT_ESC,
    "Press F2 key to enter Setup": F2,
    "Press <Del> to enter Setup": DELETE,
    "Press <F1> to enter Setup": F1,
}
# (entries that leave the setup)
ABORT = ("Abort Settings Change", "Abort Setting Changed", "Exit Setup Utility")
BOX_MENU = "Main Menu"  # (see box_title)
WAITING = ("waiting for a key", "polling the keyboard")
MAX_PAGES = 8
PROBE_SECONDS = 20  # (POSTs that need no chipset reach the setup prompt in half of that)


def is_acer(rom: bytes) -> bool:
    # (or Acer's module records A!00 and A!F0: images whose texts are packed, V35ND1S1)
    # (or only its prompt in the clear: V50LC, with its menus packed)
    return (
        b"Acer Incorporated" in rom
        and (b"Ctrl_Alt_Esc" in rom or bios_emu.ALI_P54C in rom)  # (R02-E1: both packed)
    ) or (
        b"ACER" in rom
        and (
            b"BIOS Utility" in rom
            and b"Basic System Configuration" in rom
            or b"A!00" in rom
            and b"A!F0" in rom
        )
        # (or its boot block, all the texts packed: AOpen's M51SLG, r105)
        or b"Acer Boot Block" in rom
        and b"A!F0" in rom
    )


def page_title(screen: Screen) -> tuple[str, int, int]:
    """(title, page, pages) from the frame at the top, e.g. ("Basic System Configuration", 1, 2)."""
    for line in screen.text().split("\n")[:3]:
        m = re.search(r"│\s*(.+?)\s{2,}Page (\d+)/(\d+)", line)
        if m:
            return m.group(1).strip(), int(m.group(2)), int(m.group(3))
        m = re.search(r"│\s*(.+?)\s{2,}Page (\d+)\s*│", line)  # (no count: A1 R2.6)
        if m:
            return m.group(1).strip(), int(m.group(2)), MAX_PAGES
        m = re.search(r"│\s*(\S.*?)\s*│", line)
        if m and m.group(1) not in ("BIOS Utility", "BIOS Setup Utility"):
            return m.group(1).strip(), 1, 1
    return "", 0, 0


def has_menu(text: str) -> bool:
    """Acer's "BIOS Utility", or its first form in one frame with the title "BIOS Setup Utility"
    (486-v6-bios of 1992); not the later "Setup Utility" (UTILITY)."""
    return "BIOS Utility" in text or bool(FIRST_MENU.match(text))


def menu_entries(screen: Screen) -> list[str]:
    """The main menu's entries: the lines between the title frame and the help frame."""
    lines = screen.text().split("\n")
    if FIRST_MENU.match(screen.text()):
        end = next((i for i, line in enumerate(lines) if i > 2 and "╞" in line), len(lines))
        return [text for line in lines[3:end] if (text := line.strip("│ "))]
    start = next((i + 1 for i, line in enumerate(lines) if "╘" in line), len(lines))
    out = []
    for line in lines[start:]:
        if "╒" in line or "▄" in line:
            break
        if line.strip():
            out.append(line.strip())
    return out


def utility_entries(screen: Screen) -> list[str]:
    """The "Setup Utility" main menu's entries, top to bottom (bullets and frames dropped)."""
    out = []
    for line in screen.text().split("\n")[1:-1]:
        text = re.sub(r"\s{2,}.*$", "", line.strip().lstrip("•").strip())
        if re.match(r"[A-Za-z]", text) and "<ALT+H>" not in line and text != UTILITY:
            out.append(text)
    return out


def utility_title(screen: Screen) -> str:
    """The title in the frame of row 1 ("── System Information ──"), or alone in the middle of
    the first line with text (v80m2f1), or ""."""
    lines = screen.text().split("\n")
    if len(lines) > 1 and (m := re.search(r"─ (\S.*?\S) ─", lines[1])):
        return m.group(1)
    first = next((line for line in lines if line.strip()), "")
    alone = re.fullmatch(r" {20,}(\w+(?: \w+)*) *", first)
    return alone.group(1) if alone and alone.group(1) != UTILITY else ""


def box_title(screen: Screen) -> str:
    """The title of the box on IBM's board by Acer (v72en2d: a frame in a patterned background,
    its title over a line), or ""."""
    m = re.search(r"┌─+┐.*\n.*?│ *(\S.*?) *│.*\n.*?├─+┤", screen.text())
    return m.group(1) if m else ""


def box_entries(screen: Screen) -> list[tuple[str, int]]:
    """The entries in such a box that lead on ("• Disk Drives"), each with the steps down to it
    from the first line that can be chosen: the settings ("[Enabled ]") above it count too."""
    out, steps = [], 0
    for line in re.findall(r"│(.*)│", screen.text()):
        if m := re.match(r" *• (\S.*?) *$", line):
            out.append((m.group(1), steps))
        steps += "•" in line or "[" in line
    return out


def _pnp_key() -> bytes:
    """The ISA Plug and Play initiation key: 32 bytes of an LFSR from 6Ah."""
    key, k = bytearray(), 0x6A
    for _ in range(32):
        key.append(k)
        k = k >> 1 | ((k ^ k >> 1) & 1) << 7
    return bytes(key)


class It8661:
    """ITE IT8661F Super I/O, closed after a reset: 86h 61h and two bytes to 279h choose its
    configuration port, the ISA PnP key written there opens it. Then index and data at that port
    and the next: its ID 8661h in 20h/21h, the rest reads back as written; 02h bit 1 closes it.
    (ea72c0r0 halts at POST code E6h when 20h does not read 86h.)"""

    KEY = _pnp_key()
    CONFIG = {b"\x86\x61\x55\x55": 0x3F0, b"\x86\x61\x55\xaa": 0x3BD, b"\x86\x61\xaa\x55": 0x370}
    PORTS = (0x279, 0x370, 0x371, 0x3BD, 0x3BE, 0x3F0, 0x3F1)
    IN_ROM = b"\x86\x61\x55\x55" + KEY  # (as POST sends it)

    def __init__(self) -> None:
        self.asked, self.port, self.matched, self.index = b"", 0, 0, 0
        self.registers: dict[tuple[int, int], int] = {}

    def _register(self) -> tuple[int, int]:
        """The register the index points at: from 30h on one per logical device (07h)."""
        device = self.registers.get((0, 0x07), 0) if self.index >= 0x30 else 0
        return device, self.index

    def write(self, port: int, value: int) -> None:
        if port == 0x279:
            self.asked = (self.asked + bytes([value]))[-4:]
            if self.asked in self.CONFIG:
                self.port, self.matched = self.CONFIG[self.asked], 0
        elif self.matched < len(self.KEY):
            if self.port and port == self.port:
                right = value == self.KEY[self.matched]
                self.matched = self.matched + 1 if right else int(value == self.KEY[0])
        elif port == self.port:
            self.index = value
        elif port == self.port + 1:
            if self.index == 0x02 and value & 0x02:
                self.port = self.matched = 0
            else:
                self.registers[self._register()] = value

    def read(self, port: int) -> int:
        if self.matched < len(self.KEY) or port not in (self.port, self.port + 1):
            return 0xFF
        if port == self.port:
            return self.index
        return {0x20: 0x86, 0x21: 0x61}.get(self.index, self.registers.get(self._register(), 0))


# 8-bit I/O expanders on the SMBus of Acer's server boards: a service of dx34r111's SMM handler
# reads the first four at the end of POST ("0211 I2C Interface or Device(s) Error" without them),
# x5-r01b4's reads five pins of each of the others (for ever without them)
PCF8574 = (0x20, 0x24, 0x25, 0x27, 0x38, 0x39)


class Latch:
    """A port that reads back the byte written last, over a reset too: dx6gr109's CPU ratio at
    4A0h (bits 4-7; when CMOS C4h asks for another one, POST sets it and resets)."""

    PORTS = (0x4A0,)

    def __init__(self) -> None:
        self.value = 0xFF

    def write(self, port: int, value: int) -> None:
        self.value = value

    def read(self, port: int) -> int:
        return self.value


HOST_430FX = 0x122D  # (any host bridge of the kind will do: the 440BX's works as well)


def same_page(before: str, after: str) -> bool:
    """PgDn did not scroll: half of the lines with text or more are where they were (a value was
    changed, a list put in another order or a box opened)."""
    pairs = [
        (a, b) for a, b in zip(before.splitlines(), after.splitlines()) if re.search(r"\w{3}", a)
    ]
    head, foot = 2, 2  # (the utility's name and the page's title; the entry's help and the keys)
    body = pairs[head:-foot] or pairs
    return 2 * sum(a == b for a, b in body) >= len(body)


def ali_devices(
    written: dict[tuple[int, int], set[int]],
) -> dict[tuple[int, int], bytearray] | None:
    """The ALi chipset of a board whose ROM names no IDs, from the registers its POST wrote
    without one (Acer addresses the chips by their numbers): None for other chipsets. The host
    by its DRAM registers, the south bridge by its own (44h, 5Bh, 6Dh) at 2.0 or 7.0, the M7101
    power management unit by its general purpose or event registers (77h, 7Dh) wherever the
    board has it."""
    host = written.get((0, 0), set())
    if {0xEE, 0xEF, 0xF5, 0xF6, 0xF7} <= host and {0x47, 0x6D} <= written.get((7, 0), set()):
        # Aladdin V (v72en2d), by the PLLs of the M1541's SDRAM and AGP clocks. The other devices
        # are where POST looks for them later on
        pmu = bios_emu.pci_config(0x10B9, 0x7101, 0x068000)
        pmu[0xC4], pmu[0xC5] = 0xFF, 0x0F  # (its general purpose inputs: see below)
        return {
            (0, 0): bios_emu.pci_config(0x10B9, 0x1541, 0x060000),
            (1, 0): bios_emu.pci_config(0x10B9, 0x5243, 0x060400, header=1),
            (7, 0): bios_emu.pci_config(0x10B9, 0x1533, 0x060100),
            (16, 0): bios_emu.pci_config(0x10B9, 0x5229, 0x01018A),
            (17, 0): pmu,
        }
    south = next((d for d in (2, 7) if {0x44, 0x6D} <= written.get((d, 0), set())), None)
    if south is None:
        return None
    if {*range(0x6C, 0x7C), 0x83, 0x84} <= host:
        ids = 0x1621, 0x1533  # Aladdin Pro II
    elif {*range(0x60, 0x70), 0x5C, 0x5D} <= host:
        ids = 0x1531, 0x1533  # Aladdin IV
    elif {*range(0x60, 0x70), 0x71, 0x72} <= host and {0x5B, 0x5E} <= written[south, 0]:
        ids = 0x1521, 0x1523  # Aladdin III
    else:
        return None
    devices = {
        (0, 0): bios_emu.pci_config(0x10B9, ids[0], 0x060000),
        (south, 0): bios_emu.pci_config(0x10B9, ids[1], 0x060100),
    }
    if ids[1] == 0x1523:
        devices[south, 1] = bios_emu.pci_config(0x10B9, 0x5219, 0x010180)
        return devices
    devices[0x0B if south == 2 else 0x0F, 0] = bios_emu.pci_config(0x10B9, 0x5229, 0x01018A)
    if ids[0] == 0x1621:
        devices[1, 0] = bios_emu.pci_config(0x10B9, 0x5247, 0x060400, header=1)
    for (device, function), registers in written.items():
        if (device, function) not in devices and not function and registers & {0x77, 0x7D}:
            pmu = devices[device, function] = bios_emu.pci_config(0x10B9, 0x7101, 0x068000)
            # its general purpose inputs (C4h/C5h), high with nothing on them. GPI 2 is a jumper:
            # low starts the boot block's recovery on r01-f1f2 (Aladdin IV), high locks the
            # setup on v80m2f1 (Aladdin Pro II)
            pmu[0xC4], pmu[0xC5] = 0xFB if ids[0] == 0x1621 else 0xFF, 0x0F
    return devices


def sis_devices(
    written: dict[tuple[int, int], set[int]],
) -> dict[tuple[int, int], bytearray] | None:
    """The same for a SiS 530 with its 5595 at 1.0 (ea72c0r0), by the host's DRAM (60h-63h) and
    shadow registers (70h-76h): these are the 5597's, whose model it gets. And for a SiS 630
    (ec41e0), by the ACPI base of its LPC bridge (75h) and the host's 9Ch and A3h."""
    host = written.get((0, 0), set())
    if {0x9C, 0xA3} <= host and {0x67, 0x75} <= written.get((1, 0), set()):
        return {
            (0, 0): bios_emu.pci_config(0x1039, 0x0630, 0x060000, header=0x80),
            (0, 1): bios_emu.pci_config(0x1039, 0x5513, 0x010180),
            (1, 0): bios_emu.pci_config(0x1039, 0x0008, 0x060100, header=0x80),
            (1, 2): bios_emu.pci_config(0x1039, 0x7001, 0x0C0310),
            (1, 3): bios_emu.pci_config(0x1039, 0x7001, 0x0C0310),
            (1, 4): bios_emu.pci_config(0x1039, 0x7018, 0x040100),
            (2, 0): bios_emu.pci_config(0x1039, 0x6001, 0x060400, header=0x01),
        }
    if not ({*range(0x60, 0x64), *range(0x70, 0x77)} <= host and 0x45 in written.get((1, 0), ())):
        return None
    return {
        (0, 0): bios_emu.pci_config(0x1039, 0x5597, 0x060000),
        (1, 0): bios_emu.pci_config(0x1039, 0x0008, 0x060100, header=0x80),
        (1, 1): bios_emu.pci_config(0x1039, 0x5513, 0x010180),
    }


def via_devices(
    written: dict[tuple[int, int], set[int]],
) -> dict[tuple[int, int], bytearray] | None:
    """The same for a VIA Apollo Pro 133 (dx34r111), by the host's DRAM and shadow registers
    (60h-6Fh) and a VT82C686's functions: IDE at 7.1, power management at 7.4 (48h, 90h)."""
    host, south = written.get((0, 0), set()), written.get((7, 0), set())
    if not ({*range(0x60, 0x70), 0xAC} <= host and {0x54, 0x5A} <= south):
        return None
    if not {0x48, 0x90} <= written.get((7, 4), set()):
        return None
    return {
        (0, 0): bios_emu.pci_config(0x1106, 0x0691, 0x060000),
        (1, 0): bios_emu.pci_config(0x1106, 0x8598, 0x060400, header=0x01),
        (7, 0): bios_emu.pci_config(0x1106, 0x0686, 0x060100, header=0x80),
        (7, 1): bios_emu.pci_config(0x1106, 0x0571, 0x010180),
        (7, 4): bios_emu.pci_config(0x1106, 0x3057, 0x068000),
    }


def intel_devices(
    written: dict[tuple[int, int], set[int]],
) -> dict[tuple[int, int], bytearray] | None:
    """The same for Intel's 440LX and 440BX with their PIIX4 at 7.0-7.3: the host by its PAM and
    DRAM row registers (59h-67h), the 440BX by its buffer strengths as well (D0h-D7h)."""
    host = written.get((0, 0), set())
    if not (set(range(0x59, 0x68)) <= host and (7, 0) in written and (7, 3) in written):
        return None
    host_id = 0x7190 if set(range(0xD0, 0xD8)) <= host else 0x7180
    return {
        (0, 0): bios_emu.pci_config(0x8086, host_id, 0x060000),
        (1, 0): bios_emu.pci_config(0x8086, host_id + 1, 0x060400, header=1),
        (7, 0): bios_emu.pci_config(0x8086, 0x7110, 0x060100, header=0x80),
        (7, 1): bios_emu.pci_config(0x8086, 0x7111, 0x010180),
        (7, 2): bios_emu.pci_config(0x8086, 0x7112, 0x0C0300),
        (7, 3): bios_emu.pci_config(0x8086, 0x7113, 0x068000),
    }


def nx450_devices(
    written: dict[tuple[int, int], set[int]],
) -> dict[tuple[int, int], bytearray] | None:
    """The same for Intel's 450NX (x5-r01b4): the MIOC at 0:10h by its memory attributes and row
    limits (61h-67h, 80h-9Fh), its PCI bridges (PXB) at 0:12h, 0:13h, a PIIX4 at 0:2."""
    mioc, bridge = written.get((16, 0), set()), written.get((18, 0), set())
    if not ({*range(0x61, 0x68), *range(0x80, 0xA0)} <= mioc and 0x61 in bridge):
        return None
    if (2, 0) not in written or (2, 3) not in written:
        return None
    host = bios_emu.pci_config(0x8086, 0x84CA, 0x060000)
    host[0xA3] = 0x01  # RCGP: a memory card in the first slot
    return {
        (2, 0): bios_emu.pci_config(0x8086, 0x7110, 0x060100, header=0x80),
        (2, 1): bios_emu.pci_config(0x8086, 0x7111, 0x010180),
        (2, 2): bios_emu.pci_config(0x8086, 0x7112, 0x0C0300),
        (2, 3): bios_emu.pci_config(0x8086, 0x7113, 0x068000),
        (16, 0): host,
        (18, 0): bios_emu.pci_config(0x8086, 0x84CB, 0x060000),
        (19, 0): bios_emu.pci_config(0x8086, 0x84CB, 0x060000),
    }


def i820_devices(
    written: dict[tuple[int, int], set[int]], rom: bytes
) -> dict[tuple[int, int], bytearray] | None:
    """The same for Intel's 820 with an ICH (v68x1d4): a ROM that names RIMM sockets sets the PM
    and TCO base and the GPIO base of an LPC bridge at 31.0 (40h-44h, 58h-5Ch), and resets the
    board through the TCO timer's bits for as long as nothing is there."""
    if not {0x40, 0x41, 0x44, 0x58, 0x5C} <= written.get((31, 0), set()) or b"RIMM" not in rom:
        return None
    devices = {
        (0, 0): bios_emu.pci_config(0x8086, 0x2500, 0x060000),
        (1, 0): bios_emu.pci_config(0x8086, 0x250F, 0x060400, header=1),
        (31, 0): bios_emu.pci_config(0x8086, 0x2410, 0x060100, header=0x80),
    }
    for place, (device_id, class_code) in bios_emu.ICH_FUNCTIONS[0x2410].items():
        if place not in devices:  # (its 1.0 is the 810's graphics)
            header = 1 if class_code == 0x060400 else 0
            devices[place] = bios_emu.pci_config(0x8086, device_id, class_code, header=header)
    return devices


def chipset_devices(
    written: dict[tuple[int, int], set[int]], rom: bytes = b""
) -> dict[tuple[int, int], bytearray] | None:
    """The devices of the chipset POST set up in a run without them, if it is one of these."""
    known = ali_devices(written) or sis_devices(written) or via_devices(written)
    known = known or nx450_devices(written) or intel_devices(written)
    known = known or acer_server.devices(written)
    return known or i820_devices(written, rom)


class AcerSetup:
    cmos = ami_setup.bad_cmos()  # (what POST starts with, see ami_setup.start_setup)
    last: bios_emu.BiosEmulator  # (the emulator _start ran last)

    def __init__(self, rom: bytes):
        if not is_acer(rom):
            raise ValueError("not an Acer BIOS with its BIOS Utility")
        ami_setup.start_setup(lambda cmos: self._open(rom, cmos))

    def _open(self, rom: bytes, cmos: bytes) -> None:
        """The setup's main menu with the defaults loaded, on the chipset POST asks for."""
        self.cmos = cmos
        try:
            emu, screen, entries = self._start(rom)
        except ValueError as e:
            written, devices = self.last.pci_written, None
            if "did not offer" in str(e):
                devices = chipset_devices(written, rom)
            if devices is not None:
                emu, screen, entries = self._start(rom, devices=devices)
            elif "instruction limit" in str(e):  # (V12C: its IDs are not in the ROM)
                emu, screen, entries = self._start(rom, HOST_430FX)
            else:
                raise
        self.emu = emu
        self.utility = UTILITY in screen.text() and not has_menu(screen.text())
        self.boxed = not self.utility and box_title(screen) == BOX_MENU
        if self.boxed:
            screen = self._keys([F5, LEFT, ENTER])  # [Yes] (left of [No]) to the defaults
        if self.utility and LOAD_DEFAULT in entries:
            n = entries.index(LOAD_DEFAULT)
            self._keys([DOWN] * n + [ENTER, LEFT, ENTER])  # [Yes] (left of the chosen [No])
            screen = self._keys([UP] * n)
        if LOAD_DEFAULTS in entries:  # (not on the Cx486 of A1 R2.6: two entries only)
            n = entries.index(LOAD_DEFAULTS)
            self._keys([DOWN] * n + [ENTER, ENTER])  # [Yes]
            screen = self._keys([UP] * n)  # back to the first entry
        emu.rtc_frozen = True  # (its ticking Time line looked like a page of its own)
        self.emu, self.start, self.main = emu, emu.snapshot(), screen
        self.entries = [e for e in entries if e not in (LOAD_DEFAULTS, LOAD_DEFAULT, *ABORT)]

    def _start(
        self,
        rom: bytes,
        host_id: int = 0,
        devices: dict[tuple[int, int], bytearray] | None = None,
    ) -> tuple[bios_emu.BiosEmulator, Screen, list[str]]:
        """POST up to the setup's main menu: (emulator, its screen, the menu's entries)."""
        # (V35ND1S1's memory test runs in protected mode: about 1 G instructions, 40 s)
        # (V68X1D4 tries each RDRAM device of the 820's 64 MB module: rdram.TOTAL_MB)
        rdram = devices is not None and devices.get((0, 0), b"")[0:4] == b"\x86\x80\x00\x25"
        server = acer_server.is_board(devices)
        emu = bios_emu.BiosEmulator(
            rom,
            cmos=self.cmos,
            max_instructions=1_500_000_000,
            ram_mb=acer_server.RAM_MB if server else 64 if rdram else 16,
            host_id=host_id,
            devices=devices,
        )
        self.last = emu  # (what a failed POST did tells its chipset: ali_devices)
        emu.kbc_reset_in_place = True  # (POST returns from protected mode by a CPU reset)
        emu.keep_rom = True  # (the ROM stays ROM when the bot gives up on its PAM)
        emu.acer_flash = len(rom) == 0x40000  # (its lower half holds the packed setup)
        emu.acer_flash_512 = len(rom) == 0x80000
        if emu.acer_flash_512:
            emu.pm_regs[0x37] = 0x7F  # (a PIIX4's GPOREG after a reset: its pins high)
        if devices is not None and devices.get((0, 0), b"")[0:2] == b"\x39\x10":
            emu.sis_dimm()
        if server:
            acer_server.fit(emu, rom)
        if emu.nx450:  # GPI 3 low: a display in the front panel, told each POST code by SMBus
            emu.piix4_gpi |= 0x08
        if It8661.IN_ROM in rom:
            emu.board_chips.update(dict.fromkeys(It8661.PORTS, It8661()))
        emu.board_chips.update(dict.fromkeys(Latch.PORTS, Latch()))
        for address in PCF8574:  # (all pins high)
            emu.smbus_devices[address] = bytearray(b"\xff" * 256)
        emu.kbc_input_port = 0xBB  # the password jumper open
        emu.ich_gpio_inputs = 0  # (the 815 boards halt at POST code F2h with GPIO 27 high)
        # the recovery jumper open (ed71d1: bit 8, v68x1d4: bit 5; else boot block recovery)
        emu.ich_gpe1_inputs = 0x120
        emu.sis_gpi_inputs = 0x10  # GPI12, the switch that allows setup (ea72c0r0)
        emu.vbe_info = True  # (the logo of ed71d1)
        emu.cf9_resets_in_place = 4  # (the first boot sets CMOS 8Fh and resets)
        # SMSC's general purpose register 1 at its reset value: POST reads bit 1 of EBh into
        # the flag that lets the setup module start (V35ND1S1)
        emu.io_reads = {0xEA: 0x00, 0xEB: 0x00}
        # the server boards' inputs: bit 4 low lets the setup start without a password set (POST
        # keeps it in 40:B8h bit 4, where the setup looks; dx6gr109: 702h, x5-r01b4: 4A6h)
        emu.io_reads |= {0x702: 0xEF, 0x4A6: 0xEF}
        probing = devices is None and not emu.pci_devices
        if probing:  # (a board whose chipset is not known: soon enough seen to be stuck)
            emu.max_seconds = PROBE_SECONDS
        screen = emu.run(0xF000, 0xFFF0)
        if probing and emu.stopped_reason == "time limit reached":
            if chipset_devices(emu.pci_written, rom) is None:
                emu.max_seconds = bios_emu.MAX_SECONDS
                screen = emu.resume()
        keys = next((keys for text, keys in PROMPTS.items() if text in screen.text()), None)
        if emu.stopped_reason not in WAITING or keys is None:
            raise ValueError(f"Acer POST did not offer setup (stopped: {emu.stopped_reason})")
        emu.max_instructions = 60_000_000
        # (caught by the keyboard interrupt, not read as a key)
        emu.press_keys(keys)
        screen = emu.resume()
        if "Ctrl_Alt_Esc" in screen.text():  # (V65: Alt lost while it set the keyboard's LEDs)
            emu.press_keys(CTRL_ALT_ESC, paced=True)
            screen = emu.resume()
        utility = UTILITY in screen.text() and "BIOS Utility" not in screen.text()
        if "Press any key to continue" in screen.text() or (
            (utility or "WARNING" in screen.text())
            and re.search(r"automatically[\s│]+configured", screen.text())
        ):  # the errors POST configured, in a box over the menu (hiding half of x5-r01b4's;
            # 486-v6-bios breaks the line there)
            emu.press_keys(SPACE, paced=True)
            screen = emu.resume()
        if not has_menu(screen.text()) and UTILITY in screen.text():
            entries = utility_entries(screen)
            if not entries:
                raise ValueError(f"the Acer setup did not start (stopped: {emu.stopped_reason})")
            return emu, screen, entries
        if box_title(screen) == BOX_MENU and box_entries(screen):
            return emu, screen, [entry for entry, _ in box_entries(screen)]
        entries = menu_entries(screen)
        if not has_menu(screen.text()) or not entries:
            raise ValueError(f"the Acer setup did not start (stopped: {emu.stopped_reason})")
        return emu, screen, entries

    def _keys(self, keys: list[list[int]]) -> Screen:
        """Each key on its own, after the setup has looked for the one before (keys typed
        together are lost: the setup reads the next one only after redrawing)."""
        screen = self.emu.screen()
        for key in keys:
            self.emu.press_keys(key, paced=True)
            screen = self.emu.resume()
        return screen

    def capture(self, path: list[list[int]], pages: int) -> tuple[Screen, str]:
        self.emu.restore(self.start)
        screen = self._keys(path + [PGDN] * pages)
        return screen, self.emu.stopped_reason

    def walk_utility(self, path: list[list[int]]) -> list[tuple[str, Screen, str]]:
        """A "Setup Utility" entry's page, scrolled with PgDn until it no longer moves (on
        dx34r111 the key changes the chosen value where there is nothing to scroll)."""
        out: list[tuple[str, Screen, str]] = []
        before = ""
        for page in range(MAX_PAGES):
            screen, reason = self.capture(path, page)
            title = utility_title(screen)
            if not title or out and same_page(before, screen.text()):
                break
            before = screen.text()
            out.append((title, screen, reason))
            if "<PgDn><-><+> Change setting" in before:  # (dx6gr109: nothing scrolls)
                break
        if len(out) > 1:
            out = [(f"{t} ({i})", s, r) for i, (t, s, r) in enumerate(out, start=1)]
        return out

    def walk_box(self, path: list[list[int]], menu: str) -> list[tuple[str, Screen, str]]:
        """The box behind an entry, then the ones behind its own entries."""
        screen, reason = self.capture(path, 0)
        title = box_title(screen)
        if not title or title == menu:
            return []
        out = [(title, screen, reason)]
        for _, steps in box_entries(screen):
            out += self.walk_box(path + [DOWN] * steps + [ENTER], title)
        return out

    def walk(self, path: list[list[int]]) -> list[tuple[str, Screen, str]]:
        """The pages behind an entry; a menu (Cx486 of A1 R2.6: "System Configuration", whose
        help line says "= Select") with the pages behind each of its entries."""
        if self.boxed:
            return self.walk_box(path, BOX_MENU)
        if self.utility:
            return self.walk_utility(path)
        out: list[tuple[str, Screen, str]] = []
        for page in range(MAX_PAGES):
            screen, reason = self.capture(path, page)
            title, number, count = page_title(screen)
            if not title or number != page + 1:
                break
            label = f"{title} ({number}/{count})" if count not in (1, MAX_PAGES) else title
            out.append((f"{title} ({number})" if count == MAX_PAGES else label, screen, reason))
            if not page and "= Select" in screen.text():
                for sub in range(len(menu_entries(screen))):
                    out += self.walk(path + [DOWN] * sub + [ENTER])
                break
            if number >= count:
                break
        return out

    def screens(self) -> list[tuple[str, Screen, str]]:
        """[(title, screen, stop reason)]: the main menu, then each entry's pages."""
        out = [("Main Menu", self.main, "waiting for a key")]
        for index in range(len(self.entries)):
            out += self.walk([DOWN] * index + [ENTER])
        return out

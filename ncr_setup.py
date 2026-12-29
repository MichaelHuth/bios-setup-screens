"""
Capture the setup screens of NCR's version of IBM's AT ROM BIOS (NCR 3230, ROM BIOS 01.00.00 of
1992 and 02.08.00 of 1997: "Setup, Version x (3230)") by running the whole ROM in the x86
emulator.

How it works:
- POST's timer test (F280C) loads 0FF00h into PIT channel 2 and wants it to run out after
  9000h-0FE00h polls of 24 emulated cycles: with the emulator's 33 MHz the count never runs
  out; the emulator's PIT runs as for a 10 MHz CPU instead (POST still reports 25 MHz);
- POST writes CMOS 0Fh and resets the CPU through the 8042 before it prints anything, and
  waits at HLT for the timer interrupt;
- with an empty CMOS it stops at "Press <F1> for SETUP or <ENTER> to go on"; F1 starts the
  setup's first screen, F2 its second ("Software Controlled Registers and Memory Setup").

NCR 3315 (Setup 5.2.2) and an NCR 4.7 of 1989: the 3315's channel-2 test
wants the PIT as for a 9 MHz CPU (10 MHz is just over its window, the 3230 passes either
way); with 16 MB the extended-memory test outlasts the time limit, so the emulator has 2 MB,
as an AT of that time; a latch of PIT channel 0 advances it by at least 0Ch, not 25h (the
3315's channel-0 test); the 3315's second page is "Summit Chip Set Feature Control".

The 386 card of 1987 (Setup 2.2) runs POST from a ROM on the AT bus, far slower: see
SLOW_TIMER_TEST and SpeedTimer.
"""

from __future__ import annotations

import ami_setup
import bios_emu
from textscreen import Screen

F1, F2 = [0x3B, 0xBB], [0x3C, 0xBC]
PROMPT = "Press <F1> for SETUP"
EARLY = "PRESS <F1> IF HARDWARE SETUP IS DESIRED"
IN_SETUP = "Setup, Version"
PAGE2 = "Software Controlled Registers and Memory Setup"
CHIPSET = "Chip Set Feature Control"  # (the 3315's: also named in page 1's key line)
VENDOR = b"NCR'S VERSION IBM CORP. AT ROM"


# "cmp cx,F430h; jb error; cmp cx,FA40h; ja error": channels 1 and 2 of the PIT must run out
# after 1470 to 3020 polls of FF00h ticks, some 25 us each
SLOW_TIMER_TEST = bytes.fromhex("81f930f4")
SLOW_TICKS = 33  # (of a channel, for one such poll)


class SpeedTimer:
    """The 386 card's second PIT at 48h-4Bh and its control port 69h. POST lets channels 0 and 1
    run out as those of the first PIT. Channel 2 holds the CPU back for a while after each
    refresh (as in EISA PCs): POST loads FFFFh into it, starts it with one refresh request of
    the first PIT's channel 1 and reads it after 19 LOOPs, which must have taken 548 to 966 of
    its ticks (F000:5DD3); some 5 us each from this ROM, at 8 MHz."""

    PORTS = (0x48, 0x49, 0x4A, 0x4B, 0x69)
    LOOPS_TICKS = 19 * 5 * 8

    def __init__(self) -> None:
        self.control = 1
        self.counts, self.latched = [0xFFFF] * 3, [0xFFFF] * 3
        self.access, self.high = [3] * 3, [False] * 3

    def read(self, port: int) -> int:
        if port == 0x69:
            return self.control
        if port == 0x4B:
            return 0xFF
        n = port - 0x48
        high = self.access[n] == 2 or self.high[n]
        self.high[n] = self.access[n] == 3 and not self.high[n]
        return self.latched[n] >> 8 if high else self.latched[n] & 0xFF

    def write(self, port: int, value: int) -> None:
        if port == 0x69:
            self.control = value
        elif port == 0x4B and (n := value >> 6) < 3:
            self.high[n] = False
            if value & 0x30:
                self.access[n] = value >> 4 & 3
            elif n == 2:
                self.latched[n] = (self.counts[n] - self.LOOPS_TICKS) & 0xFFFF
            else:
                self.counts[n] = (self.counts[n] - SLOW_TICKS) & 0xFFFF
                self.latched[n] = self.counts[n]
        elif port != 0x4B:
            n = port - 0x48
            if self.access[n] == 2 or self.high[n]:
                low = self.counts[n] & 0xFF if self.access[n] == 3 else 0
                self.counts[n] = value << 8 | low
            else:
                self.counts[n] = value
            self.high[n] = self.access[n] == 3 and not self.high[n]


def is_ncr_at(rom: bytes) -> bool:
    return VENDOR in rom and PROMPT.encode() in rom


class NcrSetup:
    def __init__(self, rom: bytes):
        if not is_ncr_at(rom):
            raise ValueError("not NCR's version of IBM's AT ROM BIOS")
        emu = bios_emu.BiosEmulator(
            rom,
            cmos=ami_setup.default_cmos(),
            ram_mb=2,
            max_instructions=600_000_000,
            timer_irq=True,
        )
        emu.pit_ticks_per_cycle = 1.193182 / 9  # (the timer test, see above)
        if SLOW_TIMER_TEST in rom:
            emu.pit_ticks_per_cycle, emu.pit1_ticks = 1.193182 / 0.9, SLOW_TICKS
            emu.board_chips.update(dict.fromkeys(SpeedTimer.PORTS, SpeedTimer()))
            emu.alias_start = True  # (it tests the RAM at F0000h, then copies itself there)
        emu.pit0_latch_floor = 0x0C  # (the 3315's channel-0 test)
        emu.kbc_reset_in_place = True
        emu.max_seconds = 240  # (the 1997 image's POST: about 170 s)
        # F1 as soon as POST offers it (with a valid CMOS it boots without the prompt)
        emu.press_keys(F1, when_text=EARLY)
        screen = emu.run(0xF000, 0xFFF0)
        if IN_SETUP not in screen.text() and PROMPT in screen.text():
            emu.press_keys(F1, paced=True)
            screen = emu.resume()
        emu.max_instructions = 60_000_000
        if IN_SETUP not in screen.text():
            raise ValueError(f"the NCR setup did not start (stopped: {emu.stopped_reason})")
        self.emu, self.main = emu, screen

    def screens(self) -> list[tuple[str, Screen, str]]:
        """[(title, screen, stop reason)]: the first screen, then F2's."""
        out = [("Setup", self.main, "waiting for a key")]
        self.emu.press_keys(F2, paced=True)
        screen = self.emu.resume()
        text = screen.text()
        if PAGE2 in text:
            out.append((PAGE2, screen, self.emu.stopped_reason))
        elif text != self.main.text() and "Summit " + CHIPSET in text:
            out.append(("Summit " + CHIPSET, screen, self.emu.stopped_reason))
        return out

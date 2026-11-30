"""
Capture the question-and-answer CMOS setup of AMI's 286 BIOS of about 1988 with built-in
diagnostics ("286-ROM DIAGNOSTICS", "SETUP or DIAGS (1/2)?") by running the whole ROM in the
x86 emulator.

Worked out on an MG 12 MHz 286 board (VLSI, AMI 09/25/88, ID D286-9987-092588-KH):
- POST stops at its errors with "RUN SETUP UTILITY / Press <F1> to RESUME"; F1 goes on;
- it then asks "Want to run SETUP or DIAGS (Y/N)?" - Y, Enter - and "SETUP or DIAGS (1/2)?"
  - 1, Enter;
- the setup is one screen of questions ("Enter new date (MM-DD-YYYY)?", screen width ...),
  each answered with Enter (keeping the value shown), up to "Are these options correct
  (Y/N)?".
This setup has no entry point of the kind the classic AMI reader (ami_setup) looks for.

Parcorp's 386SX of 1990 (AMI 1987 core, EV-1856) has the same strings but its own setup: POST
finds no error and boots, DEL typed after its summary ("Shadow ROM") opens a menu bar
("Parcorp 386SX Setup  CMOS  Exit"), Enter on CMOS one page ("CMOS Setup", "Save=F10").
"""

from __future__ import annotations

import ami_setup
import bios_emu
from textscreen import Screen

F1, ENTER, DEL = [0x3B, 0xBB], [0x1C, 0x9C], [0x53, 0xD3]
Y, ONE = [0x15, 0x95], [0x02, 0x82]
WAITING = ("waiting for a key", "polling the keyboard")
MAX_KEYS = 40


def is_ami_qa_setup(rom: bytes) -> bool:
    return b"SETUP or DIAGS (1/2)?" in rom and b"Are these options correct" in rom


def _page(text: str) -> bool:
    """The OEM setup's page (Parcorp): not a question to answer."""
    return "CMOS Setup" in text and "Save=F10" in text


def in_setup(text: str) -> bool:
    return "C M O S     S E T U P" in text or _page(text)


class AmiQaSetup:
    def __init__(self, rom: bytes):
        if not is_ami_qa_setup(rom):
            raise ValueError("not an AMI BIOS with the question-and-answer CMOS setup")
        # as it is; then with the timer interrupt and a short tick (the 1987-88 POSTs test the
        # PIC inside nested timer and keyboard interrupts, waiting for the next tick in a
        # short loop: BT-1000, EV-1856), DEL typed once POST's summary shows its shadow line,
        # for a POST that finds no error and boots (EV-1856: "Press <Del> key to run the SETUP
        # utility"; without such a line, as on BT-1000, no DEL is typed)
        for timer, delete in ((False, False), (True, True)):
            emu, screen = self._session(rom, timer, delete)
            if in_setup(screen.text()):
                break
        if not in_setup(screen.text()):
            raise ValueError(f"the AMI CMOS setup did not start (stopped: {emu.stopped_reason})")
        self.screen = screen

    @staticmethod
    def _session(rom: bytes, timer: bool, delete: bool) -> tuple[bios_emu.BiosEmulator, Screen]:
        emu = bios_emu.BiosEmulator(
            rom,
            cmos=ami_setup.default_cmos(),
            max_instructions=100_000_000,
            ram_mb=4,
            timer_irq=timer,
        )
        emu.kbc_reset_in_place = True
        if timer:
            # (about 60 s alone: under the load of a full regression 120 s ran out)
            emu.timer_slice, emu.max_seconds = 200_000, 300
        if delete:
            emu.press_keys(DEL, when_text="Shadow")
        screen = emu.run(0xF000, 0xFFF0)
        for _ in range(MAX_KEYS):
            text = screen.text()  # (its last line is the BIOS ID before setup)
            if "Are these options correct" in text or emu.stopped_reason not in WAITING:
                break
            if _page(text):
                break
            if "C M O S     S E T U P" in text:
                keys = [ENTER]  # a question: the value shown is kept
            elif "(1/2)?" in text:
                keys = [ONE, ENTER]
            elif "(Y/N)?" in text:
                keys = [Y, ENTER]
            elif "to RESUME" in text:
                keys = [F1]
            else:
                keys = [ENTER]
            for key in keys:  # (one at a time: typed together, the Enter got lost)
                emu.press_keys(key)
                screen = emu.resume()
        return emu, screen

    def screens(self) -> list[tuple[str, Screen, str]]:
        return [("CMOS Setup", self.screen, "waiting for a key")]

"""SMSC's FDC37C93x Super I/O at its second configuration address (index 370h, data 371h),
with the serial EEPROM (256 words) behind its logical device 6."""

from __future__ import annotations

import re

# code that opens the chip at 370h (55h twice) and selects logical device 6 and its EEPROM
# control register: mov dx,370h / mov al,55h / cli / out dx,al (twice) / mov al,7 / ...
EEPROM_CODE = re.compile(
    rb"\xba\x70\x03\xb0\x55\xfa?\xee\xee\xb0\x07\xee\x42\xb0\x06\xee\x4a\xb0\xf4\xee"
)


class SuperIO:
    """Registers read back; those of the EEPROM (device 6): F2h the word's address, F3h the
    data to write and F5h the data read (low byte, then high), F4h bit 7 write (reads: bits
    0-1 ready), F6h bit 0 ready. Its contents: 0,
    and in the copy of the CMOS RAM at its start HP's own mark of invalid settings (DEh ADh for
    the checksum), so that POST loads the defaults. An erased one's FFh is no state HP's POST
    knows: it ran into a routine it had switched off, setup stopped at its corrupted passwords."""

    def __init__(self) -> None:
        self.eeprom = bytearray(0x200)
        self.eeprom[0x2E:0x30] = b"\xde\xad"
        self.open, self.index, self.device, self.high = False, 0, 0, 0
        self.regs: dict[tuple[int, int], int] = {}

    def _word_byte(self) -> int:
        """The place of the next data byte in the EEPROM; the one after is the other half."""
        at = self.regs.get((6, 0xF2), 0) * 2 + self.high
        self.high ^= 1
        return at

    def write(self, port: int, value: int) -> None:
        if not self.open:
            self.open = port == 0x370 and value == 0x55
        elif port == 0x370:
            self.open = value != 0xAA
            self.index = value
        elif self.index == 0x07:
            self.device = value
        elif (self.device, self.index) == (6, 0xF3):
            if self.regs.get((6, 0xF4), 0) & 0x80:
                self.eeprom[self._word_byte()] = value
        else:
            if (self.device, self.index) == (6, 0xF2):
                self.high = 0
            self.regs[(self.device if self.index >= 0x30 else -1, self.index)] = value

    def read(self, port: int) -> int:
        if not self.open or port == 0x370:
            return 0xFF
        if self.device == 6 and self.index == 0xF5:
            return self.eeprom[self._word_byte()]
        if self.device == 6 and self.index in (0xF4, 0xF6):
            return 0x03  # (written or read at once)
        if self.index == 0x07:
            return self.device
        return self.regs.get((self.device if self.index >= 0x30 else -1, self.index), 0)

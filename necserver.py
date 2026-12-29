"""
NEC's server boards (Express5800 HX4100), as far as PhoenixBIOS uses them: the front panel's LCD
(an HD44780 kind of controller), a battery-backed RAM in I/O space and the shift register with
the types of the CPU cards. Its LM78 is the one of megaplex.py.
"""

from __future__ import annotations

import re

import megaplex

# the busy test of the LCD: "mov dx,0CC9h / mov al,2 / out dx,al" (read the state), the strobe
# in bit 2, "mov dx,0CC8h / in al,dx"; bit 7 is the busy flag
PANEL_CODE = re.compile(rb"(?s)\xba\xc9\x0c\xb0\x02\xee.{1,48}\xba\xc8\x0c\xec")
LCD = range(0xCC8, 0xCCA)  # data, control lines (bit 0 RS, bit 1 R/W, bit 2 E)
CONFIG = range(0xF498, 0xF49A)  # index, data; register 10h selects the page of the RAM
WINDOW = range(0xF000, 0xF100)
# the shift register: 78h bit 1 low loads it, bit 0 is its clock, 79h bit 7 the data. Two bits a
# card; 3, bit 4 or two different types stop POST ("illegal CPU Card combination")
CARDS = range(0x78, 0x7A)
PORTS = (*LCD, *CONFIG, *WINDOW, *CARDS)
MONITOR = range(0xCC5, 0xCC7)
# the LM78's readings, each in the middle of the limits POST sets for it (outside them it stops:
# "System Voltage out of the range"): seven voltages, 38 degrees, three fans
READINGS = {0x20: 0xCE, 0x21: 0xCE, 0x22: 0xCE, 0x23: 0xBE, 0x24: 0xBE, 0x25: 0xC0, 0x26: 0xC4}
READINGS |= {0x27: 0x26, 0x28: 0x50, 0x29: 0x50, 0x2A: 0x50, 0x41: 0x00, 0x42: 0x00}


class ServerBoard:
    """The panel is never busy; the RAM is empty (0) at first, so POST loads its defaults; both
    CPU cards are of type 0."""

    def __init__(self) -> None:
        self.index = 0
        self.control = 0xFF  # port 78h as written
        self.registers = bytearray(256)
        self.ram = bytearray(0x10000)

    def read(self, port: int) -> int:
        if port in WINDOW:
            return self.ram[self.registers[0x10] << 8 | port & 0xFF]
        if port in CONFIG:
            return self.registers[self.index] if port & 1 else self.index
        return self.control if port == 0x78 else 0

    def write(self, port: int, value: int) -> None:
        if port in WINDOW:
            self.ram[self.registers[0x10] << 8 | port & 0xFF] = value
        elif port == 0xF498:
            self.index = value
        elif port == 0xF499:
            self.registers[self.index] = value
        elif port == 0x78:
            self.control = value


def chips() -> dict[int, ServerBoard | megaplex.Lm78]:
    """Both, by the I/O ports they answer at."""
    monitor = megaplex.Lm78(READINGS)
    return dict.fromkeys(PORTS, ServerBoard()) | dict.fromkeys(MONITOR, monitor)

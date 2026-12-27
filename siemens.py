"""
The server management chip of Siemens Nixdorf's Primergy (D992), as far as PhoenixBIOS uses it:
registers behind index C88h and data C89h, and a battery-backed RAM with the server management
settings: byte addresses for writing at C8Ah and for reading at C8Ch, data at C8Eh.
"""

from __future__ import annotations

import re

# "mov dx,0C8Ch / out dx,ax / mov dx,0C8Eh / in al,dx"
CHIP_CODE = re.compile(rb"\xba\x8c\x0c\xef\xba\x8e\x0c\xec")
PORTS = range(0xC88, 0xC8F)


class ServerChip:
    """Registers read back as written, 0 at first (99h bit 1 is an event that makes POST restart
    at its end); the RAM is empty (POST says so and loads the defaults)."""

    def __init__(self) -> None:
        self.registers = bytearray(256)
        self.data = bytearray(0x10000)
        self.ports = bytearray(7)  # as written: C88h index, C8Ah/C8Bh and C8Ch/C8Dh addresses

    def read(self, port: int) -> int:
        if port == 0xC89:
            return self.registers[self.ports[0]]
        if port == 0xC8E:
            return self.data[self.ports[5] << 8 | self.ports[4]]
        return self.ports[port - 0xC88]

    def write(self, port: int, value: int) -> None:
        self.ports[port - 0xC88] = value
        if port == 0xC89:
            self.registers[self.ports[0]] = value
        elif port == 0xC8E:
            self.data[self.ports[3] << 8 | self.ports[2]] = value

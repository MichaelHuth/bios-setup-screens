"""
The board of Schneider's Euro XT (1990), whose BIOS has a setup of its own: Ctrl-Alt-Esc at
POST's error prompt. Worked out from the BIOS 1.07k.

Its gate array (the ROM calls it JIM) has registers at 250h-25Fh, which hold what is written to
them. Bit 4 of 253h is a status that has to read 0 when the setup is called. Port 25Ah is the
clock chip with the setup's memory, 4 bits at a time: the number of a register, then its value to
read or to write, high half first. 230h shows the monitor's type: POST waits for its bit 7 to
change and takes the bits that change with it.
"""

from __future__ import annotations

import bios_emu


class EuroXt:
    MONITOR, STATUS, CLOCK = 0x230, 0x253, 0x25A
    PORTS = (MONITOR, *range(0x250, 0x260))
    MONITOR_BITS = 0x90  # (one of the four types in POST's table)

    def __init__(self) -> None:
        self.held = bytearray(16)
        self.clock = bytearray(16)  # empty, as after its battery was changed
        self.register = 0
        self.halves = -1  # of the register's value, already moved; -1: no register chosen
        self.high = 0
        self.monitor = 0

    def connect(self, emu: bios_emu.BiosEmulator) -> None:
        emu.board_chips.update(dict.fromkeys(self.PORTS, self))

    def _next_half(self) -> bool:
        """Count one half of the value; True for the first (the high) one."""
        self.halves += 1
        if self.halves == 2:
            self.halves = -1
            return False
        return True

    def read(self, port: int) -> int:
        if port == self.MONITOR:
            self.monitor ^= self.MONITOR_BITS
            return self.monitor
        if port == self.CLOCK:
            if self.halves < 0:
                return 0  # ready for a register's number
            value = self.clock[self.register]
            return value >> 4 if self._next_half() else value & 0x0F
        value = self.held[port & 0x0F]
        return value & ~0x10 if port == self.STATUS else value

    def write(self, port: int, value: int) -> None:
        if port == self.MONITOR:
            return
        if port != self.CLOCK:
            self.held[port & 0x0F] = value
        elif self.halves < 0:
            self.register, self.halves = value & 0x0F, 0
        elif self._next_half():
            self.high = value & 0x0F
        else:
            self.clock[self.register] = self.high << 4 | value & 0x0F

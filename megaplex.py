"""The hardware monitoring of AMI's MegaPlex server boards (450NX chipset): two LM78 at 460h and
470h, and a Philips PCF8584 I2C controller with two ports at 468h, S0 (data, own address, clock)
and S1 (control when written, status when read), to PCF8574 port expanders (a byte each), a PCF8591
analog converter or two and LM75 thermometers. Their POST stops for a key where one does not answer.
"""

from __future__ import annotations

ES0, ES1, START, STOP, ACK = 0x40, 0x20, 0x04, 0x02, 0x01  # S1 written
PIN, NO_ACK, BUS_FREE = 0x80, 0x08, 0x01  # S1 read (PIN: 1 while nothing was transferred)


class Expander:
    """PCF8574: eight pins with weak pull-ups; what is written holds pins low."""

    def __init__(self, pins: int = 0xFF):
        self.pins, self.latch = pins, 0xFF

    def write(self, value: int) -> None:
        self.latch = value

    def read(self) -> int:
        return self.pins & self.latch


class SlotCard(Expander):
    """The one on an AP450GX processor card: its pins show something else while pin 7 is held
    low."""

    def __init__(self, pins: int, others: int):
        super().__init__(pins)
        self.others = others

    def read(self) -> int:
        return (self.pins if self.latch & 0x80 else self.others) & self.latch


class Converter:
    """PCF8591: a control byte (bits 0-1 the channel, bit 2: the next one after each byte
    read), then the analog output's value; a byte read is the conversion before."""

    def __init__(self, channels: bytes):
        self.channels, self.control, self.last, self.first = channels, 0x00, 0x80, True

    def start(self) -> None:
        self.first = True

    def write(self, value: int) -> None:
        if self.first:
            self.control, self.first = value, False

    def read(self) -> int:
        value, self.last = self.last, self.channels[self.control & 3]
        if self.control & 4:
            self.control = self.control & ~3 | self.control + 1 & 3
        return value


class Thermometer:
    """LM75: a register number, then its two bytes (register 0: the temperature)."""

    def __init__(self, degrees: int):
        self.registers = [bytes((degrees, 0)), bytes(2), bytes((75, 0)), bytes((80, 0))]
        self.register, self.at = 0, 0

    def start(self) -> None:
        self.at = 0

    def write(self, value: int) -> None:
        if self.at == 0:
            self.register = value & 3
        self.at += 1

    def read(self) -> int:
        self.at += 1
        return self.registers[self.register][(self.at - 1) & 1]


Chip = Expander | Converter | Thermometer


class Pcf8584:
    def __init__(self, devices: dict[int, Chip]):
        self.devices = devices  # by their 7-bit address
        self.control, self.status = 0x00, PIN | BUS_FREE
        self.own, self.clock, self.data = 0x00, 0x00, 0x00
        self.slave: Chip | None = None
        self.address, self.reading, self.restart = 0, False, False

    def write(self, port: int, value: int) -> None:
        if port & 1:
            self._control(value)
        elif not self.control & ES0:
            if self.control & ES1:
                self.clock = value
            else:
                self.own = value
        elif self.status & BUS_FREE:
            self.data = value  # (the slave's address, sent by the start condition)
        elif self.restart:
            self._address(value)
        elif self.slave is not None and not self.reading:
            self.slave.write(value)
            self.status = 0
        else:
            self.status = NO_ACK

    def read(self, port: int) -> int:
        if port & 1:
            return self.status if self.control & ES0 else self.control
        if not self.control & ES0:
            return self.clock if self.control & ES1 else self.own
        value = self.data
        if self.slave is not None and self.reading:  # (gives the byte before, fetches the next)
            self.data = self.slave.read()
            self.status = 0 if self.control & ACK else NO_ACK
        return value

    def _control(self, value: int) -> None:
        self.control = value
        if not value & ES0:
            return
        if value & STOP:
            self.status, self.slave, self.reading = PIN | BUS_FREE, None, False
        elif value & START:
            if self.status & BUS_FREE:
                self._address(self.data)
            else:
                self.restart = True  # (a repeated start: the address is written after it)

    def _address(self, value: int) -> None:
        self.address, self.reading, self.restart = value >> 1, bool(value & 1), False
        self.slave = self.devices.get(self.address)
        if isinstance(self.slave, (Converter, Thermometer)):
            self.slave.start()
        self.status = 0 if self.slave is not None else NO_ACK


class Lm78:
    """Its index port (base + 5; bit 7 reads busy) and data port (base + 6)."""

    def __init__(self, values: dict[int, int]):
        self.registers, self.index = bytearray(256), 0
        self.registers[0x47], self.registers[0x48] = 0x50, 0x2D  # (as after power-on)
        self.values = values  # readings, not written over
        for index, value in values.items():
            self.registers[index] = value

    def write(self, port: int, value: int) -> None:
        if port & 0x0F == 5:
            self.index = value & 0x7F
        elif port & 0x0F == 6 and self.index not in self.values:
            self.registers[self.index] = value

    def read(self, port: int) -> int:
        return self.index if port & 0x0F == 5 else self.registers[self.index]


# the LM78s' readings: at 460h the processors' core voltages (2.0 V), the bus termination (1.5 V),
# -12 V and -5 V; at 470h 3.3 V, 2.5 V, 5 V and 12 V; both a temperature and three fans (4500,
# 3000 and 2700 RPM with the divisor 2 of 47h)
FANS = {0x27: 0x26, 0x28: 0x96, 0x29: 0xE1, 0x2A: 0xFA, 0x41: 0x00, 0x42: 0x00}
LM78_A = {0x20: 0x7D, 0x21: 0x7D, 0x22: 0x7D, 0x23: 0x7D, 0x24: 0x5E, 0x25: 0xBB, 0x26: 0xBB} | FANS
LM78_B = {0x20: 0xCE, 0x21: 0x9C, 0x22: 0x9C, 0x23: 0xBB} | FANS


Chips = Pcf8584 | Lm78


def i2c_devices() -> dict[int, Chip]:
    """The chips on the I2C bus, by their 7-bit address."""
    chips: dict[int, Chip] = {a: Expander() for a in (*range(0x20, 0x28), *range(0x38, 0x40))}
    # the processors' VID pins, five each for core and L2 cache one after the other from 21h on:
    # the first asks for 2.0 V twice, the others are missing
    chips[0x21], chips[0x22] = Expander(0x21), Expander(0xFC)
    chips |= {a: Converter(b"\x66\x66\x66\x66") for a in (0x48, 0x49)}  # the L2 caches' 2.0 V
    return chips | {a: Thermometer(38) for a in range(0x4A, 0x50)}


def ap450gx_bus() -> dict[int, Chips]:
    """The same controller of Intel's AP450GX server boards, at CA0h (S0) and CA1h (S1), with the
    port expanders their POST writes before it sizes the memory (it stops where one is missing).
    """
    bus = Pcf8584({a: Expander() for a in (0x20, 0x21)})
    # (read off POST's checks: pin 7 a card, pins 3-5 = 110 a frequency it supports, then pin 0
    # the first processor, pins 5 and 6 its supplies; the second slot is empty)
    bus.devices |= {0x38: SlotCard(0xB0, 0x61), 0x39: SlotCard(0x00, 0x00)}
    return {0xCA0: bus, 0xCA1: bus}


def monitoring() -> dict[int, Chips]:
    """All of them, by the I/O ports they answer at."""
    bus = Pcf8584(i2c_devices())
    ports: dict[int, Chips] = {0x468: bus, 0x469: bus}
    for base, values in ((0x460, LM78_A), (0x470, LM78_B)):
        ports[base + 5] = ports[base + 6] = Lm78(values)
    return ports

"""Direct RDRAM behind Intel's 820 and 850 memory controllers, as far as a BIOS sets it up.

The BIOS talks to the RDRAM devices over their serial control bus, one command at a time, through
two configuration registers of the host bridge: RICM (94h: the operation, the device, its
register, a bit for all devices; bit 23 starts) and DRD (90h: the data; on the 850 channel A in
the high word and channel B in the low one). (Intel datasheets 290630 and 290691; the devices'
registers: the RDRAM makers' 128/144 Mbit datasheets, e.g. NEC uPD488448.)
"""

READ, WRITE, SIO_RESET = 0x00, 0x01, 0x11
INIT, CNFGA, CNFGB = 0x21, 0x23, 0x24
SRP = 0x80  # INIT bit 7: passes the serial bus on to the next device
TOTAL_MB = 64  # one RIMM on the 820, a pair of them (one on each channel) on the 850
DEVICE_MB = 16  # 128 Mbit each
# protocol version 1, doubled banks (32s), 5 refresh bank bits. Bit 15 is clear: a set one would
# be an MRH-R, the hub of the 840 and 860 boards (8001h there), which reads the modules' SPD
# EEPROMs (operation 0Eh); without a hub the BIOS reads them over the SMBus
CNFGA_VALUE = 0x040D
HOSTS = (0x2500, 0x2530)  # 82820 (Camino), 82850 (Tehama)


class Rdram:
    """The devices on the memory controller's channels (the 850's two are set up alike)."""

    def __init__(self, host: int) -> None:
        self.channels = 2 if host == 0x2530 else 1
        self.count = TOTAL_MB // DEVICE_MB // self.channels  # on each channel
        # tRCD in clocks: 10 with the 8 of the column access make 45 ns, 8 make a PC800-40
        self.row_to_column = 0x0A
        self.devices: list[dict[int, int]] = [{INIT: 0} for _ in range(self.count)]

    def spd(self) -> bytes:
        """The SPD EEPROM of one PC800 RIMM (after Samsung's MR16R0824BN1-CK8: SPD
        specification 1.1 of its 128 Mbit module family)."""
        data = bytearray(256)
        data[0:19] = bytes.fromhex("0208010196C50520020508140A0808131E59AA")
        data[12] = self.row_to_column
        data[31:63] = bytes.fromhex(
            "048D322811059000646496400A66555D0000000190249C6952475043331F0000"
        )
        data[63] = sum(data[:63]) & 0xFF
        data[99], data[100], data[101] = self.count, 0x10, (1 << self.count) - 1
        data[105], data[106] = 0x10, 0x52  # 2.5 V core, 1.8 V termination
        return bytes(data)

    def command(self, ricm: int, drd: int) -> int:
        """Runs one RICM command; returns what DRD holds afterwards."""
        if self.channels == 2:
            operation, target, register = ricm & 0x1F, ricm >> 5 & 0x1F, ricm >> 10 & 0x1FF
        else:
            operation = ricm >> 14 & 0x10 | ricm & 0x0F
            target, register = ricm >> 4 & 0x1F, ricm >> 9 & 0x1FF
        everyone = bool(ricm & 0x80000)
        if operation == SIO_RESET:  # device 3Fh each, the bus passed on
            self.devices = [{INIT: 0x4000 | SRP | 0x1F} for _ in range(self.count)]
            return drd
        if operation not in (READ, WRITE):
            return drd
        for device in self.devices:
            init = device[INIT]
            if everyone or init & 0x1F == target:
                if operation == WRITE:
                    device[register] = drd & 0xFFFF
                elif not everyone:
                    value = {CNFGA: CNFGA_VALUE, CNFGB: 0}.get(register, device.get(register, 0))
                    return value << 16 | value if self.channels == 2 else value
            if not init & SRP:
                break  # the devices behind it do not see the command
        return 0 if operation == READ else drd  # (nobody answered)

"""
The USB host controllers of an ICH7 without anything connected (Intel's data sheet 307013 and the
UHCI 1.1 and EHCI 1.0 specifications): what a BIOS sees of them while it looks for devices. They
transfer nothing.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from unicorn import UC_HOOK_MEM_READ, UC_HOOK_MEM_WRITE, UC_MEM_WRITE, Uc

if TYPE_CHECKING:
    from bios_emu import BiosEmulator

UHCI, EHCI = (0x27C8, 0x27C9, 0x27CA, 0x27CB), 0x27CC
UHCI_SLOTS, EHCI_SLOT = tuple((29, fn) for fn in range(4)), (29, 7)
# a UHCI's I/O registers
COMMAND, STATUS, FRAME, PORTS = 0x00, 0x02, 0x06, (0x10, 0x12)
NOT_CONNECTED = 0x0080  # (bit 7 always reads 1)
# the EHCI's memory-mapped ones: 20h bytes of capabilities (8 ports, 4 companions of 2 each,
# 64-bit addresses), then the operational registers
CAPABILITIES = bytes.fromhex("20 00 00 01 08 42 10 00 71 68 00 00").ljust(0x20, b"\0")
EHCI_COMMAND, EHCI_STATUS, EHCI_PORTS = 0x20, 0x24, range(0x64, 0x84, 4)
POWERED = 0x1000
MEMORY = (0xF0000000, 0xFFAFFFFF)  # where a BIOS puts PCI devices


class UsbHosts:
    def __init__(self, emu: BiosEmulator) -> None:
        self.emu = emu
        self.uhci = {slot: bytearray(0x20) for slot in UHCI_SLOTS}
        self.ehci = bytearray(0x400)
        kinds = UC_HOOK_MEM_READ | UC_HOOK_MEM_WRITE
        emu.uc.hook_add(kinds, self._ehci_access, None, *MEMORY)

    def __deepcopy__(self, _memo: dict[int, object]) -> UsbHosts:
        return self  # (nothing worth keeping in a snapshot, and the emulator cannot be copied)

    def _uhci_at(self, port: int) -> tuple[bytearray, int] | None:
        for slot, registers in self.uhci.items():
            base = int.from_bytes(self.emu.pci_devices[slot][0x20:0x22], "little") & 0xFFE0
            if base and base <= port < base + 0x20:
                return registers, port - base
        return None

    def read(self, port: int, size: int) -> int | None:
        """None: not a port of theirs."""
        if (found := self._uhci_at(port)) is None:
            return None
        registers, at = found
        halted = 0 if registers[COMMAND] & 1 else 0x20
        registers[STATUS] = registers[STATUS] & ~0x20 | halted
        if not halted:  # (a frame each millisecond; here with each look)
            frame = int.from_bytes(registers[FRAME : FRAME + 2], "little") + 1 & 0x7FF
            registers[FRAME : FRAME + 2] = frame.to_bytes(2, "little")
        for offset in PORTS:
            registers[offset : offset + 2] = NOT_CONNECTED.to_bytes(2, "little")
        return int.from_bytes(registers[at : at + size], "little")

    def write(self, port: int, size: int, value: int) -> bool:
        if (found := self._uhci_at(port)) is None:
            return False
        registers, at = found
        if at == STATUS:  # (ones clear)
            registers[STATUS] &= ~value & 0xFF
        else:
            registers[at : at + size] = (value & (1 << 8 * size) - 1).to_bytes(size, "little")
            registers[COMMAND] &= ~0x02  # (reset: done)
        return True

    def _ehci_access(
        self, uc: Uc, access: int, addr: int, size: int, value: int, _user: object
    ) -> None:
        base = int.from_bytes(self.emu.pci_devices[EHCI_SLOT][0x10:0x14], "little") & ~0x3FF
        if not base or not base <= addr < base + len(self.ehci):
            return
        at, registers = addr - base, self.ehci
        if access == UC_MEM_WRITE:
            data = (value & (1 << 8 * size) - 1).to_bytes(size, "little")
            if at == EHCI_STATUS:
                registers[at] &= ~data[0] & 0xFF
            elif at >= len(CAPABILITIES):
                registers[at : at + size] = data
                if at == EHCI_COMMAND and data[0] & 0x40:  # "tell when off the list": at once
                    registers[EHCI_STATUS] |= 0x20
                registers[EHCI_COMMAND] &= ~0x42  # (that, and reset: done)
            return
        registers[: len(CAPABILITIES)] = CAPABILITIES
        command = registers[EHCI_COMMAND]
        halted = 0 if command & 1 else 0x10
        registers[EHCI_STATUS + 1] = halted | (command & 0x30) << 2  # (both schedules)
        for port in EHCI_PORTS:
            registers[port : port + 4] = POWERED.to_bytes(4, "little")
        start = at & ~3
        uc.mem_write(base + start, bytes(registers[start : start + 8]))

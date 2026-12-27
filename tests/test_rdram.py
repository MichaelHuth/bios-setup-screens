"""The RDRAM boards' memory set-up (rdram): devices numbered over their serial bus, RIMM SPDs."""

import struct

import pytest

import bios_emu
import rdram

TEHAMA, CAMINO = 0x2530, 0x2500


def ricm(host: int, operation: int, device: int = 0, register: int = 0, everyone: int = 0) -> int:
    """The command register's value as a BIOS writes it for one of the two chipsets."""
    if host == TEHAMA:
        fields = operation | device << 5 | register << 10
    else:
        fields = operation & 0x0F | (operation >> 4) << 18 | device << 4 | register << 9
    return 0x800000 | everyone << 19 | fields


@pytest.mark.parametrize("host, devices", [(TEHAMA, 2), (CAMINO, 4)])
def test_a_bios_numbers_the_devices_one_after_the_other(host: int, devices: int) -> None:
    # as MSI's and Gigabyte's boot blocks do: SIO reset, the repeaters off, then each device
    # (the one still answering as 1Fh) gets its number and passes the bus on; the next number
    # after the last device reads nothing
    bus = rdram.Rdram(host)
    both = 0x10001 if host == TEHAMA else 1  # (the 850: channel A and B in one register)
    bus.command(ricm(host, rdram.SIO_RESET), 0)
    bus.command(ricm(host, rdram.WRITE, 0x1F, rdram.INIT, everyone=1), 0x1F * both)
    found = 0
    for number in range(8):
        bus.command(ricm(host, rdram.WRITE, 0x1F, rdram.INIT), (0x80 | number) * both)
        if bus.command(ricm(host, rdram.READ, number, rdram.INIT), 0) != (0x80 | number) * both:
            break
        found += 1
    assert found == devices
    assert bus.command(ricm(host, rdram.READ, 0, rdram.CNFGA), 0) == rdram.CNFGA_VALUE * both
    assert not rdram.CNFGA_VALUE & 0x8000  # (set, it would be an MRH-R hub)


@pytest.mark.parametrize("host, modules", [(TEHAMA, 2), (CAMINO, 1)])
def test_the_modules_spd_matches_the_memory(host: int, modules: int) -> None:
    spd = rdram.Rdram(host).spd()
    assert spd[2] == 0x01  # Direct RDRAM
    assert spd[63] == sum(spd[:63]) & 0xFF == 0x86  # (as in Samsung's table)
    assert spd[99] * rdram.DEVICE_MB * modules == rdram.TOTAL_MB


def named(*texts: bytes) -> bytes:
    return struct.pack("<HH", 0x8086, 0x2440) + b" ".join(texts)


def host_of(rom: bytes) -> str:
    return bytes(bios_emu._pci_devices(rom)[(0, 0)][2:4])[::-1].hex()


def test_rdram_boards_are_told_from_their_texts() -> None:
    assert host_of(named(b"RIMM1", b"RDRAM")) == "2530"
    assert host_of(named(b"DIMM1")) == "1a30"
    # an 845 board whose memory types are only a list of names
    assert host_of(named(b"RIMM", b"RDRAM") + struct.pack("<HH", 0x8086, 0x1A30)) == "1a30"
    ich = struct.pack("<HH", 0x8086, 0x2410)
    assert host_of(ich + b"RDRAM at RIMM(s)") == "2500"
    assert host_of(ich) == "7120"


def test_the_ram_test_keeps_its_length_and_tests_less() -> None:
    assert len(bios_emu.RAM_TEST_PATCH) == len(bios_emu.RAM_TEST)
    assert bios_emu.RAM_TEST_PATCH.count(bytes.fromhex("660FB6CF")) == 2  # movzx ecx,bh

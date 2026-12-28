"""Dell's PowerEdge servers (dell_server) and their setup's list (dell_setup)."""

from __future__ import annotations

import bios_emu
import dell_server
import dell_setup
from minirom import HALT, rom
from textscreen import Screen


def server_rom(code: bytes = dell_server.GRAND_CHAMPION_CODE) -> bytes:
    image = bytearray(rom(HALT))
    image[0x100 : 0x100 + len(dell_server.MARK)] = dell_server.MARK
    image[0x140 : 0x140 + len(code)] = code
    return bytes(image)


def server(code: bytes = dell_server.GRAND_CHAMPION_CODE) -> bios_emu.BiosEmulator:
    image = server_rom(code)
    emu = bios_emu.BiosEmulator(image, ram_mb=64, devices=dell_server.devices(image))
    dell_server.fit(emu)
    return emu


def pci_address(emu: bios_emu.BiosEmulator, dev: int, reg: int) -> None:
    emu._out(emu.uc, 0xCF8, 4, 0x80000000 | dev << 11 | reg, None)


def test_a_poweredge_is_known_by_its_chipsets_registers() -> None:
    assert dell_setup.is_dell_phoenix(server_rom())
    assert dell_server.devices(server_rom())[(0, 0)][2:4] == b"\x17\x00"  # type: ignore[index]
    assert dell_server.devices(server_rom(b"")) is None  # a PowerEdge with another chipset
    assert not dell_setup.is_dell_phoenix(rom(HALT))


def test_the_latch_is_kept_until_a_hard_reset() -> None:
    emu = server()
    assert emu._in(emu.uc, 0xF0, 1, None) == 0
    emu._out(emu.uc, 0xF0, 1, 0x80, None)
    assert emu._in(emu.uc, 0xF0, 1, None) == 0x80
    emu._out(emu.uc, 0xCF9, 1, 0x06, None)
    assert emu.cpu_reset_pending and emu._in(emu.uc, 0xF0, 1, None) == 0


def test_the_power_management_registers_read_back() -> None:
    chips = dell_server.ServerChips()
    chips.write(0xCD6, 0x14)
    assert chips.read(0xCD7) == 0
    chips.write(0xCD7, 0x5A)
    assert (chips.read(0xCD6), chips.read(0xCD7)) == (0x14, 0x5A)


def test_the_csb5s_smbus_sits_where_90h_puts_it() -> None:
    emu = server()
    pci_address(emu, 15, 0x90)
    emu._out(emu.uc, 0xCFC, 4, 0x08A0, None)
    assert emu.smbus_base == 0x8A0
    for port, value in ((0x8A3, 0), (0x8A4, 0xD2), (0x8A5, 1), (0x8A7, 0x99), (0x8A2, 0x54)):
        emu._out(emu.uc, port, 1, value, None)  # a block write to the clock generator
    status = [emu._in(emu.uc, 0x8A0, 1, None) for _ in range(3)]
    assert status[-1] == 0x02  # INTR, no BYTE_DONE


def test_the_1600scs_smi_wait_is_found() -> None:
    wait = bytes.fromhex("2667842774186626 67833E0075F2".replace(" ", ""))
    m = bios_emu.DELL_SMI_WAIT.fullmatch(wait)
    assert m is not None and m.start(1) == 4
    m = bios_emu.DELL_SMI_WAIT.fullmatch(bytes.fromhex("2667F60701741866 2667833E0075F1"))
    assert m is not None and m.start(1) == 5


def test_the_list_in_a_single_frame_is_read() -> None:
    lines = [
        "┌─────────┬──────────┐",
        "│ unknown │ A10      │",
        "└─────────┴──────────┘",
        "┌────────────────────┐",
        "│ System Time ..  ▲  │",
        "│                 ░  │",
        "│ Boot Sequence   ▼  │",
        "└────────────────────┘",
    ]
    screen = Screen(80, 25)
    for row, line in enumerate(lines):
        data = line.replace("▲", "\x1e").replace("▼", "\x1f").encode("cp437")
        screen.write(0, row, data, 0x07)
    assert dell_setup.list_rows(screen) == ["System Time ..", "", "Boot Sequence"]

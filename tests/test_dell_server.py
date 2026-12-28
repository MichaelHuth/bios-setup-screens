"""Dell's PowerEdge servers (dell_server) and their setup's list (dell_setup)."""

from __future__ import annotations

import struct

import bios_emu
import dell_server
import dell_setup
from minirom import HALT, rom
from textscreen import Screen
from unicorn import x86_const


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
    he = dell_server.devices(server_rom(dell_server.CNB20HE_CODE))
    assert he is not None and he[(0, 0)][2:4] == b"\x08\x00"
    assert dell_server.devices(server_rom(b"")) is None  # a PowerEdge with another chipset
    assert not dell_setup.is_dell_phoenix(rom(HALT))


def test_the_latch_is_kept_until_a_hard_reset() -> None:
    emu = server()
    assert emu._in(emu.uc, 0xF0, 1, None) == 0
    emu._out(emu.uc, 0xF0, 1, 0x80, None)
    assert emu._in(emu.uc, 0xF0, 1, None) == 0x80
    emu._out(emu.uc, 0xCF9, 1, 0x06, None)
    assert emu.cpu_reset_pending and emu._in(emu.uc, 0xF0, 1, None) == 0


def test_the_super_ios_clock_is_stable_and_pm_registers_read_back() -> None:
    chips = dell_server.ServerChips()
    chips.write(0x500, 3)
    chips.write(0x501, 0x07)
    assert chips.read(0x501) == 0x87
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


def test_an_ipi_without_a_second_processor_is_not_accepted() -> None:
    emu = server(dell_server.CNB20HE_CODE)
    emu.uc.mem_map(0xFEE00000, 0x1000)
    emu._apic_smi(emu.uc, 0, 0xFEE00300, 4, 0xCC500, None)  # INIT, all but self
    assert struct.unpack("<I", emu.uc.mem_read(0xFEE00280, 4))[0] == 0x04


def test_the_cnb20he_takes_a_pair_of_registered_dimms() -> None:
    emu = server(dell_server.CNB20HE_CODE)
    first, second = emu.spd[0x50], emu.spd[0x51]
    assert first == second and first[2] == 0x04 and first[9] <= 0x75
    assert first[21] & 0x02 and first[63] == sum(first[:63]) & 0xFF
    pci_address(emu, 0, 0x78)
    emu._out(emu.uc, 0xCFF, 1, 0x1A, None)
    assert not emu._in(emu.uc, 0xCFF, 1, None) & 0x08  # the SDRAM command is done


def test_the_1600scs_smi_wait_is_found() -> None:
    wait = bytes.fromhex("2667842774186626 67833E0075F2".replace(" ", ""))
    m = bios_emu.DELL_SMI_WAIT.fullmatch(wait)
    assert m is not None and m.start(1) == 4
    m = bios_emu.DELL_SMI_WAIT.fullmatch(bytes.fromhex("2667F60701741866 2667833E0075F1"))
    assert m is not None and m.start(1) == 5


def test_the_1600scs_smi_wait_is_left_out_after_the_smi() -> None:
    emu = server()
    emu.uc.mem_map(0xFEE00000, 0x1000)
    emu.uc.mem_write(0x600, bytes.fromhex("266784277418662667833E0075F2"))
    emu._apic_smi(emu.uc, 0, 0xFEE00300, 4, 0x204, None)  # an SMI to itself
    assert emu.smi_ack_pending


def test_a_serverworks_hosts_58h_does_not_switch_the_shadow_ram() -> None:
    emu = server(dell_server.CNB20HE_CODE)
    pci_address(emu, 0, 0x70)
    emu._out(emu.uc, 0xCFF, 1, 0xAA, None)  # 73h: E0000-FFFFF read from RAM
    shadow = bytes(emu.pam)
    assert shadow[0] == 0x10
    pci_address(emu, 0, 0x58)
    emu._out(emu.uc, 0xCFC, 2, 0, None)  # (59h is the PAM of Intel's hosts)
    assert bytes(emu.pam) == shadow


def test_the_measured_delay_of_a_poweredge_is_left_out() -> None:
    # mov ax,40h / mov ds,ax / mov dx,2000 / push ds / push cx / the delay: ret goes back to dec dx
    code = bytes.fromhex("B84000 8ED8 BAD007 E80400 4A75FA F4 1E51") + bios_emu.DELL_DELAY
    image = bytearray(rom(b"\xea\x00\x06\x00\x00"))
    image[0x100 : 0x100 + len(dell_server.MARK)] = dell_server.MARK
    emu = bios_emu.BiosEmulator(bytes(image), max_instructions=6_000_000)
    emu.uc.mem_write(0x4EA, struct.pack("<H", 0xFFFF))
    emu.uc.mem_write(0x600, code)
    emu.run(0xF000, 0xFFF0)
    assert emu.stopped_reason == "halted"  # (131 million instructions with the delays)


def test_a_clear_of_the_ram_is_finished_at_once() -> None:
    emu = server()
    uc = emu.uc
    uc.mem_write(0x600, bios_emu.CLEAR_RAM)
    uc.mem_write(0x808, bytes.fromhex("FFFF00000092CF00"))  # selector 8: flat data
    uc.mem_write(0x200000, b"\xff" * 12)
    values = {
        x86_const.UC_X86_REG_EDI: 0x200004,
        x86_const.UC_X86_REG_ECX: 0x1000000,  # 64 MB: past the end of the RAM
        x86_const.UC_X86_REG_EAX: 0,
    }
    for reg, value in values.items():
        uc.reg_write(reg, value)
    emu._finish_clear(0x600)
    assert uc.mem_read(0x200004, 1) == b"\xff"  # real mode: left alone
    uc.reg_write(x86_const.UC_X86_REG_GDTR, (0, 0x800, 0xF, 0))
    uc.reg_write(x86_const.UC_X86_REG_CR0, uc.reg_read(x86_const.UC_X86_REG_CR0) | 1)
    uc.reg_write(x86_const.UC_X86_REG_ES, 8)
    emu._finish_clear(0x600)
    assert uc.mem_read(0x200000, 12) == b"\xff" * 4 + bytes(8)
    assert uc.reg_read(x86_const.UC_X86_REG_EDI) == emu.ram_top
    assert uc.reg_read(x86_const.UC_X86_REG_ECX) == 0x1000000 - (emu.ram_top - 0x200004) // 4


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

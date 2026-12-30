"""Dell's PowerEdge servers (dell_server) and their setup's list (dell_setup)."""

from __future__ import annotations

import struct

import bios_emu
import dell_3000
import dell_server
import dell_setup
from minirom import HALT, rom
from textscreen import Screen
from unicorn import x86_const

HOST_3000 = next(mark for mark, board in dell_3000.BOARDS.items() if board.host == 0x2778)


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


def test_a_poweredge_860_is_known_by_its_memory_controller() -> None:
    emu = server(HOST_3000)
    assert emu.pci_devices[(0, 0)][2:4] == b"\x78\x27"
    assert dell_setup.is_dell_phoenix(server_rom(HOST_3000))
    assert dell_server.ram_mb(emu.pci_devices) == 256 and dell_server.ram_mb(None) == 64
    assert dell_server.devices(rom(HOST_3000 + HALT)) is None  # (no PowerEdge)
    assert 0xF0 not in emu.board_chips  # (the ServerWorks boards' latch)


def test_the_860s_straps_and_silent_management_controller() -> None:
    emu = server(HOST_3000)
    ports = {port: emu._in(emu.uc, port, 1, None) for port in (0x8B8, 0x88F, 0xCA4, 0xCAC)}
    assert ports[0x8B8] & 0xC0 == 0 and ports[0x88F] & 0x40
    assert not ports[0xCA4] & 0x03 and not ports[0xCAC] & 0x03
    assert emu.uc.mem_read(dell_3000.TPM, 1) == b"\xff"


def test_the_860s_smbus_sits_where_its_bar_puts_it() -> None:
    emu = server(HOST_3000)
    emu._out(emu.uc, 0xCF8, 4, 0x80000000 | 31 << 11 | 3 << 8 | 0x20, None)
    emu._out(emu.uc, 0xCFC, 4, 0xFFFFFFFF, None)
    assert emu._in(emu.uc, 0xCFC, 4, None) == 0xFFFFFFE1  # (32 ports)
    emu._out(emu.uc, 0xCFC, 4, 0x08C1, None)
    assert emu.smbus_base == 0x8C0


def test_the_3000s_memory_controller_answers_the_boot_block() -> None:
    code = b"\x31\xc0\x8e\xd8"  # xor ax,ax ; mov ds,ax
    out, mch = 0x500, dell_3000.BOARDS[HOST_3000].mch
    for at, value, back in (
        (dell_3000.CLOCK_START, 0x07, dell_3000.CLOCK_START),
        (dell_3000.STROBE_DELAYS[0], 0x10, dell_3000.STROBE_RESULT),
        (dell_3000.STROBE_DELAYS[1], 0xF0, dell_3000.STROBE_RESULT),
    ):
        code += b"\x66\xbf" + (mch + at).to_bytes(4, "little") + b"\x67\xc6\x07" + bytes([value])
        code += b"\x66\xbf" + (mch + back).to_bytes(4, "little") + b"\x67\x8a\x07"  # mov al,[edi]
        code += b"\xa2" + out.to_bytes(2, "little")  # mov [out],al
        out += 1
    image = bytearray(rom(code + HALT))
    image[0x100 : 0x100 + len(dell_server.MARK)] = dell_server.MARK
    image[0x140 : 0x140 + len(HOST_3000)] = HOST_3000
    devices = dell_server.devices(bytes(image))
    emu = bios_emu.BiosEmulator(bytes(image), ram_mb=64, devices=devices)
    dell_server.fit(emu)
    emu.run(0xF000, 0xFFF0)
    assert emu.uc.mem_read(0x500, 3) == b"\x05\x00\xff"  # (done; too early; late enough)


def test_the_860s_processor_and_its_clock() -> None:
    code = b"\x66\xb8\x01\x00\x00\x00\x0f\xa2"  # mov eax,1 ; cpuid
    code += b"\x31\xc0\x8e\xd8\x66\x89\x1e\x00\x05"  # xor ax,ax ; mov ds,ax ; mov [500h],ebx
    image = bytearray(rom(code + HALT))
    image[0x100 : 0x100 + len(dell_server.MARK)] = dell_server.MARK
    image[0x140 : 0x140 + len(HOST_3000)] = HOST_3000
    devices = dell_server.devices(bytes(image))
    emu = bios_emu.BiosEmulator(bytes(image), ram_mb=64, devices=devices)
    dell_server.fit(emu)
    emu.cpu_p4_signature = emu.msr_patches = True
    emu.run(0xF000, 0xFFF0)
    assert emu.uc.mem_read(0x500, 1) == b"\x00"  # (POST takes this brand index for an APIC ID)
    assert emu._reset_signature() == 0xF49
    emu.uc.mem_write(0x60550, bios_emu.RDMSR_P4)
    emu._out(emu.uc, 0xE8, 4, int.from_bytes(b" PMi", "little"), None)  # the step's name
    # mov eax,0F020000h: 15 times the bus clock of code 2, 200 MHz
    assert emu.uc.mem_read(0x60550, 6) == bytes.fromhex("66B80000020F")
    emu.restore(emu.snapshot())
    assert emu.board_chips[0xE8].emu is emu  # type: ignore[attr-defined]


def test_a_one_shot_of_channel_2_lasts_as_long_as_its_count() -> None:
    # count 2E9Ch (10 ms) in mode 0, gate on, RDTSC, wait for the output, RDTSC
    code = bytes.fromhex("31C08ED8 B0B0E643 B09CE642 B02EE642 E4610C01E661 0F316689C3")
    code += bytes.fromhex("E461A82074FA 0F316629D8 66A30005")  # ... ; mov [500h],eax
    emu = bios_emu.BiosEmulator(rom(code + HALT))
    emu.pentium_4, emu.pit2_one_shot = bios_emu.PRESCOTT, True
    emu.run(0xF000, 0xFFF0)
    cycles = int.from_bytes(emu.uc.mem_read(0x500, 4), "little")
    assert abs(cycles / 30_000_000 - 1) < 0.02  # (3 GHz)


def test_the_860s_dimm_is_ddr2_with_ecc() -> None:
    spd = dell_3000.ddr2_spd()
    assert spd[2] == 0x08 and spd[11] == 0x02 and spd[63] == sum(spd[:63]) & 0xFF
    assert (1 << spd[3] + spd[4]) * spd[17] * 8 >> 20 == dell_3000.RAM_MB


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

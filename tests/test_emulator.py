"""The emulator (bios_emu) with tiny hand-made ROMs: text output, keys through INT 16h and
through the 8042 and an INT 09h handler, CMOS, the timer, resets and the run limits."""

from __future__ import annotations

import io
import re
import struct
import time
import types
import zipfile

import pytest
import unicorn

import acer_setup
import ami_easy_setup
import ami_hiflex_setup
import ami_setup
import bios_emu
import award_emu_setup
import dell_setup
import intelexp_setup
import mr_setup
import mylex_setup
import ncr_setup
import phoenix_old_setup
import phoenix_setup
import prompt_setup
import quadtel_setup
import screen_tools
import texasmicro_setup
import winbios_setup
from minirom import CODE_AT, DS0, HALT, OUT, putc, rom, set_vector, store_al, text
from textscreen import Screen


def memory(emu: bios_emu.BiosEmulator, at: int, n: int = 1) -> bytes:
    return bytes(emu.uc.mem_read(at, n))


def test_text_output_and_a_key() -> None:
    code = text(b"HELLO") + b"\xb4\x00\xcd\x16" + b"\xb4\x0e\xcd\x10" + HALT  # wait, echo, halt
    emu = bios_emu.BiosEmulator(rom(code))
    screen = emu.run(0xF000, 0xFFF0)
    assert emu.stopped_reason == "waiting for a key"
    assert screen.text().split("\n")[0].startswith("HELLO")
    emu.keys.append(0x1E61)  # ('a')
    screen = emu.resume()
    assert emu.stopped_reason == "halted"
    assert screen.text().split("\n")[0].startswith("HELLOa")


def test_a_key_through_the_8042_and_an_int_09h_handler() -> None:
    main = bytearray(DS0 + b"\xc6\x06" + struct.pack("<HB", OUT, 0))  # mov byte [OUT],0
    vector_at = len(main)
    main += set_vector(9, 0)  # (the handler's offset is filled in below)
    main += b"\xe4\x21\x24\xfd\xe6\x21"  # in al,21h ; and al,FDh ; out 21h,al (IRQ 1 on)
    main += b"\xfb"  # sti
    loop = len(main)
    main += b"\x80\x3e" + struct.pack("<HB", OUT, 0)  # cmp byte [OUT],0
    main += b"\x74" + bytes(((loop - (len(main) + 2)) & 0xFF,))  # jz loop
    main += HALT
    handler_offset = CODE_AT + len(main)
    handler = b"\x50\xe4\x60" + store_al(OUT) + b"\xb0\x20\xe6\x20\x58\xcf"
    # (push ax ; in al,60h ; mov [OUT],al ; mov al,20h ; out 20h,al ; pop ax ; iret)
    struct.pack_into("<H", main, vector_at + 4, handler_offset)
    emu = bios_emu.BiosEmulator(rom(bytes(main) + handler))
    emu.press_keys([0x1E, 0x9E])  # ('A' down and up)
    emu.run(0xF000, 0xFFF0)
    assert emu.stopped_reason == "halted"
    assert memory(emu, OUT) == b"\x1e"


def test_a_paced_key_after_a_stop_waits_for_new_looks_at_the_keyboard() -> None:
    main = bytearray(DS0)
    vector_at = len(main)
    main += set_vector(9, 0) + b"\xe4\x21\x24\xfd\xe6\x21\xfb"  # (IRQ 1 on, as above)
    loop = len(main)
    main += b"\xff\x06" + struct.pack("<H", OUT) + b"\xb4\x01\xcd\x16"  # inc word [OUT] ; int 16h
    main += b"\x80\x3e" + struct.pack("<HB", OUT + 2, 0)  # cmp byte [OUT+2],0
    main += b"\x74" + bytes(((loop - (len(main) + 2)) & 0xFF,)) + HALT  # jz loop
    struct.pack_into("<H", main, vector_at + 4, CODE_AT + len(main))
    handler = b"\x50\xe4\x60" + store_al(OUT + 2) + b"\xb0\x20\xe6\x20\x58\xcf"
    emu = bios_emu.BiosEmulator(rom(bytes(main) + handler))
    emu.uc.mem_write(OUT, bytes(4))
    emu.bios_keyboard = True  # (as after an earlier key)
    emu.run(0xF000, 0xFFF0)
    assert emu.stopped_reason == "polling the keyboard"
    before = struct.unpack("<H", memory(emu, OUT, 2))[0]
    emu.press_keys([0x1E, 0x9E], paced=True)
    emu.resume()
    assert emu.stopped_reason == "halted"
    looks = struct.unpack("<H", memory(emu, OUT, 2))[0] - before
    assert bios_emu.IDLE_LOOKS - 1 <= looks < 3 * bios_emu.IDLE_LOOKS


def test_the_hooking_video_rom_stays_behind_the_shadow_ram() -> None:
    emu = bios_emu.BiosEmulator(rom(HALT))
    emu.hooking_video_rom()
    shown = memory(emu, 0xC0000, 0x8000)
    assert shown[:3] == b"\x55\xaa\x40" and sum(shown) % 256 == 0
    at = 0xC0000 - bios_emu.SHADOW_BASE
    assert emu.rom_view[at : at + 0x8000] == shown
    assert len(emu.rom_view) == 0x40000


def test_a_grand_champion_board_has_its_host_dimm_and_command_bits() -> None:
    emu = bios_emu.BiosEmulator(rom(HALT + bios_emu.GRAND_CHAMPION))
    assert emu.pci_devices[(0, 0)][:4] == b"\x66\x11\x17\x00"
    assert emu.pci_devices[(15, 3)][:4] == b"\x66\x11\x27\x02"
    spd = emu.spd[0x50]
    assert spd[2] == 7 and spd[21] & 2 and spd[63] == sum(spd[:63]) & 0xFF  # DDR, registered
    emu._out(emu.uc, 0xCF8, 4, 0x80000090, None)
    emu._out(emu.uc, 0xCFF, 1, 0xC0, None)  # bit 6: initialise the DRAM
    assert emu._in(emu.uc, 0xCFF, 1, None) & 0x40 == 0
    emu._out(emu.uc, 0xCF8, 4, 0x80000174, None)
    emu._out(emu.uc, 0xCFC, 4, 0x04, None)  # the training engine's write
    assert emu._in(emu.uc, 0xCFC, 1, None) & 0x04 == 0


def test_cmos_read_and_write() -> None:
    cmos = bytearray(128)
    cmos[0x30] = 0x42
    code = DS0
    code += b"\xb0\x30\xe6\x70\xe4\x71" + store_al(OUT)  # read CMOS 30h
    code += b"\xb0\x40\xe6\x70\xb0\x99\xe6\x71"  # write 99h to CMOS 40h
    code += b"\xb0\x40\xe6\x70\xe4\x71" + store_al(OUT + 1)  # and read it back
    code += HALT
    emu = bios_emu.BiosEmulator(rom(code), cmos=bytes(cmos))
    emu.run(0xF000, 0xFFF0)
    assert memory(emu, OUT, 2) == b"\x42\x99"


def test_a_recalibrate_after_one_reset_sense_reports_its_seek() -> None:
    emu = bios_emu.BiosEmulator(rom(HALT))
    fdc = lambda *values: [emu._out(emu.uc, 0x3F5, 1, v, None) for v in values]  # noqa: E731
    results = lambda: [emu._in(emu.uc, 0x3F5, 1, None) for _ in range(2)]  # noqa: E731
    emu._out(emu.uc, 0x3F2, 1, 0x08, None)  # the controller held in reset ...
    emu._out(emu.uc, 0x3F2, 1, 0x0C, None)  # ... and out of it: "ready changed" per drive
    fdc(0x08)
    assert results() == [0xC0, 0]  # (drive 0's; POST senses no more)
    fdc(0x07, 0x00)  # recalibrate drive 0
    fdc(0x08)
    assert results() == [0x20, 0]  # seek end, track 0 (not drive 1's reset result)
    emu.fdc_no_drive = True  # (no drive on the cable: not ready)
    fdc(0x07, 0x00)
    fdc(0x08)
    assert results() == [0x48, 0]
    emu.fdc_no_drive, emu.fdc_drives = False, 1  # (drive A only)
    for drive, st0 in ((0, 0x20), (1, 0x71)):  # B: abnormal end, seek end, no track 0
        fdc(0x07, drive)
        fdc(0x08)
        assert results() == [st0, 0]


def test_the_timer_counts_down() -> None:
    latch = b"\xb0\x00\xe6\x43"  # mov al,0 ; out 43h,al (latch channel 0)
    code = DS0 + b"\xb0\x34\xe6\x43\xb0\xff\xe6\x40\xe6\x40"  # channel 0, mode 2, count FFFFh
    code += latch + b"\xe4\x40" + store_al(OUT) + b"\xe4\x40" + store_al(OUT + 1)
    code += b"\xb9\xe8\x03\xe2\xfe"  # mov cx,1000 ; loop $
    code += latch + b"\xe4\x40" + store_al(OUT + 2) + b"\xe4\x40" + store_al(OUT + 3)
    code += HALT
    emu = bios_emu.BiosEmulator(rom(code))
    emu.run(0xF000, 0xFFF0)
    first, second = struct.unpack("<HH", memory(emu, OUT, 4))
    assert 0 < second < first <= 0xFFFF


@pytest.mark.parametrize("masked_before", [False, True])
def test_a_timer_tick_lasts_as_many_refresh_cycles_as_on_a_real_machine(
    masked_before: bool,
) -> None:
    # Award's 286 POST counts refresh cycles (port 61h bit 4) between two timer interrupts
    # and shows "REFRESH TIMING ERROR" outside about 1370-2290. masked_before: IRQ 0 masked
    # while port 61h is read a million times; the tick raised then comes on the unmask
    poll = b"\xe4\x61\xa8\x10\x75\xfa"  # in al,61h ; test al,10h ; jnz (to the in)
    poll += b"\xe4\x61\xa8\x10\x74\xfa\x42\xeb\xf1"  # the same with jz ; inc dx ; jmp (first in)
    start = DS0 + b"\xb0\x36\xe6\x43\xb0\x00\xe6\x40\xe6\x40"  # channel 0, mode 3, count 0
    if masked_before:  # mask all ; sti ; bx = 8 times cx = 65536 times in al,61h
        start += b"\xb0\xff\xe6\x21\xfb\xbb\x08\x00\x31\xc9\xe4\x61\xe2\xfc\x4b\x75\xf7"
    first = CODE_AT + len(start) + 12 + 7  # (after the vector, the mask and sti ; jmp $)
    start += set_vector(8, first) + b"\xb0\xfe\xe6\x21\xfb\xeb\xfe"  # IRQ 0 only ; sti ; jmp $
    count = b"\x31\xd2\x83\xc4\x06\xb0\x20\xe6\x20\xfb" + poll  # dx = 0 ; drop the frame ; EOI
    second = first + 12 + len(count)
    code = start + set_vector(8, second) + count + b"\x89\x16" + struct.pack("<H", OUT) + HALT
    emu = bios_emu.BiosEmulator(rom(code), timer_irq=True, max_instructions=5_000_000)
    emu.run(0xF000, 0xFFF0)
    assert 1400 < struct.unpack("<H", memory(emu, OUT, 2))[0] < 2250


def test_an_inferred_via_host_shows_the_rom_from_the_reset_on() -> None:
    # only the VT82C686 named: the host (691) inferred; writes to F0000 before the BIOS sets
    # 61h-63h do not change what reads there (626cc15's boot block checksums it)
    code = DS0 + b"\x66\xb8\x00\x00\x00\x80\xba\xf8\x0c\x66\xef\xb2\xfc\x66\xed"  # (PCI used)
    code += b"\xb8\x00\xf0\x8e\xd8" + b"\xc6\x06\x00\x00\x5e"  # mov byte [F000:0],5Eh
    code += b"\xa0\x00\x00" + b"\x31\xdb\x8e\xdb" + store_al(OUT) + HALT  # read it back
    emu = bios_emu.BiosEmulator(rom(code), hints=struct.pack("<HH", 0x1106, 0x0686))
    assert emu.via_shadow and emu.pam_valid
    emu.run(0xF000, 0xFFF0)
    assert memory(emu, OUT, 1) != b"\x5e"


def test_protect_e000_keeps_the_lower_half_of_a_128_kb_rom_from_writes() -> None:
    # mov ax,E000h / mov ds,ax / mov byte [0],5Eh / read it back to 0:OUT (no chipset: plain RAM)
    code = b"\xb8\x00\xe0\x8e\xd8\xc6\x06\x00\x00\x5e\x8a\x1e\x00\x00"  # (mov bl,[0])
    code += DS0 + b"\x88\xd8" + store_al(OUT) + HALT  # mov al,bl
    image = rom(HALT) + rom(code)
    for protect, want in ((False, b"\x5e"), (True, b"\xff")):
        emu = bios_emu.BiosEmulator(image)
        emu.protect_e000 = protect
        emu._protect()
        emu.run(0xF000, 0xFFF0)
        assert memory(emu, OUT, 1) == want


def test_phoenix_cpu_table_search_takes_the_first_entry_when_none_matches() -> None:
    # mov si,6070h / cmp si,6103h / jae +11 / cmp cs:[si+2],al / je +10 / add si,7 / jmp -17 /
    # mov ax,45h / jmp -25 (881032j's runtime, unpacked in memory)
    search = bytes.fromhex("be7060" "81fe0361" "730b" "2e384402" "740a" "83c607" "ebef")
    search += bytes.fromhex("b84500" "ebe7")
    emu = bios_emu.BiosEmulator(rom(HALT) + b"Phoenix")
    assert emu.phoenix_rom
    emu.uc.mem_write(0x9000, search)
    emu._phoenix_cpu_search()
    assert memory(emu, 0x9000 + len(search) - 5, 5) == bytes.fromhex("be70609090")


def test_an_ami_boot_block_rom_sum_passes_in_its_copy_only() -> None:
    # push E000h / pop ds / call +4 / or eax,eax / ret (6610's boot block, run from RAM)
    check = bytes.fromhex("6800e01fe80400660bc0c3")
    image = bytearray(rom(HALT))
    image[0x8000 : 0x8000 + len(check)] = check
    emu = bios_emu.BiosEmulator(bytes(image))
    assert emu.rom_sum_check
    emu.uc.mem_write(0xE000, check)  # (the copy at 0000:E000)
    emu._pass_rom_sum()
    assert memory(emu, 0xE000 + 7, 3) == bytes.fromhex("6633c0")  # xor eax,eax
    assert memory(emu, 0xF8000 + 7, 3) == bytes.fromhex("660bc0")  # the ROM as it was


def test_port_f000h_bit_5_brings_the_lower_64_kb_to_f0000() -> None:
    # s76bios's boot block: mov dx,0F000h / in ax,dx / or ax,20h / out dx,ax / jmp F000:FFF0
    switch = bytes.fromhex("ba00f0ed0d2000ef") + b"\xea" + struct.pack("<HH", 0xFFF0, 0xF000)
    lower = rom(DS0 + b"\xb0\x4c" + store_al(OUT) + HALT)  # its reset vector: "L"
    emu = bios_emu.BiosEmulator(lower + rom(switch))
    assert emu.a16_switch
    emu.run(0xF000, 0xFFF0)
    assert memory(emu, OUT, 1) == b"L"
    assert memory(emu, 0xE0000 + CODE_AT, len(switch)) == switch  # the boot block at E000


def test_a_gl520sm_on_the_smbus_of_a_vt82c596() -> None:
    image = bytearray(rom(HALT))
    image[0x8000:0x8004] = struct.pack("<HH", 0x1106, 0x0686)  # (a VIA south bridge's ID)
    emu = bios_emu.BiosEmulator(bytes(image))
    # the VT82C596's SMBus base at function 3, 80h (PCChips M768VMR: 5F00h)
    emu.pci_addr = 0x80000000 | 7 << 11 | 3 << 8 | 0x80
    emu._pci_write(0xCFC, 2, 0x5F01)
    assert emu.smbus_base == 0x5F00

    def transfer(address: int, command: int, protocol: int, data: int = 0) -> tuple[int, int]:
        emu._smbus_write(0, 0xFF)
        emu._smbus_write(4, address)
        emu._smbus_write(3, command)
        emu._smbus_write(5, data)
        emu._smbus_write(2, 0x40 | protocol << 2)
        return emu.smbus[5], emu.smbus[6]

    assert transfer(0x5B, 0x00, 2)[0] == 0x20  # chip ID
    transfer(0x5A, 0x0F, 2, 0x54)  # fan divisors 2 and 2
    transfer(0x5A, 0x04, 2, 0x00)  # (a reading is not written)
    assert transfer(0x5B, 0x04, 2)[0] - 130 == 38  # C
    fan1, fan2 = transfer(0x5B, 0x07, 3)  # the word of the fan counts
    assert (round(480_000 / (fan1 * 2)), round(480_000 / (fan2 * 2))) == (4528, 3000)


def test_an_ich2_lan_function_named_alone_gives_an_815_board() -> None:
    hints = struct.pack("<HHHH", 0x8086, 0x2449, 0x8086, 0x1132)  # (Acer's 815 images)
    emu = bios_emu.BiosEmulator(rom(HALT), hints=hints)
    assert bytes(emu.pci_devices[(31, 0)][0:4]) == struct.pack("<HH", 0x8086, 0x2440)
    assert bytes(emu.pci_devices[(0, 0)][0:4]) == struct.pack("<HH", 0x8086, 0x1130)


def test_the_ich_gpio_block_reads_back_and_its_inputs_read_as_set() -> None:
    hints = struct.pack("<HHHH", 0x8086, 0x2449, 0x8086, 0x1132)
    emu = bios_emu.BiosEmulator(rom(HALT), hints=hints)
    emu.ich_gpio_inputs = 0
    assert emu._in(emu.uc, 0xFC0F, 1, None) == 0xFF  # (no GPIO base yet: nothing there)
    emu.pci_addr = 0x8000F858  # GPIOBASE FC00h, on with GPIO_CNTL bit 4
    emu._pci_write(0xCFD, 1, 0xFC)
    emu.pci_addr = 0x8000F85C
    emu._pci_write(0xCFC, 1, 0x10)
    emu._out(emu.uc, 0xFC03, 1, 0x08, None)  # GPIO 27: a GPIO ...
    emu._out(emu.uc, 0xFC07, 1, 0x08, None)  # ... and an input
    emu._out(emu.uc, 0xFC0F, 1, 0x0C, None)  # (bit 2 an output, set)
    assert emu._in(emu.uc, 0xFC03, 1, None) == 0x08
    assert emu._in(emu.uc, 0xFC0F, 1, None) == 0x04  # GPIO 27 low (Acer's route)
    emu.ich_gpio_inputs = 0x08000000
    assert emu._in(emu.uc, 0xFC0F, 1, None) == 0x0C  # (or high)
    emu.ich_gpio_inputs = None
    assert emu._in(emu.uc, 0xFC0F, 1, None) == 0xFF  # (not modelled: other boards)


def test_an_amd_756_board_gets_the_amd_751_host() -> None:
    # the AMD-756's power management function in a module, an Intel host in a table
    hints = b"AMIBIOSC0627" + struct.pack("<HHHH", 0x1022, 0x740B, 0x8086, 0x122D)
    emu = bios_emu.BiosEmulator(rom(HALT), hints=hints)
    assert bytes(emu.pci_devices[(0, 0)][0:4]) == struct.pack("<HH", 0x1022, 0x7006)


def test_a_sis_730_resets_and_ends_its_acpi_command() -> None:
    hints = b"AMIBIOSC0627" + struct.pack("<HH", 0x1039, 0x0730)
    emu = bios_emu.BiosEmulator(rom(HALT), hints=hints)
    assert bytes(emu.pci_devices[(0, 0)][2:4]) == b"\x30\x07"
    emu.pci_addr = 0x80000800 | 0x74  # device 1: ACPI base 5000h
    emu._pci_write(0xCFC, 2, 0x5000)
    assert emu._in(emu.uc, 0x5060, 2, None) == 0  # (a command from 62h bit 0 ended)
    emu.pci_addr = 0x80000800 | 0x44
    emu._pci_write(0xCFE, 1, 0x31)
    with pytest.raises(bios_emu.Stop):
        emu._pci_write(0xCFE, 1, 0xF1)  # bits 6-7: the reset
    assert emu.stopped_reason == "reset"


def test_an_alis_m7101_smbus_host_on_a_board_modelled_otherwise() -> None:
    image = bytearray(rom(HALT))
    image[0x8000:0x800C] = struct.pack("<HHHHHH", 0x10B9, 0x1647, 0x10B9, 0x7101, 0x10B9, 0x1533)
    # (its table: an Aladdin TNT2/Pro host, not an Aladdin V board)
    emu = bios_emu.BiosEmulator(bytes(image))
    assert emu.chip_smbus == "m7101" and (17, 0) in emu.pci_devices
    for reg, value in ((0x14, 0x5001), (0xE0, 0x01)):  # SMBus base 5000h, host on
        emu.pci_addr = 0x80000000 | 17 << 11 | reg & 0xFC
        emu._pci_write(0xCFC + (reg & 3), 2 if reg == 0x14 else 1, value)
    assert emu.smbus_base == 0x5000
    # a byte-data read of the GL520SM's chip ID at 2Dh: address, command, protocol, start
    for off, value in ((0, 0xFF), (3, 0x5B), (7, 0x00), (1, 0x20), (2, 0xFF)):
        emu._out(emu.uc, 0x5000 + off, 1, value, None)
    assert emu._in(emu.uc, 0x5000, 1, None) == 0x14  # idle, done
    assert emu._in(emu.uc, 0x5004, 1, None) == 0x20


def test_an_aladdin_v_board_has_its_ram_in_row_0_and_shadow_ram_per_16_kb() -> None:
    image = bytearray(rom(HALT))
    image[0x8000:0x8004] = struct.pack("<HH", 0x10B9, 0x1533)  # (only the M1533 named)
    emu = bios_emu.BiosEmulator(bytes(image))
    assert bytes(emu.pci_devices[(0, 0)][0:4]) == b"\xb9\x10\x41\x15" and emu.aladdin
    assert emu.chip_smbus == "m7101" and emu.m7101_key == (3, 0)

    def write(reg: int, value: int) -> None:
        emu.pci_addr = 0x80000000 | reg & 0xFC
        emu._pci_write(0xCFC + (reg & 3), 1, value)

    for reg, value in ((0x60, 0xFF), (0x61, 0x81)):  # row 0 up to 512 MB (FPM, MA table 4-5)
        write(reg, value)
    assert emu.row_aliased == 512 << 20 and emu.dram_saved is None  # (the RAM seen again)
    write(0x61, 0x00)  # MA 00 on FPM: row 0 off, nothing at address 0
    assert emu.dram_saved is not None
    for reg, value in ((0x60, 0x0F), (0x61, 0x50)):  # EDO, its last MB the 16th
        write(reg, value)
    assert emu.row_aliased == 0 and emu.dram_saved is None
    # C0000-C3FFF read from RAM, F0000-FFFFF too (all four bits), E0000-EFFFF written to it
    for reg, value in ((0x56, 0x01), (0x57, 0xF0), (0x58, 0x00), (0x59, 0x0F)):
        write(reg, value)
    assert emu.pam == [0x10, 0x01, 0x00, 0x00, 0x00, 0x22, 0x22]
    write(0x57, 0x70)  # FC000-FFFFF read from the ROM: the block reads the ROM
    assert emu.pam[0] == 0x00


def test_an_aladdin_iv_board_has_its_shadow_registers_at_4ch() -> None:
    image = bytearray(rom(HALT))
    image[0x8000:0x8008] = struct.pack("<HHHH", 0x10B9, 0x1531, 0x10B9, 0x1533)
    emu = bios_emu.BiosEmulator(bytes(image))
    assert bytes(emu.pci_devices[(0, 0)][0:4]) == b"\xb9\x10\x31\x15" and emu.aladdin
    assert (1, 0) not in emu.pci_devices  # (no AGP on the Aladdin IV)
    for reg, value in ((0x4C, 0x01), (0x4D, 0xF0), (0x4E, 0x00), (0x4F, 0x0F)):
        emu.pci_addr = 0x80000000 | reg & 0xFC
        emu._pci_write(0xCFC + (reg & 3), 1, value)
    assert emu.pam == [0x10, 0x01, 0x00, 0x00, 0x00, 0x22, 0x22]


def write_config(
    emu: bios_emu.BiosEmulator, reg: int, value: int, device: int = 0, function: int = 0
) -> None:
    emu.pci_addr = 0x80000000 | device << 11 | function << 8 | reg & 0xFC
    emu._pci_write(0xCFC + (reg & 3), 1, value)


def ali_board(host: int, size: int = 0x20000) -> bios_emu.BiosEmulator:
    """An ALi host at 0.0, an M1533 at 7.0 and an M7101 at 3.0, given by the driver."""
    devices = {
        (0, 0): bios_emu.pci_config(0x10B9, host, 0x060000),
        (3, 0): bios_emu.pci_config(0x10B9, 0x7101, 0x068000),
        (7, 0): bios_emu.pci_config(0x10B9, 0x1533, 0x060100),
    }
    # (each 64 KB of the flash filled with its number)
    image = b"".join(bytes([i]) * 0x10000 for i in range(size // 0x10000 - 1)) + rom(HALT)[-65536:]
    return bios_emu.BiosEmulator(image, devices=devices)


def test_an_aladdin_iii_or_iv_row_ends_before_its_value_and_wraps() -> None:
    for host in (0x1521, 0x1531):
        emu = ali_board(host)
        assert emu.aladdin and emu.aladdin_shadow == 0x4C
        write_config(emu, 0x61, 0x50)  # row 0 on (EDO) but 0 MB large: off
        assert emu.dram_saved is not None
        write_config(emu, 0x60, 0x40)  # 64 MB, more than the RAM: seen again above it
        assert emu.row_aliased == 64 << 20 and emu.dram_saved is None
        # a write above the RAM shows at its other addresses, until the RAM is written
        emu.uc.mem_map(2 * emu.ram_top, 0x1000)
        emu._alias_write(emu.uc, 0, emu.ram_top + 0x10, 2, 0x55AA, None)
        emu._open_bus_read(emu.uc, 0, 2 * emu.ram_top + 0x10, 2, 0, None)
        assert memory(emu, 2 * emu.ram_top + 0x10, 2) == b"\xaa\x55"
        emu._row_write(emu.uc, 0, 0x10, 1, 0, emu.hook_generation["row_hook"])
        assert emu.alias_writes == {0x11: 0x55}
        write_config(emu, 0x60, emu.ram_top >> 20)  # as large as the RAM
        assert emu.row_aliased == 0 and not emu.alias_writes


def test_ali_hosts_open_their_smram_to_post() -> None:
    emu = ali_board(0x1531)
    write_config(emu, 0x48, 0x07)  # on, open, at A0000-BFFFF
    assert emu.smram_open and not emu.smram_at_d000
    write_config(emu, 0x48, 0x03)  # its half at B0000 seen at D0000
    assert emu.smram_at_d000 and emu.smram_d000_pending and not emu.smram_open
    write_config(emu, 0x48, 0x01)  # SMM only
    assert not emu.smram_at_d000 and not emu.smram_open
    emu = ali_board(0x1621)
    write_config(emu, 0x83, 0xD0)  # read, write, open to code outside SMM
    assert emu.smram_open
    write_config(emu, 0x83, 0xC0)
    assert not emu.smram_open


def test_an_aladdin_v_host_has_two_clock_plls_and_its_smram_control_in_55h() -> None:
    emu = ali_board(0x1541)
    host = emu.pci_devices[(0, 0)]
    for reg in (0xF5, 0xF6):  # what v72en2d's POST looks for: ahead from some stage on, then not
        seen = []
        for stage in range(0x40):
            write_config(emu, reg, stage)
            assert host[reg] & 0x7F == stage
            seen.append(host[reg] >> 7)
        first = seen.index(1)
        last = seen.index(0, first) - 1
        assert first > 0 and last - first >= 8 and not any(seen[last + 1 :])
    write_config(emu, 0x55, 0x07)  # SMRAM open at A0000-BFFFF
    assert emu.smram_open and not emu.smram_at_d000
    write_config(emu, 0x55, 0x03)  # SMRAM open, its half at B0000 seen at D0000
    assert emu.smram_at_d000
    write_config(emu, 0x55, 0x01)
    assert not emu.smram_at_d000 and not emu.smram_open


def test_a_slice_that_ends_after_a_mov_with_f4_in_it_is_no_hlt() -> None:
    code = DS0 + b"\xfa\xb0\x5a" + b"\x8a\xf4" * 1000 + store_al(OUT) + HALT  # (mov dh,ah)
    emu = bios_emu.BiosEmulator(rom(code))
    emu.timer_slice = 100
    emu.run(0xF000, 0xFFF0)
    assert emu.stopped_reason == "halted" and memory(emu, OUT) == b"\x5a"


def test_a_sis_630_opens_its_smram_at_a0000_only() -> None:
    devices = {(0, 0): bios_emu.pci_config(0x1039, 0x0630, 0x060000)}
    emu = bios_emu.BiosEmulator(rom(HALT), devices=devices)
    emu.uc.mem_write(0xA8000, b"video")
    emu.uc.mem_write(0xB8000, b"text")
    write_config(emu, 0x6A, 0xC0)  # at A0000-AFFFF, closed
    assert not emu.smram_open
    write_config(emu, 0x6A, 0xD0)  # open to code outside SMM
    assert emu.smram_open and emu.smram_pending
    emu._swap_smram()
    assert memory(emu, 0xA8000, 5) == bytes(5) and memory(emu, 0xB8000, 4) == b"text"
    emu._swap_smram()
    assert memory(emu, 0xA8000, 5) == b"video"


def test_acers_p54c_boards_open_their_smram_with_4fh() -> None:
    image = bytearray(rom(HALT))
    image[0x8000 : 0x8000 + len(bios_emu.ALI_P54C)] = bios_emu.ALI_P54C
    emu = bios_emu.BiosEmulator(bytes(image))
    write_config(emu, 0x4F, 0x05)
    assert not emu.smram_open
    write_config(emu, 0x4F, 0x07)
    assert emu.smram_open and not emu.smram_at_d000
    write_config(emu, 0x4F, 0x05)
    assert not emu.smram_open


# mov ax,mode ; int 10h
def set_mode(mode: int) -> bytes:
    return b"\xb8" + struct.pack("<H", mode) + b"\xcd\x10"


def test_an_smm_handler_copied_in_a_graphics_mode_stays_out_of_the_picture() -> None:
    # mode 12h, 6Ah of a SiS 630 to D0h, a byte to A800:0000, 6Ah to C0h, another to A800:0001
    out6a = b"\x66\xb8\x68\x00\x00\x80\xba\xf8\x0c\x66\xef\xb2\xfe\xb0%c\xee"
    code = set_mode(0x12) + out6a % 0xD0 + b"\xb9\x00\xa8\x8e\xc1\x26\xc6\x06\x00\x00\xf4"
    code += out6a % 0xC0 + b"\x26\xc6\x06\x01\x00\xff" + HALT
    devices = {(0, 0): bios_emu.pci_config(0x1039, 0x0630, 0x060000)}
    emu = bios_emu.BiosEmulator(rom(code), devices=devices)
    emu.run(0xF000, 0xFFF0)
    assert emu.stopped_reason == "halted"
    assert all(plane[0x8000:0x8002] == b"\x00\xff" for plane in emu.vga_planes)
    assert emu.smram_hidden[0x8000] == 0xF4 and memory(emu, 0xA8000, 2) == b"\x00\xff"


def test_an_smm_handler_behind_a_via_host_stays_out_of_the_picture() -> None:
    # dx34r111: 63h bits 1-0 = 01 open the SMRAM for the copy to A8000, in mode 12h
    devices = {(0, 0): bios_emu.pci_config(0x1106, 0x0691, 0x060000)}
    emu = bios_emu.BiosEmulator(rom(set_mode(0x12) + HALT), devices=devices)
    emu.run(0xF000, 0xFFF0)
    for value, seen in ((0x01, 0x00), (0x00, 0xF4)):
        write_config(emu, 0x63, value)
        assert emu.smram_pending
        emu.smram_pending = False  # (the swap itself is done between two runs)
        emu._vga_write(emu.uc, 0, 0xA8000, 1, 0xF4, None)
        assert all(plane[0x8000] == seen for plane in emu.vga_planes)


def test_a_mode_set_clears_the_whole_graphics_memory() -> None:
    # ec41e0's POST keeps its text behind the picture, at AA6A8 (bit 7 of the mode: not cleared)
    for mode, left in ((0x12, 0), (0x92, 0x5A)):
        emu = bios_emu.BiosEmulator(rom(set_mode(mode) + HALT))
        emu.uc.mem_write(0xAA6A8, b"\x5a")
        emu.run(0xF000, 0xFFF0)
        assert memory(emu, 0xAA6A8)[0] == left


def glyph(emu: bios_emu.BiosEmulator, c: int, bright: bool = False) -> bytes:
    screen = emu.screen()
    font = screen.bright_font if bright else screen.font
    assert font is not None
    return font[c * 16 : c * 16 + 16]


def test_characters_loaded_into_the_font_plane_join_the_roms_font() -> None:
    # AMI's logo: sequencer 2 = 4 (plane 2 alone), FFh to a line of character 80h, 0 to 81h's
    code = b"\xba\xc4\x03\xb8\x02\x04\xef\xb9\x00\xa0\x8e\xc1\x26\xc6\x06\x03\x10\xff"
    code += b"\x26\xc6\x06\x20\x10\x00\xb8\x02\x03\xef"
    rom_font = bios_emu.FONTS[16]
    emu = bios_emu.BiosEmulator(rom(set_mode(3) + code + HALT))
    emu.run(0xF000, 0xFFF0)
    assert glyph(emu, 0x80) == b"\0\0\0\xff" + bytes(12)
    assert glyph(emu, 0x81) == bytes(16)  # (loaded empty: not the ROM's)
    assert glyph(emu, 0x41) == rom_font[0x410:0x420]
    emu = bios_emu.BiosEmulator(rom(set_mode(3) + code + set_mode(3) + HALT))
    emu.run(0xF000, 0xFFF0)
    assert emu.screen().font == rom_font


def test_int_10h_loads_a_font_and_selects_the_one_of_the_bright_characters() -> None:
    # AX=1100h, BH=16 lines, BL=1 (block), CX=1, DX=80h, ES:BP=F000:E05B (Gateway's POST)
    load = b"\xb9\x00\xf0\x8e\xc1\xbd\x5b\xe0\xb8\x00\x11\xbb\x01\x10\xb9\x01\x00\xba\x80\x00"
    select = b"\xb8\x03\x11\xb3\x04\xcd\x10"  # AX=1103h, BL=4: block 1 for attribute bit 3
    image = rom(set_mode(3) + load + b"\xcd\x10" + select + HALT)
    emu = bios_emu.BiosEmulator(image)
    emu.run(0xF000, 0xFFF0)
    assert glyph(emu, 0x80, bright=True) == memory(emu, 0xFE05B, 16)
    assert glyph(emu, 0x80) == bios_emu.FONTS[16][0x800:0x810]
    assert glyph(emu, 0x41, bright=True) == bios_emu.FONTS[16][0x410:0x420]


def test_smram_at_d0000_is_the_half_hidden_at_b0000() -> None:
    # mov eax,80000048h ; mov dx,0CF8h ; out dx,eax ; mov dl,0FCh, then 3 and 1 to 48h with a
    # byte written to D000:0000 while it is open, read back while it is closed and open again
    out48 = b"\xb0%c\xee"
    code = b"\x66\xb8\x48\x00\x00\x80\xba\xf8\x0c\x66\xef\xb2\xfc" + b"\xb9\x00\xd0\x8e\xc1"
    code += out48 % 3 + b"\x26\xc6\x06\x00\x00\x5a" + out48 % 1
    code += b"\x26\xa0\x00\x00\x31\xdb\x8e\xdb" + store_al(OUT) + out48 % 3
    code += b"\x26\xa0\x00\x00" + store_al(OUT + 1) + HALT
    devices = {(0, 0): bios_emu.pci_config(0x10B9, 0x1531, 0x060000)}
    emu = bios_emu.BiosEmulator(rom(code), devices=devices)
    emu.run(0xF000, 0xFFF0)
    assert memory(emu, OUT, 2)[1:] == b"\x5a" != memory(emu, OUT, 1)


def banks(emu: bios_emu.BiosEmulator) -> tuple[int, int]:
    """The 64 KB of the flash seen at E0000 and F0000 (the last has code in it: 3)."""
    e000, f000 = emu.rom_view[0x20000], emu.rom_view[0x30000]
    top = emu.acc_rom[0x30000:]
    return e000, 3 if emu.rom_view[0x30000:] == top else f000


def test_a_256_kb_flash_shows_other_banks() -> None:
    emu = ali_board(0x1531, 0x40000)
    assert banks(emu) == (2, 3)
    for value, bank in ((1, 1), (2, 0), (3, 0), (0, 2)):  # M1533 6Dh: BIOSA17/A16 for E0000
        write_config(emu, 0x6D, value, device=7)
        assert banks(emu) == (bank, 3)
    write_config(emu, 0xC2, 0x08, device=3)  # the M7101's GPO 19
    assert banks(emu) == (2, 3)  # (not wired to the flash on other boards)
    emu.acer_flash = True
    write_config(emu, 0xC2, 0x08, device=3)
    assert banks(emu) == (0, 1)
    write_config(emu, 0xC2, 0x00, device=3)
    assert banks(emu) == (2, 3)
    for value, shown in ((0x40, (0, 1)), (0x00, (2, 3))):  # GP16 of an SMSC Super I/O
        emu._out(emu.uc, 0xEA, 1, 0x01, None)
        emu._out(emu.uc, 0xEB, 1, value, None)
        assert banks(emu) == shown


def test_a_piix4s_gpo_0_turns_acers_flash_over() -> None:
    devices = {
        (0, 0): bios_emu.pci_config(0x8086, 0x7190, 0x060000),
        (7, 0): bios_emu.pci_config(0x8086, 0x7110, 0x060100),
        (7, 3): bios_emu.pci_config(0x8086, 0x7113, 0x068000),
    }
    image = b"".join(bytes([i]) * 0x10000 for i in range(3)) + rom(HALT)[-65536:]
    emu = bios_emu.BiosEmulator(image, devices=devices)
    emu.acer_flash = True
    for reg, value in ((0x40, 0x01), (0x41, 0x04)):  # its power management I/O at 400h
        write_config(emu, reg, value, device=7, function=3)
    for value, shown in ((0xFE, (0, 1)), (0xFF, (2, 3))):
        emu._out(emu.uc, 0x434, 1, value, None)
        assert banks(emu) == shown


def smm_board(
    second_cpu: bool = False, wait: bytes = bios_emu.ACER_SMI_WAIT
) -> bios_emu.BiosEmulator:
    """A POST that moves SMBASE from 30000h to 40000h with an SMI through the local APIC, as Acer's
    does, then calls the handler there through port B2h."""
    move = bytes.fromhex("662EC706F8FE00000400")  # mov dword cs:[FEF8h],40000h (SMBASE)
    move += b"\xc6\x06" + wait[3:4] + b"\x04\x5a\x0f\xaa"  # mov byte [4B2h],5Ah ; rsm
    serve = b"\xe4\xb2" + store_al(OUT)  # in al,B2h ; mov [OUT],al
    serve += bytes.fromhex("662EC706D4FF341200000FAA")  # mov dword cs:[FFD4h],1234h (ECX) ; rsm
    code = DS0 + bytes.fromhex("66BB0003E0FE")  # mov ebx,FEE00300h
    # mov dword [ebx+10h],01000000h or 0: the processor it goes to
    code += bytes.fromhex("6766C74310000000") + bytes([second_cpu])
    code += bytes.fromhex("66B800020000 67668903 6A401F")  # mov eax,200h ; mov [ebx],eax ; DS = 40h
    code += wait + bytes.fromhex("B057E6B2")  # ... ; mov al,57h ; out B2h,al
    code += DS0 + b"\x89\x0e" + struct.pack("<H", OUT + 1) + HALT  # mov [OUT+1],cx
    emu = bios_emu.BiosEmulator(rom(code))
    emu.uc.mem_write(0x38000, move)
    emu.uc.mem_write(0x48000, serve)
    emu.max_instructions = 100_000
    emu.run(0xF000, 0xFFF0)
    return emu


def test_an_smi_runs_the_handler_until_rsm_and_can_move_smbase() -> None:
    emu = smm_board()
    assert emu.smm and emu.smbase == 0x40000 and emu.smm_outside is None
    assert memory(emu, OUT, 3) == b"\x57\x34\x12"  # (the command, ECX as the handler left it)


def test_a_pentium_4s_smi_tells_its_revision_and_port_and_can_end_a_wait() -> None:
    first = b"\x66\x2e\xa1\xfc\xfe\x66\xa3" + struct.pack("<H", OUT)  # mov eax,cs:[FEFCh] ; mov ..
    first += bytes.fromhex("662E8126F4FFFBFFFFFF0FAA")  # and dword cs:[FFF4h],-5 (PF) ; rsm
    code = DS0 + bytes.fromhex("66BE1003E0FE67C70600006766C70600000000")  # mov esi,FEE00310h ; ..
    code += bytes.fromhex("66BE0003E0FE66BA0002000038C0")  # mov esi,FEE00300h ; mov edx,200h ; PF
    code += bios_emu.PHOENIX_SMI_WAIT + HALT
    emu = bios_emu.BiosEmulator(rom(code))
    emu.cpu_p4_signature = True
    emu.uc.mem_write(0x38000, first)
    emu.max_instructions = 100_000
    emu.run(0xF000, 0xFFF0)
    assert emu.stopped_reason == "halted" and memory(emu, OUT, 4) == b"\x04\x00\x03\x00"
    emu._software_smi(0xB2, 0x57)
    assert emu.smi_io == 0xB2 << 16 | 1 << 1 | 1  # (one byte)


def test_a_handler_with_its_stack_in_the_smram_can_call_the_bios() -> None:
    post = DS0 + bytes.fromhex("B057E6B2") + HALT  # mov al,57h ; out B2h,al
    handler = bytes.fromhex("B800A08ED0BC00FC")  # mov ax,A000h ; mov ss,ax ; mov sp,FC00h
    handler += b"\x9a" + struct.pack("<HH", CODE_AT + len(post), 0xF000)  # call far (a RETF)
    handler += b"\xc6\x06" + struct.pack("<H", OUT) + b"\x5a\x0f\xaa"  # mov byte [OUT],5Ah ; rsm
    emu = bios_emu.BiosEmulator(rom(post + b"\xcb"))
    emu.smm = True
    emu.uc.mem_write(0x38000, handler)
    emu.max_instructions = 100_000
    emu.run(0xF000, 0xFFF0)
    assert emu.stopped_reason == "halted" and memory(emu, OUT) == b"\x5a"
    assert emu.vga_read_hook is not None  # (back after RSM: a read loads the VGA's latches)


def test_an_smi_to_a_second_processor_does_not_happen() -> None:
    emu = smm_board(second_cpu=True)
    assert not emu.smm and emu.smbase == 0x30000 and memory(emu, 0x4B2) != b"\x5a"


def test_a_software_smi_is_noted_in_the_chipsets_status() -> None:
    emu = piix4_board(rom(HALT), 7)
    emu.smm = True
    emu._out(emu.uc, 0xB2, 1, 0x57, None)
    assert emu.smi_pending and emu._in(emu.uc, 0x418, 1, None) == 0x20
    emu._out(emu.uc, 0x418, 1, 0x20, None)  # (cleared by writing it)
    assert emu._in(emu.uc, 0x418, 1, None) == 0


def test_a_via_host_and_a_450nx_open_their_smram() -> None:
    via = {(0, 0): bios_emu.pci_config(0x1106, 0x0691, 0x060000)}
    nx = {(16, 0): bios_emu.pci_config(0x8086, 0x84CA, 0x060000)}
    for devices, device, reg, opened, closed in ((via, 0, 0x63, 1, 0), (nx, 16, 0x6F, 0x84, 0x80)):
        emu = bios_emu.BiosEmulator(rom(HALT), devices=devices)
        write_config(emu, reg, opened, device=device)
        assert emu.smram_open and emu.smram_pending
        write_config(emu, reg, closed, device=device)
        assert not emu.smram_open and not emu.smram_pending


def test_a_sis_530_and_630_tell_a_16_mb_dimm_by_its_address_lines() -> None:
    def word(at: int) -> bytes:  # mov edi,<at> ; mov dword [edi],A55A55AAh
        return b"\x66\xbf" + struct.pack("<I", at) + bytes.fromhex("6766C707AA555AA5")

    def look(host: int, kind: int, there: int, at: int, back: int) -> bytes:
        code = DS0 + b"\x66\xc7\x06" + struct.pack("<HI", 0, 0x11111111) + word(at)
        code += b"\x66\xa1" + struct.pack("<H", back) + b"\x66\xa3" + struct.pack("<H", OUT) + HALT
        emu = bios_emu.BiosEmulator(
            rom(code), devices={(0, 0): bios_emu.pci_config(0x1039, host, 0x060000)}
        )
        emu.sis_dimm()
        write_config(emu, 0x60, kind)
        write_config(emu, 0x63, there)
        emu.run(0xF000, 0xFFF0)
        return memory(emu, OUT, 4)

    seen, plain = b"\xaa\x55\x5a\xa5", b"\x11" * 4
    for host, kind, used, unused in ((0x5597, 0x0B, 13, 14), (0x0630, 0x2F, 23, 24)):
        assert look(host, kind, 1, 1 << unused, 0) == seen
        assert look(host, kind, 1, 1 << used, 0) == plain
        assert look(host, 0x04, 1, 1 << unused, 0) == plain  # (its own type: no longer)
        assert look(host, kind, 2, 1 << used, 0) == b"\xff" * 4  # (nothing in the other banks)
    assert look(0x0630, 0x24, 1, 0x2000, 0x2000) == b"\xff" * 4  # (one side only)
    assert look(0x0630, 0x04, 1, 0x2000, 0x2000) == seen


def piix4_board(image: bytes, device: int) -> bios_emu.BiosEmulator:
    """A PIIX4 with its power management I/O space at 400h."""
    devices = {
        (0, 0): bios_emu.pci_config(0x8086, 0x7190, 0x060000),
        (device, 0): bios_emu.pci_config(0x8086, 0x7110, 0x060100),
        (device, 3): bios_emu.pci_config(0x8086, 0x7113, 0x068000),
    }
    emu = bios_emu.BiosEmulator(image, devices=devices)
    for reg, value in ((0x40, 0x01), (0x41, 0x04)):
        write_config(emu, reg, value, device=device, function=3)
    return emu


def test_a_piix4_is_found_at_device_2_as_well() -> None:
    emu = piix4_board(rom(HALT), 2)
    assert emu._in(emu.uc, 0x430, 1, None) == 0x02  # its inputs
    emu.piix4_gpi |= 0x08
    assert emu._in(emu.uc, 0x430, 1, None) == 0x0A
    write_config(emu, 0x90, 0x01, device=2, function=3)
    write_config(emu, 0x91, 0x08, device=2, function=3)
    assert emu.smbus_base == 0x800


def test_a_piix4s_gpo_24_and_26_choose_the_bank_of_acers_512_kb_flash() -> None:
    emu = piix4_board(b"".join(bytes([i]) * 0x10000 for i in range(7)) + rom(HALT), 7)
    emu._out(emu.uc, 0x437, 1, 0x7B, None)
    assert banks(emu) == (6, 0xFF)  # (not wired to the flash on other boards)
    emu.acer_flash_512 = True
    for value, shown in ((0x7B, (4, 5)), (0x7E, (2, 3)), (0x7A, (0, 1)), (0x7F, (6, 0xFF))):
        emu._out(emu.uc, 0x437, 1, value, None)
        assert banks(emu) == shown


def test_registers_written_are_noted_where_no_device_answers() -> None:
    emu = bios_emu.BiosEmulator(rom(HALT))
    assert not emu.pci_devices
    write_config(emu, 0x6D, 1, device=7)
    write_config(emu, 0x44, 1, device=7)
    write_config(emu, 0x60, 1)
    assert emu.pci_written == {(7, 0): {0x6D, 0x44}, (0, 0): {0x60}}


def test_an_ich2_input_that_is_high_sets_its_gpe1_status_again() -> None:
    devices = {(31, 0): bios_emu.pci_config(0x8086, 0x2440, 0x060100)}
    emu = bios_emu.BiosEmulator(rom(HALT), devices=devices)
    for reg, value in ((0x40, 0x01), (0x41, 0x04)):
        write_config(emu, reg, value, device=31)
    emu._out(emu.uc, 0x42D, 1, 0xFF, None)
    assert emu._in(emu.uc, 0x42D, 1, None) == 0x00
    emu.ich_gpe1_inputs = 0x100  # GPIO 8, Acer's recovery jumper open
    emu._out(emu.uc, 0x42D, 1, 0xFF, None)
    assert emu._in(emu.uc, 0x42D, 1, None) == 0x01


def sis_board(size: int = 0x20000) -> bios_emu.BiosEmulator:
    """A SiS 5597 with its ISA bridge, whose power management I/O space is at F000h."""
    devices = {
        (0, 0): bios_emu.pci_config(0x1039, 0x5597, 0x060000),
        (1, 0): bios_emu.pci_config(0x1039, 0x0008, 0x060100),
    }
    image = b"".join(bytes([i]) * 0x10000 for i in range(size // 0x10000 - 1)) + rom(HALT)[-65536:]
    emu = bios_emu.BiosEmulator(image, devices=devices)
    write_config(emu, 0x91, 0xF0, device=1)
    return emu


def test_a_sis_5597_keeps_its_shadow_ram_when_59h_to_5fh_are_written() -> None:
    emu = sis_board()
    write_config(emu, 0x5C, 0x40)  # (on an Intel host a reserved bit of a PAM register)
    write_config(emu, 0x76, 0x80)  # F0000-FFFFF read from RAM
    assert emu.pam_valid and emu.pam[0] == 0x10


def test_a_256_kb_flash_is_seen_twice_behind_a_sis_south_bridge() -> None:
    emu = sis_board(0x40000)
    assert bytes(emu.uc.mem_read(0xFFF90000, 2)) == b"\x01\x01"
    assert emu.uc.mem_read(0xFFFD0000, 2) == emu.uc.mem_read(0xFFF90000, 2)


def test_a_sis_5595s_general_purpose_inputs_read_as_wired() -> None:
    emu = sis_board()
    emu._out(emu.uc, 0xF01D, 1, 0x02, None)
    assert emu._in(emu.uc, 0xF01D, 1, None) == 0x02
    emu.sis_gpi_inputs = 0x10  # GPI12, Acer's setup switch open
    assert emu._in(emu.uc, 0xF01D, 1, None) == 0x12


def test_a_sis_630_has_a_shadow_bit_per_16_kb_and_its_smbus_in_the_acpi_space() -> None:
    devices = {
        (0, 0): bios_emu.pci_config(0x1039, 0x0630, 0x060000),
        (1, 0): bios_emu.pci_config(0x1039, 0x0008, 0x060100),
    }
    emu = bios_emu.BiosEmulator(rom(HALT), devices=devices)
    for reg, value in ((0x70, 0x03), (0x71, 0x10), (0x72, 0x02), (0x73, 0x10)):
        write_config(emu, reg, value)  # C0000 read only, C4000 and F0000 read and written
    assert bytes(emu.pam) == b"\x30\x31\x00\x00\x00\x00\x00"
    assert emu._in(emu.uc, 0xF082, 1, None) == 0xFF
    write_config(emu, 0x75, 0xF0, device=1)
    assert emu._in(emu.uc, 0xF082, 1, None) == 0x00  # the SMBus host is not busy
    for port, value in ((0xF084, 0xD3), (0xF087, 0x07), (0xF083, 0x15)):
        emu._out(emu.uc, port, 1, value, None)
    assert emu._in(emu.uc, 0xF080, 1, None) & 0x08  # done


def test_vbe_mode_information_names_the_window_segment() -> None:
    code = b"\x31\xc0\x8e\xc0\xbf" + struct.pack("<H", OUT)  # xor ax,ax ; mov es,ax ; mov di,OUT
    code += b"\xb9\x01\x01\xb8\x01\x4f\xcd\x10" + HALT  # mov cx,101h ; mov ax,4F01h ; int 10h
    emu = bios_emu.BiosEmulator(rom(code))
    emu.vbe_info = True
    emu.run(0xF000, 0xFFF0)
    info = memory(emu, OUT, 28)
    assert info[2] & 5 == 5 and info[8:10] == b"\x00\xa0"  # window A: there, writable, A000h
    assert struct.unpack("<HHH", info[16:22]) == (640, 640, 480) and info[25] == 8
    assert emu.uc.reg_read(unicorn.x86_const.UC_X86_REG_AX) == 0x004F


def test_an_aladdin_pro_ii_board_has_its_shadow_ram_in_84h() -> None:
    image = bytearray(rom(HALT))
    image[0x8000:0x8008] = struct.pack("<HHHH", 0x10B9, 0x1621, 0x10B9, 0x1533)
    emu = bios_emu.BiosEmulator(bytes(image))
    assert bytes(emu.pci_devices[(0, 0)][0:4]) == b"\xb9\x10\x21\x16" and emu.aladdin_pro
    assert bytes(emu.pci_devices[(1, 0)][0:4]) == b"\xb9\x10\x47\x52"
    # C0000-C3FFF read (bit 4), E8000-EBFFF write (bit 25), F0000-FFFFF read and write
    emu.pci_addr = 0x80000084
    emu._pci_write(0xCFC, 4, 1 << 4 | 1 << 25 | 3 << 28)
    assert emu.pam == [0x30, 0x01, 0x00, 0x00, 0x00, 0x00, 0x02]


def test_a_sis_648_host_holds_the_top_of_memory_in_8eh() -> None:
    image = bytearray(rom(HALT))  # (a SiS 648 and 963 named beside a VT82C686)
    image[0x8000:0x800C] = struct.pack("<HHHHHH", 0x1039, 0x0648, 0x1039, 0x0963, 0x1106, 0x0686)
    emu = bios_emu.BiosEmulator(bytes(image), ram_mb=64)
    assert bytes(emu.pci_devices[(0, 0)][0:4]) == b"\x39\x10\x48\x06"
    assert bytes(emu.pci_devices[(0, 0)][0x8E:0x90]) == b"\x00\x04"  # 64 MB x 16


def test_an_smbus_host_set_inside_the_686s_default_pm_window_answers() -> None:
    image = bytearray(rom(HALT))
    image[0x8000:0x8004] = struct.pack("<HH", 0x1106, 0x0686)  # (a VT82C686's ID)
    emu = bios_emu.BiosEmulator(bytes(image))
    assert emu.via_pm_base == 0x5000  # (where the chip leaves its PM I/O)
    emu.pci_addr = 0x80000000 | 7 << 11 | 3 << 8 | 0x90
    emu._pci_write(0xCFC, 2, 0x5001)  # the SMBus base, 5000h (s26r26)
    emu._smbus_write(4, 0x5B)  # a byte-data read of the GL520SM's ID at 2Dh
    emu._smbus_write(3, 0x00)
    emu._smbus_write(2, 0x48)
    assert emu._in(emu.uc, 0x5005, 1, None) == 0x20  # the host's data, not a PM register


def test_the_pm_smbus_host_reaches_the_monitor() -> None:
    # the VIA/AMD host at PM I/O +E0h: the GL520SM at 2Dh written (fan divisors 2, 2 in 0Fh),
    # then its fan word at 07h read (+E6h, +E7h): 4528 and 3000 RPM
    emu = bios_emu.BiosEmulator(rom(HALT))
    for off, value in ((0xE4, 0x5A), (0xE8, 0x0F), (0xE6, 0x50), (0xE2, 0x0A)):
        emu._via_smbus(off, value)
    for off, value in ((0xE4, 0x5B), (0xE8, 0x07), (0xE2, 0x0B)):
        emu._via_smbus(off, value)
    fan1, fan2 = emu._via_smbus(0xE6), emu._via_smbus(0xE7)
    assert (round(480_000 / (fan1 * 2)), round(480_000 / (fan2 * 2))) == (4528, 3000)


def test_a_winbond_monitor_on_the_smbus() -> None:
    emu = bios_emu.BiosEmulator(rom(HALT))

    def read(address: int, command: int) -> int:
        for reg, value in ((0, 0xFF), (4, address << 1 | 1), (3, command), (2, 0x48)):
            emu._smbus_write(reg, value)
        return emu.smbus[5]

    # at 2Ch: Vcore and the temperature as at 295h, the vendor ID's high byte (bank 80h);
    # at 2Dh the GL520SM's ID below 20h and the same Winbond registers from 20h on
    assert [read(0x2C, r) for r in (0x20, 0x27, 0x4F)] == [0x64, 38, 0x5C]
    assert [read(0x2D, r) for r in (0x00, 0x20)] == [0x20, 0x64]


def test_a_post_polling_a_cmos_register_nothing_changes_stops() -> None:
    # mov al,7Eh ; out 70h,al ; in al,71h ; jmp to the start: nothing here sets 7Eh
    emu = bios_emu.BiosEmulator(rom(b"\xb0\x7e\xe6\x70\xe4\x71\xeb\xf8"), max_instructions=10**8)
    emu.run(0xF000, 0xFFF0)
    assert emu.stopped_reason == "polling CMOS register 7Eh"


def test_the_smbus_start_bit_reads_0() -> None:
    emu = bios_emu.BiosEmulator(rom(HALT))
    emu.smbus_base = 0x540
    emu._smbus_write(2, 0x48)  # start a byte-data read
    assert emu._in(emu.uc, 0x542, 1, None) == 0x08


def test_a_word_written_to_the_clock_generator_reads_back() -> None:
    emu = bios_emu.BiosEmulator(rom(HALT))

    def transfer(address: int, data: tuple[int, int] = (0, 0)) -> tuple[int, int]:
        emu._smbus_write(0, 0xFF)
        emu._smbus_write(4, address)
        emu._smbus_write(3, 0x9F)
        emu._smbus_write(5, data[0])
        emu._smbus_write(6, data[1])
        emu._smbus_write(2, 0x4C)  # word data
        return emu.smbus[5], emu.smbus[6]

    assert transfer(0xD3) == (0, 0)
    transfer(0xD2, (0x00, 0x24))
    assert transfer(0xD3) == (0x00, 0x24)


def test_a_clock_set_with_bit_6_reports_bit_5_after_the_reset() -> None:
    emu = bios_emu.BiosEmulator(rom(HALT))
    clock = emu.smbus_devices[0x69] = bytearray(256)
    clock[0x0A], clock[0x0B] = 0x08, 0x48  # (845d33: 0Ah 08h, then the word with 48h)
    emu._cpu_reset()
    assert (clock[0x0A], clock[0x0B]) == (0x08, 0x68)


def test_a_chosen_processor_signature_is_in_edx_at_reset_and_answers_cpuid_1() -> None:
    from unicorn.x86_const import UC_X86_REG_EAX, UC_X86_REG_EDX, UC_X86_REG_ESI

    # mov esi,edx ; mov eax,1 ; cpuid ; hlt
    code = b"\x66\x89\xd6" + b"\x66\xb8\x01\x00\x00\x00" + b"\x0f\xa2" + HALT
    emu = bios_emu.BiosEmulator(rom(code))
    emu.reset_edx = 0x0651
    emu.run(0xF000, 0xFFF0)
    assert emu.uc.reg_read(UC_X86_REG_ESI) & 0xFFFFFFFF == 0x0651
    assert emu.uc.reg_read(UC_X86_REG_EAX) & 0xFFFFFFFF == 0x0651
    assert emu.uc.reg_read(UC_X86_REG_EDX) & 0x00800000  # (MMX: a Pentium II)


@pytest.mark.parametrize(
    "out, body, writes",
    [
        (b"\xe6\xe0", b"\xeb\x00", 1),
        (b"\xe6\xe0", b"\x90\x90", 0x1000),
        (b"\xba\xe0\x00\xee", b"\xeb\x00" * 4, 1),  # (mov dx,0E0h ; out dx,al: 11 bytes)
    ],
)
def test_a_bare_delay_port_loop_ends_after_one_pass(
    monkeypatch: pytest.MonkeyPatch, out: bytes, body: bytes, writes: int
) -> None:
    # mov cx,1000h ; out E0h,al ; jmp $+2s (or two nops: not a bare delay) ; loop ; hlt
    seen = []
    original = bios_emu.BiosEmulator._end_delay_loop

    def counted(self: bios_emu.BiosEmulator, uc: object) -> None:
        seen.append(1)
        original(self, uc)  # type: ignore[arg-type]

    monkeypatch.setattr(bios_emu.BiosEmulator, "_end_delay_loop", counted)
    back = -(len(out) - (3 if len(out) > 2 else 0) + len(body) + 2)  # (to the out)
    code = b"\xb9\x00\x10" + out + body + b"\xe2" + struct.pack("b", back) + HALT
    emu = bios_emu.BiosEmulator(rom(code))
    emu.run(0xF000, 0xFFF0)
    assert len(seen) == writes


def test_an_smbus_block_read_into_the_32_byte_buffer_ends_with_intr() -> None:
    emu = bios_emu.BiosEmulator(rom(HALT))
    emu.smbus_base = 0x400
    emu.smbus_devices[0x69] = bytearray([3, 0x11, 0x22, 0x33]) + bytearray(252)
    emu._smbus_write(0x0D, 0x02)  # E32B
    emu._smbus_write(4, 0xD3)  # a block read of the clock generator at 69h
    emu._smbus_write(2, 0x54)
    emu.smbus_busy = 0
    assert emu._in(emu.uc, 0x400, 1, None) & 0x82 == 0x02  # INTR, no BYTE_DONE
    assert emu._in(emu.uc, 0x405, 1, None) == 3
    emu._in(emu.uc, 0x402, 1, None)  # (resets the buffer pointer)
    assert [emu._in(emu.uc, 0x407, 1, None) for _ in range(3)] == [0x11, 0x22, 0x33]


@pytest.mark.parametrize("reads, stops", [(1000, True), (50, False)])
def test_a_post_beeping_for_ever_stops(reads: int, stops: bool) -> None:
    # mov al,3 ; out 61h,al (speaker on) ; mov cx,reads ; in al,61h ; loop (the in) ;
    # mov al,0 ; out 61h,al ; jmp to the start. Short ones are key clicks: no beeps
    code = b"\xb0\x03\xe6\x61\xb9" + struct.pack("<H", reads) + b"\xe4\x61\xe2\xfc"
    code += b"\xb0\x00\xe6\x61\xeb\xef"
    emu = bios_emu.BiosEmulator(rom(code), max_instructions=20_000_000)
    emu.run(0xF000, 0xFFF0)
    if stops:
        assert emu.stopped_reason == "beeping without end (a POST error)"
        assert emu.beeps == bios_emu.BEEPS + 1
    else:
        assert emu.stopped_reason == "instruction limit reached" and emu.beeps == 0


def test_register_11h_through_ech_shows_the_bios_segment_at_e0000() -> None:
    # mov al,11h ; out ECh,al ; mov al,AAh ; out EDh,al ; then read E000:E000 (the code here)
    code = DS0 + b"\xb0\x11\xe6\xec\xb0\xaa\xe6\xed"
    code += b"\xb8\x00\xe0\x8e\xd8\xa0\x00\xe0"  # mov ax,E000h ; mov ds,ax ; mov al,[E000h]
    code += b"\x31\xdb\x8e\xdb" + store_al(OUT) + HALT  # xor bx,bx ; mov ds,bx ; mov [OUT],al
    image = b"Z" * 0x10000 + rom(code)  # (128 KB: its lower half is not the code)
    emu = bios_emu.BiosEmulator(image)
    emu.run(0xF000, 0xFFF0)
    assert memory(emu, OUT) == code[:1]  # (F000:E000, the code's first byte, at E000:E000)


def test_timer_channel_2_has_counted_a_little_at_a_latch_right_after_its_count() -> None:
    # gate on ; channel 2 LSB only, mode 0 ; count FFh ; latch at once ; read
    code = b"\xe4\x61\x0c\x01\xe6\x61\xb0\x90\xe6\x43\xb0\xff\xe6\x42\xb0\x80\xe6\x43\xe4\x42"
    emu = bios_emu.BiosEmulator(rom(DS0 + code + store_al(OUT) + HALT))
    emu.run(0xF000, 0xFFF0)
    assert memory(emu, OUT)[0] < 0xFF  # (Copam PC-501's timer test wants it moving)


def test_the_tick_count_moves_for_reads_at_its_address_not_through_a_register() -> None:
    # mov ax,[46Ch] eight times, then mov si,46Ch and mov ax,[si] eight times
    direct = b"\xa1\x6c\x04" * 8 + b"\xa3" + struct.pack("<H", OUT)
    indexed = b"\xbe\x6c\x04" + b"\x8b\x04" * 8 + b"\xa3" + struct.pack("<H", OUT + 2)
    emu = bios_emu.BiosEmulator(rom(DS0 + direct + indexed + HALT))
    emu.run(0xF000, 0xFFF0)
    after_direct, after_indexed = struct.unpack("<HH", memory(emu, OUT, 4))
    assert after_direct > 0 and after_indexed == after_direct  # (a memory test sees no change)


def test_int_1ah_time_has_running_seconds() -> None:
    # mov ah,2 / int 1Ah / mov [OUT],dh, then 40 more times into [OUT+1]
    read = b"\xb4\x02\xcd\x1a"
    code = DS0 + read + b"\x88\x36" + struct.pack("<H", OUT)
    code += (read * 40) + b"\x88\x36" + struct.pack("<H", OUT + 1) + HALT
    emu = bios_emu.BiosEmulator(rom(code))
    emu.run(0xF000, 0xFFF0)
    first, later = memory(emu, OUT, 2)
    assert later != first  # (Hi-Flex POST waits for this, else its setup's date is 0)


def test_int_1ah_sets_the_date_and_time_in_cmos() -> None:
    # mov cx,1998h / mov dx,0728h / mov ah,5 / int 1Ah ; mov cx,1234h / mov dh,56h / mov ah,3
    code = b"\xb9\x98\x19\xba\x28\x07\xb4\x05\xcd\x1a"
    code += b"\xb9\x34\x12\xb6\x56\xb4\x03\xcd\x1a" + HALT
    emu = bios_emu.BiosEmulator(rom(code))
    emu.run(0xF000, 0xFFF0)
    assert (emu.cmos[0x32], emu.cmos[9], emu.cmos[8], emu.cmos[7]) == (0x19, 0x98, 0x07, 0x28)
    assert (emu.cmos[4], emu.cmos[2], emu.cmos[0]) == (0x12, 0x34, 0x56)


def test_a_count_written_to_timer_channel_0_is_where_latches_count_from() -> None:
    def count_and_latch(count: int) -> bytes:
        # out 43h,14h (mode 2, low byte) ; out 40h,count ; out 43h,0 (latch) ; in al,40h
        return b"\xb0\x14\xe6\x43\xb0" + bytes((count,)) + b"\xe6\x40\xb0\x00\xe6\x43\xe4\x40"

    code = DS0 + count_and_latch(0xFF) + store_al(OUT) + count_and_latch(0xCC) + store_al(OUT + 1)
    emu = bios_emu.BiosEmulator(rom(code + HALT))
    emu.run(0xF000, 0xFFF0)
    first, second = memory(emu, OUT, 2)
    assert abs((0xFF - first) - (0xCC - second)) < 6  # (both went down alike: AMI 1987)


def test_refresh_toggles_between_two_latches_take_their_time() -> None:
    latch = b"\xb0\x00\xe6\x43\xe4\x40\x88\xc4\xe4\x40\x86\xc4"  # latch ; AX = the count
    code = DS0 + latch + b"\xa3" + struct.pack("<H", OUT)  # mov [OUT],ax
    code += b"\xb9\xe8\x03\xe4\x61\xe2\xfc"  # mov cx,1000 / in al,61h / loop
    code += latch + b"\xa3" + struct.pack("<H", OUT + 2)
    emu = bios_emu.BiosEmulator(rom(code + HALT))
    emu.run(0xF000, 0xFFF0)
    before, after = struct.unpack("<2H", memory(emu, OUT, 4))
    # 1000 toggles of 15 us: about 18,000 counts of the 1.19 MHz clock
    assert (before - after) & 0xFFFF >= 1000 * 0x10000 // bios_emu.REFRESH_PER_TICK


def test_the_pic_reads_in_service_after_ocw3_and_ends_a_nested_timer_first() -> None:
    emu = bios_emu.BiosEmulator(rom(HALT))
    assert emu._in(emu.uc, 0x20, 1, None) == 0  # (no OCW3 yet: nothing, as before)
    emu._out(emu.uc, 0x20, 1, 0x0B, None)  # OCW3: read the in-service register
    emu.irq1_in_service = emu.irq0_in_service = emu.irq0_nested = True
    assert emu._in(emu.uc, 0x20, 1, None) == 3
    emu._out(emu.uc, 0x20, 1, 0x20, None)  # the timer's EOI inside the keyboard handler
    assert emu._in(emu.uc, 0x20, 1, None) == 2
    emu._out(emu.uc, 0x20, 1, 0x20, None)
    assert emu._in(emu.uc, 0x20, 1, None) == 0


def test_a_century_of_20_set_by_post_brings_the_clock_into_2000() -> None:
    # mov al,32h / out 70h,al / mov al,20h / out 71h,al
    code = b"\xb0\x32\xe6\x70\xb0\x20\xe6\x71" + HALT
    cmos = bytearray(128)
    cmos[9], cmos[0x32] = 0x94, 0x19
    for date, year in ((b"06/12/00", 0x00), (b"01/03/93", 0x94)):  # (a 1993 BIOS: no century)
        image = bytearray(rom(code))
        image[-11:-3] = date
        emu = bios_emu.BiosEmulator(bytes(image), cmos=bytes(cmos))
        emu.run(0xF000, 0xFFF0)
        assert (emu.cmos[0x32], emu.cmos[9]) == (0x20, year)  # (not 2094)


def test_int_1ah_windows_the_century_of_a_late_bios() -> None:
    # mov cx,1901h / mov dx,0514h / mov ah,5 / int 1Ah: a 2001 BIOS sets its own date as 19/01
    code = b"\xb9\x01\x19\xba\x14\x05\xb4\x05\xcd\x1a" + HALT
    for date, century in ((b"05/14/01", 0x20), (b"05/14/92", 0x19)):
        image = bytearray(rom(code))
        image[-11:-3] = date
        emu = bios_emu.BiosEmulator(bytes(image))
        emu.run(0xF000, 0xFFF0)
        assert (emu.cmos[0x32], emu.cmos[9]) == (century, 0x01)


def test_a_classic_ami_setup_in_the_lower_64_kb_runs_at_e000() -> None:
    # the setup entry at E000:0100, then: mov ax,B800h / mov es,ax / mov byte es:[0],'E'
    image = bytearray(0x20000)
    code = b"\x33\xc0\x8e\xd8\x8c\x16\x69\x04\x89\x26\x67\x04"
    code += b"\xb8\x00\xb8\x8e\xc0\x26\xc6\x06\x00\x00\x45" + HALT
    image[0x100 : 0x100 + len(code)] = code
    screen, _ = ami_setup.capture(bytes(image), [])
    assert screen.text().startswith("E")


def test_an_xt_8255_reads_its_switches_and_no_parity_error_at_62h() -> None:
    in_62 = b"\xe4\x62"  # in al,62h
    code = DS0 + in_62 + store_al(OUT)  # (an AT: nothing there)
    code += b"\xb0\x89\xe6\x63"  # mov al,89h ; out 63h,al: the XT's 8255 mode
    code += b"\xb0\x00\xe6\x61" + in_62 + store_al(OUT + 1)  # 61h bit 3 clear: low half
    code += b"\xb0\x08\xe6\x61" + in_62 + store_al(OUT + 2)  # set: high half
    # its CMOS at 228h/240h: mov dx,228h ; mov al,2Ch ; out dx,al ; mov dx,240h ; mov al,5Ah
    # ; out dx,al ; mov dx,228h ; mov al,10h ; out dx,al ; mov dx,240h ; in al,dx
    code += b"\xba\x28\x02\xb0\x2c\xee\xba\x40\x02\xb0\x5a\xee"
    code += b"\xba\x28\x02\xb0\x10\xee\xba\x40\x02\xec" + store_al(OUT + 3)
    emu = bios_emu.BiosEmulator(rom(code + HALT), cmos=bytes(0x10) + b"\x40" + bytes(0x6F))
    emu.run(0xF000, 0xFFF0)
    at_first, low, high, drive = memory(emu, OUT, 4)
    assert at_first == 0xFF
    assert low & 0xCF == bios_emu.XT_SWITCHES & 0x0F and not low & 0xC0
    assert high & 0xCF == bios_emu.XT_SWITCHES >> 4
    assert emu.cmos[0x2C] == 0x5A and drive == 0x40


def test_an_m6117s_registers_read_back_after_its_unlock() -> None:
    def reg(index: int, value: int) -> bytes:  # mov al,index ; out 22h,al ; mov al,v ; out 23h,al
        return b"\xb0" + bytes((index,)) + b"\xe6\x22\xb0" + bytes((value,)) + b"\xe6\x23"

    read_15 = b"\xb0\x15\xe6\x22\xe4\x23"  # mov al,15h ; out 22h,al ; in al,23h
    code = DS0 + reg(0x15, 0x50) + read_15 + store_al(OUT)  # (locked: nothing reads back)
    code += reg(0x13, 0xC5) + reg(0x15, 0x50) + read_15 + store_al(OUT + 1)
    emu = bios_emu.BiosEmulator(rom(code + HALT))
    emu.run(0xF000, 0xFFF0)
    assert memory(emu, OUT, 2) == b"\xff\x50"
    # 15h 50h: F0000-F7FFF and F8000-FFFFF read from RAM (the shadow model's F block)
    assert emu.pam[0] == 0x10 and emu.pam_valid


def test_the_m6117s_shadow_registers_drive_the_shadow_ram() -> None:
    emu = bios_emu.BiosEmulator(rom(HALT))
    for index, value in ((0x13, 0xC5), (0x14, 0x0B), (0x15, 0x2E)):
        emu._out(emu.uc, 0x22, 1, index, None)
        emu._out(emu.uc, 0x23, 1, value, None)
    # 14h 0Bh: C0000 read and write, C8000 write; 15h 2Eh: E0000 write, E8000 read and
    # write, F0000 write (F8000 neither): F0000-FFFFF takes writes, reads the ROM
    assert emu.pam == [0x20, 0x33, 0x22, 0x00, 0x00, 0x22, 0x33]


def test_a_software_dma_write_request_stores_the_floating_bus() -> None:
    # channel 3, write transfer (mode 07h), page 1, address 2000h, count 0Eh: 15 bytes
    code = b"\xe6\x0c" + b"\xb0\x07\xe6\x0b" + b"\xb0\x01\xe6\x82"  # out 0Ch / mode / page
    code += b"\xb0\x00\xe6\x06\xb0\x20\xe6\x06" + b"\xb0\x0e\xe6\x07\xb0\x00\xe6\x07"
    code += b"\xb0\x07\xe6\x09" + HALT  # request channel 3
    emu = bios_emu.BiosEmulator(rom(code))
    emu.run(0xF000, 0xFFF0)
    assert memory(emu, 0x12000, 16) == b"\xff" * 15 + b"\x00"


def test_tulips_eisa_board_shadows_f000_and_shows_its_other_flash_bank() -> None:
    emu = bios_emu.BiosEmulator(b"\xab" * 0x10000 + rom(HALT))
    first = memory(emu, 0xF0000, 1)
    emu._out(emu.uc, 0xCA1, 1, 0x08, None)  # the other 64 KB (at E0000 in this image)
    emu._apply_shadow()
    assert memory(emu, 0xF0000, 1) == b"\xab" and emu._in(emu.uc, 0xCA1, 1, None) == 0x08
    emu._out(emu.uc, 0xCA1, 1, 0x00, None)
    emu._out(emu.uc, 0xC92, 1, 0x00, None)  # reads the ROM, writes the RAM behind it
    emu._apply_shadow()
    assert memory(emu, 0xF0000, 1) == first
    emu._shadow_write(emu.uc, 0, 0xF0000, 1, 0x5E, None)
    emu._out(emu.uc, 0xC92, 1, 0x02, None)  # reads the RAM
    emu._apply_shadow()
    assert memory(emu, 0xF0000, 1) == b"\x5e"
    # its management controller's clock (EC00h bit 5) changes on every read
    reads = [emu._in(emu.uc, 0xEC00, 1, None) & 0x20 for _ in range(4)]
    assert reads == [0x20, 0, 0x20, 0]


def test_register_4_written_through_ech_edh_reads_back() -> None:
    emu = bios_emu.BiosEmulator(rom(HALT))
    emu._out(emu.uc, 0xEC, 1, 0x04, None)
    emu._out(emu.uc, 0xED, 1, 0xFD, None)  # (Dell 325SX: its memory configuration)
    emu._out(emu.uc, 0xEC, 1, 0x03, None)
    emu._out(emu.uc, 0xED, 1, 0x6C, None)
    emu._out(emu.uc, 0xEC, 1, 0x04, None)
    assert emu._in(emu.uc, 0xED, 1, None) == 0xFD


def test_an_smsc_super_ios_registers_read_back_while_it_is_open() -> None:
    emu = bios_emu.BiosEmulator(rom(HALT))
    out = lambda port, value: emu._out(emu.uc, port, 1, value, None)  # noqa: E731
    assert emu._in(emu.uc, 0x3F1, 1, None) == 0xFF  # (closed: nothing there)
    for index, value in ((0x07, 0x05), (0x30, 0x01)):
        out(0x3F0, 0x55)  # (Gateway 0AAES054 opens and closes it for every register)
        out(0x3F0, index)
        out(0x3F1, value)
        out(0x3F0, 0xAA)
    out(0x3F0, 0x55)
    out(0x3F0, 0x30)
    assert emu._in(emu.uc, 0x3F1, 1, None) == 0x01  # logical device 5's, as written
    out(0x3F0, 0x74)
    assert emu._in(emu.uc, 0x3F1, 1, None) == 0x04  # its DMA channel: none
    out(0x3F0, 0x60)
    assert emu._in(emu.uc, 0x3F1, 1, None) == 0x00
    out(0x3F0, 0xAA)
    assert emu._in(emu.uc, 0x3F1, 1, None) == 0xFF


def test_a_piix4s_jumper_inputs_read_open() -> None:
    hints = struct.pack("<HHHH", 0x8086, 0x7100, 0x8086, 0x7110)  # 430TX, PIIX4
    emu = bios_emu.BiosEmulator(rom(HALT), hints=hints)
    assert bytes(emu.pci_devices[(7, 3)][0:4]) == struct.pack("<HH", 0x8086, 0x7113)
    emu.pci_addr = 0x80003B40  # PMBA FF00h, the I/O space on (80h bit 0)
    emu._pci_write(0xCFC, 2, 0xFF01)
    emu.pci_addr = 0x80003B80
    emu._pci_write(0xCFC, 1, 0x01)
    assert emu._in(emu.uc, 0xFF30, 1, None) & 0x02  # GPI1: no recovery (Gateway's boot block)
    assert emu._in(emu.uc, 0xFF31, 1, None) & 0x02  # GPI9: the CMOS is not to be cleared
    emu._out(emu.uc, 0xFF30, 1, 0x00, None)
    assert emu._in(emu.uc, 0xFF30, 2, None) == bios_emu.PIIX4_GPI  # (inputs: read-only)


def test_a_piix4s_output_pins_read_back() -> None:
    hints = struct.pack("<HHHH", 0x8086, 0x7100, 0x8086, 0x7110)  # 430TX, PIIX4
    emu = bios_emu.BiosEmulator(rom(HALT), hints=hints)
    emu.pci_addr = 0x80003B40
    emu._pci_write(0xCFC, 2, 0xFF01)
    emu.pci_addr = 0x80003B80
    emu._pci_write(0xCFC, 1, 0x01)
    emu._out(emu.uc, 0xFF35, 1, 0x10, None)  # GPOREG (an ICH has a status register there)
    emu._cpu_reset()
    assert emu._in(emu.uc, 0xFF35, 1, None) == 0x10  # MSI MS-6119's CPU ratio


def test_flash_commands_leave_the_rom_as_it_is() -> None:
    emu = bios_emu.BiosEmulator(rom(HALT))

    def write(at: int, value: int) -> None:
        emu._flash_write(emu.uc, unicorn.UC_MEM_WRITE_PROT, at, 1, value, None)

    image = memory(emu, 0xFFFF0000, 0x10000)
    for command in (0x90, 0xF0):  # identify, back to reading
        write(0xFFFF5555, 0xAA)
        write(0xFFFF2AAA, 0x55)
        write(0xFFFF5555, command)
    assert memory(emu, 0xFFFF0000, 0x10000) == image
    write(0xFFFF5555, 0xAA)
    write(0xFFFF2AAA, 0x55)
    write(0xFFFF5555, 0xA0)  # program a byte
    write(0xFFFF1234, 0xAA)
    assert memory(emu, 0xFFFF1234) == b"\xaa"


def test_a_loop_waiting_for_the_timers_handler_ends_without_the_timer() -> None:
    main = bytearray(DS0 + b"\xc6\x06" + struct.pack("<HB", OUT, 0))  # mov byte [OUT],0
    vector_at = len(main)
    main += set_vector(8, 0)
    main += b"\xb0\xfe\xe6\x21"  # mov al,FEh ; out 21h,al (IRQ 0 only)
    loop = len(main)
    main += b"\xfb\x80\x3e" + struct.pack("<HB", OUT, 2)  # sti ; cmp byte [OUT],2
    main += b"\x75" + bytes(((loop - (len(main) + 2)) & 0xFF,))  # jne loop
    main += HALT
    handler = b"\x50\xfe\x06" + struct.pack("<H", OUT) + b"\xb0\x20\xe6\x20\x58\xcf"
    # (push ax ; inc byte [OUT] ; mov al,20h ; out 20h,al ; pop ax ; iret)
    struct.pack_into("<H", main, vector_at + 4, CODE_AT + len(main))
    emu = bios_emu.BiosEmulator(rom(bytes(main) + handler), max_instructions=20_000_000)
    emu.run(0xF000, 0xFFF0)
    assert emu.stopped_reason == "halted"
    assert memory(emu, OUT) == b"\x02"


@pytest.mark.parametrize("spin", [b"\xeb\xfe", b"\xe2\xfe"])  # jmp $ ; loop $
def test_a_spin_with_interrupts_off_ends_in_a_reset(spin: bytes) -> None:
    code = DS0 + b"\xfe\x06" + struct.pack("<H", OUT)  # inc byte [OUT]
    code += b"\x80\x3e" + struct.pack("<HB", OUT, 2) + b"\x74\x05"  # cmp byte [OUT],2 ; je +5
    code += b"\xfa" + spin + b"\xeb\xfc" + HALT  # cli ; spin ; jmp back to it
    emu = bios_emu.BiosEmulator(rom(code), max_instructions=200_000)
    emu.uc.mem_write(OUT, b"\0")
    emu.run(0xF000, 0xFFF0)
    assert emu.stopped_reason == "halted"
    assert memory(emu, OUT) == b"\x02"


def test_an_athlons_mtrr_opens_the_smram() -> None:
    emu = bios_emu.BiosEmulator(rom(HALT))
    emu.uc.msr_write(0x259, 0x18181818_18181818)  # A0000-BFFFF: RdMem, WrMem
    emu._k7_video(emu.uc, unicorn.UC_MEM_WRITE, 0xA8000, 1, 0x90, None)
    assert emu.smram_open and emu.smram_pending
    assert emu.smram_early == [(0xA8000, b"\0", b"\x90")]
    emu.uc.msr_write(0x259, 0)  # (closed again before the change was applied)
    emu._k7_smram()
    assert not emu.smram_open and not emu.smram_pending


def test_a_vt8233s_input_pins_read_high() -> None:
    emu = bios_emu.BiosEmulator(rom(HALT))
    bridge = bytearray(struct.pack("<HH", 0x1106, 0x3074).ljust(256, b"\0"))
    struct.pack_into("<H", bridge, 0x88, 0x4001)  # the PM I/O base
    emu.pci_devices[(17, 0)] = bridge
    emu.io_bases.clear()
    assert emu._in(emu.uc, 0x4048, 4, None) == 0xFFFFFFFF
    assert emu._in(emu.uc, 0x404C, 1, None) == 0


def test_text_on_the_monochrome_page_in_mode_3_is_noticed() -> None:
    emu = bios_emu.BiosEmulator(rom(HALT))
    emu.video_mode = 3
    assert not emu.on_mono_page()
    emu.uc.mem_write(bios_emu.MDA_VRAM, b"M\x07D\x07A\x07")
    assert emu.on_mono_page()
    emu.uc.mem_write(bios_emu.VRAM, b"V\x07G\x07A\x07")
    assert not emu.on_mono_page()


def test_an_acc_chipset_shows_the_rom_below_16_mb() -> None:
    code = b"".join(
        b"\xb0" + bytes((v,)) + b"\xe6" + bytes((p,)) for p, v in ((0xF2, 0x12), (0xF3, 0x20))
    )
    image = rom(code + HALT + bios_emu.ACC_PORTS[0])
    emu = bios_emu.BiosEmulator(image)
    emu.uc.mem_write(0xFFFFF0, b"RAM")
    emu.run(0xF000, 0xFFF0)
    assert memory(emu, 0xFFFFF0, 16) == image[-16:]
    emu._out(emu.uc, 0xF3, 1, 0x00, None)
    assert memory(emu, 0xFFFFF0, 3) == b"RAM"


def test_a_bios_for_cyrix_processors_alone_finds_one() -> None:
    code = (
        DS0 + b"\x66\x31\xc0\x0f\xa2\x66\x89\x1e" + struct.pack("<H", OUT)
    )  # cpuid; mov [OUT],ebx
    code += b"\xb0\xfe\xe6\x22\xe4\x23" + store_al(OUT + 4)  # DIR0
    emu = bios_emu.BiosEmulator(rom(code + HALT + b"CyrixInstead"))
    emu.run(0xF000, 0xFFF0)
    assert memory(emu, OUT, 5) == b"Cyri\x1b"  # (a Cx486DX2)


def test_a_halt_after_a_long_loop_waits_for_the_chipsets_reset() -> None:
    code = DS0 + b"\xfa\xfe\x06" + struct.pack("<H", OUT)  # cli ; inc byte [OUT]
    code += b"\x80\x3e" + struct.pack("<HB", OUT, 2) + b"\x74\x06"  # cmp byte [OUT],2 ; je +6
    code += b"\xb9\xff\xff\xe2\xfe\xf4" + b"\xc6\x06" + struct.pack("<HB", OUT + 1, 1) + HALT
    emu = bios_emu.BiosEmulator(rom(code))
    emu.uc.mem_write(OUT, b"\0\0")
    emu.run(0xF000, 0xFFF0)
    assert emu.stopped_reason == "halted"
    assert memory(emu, OUT, 2) == b"\x02\x01"


def test_a_delay_of_65536_rounds_in_ram_is_left_out() -> None:
    program = bios_emu.LONG_DELAY + b"\xbb\xc8\x00\xe8\xf3\xff\x4b\x75\xfa" + HALT
    # (mov bx,200 ; call the routine before ; dec bx ; jnz to the call)
    emu = bios_emu.BiosEmulator(rom(b"\xea\x07\x06\x00\x00"), max_instructions=3_000_000)
    emu.uc.mem_write(0x600, program)
    emu.run(0xF000, 0xFFF0)
    assert emu.stopped_reason == "halted"  # (13 million instructions with the delays)


def hiflex_page(rows: list[bytes], cursor: int, bar: int = 48) -> Screen:
    """A Hi-Flex page of 20 rows with a help panel, whose list is scrolled to the cursor."""
    screen, top = Screen(80, 25), max(0, cursor - 19)
    for r in range(20):
        line = rows[top + r] if top + r < len(rows) else b""
        screen.chars[4 + r][2 : 2 + len(line)] = line
        screen.chars[4 + r][bar] = 0xB3
        screen.attrs[4 + r][2:40] = bytes((0x71 if top + r == cursor else 0x17,)) * 38
        screen.chars[4 + r][bar - 2] = 0xB0 + (r + cursor) % 3  # (a scroll bar)
    screen.chars[4][60:67] = b"Help %02d" % (cursor % 100)
    return screen


@pytest.mark.parametrize("length, screens", [(12, 1), (20, 1), (21, 2), (33, 2), (57, 3)])
@pytest.mark.parametrize("wraps", [False, True])
def test_a_hiflex_pages_rows_below_the_panel_are_shown(
    length: int, screens: int, wraps: bool
) -> None:
    rows = [b"Item %02d              Value" % i for i in range(length)]

    def grab(downs: int) -> tuple[Screen, str]:
        at = downs % length if wraps else min(downs, length - 1)
        return hiflex_page(rows, at), "polling the keyboard"

    first = hiflex_page(rows, 0)
    more = ami_hiflex_setup.further_screens("PCI Setup", first, grab)
    shown = first.text() + "".join(s.text() for _title, s, _reason in more)
    missing = [r for r in rows if r.decode() not in shown]
    assert len(missing) <= (3 if wraps else 0)  # (a list that starts again: to the last step)
    assert 1 + len(more) >= screens - wraps
    assert [t for t, _s, _r in more] == [f"PCI Setup ({n + 2})" for n in range(len(more))]
    assert not ami_hiflex_setup.further_screens("Standard CMOS Setup", first, grab)


def test_the_selected_tab_has_the_pages_background() -> None:
    screen = Screen(80, 25)
    for i, c in enumerate(b" Main  Advanced  Exit "):
        screen.chars[1][i], screen.attrs[1][i] = c, 0x71 if 7 <= i < 15 else 0x17
    screen.attrs[3][0] = 0x71
    assert ami_hiflex_setup.selected_tab(screen) == "Advanced"
    screen.chars[1][1:5] = b"Item"
    assert ami_hiflex_setup.selected_tab(screen) == ""


def test_mode_7_is_read_from_the_monochrome_page() -> None:
    emu = bios_emu.BiosEmulator(rom(HALT))
    emu.uc.mem_write(bios_emu.MDA_VRAM, b"M\x07D\x07A\x07")
    emu.video_mode = 7
    assert emu.screen().text().startswith("MDA")
    emu.video_mode = 3
    assert not emu.screen().text().startswith("MDA")


def test_memory_above_4_gb_is_a_floating_bus() -> None:
    emu = bios_emu.BiosEmulator(rom(HALT))
    write = unicorn.UC_MEM_WRITE_UNMAPPED
    assert emu._open_bus_map(emu.uc, write, 0x1_0000_0000, 4, 0, None)  # (taken: no stop)
    assert any(start == 0x1_0000_0000 for start, _end, _perms in emu.uc.mem_regions())
    assert bios_emu._float_read(emu.uc, 0, 4, None) == 0xFFFFFFFF
    assert not emu._open_bus_map(emu.uc, write, 0x10_0000_0000, 4, 0, None)  # (past 64 GB)


def test_a_serverworks_board_gets_four_cnb20_host_bridges_and_the_osb4() -> None:
    emu = bios_emu.BiosEmulator(rom(HALT), hints=b"CNB BootBlock Table")
    ids = {k: bytes(v[0:4]) for k, v in emu.pci_devices.items()}
    assert ids[(0, 3)] == struct.pack("<HH", 0x1166, 0x0009)
    assert ids[(15, 0)] == struct.pack("<HH", 0x1166, 0x0200)
    # 0.3's subordinate bus (45h), up to which AMI's POST scans, and 90h's status nibble
    assert emu.pci_devices[(0, 3)][0x45] == 3 and emu.pci_devices[(0, 0)][0x90] & 0x0F


def test_the_time_stamp_counter_runs_at_the_boards_clock_on_the_emulated_time() -> None:
    # rdtsc / 3640 reads of port 61h (one timer tick) / rdtsc: EAX of both to 0:OUT, 0:OUT+4
    code = DS0 + b"\x0f\x31\x66\xa3" + struct.pack("<H", OUT)  # rdtsc; mov [OUT],eax
    code += b"\xb9\x38\x0e\xe4\x61\xe2\xfc"  # mov cx,3640; in al,61h; loop
    code += b"\x0f\x31\x66\xa3" + struct.pack("<H", OUT + 4) + HALT
    emu = bios_emu.BiosEmulator(rom(code))
    emu.use_processor((0x0683, False))  # a Pentium III (Coppermine): 800 MHz
    emu.run(0xF000, 0xFFF0)
    first, second = struct.unpack("<II", memory(emu, OUT, 8))
    assert second - first == int(bios_emu.TICK_SECONDS * 800_000_000) + bios_emu.TSC_STEP


def test_a_reset_through_port_cf9h_stops_the_run() -> None:
    code = putc(ord("R")) + b"\xba\xf9\x0c\xb0\x06\xee" + b"\xeb\xfe"  # out CF9h,6 ; jmp $
    emu = bios_emu.BiosEmulator(rom(code))
    emu.run(0xF000, 0xFFF0)
    assert emu.stopped_reason == "reset"


def test_the_instruction_limit() -> None:
    emu = bios_emu.BiosEmulator(rom(b"\x40\xeb\xfd"), max_instructions=50_000)  # inc ax ; jmp back
    emu.run(0xF000, 0xFFF0)
    assert emu.stopped_reason == "instruction limit reached"


def test_the_time_limit() -> None:
    emu = bios_emu.BiosEmulator(rom(b"\x40\xeb\xfd"), max_instructions=10**12)
    emu.max_seconds = 1
    started = time.time()
    emu.run(0xF000, 0xFFF0)
    assert emu.stopped_reason == "time limit reached"
    assert time.time() - started < 30


def test_a_reset_vector_outside_the_rom_is_refused() -> None:
    image = bytearray(rom(HALT))
    image[0xFFF0:0xFFF5] = b"\xea\x00\x00\x00\x10"  # jmp far 1000:0000 (RAM)
    emu = bios_emu.BiosEmulator(bytes(image))
    with pytest.raises(ValueError, match="outside the ROM"):
        emu.run(0xF000, 0xFFF0)


def hwmon_read(index: int, at: int) -> bytes:
    """mov dx,295h ; mov al,index ; out dx,al ; inc dx ; in al,dx ; mov [at],al"""
    return b"\xba\x95\x02\xb0" + bytes((index,)) + b"\xee\x42\xec" + store_al(at)


def test_the_hardware_monitor_reads_normal_voltages() -> None:
    # Vcore, +12 V, the battery and a temperature on an ITE layout (the default)
    code = DS0 + b"".join(hwmon_read(i, OUT + k) for k, i in enumerate((0x20, 0x24, 0x28, 0x29)))
    emu = bios_emu.BiosEmulator(rom(code + HALT))
    emu.run(0xF000, 0xFFF0)
    assert memory(emu, OUT, 4) == bytes((0x64, 0xBB, 0xBC, 0x26))  # 1.6 V, 12 V, 3 V, 38 degrees


def hwmon_write(index: int, value: int) -> bytes:
    """mov dx,295h ; mov al,index ; out dx,al ; inc dx ; mov al,value ; out dx,al"""
    return b"\xba\x95\x02\xb0" + bytes((index,)) + b"\xee\x42\xb0" + bytes((value,)) + b"\xee"


def test_a_winbond_monitor_keeps_its_own_registers_above_24h() -> None:
    # once the BIOS chooses Winbond's bank select (4Eh), 28h is a fan count again: the CPU
    # fan at 4500 RPM (divisor 2); fan 2 with divisor 4 set in 47h: 3000 RPM. 47h bits 0-3 stay
    # what the processor's VID pins say (1.60 V)
    code = DS0 + hwmon_read(0x4E, OUT) + hwmon_read(0x20, OUT) + hwmon_read(0x28, OUT + 1)
    code += hwmon_write(0x47, 0x9F) + hwmon_read(0x29, OUT + 2) + hwmon_read(0x47, OUT + 3)
    emu = bios_emu.BiosEmulator(rom(code + HALT))
    emu.run(0xF000, 0xFFF0)
    assert memory(emu, OUT, 4) == bytes((0x64, 150, 112, 0x99))


def test_a_monitor_is_found_by_its_address_register_and_raises_no_alarm() -> None:
    # 48h is the chip's own SMBus address (MSI MS-6339 takes FFh for no monitor); ITE's alarms
    # at 01h-03h are clear and its 0Ah holds the VID pins, 1.60 V
    code = DS0 + b"".join(hwmon_read(i, OUT + k) for k, i in enumerate((0x48, 0x01, 0x02, 0x0A)))
    emu = bios_emu.BiosEmulator(rom(code + HALT))
    emu.run(0xF000, 0xFFF0)
    assert memory(emu, OUT, 4) == bytes((0x2D, 0, 0, 0x09))


def test_an_ite_monitor_counts_its_fans_with_the_divisors_set() -> None:
    code = DS0 + hwmon_read(0x0B, OUT) + hwmon_read(0x0D, OUT + 1) + hwmon_read(0x0F, OUT + 2)
    code += hwmon_write(0x0B, 0x52) + hwmon_read(0x0D, OUT + 3) + hwmon_read(0x0F, OUT + 4)
    emu = bios_emu.BiosEmulator(rom(code + HALT))
    emu.run(0xF000, 0xFFF0)
    # 09h: fans 1 and 2 divided by 2; 52h: fan 1 by 4, fan 3 by 8 (2700 RPM)
    assert memory(emu, OUT, 5) == bytes((0x09, 150, 250, 75, 62))


def test_the_first_register_only_one_chip_has_chooses_the_layout() -> None:
    # ITE's fan divisors first, then Winbond's bank select: 28h stays ITE's battery
    code = DS0 + hwmon_read(0x0B, OUT) + hwmon_write(0x4E, 0x80) + hwmon_read(0x28, OUT)
    emu = bios_emu.BiosEmulator(rom(code + HALT))
    emu.run(0xF000, 0xFFF0)
    assert memory(emu, OUT) == b"\xbc" and emu.hwmon_winbond is False


@pytest.mark.parametrize("ite_first, fan", [(False, 225), (True, 0x26)])
def test_the_start_bit_and_a_fan_read_choose_winbond_unless_ite_came_first(
    ite_first: bool, fan: int
) -> None:
    # 40h = 01h, then 29h read: Winbond's fan 2 (3000 RPM, divisor 2); with ITE's 13h selected
    # in between (PCChips M586LMR) ITE's temperature there (38 C)
    code = DS0 + hwmon_write(0x40, 0x01) + (hwmon_read(0x13, OUT + 1) if ite_first else b"")
    emu = bios_emu.BiosEmulator(rom(code + hwmon_read(0x29, OUT) + HALT))
    emu.run(0xF000, 0xFFF0)
    assert memory(emu, OUT) == bytes((fan,)) and emu.hwmon_winbond is not ite_first


def test_a_winbonds_second_temperature_in_its_bank_1() -> None:
    # bank select 4Eh = 81h, then 50h: temperature 2, 32 C (s147r13's CPU temperature)
    code = DS0 + hwmon_write(0x4E, 0x81) + hwmon_read(0x50, OUT)
    emu = bios_emu.BiosEmulator(rom(code + HALT))
    emu.run(0xF000, 0xFFF0)
    assert memory(emu, OUT) == bytes((32,))


@pytest.mark.parametrize("config, winbond", [(0x00, True), (0x80, True), (0x01, None)])
def test_the_lm78_configuration_chooses_the_winbond_layout(config: int, winbond: bool) -> None:
    # 40h = 00h (stopped) or 80h (initialise) only on an LM78/Winbond monitor (ITE's 40h is a
    # limit; 01h comes from ITE boards too, and leaves it open): then 29h is fan 2, 3000 RPM
    # with the power-on divisor 2, and 27h a temperature, 38 C
    emu = bios_emu.BiosEmulator(rom(DS0 + hwmon_write(0x40, config) + HALT))
    emu.run(0xF000, 0xFFF0)
    assert emu.hwmon_winbond is winbond
    if winbond:
        code = DS0 + hwmon_write(0x40, config) + hwmon_read(0x29, OUT) + hwmon_read(0x27, OUT + 1)
        emu = bios_emu.BiosEmulator(rom(code + HALT))
        emu.run(0xF000, 0xFFF0)
        assert memory(emu, OUT, 2) == bytes((225, 38))


def test_an_ite_monitor_answers_at_the_base_of_its_logical_device_4() -> None:
    def sio(index: int, value: int) -> bytes:
        # mov al,index ; out 2Eh,al ; mov al,value ; out 2Fh,al
        return b"\xb0" + bytes((index,)) + b"\xe6\x2e\xb0" + bytes((value,)) + b"\xe6\x2f"

    read_806 = b"\xba\x05\x08\xb0\x20\xee\x42\xec"  # mov dx,805h ; index 20h (Vcore) ; in al,dx
    code = DS0 + read_806 + store_al(OUT)  # (not set up yet: nothing there)
    code += sio(0x07, 0x04) + sio(0x60, 0x08) + sio(0x61, 0x00) + sio(0x30, 0x01)
    code += read_806 + store_al(OUT + 1)
    emu = bios_emu.BiosEmulator(rom(code + HALT))
    emu.run(0xF000, 0xFFF0)
    assert memory(emu, OUT, 2) == b"\xff\x64"  # then 1.6 V


def test_a_winbond_monitor_answers_at_the_base_of_its_logical_device_0bh() -> None:
    def sio(index: int, value: int) -> bytes:
        return b"\xb0" + bytes((index,)) + b"\xe6\x2e\xb0" + bytes((value,)) + b"\xe6\x2f"

    def read(index: int) -> bytes:  # mov dx,535h ; mov al,index ; out dx,al ; inc dx ; in al,dx
        return b"\xba\x35\x05\xb0" + bytes((index,)) + b"\xee\x42\xec"

    # logical device 0Bh at 530h (s147r13): Winbond's layout, fan 1 at 28h (4500 RPM)
    code = DS0 + sio(0x07, 0x0B) + sio(0x60, 0x05) + sio(0x61, 0x30) + sio(0x30, 0x01)
    code += read(0x28) + store_al(OUT)
    emu = bios_emu.BiosEmulator(rom(code + HALT))
    emu.run(0xF000, 0xFFF0)
    assert memory(emu, OUT) == bytes((150,)) and emu.hwmon_winbond is True


def test_a_vt82c686a_monitor_answers_in_the_window_post_opened() -> None:
    # function 4: monitor at C00h (70h), decoded (74h bit 0); 38 C and 1.6 V, the CPU fan at
    # 4500 RPM (divisor 2), the system fan at 3000 RPM with divisor 4 set in 47h
    def port_in(port: int, at: int) -> bytes:  # mov dx,port ; in al,dx ; mov [at],al
        return b"\xba" + struct.pack("<H", port) + b"\xec" + store_al(at)

    code = DS0 + port_in(0xC20, OUT) + port_in(0xC22, OUT + 1) + port_in(0xC29, OUT + 2)
    code += b"\xba\x47\x0c\xb0\x9f\xee" + port_in(0xC2A, OUT + 3)  # out C47h,9Fh
    emu = bios_emu.BiosEmulator(rom(code + HALT))
    function4 = bytearray(256)
    function4[0:4] = b"\x06\x11\x57\x30"
    emu.pci_devices[(7, 4)] = function4
    assert emu._via_hwmon_index(0xC20) is None  # (no window yet)
    function4[0x70:0x75] = b"\x01\x0c\x00\x00\x01"
    emu.run(0xF000, 0xFFF0)
    assert memory(emu, OUT, 4) == bytes((0xA0, 0x82, 150, 112))


def test_halt_with_interrupts_off() -> None:
    emu = bios_emu.BiosEmulator(rom(text(b"OK") + HALT))
    screen = emu.run(0xF000, 0xFFF0)
    assert emu.stopped_reason == "halted" and screen.text().startswith("OK")


WAIT_KEY = b"\xb4\x00\xcd\x16"  # mov ah,0 ; int 16h


def test_the_post_screen_is_the_screen_at_the_first_key() -> None:
    # POST counts memory and waits for a key; the key starts setup, which waits for more
    emu = bios_emu.BiosEmulator(
        rom(text(b"640K OK") + WAIT_KEY + text(b" SETUP") + WAIT_KEY + HALT)
    )
    emu.run(0xF000, 0xFFF0)
    assert emu.post_screen is None  # (no key taken yet)
    emu.keys.append(0x011B)
    screen = emu.resume()
    assert screen.text().startswith("640K OK SETUP")
    assert emu.post_screen is not None
    assert emu.post_screen.text() == "640K OK"
    emu.keys.append(0x011B)  # (setup's own keys leave it)
    emu.resume()
    assert emu.post_screen.text() == "640K OK"


def test_no_post_screen_where_the_program_did_not_start_at_the_reset_vector() -> None:
    # (a setup entered directly, as the classic AMIBIOS route does, has no POST screen)
    emu = bios_emu.BiosEmulator(rom(text(b"SETUP") + WAIT_KEY + HALT))
    emu.run(0xF000, 0xE000)
    emu.keys.append(0x011B)
    emu.resume()
    assert emu.post_screen is None


def test_dells_nvram_reads_empty_through_its_smi_port() -> None:
    # out B3h,01h (a scratch byte) ; out B2h,67h (Dell's SMI: next NVRAM byte) ; in al,B3h
    code = DS0 + b"\xb0\x01\xe6\xb3\xb0\x67\xe6\xb2\xe4\xb3" + store_al(OUT) + HALT
    emu = bios_emu.BiosEmulator(rom(code))
    emu.run(0xF000, 0xFFF0)
    assert memory(emu, OUT) == b"\x01"  # (any other board: the scratch byte)
    emu = bios_emu.BiosEmulator(rom(code))
    emu.dell_nvram = True
    emu.run(0xF000, 0xFFF0)
    assert memory(emu, OUT) == b"\x00"


def test_a_northwood_has_its_cache_descriptors_and_ratio() -> None:
    # mov eax,2 ; cpuid ; mov [OUT],eax ; mov [OUT+4],edx ; mov ecx,2Ch ; rdmsr (patched)
    code = (
        DS0
        + b"\x66\xb8\x02\x00\x00\x00\x0f\xa2"
        + b"\x66\xa3"
        + struct.pack("<H", OUT)
        + b"\x66\x89\x16"
        + struct.pack("<H", OUT + 4)
        + bios_emu.RDMSR_P4
        + b"\x66\xa3"
        + struct.pack("<H", OUT + 8)
        + HALT
    )
    emu = bios_emu.BiosEmulator(rom(code), host_id=0x1A30)  # (a Pentium 4 host)
    emu.msr_patch_end = 0x100000  # (patched in the ROM too, as POST would find it)
    emu.post_codes_seen.update(range(3))
    assert emu._patch_msr_reads()
    emu.run(0xF000, 0xFFF0)
    eax, edx, ratio = struct.unpack("<3I", memory(emu, OUT, 12))
    assert (eax, edx) == (0x665B5001, 0x007B7040)  # (7Bh: 512 KB L2)
    assert ratio >> 24 == 16 and ratio & 0x30000 == 0  # 16 x 100 MHz
    assert ratio & 0xFFFF == 16  # (the highest ratio, and none below it)


def test_a_setup_unpacked_after_post_reads_the_northwoods_ratio_too() -> None:
    emu = bios_emu.BiosEmulator(rom(HALT), host_id=0x1A30)
    emu.msr_patches = True
    emu.run(0xF000, 0xFFF0)
    emu.uc.mem_write(0x28000, bios_emu.RDMSR_P4 + bios_emu.RDMSR_P4_RATIO)
    emu.resume()
    patched = bios_emu.RDMSR_P4_PATCH + bios_emu.RDMSR_P4_RATIO_PATCH
    assert memory(emu, 0x28000, 16) == patched


def test_amis_p4_ratio_check_takes_the_ratio_for_fixed() -> None:
    # "test eax,100000h / jne": taken (the ratio fixed), so the store after it is skipped
    store = b"\xc6\x06" + struct.pack("<H", OUT) + b"\x01"  # mov byte [OUT],1
    before = b"\xc6\x06" + struct.pack("<H", OUT) + b"\x02"  # mov byte [OUT],2
    code = DS0 + before + bios_emu.P4_RATIO_FIXED + bytes([len(store)]) + store + HALT
    emu = bios_emu.BiosEmulator(rom(code), host_id=0x1A30)
    emu.msr_patch_end = 0x100000
    emu.post_codes_seen.update(range(3))
    assert emu._patch_msr_reads()
    emu.run(0xF000, 0xFFF0)
    assert memory(emu, OUT, 1) == b"\x02"


@pytest.mark.parametrize("host_id, signature", [(0, 0x0435), (0x1A30, 0xF27)])
def test_edx_holds_the_cpus_signature_after_a_reset(host_id: int, signature: int) -> None:
    # at power-on: mov [OUT],edx ; the 8042's reset (out 64h,FEh), then mov [OUT+4],edx
    code = (
        DS0
        + b"\x80\x3e\x00\x06\x01\x74\x10"  # cmp byte [600h],1 ; je again
        + b"\x66\x89\x16"
        + struct.pack("<H", OUT)
        + b"\xc6\x06\x00\x06\x01\xb0\xfe\xe6\x64\xeb\xfe"  # mov byte [600h],1 ; reset
        + b"\x66\x89\x16"
        + struct.pack("<H", OUT + 4)  # again:
        + HALT
    )
    emu = bios_emu.BiosEmulator(rom(code), host_id=host_id)
    emu.kbc_reset_in_place = True
    emu.run(0xF000, 0xFFF0)
    at_power_on, after_reset = struct.unpack("<2I", memory(emu, OUT, 8))
    assert after_reset == signature
    assert at_power_on == (signature if host_id else 0)  # (others: as before)


def test_the_post_screen_goes_with_the_setup_screens() -> None:
    def screen(s: bytes) -> Screen:
        out = Screen()
        out.write(0, 0, s, 0x07)
        return out

    class Setup:  # (a setup route's object: its emulator and its screens)
        def __init__(self, post: bytes | None) -> None:
            self.emu = types.SimpleNamespace(post_screen=post and screen(post))

        def screens(self) -> list:
            return [("MAIN", screen(b"MAIN MENU"), "")]

    screens = screen_tools._with_post(Setup(b"640K OK"))
    assert [t for t, _, _ in screens] == ["MAIN"]
    assert screens.post is not None and screens.post.text() == "640K OK"
    assert screen_tools._with_post(Setup(None)).post is None
    # (a "POST screen" that is the setup itself, taken at setup's first key, is none)
    assert screen_tools._with_post(Setup(b"MAIN MENU")).post is None


def test_times_of_day_do_not_make_a_new_screen() -> None:
    assert screen_tools._clockless("Time 12:00:10 Date") == "Time  Date"
    assert screen_tools._clockless("1.44 MB 3.5in") == "1.44 MB 3.5in"


def test_a_dell_rbu_image_loses_its_header_and_trailer() -> None:
    image = bytearray(0x10000)
    image[-16] = 0xEA  # (the reset vector)
    data = b"$RBU" + bytes(0x50) + bytes(image) + bytes(8)
    assert screen_tools._trimmed(data) == bytes(image)
    # (without the signature only a whole header or a whole trailer is cut)
    assert screen_tools._trimmed(b"XXXX" + data[4:]) is None


def test_a_dell_rbu_image_comes_before_the_programs_beside_it() -> None:
    def rom_part(fill: int) -> bytes:
        image = bytearray(bytes((fill,)) * 0x10000)
        image[-16] = 0xEA
        return bytes(image)

    inner, package = io.BytesIO(), io.BytesIO()
    with zipfile.ZipFile(inner, "w") as archive:
        archive.writestr("part.bin", rom_part(1))
    with zipfile.ZipFile(package, "w") as archive:
        archive.writestr("setup.zip", inner.getvalue())
        archive.writestr("BIOS.HDR", b"$RBU" + bytes(0x50) + rom_part(2) + bytes(8))
    assert screen_tools._unzipped(package.getvalue()) == rom_part(2)


def test_an_alis_m1429_shadow_ram_has_its_own_registers() -> None:
    def shadow(image: bytes) -> list[int]:
        emu = bios_emu.BiosEmulator(image)
        for index, value in ((0x03, 0xC5), (0x13, 0x30), (0x14, 0x02)):  # E0000-EFFFF: write
            emu._out(emu.uc, 0x22, 1, index, None)
            emu._out(emu.uc, 0x23, 1, value, None)
        return list(emu.pam)

    image = bytearray(rom(HALT))
    assert shadow(bytes(image)) != [0, 0, 0, 0, 0, 0x22, 0x22]  # (an M1489's)
    image[0x8000 : 0x8000 + len(bios_emu.M1429_SHADOW)] = bios_emu.M1429_SHADOW
    assert shadow(bytes(image)) == [0, 0, 0, 0, 0, 0x22, 0x22]


def test_the_430_familys_cache_enable_bits_are_no_foreign_shadow_registers() -> None:
    def shadow(device: int, value: int) -> tuple[bool, int]:
        image = bytearray(rom(HALT))
        image[0x8000:0x8004] = struct.pack("<HH", 0x8086, device)
        emu = bios_emu.BiosEmulator(bytes(image))
        emu.pci_addr = 0x8000005C
        emu._pci_write(0xCFD, 1, value)  # (5Dh: D8000-DFFFF)
        return emu.pam_valid, emu.pam[4]

    assert shadow(0x1250, 0x50) == (True, 0x50)  # 430HX: DC000 read from RAM, cacheable
    assert shadow(0x1250, 0x80)[0] is False  # (reserved there too)
    assert shadow(0x7190, 0x50)[0] is False  # (440BX: reserved)


def test_hps_chip_shows_the_flashs_lower_half_at_the_top() -> None:
    read_top = b"\x67\x66\xa0\x00\x00\xfe\xff"  # mov al,[FFFE0000h]
    bank = lambda value: (  # noqa: E731
        b"\xba\x96\x04\xb0\x12\xee\x42\xb0" + bytes((value,)) + b"\xee"
    )  # mov dx,496h ; mov al,12h ; out dx,al ; inc dx ; mov al,value ; out dx,al
    big_real = (  # flat 4 GB data segment, back to real mode
        b"\x2e\x66\x0f\x01\x16\x00\xd0\x0f\x20\xc0\x0c\x01\x0f\x22\xc0"
        b"\xbb\x08\x00\x8e\xdb\x24\xfe\x0f\x22\xc0" + DS0
    )
    code = big_real + bank(0x50) + read_top + store_al(OUT) + bank(0x10) + read_top
    code += store_al(OUT + 1) + b"\xec" + store_al(OUT + 2)  # (in al,dx: 12h again)
    code += b"\x4a\xb0\x11\xee\x42\xb0\x10\xee\xec" + store_al(OUT + 3) + HALT
    # (dec dx ; mov al,11h ; out dx,al ; inc dx ; mov al,10h ; out dx,al ; in al,dx)
    top = bytearray(rom(code))
    top[0xC000:0xC00C] = bytes.fromhex("ba9604ee86c4ba9704ec86c4")
    top[0xD000:0xD006] = struct.pack("<HI", 15, 0xFD010)
    top[0xD018:0xD020] = bytes.fromhex("ffff0000 0092cf00".replace(" ", ""))
    image = b"\x11" * 0x20000 + b"\x22" * 0x10000 + bytes(top)
    emu = bios_emu.BiosEmulator(image)
    emu.run(0xF000, 0xFFF0)
    assert emu.stopped_reason == "halted"
    assert memory(emu, OUT, 3) == b"\x11\x22\x10"
    assert memory(emu, OUT + 3) == b"\x18"  # (11h bit 3: the lock switch's pin)


def test_a_vectras_piix3_is_device_15_and_its_bus_clock_strap_valid() -> None:
    image = bytearray(rom(HALT))
    image[0x8000:0x800A] = bytes.fromhex("ba9604ee86c4ba9704ec")
    emu = bios_emu.BiosEmulator(bytes(image))
    assert {k: bytes(c[2:4]) for k, c in emu.pci_devices.items()} == {
        (0, 0): b"\x50\x12",
        (15, 0): b"\x00\x70",
        (15, 1): b"\x10\x70",
    }
    image[0x8000:0x800A] = bytes.fromhex("ba9600ee86c4ba9700ec")  # the Pentium Pro models
    emu = bios_emu.BiosEmulator(bytes(image))
    assert not emu.pci_devices and emu._in(emu.uc, 0xE0, 1, None) & 3 == 0


def test_an_smsc_super_io_reads_its_eeprom() -> None:
    image = bytearray(rom(HALT))
    image[0x8000:0x8014] = bytes.fromhex("ba7003b055faeeeeb007ee42b006ee4ab0f4ee4a")
    emu = bios_emu.BiosEmulator(bytes(image))

    def config(*pairs: tuple[int, int]) -> None:
        for index, value in pairs:
            emu._out(emu.uc, 0x370, 1, index, None)
            emu._out(emu.uc, 0x371, 1, value, None)

    def word(address: int) -> tuple[int, int]:
        config((0xF4, 0x00), (0xF2, address))
        emu._out(emu.uc, 0x370, 1, 0xF5, None)
        return emu._in(emu.uc, 0x371, 1, None), emu._in(emu.uc, 0x371, 1, None)

    assert emu._in(emu.uc, 0x371, 1, None) == 0xFF  # (closed)
    for _ in range(2):
        emu._out(emu.uc, 0x370, 1, 0x55, None)
    config((0x07, 6))
    assert word(0x17) == (0xDE, 0xAD) and word(0x80) == (0, 0)
    config((0xF4, 0x80), (0xF2, 0x80), (0xF3, 0x34))
    emu._out(emu.uc, 0x371, 1, 0x12, None)
    assert word(0x80) == (0x34, 0x12)


def test_phoenixbios_finds_its_tick_count_running_at_the_first_look() -> None:
    code = DS0 + b"\xc7\x06\x6c\x04\x00\x00"  # mov word [46Ch],0
    code += b"\xf7\x06\x6c\x04\xff\xff\x0f\x95\xc0" + store_al(OUT) + HALT
    # (test word [46Ch],FFFFh ; setnz al)
    image = bytearray(rom(code))
    for name, seen in ((b"Phoenix", b"\x01"), (b"Another", b"\x00")):
        image[0x8000:0x8007] = name
        emu = bios_emu.BiosEmulator(bytes(image))
        emu.run(0xF000, 0xFFF0)
        assert memory(emu, OUT) == seen


def _banked(boot: bytes, switch: bytes) -> bytes:
    """A 512 KB flash: in each 128 KB bank its number at E0000, the boot block in the last one
    with the switch's code pattern somewhere in it."""
    image = bytearray(b"".join(bytes((n,)) * 0x20000 for n in range(4)))
    image[0x70000:] = rom(boot)
    image[0x7C000 : 0x7C000 + len(switch)] = switch
    return bytes(image)


def test_siemens_flash_banks_behind_output_pins() -> None:
    def seen(emu: bios_emu.BiosEmulator) -> list[int]:
        return [emu.uc.mem_read(at, 1)[0] for at in (0xE0000, 0xF0000, 0xFFFE0000)]

    emu = bios_emu.BiosEmulator(_banked(HALT, bios_emu.FLASH_BANK_PORT))
    assert seen(emu) == [3, 0xFF, 3]
    emu._out(emu.uc, 0x26, 1, 4, None)
    assert emu._in(emu.uc, 0x27, 1, None) == 0xFF  # (bit 2 low: the recovery jumper)
    emu._out(emu.uc, 0x26, 1, 5, None)
    emu._out(emu.uc, 0x27, 1, 0x20, None)
    assert seen(emu) == [3, 0xFF, 3]
    emu._out(emu.uc, 0x27, 1, 0x00, None)  # A17 low
    assert seen(emu) == [2, 2, 2]

    emu = bios_emu.BiosEmulator(_banked(HALT, bytes.fromhex("66b800200080b044baf80c66ef")))
    emu.pci_addr = 0x80002044
    emu._pci_write(0xCFD, 1, 0x10)  # (A18 high, A17 low)
    assert seen(emu) == [2, 2, 2]
    emu.uc.mem_write(0xFFFE0000, b"\x77")  # (a byte programmed there)
    emu._pci_write(0xCFD, 1, 0x08)
    assert seen(emu) == [1, 1, 1]
    emu._pci_write(0xCFD, 1, 0x10)
    assert seen(emu) == [0x77, 2, 0x77]


def test_a_450kx_has_its_shadow_registers_in_the_memory_controller() -> None:
    emu = bios_emu.BiosEmulator(_banked(HALT, bios_emu.FLASH_BANK_PORT))
    emu.pci_addr = 0x8000A05C  # 0:14h.0
    emu._pci_write(0xCFC, 1, 0x33)
    assert emu.pam[3] == 0x33
    emu.pci_addr = 0x8000005C  # (the ISA bridge)
    emu._pci_write(0xCFC, 1, 0x00)
    assert emu.pam[3] == 0x33


def test_a_440fx_shows_its_ram_again_within_a_larger_row() -> None:
    # PhoenixBIOS 4.05 sizes row 0 so: set to 128 MB, the RAM (16 MB) is seen again and again
    image = bytearray(rom(HALT))
    image[0x8000:0x8004] = struct.pack("<HH", 0x8086, 0x1237)
    emu = bios_emu.BiosEmulator(bytes(image))
    emu.pci_addr = 0x80000060
    emu._pci_write(0xCFC, 1, 0x10)
    assert emu.row_aliased == 128 << 20


def test_the_patch_of_the_cpus_ratio_keeps_the_roms_sum() -> None:
    old, new = bios_emu.RDMSR_RATIO, bios_emu.RDMSR_RATIO_PATCH
    assert len(old) == len(new) and sum(old) & 0xFF == sum(new) & 0xFF


def test_an_erased_flash_sector_reads_ff() -> None:
    emu = bios_emu.BiosEmulator(b"\x11" * 0x10000 + rom(HALT))
    for addr, value in (
        (0xFFFE5555, 0xAA),
        (0xFFFE2AAA, 0x55),
        (0xFFFE5555, 0x80),
        (0xFFFE5555, 0xAA),
        (0xFFFE2AAA, 0x55),
        (0xFFFE0000, 0x30),
    ):
        emu._flash_write(emu.uc, 0, addr, 1, value, None)
    assert bytes(emu.uc.mem_read(0xFFFE0000, 0x1000)) == b"\xff" * 0x1000
    assert emu.uc.mem_read(0xFFFE1000, 1)[0] == 0x11


def test_a_hard_reset_by_cf9_is_a_cold_start_for_the_8042() -> None:
    for value, flag in ((0x06, 0), (0x04, 4)):
        emu = bios_emu.BiosEmulator(rom(HALT))
        emu.kbc_command_byte = 0x45
        emu.cf9_resets_in_place = 1
        emu._out(emu.uc, 0xCF9, 1, value, None)
        assert emu.kbc_command_byte & 4 == flag


def test_siemens_server_chip_keeps_its_registers_and_ram() -> None:
    image = _banked(HALT, bytes.fromhex("ba8c0cefba8e0cec"))
    emu = bios_emu.BiosEmulator(image)
    emu._out(emu.uc, 0xC88, 1, 0x99, None)
    assert emu._in(emu.uc, 0xC89, 1, None) == 0
    emu._out(emu.uc, 0xC89, 1, 0x20, None)
    assert emu._in(emu.uc, 0xC89, 1, None) == 0x20
    emu._out(emu.uc, 0xC8A, 2, 0x1006, None)
    emu._out(emu.uc, 0xC8E, 1, 0x5A, None)
    emu._out(emu.uc, 0xC8C, 2, 0x1007, None)
    assert emu._in(emu.uc, 0xC8E, 1, None) == 0
    emu._out(emu.uc, 0xC8C, 2, 0x1006, None)
    assert emu._in(emu.uc, 0xC8E, 1, None) == 0x5A


def _pci_byte(emu: bios_emu.BiosEmulator, reg: int, value: int, slot: int = 0) -> None:
    emu.pci_addr = 0x80000000 | slot << 11 | reg & 0xFC
    emu._pci_write(0xCFC + (reg & 3), 1, value)


def test_a_sis_5600_board_shadows_per_16_kb_and_sizes_its_dimm_in_bank_0() -> None:
    # (an AMI board naming the 5595's power management unit, with the 5600's SDRAM type table)
    image = bytearray(rom(HALT))
    image[0x8000:0x800C] = b"AMIBIOSC0629"
    image[0x8010:0x8014] = struct.pack("<HH", 0x1039, 0x0009)
    assert (0, 1) not in bios_emu.BiosEmulator(bytes(image)).pci_devices  # (a SiS 530 board's)
    image[0x8020:0x8026] = b"\x0c\xcb\xbf\x00\x00\xe9"
    emu = bios_emu.BiosEmulator(bytes(image))
    assert bytes(emu.pci_devices[(0, 0)][0:4]) == b"\x39\x10\x00\x56"
    # C0000-C3FFF read from RAM, F0000-FFFFF read, E0000-EFFFF written
    for reg, value in ((0x70, 0x01), (0x71, 0x10), (0x72, 0x00), (0x73, 0x0F)):
        _pci_byte(emu, reg, value)
    assert emu.pam == [0x10, 0x01, 0x00, 0x00, 0x00, 0x22, 0x22]

    def read(at: int) -> bytes:
        emu.uc.mem_write(0, b"\x55\xaa" + bytes(14))
        emu.uc.mem_write(0x1000, bytes(16))
        emu._sis5600_bank_read(emu.uc, 0, at, 2, 0, None)
        return memory(emu, at, 2)

    _pci_byte(emu, 0x60, 0xCB)
    assert read(0) == b"\xff\xff"  # bank 0 off
    _pci_byte(emu, 0x63, 0x01)
    assert read(0x1000) == b"\x55\xaa"  # more rows than the DIMM has: seen again
    _pci_byte(emu, 0x60, 0xC4)
    assert read(0x1000) == b"\0\0"
    _pci_byte(emu, 0x60, 0x04)
    assert read(0) == b"\xff\xff"  # EDO: the DIMM is SDRAM


def test_an_aladdin_7_board_has_intels_pam_and_its_rows_in_16_mb() -> None:
    image = bytearray(rom(HALT))
    image[0x8000:0x8004] = struct.pack("<HH", 0x10B9, 0x1533)
    image[0x8010:0x8015] = b"M1561"  # (its ACPI table)
    emu = bios_emu.BiosEmulator(bytes(image))
    assert bytes(emu.pci_devices[(0, 0)][0:4]) == b"\xb9\x10\x61\x15" and emu.aladdin
    _pci_byte(emu, 0x60, 0x10)
    assert emu.row_aliased == 256 << 20 and emu.dram_saved is None
    _pci_byte(emu, 0x60, 0x00)  # (row 0 off while the others are sized)
    assert emu.dram_saved is not None
    _pci_byte(emu, 0x60, 0x01)
    for reg, value in ((0x5F, 0x11), (0x59, 0x20)):  # E8000-EFFFF read, F0000-FFFFF written
        _pci_byte(emu, reg, value)
    assert emu.pam == [0x20, 0x00, 0x00, 0x00, 0x00, 0x00, 0x11]
    emu.pci_addr = 0x80010014  # the graphics' registers on bus 1
    assert emu._pci_config() is emu.artx_vga and emu.artx_vga is not None
    assert int.from_bytes(emu.artx_vga[0x14:0x18], "little") >= 0xF8000000


def _flash_board(south: bytes = b"") -> bios_emu.BiosEmulator:
    image = bytearray(b"\x5a" * 0x10000 + rom(HALT))
    image[0x100:0x108] = b"AMIBIOSC"
    image[0x1D000:0x1E000] = bytes(0x1000)  # the parameter block
    if south:
        image[0x200:0x204] = south
    return bios_emu.BiosEmulator(bytes(image))


@pytest.mark.parametrize("base", [0xE0000, 0xFFFE0000])
def test_an_intel_flash_chip_shows_its_id_and_programs_its_parameter_block(base: int) -> None:
    emu = _flash_board()
    emu.pam_valid, emu.pci_used, emu.pam = True, True, bytearray(7)  # (reads from the ROM)

    def write(at: int, value: int) -> None:
        if base < 0x100000:
            emu._shadow_write(emu.uc, 0, base + at, 1, value, None)
        else:
            emu._flash_write(emu.uc, 0, base + at, 1, value, None)

    write(0, 0x90)
    assert memory(emu, base, 2) == b"\x89\x94"
    write(0, 0xFF)
    assert memory(emu, base, 2) == b"\x5a\x5a"
    for value in (0x20, 0xD0, 0x70):
        write(0x1D000, value)
        assert value == 0x20 or memory(emu, base + 0x1D000) == b"\x80"  # ready
    write(0x1D000, 0xFF)
    assert memory(emu, base + 0x1D000, 0x1000) == b"\xff" * 0x1000
    write(0x1D001, 0x40)
    write(0x1D001, 0x12)
    write(0x1D001, 0xFF)
    assert memory(emu, base + 0x1D000, 3) == b"\xff\x12\xff"
    for value in (0x20, 0xD0, 0xFF):  # the main block holds the BIOS: not erased
        write(0x0D000, value)
    assert memory(emu, base + 0x0D000, 0x1000) == b"\x5a" * 0x1000


def test_a_piix_lets_writes_through_to_the_flash_only_with_4eh_bit_2() -> None:
    emu = _flash_board(struct.pack("<HH", 0x8086, 0x7000))
    south = emu.pci_devices[(7, 0)]
    south[0x4E] = 0x73  # (a memory test writes 90h at F00FA before that)
    emu._intel_flash_write(0x100FA, 0x90)
    assert memory(emu, 0xFFFE0000, 2) == b"\x5a\x5a"
    south[0x4E] = 0x77
    emu._intel_flash_write(0, 0x90)
    assert memory(emu, 0xFFFE0000, 2) == b"\x89\x94"


@pytest.mark.parametrize("amd", [False, True])
def test_an_intel_cpu_answers_cpuid_80000000h_with_the_highest_leaf_alone(amd: bool) -> None:
    from unicorn.x86_const import UC_X86_REG_EAX, UC_X86_REG_EBX, UC_X86_REG_ECX, UC_X86_REG_EDX

    emu = bios_emu.BiosEmulator(rom(b"\x66\xb8\x00\x00\x00\x80\x0f\xa2" + HALT))
    emu.cpu_amd = amd  # mov eax,80000000h ; cpuid ; hlt
    emu.run(0xF000, 0xFFF0)
    assert emu.uc.reg_read(UC_X86_REG_EAX) >= 0x80000004
    others = [emu.uc.reg_read(r) for r in (UC_X86_REG_EBX, UC_X86_REG_ECX, UC_X86_REG_EDX)]
    assert amd or others == [0, 0, 0]  # (SiS 645 AMIBIOS 7 stores through BX after it)


def test_a_sis_645_era_host_opens_its_smram_with_6ah() -> None:
    image = bytearray(rom(HALT))
    image[0x8000:0x800C] = struct.pack("<HHHHHH", 0x1039, 0x0661, 0x1039, 0x0963, 0x1106, 0x0686)
    emu = bios_emu.BiosEmulator(bytes(image))
    _pci_byte(emu, 0x6A, 0xF9)
    assert emu.smram_open and emu.smram_pending
    _pci_byte(emu, 0x6A, 0xE9)
    assert not emu.smram_open


@pytest.mark.parametrize("steps, reason", [(6, "halted"), (0, "instruction limit reached")])
def test_a_wait_for_a_reset_goes_on_while_the_cmos_notes_progress(steps: int, reason: str) -> None:
    # CMOS 06h counts the starts up to "steps": cmp al,steps ; jae end ; inc it ; jmp $
    count = b"\xb0\x06\xe6\x70\xe4\x71\x3c" + bytes([steps or 0xFF]) + b"\x73\x06"
    note = b"\xfe\xc0\xe6\x71" if steps else b"\x90\x90\xe6\x71"  # (without steps: the same)
    emu = bios_emu.BiosEmulator(rom(b"\xfa" + count + note + b"\xeb\xfe" + HALT))
    emu.max_instructions = 20_000
    emu.cmos[6] = 0
    emu.run(0xF000, 0xFFF0)
    assert emu.stopped_reason == reason
    assert emu.cmos[6] == steps


def test_an_ich4_board_sees_no_power_button_pressed_and_no_recovery_jumper() -> None:
    image = bytearray(rom(HALT))
    image[0x8000:0x8008] = struct.pack("<HHHH", 0x8086, 0x2560, 0x8086, 0x24C0)
    emu = bios_emu.BiosEmulator(bytes(image))
    south = emu.pci_devices[(31, 0)]
    assert south[0xA1] & 0x02  # GEN_PMCON_1 bit 9: the button's level, high
    _pci_byte(emu, 0xA1, 0x00, slot=31)  # (read-only)
    assert south[0xA1] & 0x02
    # mov esi,FFBC0100h ; mov al,[esi] ; mov [OUT],al (the firmware hub's inputs)
    code = DS0 + b"\x66\xbe\x00\x01\xbc\xff\x67\x8a\x06" + store_al(OUT) + HALT
    emu = bios_emu.BiosEmulator(rom(code))
    emu.run(0xF000, 0xFFF0)
    assert memory(emu, OUT)[0] & 0x10


def test_a_picopower_vesuvius_board_shadows_and_sizes_its_ram_through_24h_and_26h() -> None:
    # (its boot block's register read, out 24h,ax ; in ax,26h, in a 256 KB flash chip)
    image = b"\x11\x22" * 0x18000 + rom(b"\xe7\x24\xe5\x26" + HALT)
    assert bios_emu.BiosEmulator(rom(HALT)).vesuvius is None
    emu = bios_emu.BiosEmulator(image)

    def write(reg: int, value: int) -> None:
        emu._out(emu.uc, 0x24, 2, reg, None)
        emu._out(emu.uc, 0x26, 2, value, None)

    write(0x300, 0xFDED)
    write(0x301, 0xC87F)
    emu._out(emu.uc, 0x24, 2, 0x300, None)
    assert emu._in(emu.uc, 0x26, 2, None) == 0xFDED
    write(0x202, 0x8E00)  # bank 0 enabled with 64 MB: the 16 MB there repeat in it
    assert emu.row_aliased == 64 << 20 and emu.dram_saved is None
    write(0x202, 0x0000)
    write(0x203, 0x8E00)  # bank 1 is empty
    assert emu.row_aliased == 0 and emu.dram_saved is not None
    write(0x202, 0x6C00)  # 16 MB
    assert emu.row_aliased == 0 and emu.dram_saved is None
    # the flash chip's ID, its first bytes again
    for at, value in ((0x555, 0xAA), (0xAAA, 0x55), (0x555, 0x90)):
        emu._shadow_write(emu.uc, 0, 0xE0000 + at, 1, value, None)
    assert memory(emu, 0xE0000, 2) == b"\x01\xb0"
    emu._shadow_write(emu.uc, 0, 0xE0555, 1, 0xF0, None)
    assert memory(emu, 0xE0000, 2) == b"\x11\x22"
    write(0x201, 0x1001)  # F0000-FFFFF and C0000-C3FFF written to the RAM
    write(0x200, 0x0F00)  # E0000-EFFFF read from it
    assert list(emu.pam) == [0x20, 0x02, 0x00, 0x00, 0x00, 0x11, 0x11]


def test_an_815_holds_its_sockets_in_52h_and_54h() -> None:
    image = bytearray(rom(HALT))
    image[0x8000:0x8008] = struct.pack("<HHHH", 0x8086, 0x1132, 0x8086, 0x2449)
    emu = bios_emu.BiosEmulator(bytes(image), ram_mb=64)
    assert bytes(emu.pci_devices[(0, 0)][0:4]) == b"\x86\x80\x30\x11"
    _pci_byte(emu, 0x52, 0x0F)
    assert emu.dram_saved is None
    _pci_byte(emu, 0x52, 0xF0)  # only the second socket's rows: empty
    assert emu.dram_saved is not None
    _pci_byte(emu, 0x52, 0x00)
    _pci_byte(emu, 0x54, 0x0F)  # only the third's
    assert emu.dram_saved is not None
    _pci_byte(emu, 0x54, 0x00)
    assert emu.dram_saved is None
    assert b"\x86\x80\x30\x11" in ami_hiflex_setup.RAM64_IDS


def marked(*marks: bytes, code: bytes = HALT) -> bytes:
    """A ROM with these bytes in it (what a chipset or a BIOS family is told by)."""
    image = bytearray(rom(code))
    at = 0x1000
    for mark in marks:
        image[at : at + len(mark)] = mark
        at += len(mark) + 1
    return bytes(image)


EX420, GX450 = bytes.fromhex("66b850280080"), bytes.fromhex("66bb60a00080")
NX430 = bytes.fromhex("ba08c0ec0ac07406bafa0c")  # (Dell OptiPlex 560/L)
NX430_EL = bytes.fromhex("ba54c0b004eeb250ec24fbee0f09ba52c0ec0c8a24daee")  # (PowerEdge EL)


@pytest.mark.parametrize(
    "mark, devices",
    [
        (EX420, {(5, 0): 0x0486}),
        (GX450, {(20, 0): 0x84C5, (25, 0): 0x84C4, (14, 0): 0x0484}),
        (NX430, {(0, 0): 0x04A3, (2, 0): 0x0484}),
        (NX430_EL, {(0, 0): 0x04A3, (2, 0): 0x0484}),
    ],
)
def test_an_intel_chipset_told_by_its_boot_blocks_accesses(mark: bytes, devices: dict) -> None:
    emu = bios_emu.BiosEmulator(marked(mark))
    assert {k: struct.unpack("<HH", c[0:4]) for k, c in emu.pci_devices.items()} == {
        k: (0x8086, device_id) for k, device_id in devices.items()
    }


def test_dells_440gx_board_is_told_by_the_piix4s_smbus_function() -> None:
    emu = bios_emu.BiosEmulator(marked(bios_emu.BX_BOOT_ACCESS))
    assert emu.pci_devices[(7, 3)][0:4] == struct.pack("<HH", 0x8086, 0x7113)
    # (WorkStation 400, a 440FX board, reads the host's 54h-57h just so)
    other = marked(bytes.fromhex("66b854000080baf80c66efbaff0cec24f8"))
    assert (7, 3) not in bios_emu.BiosEmulator(other).pci_devices


@pytest.mark.parametrize("mark, address", [(EX420, 0x80002858), (GX450, 0x8000A058)])
def test_shadow_ram_of_a_host_that_is_not_device_0(mark: bytes, address: int) -> None:
    emu = bios_emu.BiosEmulator(marked(mark))
    emu.pci_addr = address
    emu._pci_write(0xCFD, 1, 0x70)  # 59h: F0000-FFFFF read and written, and the cache
    emu._apply_shadow()
    assert emu.pam[0] == 0x30


def test_the_430nx_has_cache_bits_beside_its_shadow_bits() -> None:
    emu = bios_emu.BiosEmulator(marked(NX430))
    emu.pci_addr = 0x80000058
    emu._pci_write(0xCFD, 1, 0x70)
    assert emu.pam_valid and emu.pam[0] & 0x33 == 0x30


def test_a_hard_reset_takes_over_the_450gxs_configuration() -> None:
    emu = bios_emu.BiosEmulator(marked(GX450))
    emu.cf9_resets_in_place = 4
    bridge, memory_controller = emu.pci_devices[(25, 0)], emu.pci_devices[(20, 0)]
    bridge[0xB0:0xB2] = b"\x34\x12"
    memory_controller[0x59:0x60] = b"\x33" * 7
    emu._out(emu.uc, 0xCF9, 1, 0x02, None)
    emu._out(emu.uc, 0xCF9, 1, 0x06, None)
    assert emu.cpu_reset_pending
    assert bridge[0xB4:0xB6] == b"\x34\x12"
    assert memory_controller[0x59:0x60] == b"\x03" + bytes(6)


def test_the_450gxs_error_status_is_cleared_by_ones() -> None:
    emu = bios_emu.BiosEmulator(marked(GX450))
    emu.pci_devices[(20, 0)][0xC2] = 0x03
    emu.pci_addr = 0x8000A0C0
    emu._pci_write(0xCFE, 1, 0xFF)
    assert emu.pci_devices[(20, 0)][0xC2] == 0x00


def test_the_sios_bios_timer_counts_down_to_zero() -> None:
    emu = bios_emu.BiosEmulator(marked(NX430))
    emu._out(emu.uc, 0x78, 2, 0x100, None)
    assert emu._in(emu.uc, 0x78, 2, None) != 0xC0  # (off after a reset)
    emu.pci_addr = 0x80001080
    emu._pci_write(0xCFC, 1, 0x79)
    emu._out(emu.uc, 0x78, 2, 0x100, None)
    assert [emu._in(emu.uc, 0x78, 2, None) for _ in range(5)] == [0xC0, 0x80, 0x40, 0, 0]


def test_a_start_up_ipi_without_another_processor_is_an_error() -> None:
    emu = bios_emu.BiosEmulator(rom(HALT))
    emu.uc.mem_map(0xFEE00000, 0x1000)
    emu._apic_smi(emu.uc, 0, 0xFEE00300, 4, 0x000004B1, None)  # (to itself: accepted)
    assert memory(emu, 0xFEE00280) == b"\x00"
    emu._apic_smi(emu.uc, 0, 0xFEE00300, 4, 0x000C4500, None)  # INIT to all others
    assert memory(emu, 0xFEE00280) == b"\x04"


def test_a_piixs_bios_decode_is_set_by_a_hard_reset() -> None:
    hints = struct.pack("<HHHH", 0x8086, 0x7100, 0x8086, 0x7110)  # 430TX, PIIX4
    emu = bios_emu.BiosEmulator(rom(HALT), hints=hints)
    isa = emu.pci_devices[(7, 0)]
    assert isa[0x4E] == 0x03  # XBCS
    emu.cf9_resets_in_place = 4
    isa[0x4E] = 0xC7
    emu._out(emu.uc, 0xCF9, 1, 0x04, None)  # (a soft reset keeps it)
    assert isa[0x4E] == 0xC7
    emu._out(emu.uc, 0xCF9, 1, 0x06, None)
    assert isa[0x4E] == 0x03


def test_the_wd76c10s_registers_are_open_while_unlocked() -> None:
    emu = bios_emu.BiosEmulator(marked(bios_emu.WD76C10_UNLOCK))
    emu._out(emu.uc, 0x5872, 2, 0x1234, None)
    assert emu._in(emu.uc, 0x5872, 2, None) == 0xFFFF
    emu._out(emu.uc, 0xF073, 1, 0xDA, None)
    assert emu._in(emu.uc, 0x5872, 2, None) == 0
    emu._out(emu.uc, 0x5872, 2, 0x0FFF, None)  # (Quadtel 3.05 shifts its bank bits out)
    assert emu._in(emu.uc, 0x5872, 2, None) == 0x0FFF
    emu._out(emu.uc, 0xF073, 1, 0x00, None)
    assert emu._in(emu.uc, 0x5872, 2, None) == 0xFFFF


def test_a_read_of_port_efh_resets_the_cpu_on_a_scamp_board() -> None:
    emu = bios_emu.BiosEmulator(rom(HALT))
    emu.kbc_reset_in_place = True
    emu._in(emu.uc, 0xEF, 1, None)
    assert not emu.cpu_reset_pending  # (no index written to ECh: another chipset)
    emu._out(emu.uc, 0xEC, 1, 0x03, None)
    emu._in(emu.uc, 0xEF, 1, None)
    assert emu.cpu_reset_pending


@pytest.fixture
def started(monkeypatch: pytest.MonkeyPatch) -> list[bios_emu.BiosEmulator]:
    """The emulators a setup class starts, none of which runs: each shows nothing."""
    emulators: list[bios_emu.BiosEmulator] = []

    def run(self: bios_emu.BiosEmulator, *_args: int) -> Screen:
        emulators.append(self)
        return Screen()

    monkeypatch.setattr(bios_emu.BiosEmulator, "run", run)
    return emulators


def test_mylexs_post_cannot_write_to_its_rom(started: list) -> None:
    # (it has its stack pointer at tables of return addresses in F000, and pushes)
    with pytest.raises(ValueError):
        mylex_setup.MylexSetup(marked(b"MYLEX", b"key to run SETUP", b"SHADOW"))
    assert all(started[0].protected[12:])


def test_a_wd7600_boards_own_vga_bios_is_left_out(started: list) -> None:
    unlock = bios_emu.WD76C10_UNLOCK
    image = b"\x55\xaa\x40" + bytes(0xFFFD) + marked(b"Quadtel", b"Main Menu Setup/", unlock)
    with pytest.raises(ValueError):
        quadtel_setup.QuadtelSetup(image)
    assert memory(started[0], 0xE0000, 2) == b"\xff\xff"


def test_only_a_vga_bios_in_front_is_left_out() -> None:
    image = b"\x55\xaa\x40" + bytes(0xFFFD) + rom(HALT)
    assert bios_emu.without_own_vga(image) == b"\xff" * 0x8000 + image[0x8000:]
    assert bios_emu.without_own_vga(rom(HALT)) == rom(HALT)


def test_philips_setup_is_asked_for_again_and_put_in_english(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    image = marked(b"Philips ROM BIOS Version 2.71", b"Award Software", b"BIOS Version 3.0")
    assert not award_emu_setup.is_early_award(image)
    typed: list[list[int]] = []

    def shown(self: bios_emu.BiosEmulator, *_args: int) -> Screen:
        self.stopped_reason = "polling the keyboard"
        texts = (b"RUN SETUP!", b"<F3> to enter SETUP", b"<F3> to enter SETUP", b"<F3> - Write")
        turn = min(len(typed) + bool(turns), 3)
        turns.append(turn)
        screen = Screen()
        screen.write(0, 0, texts[turn], 0x07)
        return screen

    turns: list[int] = []
    monkeypatch.setattr(bios_emu.BiosEmulator, "run", shown)
    monkeypatch.setattr(bios_emu.BiosEmulator, "resume", shown)
    monkeypatch.setattr(
        bios_emu.BiosEmulator, "press_keys", lambda self, keys, **_options: typed.append(keys)
    )
    prompt_setup.PromptSetup(image)
    f3 = [0x3D, 0xBD]  # (its POST loses the first key)
    assert typed == [f3, f3, prompt_setup.UP, prompt_setup.PLUS]


def test_dells_setups_are_told_apart() -> None:
    dell, version = bios_emu.DELL_MARK, b"Phoenix ROM BIOS PLUS Version 1.10"
    assert dell_setup.is_dell_phoenix(marked(dell, version))
    assert dell_setup.is_dell_phoenix(marked(dell, bios_emu.BX_BOOT_ACCESS))  # (packed)
    assert dell_setup.is_dell_phoenix(marked(b"Dell System E", bios_emu.BX_BOOT_ACCESS))
    paged = marked(dell, version, b"Alt-P next")  # (PowerEdge EL 5133)
    assert not dell_setup.is_dell_phoenix(paged) and dell_setup.is_dell_paged(paged)
    # (PowerEdge 2300: a 440BX, its texts packed)
    paged = marked(b"Dell System ", bios_emu.BX_BOOT_ACCESS, dell_setup.ALT_P_PACKED)
    assert not dell_setup.is_dell_phoenix(paged) and dell_setup.is_dell_paged(paged)


def test_dells_paged_setup_takes_f2_at_an_error(monkeypatch: pytest.MonkeyPatch) -> None:
    def shown(text_shown: bytes) -> Screen:
        out = Screen()
        out.write(0, 0, text_shown, 0x07)
        return out

    typed: list[list[int]] = []
    later = [shown(b"F2 to run the setup utility"), shown(b"Page 1 of 2")]

    class Emulator(types.SimpleNamespace):
        def __init__(self, *_args: object, **_options: object) -> None:
            super().__init__(stopped_reason="waiting for a key")

        def press_keys(self, keys: list[int], **_options: object) -> None:
            typed.append(keys)

        def run(self, *_args: int) -> Screen:
            return shown(b"16384K Extended Memory")

        def resume(self) -> Screen:
            return later.pop(0)

    monkeypatch.setattr(bios_emu, "BiosEmulator", Emulator)
    assert dell_setup.DellPagedSetup(marked(b"Alt-P next")).pages == 2
    assert typed == [dell_setup.CTRL_ALT_ENTER, dell_setup.F2]


def test_an_express_bios_without_a_prompt_runs_again_with_its_clock_unset(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    runs = []

    def post(_rom: bytes, cmos: bytes, hours: int | None = None) -> tuple:
        runs.append((cmos[0x04], hours))
        reason = "waiting for a key" if hours is not None else "booting (INT 19h)"
        return types.SimpleNamespace(stopped_reason=reason, video_mode=3), hours is not None

    menu = Screen()
    menu.write(0, 0, intelexp_setup.MENUS[0].encode(), 0x07)
    monkeypatch.setattr(intelexp_setup.IntelExpressSetup, "_post", staticmethod(post))
    monkeypatch.setattr(intelexp_setup, "current_screen", lambda emu: menu)
    intelexp_setup.IntelExpressSetup(marked(intelexp_setup.SIGNATURE))
    hours = ami_setup.default_cmos()[0x04]
    assert runs == [(hours, None), (0xFF, hours)]


def test_the_express_flash_answers_below_4_gb_too() -> None:
    hooks: list[tuple[int, int]] = []
    uc = types.SimpleNamespace(hook_add=lambda _k, _f, _user, *span: hooks.append(span))
    intelexp_setup.Flash(types.SimpleNamespace(uc=uc))  # type: ignore[arg-type]
    assert hooks == [(0xC0000, 0xFFFFF), (0xFFF00000, 0xFFFFFFFF)]


def _pam_after(emu: bios_emu.BiosEmulator, address: int, *writes: tuple[int, int]) -> list[int]:
    emu.pci_addr = address
    for register, value in writes:
        emu.pci_addr = address | register & 0xFC
        emu._pci_write(0xCFC + (register & 3), 1, value)
    return list(emu.pam)


def test_microns_samurai_shadows_and_resets_by_its_host_bridge() -> None:
    image = bytearray(rom(HALT))
    image[0x8000 : 0x8000 + len(bios_emu.SAMURAI)] = bios_emu.SAMURAI
    emu = bios_emu.BiosEmulator(bytes(image))
    assert emu.pci_devices[(1, 0)][2:4] == b"\x10\x71"
    host = 0x8000C000  # 0:18h.0: a nibble per 32 KB, bit 0 writes the RAM, bit 1 reads it
    assert _pam_after(emu, host, (0x5C, 0x63), (0x5F, 0x66)) == [0x10, 0x33, 0x11, 0, 0, 0, 0]
    assert _pam_after(emu, host, (0x5C, 0xCC), (0x5E, 0x5C)) == [0x10, 0, 0, 0, 0, 0, 0x22]
    emu.cf9_resets_in_place = 1
    _pam_after(emu, host, (0xCC, 0x02))
    assert not emu.cpu_reset_pending
    _pam_after(emu, host, (0xCC, 0x06))
    assert emu.cpu_reset_pending and emu.pci_devices[(0x18, 0)][0xCC] == 0x02


def test_the_recovery_boot_block_goes_below_the_bios() -> None:
    banks = [bytes((n,)) * 0x20000 for n in range(4)]
    assert phoenix_setup.bios_bank_last(b"".join(banks)) == b"".join(banks)
    banks[3] = banks[3][: -len(phoenix_setup.RECOVERY_CHECK)] + phoenix_setup.RECOVERY_CHECK
    assert phoenix_setup.bios_bank_last(b"".join(banks)) == b"".join(
        (banks[0], banks[1], banks[3], banks[2])
    )


def _champion(*patterns: bytes) -> bios_emu.BiosEmulator:
    table = "00e0400002000073 0a0f000f 00000000 00f0400002000073 a0f000f0".replace(" ", "")
    image = bytearray(rom(HALT))
    at = 0x8000
    for pattern in (bytes.fromhex(table), *patterns):
        image[at : at + len(pattern)] = pattern
        at += len(pattern) + 16
    return bios_emu.BiosEmulator(bytes(image))


def test_a_reliance_host_shadows_and_sizes_its_banks() -> None:
    emu = _champion()
    host = 0x80000000  # 71h-73h: two bits per 16 KB (73h: 32 KB), the lower one writes the RAM
    assert _pam_after(emu, host, (0x71, 0x0A), (0x72, 0xC4)) == [0, 0x11, 0, 0x20, 0x30, 0, 0]
    assert _pam_after(emu, host, (0x71, 0), (0x72, 0), (0x73, 0xA5)) == [0x10, 0, 0, 0, 0, 34, 34]

    assert emu.ram_top == 32 << 20
    _pam_after(emu, host, (0x81, 0x10), (0x90, 0x01))  # bank 0, set to 256 MB
    assert emu.row_aliased == 256 << 20
    _pam_after(emu, host, (0x81, 0x02), (0x90, 0x01))  # its size
    assert emu.row_aliased == 0 and emu.dram_saved is None
    _pam_after(emu, host, (0x90, 0x02))  # bank 1, which is empty
    assert emu.dram_saved is not None


def test_necs_server_board_panel_ram_cards_and_monitor() -> None:
    emu = _champion(bytes.fromhex("bac90cb002eeb0ff0ac0bac80cec"))

    def port(at: int, value: int | None = None) -> int:
        if value is not None:
            emu._out(emu.uc, at, 1, value, None)
        return emu._in(emu.uc, at, 1, None)

    assert port(0xCC8) & 0x80 == 0  # (the LCD is not busy)
    port(0xF498, 0x10)
    port(0xF499, 0x3D)
    assert port(0xF0F0) == 0 and port(0xF0F0, 0x5A) == 0x5A
    port(0xF499, 0x3C)
    assert port(0xF0F0) == 0  # (another page)
    assert port(0x78, 0xFE) == 0xFE and port(0x79) == 0
    port(0xCC5, 0x22)
    assert 0xC3 < port(0xCC6) < 0xDA  # (3.3 V, within POST's limits)


def test_a_reliance_bank_shows_its_ram_again_for_writes_too() -> None:
    # POST writes 0 to 0, sets bits at 32 MB and reads address 0 again
    code = bytes.fromhex(
        "6631c08ed8 66bb00000000 67668903 66bb00000002 6766c70300a50000".replace(" ", "")
    )
    code += bytes.fromhex("67a100000000") + b"\xa2" + struct.pack("<H", OUT)
    code += b"\x88\x26" + struct.pack("<H", OUT + 1) + HALT
    table = bytes.fromhex("00e04000020000730a0f000f0000000000f0400002000073a0f000f0")
    image = bytearray(rom(code))
    image[0x7000 : 0x7000 + len(table)] = table
    for end, seen in ((0x10, b"\x00\xa5"), (0x02, b"\x00\x00")):
        emu = bios_emu.BiosEmulator(bytes(image))
        _pam_after(emu, 0x80000000, (0x81, end), (0x90, 0x01))
        emu.uc.mem_map(0x2000000, 0x100000)
        emu.run(0xF000, 0xFFF0)
        assert memory(emu, OUT, 2) == seen


def test_port_92h_resets_the_cpu_when_bit_0_goes_up() -> None:
    emu = bios_emu.BiosEmulator(rom(HALT))
    emu.kbc_reset_in_place = True
    emu._out(emu.uc, 0x92, 1, 0x02, None)
    assert not emu.cpu_reset_pending
    emu._out(emu.uc, 0x92, 1, 0x03, None)
    assert emu.cpu_reset_pending
    assert emu._in(emu.uc, 0x92, 1, None) == 0x03
    emu.cpu_reset_pending = False
    emu._out(emu.uc, 0x92, 1, 0x01, None)  # (still set: no pulse)
    assert not emu.cpu_reset_pending


def test_necs_port_92h_has_a_slow_clock_in_bit_7() -> None:
    wait = b"\xe4\x92\xa8\x80\x74\xfa\xe4\x92\xa8\x80\x75\xfa"  # until set, until clear
    emu = bios_emu.BiosEmulator(rom(wait + HALT))
    emu.run(0xF000, 0xFFF0)
    assert emu.stopped_reason == "halted"
    other = bios_emu.BiosEmulator(rom(HALT))  # (no such wait: the bit stays clear)
    assert not any(other._in(other.uc, 0x92, 1, None) & 0x80 for _ in range(64))


def test_the_8042s_input_port_comes_after_a_dummy_read() -> None:
    emu = bios_emu.BiosEmulator(rom(HALT))
    emu._out(emu.uc, 0x64, 1, 0xC0, None)
    # (a read that does not wait sees it already, but does not take it away)
    assert emu._in(emu.uc, 0x60, 1, None) == emu.kbc_input_port
    status = [emu._in(emu.uc, 0x64, 1, None) for _ in range(4)]
    assert not status[0] & 1 and status[-1] & 1
    assert emu._in(emu.uc, 0x60, 1, None) == emu.kbc_input_port


def test_a_string_of_delay_port_writes_ends_at_once() -> None:
    writes = []
    code = DS0 + b"\xfc\xbe\x00\x10\xb9\x00\x08\xba\xed\x00\xf3\x6e"  # rep outsb, 800h bytes
    code += b"\x89\x36" + struct.pack("<H", OUT) + b"\x89\x0e" + struct.pack("<H", OUT + 2)
    emu = bios_emu.BiosEmulator(rom(code + HALT))
    ended = emu._end_delay_loop
    emu._end_delay_loop = lambda uc: (writes.append(1), ended(uc))[1]  # type: ignore
    emu.run(0xF000, 0xFFF0)
    assert struct.unpack("<HH", memory(emu, OUT, 4)) == (0x1800, 0)  # (SI and CX at the end)
    assert len(writes) < 8


def test_port_94h_shows_the_flash_chips_lower_half() -> None:
    lower = bytes((0x11,)) * 0x10000
    peek = b"\xb8\x00\xf0\x8e\xd8\xa0\x00\x80\x31\xdb\x8e\xdb"  # al = [F000:8000], DS = 0
    # (from RAM at 0:1000, as POST does: the ROM it came from is away meanwhile)
    body = b"\xe4\x94\x24\xf7\xe6\x94" + peek + store_al(OUT) + b"\xe4\x94\x0c\x08\xe6\x94"
    body += peek + store_al(OUT + 1) + HALT
    code = DS0 + b"".join(
        b"\xc6\x06" + struct.pack("<HB", 0x1000 + i, v) for i, v in enumerate(body)
    )
    code += b"\xea\x00\x10\x00\x00"
    upper = rom(code)[-0x10000:]
    assert not bios_emu.BiosEmulator(lower + upper).flash_half  # (its code is not in the ROM)
    emu = bios_emu.BiosEmulator(lower + upper[:0x100] + bios_emu.FLASH_HALF + upper[0x104:])
    emu.run(0xF000, 0xFFF0)
    assert memory(emu, OUT, 2) == bytes((0x11, upper[0x8000]))


def test_int_18h_without_a_disk_is_the_roms() -> None:
    main = bytearray(DS0 + set_vector(0x19, 0) + set_vector(0x18, 0) + b"\xcd\x19")
    base = len(DS0)
    size = len(set_vector(0x19, 0))
    struct.pack_into("<H", main, base + 4, CODE_AT + len(main))
    main += b"\xcd\x18" + HALT
    struct.pack_into("<H", main, base + size + 4, CODE_AT + len(main))
    main += text(b"NO DISK") + b"\xcf"
    emu = bios_emu.BiosEmulator(rom(bytes(main)))
    emu.run(0xF000, 0xFFF0)
    assert emu.stopped_reason == "booting (INT 19h)"
    emu = bios_emu.BiosEmulator(rom(bytes(main)))
    emu.boot_without_disk = True
    screen = emu.run(0xF000, 0xFFF0)
    assert emu.stopped_reason == "halted" and "NO DISK" in screen.text()


def test_necs_auto_setup_can_be_missing_from_the_file() -> None:
    post = b"Phoenix Technologies Press F1 to run Auto Setup Utility".ljust(0x10000, b"\0")
    assert phoenix_old_setup.auto_setup_missing(post)
    assert not phoenix_old_setup.is_old_phoenix(post)
    whole = b"Auto Setup Summary".ljust(0x10000, b"\0") + post
    assert not phoenix_old_setup.auto_setup_missing(whole)
    assert phoenix_old_setup.is_old_phoenix(whole)


def test_a_vlsi_scamp_shows_which_banks_hold_memory() -> None:
    # POST's probe: 5555h at 0, AAAAh at 1000h, then address 0 again, in one memory configuration
    def probe(mode: int, ram_mb: int) -> bytes:
        code = DS0 + b"\xb0\x03\xe6\xec\xb0" + bytes((mode,)) + b"\xe6\xed"
        code += b"\xb8\x55\x55\xa3\x00\x00\xf7\xd0\xa3\x00\x10\xa1\x00\x00\x89\xc3"
        code += b"\xb0\x03\xe6\xec\xb0\x05\xe6\xed"  # (banks 0 and 1 of 2 MB each)
        code += b"\x89\x1e" + struct.pack("<H", OUT) + HALT
        image = bytearray(rom(code))
        image[0x9000 : 0x9000 + len(bios_emu.SCAMP_BANKS)] = bios_emu.SCAMP_BANKS
        emu = bios_emu.BiosEmulator(bytes(image), ram_mb=ram_mb)
        emu.run(0xF000, 0xFFF0)
        return memory(emu, OUT, 2)

    assert probe(0x09, 4) == b"\xaa\xaa"  # 2 MB banks taken for 8 MB: seen again 4 KB on
    assert probe(0x09, 16) == b"\x55\x55"  # two banks of 8 MB
    assert probe(0x0B, 4) == b"\xff\xff"  # only banks 2 and 3: empty


def test_the_486s_test_registers_reach_its_cache_lines() -> None:
    def mov(kind: int, tr: int, gpr: int) -> bytes:  # (0F 26: to TRn, 0F 24: from it)
        return bytes((0x66, 0x0F, kind, 0xC0 | tr << 3 | gpr))

    def tr5(value: int) -> bytes:
        return b"\x66\xbe" + struct.pack("<I", value) + mov(0x26, 5, 6)  # mov esi,value

    code = DS0 + b"\x66\xb8" + struct.pack("<I", 0x12345678)  # mov eax,12345678h
    code += tr5(0x8) + mov(0x26, 3, 0)  # doubleword 2 of the fill buffer
    code += b"\x66\xba" + struct.pack("<I", 0x400) + mov(0x26, 4, 2)  # TR4 = 400h (valid)
    code += tr5(0x11) + b"\x66\x31\xd2" + mov(0x26, 4, 2)  # written to a line; TR4 = 0
    code += tr5(0x12) + tr5(0x8) + mov(0x24, 3, 3) + mov(0x24, 4, 1)  # read back
    code += b"\x66\x89\x1e" + struct.pack("<H", OUT) + b"\x66\x89\x0e" + struct.pack("<H", OUT + 4)
    emu = bios_emu.BiosEmulator(rom(code + HALT))
    emu.run(0xF000, 0xFFF0)
    assert emu.stopped_reason == "halted"
    assert struct.unpack("<2I", memory(emu, OUT, 8)) == (0x12345678, 0x400)


def test_code_in_the_486s_cache_lines_can_run() -> None:
    def mov(tr: int) -> bytes:  # mov TRn,eax
        return bytes((0x66, 0x0F, 0x26, 0xC0 | tr << 3))

    def load(value: int) -> bytes:
        return b"\x66\xb8" + struct.pack("<I", value)

    code = DS0
    for offset in (0, 4, 8, 12):  # the fill buffer: inc bx, three times nop
        code += load(offset) + mov(5) + load(0x90909043) + mov(3)
    code += load(0x80000 | 0x400) + mov(4) + load(0x21) + mov(5)  # line 80020h, valid
    code += b"\x31\xdb\xb8\x00\x80\x8e\xc0\x26\xc6\x06\x30\x00\xcb"  # bx = 0 ; its end: retf
    code += b"\x9a\x20\x00\x00\x80\x89\x1e" + struct.pack("<H", OUT) + HALT  # call 8000:0020
    emu = bios_emu.BiosEmulator(rom(code))
    emu.cached_code = True
    emu.run(0xF000, 0xFFF0)
    assert (emu.stopped_reason, memory(emu, OUT, 2)) == ("halted", b"\x04\x00")


@pytest.mark.parametrize("paged, shown", ((True, " B"), (False, "AB")))
def test_text_pages_are_kept_apart(paged: bool, shown: str) -> None:
    def put(page: int, col: int, char: bytes) -> bytes:  # cursor, then the character in white
        code = b"\xb7" + bytes((page,)) + b"\xba" + bytes((col, 1)) + b"\xb4\x02\xcd\x10"
        return code + b"\xb3\x0f\xb9\x01\x00\xb0" + char + b"\xb4\x09\xcd\x10"

    code = DS0 + b"\xb8\x03\x00\xcd\x10" + put(0, 0, b"A") + put(1, 1, b"B")
    code += b"\xb8\x01\x05\xcd\x10"  # show page 1
    code += b"\xb4\x0f\xcd\x10\x88\x3e" + struct.pack("<H", OUT) + HALT
    emu = bios_emu.BiosEmulator(rom(code))
    emu.text_pages = paged
    screen = emu.run(0xF000, 0xFFF0)
    assert screen.text().split("\n")[1][:2] == shown
    assert memory(emu, OUT)[0] == paged


@pytest.mark.parametrize("own", (True, False))
def test_a_roms_own_memory_size_service_can_answer(own: bool) -> None:
    handler = CODE_AT + 0x80
    code = DS0 + b"\xc7\x06\x48\x00" + struct.pack("<H", handler)  # the vector of INT 12h
    code += b"\xc7\x06\x4a\x00\x00\xf0\xcd\x12\xa3" + struct.pack("<H", OUT) + HALT
    emu = bios_emu.BiosEmulator(rom(code.ljust(0x80, b"\x90") + b"\xb8\x34\x12\xcf"))
    if own:
        emu.rom_services = frozenset((0x12,))
    emu.run(0xF000, 0xFFF0)
    assert (memory(emu, OUT, 2) == b"\x34\x12") == own


def test_the_read_back_command_gives_status_and_count_of_channel_0() -> None:
    emu = bios_emu.BiosEmulator(rom(HALT))
    emu._out(emu.uc, 0x43, 1, 0x36, None)  # channel 0: both bytes, mode 3
    emu._out(emu.uc, 0x40, 1, 0, None)
    emu._out(emu.uc, 0x40, 1, 0, None)
    seen = set()
    for _ in range(4000):
        emu._out(emu.uc, 0x43, 1, 0xC2, None)
        status, low, high = (emu._in(emu.uc, 0x40, 1, None) for _ in range(3))
        assert status & 0x7F == 0x36  # (its mode as it was written)
        seen.add((status >> 7, high >> 7))
    assert seen == {(0, 0), (0, 1), (1, 0), (1, 1)}  # output and count both go round


def test_a_loop_in_step_with_the_refresh_bit_ends_with_a_vl82c480() -> None:
    # in al,61h / test al,10h / jz done / in al,61h / jmp: always the same half of the bit
    loop = b"\xe4\x61\xa8\x10\x74\x04\xe4\x61\xeb\xf6"

    def run(first: bytes, name: bytes) -> str:
        image = bytearray(rom(first + loop + HALT))
        image[0x9000 : 0x9000 + len(name)] = name
        emu = bios_emu.BiosEmulator(bytes(image), max_instructions=100_000)
        emu.run(0xF000, 0xFFF0)
        return emu.stopped_reason

    firsts = (b"", b"\xe4\x61")  # (one of them begins in the wrong half)
    assert [run(first, b"82C480") for first in firsts] == ["halted"] * 2
    assert [run(first, b"82C311") for first in firsts].count("halted") == 1


def test_the_vl82c480s_direct_access_mode_hides_the_dram() -> None:
    def direct(value: int, name: bytes) -> bytes:
        # [600h] = 5555h ; register 19h = value ; BX = [600h] ; register 19h = 0 ; [OUT] = BX
        code = DS0 + b"\xc7\x06\x00\x06\x55\x55\xb0\x19\xe6\xec\xb0" + bytes((value,))
        code += b"\xe6\xed\x8b\x1e\x00\x06\xb0\x19\xe6\xec\xb0\x00\xe6\xed"
        code += b"\x89\x1e" + struct.pack("<H", OUT) + HALT
        image = bytearray(rom(code))
        image[0x9000 : 0x9000 + len(name)] = name
        emu = bios_emu.BiosEmulator(bytes(image))
        emu.run(0xF000, 0xFFF0)
        return memory(emu, OUT, 2)

    assert direct(0x07, b"82C480") == b"\xff\xff"  # (there is no cache RAM to answer)
    assert direct(0x03, b"82C480") == b"\x55\x55"
    assert direct(0x07, b"82C311") == b"\x55\x55"


def test_a_post_can_start_in_the_alias_below_4_gb() -> None:
    # a near jump at the reset vector: CS keeps its reset base
    image = bytearray(rom(b""))
    image[0xFFF0:0xFFF3] = b"\xe9" + struct.pack("<H", (CODE_AT - 0xFFF3) & 0xFFFF)
    image[CODE_AT : CODE_AT + len(HALT)] = HALT
    for alias, base in ((False, 0xF0000), (True, 0xFFFF0000)):
        emu = bios_emu.BiosEmulator(bytes(image))
        emu.alias_start = alias
        emu.run(0xF000, 0xFFF0)
        assert emu.stopped_reason == "halted"
        assert emu._code_address() == base + CODE_AT + len(HALT)


def test_the_386_cards_second_pit_is_held_back_by_the_refresh() -> None:
    timer = ncr_setup.SpeedTimer()
    timer.write(0x4B, 0xB0)  # channel 2, both bytes, mode 0
    timer.write(0x4A, 0xFF)
    timer.write(0x4A, 0xFF)
    timer.write(0x4B, 0x80)  # latched
    count = timer.read(0x4A) | timer.read(0x4A) << 8
    assert 548 <= 0xFFFF - count <= 966  # (what POST takes for a CPU slowed down as it should be)
    timer.write(0x4B, 0x10)  # channel 0, low byte only: runs down with each latch
    timer.write(0x48, 0xFF)
    seen = []
    for _ in range(3):
        timer.write(0x4B, 0x00)
        seen.append(timer.read(0x48))
    assert seen == [0xFF - ncr_setup.SLOW_TICKS * n for n in (1, 2, 3)]
    timer.write(0x69, 0x05)
    assert timer.read(0x69) == 5


def test_a_micro_channel_phoenix_has_its_setup_on_a_disk() -> None:
    post = b"Phoenix 80386 ROM BIOS CMOS POS INITIALIZATION UTILITY".ljust(0x10000, b"\0")
    note = b"only when the setup disk cannot be used"
    assert not phoenix_old_setup.micro_channel_setup_disk(post)
    assert phoenix_old_setup.micro_channel_setup_disk(post[: -len(note)] + note)
    assert not phoenix_old_setup.is_old_phoenix(post[: -len(note)] + note)


class Pages:
    """A setup that shows the next of some screens after each key."""

    def __init__(self, pages: list[str]):
        self.pages, self.at, self.typed = pages, 0, [0]
        self.stopped_reason = "waiting for a key"

    def screen(self) -> Screen:
        screen = Screen()
        screen.write(4, 1, self.pages[min(self.at, len(self.pages) - 1)].encode(), 7)
        return screen

    def press_keys(self, keys: list[int]) -> None:
        self.typed = keys

    def resume(self) -> Screen:
        self.at += 1
        return self.screen()


def test_ampros_extended_pages_follow_the_standard_one() -> None:
    emu = Pages(["Standard Setup", "CONTINUE WITH EXTENDED SETUP ? Y/N", "Options", "SCSI"])
    setup = object.__new__(award_emu_setup.AwardEmu)
    setup.kind, setup.emu, setup.main = "extended", emu, emu.screen()  # type: ignore[assignment]
    assert [title for title, _, _ in setup.screens()] == ["Standard Setup", "Options", "SCSI"]


def test_awards_486_extended_page_opens_with_f3() -> None:
    emu = Pages(["CMOS SETUP  F3 EXTENDED SETUP", "SHADOW EXTENDED SETUP"])
    setup = object.__new__(award_emu_setup.AwardEmu)
    setup.kind, setup.emu, setup.main = "single", emu, emu.screen()  # type: ignore[assignment]
    assert [title for title, _, _ in setup.screens()] == ["CMOS SETUP", "EXTENDED SETUP"]
    assert emu.typed == [0x3D, 0xBD]


def test_a_driver_can_let_a_poll_have_the_keyboards_reply_before_irq_1() -> None:
    emu = bios_emu.BiosEmulator(rom(HALT))
    emu._out(emu.uc, 0x60, 1, 0xED, None)  # (set the LEDs: acknowledged)
    assert emu.kbc_queue == [0xFA] and emu.reply_grace == 0
    emu.keyboard_grace = 16
    emu._out(emu.uc, 0x60, 1, 0x00, None)
    assert emu.kbc_queue == [0xFA] and emu.reply_grace == 16


def _sis_phoenix_board(code: bytes = HALT) -> bios_emu.BiosEmulator:
    """A PhoenixBIOS on a SiS 96x south bridge whose boot block sets the ACPI base F000h."""
    image = bytearray(rom(code))
    image[0x8000 : 0x8000 + len(bios_emu.SIS_PHOENIX)] = bios_emu.SIS_PHOENIX
    emu = bios_emu.BiosEmulator(bytes(image))
    _pci_byte(emu, 0x75, 0xF0, slot=2)
    return emu


def test_a_sis_96x_resets_the_cpu_through_its_init_register() -> None:
    emu = _sis_phoenix_board()
    emu.cf9_resets_in_place = 1
    _pci_byte(emu, 0x71, 0x10)  # F0000-FFFFF read from the RAM
    _pci_byte(emu, 0x73, 0x10)  # and written
    assert emu.pam[0] == 0x30
    _pci_byte(emu, 0x46, 0x40, slot=2)
    assert not emu.cpu_reset_pending
    _pci_byte(emu, 0x46, 0xC0, slot=2)
    assert emu.cpu_reset_pending and not any(emu.pam)
    assert emu.pci_devices[(2, 0)][0x46] == 0


def test_a_sis_96xs_acpi_registers() -> None:
    emu = _sis_phoenix_board()
    emu.pm_regs[0x40] = 0x21  # LEG_STS: cleared by writing ones
    emu._out(emu.uc, 0xF040, 1, 0x20, None)
    assert emu._in(emu.uc, 0xF040, 1, None) == 0x01
    emu._out(emu.uc, 0xF068, 2, 0x2001, None)  # GPIO 0 and 13 inputs: high
    assert emu._in(emu.uc, 0xF064, 2, None) == 0x2001
    assert emu._in(emu.uc, 0xF061, 1, None) == 0x80  # switched on by the power button
    assert emu._in(emu.uc, 0xA044, 1, None) == 0  # the audio codec is not busy


def test_a_sis_96x_shows_its_cmos_banks_at_ports_70h_and_71h() -> None:
    emu = _sis_phoenix_board()
    clock = emu.cmos[4]

    def cell(value: int | None = None) -> int:
        emu._out(emu.uc, 0x70, 1, 0x04, None)
        if value is not None:
            emu._out(emu.uc, 0x71, 1, value, None)
        return emu._in(emu.uc, 0x71, 1, None)

    _pci_byte(emu, 0x48, 0x80, slot=2)  # the upper 128 bytes
    assert cell(0xDB) == 0xDB and emu.cmos_hi[4] == 0xDB
    _pci_byte(emu, 0x48, 0x40, slot=2)  # the power control registers
    assert cell(0x55) == 0x55 and emu.cmos_hi[4] == 0xDB
    _pci_byte(emu, 0x48, 0x10, slot=2)
    assert cell() == clock == emu.cmos[4]


def test_a_keyboard_switched_off_after_its_reset_answers_later() -> None:
    # INT 09h stores what it reads at OUT; FFh to the keyboard, FAh read, then off (ADh), the
    # controller's buffer read as empty, on again (AEh) and interrupts on
    code = bytearray(DS0 + set_vector(9, 0) + b"\xb0\xff\xe6\x60\xe4\x60\x90" * 1)
    code[-3:] = b"\xb0\xad\xe6\x64\xe4\x60" + store_al(OUT + 1)
    code += b"\xe4\x64\x24\x01" + store_al(OUT + 2) + b"\xb0\xae\xe6\x64\xfb"
    code += b"\xb9\x00\x20\x90\xe2\xfd" + HALT  # a wait
    struct.pack_into("<H", code, len(DS0) + 4, CODE_AT + len(code))
    code += b"\xe4\x60" + store_al(OUT) + b"\xb0\x20\xe6\x20\xcf"
    emu = bios_emu.BiosEmulator(rom(bytes(code)))
    emu.pic_mask = 0
    emu.kbc_command_byte |= 1
    emu.run(0xF000, 0xFFF0)
    assert memory(emu, OUT, 3) == b"\xaa\xfa\x00"


def _board(marker: bytes, ram_mb: int = 32) -> bios_emu.BiosEmulator:
    """An emulator whose ROM holds the bytes a chip is known by."""
    image = bytearray(rom(HALT))
    image[0x8000 : 0x8000 + len(marker)] = marker
    return bios_emu.BiosEmulator(bytes(image), ram_mb=ram_mb)


def test_alrs_evolution_opens_a20_in_its_register_0c30h() -> None:
    emu = _board(bios_emu.ALR_A20)
    emu._out(emu.uc, 0x64, 1, 0xD1, None)
    emu._out(emu.uc, 0x60, 1, 0xDD, None)  # closed by the 8042
    assert not emu.a20
    emu._out(emu.uc, 0xC30, 1, 0x01, None)
    assert emu.a20
    emu._out(emu.uc, 0xC30, 1, 0xFE, None)
    assert not emu.a20 and emu._in(emu.uc, 0xC30, 1, None) == 0xFE


def test_a_saturn_host_is_known_by_the_scan_for_it() -> None:
    names = struct.pack("<HHHH", 0x8086, 0x04A3, 0x8086, 0x0482)  # (generic tables)
    assert _board(names).pci_devices[(0, 0)][2:4] == b"\xa3\x04"
    emu = _board(names + bios_emu.SATURN_SCAN)
    assert emu.pci_devices[(0, 0)][2:4] == b"\x83\x04"
    assert emu.pci_devices[(2, 0)][2:4] == b"\x82\x04"


def test_a_wd76c10s_register_fc72h_flips_bit_15() -> None:
    emu = _board(bios_emu.WD76C10_UNLOCK)
    assert emu._in(emu.uc, 0xFC72, 2, None) == 0xFFFF  # locked
    emu._out(emu.uc, 0xF073, 1, 0xDA, None)
    first, second = (emu._in(emu.uc, 0xFC72, 2, None) for _ in range(2))
    assert first ^ second == 0x8000 and first & second & 1


def test_an_attribute_ram_takes_memory_writes_in_its_mode() -> None:
    def out(port: int, value: int) -> bytes:
        return b"\xba" + struct.pack("<H", port) + b"\xb0" + bytes((value, 0xEE))

    store = b"\xc6\x06\x00\x80"  # mov byte [8000h], ... (its second 32 KB)
    code = DS0 + store + b"\x11"
    code += out(0xC01, 1) + out(0xC0D, 0x7F) + store + b"\x22"  # stores 7Fh for them
    code += out(0xC0D, 0) + out(0xC01, 3) + store + b"\x33"  # fetches it
    code += b"\xba\x0d\x0c\xec\x88\xc3"  # (to bl)
    code += out(0xC01, 0) + b"\x88\xd8" + store_al(OUT) + HALT
    image = bytearray(rom(code))
    image[0x9000 : 0x9000 + len(bios_emu.ATTRIBUTE_RAM)] = bios_emu.ATTRIBUTE_RAM
    emu = bios_emu.BiosEmulator(bytes(image))
    emu.run(0xF000, 0xFFF0)
    assert memory(emu, OUT) == b"\x7f"
    assert memory(emu, 0x8000) == b"\x11"  # the memory itself did not take them


def test_an_smi_through_the_sis_command_port_runs_a_handler_above_1_mb() -> None:
    emu = _sis_phoenix_board(DS0 + b"\xba\x48\xf0\xb0\x01\xee" + store_al(OUT) + HALT)
    emu.smbase = 0xF00000
    emu.uc.mem_write(0xF08000, b"\x2e\xc6\x06\x00\x90\x5a\x0f\xaa")  # mov cs:[9000h],5Ah ; rsm
    emu._out(emu.uc, 0xF048, 1, 0x01, None)
    assert not emu.smi_pending  # not enabled
    emu._out(emu.uc, 0xF042, 1, 0x21, None)
    emu.run(0xF000, 0xFFF0)
    assert emu.pm_regs[0x40] & 0x21 == 0x21 and memory(emu, OUT) == b"\x01"
    assert memory(emu, 0xF09000) == b"\x5a" and emu.stopped_reason == "halted"
    state = int.from_bytes(memory(emu, 0xF08000 + bios_emu.SMM_IO_STATE, 4), "little")
    assert state == 0xF048 << 16 | 1 << 1 | 1
    assert memory(emu, 0xF08000 + bios_emu.SMM_REVISION, 4) == b"\x04\x00\x03\x00"


def test_old_phoenix_prompts_and_page_hints() -> None:
    assert phoenix_old_setup.CTRL_ALT_S_HINT.search("continue, ... and Ctrl-Alt-S to enter setup")
    assert phoenix_old_setup.CTRL_ALT_S_HINT.search("Press [Ctrl] [Alt] [S]")
    banner = "- Press Ctrl-Alt-S for system setup. -"  # (F2 at the error pause)
    assert not phoenix_old_setup.CTRL_ALT_S_HINT.search(banner)
    for word in ("PgUp", "PgDn"):
        text = 'PgUp/PgDn for "Memory Options Control ".'
        hint = re.search(word + phoenix_old_setup.HINT, text)
        assert hint and hint["page"] == "Memory Options Control"
    hint = re.search("PgUp" + phoenix_old_setup.HINT, "PgUp for special options")
    assert hint and hint["what"] == "special"


def test_siemens_nixdorfs_pages_are_named_below_cmos_setup() -> None:
    text = "      CMOS Setup      \n     System Security Options    \n  Time"
    page = phoenix_old_setup.SNI_PAGE.search(text)
    assert page and page.group(1) == "System Security Options"
    assert phoenix_old_setup.in_setup(text)
    assert not phoenix_old_setup.in_setup("Press F2 for CMOS Setup now")


def test_a_pcd_5t_has_its_neptune_host_and_the_eisa_bridge_beside_it() -> None:
    devices = _board(bios_emu.NX_EISA_ACCESS).pci_devices
    assert {key: bytes(cfg[:4]) for key, cfg in devices.items()} == {
        (0, 0): b"\x86\x80\xa3\x04",
        (1, 0): b"\x86\x80\x82\x04",
    }


def test_a_long_error_beep_is_cut_short() -> None:
    # the gate open, "mov al,B6h / out 43h,al", the count 4A9h, 24000 changes of its high byte
    code = b"\xb0\x03\xe6\x61\xb0\xb6\xe6\x43\xb0\xa9\xe6\x42\xb0\x04\xe6\x42\xb9\xc0\x5d"
    code += bios_emu.BEEP_WAIT + HALT  # (loops back to its first byte)
    emu = bios_emu.BiosEmulator(rom(code), max_instructions=20_000_000)
    emu.run(0xF000, 0xFFF0)
    assert emu.stopped_reason == "halted"


def test_a_recovery_jumper_at_port_78h_is_not_set() -> None:
    for code, bit in zip(bios_emu.RECOVERY_JUMPER, (0x80, 0x20, 0x80), strict=True):
        emu = _board(code)
        assert not emu._in(emu.uc, 0x78, 1, None) & bit
    emu = _board(b"")
    assert emu._in(emu.uc, 0x78, 1, None) == 0xFF


def test_register_11h_shows_the_copy_post_made_of_e0000() -> None:
    for marker, shown in ((b"", True), (bios_emu.E000_COPY, False)):  # (the ROM's top or not)
        emu = _board(marker)
        emu.uc.mem_write(0xE0000, b"setup")
        emu._e000_rom(0xAA)
        assert (memory(emu, 0xE0000, 5) != b"setup") is shown


def test_page_titles_between_rows_of_asterisks() -> None:
    title = phoenix_old_setup.TITLE.search("*************** Advanced CMOS setup **************")
    assert title and title.group(1) == "Advanced CMOS setup"
    title = phoenix_old_setup.TITLE.search("   ** Standard System Parameters **   ")
    assert title and title.group(1) == "Standard System Parameters"


def test_a_sis_6205_on_the_board_brings_its_own_video_bios() -> None:
    image = bytearray(rom(HALT))
    image[0x8000:0x8004] = struct.pack("<HH", 0x1039, 0x5511)
    emu = bios_emu.BiosEmulator(bytes(image))
    assert (0x13, 0) not in emu.pci_devices and memory(emu, 0xC0000, 2) == b"\x55\xaa"
    image[0x8010:0x8015] = bios_emu.SIS_6205_AT_13
    emu = bios_emu.BiosEmulator(bytes(image))
    assert emu.pci_devices[(0x13, 0)][0:4] == struct.pack("<HH", 0x1039, 0x0205)
    assert memory(emu, 0xC0000, 2) == bytes(2)  # (nothing there until POST unpacks it)
    # unpacked, it covers the emulator's fonts too: INT 10h names those of that BIOS then
    emu.uc.mem_write(0xC0000, (bytes(0x464D) + bios_emu.FONTS[8]).ljust(0x8000, b"\0"))
    assert [emu._font_addr(h) for h in (8, 14, 16)] == [0xC464D, 0xC4E4D, 0xC5C4D]


def test_an_stpc_client_has_its_shadow_registers_behind_22h() -> None:
    image = bytearray(rom(HALT))
    image[0x8000 : 0x8000 + len(bios_emu.STPC_TABLE)] = bios_emu.STPC_TABLE
    emu = bios_emu.BiosEmulator(bytes(image))
    ids = {at: bytes(cfg[0:4]) for at, cfg in emu.pci_devices.items()}
    assert ids == {(11, 0): b"\x0e\x10\x64\x05", (12, 0): b"\x0e\x10\xcc\x55"}
    for index, value in ((0x25, 0x01), (0x27, 0xAA), (0x28, 0x03)):
        emu._out(emu.uc, 0x22, 1, index, None)
        emu._out(emu.uc, 0x23, 1, value, None)
        assert emu._in(emu.uc, 0x23, 1, None) == value
    # C0000 written to the RAM only, E0000-EFFFF read from it, F0000-FFFFF both
    assert bytes(emu.pam[0:7]) == bytes([0x30, 0x02, 0, 0, 0, 0x11, 0x11])
    emu._out(emu.uc, 0x22, 1, 0xFE, None)
    assert emu._in(emu.uc, 0x23, 1, None) == 0x1A  # ("STPC Client")


def test_another_chipsets_register_table_is_no_stpc_client() -> None:
    image = bytearray(rom(HALT))
    table = bytes.fromhex("250000 260000 270000 280000 340000 3500BE")
    image[0x8000 : 0x8000 + len(table)] = table
    emu = bios_emu.BiosEmulator(bytes(image))
    assert not emu.stpc and (12, 0) not in emu.pci_devices


def test_an_stpc_client_has_no_cpuid() -> None:
    image = bytearray(rom(HALT))
    test, at = bios_emu.CPUID_TEST, 0x23476
    for stpc in (False, True):
        if stpc:
            image[0x8000 : 0x8000 + len(bios_emu.STPC_TABLE)] = bios_emu.STPC_TABLE
        emu = bios_emu.BiosEmulator(bytes(image))
        for _ in range(2):  # (again when POST starts over and unpacks its module anew)
            emu.uc.mem_write(at, test)
            emu._out(emu.uc, 0x80, 1, 0x08, None)
            patched = test[:10] + b"\xeb" + test[11:]  # the je for "no CPUID" always taken
            assert memory(emu, at, len(test)) == (patched if stpc else test)


def test_a_sis_5511_has_its_shadow_registers_at_80h_to_86h() -> None:
    image = bytearray(rom(HALT))
    image[0x8000:0x8004] = struct.pack("<HH", 0x1039, 0x5511)
    emu = bios_emu.BiosEmulator(bytes(image))
    ids = {at: struct.unpack_from("<H", cfg, 2)[0] for at, cfg in emu.pci_devices.items()}
    assert ids == {(0, 0): 0x5511, (1, 0): 0x0008, (1, 1): 0x5513}
    write_config(emu, 0x76, 0x80)  # (a DRAM bank's size here)
    assert emu.pam[0] == 0x00
    write_config(emu, 0x86, 0xA0)  # F0000-FFFFF read from and written to the RAM
    write_config(emu, 0x84, 0xAA)  # E0000-E7FFF too
    assert emu.pam_valid and emu.pam[0] == 0x30 and emu.pam[5] == 0x33
    assert "5511" in bios_emu.EMULATED


def test_a_keyboard_controllers_pin_commands_are_answered() -> None:
    emu = bios_emu.BiosEmulator(rom(HALT))
    for command in (0xC4, 0xC5, 0xCC, 0xCD):  # (C5h / CDh: aio45, around its flash chip)
        emu.kbc_queue = []
        emu._kbc_command(command)
        assert emu.kbc_queue == [0x00]


def test_the_clock_generator_names_its_vendor_and_device() -> None:
    emu = bios_emu.BiosEmulator(rom(HALT))
    emu.smbus_base = 0x400
    emu._smbus_write(4, 0xD3)  # a block read, byte by byte
    emu._smbus_write(2, 0x54)
    assert emu.smbus[5] == 8
    data = [emu.smbus[7]]
    for _ in range(7):
        emu._smbus_write(0, 0x80)  # (BYTE_DONE cleared: the next one)
        data.append(emu.smbus[7])
    assert data == [0, 0, 0, 0, 0, 0, 0x01, 0x28]  # (byte 6: ICS, byte 7: the device; 6398)


def test_a_via_south_bridges_general_purpose_inputs_are_pulled_up() -> None:
    image = bytearray(rom(HALT))
    image[0x8000:0x8004] = struct.pack("<HH", 0x1106, 0x0686)
    emu = bios_emu.BiosEmulator(bytes(image))
    emu.pci_addr = 0x80000000 | 7 << 11 | 4 << 8 | 0x48
    emu._pci_write(0xCFC, 2, 0x0801)  # the power management base, 800h
    assert emu._in(emu.uc, 0x849, 1, None) & 0x04  # (naraa-108: low is manufacturing mode)
    assert emu._in(emu.uc, 0x84A, 1, None) == 0xDF  # (CBVC105E: bit 5 low)
    assert emu._in(emu.uc, 0x848, 2, None) & 0x804 == 0x004  # (halley32: both high is recovery)
    assert emu._in(emu.uc, 0x848, 4, None) == 0xFFDFF7FF


def test_an_athlons_top_mem_reads_as_the_end_of_memory() -> None:
    # (its je goes to the next instruction)
    code = DS0 + bios_emu.RDMSR_TOP_MEM + b"\x00\x00\x66\xa3" + struct.pack("<H", OUT) + HALT
    emu = bios_emu.BiosEmulator(rom(code), ram_mb=32)
    assert emu.msr_patches
    emu.msr_patch_end = 0x100000
    emu.post_codes_seen.update(range(3))
    assert emu._patch_msr_reads()
    emu.run(0xF000, 0xFFF0)
    assert memory(emu, OUT, 4) == struct.pack("<I", 32 << 20)


def test_a_km400s_revision_register_holds_80h() -> None:
    image = bytearray(rom(HALT))
    image[0x8000:0x8008] = struct.pack("<HHHH", 0x1106, 0x3205, 0x1106, 0x3177)
    emu = bios_emu.BiosEmulator(bytes(image))
    assert bytes(emu.pci_devices[(0, 0)][0:4]) == b"\x06\x11\x05\x32"
    write_config(emu, 0xF6, 0x00)  # (read-only)
    assert emu.pci_devices[(0, 0)][0xF6] == 0x80


def test_a_board_with_an_m1217_and_no_pci_runs_its_post() -> None:
    titled = bytearray(rom(HALT))
    titled[0x8000:0x8014] = b"SIMPLE SETUP UTILITY"
    with pytest.raises(ValueError, match="chipset is not emulated"):
        ami_hiflex_setup.AmiHiFlex(bytes(titled))
    titled[0x9000:0x9005] = ami_hiflex_setup.M1217_UNLOCK
    with pytest.raises(ami_hiflex_setup.PostStopped, match="did not start"):
        ami_hiflex_setup.AmiHiFlex(bytes(titled))


def test_the_easy_setup_gives_an_845_a_64_mb_dimm(monkeypatch: pytest.MonkeyPatch) -> None:
    sizes = []
    original = bios_emu.BiosEmulator.__init__

    def noted(self: bios_emu.BiosEmulator, *args: object, **kwargs: object) -> None:
        sizes.append(kwargs.get("ram_mb", 16))
        original(self, *args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(bios_emu.BiosEmulator, "__init__", noted)
    for ids, size in (((0x1A30, 0x2440), 64), ((0x7190, 0x7110), 16)):
        image = bytearray(rom(HALT))
        image[0x8000:0x8014] = ami_easy_setup.TITLE
        image[0x9000:0x9008] = struct.pack("<HHHH", 0x8086, ids[0], 0x8086, ids[1])
        with pytest.raises(ValueError, match="did not start"):
            ami_easy_setup.AmiEasySetup(bytes(image))
        assert set(sizes) == {size}
        sizes.clear()


def test_typing_starts_at_a_post_code() -> None:
    emu = bios_emu.BiosEmulator(rom(HALT))
    emu.press_keys([0x53, 0xD3], when_code=0x37)
    assert emu.irq_hook is None
    emu._out(emu.uc, 0x80, 1, 0x2D, None)
    assert emu.irq_hook is None
    emu._out(emu.uc, 0x80, 1, 0x37, None)
    assert emu.irq_hook is not None and emu.hw_keys == [0x53, 0xD3]


def test_ami_setups_start_with_a_wrong_cmos_checksum(monkeypatch: pytest.MonkeyPatch) -> None:
    good, bad = ami_setup.default_cmos(), ami_setup.bad_cmos()
    assert [i for i in range(128) if good[i] != bad[i]] == [0x2F]
    first = []
    original = bios_emu.BiosEmulator.__init__

    def noted(self: bios_emu.BiosEmulator, *args: object, **kwargs: object) -> None:
        first.append(kwargs["cmos"])
        original(self, *args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(bios_emu.BiosEmulator, "__init__", noted)
    titles = (ami_easy_setup.TITLE, ami_hiflex_setup.TITLES[0])
    for title, driver in zip(titles, (ami_easy_setup.AmiEasySetup, ami_hiflex_setup.AmiHiFlex)):
        image = bytearray(rom(HALT))
        image[0x8000 : 0x8000 + len(title)] = title
        image[0x9000:0x9008] = struct.pack("<HHHH", 0x8086, 0x7190, 0x8086, 0x7110)
        with pytest.raises(ValueError, match="did not start"):
            driver(bytes(image))
        assert first[0] == bad  # (so that POST puts the BIOS's own defaults in)
        first.clear()


def test_a_winbios_starts_again_with_a_valid_cmos(monkeypatch: pytest.MonkeyPatch) -> None:
    tried = []
    original = bios_emu.BiosEmulator.__init__

    def noted(self: bios_emu.BiosEmulator, *args: object, **kwargs: object) -> None:
        tried.append(kwargs["cmos"])
        original(self, *args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(bios_emu.BiosEmulator, "__init__", noted)
    image = bytearray(rom(HALT))
    image[0:8] = b"AMIBIOSC"
    with pytest.raises(ValueError, match="POST did not finish"):
        winbios_setup.WinBios(bytes(image))
    assert tried[0] == ami_setup.bad_cmos() and tried[-1] == ami_setup.default_cmos()


def test_the_vl82c48xs_registers_show_the_shadow_ram() -> None:
    rom = bytearray(b"\x11" * 0x20000)
    rom[0x100 : 0x100 + len(bios_emu.VL48X_ACCESS)] = bios_emu.VL48X_ACCESS

    def out(index: int, value: int) -> bytes:
        return bytes([0xB0, index, 0xE6, 0xEC, 0xB0, value, 0xE6, 0xED])

    # E0000 written and read, D0000 only written; then the register reads back
    code = out(0x11, 0xFF) + out(0x10, 0x55) + b"\xb8\x00\xe0\x8e\xd8\xc6\x06\x00\x00\x5a"
    code += b"\xa0\x00\x00\x88\xc3\xb8\x00\xd0\x8e\xd8\xc6\x06\x00\x00\x5b\xe4\xed\x88\xc7\xf4"
    rom[0x10000 : 0x10000 + len(code)] = code
    emu = bios_emu.BiosEmulator(bytes(rom))
    emu.run(0xF000, 0)
    assert emu.uc.reg_read(bios_emu.UC_X86_REG_BX) == 0x555A
    assert emu._reads_ram(8) and not emu._reads_ram(4)


def test_an_optis_registers_are_reached_with_a15_set() -> None:
    rom = bytearray(b"\x11" * 0x20000)
    rom[0x100 : 0x100 + len(bios_emu.OPTI_ALIAS)] = bios_emu.OPTI_ALIAS
    # register 26h = 11h through 8022h/8024h: C0000 in the shadow RAM; then it is read back
    code = bytes.fromhex("ba2280b026eeba2480b011eeba2280b026eeba2480ec88c3f4")
    rom[0x10000 : 0x10000 + len(code)] = code
    emu = bios_emu.BiosEmulator(bytes(rom))
    emu.run(0xF000, 0)
    assert emu.opti_regs[0x26] == 0x11 and emu._reads_ram(0)
    assert emu.uc.reg_read(bios_emu.UC_X86_REG_EBX) & 0xFF == 0x11


def test_a_supercore_host_sizes_and_shadows_the_memory() -> None:
    rom = bytearray(b"\x11" * 0x20000)
    at = 0x100
    for part in bios_emu.SUPERCORE_ACCESS:
        rom[at : at + len(part)] = part
        at += 0x40
    emu = bios_emu.BiosEmulator(bytes(rom), ram_mb=4)
    assert emu.pci_devices[(0, 0)][:4] == b"\x04\x10\x05\x00"

    def write(reg: int, size: int, value: int) -> None:
        emu.pci_addr = 0x80000000 | reg & 0xFC
        emu._pci_write(0xCFC + (reg & 3), size, value)

    write(0x5C, 1, 0x01)
    write(0x58, 2, 0x3333)  # bank 0 as 128 MB: the 4 MB are seen again in it
    assert emu.row_aliased == 128 << 20 and emu.dram_saved is None
    write(0x58, 2, 0x3330)
    assert emu.row_aliased == 0
    write(0x5C, 1, 0x02)  # bank 1 alone: empty
    assert emu.dram_saved is not None
    write(0x68, 2, 0xAAFF)  # E0000 read and written in the RAM, F0000 only read
    assert emu.pam[5:7] == [0x33, 0x33] and emu.pam[0] == 0x10
    emu.pci_addr = 0x8000005C
    assert emu._in(emu.uc, 0xCFC, 1, None) == 0x02  # (not Intel's PAM registers there)


def test_a_vectras_port_98h_shows_the_banks_of_its_flash() -> None:
    rom = bytearray(b"".join(bytes([n]) * 0x10000 for n in range(4)))
    rom[0x3F000 : 0x3F000 + len(bios_emu.VECTRA_BANKS)] = bios_emu.VECTRA_BANKS
    rom[0x30000:0x30005] = b"\xb0\x82\xe6\x98\xf4"
    emu = bios_emu.BiosEmulator(bytes(rom))
    emu.run(0xF000, 0)
    assert emu.uc.mem_read(0xFFFF0100, 1) == b"\x01"  # (82h: A17 turned over)
    assert emu.uc.mem_read(0xFFFC0100, 1) == b"\x02"


def test_hps_setup_starts_behind_its_note() -> None:
    title = "HP VECTRA PC      Setup D.08.005                F1=Help On/Off\n"
    assert not phoenix_old_setup.in_setup(title + "Press <Enter> to continue.")
    assert phoenix_old_setup.in_setup(title + "  Memory Cache . . . . Off")
    assert not phoenix_old_setup.in_setup("HP VECTRA PC\n <Continue=F1> <Setup=F2>")


def test_hps_setup_page_is_read_to_its_last_entry() -> None:
    class Page:
        def __init__(self, *lines: str) -> None:
            self.lines = ("HP VECTRA PC   Setup D.08.005",) + lines

        def text(self) -> str:
            return "\n".join(self.lines)

    pages = [Page(" A . . 1", " B . . 2"), Page(" B . . 2", " C . . 3"), Page(" C . . 3")]
    old = object.__new__(phoenix_old_setup.PhoenixOld)
    old.main = pages[0]  # type: ignore[assignment]
    old.capture = lambda n, key=None: (pages[min(n, 2)], "")  # type: ignore
    assert [title for title, _, _ in old.screens()] == [
        "HP Vectra PC Setup",
        "HP Vectra PC Setup (2)",
    ]


def ports(emu: bios_emu.BiosEmulator, *writes: tuple[int, int]) -> None:
    for port, value in writes:
        emu._out(emu.uc, port, 1, value, None)


def with_code(size: int, *codes: bytes, tail: bytes = HALT) -> bytes:
    """A ROM of this size with the byte strings a chipset is recognised by, and code to run."""
    image = bytearray(size - 0x10000) + bytearray(rom(tail))
    at = size - 0x10000 + 0x100
    for code in codes:
        image[at : at + len(code)] = code
        at += len(code)
    return bytes(image)


def set_register(index: int, value: int) -> bytes:
    """mov al,index ; out 22h,al ; mov al,value ; out 23h,al."""
    return bytes((0xB0, index, 0xE6, 0x22, 0xB0, value, 0xE6, 0x23))


def test_an_m1489_forced_to_hit_its_cache_leaves_the_ram_alone() -> None:
    def seen(key: int) -> bytes:
        code = DS0 + b"\xb0\x11" + store_al(OUT) + set_register(0x03, 0xC5)
        code += set_register(0x03, key) + set_register(0x03, 0xC5)
        code += set_register(0x17, 0x20) + b"\xb0\x22" + store_al(OUT)  # (into the cache's SRAM)
        code += b"\xa0" + struct.pack("<H", OUT) + store_al(OUT + 1)  # (and read from there)
        code += set_register(0x17, 0x00) + b"\xa0" + struct.pack("<H", OUT) + b"\x88\xc3" + HALT
        emu = bios_emu.BiosEmulator(rom(code))
        emu.max_instructions = 10_000
        emu.run(0xF000, 0xFFF0)
        return memory(emu, OUT, 2) + bytes([emu.uc.reg_read(unicorn.x86_const.UC_X86_REG_BL)])

    assert seen(0xC5) == b"\x11\x00\x11"
    assert seen(0x69) == b"\x22\x22\x22"  # (an M1429: other bits in 17h)


def test_the_m1489s_ide_registers_answer_once_opened() -> None:
    emu = bios_emu.BiosEmulator(rom(HALT))
    assert emu._in(emu.uc, 0xF4, 1, None) != 0x30
    ports(emu, (0x22, 0x03), (0x23, 0xC5), (0xF4, 0x30))
    assert emu._in(emu.uc, 0xF4, 1, None) == 0x30
    ports(emu, (0xF8, 0x05), (0xFC, 0xA7), (0xF8, 0x00), (0xFC, 0x12))
    assert emu._in(emu.uc, 0xFC, 1, None) == 0x57  # (the revision, read only)
    ports(emu, (0xF8, 0x05))
    assert emu._in(emu.uc, 0xFC, 1, None) == 0xA7


def test_the_key_69h_tells_an_m1429() -> None:
    def shadow(key: int) -> list[int]:
        emu = bios_emu.BiosEmulator(rom(HALT))
        ports(emu, (0x22, 0x03), (0x23, 0xC5), (0x23, key), (0x23, 0xC5))
        for index, value in ((0x13, 0x30), (0x14, 0x02)):  # E0000-EFFFF: write
            ports(emu, (0x22, index), (0x23, value))
        return list(emu.pam)

    assert shadow(0x69) == [0, 0, 0, 0, 0, 0x22, 0x22]
    assert shadow(0xC5) != [0, 0, 0, 0, 0, 0x22, 0x22]


def test_supermicros_keyboard_controller_selects_the_flash_half() -> None:
    lower = rom(DS0 + b"\xb0\x5a" + store_al(OUT) + HALT)
    code = b"\xb8\x00\x10\x8e\xc0\xbe\x40\xe0\x31\xff\xb9\x40\x00\x0e\x1f\xf3\xa4"  # copied to RAM
    code += b"\xea\x00\x00\x00\x10"  # jmp far 1000:0
    code = code.ljust(0x40, b"\x90") + b"\xb0\xb3\xe6\x64\xea\x00\xe0\x00\xf0"  # B3h ; F000:E000
    image = bytearray(lower + rom(code))
    assert bios_emu.KBC_HALF not in image
    image[0x10100 : 0x10100 + len(bios_emu.KBC_HALF)] = bios_emu.KBC_HALF
    emu = bios_emu.BiosEmulator(bytes(image))
    emu.max_instructions = 10_000
    emu.run(0xF000, 0xFFF0)
    assert memory(emu, OUT, 1) == b"\x5a"  # (the lower half's code ran)


@pytest.mark.parametrize("command", [0xC4, 0xC5, 0xCC, 0xCD])
def test_amis_output_pin_commands_are_answered(command: int) -> None:
    emu = bios_emu.BiosEmulator(rom(HALT))
    ports(emu, (0x64, command))
    assert emu._in(emu.uc, 0x64, 1, None) & 1 and emu._in(emu.uc, 0x60, 1, None) == 0


def test_an_optis_write_only_e0000_keeps_the_rom_in_sight() -> None:
    emu = bios_emu.BiosEmulator(with_code(0x20000))
    ports(emu, (0x22, 0x06), (0x24, 0x0A))
    assert emu.pci_used and emu.pam[5] == emu.pam[6] == 0x22


def test_a_sis_5501_has_its_shadow_ram_at_53h_to_56h() -> None:
    emu = bios_emu.BiosEmulator(with_code(0x20000, *bios_emu.SIS_501_BOOT))
    assert emu.pci_devices[0, 0][0:4] == bios_emu.SIS_501
    assert emu.pci_devices[1, 0][0:4] == b"\x39\x10\x08\x00"

    def shadow(control: int, e0000: int) -> list[int]:
        emu.pci_addr = 0x80000050
        emu._pci_write(0xCFF, 1, control)  # 53h
        emu.pci_addr = 0x80000054
        emu._pci_write(0xCFC, 1, e0000)  # 54h
        return list(emu.pam)

    assert shadow(0x9F, 0xF0) == [0x20, 0, 0, 0, 0, 0x22, 0x22]  # written, the ROM read
    assert shadow(0xFF, 0x80) == [0x10, 0, 0, 0, 0, 0x01, 0]  # read, write-protected


def test_hippos_latch_at_port_e0h_switches_the_shadow_ram() -> None:
    emu = bios_emu.BiosEmulator(with_code(0x10000, bios_emu.E0_SHADOW))
    assert emu._in(emu.uc, 0xE0, 1, None) == 0
    ports(emu, (0xE0, 0x00))
    assert emu.pci_used and list(emu.pam) == [0x20, 0, 0, 0, 0, 0x22, 0x22]
    ports(emu, (0xE0, 0x01))
    assert list(emu.pam) == [0x10, 0, 0, 0, 0, 0x11, 0x11]
    assert emu._in(emu.uc, 0xE0, 1, None) == 1


def test_an_eisa_bridge_clears_the_high_dma_count_with_the_low_one() -> None:
    emu = bios_emu.BiosEmulator(with_code(0x40000, bios_emu.ESC_FLASH))
    assert emu.pci_devices[0, 0][2:4] == b"\x50\x12"  # 430HX, and the 82375 of the EISA bus
    assert emu.pci_devices[11, 0][2:4] == b"\x82\x04"
    for port, count in ((0x401, 0x01), (0x407, 0x07), (0x4C6, 0xC6), (0x4CE, 0xCE)):
        ports(emu, (port, 0xA5))
        assert emu._in(emu.uc, port, 1, None) == 0xA5
        ports(emu, (count, 0x12))
        assert emu._in(emu.uc, port, 1, None) == 0


def test_an_eisa_bridge_shows_the_flashs_first_64_kb_at_e0000() -> None:
    code = set_register(0x02, 0x0F) + set_register(0x42, 0x1F) + b"\xea\x04\x00\x00\xe0"
    image = bytearray(with_code(0x40000, tail=code))
    image[4 : 4 + 9] = DS0 + b"\xb0\x77" + store_al(OUT)
    image[13:15] = HALT
    assert bios_emu.ESC_FLASH in image
    emu = bios_emu.BiosEmulator(bytes(image))
    emu.max_instructions = 10_000
    emu.run(0xF000, 0xFFF0)
    assert memory(emu, OUT, 1) == b"\x77"


def test_a_686lcds_logic_chip_pages_the_flash_and_resets_a_halted_cpu() -> None:
    # F1h bit 0 clear: the multiplier is set, then the CPU halts; the second time POST goes on
    code = b"\xe4\xf1\xa8\x01\x75\x11\xb0\x31\xe6\xf0\xb0\x02\xe6\xfe"
    code += bios_emu.LOGIC_CHIP_F0 + DS0 + b"\xb0\x03\xe6\xf9"  # (then flash page 3)
    code += b"\xb8\x00\xe8\x8e\xc0\x26\xa0\x00\x00" + store_al(OUT) + HALT
    image = bytearray(with_code(0x40000, tail=code))
    image[0x200:0x204] = struct.pack("<HH", 0x8086, 0x1250)
    image[0x18000], image[0x28000] = 0x33, 0x55
    emu = bios_emu.BiosEmulator(bytes(image))
    emu.max_instructions = 10_000
    emu.run(0xF000, 0xFFF0)
    assert emu.multiplier_set == 2 and memory(emu, OUT, 1) == b"\x33"
    emu.pci_addr = 0x8000005C
    emu._pci_write(0xCFF, 1, 0x0F)  # (a reserved bit: still the 430HX's shadow register)
    assert emu.pam_valid


def test_smscs_clock_has_a_second_bank_of_cmos_ram() -> None:
    emu = bios_emu.BiosEmulator(rom(HALT))
    ports(emu, (0x70, 0x32), (0x71, 0x19))
    ports(emu, (0x3F0, 0x55), (0x3F0, 0x07), (0x3F1, 0x06), (0x3F0, 0xF0), (0x3F1, 0x80))
    ports(emu, (0x3F0, 0xAA), (0x70, 0x32), (0x71, 0xE7))
    assert emu._in(emu.uc, 0x71, 1, None) == 0xE7
    ports(emu, (0x3F0, 0x55), (0x3F0, 0xF0), (0x3F1, 0x00), (0x3F0, 0xAA), (0x70, 0x32))
    assert emu._in(emu.uc, 0x71, 1, None) == 0x19
    # (the clock's own bank stays at 70h/71h, the other one has ports of its own: Dell)
    ports(emu, (0x3F0, 0x55), (0x3F0, 0xF0), (0x3F1, 0xF0), (0x3F0, 0xAA), (0x70, 0x32))
    assert emu._in(emu.uc, 0x71, 1, None) == 0x19


def test_the_chipset_with_the_key_14h_09h_shadows_by_16_kb_blocks() -> None:
    key = bytes.fromhex("b014e623e80000b009e623")
    emu = bios_emu.BiosEmulator(with_code(0x20000, key))
    ports(emu, (0x22, 0xFF), (0x23, 0x14), (0x23, 0x09), (0x22, 0x0B), (0x23, 0x2F))
    assert emu.pci_used and list(emu.pam) == [0x20, 0, 0, 0, 0, 0, 0]
    ports(emu, (0x22, 0x0B), (0x23, 0x1F), (0x22, 0x08), (0x23, 0x13))
    assert list(emu.pam) == [0x10, 0x11, 0, 0, 0, 0, 0]
    assert emu._in(emu.uc, 0x23, 1, None) == 0x13


@pytest.mark.parametrize("counts", [b"", b"\x66\x41\x8a\xc2\x90"])  # inc ecx ; mov al,dl ; nop
def test_a_wait_for_ticks_counted_in_a_register_ends(counts: bytes) -> None:
    handler = CODE_AT + 0x80
    loop = b"\x80\xfa\x04\x73" + bytes((len(counts) + 2,)) + counts  # cmp dl,4 ; jae out
    loop += b"\xeb" + bytes((0x100 - len(loop) - 2,))
    code = DS0 + b"\xbc\x00\x04" + set_vector(8, handler) + b"\x30\xd2"  # xor dl,dl
    code += b"\xb0\xfe\xe6\x21\xfb" + loop + b"\x88\x16" + struct.pack("<H", OUT) + HALT
    code = code.ljust(0x80, b"\x90") + b"\xfe\xc2\xb0\x20\xe6\x20\xcf"  # inc dl ; EOI ; iret
    emu = bios_emu.BiosEmulator(rom(code))
    emu.max_instructions = 20_000_000
    emu.run(0xF000, 0xFFF0)
    assert memory(emu, OUT, 1) == b"\x04"


def test_acers_second_wait_for_its_smi_handler_is_known() -> None:
    emu = smm_board(wait=bios_emu.ACER_SMI_WAITS[1])  # (its flag at 0040:00B1, flashm9c)
    assert emu.smm and emu.smbase == 0x40000 and memory(emu, OUT) == b"\x57"


@pytest.mark.parametrize(
    "module, check, driver",
    [
        (acer_setup, "is_acer", "AcerSetup"),
        (dell_setup, "", "DellPagedSetup"),
        (mr_setup, "is_mr_bios", "MrBios"),
        (mylex_setup, "is_mylex", "MylexSetup"),
        (phoenix_old_setup, "is_old_phoenix", "PhoenixOld"),
        (quadtel_setup, "is_quadtel", "QuadtelSetup"),
        (texasmicro_setup, "is_texas_micro", "TexasMicroSetup"),
    ],
)
def test_other_setups_try_a_wrong_cmos_checksum_and_then_a_valid_one(
    monkeypatch: pytest.MonkeyPatch, module: types.ModuleType, check: str, driver: str
) -> None:
    tried = []
    original = bios_emu.BiosEmulator.__init__

    def noted(self: bios_emu.BiosEmulator, *args: object, **kwargs: object) -> None:
        if not tried or tried[-1] != kwargs["cmos"]:
            tried.append(kwargs["cmos"])
        original(self, *args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(bios_emu.BiosEmulator, "__init__", noted)
    if check:
        monkeypatch.setattr(module, check, lambda image: True)
    with pytest.raises(ValueError):
        getattr(module, driver)(bytes(0x10000) + rom(HALT)[-0x10000:])
    assert tried[:2] == [ami_setup.bad_cmos(), ami_setup.default_cmos()]


def test_only_siemens_nixdorfs_early_award_starts_with_a_wrong_checksum(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(award_emu_setup, "is_early_award", lambda image: True)
    first = []
    original = bios_emu.BiosEmulator.__init__

    def noted(self: bios_emu.BiosEmulator, *args: object, **kwargs: object) -> None:
        first.append(kwargs["cmos"])
        original(self, *args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(bios_emu.BiosEmulator, "__init__", noted)
    image = bytearray(rom(HALT))
    for mark, cmos in (
        (b"", ami_setup.default_cmos()),
        (award_emu_setup.SNI_SETUP, ami_setup.bad_cmos()),
    ):
        image[0x100 : 0x100 + len(mark)] = mark
        first.clear()
        with pytest.raises(ValueError):
            award_emu_setup.AwardEmu(bytes(image))
        assert first[0] == cmos


def test_ibms_ps1_has_its_shadow_ram_and_a_keyboard_that_answers_later() -> None:
    def ibm(marker: bytes) -> bios_emu.BiosEmulator:
        image = bytearray(b"\x11" * 0x20000)
        image[0x100 : 0x100 + len(marker)] = marker
        return bios_emu.BiosEmulator(bytes(image))

    emu = ibm(bios_emu.VL48X_IBM)
    emu._out(emu.uc, 0xEC, 1, 0x11, None)
    emu._out(emu.uc, 0xED, 1, 0xFF, None)
    assert emu._in(emu.uc, 0xED, 1, None) == 0xFF
    assert emu.vl48x_shadow
    # the acknowledgement is not there yet while POST empties the output buffer
    for one, seen in ((emu, [0, 0, 1]), (ibm(b""), [1, 1, 1])):
        one._out(one.uc, 0x60, 1, 0xFF, None)
        assert [one._in(one.uc, 0x64, 1, None) & 1 for _ in range(3)] == seen


def test_the_vl82c480s_cache_hides_no_more_than_512_kb_of_the_dram() -> None:
    # [9000:0] and [600h] written before and read while the cache answers; [9000:2] written then
    code = DS0 + b"\xb8\x00\x90\x8e\xc0\x26\xc7\x06\x00\x00\x34\x12"
    code += b"\xc7\x06\x00\x06\x55\x55\xb0\x19\xe6\xec\xb0\x07\xe6\xed"
    code += b"\x26\x8b\x1e\x00\x00\x8b\x0e\x00\x06\x26\xc7\x06\x02\x00\x78\x56"
    code += b"\xb0\x19\xe6\xec\xb0\x00\xe6\xed" + HALT
    image = bytearray(rom(code))
    image[0x9000:0x9006] = b"82C480"
    emu = bios_emu.BiosEmulator(bytes(image))
    emu.run(0xF000, 0xFFF0)
    assert emu.uc.reg_read(bios_emu.UC_X86_REG_BX) == 0x1234
    assert emu.uc.reg_read(bios_emu.UC_X86_REG_CX) == 0xFFFF
    assert memory(emu, 0x90000, 4) == b"\x34\x12\x78\x56" and memory(emu, 0x600, 2) == b"\x55\x55"


def test_the_aptivas_chipset_shows_its_shadow_ram() -> None:
    image = bytearray(b"\x11" * 0x20000)
    image[0x100:0x110] = bios_emu.IBM_FC2F
    emu = bios_emu.BiosEmulator(bytes(image))

    def out(port: int, value: int) -> None:
        emu._out(emu.uc, port, 1, value, None)

    out(0xFC22, 2)  # E0000: 32 KB read and written, 32 KB read only
    out(0xFC2E, 0x5F)
    out(0xFC22, 0)  # C0000: off
    out(0xFC2E, 0x00)
    out(0xFC2F, 0x02)  # F0000: only written
    assert list(emu.pam) == [0x20, 0, 0, 0, 0, 0x33, 0x11]
    out(0xFC22, 2)
    assert (emu._in(emu.uc, 0xFC2E, 1, None), emu._in(emu.uc, 0xFC2F, 1, None)) == (0x5F, 2)
    assert bios_emu.BiosEmulator(rom(HALT)).fc_regs is None


def test_a_timer_tick_not_taken_is_lost_when_mode_0_begins() -> None:
    emu = bios_emu.BiosEmulator(rom(HALT), timer_irq=True)
    emu._out(emu.uc, 0x43, 1, 0x36, None)  # mode 3: its output goes high
    assert emu.irq0_pending
    emu._out(emu.uc, 0x43, 1, 0x30, None)  # mode 0: low until the count ends
    assert not emu.irq0_pending


@pytest.mark.parametrize(
    "access, count, passes, ticked",
    [(1, 0x2C, 44, 1), (1, 0xFF, 12, 0), (1, 0xFF, 200, 1), (3, 0x08, 40, 1), (3, 0x0800, 40, 0)],
)
def test_a_short_count_of_mode_0_ends_after_its_clocks(
    access: int, count: int, passes: int, ticked: int
) -> None:
    code = DS0 + b"\xbc\x00\x70\x30\xdb" + set_vector(8, 0xE100)  # sp = 7000h ; bl = 0
    code += b"\xb0\xfe\xe6\x21\xb0" + bytes([access << 4]) + b"\xe6\x43"
    for byte in struct.pack("<H", count)[: 1 if access == 1 else 2]:
        code += b"\xb0" + bytes([byte]) + b"\xe6\x40"
    code += b"\xfb"  # sti
    code += b"\xb9" + struct.pack("<H", passes) + b"\x90\x90\xe2\xfc"  # nop ; nop ; loop
    code += b"\xfa\x88\xd8" + store_al(OUT) + HALT
    image = bytearray(rom(code))
    image[0xE100:0xE103] = b"\xfe\xc3\xcf"  # inc bl ; iret
    emu = bios_emu.BiosEmulator(bytes(image), timer_irq=True)
    emu.run(0xF000, 0xFFF0)
    assert memory(emu, OUT) == bytes([ticked])


def test_an_interrupt_above_1fh_goes_through_the_programs_own_idt() -> None:
    # protected mode (GDT: code F0000, data 0), INT 20h through a 286 trap gate to F000:E100,
    # which writes 5Ah to OUT and halts
    gdt, idt, handler = 0xE200, 0xE300, 0xE100
    code = b"\x2e\x0f\x01\x16" + struct.pack("<H", 0xE280)  # lgdt cs:[E280h]
    code += b"\x2e\x0f\x01\x1e" + struct.pack("<H", 0xE288)  # lidt cs:[E288h]
    code += b"\xb8\x01\x00\x0f\x01\xf0\xea"  # mov ax,1 ; lmsw ax ; jmp far 8:next
    code += struct.pack("<HH", CODE_AT + len(code) + 4, 8)
    code += b"\xb8\x10\x00\x8e\xd8\x8e\xd0\xbc\x00\x70\xcd\x20" + HALT  # ds, ss = 10h ; int 20h
    image = bytearray(rom(code))
    image[handler : handler + 7] = b"\xc6\x06\x00\x05\x5a" + HALT
    image[gdt + 8 : gdt + 24] = bytes.fromhex("ffff00000f9b0000 ffff000000930000")
    image[idt + 0x100 : idt + 0x108] = struct.pack("<HHBBH", handler, 8, 0, 0x87, 0)
    image[0xE280:0xE286] = struct.pack("<HI", 0x17, 0xF0000 + gdt)
    image[0xE288:0xE28E] = struct.pack("<HI", 0x1FF, 0xF0000 + idt)
    emu = bios_emu.BiosEmulator(bytes(image))
    emu.run(0xF000, 0xFFF0)
    assert memory(emu, OUT) == b"\x5a"


def test_a_winbios_number_is_its_byte_and_not_all_of_eax() -> None:
    code = bytearray(0x10000)
    code[0x7DC : 0x7DC + len(winbios_setup.DECIMAL)] = winbios_setup.DECIMAL
    # mov al,[bx+1234h] / xor ah,ah / mov di,1552h / call 7DCh ; the same calling elsewhere
    load = bytes.fromhex("8a87341232e4bf5215e8")
    code[0x820 : 0x820 + 12] = load + struct.pack("<h", 0x7DC - 0x82C)
    code[0x900 : 0x900 + 12] = load + struct.pack("<h", 0x700 - 0x90C)
    assert winbios_setup.number_calls(bytes(code)) == [0x826]
    emu = bios_emu.BiosEmulator(rom(HALT))
    emu.uc.reg_write(bios_emu.UC_X86_REG_EAX, 0x60000007)
    winbios_setup._byte_only(emu.uc, 0, 0, None)
    assert emu.uc.reg_read(bios_emu.UC_X86_REG_EAX) == 7

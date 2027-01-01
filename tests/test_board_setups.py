"""The setups of single boards' own BIOSes (Fujitsu ICL, Apricot Trent, Dimension XPS Pro) and the
readers of Whizpro's, Insyde's and HP's setup tables, on images made here of our own bytes."""

from __future__ import annotations

import struct
import zlib

import pytest

import bios_emu
import dxp
import ibm_setup
import icl_setup
import insyde_scu_setup
import microtec_setup
import olivetti_setup
import rbsu_setup
import schneider
import screen_tools
import surepath_setup
import sxd
import wang_setup
import whizpro_setup
from builders import lha_module
from minirom import CODE_AT, DS0, HALT, OUT, rom, set_vector, store_al
from minirom import text as shown
from textscreen import Screen

ICL = bios_emu.ICL_MARK


def image_of(size: int, code: bytes = HALT, start: bytes = b"", mark: bytes = b"") -> bytes:
    """An image of a size with the code in its last 64 KB, bytes at its start and a mark."""
    image = bytearray(b"\xff" * (size - 0x10000) + rom(code))
    image[: len(start)] = start
    image[0x1000 : 0x1000 + len(mark)] = mark
    return bytes(image)


# --- the emulator: the boards' hardware --------------------------------------------------------


def test_two_reads_of_port_61h_in_a_row_see_the_same_refresh_bit() -> None:
    pair = bios_emu.PORT61_PAIR
    code = DS0 + pair + store_al(OUT) + pair + store_al(OUT + 1) + HALT
    emu = bios_emu.BiosEmulator(rom(code))
    emu.run(0xF000, 0xFFF0)
    first, second = emu.uc.mem_read(OUT, 2)
    assert (first ^ second) & 0x10  # (with a toggle for each read the second never changed)


@pytest.mark.parametrize(
    ("start", "mark", "ids"),
    (
        (ICL, b"", {(0, 0): 0x7030, (12, 0): 0x7000, (12, 1): 0x7010}),
        (b"", bios_emu.TRENT_MARK, {(0, 0): 0x1250, (7, 0): 0x7000, (7, 1): 0x7010}),
        (
            b"",
            bios_emu.ORION_BOOT,
            {(2, 0): 0x7000, (2, 1): 0x7010, (0x14, 0): 0x84C5, (0x19, 0): 0x84C4},
        ),
    ),
)
def test_boards_whose_rom_names_no_pci_id_have_their_chipset(
    start: bytes, mark: bytes, ids: dict[tuple[int, int], int]
) -> None:
    emu = bios_emu.BiosEmulator(image_of(0x20000, start=start, mark=mark))
    found = {at: struct.unpack_from("<HH", cfg) for at, cfg in emu.pci_devices.items()}
    assert found == {at: (0x8086, device) for at, device in ids.items()}


def test_icls_flash_takes_commands_and_its_mode_set_notes_a_color_display() -> None:
    code = DS0 + b"\xc7\x06\x10\x04\x30\x00" + b"\xb8\x03\x00\xcd\x10" + HALT
    # (mov word [410h],30h: a monochrome card ; mov ax,3 ; int 10h)
    emu = bios_emu.BiosEmulator(image_of(0x20000, code, ICL))
    assert emu.intel_flash
    emu.run(0xF000, 0xFFF0)
    assert emu.uc.mem_read(0x410, 1)[0] & 0x30 == 0x20
    other = bios_emu.BiosEmulator(image_of(0x20000, code))
    assert not other.intel_flash
    other.run(0xF000, 0xFFF0)
    assert other.uc.mem_read(0x410, 1)[0] & 0x30 == 0x30


def test_icls_long_loops_without_interrupts_run_without_the_timers_hook(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    parked: list[str] = []
    park = bios_emu.BiosEmulator._park

    def noted(self: bios_emu.BiosEmulator, name: str) -> None:
        parked.append(name)
        park(self, name)

    monkeypatch.setattr(bios_emu.BiosEmulator, "_park", noted)
    code = b"\xb0\x36\xe6\x43\xb0\x00\xe6\x40\xe6\x40"  # (the timer's channel 0 runs)
    code += b"\xfa\x66\xb9" + struct.pack("<I", 100_000) + b"\x66\x49\x75\xfc" + HALT
    # (cli ; mov ecx,100000 ; dec ecx ; jnz)
    for start, expected in ((ICL, True), (b"", False)):
        parked.clear()
        emu = bios_emu.BiosEmulator(image_of(0x20000, code, start), timer_irq=True)
        emu.timer_slice = 20_000
        emu.run(0xF000, 0xFFF0)
        while emu.stopped_reason == "instruction limit reached":
            emu.resume()
        assert emu.uc.reg_read(bios_emu.UC_X86_REG_ECX) == 0
        assert ("irq0_hook" in parked) == expected


class I2cMaster:
    """A BIOS's side of the bus: the two pins, driven low as outputs or left to the pull-up."""

    def __init__(self, bus: icl_setup.MemoryBus) -> None:
        self.bus = bus
        bus.write(icl_setup.GPIO, 0xFF & ~(icl_setup.CLOCK | icl_setup.DATA))
        self.lines(1, 1)

    def lines(self, clock: int, data: int) -> int:
        low = (0 if clock else icl_setup.CLOCK) | (0 if data else icl_setup.DATA)
        self.bus.write(icl_setup.GPIO + 1, low)
        return int(bool(self.bus.read(icl_setup.GPIO) & icl_setup.DATA))

    def start(self) -> None:
        for clock, data in ((0, 1), (1, 1), (1, 0), (0, 0)):
            self.lines(clock, data)

    def bit(self, data: int = 1) -> int:
        self.lines(0, data)
        seen = self.lines(1, data)
        self.lines(0, data)
        return seen

    def send(self, byte: int) -> bool:
        for n in range(7, -1, -1):
            self.bit(byte >> n & 1)
        return self.bit() == 0  # (the acknowledge)

    def receive(self, more: bool) -> int:
        byte = 0
        for _ in range(8):
            byte = byte << 1 | self.bit()
        self.bit(0 if more else 1)
        return byte


def test_the_ergopros_memory_module_answers_on_its_bus() -> None:
    master = I2cMaster(icl_setup.MemoryBus(bytes((n * 7 + 128) & 0xFF for n in range(256))))
    master.start()
    assert not master.send(0x51 << 1)  # (no second module)
    master.start()
    assert master.send(icl_setup.FIRST_MODULE << 1) and master.send(3)
    master.start()
    assert master.send(icl_setup.FIRST_MODULE << 1 | 1)
    assert [master.receive(more) for more in (True, True, False)] == [149, 156, 163]


def test_icls_wait_for_a_device_passes_faster() -> None:
    wait = b"\xe4\x61\x24\x10\x3a\xc6\x74\xf8\x8a\xf0\xe2\xf4"
    assert not bios_emu.ICL_WAIT.match(wait)  # (without the look at the device: a plain delay)
    wait = b"\xe4\x61\x24\x10\x3a\xc6\x74\xf2\x8a\xf0\xe2\xee"
    code = DS0 + b"\xb6\x55\xb9\x00\x80" + b"\x90" * 6 + wait + HALT  # (mov dh,55h ; mov cx,8000h)
    reads = []
    for start in (ICL, b""):
        emu = bios_emu.BiosEmulator(image_of(0x20000, code, start))
        emu.run(0xF000, 0xFFF0)
        assert emu.uc.reg_read(bios_emu.UC_X86_REG_ECX) & 0xFFFF == 0
        reads.append(emu.refresh_reads)
    assert reads[1] >= 0x8000 and reads[0] <= 0x8000 // bios_emu.ICL_WAIT_STEP + 2


def test_icls_larger_flash_has_its_own_id_and_parameter_blocks() -> None:
    emu = bios_emu.BiosEmulator(image_of(0x40000, start=ICL))
    assert emu.intel_flash and emu.intel_flash_2m
    emu._intel_flash_write(0, 0x90)
    assert emu.uc.mem_read(0xE0000, 2) == bios_emu.INTEL_FLASH_2M_ID
    emu._intel_flash_write(0, 0xFF)
    for command, value in ((0x40, 0x12), (0x40, 0x34)):
        at = 0x1A010 if value == 0x12 else 0x18010
        emu._intel_flash_write(at, command)
        emu._intel_flash_write(at, value)
    emu._intel_flash_write(0x1A010, 0x20)
    emu._intel_flash_write(0x1A010, 0xD0)  # (one block of 8 KB erased)
    emu._intel_flash_write(0, 0xFF)
    assert emu.uc.mem_read(0xFA010, 1) == b"\xff" and emu.uc.mem_read(0xF8010, 1) == b"\x34"


def test_the_clocks_periodic_flag_keeps_step_with_the_refresh() -> None:
    # (Olivetti's test: the toggles of port 61h bit 4 while the flag comes 20 times)
    code = DS0 + b"\x31\xf6\xb9\x14\x00\xe4\x61\x46\xb0\x0c\xe6\x70\xe4\x71\xa8\x40\x74\xf3"
    code += b"\xe2\xf1\x89\x36" + struct.pack("<H", OUT) + HALT
    # (xor si,si ; mov cx,20 ; in al,61h ; inc si ; register C ; test al,40h ; jz ; loop)
    emu = bios_emu.BiosEmulator(rom(code))
    emu.cmos[0x0A] = 0x26  # (1024 Hz)
    emu.run(0xF000, 0xFFF0)
    toggles = struct.unpack("<H", emu.uc.mem_read(OUT, 2))[0]
    assert 19 * 60 < toggles < 20 * 70  # (65 in 976 us)


def test_a_one_shot_of_timer_2_leaves_its_output_high() -> None:
    code = DS0 + b"\xb0\xb0\xe6\x43\x31\xc0\xe6\x42\xe6\x42\xb0\x01\xe6\x61"
    # (mov al,B0h: mode 0 ; count 0 ; its gate opened ; then port 61h read again and again)
    code += b"\xb9" + struct.pack("<H", 4001) + b"\xe4\x61\xe2\xfc" + store_al(OUT)
    code += b"\xe4\x61" + store_al(OUT + 1) + HALT
    emu = bios_emu.BiosEmulator(rom(code))
    emu.run(0xF000, 0xFFF0)
    assert all(value & 0x20 for value in emu.uc.mem_read(OUT, 2))


def test_a_one_shot_of_timer_0_is_in_service_in_its_handler() -> None:
    handler = b"\xb0\x0b\xe6\x20\xe4\x20\xa2" + struct.pack("<H", OUT)  # (OCW3: read ISR)
    handler += b"\xc6\x06" + struct.pack("<H", OUT + 1) + b"\x01\xb0\x20\xe6\x20\xcf"
    head = DS0 + b"\xeb" + bytes((len(handler),)) + handler
    code = head + b"\xbc\x00\x70" + set_vector(8, 0xE000 + len(DS0) + 2)
    code += b"\xb0\xfe\xe6\x21\xb0\x30\xe6\x43\x31\xc0\xe6\x40\xe6\x40\xfb"
    # (IRQ 0 let through ; mode 0, count 0 ; sti ; port 61h read until the handler has run)
    code += b"\xe4\x61\x80\x3e" + struct.pack("<H", OUT + 1) + b"\x01\x75\xf7" + HALT
    emu = bios_emu.BiosEmulator(rom(code), timer_irq=True)
    emu.max_seconds = 20
    emu.run(0xF000, 0xFFF0)
    assert emu.uc.mem_read(OUT, 2) == b"\x01\x01"


# --- three makers' own setups of 1992 and 1993 --------------------------------------------------


def test_the_makers_own_bioses_are_told_by_their_texts() -> None:
    icl = image_of(0x20000, mark=icl_setup.MARK_1992 + b"  " + icl_setup.PROMPT_1992.encode())
    microtec = image_of(0x10000, mark=microtec_setup.MARK + microtec_setup.MENU.encode())
    olivetti = image_of(0x20000, mark=olivetti_setup.MARK + olivetti_setup.DIAGNOSTICS)
    tellers = (icl_setup.is_icl_1992, microtec_setup.is_microtec, olivetti_setup.is_olivetti)
    for image, right in ((icl, 0), (microtec, 1), (olivetti, 2), (image_of(0x20000), -1)):
        assert [tell(image) for tell in tellers] == [n == right for n in range(3)]


def test_olivettis_keyboard_controller_has_the_switches_and_answers_the_error() -> None:
    emu = olivetti_setup._Emulator(rom(DS0 + shown(b"Press F1 to continue") + HALT))
    emu._kbc_command(olivetti_setup.READ_SWITCHES)
    assert emu.kbc_queue == [olivetti_setup.SWITCHES]
    emu.kbc_queue = []
    emu._kbc_command(olivetti_setup.KEYBOARD_ENABLE)
    assert not emu.kbc_queue  # (no error yet)
    emu.run(0xF000, 0xFFF0)
    emu._kbc_command(olivetti_setup.KEYBOARD_ENABLE)
    assert emu.kbc_queue == olivetti_setup.F1
    emu.kbc_queue = []
    emu._kbc_command(olivetti_setup.KEYBOARD_ENABLE)
    assert not emu.kbc_queue


def test_microtecs_keyboard_reports_once_that_it_is_well() -> None:
    emu = microtec_setup._Emulator(rom(HALT))
    for expected in ([microtec_setup.TEST_PASSED], []):
        emu.kbc_queue = []
        emu._kbc_command(microtec_setup.KEYBOARD_ENABLE)
        assert emu.kbc_queue == expected


# --- images out of diskettes and programs ------------------------------------------------------


def test_an_ergopro_diskette_gives_the_smaller_image(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    small, large = image_of(0x20000, start=ICL), image_of(0x40000, start=ICL)
    files = {"B56.BIN": large, "B58.BIN": small}
    monkeypatch.setattr(screen_tools, "_fat_files", lambda img: files)
    assert screen_tools._from_disk(b"") == small
    files["B56.BIN"] = image_of(0x40000)  # (not ICL's: the largest, as on any diskette)
    assert screen_tools._from_disk(b"") == files["B56.BIN"]


def test_the_dimension_xps_pros_image_has_the_regular_bios_on_top(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    blocks = [bytearray(bytes([n]) * 0x10000) for n in range(1, 5)]
    blocks[2][:9] = b"DELLBIOS\0"
    blocks[2][0xFFF0:0xFFF5] = b"\xea\x5b\xe0\x00\xf0"
    blocks[3][0xFFF0:0xFFF5] = b"\xea\x5b\xc0\x00\xf0"  # (starts the recovery only)
    data = b"program" + b"".join(blocks) + bios_emu.DELL_MARK
    monkeypatch.setattr(screen_tools.lzexe, "is_packed", lambda raw: True)
    monkeypatch.setattr(screen_tools.lzexe, "unpack", lambda raw: data)
    first, second, third, fourth = blocks
    assert screen_tools._dell_lzexe_image(b"") == second + first + fourth + third


def dxp_track(data: bytes, used: list[int]) -> bytes:
    """A track as Disk eXPress packs it, all literals: 16 byte values, each with a 4-bit code."""
    bits = f"{len(data):016b}"  # the symbols before the next trees
    # the tree of the code lengths' codes: 0 for "not used", 1 for "4 bits" (symbols 0 and 6)
    bits += f"{7:05b}" + "001" + "000" * 2 + "00" + "000" * 3 + "001"
    bits += f"{256:09b}" + "".join("1" if value in used else "0" for value in range(256))
    bits += f"{0:04b}{0:04b}"  # no distances
    bits += "".join(f"{used.index(b):04b}" for b in data)
    bits += "1" * (-len(bits) % 8)
    packed = int(bits, 2).to_bytes(len(bits) // 8, "big") + b"\xff" * 40  # (no trees behind it)
    return struct.pack("<H", len(packed)) + packed


def test_a_disk_express_image_is_found_by_its_first_sector_alone() -> None:
    sector = bytearray(b"\xf6" * 512)
    sector[11:24] = struct.pack("<HBHBHHBH", 512, 1, 1, 2, 16, 18, 0xF0, 1)
    sector[24:28] = struct.pack("<HH", 9, 2)
    sector[32:36] = bytes(4)
    sector[510:] = b"\x55\xaa"
    disk = bytes(sector) + bytes(range(16)) * 32 * 17
    disk = bytes(b if b in sector else 0xF6 for b in disk)
    used = sorted(set(disk))
    used = sorted(used + list(range(0x20, 0x20 + 16 - len(used))))
    tracks = [dxp_track(disk[at : at + 512 * 9], used) for at in (0, 512 * 9)]
    program = b"MZ" + b"\0" * 0xFFE
    assert dxp.disk_image(program + b"".join(tracks)) == disk


# --- Apricot's Trent: IBM SurePath Setup -------------------------------------------------------


def test_a_trents_image_has_the_bios_below_the_recovery_code() -> None:
    low = bios_emu.TRENT_MARK.ljust(0x20000, b"\1")
    high = surepath_setup.RECOVERY.ljust(0x20000, b"\2")
    assert surepath_setup.board_image(b"header" + (low + high) * 2) == high + low
    assert surepath_setup.is_surepath(low + high)
    assert not surepath_setup.is_surepath(high + low)


def ibm_pc(*codes: bytes) -> bytes:
    """An image as on IBM's flash diskettes: the BIOS with its reset vector in the lower half."""
    low = bytearray(b"".join(codes).ljust(0x20000, b"\1"))
    low[0x1FFE0:0x1FFF5] = b"IBM PC Co. BIOS \xea\xd4\x00\x00\xf0"
    return bytes(low) + b"\2" * 0x20000


def test_an_ibm_pcs_image_has_the_bios_in_its_lower_half() -> None:
    image = ibm_pc()
    assert surepath_setup.pc_image(image) == image[0x20000:] + image[:0x20000]
    assert surepath_setup.is_surepath(image)
    assert surepath_setup.pc_image(image[0x20000:] + image[:0x20000]) is None
    assert surepath_setup.pc_image(image + bytes(16)) is None


def test_an_ibm_pcs_board_follows_the_ports_its_code_uses() -> None:
    lx = surepath_setup.pc_board(ibm_pc(surepath_setup.PIIX4_DEVICE_2))
    assert (2, 3) in lx.pci_devices and not {0x78, 0x7C} & set(lx.board_chips)
    assert list(lx.spd) == [0x50] and lx.spd[0x50][11] == 2  # (ECC, in the first socket)
    switch = bytes.fromhex("e4780c1fe678")
    fx = surepath_setup.pc_board(ibm_pc(switch, surepath_setup.MODULE_BUS))
    assert fx.pci_devices[(0, 0)][2:4] == b"\x37\x12"
    assert {0x78, 0x7C, 0x7D} <= set(fx.board_chips)


def test_port_78h_shows_the_other_half_of_an_ibm_pcs_flash() -> None:
    show = store_al(OUT)  # each half shows its own byte at E000:0000
    code = DS0 + b"\xb8\x00\xe0\x8e\xc0\xb0\xff\xe6\x78\x26\xa0\x00\x00" + show  # bit 4 set
    code += b"\xb0\xef\xe6\x78\x26\xa0\x00\x00" + store_al(OUT + 1) + HALT  # and clear
    image = b"\5" * 0x20000 + b"\6" * 0x10000 + rom(code)
    # (the switch turns F0000 over too: the code is in both halves)
    image = image[:0x10000] + image[0x30000:] + image[0x20000:]
    emu = bios_emu.BiosEmulator(image)
    emu.board_chips[0x78] = surepath_setup.FlashHalf(emu)
    emu.run(0xF000, 0xFFF0)
    assert bytes(emu.uc.mem_read(OUT, 2)) == b"\5\6"


def netvista() -> bytes:
    image = bytearray(b"\1" * 0x80000)
    image[0x100:0x110] = surepath_setup.FILLER
    for at in (0x60100, 0x70200):
        code = surepath_setup.CACHE_FILLED + b"\x90" * 0x20 + surepath_setup.INVD
        image[at : at + len(code)] = code
    image[0x7FFF0:] = b"\xea\x60\xff\x00\xf0BOOT2120A\x00\xad"
    return bytes(image)


def test_a_netvistas_board_drops_the_cache_at_each_invd() -> None:
    image = netvista()
    assert surepath_setup.is_surepath(image) and surepath_setup.pc_image(image) is None
    assert not surepath_setup.is_surepath(image[:0x7FFF0] + b"\xea\x5b\xe0\x00\xf0" + bytes(11))
    assert surepath_setup._invd_addresses(image) == [0xE012F, 0xF022F]
    board = surepath_setup.netvista_board(image)
    assert board.pci_devices[(0, 0)][2:4] == b"\x24\x71" and board.under_cache == {}


@pytest.mark.parametrize("as_ram", (False, True))
def test_a_boot_block_has_its_stack_in_the_cache_until_invd(as_ram: bool) -> None:
    code = DS0 + b"\x66\xb9\x6e\x02\0\0\x66\xb8\6\6\6\6\x66\x89\xc2\x0f\x30"  # F0000: write-back
    code += b"\x0f\x20\xc0\x66\x0d\0\0\0\x40\x0f\x22\xc0"  # cr0 |= 40000000h
    code += b"\xb8\x00\xf0\x8e\xc0\x26\xc6\x06\x10\x00\x5a"  # F000:0010 = 5Ah
    read = b"\x26\xa0\x10\x00"
    code += read + store_al(OUT)
    invd = CODE_AT + len(code)
    code += b"\x0f\x08" + read + store_al(OUT + 1) + HALT
    image = bytearray(rom(code))
    image[-0x10000 + 0x10] = 0xA5
    emu = bios_emu.BiosEmulator(bytes(image))
    emu.pci_used = True  # (the ROM area is not plain RAM)
    emu._protect()
    if as_ram:
        emu.cache_as_ram([0xF0000 + invd])
    emu.run(0xF000, 0xFFF0)
    assert bytes(emu.uc.mem_read(OUT, 2)) == (b"\x5a\xa5" if as_ram else b"\xa5\xa5")


@pytest.mark.parametrize("at_59, opened", ((0, True), (0x3000, False)))
def test_zeros_at_58h_leave_the_810s_shadow_register_at_51h(at_59: int, opened: bool) -> None:
    def pci(reg: int, value: int) -> bytes:
        address, data = struct.pack("<I", 0x80000000 | reg), struct.pack("<I", value)
        code = b"\xba\xf8\x0c\x66\xb8" + address + b"\x66\xef"
        return code + b"\xba\xfc\x0c\x66\xb8" + data + b"\x66\xef"

    devices = {(0, 0): bios_emu.pci_config(0x8086, 0x7124, 0x060000)}
    code = pci(0x58, at_59) + pci(0x50, 0x3000) + HALT  # (51h = 30h: E0000 is RAM)
    emu = bios_emu.BiosEmulator(rom(code), devices=devices)
    emu.run(0xF000, 0xFFF0)
    assert (emu._pam_bits(8) == 3) == opened


def test_a_module_answers_on_an_ibm_pcs_two_pins() -> None:
    bus = surepath_setup.ModuleBus(bytes(range(256)))
    clock, data = 2, 1

    def level(value: int) -> None:
        bus.write(0x7C, value)

    def send(byte: int) -> int:
        for bit in range(7, -1, -1):
            one = byte >> bit & 1
            for value in (one, one | clock, one):
                level(value)
        return receive(1)

    def receive(bits: int) -> int:
        bus.write(0x7D, 0xFE)
        value = 0
        for _ in range(bits):
            level(data | clock)
            value = value << 1 | bus.read(0x7C) & data
            level(data)
        bus.write(0x7D, 0xFF)
        return value

    def begin() -> None:
        for value in (data, data | clock, clock, 0):
            level(value)

    for offset in (2, 11):  # (twice: the bus is free again after a byte not acknowledged)
        begin()
        assert (send(0xA0), send(offset)) == (0, 0)
        begin()
        assert send(0xA1) == 0
        assert receive(8) == offset
        for value in (data, data | clock, data, 0, clock, clock | data):  # no more, and stop
            level(value)
    begin()
    assert send(0xA2) == 1  # (no module in the second socket)


def test_exit_setup_is_seen_as_the_selected_line() -> None:
    screen = Screen()
    screen.write(12, 15, b"Continue", 0x3F)
    screen.write(12, 16, b"Exit Setup", 0x30)
    assert not surepath_setup.exit_selected(screen)
    screen.write(12, 16, b"Exit Setup", 0x3F)
    assert surepath_setup.exit_selected(screen)


def test_a_surepath_windows_lines_and_the_selected_one() -> None:
    before, after = Screen(), Screen()
    after.fill(10, 3, 40, 10, 0x17)
    after.write(10, 3, b"\xda" + b"\xc4" * 29 + b"\xbf", 0x17)
    after.write(10, 10, b"\xc0" + b"\xc4" * 29 + b"\xd9", 0x17)
    for row in range(4, 10):
        after.put(10, row, 0xB3, 0x17)
        after.put(40, row, 0xB3, 0x17)
    after.write(12, 6, b"\x10 Drives", 0x17)
    after.write(12, 7, b"\x07 Clock", 0x17)
    after.write(14, 7, b"Clock", 0x1F)
    after.write(12, 8, b"\x10 Port  [On ]", 0x17)
    window = surepath_setup.opened(before, after)
    assert window == (10, 3, 40, 10)
    assert surepath_setup.selected(after, window) == 7
    lines = [surepath_setup.line(after, window, row) for row in (6, 7, 8)]
    assert lines == [("Drives", True), ("Clock", True), ("Port [On ]", False)]
    assert surepath_setup.opened(after, after) is None


def early_image() -> bytes:
    low = bytes(0x8000) + b"\x04\x00" + surepath_setup.EARLY_PROMPT + b" SurePath"
    return low.ljust(0x10000, b"\1") + ibm_setup.VALUEPOINT.ljust(0x10000, b"\1")


def aptiva_image(code: bytes = b"") -> bytes:
    high = b"BG2US0M (C) COPYRIGHT IBM CORPORATION 1981, 1995 " + code
    return b"\4".ljust(0x10000, b"\0") + high.ljust(0xFFF0, b"\0") + b"\xea\x54\0\0\xf0".ljust(16)


def test_ibms_boards_of_1993_to_1998_and_their_chips() -> None:
    assert surepath_setup.is_early(early_image()) and not surepath_setup.is_aptiva(early_image())
    assert not surepath_setup.is_surepath(early_image()[0x10000:] + early_image()[:0x10000])
    aptiva = aptiva_image()
    assert surepath_setup.is_aptiva(aptiva) and not surepath_setup.is_early(aptiva)
    assert not surepath_setup.is_surepath(aptiva[:-16] + bytes(16))
    board = surepath_setup.early_board(aptiva)
    assert isinstance(board.board_chips[0x3F0], ibm_setup.Fdc37c665) and board.protect_socket
    board = surepath_setup.early_board(aptiva_image(surepath_setup.PNP_IO))
    assert isinstance(board.board_chips[0x370], ibm_setup.Fdc37c93x)
    board.board_chips[0xEA].write(0xEA, 2)
    assert board.board_chips[0xEB].read(0xEB) & 3 == 0  # (66 MHz)


def test_a_window_on_a_page_is_new_by_its_frame_or_title() -> None:
    def window(screen: Screen, corners: bytes, side: int, title: bytes) -> Screen:
        screen.write(10, 3, corners[:1] + b"\xc4" * 19 + corners[1:2], 0x17)
        screen.write(10, 8, corners[2:3] + b"\xc4" * 19 + corners[3:], 0x17)
        for row in range(4, 8):
            screen.put(10, row, side, 0x17)
            screen.put(30, row, side, 0x17)
        screen.write(12, 4, title, 0x17)
        return screen

    single, double = (b"\xda\xbf\xc0\xd9", 0xB3), (b"\xc9\xbb\xc8\xbc", 0xBA)
    first = window(Screen(), *double, b"Main Menu")
    assert surepath_setup.framed(Screen(), first) == (10, 3, 30, 8)
    clock = window(Screen(), *double, b"Main Menu")
    clock.write(12, 6, b"12:00:01", 0x17)  # (what changes inside is no new window)
    assert surepath_setup.framed(first, clock) is None
    assert surepath_setup.framed(first, window(Screen(), *double, b"Drives")) is not None
    assert surepath_setup.framed(Screen(), window(Screen(), *single, b"Drives")) is not None
    clock.put(10, 5, 0x20, 0x17)  # a window behind another one: its frame is not whole
    assert surepath_setup.framed(Screen(), clock) is None


@pytest.mark.parametrize("page", (0, 2))
def test_the_lines_of_1993_are_drawn_the_same_on_their_page(page: int) -> None:
    def drawn(routine: bytes) -> bytes:
        code = b"\xfc\x0e\x1f\xbe\x00\xe1\xbf\x0c\x00\xb9\x01\x00"  # ds:si text, di width, cx 1
        code += b"\xbb\x1e" + bytes((page,)) + b"\xba\x07\x05" + routine + HALT  # color, place
        emu = bios_emu.BiosEmulator(rom(code.ljust(0x100, b"\x90") + b"Setup\0"))
        emu.text_pages = True
        emu.run(0xF000, 0xFFF0)
        return bytes(emu.uc.mem_read(0xB8000 + page * 0x1000 + (5 * 80 + 6) * 2, 28))

    loops, direct = surepath_setup.DRAW_LINE_1993, surepath_setup.DRAW_LINE_1993_DIRECT
    line = drawn(loops)
    assert line[2:26] == b"".join(bytes((c, 0x1E)) for c in b"Setup       ")
    assert drawn(direct.ljust(len(loops), b"\x90")) == line


def test_an_ardi_programs_diskette_is_unpacked() -> None:
    disk = b"\xeb\x3c\x90".ljust(1474560, b"\5")
    packer = zlib.compressobj(wbits=-15)
    packed = packer.compress(b"Insert a diskette\0" + disk) + packer.flush()
    header = struct.pack("<HBHBHH", 512, 1, 1, 2, 224, 2880).ljust(0x26, b"\0")
    header += struct.pack("<I", len(packed))
    program = b"MZ\x00\x02".ljust(0x203, b"\0") + header + packed
    trailer = b"ARDI-(C)1991-1997-Daniel Valot\0".rjust(42, b"\0")
    assert sxd.ardi_image(program + trailer) == disk
    assert sxd.ardi_image(program + bytes(42)) is None
    assert sxd.ardi_image(program + b"\0" + trailer) is None


@pytest.mark.parametrize("spaces", (0, 3))
@pytest.mark.parametrize("pc", ("", "PC", "NETVISTA"))
def test_surepaths_lines_are_drawn_the_same_without_int_10h(spaces: int, pc: str) -> None:
    def drawn(routine: bytes) -> tuple[list[list[int]], list[list[int]]]:
        setup = b"\xfc\x55\x8b\xec\x53\x51\x52\x56\x57"  # cld ; push bp ; mov bp,sp ; push ...
        setup += b"\x8a\x5e\x0a" + b"\x8b\x56\x06" + b"\xb9" + struct.pack("<H", spaces) + b"\xb7\0"
        # (mov bl,[bp+10] ; mov dx,[bp+6] ; mov cx,spaces ; mov bh,0)
        body = setup + routine + b"\x5f\x5e\x5a\x59\x5b\x5d\xc3"
        call = b"\x0e\x1f"  # push cs ; pop ds
        if pc:  # (its strings are in segment 3000h: copied there, with their offsets)
            call += b"\xb8\x00\x30\x8e\xc0\xbe\x00\xe1\xbf\x00\xe1\xb9\x06\x00\xfc\xf3\xa4"
        for word in (0x1E, 12, 0x0507, 0xE100):  # color, width, row and column, text
            call += b"\x68" + struct.pack("<H", word)
        call += b"\xe8" + struct.pack("<H", len(HALT)) + HALT
        code = (call + body).ljust(0x100, b"\x90") + b"Setup\0"
        image = bytearray(rom(code))
        image[-0x10000 + 0x105 : -0x10000 + 0x107] = b"\x00\x30"
        screen = bios_emu.BiosEmulator(bytes(image)).run(0xF000, 0xFFF0)
        return screen.chars, screen.attrs

    loops, code = surepath_setup.DRAW_LINE, surepath_setup.DRAW_LINE_DIRECT
    if pc == "PC":
        loops, code = surepath_setup.DRAW_LINE_PC, surepath_setup.DRAW_LINE_PC_DIRECT
    elif pc:
        loops, code = surepath_setup.DRAW_LINE_NETVISTA, surepath_setup.DRAW_LINE_NETVISTA_DIRECT
    direct = code.ljust(len(loops), b"\x90")
    chars, attrs = drawn(loops)
    assert bytes(chars[5][7:20]) == (b" " * spaces + b"Setup").ljust(13)
    assert attrs[5][6:20] == [0x07] + [0x1E] * 12 + [0x07]
    assert drawn(direct) == (chars, attrs)


# --- setups read from the ROM ------------------------------------------------------------------


def whizpro_image() -> bytes:
    texts = {1: b"MY BIOS", 2: b"Menu", 3: b"Clock", 4: b"Speed", 5: b"Slow\tFast", 6: b"Secret"}
    texts |= {7: b"Choose a speed", 8: b"Enter: open", 9: b"Hour"}
    data = bytearray(b"\0" * 0x20)
    offsets = {}
    for number, text in texts.items():
        offsets[number] = len(data)
        data += text + b"\0"
    data += b"$SUTEXTA" + b"".join(struct.pack("<HH", n, at) for n, at in offsets.items())
    data += b"\xff\xff"
    fields = len(data) + 8
    for number, kind, row, default, label, values in (
        (1, 0, 0, 1, 4, 5),
        (2, whizpro_setup.HIDDEN, 1, 0, 6, 5),
        (3, whizpro_setup.NUMBER, 2, 7, 9, 0),
    ):
        field = struct.pack("<HHBB", number, kind, row, 0) + bytes(4) + bytes([default, 0, 0, 0])
        if number == 1:
            data += b"$SUFIELD"
        data += field + struct.pack("<3H", label, values, 7)
    end = len(data)
    data += b"$SUPAGES" + struct.pack("<7H", 0, 0, 2, 0, 8, 0, 0)
    data += struct.pack("<7H", 1, 0, 3, 7, 8, fields, end) + b"\xff\xff"
    data += b"$SUDRAWA\xff\xff"
    image = bytearray()
    for name, body in ((b"POST", b"code"), (b"STPT", bytes(data)), (b"STPK", b"code")):
        after = len(image) + 0x20 + len(body)
        head = b"\0\0{" + name + b"}"
        head += struct.pack("<HIIIHI", 0, len(body), 0, len(body), sum(body) & 0xFFFF, after)
        image += head.ljust(0x20, b"\0") + body
    return bytes(image).ljust(0x10000, b"\xff")


def test_whizpros_pages_are_read_from_their_tables() -> None:
    image = whizpro_image()
    assert whizpro_setup.is_whizpro(image) and not whizpro_setup.is_whizpro(image[1:])
    screens = {
        name: screen.text() for name, screen, _ in whizpro_setup.WhizproStatic(image).screens()
    }
    assert list(screens) == ["Menu", "Clock"]
    assert "Clock" in screens["Menu"] and "MY BIOS" in screens["Menu"]
    page = screens["Clock"]
    assert "Speed Fast" in page and "Hour 07" in page and "Choose a speed" in page
    assert "Secret" not in page


def insyde_image() -> bytes:
    data = bytearray(b"\0" * 2)

    def put(piece: bytes) -> int:
        data.extend(piece)
        return len(data) - len(piece)

    def words(*values: int) -> int:
        return put(struct.pack(f"<{len(values) + 1}H", *values, 0xFFFF))

    def text(piece: bytes) -> int:
        return put(piece + b"\0")

    items = {0x4011: 0, 0x4021: 0, 0x5001: 0, 0x8001: 0}
    items[0x8001] = put(struct.pack("<BBHHHH", 4, 20, 1, text(b"&Mode"), text(b"Pick one"), 0))
    struct.pack_into("<H", data, items[0x8001] + 8, words(text(b"Normal"), text(b"Quick")))
    items[0x5001] = words(0x8001, 0x0202, 0x0114)
    data += struct.pack("<HH", 0xFFFF, 6 << 8 | 30)
    for menu, entry, title in ((0x4011, 0x4021, b"&Main"), (0x4021, 0x5001, b"&Boot...")):
        lists = words(entry), words(text(title)), words(text(b"Help"))
        items[menu] = put(struct.pack("<3H", *lists))
    data += b"\xff\xff\xff\xff"
    pairs = b"".join(struct.pack("<HH", at, number) for number, at in items.items())
    data[-4:] = b"\0\0\0\0" + pairs + b"\xff\xff\xff\xff" + insyde_scu_setup.VERSION
    packed = b"".join(
        bytes([len(data[at : at + 16]) - 1]) + data[at : at + 16] for at in range(0, len(data), 16)
    )
    module = insyde_scu_setup.ENGLISH + b"\0\0" + struct.pack("<H", len(packed)) + bytes(6) + packed
    return b"\xee\x88BIOS SCU" + bytes(64) + module


def test_insydes_packed_data() -> None:
    assert insyde_scu_setup.unpack(b"\x02abc\x50\x03\x00d") == b"abcabcabcd"
    with pytest.raises(ValueError):
        insyde_scu_setup.unpack(b"\x00a\x50\x09")


def test_insydes_menus_and_dialogues_are_read_from_the_resources() -> None:
    image = insyde_image()
    assert insyde_scu_setup.is_insyde_scu(image)
    screens = {name: s.text() for name, s, _ in insyde_scu_setup.InsydeScu(image).screens()}
    assert list(screens) == ["Main", "Main - Boot"]
    assert "Boot..." in screens["Main"] and "Help" in screens["Main"]
    assert "Mode [  " in screens["Main - Boot"] and "Pick one" in screens["Main - Boot"]
    assert "Mode: Normal, Quick" in screens["Main - Boot"]  # (the default is not known)


def rbsu_text(item: int, option: int, kind: int, text: bytes) -> bytes:
    head = struct.pack("<BHBBBBB", 1, len(text) + 9, item, option, 1, kind, len(text) + 1)
    return head + text + b"\0"


def rbsu_record(page: int, item: int, place: int = 5) -> bytes:
    body = b"GATE" + bytes([item, place, 2]) + b"\x01\x2c\xbf\x40\x00\x02\x2c\xbf\x00\x00"
    return bytes([page]) + struct.pack("<H", len(body) + 3) + body


def rbsu_image() -> bytes:
    module = b"\x90" * 40 + rbsu_text(0, 0, 1, b"My Setup 1.0\r\nOurs")
    module += rbsu_text(4, 0, 0x0B, b"System") + rbsu_text(0x22, 0, 0x21, b"Advanced")
    for page, item, name, place in (
        (2, 0x10, b"Lamp", 5),
        (7, 0x20, b"More..", 11),
        (17, 0x30, b"Fan", 5),
    ):
        module += rbsu_record(page, item, place) + rbsu_text(item, 0, 5, name)
        if place == 5:
            module += rbsu_text(item, 1, 6, b"On") + rbsu_text(item, 2, 6, b"Off")
        module += rbsu_text(item, 0, 0x36, b"About " + name)
    packed = lha_module(b"rbsu.bin\0", module).replace(b"-lh5-", rbsu_setup.METHOD, 1)
    return (
        bytes(0x100) + lha_module(b"usb.bin\0", b"other" * 9).replace(b"-lh5-", b"-dc5-") + packed
    )


def test_hps_rbsu_pages_are_read_from_its_records() -> None:
    image = rbsu_image()
    assert rbsu_setup.is_rbsu(image)
    screens = {name: s.text() for name, s, _ in rbsu_setup.Rbsu(image).screens()}
    assert list(screens) == ["Main menu", "System", "Advanced", "Advanced - More"]
    assert "My Setup 1.0" in screens["Main menu"] and "Advanced" in screens["Main menu"]
    system = next(line for line in screens["System"].split("\n") if "Lamp" in line)
    assert (
        system.split() == ["│", "Lamp", "On", "/", "Off", "│"] and "About Lamp" in screens["System"]
    )
    assert "Fan" in screens["Advanced - More"]


def test_a_damaged_rbsu_is_not_read() -> None:
    image = bytearray(rbsu_image())
    image[-20] ^= 0x55
    assert not rbsu_setup.is_rbsu(bytes(image))


def test_icl_is_told_by_its_first_bytes() -> None:
    assert icl_setup.is_icl(image_of(0x20000, start=ICL))
    assert not icl_setup.is_icl(image_of(0x20000, mark=ICL))


def test_ibms_serial_and_parallel_ports_answer_where_their_registers_put_them() -> None:
    chip = ibm_setup.Pc8733x()
    chip.write(0x398, 0)
    chip.write(0x399, 0x03)  # the parallel port and the first serial one
    chip.write(0x398, 1)
    chip.write(0x399, 0x09)  # at 3BCh and 3E8h
    assert chip.bases() == (0x3BC, 0x3E8, 0)
    for port in (0x3BC, 0x3EF, 0x3F8, 0x378):
        chip.write(port, 0x5A)
    assert [chip.read(p) for p in (0x3BC, 0x3EF, 0x3F8, 0x378)] == [0x5A, 0x5A, 0xFF, 0xFF]
    chip.write(0x3E9, 0xFF)  # interrupt enable: four bits; line status: nothing to send
    assert (chip.read(0x3E9), chip.read(0x3ED)) == (0x0F, 0x60)
    chip.write(0x3EB, 0x80)  # the divisor stands apart
    chip.write(0x3E9, 0x12)
    assert chip.read(0x3E9) == 0x12
    chip.write(0x3EB, 0x03)
    assert chip.read(0x3E9) == 0x0F

    aptiva = ibm_setup.AptivaIo()
    for index, value in ((0xC0, 0x0E), (0xC1, 0x0A)):
        aptiva.write(0x108, index)
        aptiva.write(0x109, value)
    assert aptiva.bases() == (0x378, 0x3F8, 0x2E8)


def test_smcs_io_chips_are_opened_by_55h_twice() -> None:
    chip = ibm_setup.Fdc37c665()
    chip.write(0x3F0, 0x0D)
    assert chip.read(0x3F1) == 0xFF  # (locked)
    for value in (0x55, 0x55, 0x0D):
        chip.write(0x3F0, value)
    assert chip.read(0x3F1) == 0x65
    for index, value in ((1, 0x06), (2, 0x4D)):
        chip.write(0x3F0, index)
        chip.write(0x3F1, value)
    assert chip.bases() == (0x378, 0x2F8, 0x3F8)
    chip.write(0x3F0, 0xAA)
    assert chip.read(0x3F1) == 0xFF

    pnp = ibm_setup.Fdc37c93x()
    pnp.write(0x370, 0x55)
    pnp.write(0x370, 0x55)
    for index, value in (
        (7, 3),
        (0x60, 3),
        (0x61, 0xBC),
        (0x30, 1),
        (7, 5),
        (0x60, 2),
        (0x61, 0xF8),
    ):
        pnp.write(0x370, index)
        pnp.write(0x371, value)
    assert pnp.bases() == (0x3BC, 0, 0)  # (the serial port has an address, but is off)
    pnp.write(0x3BC, 0x5A)
    assert (pnp.read(0x3BC), pnp.read(0x2F8)) == (0x5A, 0xFF)


def test_a_valuepoints_image_has_its_halves_swapped() -> None:
    bios = b"6611GG22119900  " + ibm_setup.VALUEPOINT
    high = bios.ljust(0x10000, b"\1")
    entry = bytes.fromhex("0e5b81c3530381eb00008edbe80100cb")
    low = (b"\x55\xaa".ljust(0x8000, b"\2") + entry).ljust(0x10000, b"\3")
    assert ibm_setup.valuepoint_image(high + low) == low + high
    assert ibm_setup.valuepoint_image(low + high) == low + high
    assert ibm_setup.valuepoint_image(high + low.replace(entry, bytes(16))) is None
    assert ibm_setup.valuepoint_image(high) is None


def test_a_valuepoints_ports_follow_its_board_registers() -> None:
    chip = ibm_setup.ValuePointIo()

    def setup(select: int, register: int, value: int) -> None:
        chip.write(0x94, select)
        chip.write(0x100 + register, value)
        assert chip.read(0x100 + register) == value

    setup(0x7F, 2, 0x0C)  # the board's: the first serial port on, at 3F8h
    setup(0xFB, 2, 0x34)  # the second chip's: serial port and parallel port 378h on
    setup(0xFB, 3, 1)  # (2F8h)
    assert chip.bases() == (0x378, 0x3F8, 0x2F8)
    setup(0x7F, 2, 0x04)
    setup(0xFB, 2, 0x50)
    assert chip.bases() == (0x278, 0x2F8, 0)
    chip.write(0x94, 0xFF)
    assert chip.read(0x102) == 0xFF  # (no setup registers seen)
    chip.write(0x2FB, 0x55)
    assert (chip.read(0x2FB), chip.read(0x3FB)) == (0x55, 0xFF)
    assert (chip.read(0xE8) & 0x0F, chip.read(0xE8) >> 4, chip.read(0xE9)) == (0, 15, 0xFF)
    chip.write(0xE3, 0x7F)
    chip.write(0xE0, 0x81)
    chip.write(0xE1, 4)
    assert (chip.read(0xE3), chip.read(0xE0), chip.read(0xE1)) == (0x7F, 0x81, 4)


def test_a_video_bios_at_e0000_is_not_written_over() -> None:
    code = DS0 + b"\xb8\x00\xe0\x8e\xc0\x26\xc6\x06\x00\x00\x5a\x26\xa0\x00\x00"  # E000:0 = 5Ah
    image = b"\5" * 0x10000 + rom(code + store_al(OUT) + HALT)
    emu = bios_emu.BiosEmulator(image, devices={})
    emu.pci_used = True
    emu.keep_e000_rom()
    emu.run(0xF000, 0xFFF0)
    assert emu.uc.mem_read(OUT, 1)[0] == 5


class Answered(ibm_setup.NoDisk):
    """The port the exception handler answers through: it always has."""

    def read(self, port: int) -> int:
        return 0


@pytest.mark.parametrize(
    ("access", "limit", "rights", "faults"),
    [
        (ibm_setup.ProtectionTest.READ[0], 0, 0x93, 1),  # a word read above the limit
        (ibm_setup.ProtectionTest.READ[0], 1, 0x93, 0),
        (ibm_setup.ProtectionTest.WRITE[0], 0xFFFF, 0x91, 1),  # a write to a read-only segment
        (ibm_setup.ProtectionTest.WRITE[0], 0xFFFF, 0x93, 0),
    ],
)
def test_ibms_protection_test_gets_its_faults(
    access: bytes, limit: int, rights: int, faults: int
) -> None:
    # protected mode (GDT: code F0000, data 0, 48h the segment tested); the handler counts in
    # bl, drops the error code and returns behind the access
    gdt, idt, handler = 0xE200, 0xE300, 0xE100
    size = access.index(b"\x2b\xc9")
    code = b"\x2e\x0f\x01\x16" + struct.pack("<H", 0xE280)  # lgdt cs:[E280h]
    code += b"\x2e\x0f\x01\x1e" + struct.pack("<H", 0xE288)  # lidt cs:[E288h]
    code += b"\xb8\x01\x00\x0f\x01\xf0\xea"  # mov ax,1 ; lmsw ax ; jmp far 8:next
    code += struct.pack("<HH", CODE_AT + len(code) + 4, 8)
    code += b"\xb8\x10\x00\x8e\xd8\x8e\xd0\xbc\x00\x70\x31\xdb\x31\xff\x31\xf6"
    code += b"\x6a\x48\x07" + access + b"\x88\xd8" + store_al(OUT) + HALT
    image = bytearray(rom(code))
    # inc bl ; pop ax ; push bp ; mov bp,sp ; add word [bp+2],size ; pop bp ; iret
    fault = b"\xfe\xc3\x58\x55\x8b\xec\x83\x46\x02" + bytes([size]) + b"\x5d\xcf"
    image[handler : handler + len(fault)] = fault
    image[gdt + 8 : gdt + 24] = bytes.fromhex("ffff00000f9b0000 ffff000000930000")
    image[gdt + 0x48 : gdt + 0x50] = struct.pack("<HHBBH", limit, 0x2000, 0, rights, 0)
    image[idt + 0x68 : idt + 0x70] = struct.pack("<HHBBH", handler, 8, 0, 0x86, 0)
    image[0xE280:0xE286] = struct.pack("<HI", 0x4F, 0xF0000 + gdt)
    image[0xE288:0xE28E] = struct.pack("<HI", 0x1FF, 0xF0000 + idt)
    emu = bios_emu.BiosEmulator(bytes(image))
    emu.board_chips[0x8A] = Answered()
    ibm_setup.ProtectionTest(bytes(image)).connect(emu)
    emu.run(0xF000, 0xFFF0)
    assert bytes(emu.uc.mem_read(OUT, 1)) == bytes([faults])


def ibm_pages(keys: list[str], pages: int) -> ibm_setup.IbmSetup:
    """A setup of that many pages, on the first one; keys: what was pressed."""

    class Pages:
        stopped_reason = "polling the keyboard"
        at = 1

        def press_keys(self, codes: list[int]) -> None:
            keys.append(next(k for k, v in ibm_setup.SCANCODES.items() if v == codes))
            self.at = min(self.at + 1, pages)

        def resume(self) -> Screen:
            screen = Screen()
            screen.write(0, 0, f"Configuration Utility   Page {self.at} of {pages}".encode(), 7)
            return screen

    setup = ibm_setup.IbmSetup.__new__(ibm_setup.IbmSetup)
    emu = Pages()
    setup.emu, setup.screen = emu, emu.resume()  # type: ignore[assignment]
    return setup


def test_ibms_setup_is_read_page_by_page() -> None:
    keys: list[str] = []
    names = [name for name, _, _ in ibm_pages(keys, 3).screens()]
    title = "Configuration Utility"
    assert names == [title, f"{title} (2)", f"{title} (3)"]
    assert keys == ["pgdn", "pgdn"]


def test_ibms_bios_needs_a_chipset_the_emulator_knows() -> None:
    text = b"(C) COPYRIGHT IBM CORPORATION 1981, 1994"
    assert ibm_setup.is_ibm(text + bios_emu.VL48X_IBM)
    assert ibm_setup.is_ibm(text + bios_emu.IBM_FC2F)
    assert not ibm_setup.is_ibm(text)
    assert not ibm_setup.is_ibm(bios_emu.IBM_FC2F)


def clock_register(chip: schneider.EuroXt, number: int, *value: int) -> int:
    """Read a register of the Euro XT's clock chip (or write value), half by half."""
    assert chip.read(0x25A) & 0x0F == 0  # ready
    chip.write(0x25A, number)
    if value:
        chip.write(0x25A, value[0] >> 4)
        chip.write(0x25A, value[0] & 0x0F)
        return value[0]
    return (chip.read(0x25A) & 0x0F) << 4 | chip.read(0x25A) & 0x0F


def test_the_euro_xts_clock_moves_its_values_in_halves() -> None:
    chip = schneider.EuroXt()
    assert clock_register(chip, 9) == 0
    clock_register(chip, 9, 0xA5)
    clock_register(chip, 10, 0x3C)
    assert (clock_register(chip, 9), clock_register(chip, 10)) == (0xA5, 0x3C)


def test_the_euro_xts_registers_and_its_monitor() -> None:
    chip = schneider.EuroXt()
    chip.write(0x255, 0x55)
    chip.write(0x253, 0x30)
    assert (chip.read(0x255), chip.read(0x253)) == (0x55, 0x20)  # (bit 4: a status)
    chip.write(0x230, 0xFF)
    first = chip.read(0x230)
    assert first ^ chip.read(0x230) == chip.MONITOR_BITS


def test_wangs_security_chip_takes_a_number_and_a_value() -> None:
    chip = wang_setup.SecurityChip()
    for command, value in ((0x2A, 0x21), (0x2C, 0x5A)):
        chip.write(0x32, command)
        chip.write(0x33, value)
    assert (chip.read(0x32), chip.read(0x33)) == (0x2C, 0x5A)
    chip.write(0x32, 0x20)
    assert chip.read(0x33) == 0  # (its state: no password)


def test_wangs_options_open_with_their_own_keys(monkeypatch: pytest.MonkeyPatch) -> None:
    titles = [title.encode() for title, _ in wang_setup.SCREENS]
    keys = [key for _, key in wang_setup.SCREENS]
    typed: list[list[int]] = []

    def shown(self: bios_emu.BiosEmulator, *_args: int) -> Screen:
        self.stopped_reason = "waiting for a key"
        screen = Screen()
        if len(typed) > 1 and typed[-1] in keys:  # (the first key is lost)
            screen.write(0, 0, titles[keys.index(typed[-1])], 0x07)
        return screen

    monkeypatch.setattr(bios_emu.BiosEmulator, "run", shown)
    monkeypatch.setattr(bios_emu.BiosEmulator, "resume", shown)
    monkeypatch.setattr(bios_emu.BiosEmulator, "press_keys", lambda self, key: typed.append(key))
    image = rom(HALT)
    assert not wang_setup.is_wang(image)
    text = wang_setup.MAKER + b"".join(titles)
    setup = wang_setup.WangSetup(text + image[len(text) :])
    assert [title.encode() for title, _, _ in setup.screens()] == titles
    esc = wang_setup.ESC
    assert typed == [keys[0], keys[0], esc, keys[1], esc]

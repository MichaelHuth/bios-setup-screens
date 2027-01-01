"""The boards behind Dell's packed and older setups: the Dimensions of 2005-07 (dell_3000), the
PowerEdge 2100 (dell_2100), the Dimension XPS P60 and what the emulator got for them."""

from __future__ import annotations

import bios_emu
import dell_2100
import dell_3000
import dell_server
import dell_setup
import pytest
from minirom import HALT, rom
from PIL import Image
from textscreen import Screen

BLUE, WHITE, YELLOW = (0, 0, 168), (252, 252, 252), (252, 252, 84)


def packed(name: bytes, size: int = 0x70000) -> bytes:
    """An image with nothing but a boot block that names the machine."""
    image = bytearray(rom(HALT)).rjust(size, b"\xff")
    image[-0x8000 : -0x8000 + len(name) + 1] = name + b"\0"
    return bytes(image)


def dimension(name: bytes = b"Dell System 5000") -> bios_emu.BiosEmulator:
    image = packed(name)
    emu = bios_emu.BiosEmulator(image, ram_mb=64, devices=dell_server.devices(image))
    dell_server.fit(emu)
    return emu


def drawn(lines: dict[int, bytes], selected: int) -> Screen:
    """A graphical setup's picture with these lines of text, one of them on another background."""
    text = Screen(100, 37)
    image = Image.new("RGB", (800, 600), BLUE)
    for row, line in lines.items():
        back = YELLOW if row == selected else BLUE
        image.paste(back, (0, row * 16, 800, row * 16 + 16))
        for col, ch in enumerate(line):
            for at in range(128):
                if text.font[ch * 16 + at // 8] & 0x80 >> at % 8:
                    image.putpixel((32 + col * 8 + at % 8, row * 16 + at // 8), WHITE)
    return bios_emu._picture_screen(image)


def test_a_board_is_known_by_the_boot_blocks_name() -> None:
    assert dell_setup.system_name(packed(b"Dell System GX240")) == "Dell System GX240"
    assert dell_setup.system_name(rom(HALT)) == ""
    xps = dell_3000.board_of(packed(b"Dell System DXP061"))
    assert xps is not None and xps.host == dell_3000.P965
    assert dell_3000.board_of(packed(b"Dell System 9999")) is None
    assert dell_3000.board_of(rom(b"Dell System 5000\0" + HALT)) is None  # (not such an image)


def test_a_setup_that_stays_packed_names_the_machine() -> None:
    message = dell_setup.packed_setup(packed(b"Dell System 780", 0x1F0000))
    assert '"Dell System 780"' in message and "memory controller" in message


def test_the_configuration_space_is_in_memory_too() -> None:
    emu = dimension()
    base = 0xE0000000
    assert emu.pci_devices[(31, 0)][:4] == b"\x86\x80\xb8\x27"
    assert base in emu.kept_space and base + 0x100000 not in emu.kept_space
    assert emu.uc.mem_read(dell_3000.OWN_FLASH, 4) == b"\xff" * 4


def test_only_the_xps_has_a_second_sata_controller() -> None:
    assert (31, 5) not in dimension().pci_devices
    assert (31, 5) in dimension(b"Dell System DXP061").pci_devices


def test_the_p965s_strobe_has_a_preamble_and_a_pulse_each_clock() -> None:
    emu = dimension()
    levels = ""
    for quarters in range(dell_3000.PREAMBLE, dell_3000.PREAMBLE + 12):
        emu.uc.mem_write(0x1000 + 0x24A, bytes([quarters // 4]))
        emu.uc.mem_write(0x1000 + 0x53D, bytes([quarters % 4 << 2]))
        levels += str(dell_3000._strobe_level(emu.uc, 0x1000))
    assert levels == "000011001100"


def test_the_firmware_hub_takes_commands_only() -> None:
    emu, hub = dimension(), bios_emu.FirmwareHub()
    top = 0xFFF80000
    hub.write(emu.uc, top, 0x12)
    assert emu.uc.mem_read(top, 1) == b"\xff"
    for at, value in ((0x5555, 0xAA), (0x2AAA, 0x55), (0x5555, 0xA0), (0, 0x12)):
        hub.write(emu.uc, top + at, value)
    assert emu.uc.mem_read(top, 1) == b"\x12"
    for at, value in ((0x5555, 0xAA), (0x2AAA, 0x55), (0x5555, 0x90)):
        hub.write(emu.uc, top + at, value)
    assert emu.uc.mem_read(top, 2) == hub.ID
    hub.write(emu.uc, top, 0xF0)
    assert emu.uc.mem_read(top, 2) == b"\x12\xff"


def test_the_clock_tells_a_power_loss_once() -> None:
    emu = bios_emu.BiosEmulator(rom(HALT))
    emu.rtc_valid = 0x00
    emu._out(emu.uc, 0x70, 1, 0x0D, None)
    assert [emu._in(emu.uc, 0x71, 1, None) & 0x80 for _ in range(2)] == [0x00, 0x80]


def test_a_hard_reset_restores_the_chipset_but_not_what_the_battery_keeps() -> None:
    emu = dimension()
    emu.power_on_pci = {slot: bytes(cfg) for slot, cfg in emu.pci_devices.items()}
    kept = next(iter(bios_emu.ICH_RTC_WELL))
    emu.pci_devices[(0, 0)][0x90] = 0x30
    emu.pci_devices[(31, 0)][kept] = 0x5A
    emu._hard_reset()
    assert emu.pci_devices[(0, 0)][0x90] == 0 and emu.pci_devices[(31, 0)][kept] == 0x5A


def test_a_picture_is_read_back_as_text() -> None:
    screen = drawn({3: b"System", 4: b"  Drives", 5: b"  Boot"}, selected=4)
    assert screen.text().split("\n")[3].strip() == "System"
    assert screen.image is not None
    row = dell_setup.selected_row(screen)
    assert row == 4 and dell_setup.tree_entry(screen, row) == "Drives"
    assert dell_setup.selected_row(Screen()) == -1  # (a text screen)


def test_the_440fx_resets_through_its_own_register() -> None:
    emu = bios_emu.BiosEmulator(rom(HALT), host_id=0x1237)
    emu.cf9_resets_in_place = 1
    emu._out(emu.uc, 0xCF8, 4, 0x80000090, None)
    emu._out(emu.uc, 0xCFF, 1, 0x02, None)
    assert not emu.cpu_reset_pending
    emu._out(emu.uc, 0xCFF, 1, 0x06, None)
    assert emu.cpu_reset_pending and not emu.pci_devices[(0, 0)][0x93] & 0x04
    with pytest.raises(bios_emu.Stop):
        emu._out(emu.uc, 0xCFF, 1, 0x06, None)


def test_the_poweredge_2100s_flash_shows_its_bios_twice() -> None:
    bios = bytearray(b"\x01" * 0x10000 + rom(HALT))
    bios[0x100 : 0x100 + len(dell_2100.COPY_TO_RAM)] = dell_2100.COPY_TO_RAM
    program = b"program" + b"\x55" * 0x40000 + bytes(bios) + b"more"
    flash = dell_2100.whole_flash(program, len(program) - 4)
    assert flash[:0x40000] == b"\x55" * 0x40000 and flash[0x40000:] == bytes(bios) * 2
    assert dell_2100.is_poweredge_2100(flash) and not dell_2100.is_poweredge_2100(bytes(bios))
    emu = dell_2100.emulator(flash, bytes(128))
    assert emu.uc.mem_read(0xFFFC0000, 1) == b"\x01"  # (what POST copies to 70000h)
    emu._out(emu.uc, 0xE8, 1, 7, None)
    emu._out(emu.uc, 0xE9, 1, 0x20, None)
    assert emu._in(emu.uc, 0xE9, 1, None) == 0x20
    assert emu._in(emu.uc, dell_2100.CPU_JUMPERS, 1, None) >> 6 in (1, 2)


def test_the_p60s_bios_is_the_lower_half() -> None:
    lower = bytearray(rom(HALT))
    lower[0x100 : 0x100 + len(dell_setup.ALT_P_HELP)] = dell_setup.ALT_P_HELP
    assert dell_setup.is_dell_p60(bytes(lower) + rom(HALT))
    assert not dell_setup.is_dell_p60(rom(HALT) + bytes(lower))

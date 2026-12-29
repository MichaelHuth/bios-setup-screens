"""AMI's MegaPlex server boards (450NX): shadow RAM in the MIOC's registers, and the health
monitoring's I2C bus and LM78s (megaplex)."""

import bios_emu
import megaplex
from minirom import HALT, rom

DATA, CONTROL = 0x468, 0x469


def started(bus: megaplex.Pcf8584, address: int) -> int:
    """A start condition with the slave's address, as the BIOS sends it; the status then."""
    bus.write(CONTROL, 0xC1)  # (the bus switched on)
    bus.write(DATA, address)
    bus.write(CONTROL, 0xC5)
    return bus.read(CONTROL)


def test_the_controller_passes_the_bios_check() -> None:
    bus = megaplex.Pcf8584({})
    for control, data in ((0x80, 0x55), (0xA0, 0x1C)):  # own address, clock
        bus.write(CONTROL, control)
        bus.write(DATA, data)
        assert bus.read(DATA) == data
    bus.write(CONTROL, 0xC1)
    assert bus.read(CONTROL) == 0x81  # nothing pending, bus free


def test_an_address_without_a_chip_is_not_acknowledged() -> None:
    bus = megaplex.Pcf8584({})
    assert started(bus, 0x40) == megaplex.NO_ACK
    bus.write(CONTROL, 0xC3)
    assert bus.read(CONTROL) == 0x81


def test_a_thermometer_after_a_repeated_start() -> None:
    bus = megaplex.Pcf8584({0x4A: megaplex.Thermometer(38)})
    assert started(bus, 0x94) == 0
    bus.write(DATA, 0x00)  # the temperature's register
    bus.write(CONTROL, 0x45)
    bus.write(DATA, 0x95)
    assert bus.read(CONTROL) == 0
    bus.read(DATA)  # (the address, still in the data register)
    assert [bus.read(DATA), bus.read(DATA)] == [38, 0]


def test_a_converter_gives_the_conversion_before() -> None:
    chip = megaplex.Converter(b"\x11\x22\x33\x44")
    chip.start()
    chip.write(0x05)  # from channel 1 on
    assert [chip.read() for _ in range(4)] == [0x80, 0x22, 0x33, 0x44]


def test_an_expanders_written_zeros_hold_its_pins_low() -> None:
    chip = megaplex.Expander(0xF3)
    chip.write(0x3F)
    assert chip.read() == 0x33


def test_an_lm78s_readings_stay_and_its_limits_are_kept() -> None:
    chip = megaplex.Lm78({0x20: 0x7D})
    for index, value, reads in ((0x20, 0xFF, 0x7D), (0x2B, 0x8A, 0x8A)):
        chip.write(0x465, index)
        chip.write(0x466, value)
        assert (chip.read(0x465), chip.read(0x466)) == (index, reads)


def test_a_450nxs_attribute_registers_switch_the_shadow_ram() -> None:
    emu = bios_emu.BiosEmulator(rom(HALT + bios_emu.NX450_CODE), hints=b"\x86\x80\x11\x71")
    assert emu.nx450 and emu.board_chips
    assert (0, 0) not in emu.pci_devices
    image = bytes(emu.uc.mem_read(0xF1234, 1))
    emu.pci_addr = 0x80008060
    for value, shows in ((0x30, image), (0x00, image), (0x30, b"\x5a")):  # DRAM, ROM, DRAM
        emu._pci_write(0xCFD, 1, value)
        emu._apply_shadow()
        assert bytes(emu.uc.mem_read(0xF1234, 1)) == shows
        if value and shows == image:
            emu.uc.mem_write(0xF1234, b"\x5a")


def test_the_ap450gx_has_its_expanders_on_the_same_controller() -> None:
    ports = megaplex.ap450gx_bus()
    bus = ports[0xCA0]
    assert isinstance(bus, megaplex.Pcf8584) and ports[0xCA1] is bus
    assert set(bus.devices) == {0x20, 0x21, 0x38, 0x39}


def test_a_processor_cards_pins_change_while_pin_7_is_held_low() -> None:
    card = megaplex.SlotCard(0xB0, 0x61)
    assert card.read() == 0xB0
    card.write(0x7F)
    assert card.read() == 0x61

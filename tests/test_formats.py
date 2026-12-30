"""The firmware readers on images the tests build: AMI module chains, Phoenix BCP chains and
TrustedCore volumes, Award option lists and extension labels, PhoenixBIOS 4.0 templates and
UEFI forms.
Several cases are defects found in real images and fixed, kept here so they stay fixed."""

from __future__ import annotations

import io
import random
import struct
import zipfile

import pytest

import acer_setup
import ami
import ami7_setup
import ami_hiflex_setup
import ami8_static_setup
import award6_setup
import award_cf_bug
import award_emu_setup
import award_menubar_setup
import award_setup
import bios_emu
import bios_summary
import hfjump_setup
import intel_setup
import intelexp_setup
import phoenix
import phx2
import phoenix_tc_setup as tc
import pulldown_setup
import screen_tools
import sqx
import uefi_setup
import winbios_setup
from textscreen import Screen
from builders import (
    AmiModule,
    FfvFile,
    PhoenixModule,
    StringPack,
    ami_image,
    ffv_image,
    lha_module,
    phoenix_image,
    pick_record,
    template,
)

SETUP = b"setup client " * 200
FONT = random.Random(3).randbytes(1500)


# --- AMIBIOS -------------------------------------------------------------------------------


def test_ami_chain_last_to_first() -> None:
    image = ami_image(
        [AmiModule(0x00, b"post " * 300), AmiModule(0x04, SETUP), AmiModule(0x19, FONT, False)]
    )
    info, modules = ami.extract(image)
    assert info["version"] == "0800" and info["date"] == "01/01/99"
    assert [m["id"] for m in modules] == [0x19, 0x04, 0x00]
    assert [m["name"] for m in modules] == ["ADM Font", "Setup Client", "POST"]
    assert modules[0]["data"] == FONT and not modules[0]["compressed"]
    assert modules[1]["data"] == SETUP and modules[1]["compressed"]
    assert "boot_block" in info


def test_ami_pci_and_language_modules_are_named_by_their_load_address() -> None:
    image = ami_image(
        [
            AmiModule(0x20, b"\x55\xaa rom", False, load=0x1234_8086),
            AmiModule(0x21, b"GNALSU", False, load=0x656E),
        ]
    )
    names = {m["id"]: m["file_name"] for m in ami.extract(image)[1]}
    assert names == {0x20: "pci_8086_1234.rom", 0x21: "lang_en.bin"}


def test_ami_large_stored_module_takes_its_length_from_before_the_header() -> None:
    big = bytes(range(256)) * 300
    modules = ami.extract(ami_image([AmiModule(0x2A, big, compressed=False, big=True)]))[1]
    assert modules[0]["data"] == big


def test_ami_cim_x_modules_are_stored_whatever_their_flag() -> None:
    image = bytearray(ami_image([AmiModule(0x40, b"CIM-X" * 50, compressed=False)]))
    at = 0x1000
    image[at + 7] = 0  # (the flag says compressed)
    modules = ami.extract(bytes(image))[1]
    assert modules[0]["data"] == b"CIM-X" * 50 and not modules[0]["compressed"]


def test_ami_cpu_signature_is_one_the_post_modules_table_lists() -> None:
    def post(*tables: list[tuple[int, int]]) -> dict:
        data = bytearray(0x100)
        for k, entries in enumerate(tables):
            at = 0x80 + 0x40 * k
            search = b"\x24\xf0\x0a\xc9\x74\x02\x0c\x0f\xbb" + struct.pack("<H", at) + b"\xe8\0\0"
            data[0x10 + 0x10 * k : 0x10 + 0x10 * k + len(search)] = search
            table = b"".join(struct.pack("<HHH", s, f, 0) for s, f in entries + [(0xFFFF, 0x121)])
            data[at : at + 4] = struct.pack("<HH", at + 4 + len(table) - 6, 0x0A00)
            data[at + 4 : at + 4 + len(table)] = table
        return {"id": 0, "data": bytes(data)}

    # the newest ordinary processor (an OverDrive, 1xxxh, not); any stepping (Fh)
    table = [(0x051F, 0x15C2), (0x153F, 0x15D3), (0x054F, 0x15D3), (0x053F, 0x15D3)]
    assert ami.cpu_signature([post(table)]) == (0x0541, False)
    assert ami.cpu_signature([post([(0x0430, 0x0329)])]) == (0x0430, False)
    assert ami.cpu_signature([post([])]) is None  # (the unknown CPU only)
    # Intel's table empty, AMD's lists Athlons
    assert ami.cpu_signature([post([], [(0x060F, 0x15D2), (0x064F, 0x15D2)])]) == (0x0641, True)
    assert ami.cpu_signature([{"id": 1, "data": post([(0x051F, 0x15CB)])["data"]}]) is None


def test_ami_broken_pointer_is_an_error_not_a_crash() -> None:
    image = bytearray(ami_image([AmiModule(0x01, b"x" * 100)]))
    core = len(image) - 0x2000
    struct.pack_into("<HH", image, core + 18, 0, 0x0100)  # (an address below the image)
    modules = ami.extract(bytes(image))[1]
    assert modules and "outside the image" in modules[0]["error"]


def test_ami_core_header_needs_a_version() -> None:
    assert ami.find_core(b"..AMIBIOSC is mentioned here..." + bytes(100)) == 2  # (no other hit)
    image = b"AMIBIOSCxx" + bytes(50) + b"AMIBIOSC0700" + bytes(50)
    assert ami.find_core(image) == 60
    with pytest.raises(ValueError):
        ami.extract(bytes(1000))


# --- PhoenixBIOS (BCP) ----------------------------------------------------------------------


def test_phoenix_chain_with_each_compression() -> None:
    text = b"PhoenixBIOS Setup Utility " * 60
    image = phoenix_image(
        [
            PhoenixModule("B", b"bios code " * 200, comp=0),
            PhoenixModule("S", b"STRPACK-BIOS" + text, comp=5),
            PhoenixModule("T", text[:900], comp=3),
            PhoenixModule("E", SETUP, comp=5, ident=1, load=(0x1, 0x0)),
        ]
    )
    info, modules = phoenix.extract(image)
    assert info["version"] == "4.0 R6.0" and info["date"] == "01/01/00"
    assert [m["type"] for m in modules] == ["E", "T", "S", "B"]
    assert [m["name"] for m in modules] == ["setup", "template", "strings", "bioscode"]
    assert modules[0]["data"] == SETUP and modules[0]["load"] == "1000:0000"
    assert modules[1]["data"] == text[:900] and modules[1]["compression"] == "LZSS"
    assert modules[2]["data"] == b"STRPACK-BIOS" + text
    assert not any("error" in m for m in modules)


def test_phoenix_fragments_are_put_together() -> None:
    data = bytes(range(256)) * 20
    modules = phoenix.extract(phoenix_image([PhoenixModule("X", data, comp=0, fragments=3)]))[1]
    assert modules[0]["data"] == data and modules[0]["fragments"] == 3


def test_phoenix_pointer_128k_off_is_followed() -> None:
    image = bytearray(
        phoenix_image([PhoenixModule("B", b"a" * 50, comp=0), PhoenixModule("E", SETUP)], 0x40000)
    )
    second = image.find(b"\x00\x31\x31", 0x400 + 1) - 4  # (the setup module's header)
    image[second + 0x20000 : second + 0x20000 + 27] = image[second : second + 27]
    image[second : second + 27] = b"\xff" * 27  # (where the pointer leads: no header)
    struct.pack_into("<I", image, 0x1A + 0x77, 0xFFFC0000 | second)
    modules = phoenix.extract(bytes(image))[1]
    assert modules[0]["offset"] == second + 0x20000


def test_phoenix_unsupported_compression_keeps_the_raw_body() -> None:
    image = bytearray(phoenix_image([PhoenixModule("D", b"z" * 40, comp=0)]))
    image[0x400 + 10] = 7  # (compression type 7)
    module = phoenix.extract(bytes(image))[1][0]
    assert "not supported" in module["error"] and module["raw"] == b"z" * 40


def test_phoenix_trailing_data_after_the_flash_is_cut() -> None:
    image = phoenix_image([PhoenixModule("E", SETUP)], 0x200000) + b"trailer" * 100
    assert phoenix.extract(image)[1][0]["data"] == SETUP


def test_trustedcore_volume_files() -> None:
    image = ffv_image([FfvFile("_E00", SETUP), FfvFile("_T01", b"template " * 40, compressed=True)])
    info, modules = phoenix.extract(image)
    assert [(m["type"], m["id"], m["name"]) for m in modules] == [
        ("E", 0, "setup"),
        ("T", 1, "template"),
    ]
    assert modules[0]["data"] == SETUP and modules[1]["data"] == b"template " * 40
    assert modules[1]["compression"] == "LH5"


def test_not_phoenix() -> None:
    with pytest.raises(ValueError, match="BCPSEGMENT"):
        phoenix.extract(bytes(4096))


# --- Award ---------------------------------------------------------------------------------


def _menubar(ext: bytes, positions: list[int]) -> award_menubar_setup.AwardMenuBar:
    """A menu-bar reader with one item table per position word, an empty table after the
    first (the ROM's list goes on behind such a one)."""
    seg, at, table = bytearray(0x10000), 0x1000, 0x100
    for n, pos in enumerate(positions):
        end = table + award_setup.ITEM_SIZE
        struct.pack_into("<H", seg, table + 0x11, pos)
        records = [(table, end)] + ([(end, end)] if not n else [])
        for record in records:
            struct.pack_into("<HHH", seg, at, *record, 0)
            at += 6
        table = end
    struct.pack_into("<H", seg, at, 0xFFFF)
    bios = object.__new__(award_menubar_setup.AwardMenuBar)
    bios.seg, bios.list_ptr = bytes(seg), 0x1000
    bios._set_layout(ext)
    bios.items = bios._items()
    return bios


def test_menubar_item_lists_go_on_after_an_empty_table() -> None:
    bios = _menubar(b"", [0x0002 | 3 << 5 | 7 << 11, 0x0007 | 1 << 5])
    assert {page: [line for line, _ in v] for page, v in bios.items.items()} == {2: [3], 7: [1]}
    assert bios._target(bios.items[2][0][1]) == 7


def test_menubar_boards_with_more_than_32_pages() -> None:
    # (ASUS A8N-E and later: 6 bits of page, 4 of line, the target page from bit 10 on)
    ext = b"\x8b\x45\x11" + award_menubar_setup.WIDE_PAGES
    bios = _menubar(ext, [0x0003 | 5 << 6 | 0x25 << 10, 0x0025 | 1 << 6])
    assert {page: [line for line, _ in v] for page, v in bios.items.items()} == {3: [5], 0x25: [1]}
    assert bios._target(bios.items[3][0][1]) == 0x25


def test_award_option_lists_end_entries_at_nul_and_01h() -> None:
    # the I/O recovery times: "NA", seven blanks ended by 01h, then 8, 1 ... 7
    seg = (
        b"NA\0"
        + b"  \x01" * 6
        + b"  \x018 \x001 \x002 \x003 \x004 \x005 \x006 \x007 \x00Next label : \0"
    )
    assert award_setup._option(seg, 0, 0) == b"NA"
    assert award_setup._option(seg, 0, 8) == b"8 "
    assert award_setup._option(seg, 0, 9) == b"1 "  # (counting NULs only gave a label)
    assert award_setup._option(seg, 0, 15) == b"7 "
    assert award_setup._option(b"Disabled\0Enabled\0", 0, 1) == b"Enabled"


def _ext_module() -> tuple[bytes, list[str]]:
    labels = ["Virus Warning        : ", "CPU Level 1 Cache    : ", "Boot Sequence        : "]
    module = bytearray(0x400)
    for k, text in enumerate(labels):
        at = 0x200 + 0x40 * k
        module[at : at + len(text) + 1] = text.encode() + b"\0"
        struct.pack_into("<H", module, 0x101 + 2 * k, at)  # (an odd offset: BH6's is too)
    return bytes(module), labels


def test_award_extension_labels_found_in_the_awardext_module() -> None:
    module, labels = _ext_module()
    image = b"\xff" * 0x100 + lha_module(b"awardext.rom", module) + b"\xff" * 0x100
    tables = award_setup.extension_labels(image)
    assert [text for _, text in tables[0][1]] == labels
    assert award_setup._page_labels(tables, [0, 1, 2]) == tables[0]
    assert award_setup._page_labels(tables, [5]) is None  # (no table long enough)
    assert award_setup.extension_labels(b"\xff" * 0x100 + lha_module(b"other.bin", module)) == []


def test_award_label_tables_must_look_like_labels() -> None:
    module = bytearray(0x400)
    for k, text in enumerate([b"Intel Pentium", b"AMD-K6", b"Cyrix MII"]):
        at = 0x200 + 0x40 * k
        module[at : at + len(text) + 1] = text + b"\0"
        struct.pack_into("<H", module, 0x100 + 2 * k, at)
    assert award_setup.extension_labels(lha_module(b"awardext.rom", bytes(module))) == []


# --- PhoenixBIOS 4.0 templates --------------------------------------------------------------


def _items(records: list[bytes], strings: StringPack) -> list[dict]:
    data, table = template(records)
    return tc._items(data, tc.Strings(strings.pack, strings.base), table, 0, set(), ptr=0)


def test_template_pick_item_with_options() -> None:
    s = StringPack(["Floppy A:", "Select the drive.", "Disabled", "1.44 MB"])
    items = _items(
        [
            pick_record(
                s.refs["Floppy A:"],
                s.refs["Select the drive."],
                [s.refs["Disabled"], s.refs["1.44 MB"]],
            )
        ],
        s,
    )
    assert items[0]["prompt"] == "Floppy A:" and items[0]["options"] == ["Disabled", "1.44 MB"]


def test_template_marker_run_without_a_name_gives_no_options() -> None:
    s = StringPack(["Language:", "Pick the language."])  # (its help follows the prompt)
    items = _items(
        [pick_record(s.refs["Language:"], s.refs["Pick the language."], [0xFF00, 0xFF01, 0xFF02])],
        s,
    )
    assert items[0]["prompt"] == "Language:" and items[0]["options"] == []


def test_the_language_list_shows_the_name_after_its_prompt() -> None:
    # (the strings pack names its own language right after the prompt: "Language:\0English")
    s = StringPack(["Pick the language.", "Language:", "English  (US)"])
    items = _items(
        [pick_record(s.refs["Language:"], s.refs["Pick the language."], [0xFF00, 0xFF01, 0xFF02])],
        s,
    )
    assert items[0]["options"] == ["English  (US)"]


def test_template_references_into_the_middle_of_a_text_are_no_option() -> None:
    s = StringPack(["Type:", "help", "Write Protect:", "Auto"])
    stray = s.mid_text("Write Protect:")  # (would show "ite Protect:")
    items = _items([pick_record(s.refs["Type:"], s.refs["help"], [stray, s.refs["Auto"]])], s)
    assert items[0]["options"] == ["Auto"]


def test_template_rows_without_a_real_prompt_are_dropped() -> None:
    s = StringPack(["Real item:", "help", "Exit Saving Changes", "On"])
    cut = s.mid_text("Exit Saving Changes")  # (a prompt that is the end of another text)
    records = [
        pick_record(s.refs["Real item:"], s.refs["help"], [s.refs["On"]]),
        pick_record(0, 0, [s.refs["On"]]),  # (a word table read as a record: no prompt)
        pick_record(cut, s.refs["help"], [s.refs["On"]]),
    ]
    assert [i["prompt"] for i in _items(records, s)] == ["Real item:"]


def test_template_run_time_lists_of_phoenixbios_4_have_no_options() -> None:
    s = StringPack(["Boot order:", "help", "Floppy"])
    items = _items(
        [pick_record(s.refs["Boot order:"], s.refs["help"], [s.refs["Floppy"]], mode=0x01)], s
    )
    assert items[0]["options"] == []


# --- UEFI forms (IFR) -----------------------------------------------------------------------


def ifr(code: int, data: bytes = b"", scope: bool = False) -> bytes:
    return bytes((code, (len(data) + 2) | (0x80 if scope else 0))) + data


def checkbox(prompt: int, qid: int) -> bytes:
    # prompt, help, question id, var store, var offset, flags; then the checkbox flags
    return ifr(0x06, struct.pack("<HHHHHBB", prompt, 6, qid, 1, 0, 0, 0))


def test_a_setting_repeated_under_conditions_is_shown_once() -> None:
    # the same checkbox for three CPUs, each under its own (here: false) SUPPRESS_IF, and one
    # outside any condition twice (kept: nothing says only one is shown)
    variants = b"".join(
        ifr(0x0A, scope=True) + ifr(0x47) + checkbox(5, qid) + ifr(0x29) for qid in (10, 11, 12)
    )
    pkg = bytes(4) + (
        ifr(0x0E, bytes(16) + struct.pack("<HHB", 1, 2, 0), scope=True)
        + ifr(0x01, struct.pack("<HH", 1, 3), scope=True)
        + variants
        + checkbox(7, 20)
        + checkbox(7, 21)
        + ifr(0x29)
        + ifr(0x29)
    )
    (form_set,) = uefi_setup._parse_ifr(pkg)
    _, items = form_set.forms[1]
    assert [(i["prompt"], i["qid"]) for i in items] == [(5, 10), (7, 20), (7, 21)]


def test_award6_option_texts_skip_their_script_commands() -> None:
    # MSI's Cell Menu voltages call native code around the value (10h = native, 2
    # argument bytes, which may be 01h, the byte that also ends an entry)
    lang = bytearray(0x200)
    struct.pack_into("<HH", lang, 0x10, 1, 0x20)  # one section, its table at 20h
    struct.pack_into("<HH", lang, 0x20, 1, 0x40)  # one text, at 40h
    entries = b"\x10\xe5\x12\x10\x01\x13CPU Default\x10\xee\x12\x00" + b"1.50 V\x00"
    lang[0x40 : 0x40 + len(entries)] = entries
    bios = object.__new__(award6_setup.Award6)
    bios.lang = bytes(lang)
    interp = award_setup.Interpreter(b"", 0, None, [])  # type: ignore[arg-type]
    interp.lang = bios.lang
    interp.ops = {0x10: ("native", 2, -1)}
    interp.last_char = 0x15
    bios._interp = lambda screen, ext: interp  # type: ignore[method-assign]
    bios._in_language = lambda word: True  # type: ignore[method-assign]
    assert bios._option_text(0x0000, 0) == b"CPU Default"
    assert bios._option_text(0x0000, 1) == b"1.50 V"


def test_early_award_version_is_found_with_a_small_or_capital_v() -> None:
    for version in (b"v4.50", b"V3.03 NFS", b"Version V3.13c"):
        rom = b"Award Software  286 Modular BIOS " + version + b" SETUP"
        assert award_emu_setup.is_early_award(rom), version
    assert not award_emu_setup.is_early_award(b"Award Modular BIOS V6.00PG")


def test_award6_oem_pages_are_named_by_their_first_entries() -> None:
    # an OEM menu bar's pages that no entry opens: entries as (label, page it opens)
    pages = {
        1: [("Date (mm:dd:yy)", 0), ("Time (hh:mm:ss)", 0)],
        3: [("Virus Warning", 0)],
        4: [("DRAM Timing", 0)],
        5: [("Video Off Method", 0)],
        8: [
            ("First Boot Device", 0),
            ("Advanced BIOS Features", 3),
            ("Advanced Chipset Features", 4),
        ],
        13: [("Case Open Warning", 0), ("CPU Warning Temperature", 0), ("CPU FAN Speed", 0)],
        14: [("Init Display First", 0), ("OnChip IDE Device", 0), ("Onboard Device", 0)],
        17: [("PCI Slot 1  IRQ Select", 0), ("PCI Slot 2  IRQ Select", 0)],
        21: [  # (a page of all items: Power Management Setup is not its name)
            ("Advanced BIOS Features", 3),
            ("Advanced Chipset Features", 4),
            ("Power Management Setup", 5),
            ("ACPI Function", 0),
        ],
    }
    entries = {(page, i): entry for page, items in pages.items() for i, entry in enumerate(items)}
    bios = object.__new__(award6_setup.Award6)
    bios.items = {
        page: [(i, (page, i)) for i in range(len(items))] for page, items in pages.items()
    }
    bios.pages_only = True
    bar = ("Main", "Advanced", "Power", "Defaults", "Exit", "HW Monitor")
    table = b"".join(n.encode().ljust(16, b"\0") for n in bar) + b"X"
    bios._bar_table = lambda: table  # type: ignore[method-assign]
    bios._label = lambda e: entries[e][0]  # type: ignore[method-assign]
    bios._target = lambda e: entries[e][1]  # type: ignore[method-assign]
    assert bios.page_titles() == {
        1: "Main",
        3: "Advanced BIOS Features",
        4: "Advanced Chipset Features",
        5: "Power Management Setup",
        8: "Advanced",
        13: "HW Monitor",
        14: "Integrated Peripherals",  # (Award's own names: the bar has none for them)
        17: "PnP/PCI Configurations",
        21: "Page 21",
    }


def test_award6_sub_menus_are_named_by_their_path() -> None:
    # the main menu (page 8) opens pages 2 and 3; their Press Enter entries open 20 (four SATA
    # drives share it: named by the first), 27 and, from 27, 21; 22 is opened by nothing
    pages = {
        8: [("Standard CMOS Features", 2), ("Advanced BIOS Features", 3), ("Save & Exit", 0)],
        2: [("Date", 0), ("SATA 1 Master", 20), ("SATA 2 Master", 20)],
        3: [("CPU  Feature", 27), ("Quick Boot", 0)],
        20: [("Capacity", 0)],
        27: [("Boot Sequence", 21), ("Back to the main menu", 8)],
        21: [("1.", 0)],
        22: [("Debug", 0)],
    }
    entries = {(page, i): entry for page, items in pages.items() for i, entry in enumerate(items)}
    bios = object.__new__(award6_setup.Award6)
    bios.items = {
        page: [(i, (page, i)) for i in range(len(items))] for page, items in pages.items()
    }
    bios.pages_only, bios.drawn_main, bios.main_page = False, False, 8
    bios._label = lambda e: entries[e][0]  # type: ignore[method-assign]
    bios._target = lambda e: entries[e][1]  # type: ignore[method-assign]
    assert bios.page_titles() == {
        2: "Standard CMOS Features",
        3: "Advanced BIOS Features",
        20: "Standard CMOS Features > SATA 1 Master",
        27: "Advanced BIOS Features > CPU Feature",
        21: "Advanced BIOS Features > CPU Feature > Boot Sequence",
    }


def _award6_page(items: list[tuple[int, int, str, str]]) -> award6_setup.Award6:
    """An Award 6.00PG reader with one page 7 of (line, flags, label, value)."""
    bios = object.__new__(award6_setup.Award6)
    seg = bytearray(0x1000)
    for n, (_, flags, _, _) in enumerate(items):
        struct.pack_into("<HH", seg, 0x20 * n, flags, 0x100)
    bios.seg = bytes(seg)
    bios.items = {7: [(line, 0x20 * n) for n, (line, _, _, _) in enumerate(items)]}
    bios.gigabyte = bios.drawn_page = bios.menu_level = False
    bios.titles = {7: "Power Management Setup"}
    interp = award_setup.Interpreter(b"", 0, Screen(80, 25), [0x71, 0x7F, 0x70])
    bios._frame = lambda which: (interp.screen, interp)  # type: ignore[method-assign]
    bios._top = lambda screen: 3  # type: ignore[method-assign,assignment]
    bios._target = lambda e: 0  # type: ignore[method-assign]
    bios._help = lambda e: ""  # type: ignore[method-assign]
    bios._label = lambda e: items[e // 0x20][2]  # type: ignore[method-assign]
    bios._drawn_label = lambda e: items[e // 0x20][2].strip(":")  # type: ignore[method-assign]
    bios._value = (  # type: ignore[method-assign]
        lambda e, flags, defaults: items[e // 0x20][3].encode()
    )
    bios._run_label = lambda it, e: None  # type: ignore[method-assign]
    return bios


def test_award6_alarm_on_the_last_row_makes_no_further_page() -> None:
    # (4pca4a19: 19 rows fill the panel; the minutes and seconds of the alarm, on its line,
    # went to an empty screen "(2/2)")
    rows = [(n, 0, f"Item {n}", "On") for n in range(1, 19)]
    alarm = [(19, 0, "Time Alarm", "00"), (19, 0, ":", "15"), (19, 0, ":", "30")]
    screen, info = _award6_page(rows + alarm).page(7)
    assert info["next_row"] is None
    assert screen.text().split("\n")[21].split() == ["00", "15", "30"]
    screen, info = _award6_page(rows + alarm + [(20, 0, "PWRON", "Off")]).page(7)
    assert info["next_row"] == 19


def test_award6_page_of_hidden_items_only_is_drawn() -> None:
    # (the BIOS clears the mark at run time: hardware monitor, CPU Feature)
    hidden = [(1, 8, "Thermal Management", "Auto"), (2, 8, "TM2 Bus VID", "0.700")]
    assert len(_award6_page(hidden).page(7)[1]["items"]) == 2
    mixed = hidden + [(3, 0, "Limit CPUID MaxVal", "Disabled")]
    assert [i["value"] for i in _award6_page(mixed).page(7)[1]["items"]] == ["Disabled"]


def test_uefi_form_on_two_paths_is_shown_on_the_shortest() -> None:
    # form 3 is linked from Main > Favorites (two levels) and from Advanced (one): depth first
    # it was "Main > Favorites > FAN Tuning", and Advanced's own entry was lost
    setup = object.__new__(uefi_setup.UefiSetup)
    names = {1: "Favorites", 2: "FAN Tuning", 3: "H/W Monitor", 4: "Fan 1"}
    setup.S = names
    ref = lambda sid, form: {"kind": "ref", "prompt": sid, "form": form}  # noqa: E731
    setup.forms = {
        10: ("", [ref(1, 11)]),
        11: ("", [ref(2, 13)]),
        12: ("", [ref(3, 13)]),
        13: ("", [{"kind": "text", "prompt": 4}]),
    }
    setup.tabs = [("Main", 10), ("Advanced", 12)]
    assert setup.page_list() == [
        ("Main", 0, 10, 0),
        ("Main > Favorites", 0, 11, 1),
        ("Advanced", 1, 12, 0),
        ("Advanced > H/W Monitor", 1, 13, 1),
    ]


def test_uefi_texts_have_no_language_code_and_signs_the_text_screen_can_show() -> None:
    setup = object.__new__(uefi_setup.UefiSetup)
    setup.S = {0: "eng", 1: "Intel\xae VT", 2: "Main"}
    setup.title = setup.copyright = ""
    setup.forms = {10: ("", [{"kind": "text", "prompt": 1, "help": 0, "text2": 0}])}
    setup.tabs = [("Main", 10)]
    assert setup.str(1) == "Intel\xae VT"  # (a graphical setup's font has it)
    ((_, screen, _),) = setup.screens()
    assert "Intel(R) VT" in screen.text() and "eng" not in screen.text()


def test_uefi_tabs_in_modules_of_their_own_are_joined() -> None:
    # the setup module has Advanced only; Main and Exit are form sets of two other modules,
    # each with its own string ids (1, 2 ... again) and form ids (1 again)
    setup = object.__new__(uefi_setup.UefiSetup)
    setup.S = {1: "Advanced", 2: "CPU Configuration"}
    setup.forms = {1: (1, [{"kind": "text", "prompt": 2}])}

    def module(title: str, prompt: str) -> tuple[list, object]:
        fs = uefi_setup.FormSet(1, 0)
        fs.forms = {1: (1, [{"kind": "action", "prompt": 2, "help": 0}])}
        fs.first = 1
        return [fs], lambda: {1: title, 2: prompt}

    main, exit_ = module("Main", "System Date"), module("Exit", "Save Changes")
    again = module("Advanced", "a second Advanced")  # (a tab name already there: left out)
    tabs = setup._joined_tabs([("Advanced", 1)], [exit_, main, again])
    assert [name for name, _ in tabs] == ["Main", "Advanced", "Exit"]
    main_form = dict(tabs)["Main"]
    assert setup.str(setup.forms[main_form][1][0]["prompt"]) == "System Date"
    assert setup.str(setup.forms[dict(tabs)["Exit"]][1][0]["prompt"]) == "Save Changes"
    assert setup.str(setup.forms[1][1][0]["prompt"]) == "CPU Configuration"


def test_phoenix_static_prompt_ends_at_a_comment_or_translation() -> None:
    assert tc._one_line("CN Microcode update\r;add string into via.str") == "CN Microcode update"
    assert tc._one_line("PCI Interrupt Mapping INTD#:\r#@040") == "PCI Interrupt Mapping INTD#:"
    assert tc._one_line("Processor 0 Type\rtxt fr\rProcesseur type 0") == "Processor 0 Type"
    assert tc._one_line("SATA AHCI \r .txt kr\rSATA AHCI") == "SATA AHCI "
    assert tc._one_line("Simultanceous Multi\rThreading") == "Simultanceous Multi Threading"
    # a mode 01h list is filled at run time: its fields are no option texts
    assert tc._options(lambda ref: "FAN2:", 0x01, [1, 2, 3, 4, 5, 6, 7, 8, 9]) == []
    assert tc.RUNTIME_NAME.fullmatch("22222222222222222222")


def test_hiflex_direct_start_takes_posts_monitor_setup() -> None:
    def call(at: int, to: int) -> bytes:
        return b"\xe8" + struct.pack("<h", to - (at + 3))

    # RunTime: a write routine with the index in AH, called by a run of mov ax,imm ; call
    runtime = bytearray(bytes.fromhex("9cfa52ba950286c4eeeb0086e042ee5a9dc3"))
    for value in (0x1370, 0x50FF, 0x0B1B):
        runtime += b"\xb8" + struct.pack("<H", value) + call(len(runtime) + 3, 0)
    # a read routine (in al,dx) is not a write routine: calls into it are left alone
    reader = len(runtime)
    runtime += bytes.fromhex("ba95028ac4ee42ecc3")
    for value in (0x0B00, 0x0B01, 0x0B02):
        runtime += b"\xb8" + struct.pack("<H", value) + call(len(runtime) + 3, reader)
    writes = hfjump_setup.monitor_writes(bytes(runtime), 0)
    assert writes == [(0x13, 0x70), (0x50, 0xFF), (0x0B, 0x1B)]
    # POST, loaded at offset 100h: the index in AL, a table walked by mov si ; mov cx ;
    # mov ax,cs:[si]
    post = bytearray(bytes.fromhex("5152ba9502ee4286c4ee5a59c3"))
    table = 40
    post += b"\xbe" + struct.pack("<H", 0x100 + table) + bytes.fromhex("b903002e8b04")
    post += call(len(post), 0) + bytes.fromhex("83c602e2f5c3")
    post = post.ljust(table, b"\x90") + bytes((0x13, 0x70, 0x0B, 0x5B, 0x5D, 0x00))
    writes = hfjump_setup.monitor_writes(bytes(post), 0x100)
    assert writes == [(0x13, 0x70), (0x0B, 0x5B), (0x5D, 0x00)]
    # a VT82C686A board's: (index, value) words, then mov dh,0Ch ; mov dl,al ; mov al,ah ; out
    via = bytearray(bytes((0x2B, 0xFF, 0x2C, 0x00, 0x47, 0xF0)))
    routine = len(via)
    via += bytes.fromhex("5251b60c8ad08ac4eee6eb595ac3")
    via += b"\xbe\x00\x00\xb9\x03\x00\x2e\x8b\x04" + call(len(via) + 9, routine)
    via += bytes.fromhex("83c602e2f5c3")
    assert hfjump_setup.monitor_writes(bytes(via), 0) == []  # (not the 295h routine)
    writes = hfjump_setup.monitor_writes(bytes(via), 0, hfjump_setup.VIA_MONITOR_WRITE)
    assert writes == [(0x2B, 0xFF), (0x2C, 0x00), (0x47, 0xF0)]


# --- Award INT 13h block-mode bug (0040:0076, C4h -> C0h) ------------------------------------

# the reported 4.50G entry: the control byte ORed into 0040:0076 before the drive count check
CF_ENTRY = bytes.fromhex(
    "0ae47506c646ff00eb0f80fc08742580fc15742080fc01741b8a56ffb008e84e08baf603ee"
    "24c026080676008a46ff3a46fe7312"
)
CF_MASK = bytes.fromhex("368a740980fe91743826f6067600c0741380e6f080fe40770b")
# later images: C4h, C5h and C6h jump past the mask
CF_GUARDED = bytes.fromhex(
    "368a740980fe91744780fec4742480fec5741f80fec6741a26f6067600c0741280e6f080fe40770a"
)


def test_the_award_cf_bug_is_found_where_both_pieces_are_there() -> None:
    found = award_cf_bug.check([("image", b"\x90" * 64 + CF_ENTRY + b"\x90" * 64 + CF_MASK)])
    assert found is not None and found["verdict"].startswith("affected (both bugs, as in")
    assert "AH=41h" in found["trigger"] and "workaround" in found


def test_award_images_whose_block_commands_skip_the_mask_are_not_affected() -> None:
    found = award_cf_bug.check([("image", CF_ENTRY + b"\x90" * 64 + CF_GUARDED)])
    assert found is not None and found["verdict"].startswith("not affected")
    assert "workaround" not in found
    assert award_cf_bug.check([("image", b"\x90" * 256)]) is None


def test_the_bios_summary_reports_the_award_cf_bug() -> None:
    image = bytearray(b"\xff" * 0x10000)
    image[0x100 : 0x100 + 24] = b"Award Modular BIOS v4.50G"[:24]
    image[0x1000 : 0x1000 + len(CF_ENTRY)] = CF_ENTRY
    image[0x2000 : 0x2000 + len(CF_MASK)] = CF_MASK
    bugs = bios_summary.summarize(bytes(image))["known_bugs"]
    assert bugs[0]["verdict"].startswith("affected")


def test_pulldown_setup_reads_its_bar_and_list_and_where_post_starts() -> None:
    lines = [
        " ┌" + "─" * 76 + "┐",
        " │    General    Peripherals    PnP/PCI    Hard Disk    Misc.     Exit        │",
        " └─╔══════════════════════════════╗" + "─" * 43 + "┘",
        "░░░║                              ║",
        "░░░║  Load Default CMOS Setting   ║",
        "░░░║  Set Date                 ►  ║",
        "░░░║  [√] Internal Cache          ║",
        "░░░╚══════════════════════════════╝",
    ]
    screen = Screen()
    for row, line in enumerate(lines):
        for col, ch in enumerate(line):
            screen.put(col, row, 0x10 if ch == "►" else ch.encode("cp437")[0], 0x07)
    assert pulldown_setup.menu_bar(screen) == [
        "General",
        "Peripherals",
        "PnP/PCI",
        "Hard Disk",
        "Misc.",
        "Exit",
    ]
    entries = pulldown_setup.pulldown_entries(screen)
    assert entries == [
        "Load Default CMOS Setting",
        "Set Date                 ►",
        "[√] Internal Cache",
    ]
    # a reset vector's near jump into zeros (a damaged dump): POST from F000:E05B
    rom = bytearray(0x10000)
    rom[0xFFF0:0xFFF3] = b"\xe9\x00\xc0"
    assert pulldown_setup._entry(bytes(rom)) == 0xE05B
    rom[0xBFF3] = 0xFA
    assert pulldown_setup._entry(bytes(rom)) == 0xFFF0


def test_acers_setup_utility_menu_and_page_titles() -> None:
    menu = Screen()
    rows = {
        0: "Setup Utility",
        8: "    \x07 System Information     \xe2",
        9: "    \x07 Disk Drives            \xe2",
        16: "      Load Default Settings  \xe2",
        17: "      Abort Settings Change  \xe2",
        24: "     <ALT+H>  Key Help",
    }
    for row, text in rows.items():
        for col, ch in enumerate(text.encode("latin-1")):
            menu.put(col + 20, row, ch, 0x1F)
    assert acer_setup.utility_entries(menu) == [
        "System Information",
        "Disk Drives",
        "Load Default Settings",
        "Abort Settings Change",
    ]
    page = Screen()
    for col, ch in enumerate(b"\xc4" * 28 + b" System Information " + b"\xc4" * 28):
        page.put(col + 1, 1, ch, 0x1F)
    assert acer_setup.utility_title(page) == "System Information"


def test_acers_setup_utility_with_its_titles_alone_in_the_first_line() -> None:
    menu, page = Screen(), Screen()  # (v80m2f1: the title in row 2, no frames)
    rows = (2, b"     Setup Utility"), (5, b"\x07 System Information"), (20, b"<Esc> Exit")
    for row, text in rows:
        for col, ch in enumerate(text):
            menu.put(col + 28, row, ch, 0x1F)
    for row, col, text in ((1, 31, b"System Information"), (4, 7, b"Processor ---  Pentium III")):
        for i, ch in enumerate(text):
            page.put(col + i, row, ch, 0x1F)
    assert acer_setup.utility_entries(menu) == ["System Information"]
    assert acer_setup.utility_title(menu) == ""
    assert acer_setup.utility_title(page) == "System Information"


def test_acer_boards_tell_their_chipset_by_the_registers_post_writes() -> None:
    def ids(written: dict[tuple[int, int], set[int]]) -> dict[tuple[int, int], int]:
        devices = acer_setup.chipset_devices(written) or {}
        return {k: c[2] | c[3] << 8 for k, c in devices.items()}

    rows, south = set(range(0x60, 0x70)), {0x44, 0x5B, 0x5E, 0x6D}
    aladdin_iii = ids({(0, 0): rows | {0x71, 0x72}, (2, 0): south})
    assert aladdin_iii == {(0, 0): 0x1521, (2, 0): 0x1523, (2, 1): 0x5219}
    aladdin_iv = {(0, 0): rows | {0x5C, 0x5D}, (2, 0): south, (12, 0): {0x77}}
    assert ids(aladdin_iv) == {(0, 0): 0x1531, (2, 0): 0x1533, (11, 0): 0x5229, (12, 0): 0x7101}
    banks = set(range(0x6C, 0x7C)) | {0x83, 0x84}
    pro_ii = ids({(0, 0): banks, (7, 0): south, (3, 0): {0x7D}})
    assert pro_ii[0, 0] == 0x1621 and pro_ii[1, 0] == 0x5247 and pro_ii[3, 0] == 0x7101
    piix4: dict[tuple[int, int], set[int]] = {(7, 0): {0x4E}, (7, 3): {0x40}}
    pam = set(range(0x59, 0x68))
    assert ids({(0, 0): pam, **piix4})[0, 0] == 0x7180
    assert ids({(0, 0): pam | set(range(0xD0, 0xD8)), **piix4})[0, 0] == 0x7190
    assert ids({(0, 0): pam}) == {} == ids({})
    sis = {(0, 0): set(range(0x60, 0x64)) | set(range(0x70, 0x77)), (1, 0): {0x45}}
    assert ids(sis) == {(0, 0): 0x5597, (1, 0): 0x0008, (1, 1): 0x5513}
    sis_630 = ids({(0, 0): {0x9C, 0xA3}, (1, 0): {0x67, 0x75}})
    assert sis_630[0, 0] == 0x0630 and sis_630[1, 0] == 0x0008 and sis_630[2, 0] == 0x6001
    host_via = {*range(0x60, 0x70), 0xAC}
    via = ids({(0, 0): host_via, (7, 0): {0x54, 0x5A}, (7, 4): {0x48, 0x90}})
    assert via[0, 0] == 0x0691 and via[7, 0] == 0x0686 and via[7, 4] == 0x3057
    mioc = {*range(0x61, 0x68), *range(0x80, 0xA0)}
    south_nx: dict[tuple[int, int], set[int]] = {(2, 0): {0x4E}, (2, 3): {0x40}}
    nx450 = ids({(16, 0): mioc, (18, 0): {0x61}, **south_nx})
    assert nx450[16, 0] == 0x84CA and nx450[19, 0] == 0x84CB and nx450[2, 3] == 0x7113


def test_acer_i820_board_is_known_by_its_ich_and_rimm_sockets() -> None:
    written = {(31, 0): {0x40, 0x41, 0x44, 0x58, 0x59, 0x5C, 0xD5}}
    devices = acer_setup.chipset_devices(written, b"RIMM1")
    assert devices is not None
    ids = {place: bytes(config[0:4]).hex() for place, config in devices.items()}
    assert ids[0, 0] == "86800025" and ids[1, 0] == "86800f25" and ids[31, 0] == "86801024"
    assert ids[31, 3] == "86801324"  # the SMBus, for the module's SPD
    assert acer_setup.chipset_devices(written, b"DIMM1") is None


def test_ibms_board_by_acer_is_known_by_the_registers_it_waits_for() -> None:
    written = {(0, 0): {0xEE, 0xEF, 0xF5, 0xF6, 0xF7}, (7, 0): {0x47, 0x6D}}
    devices = acer_setup.chipset_devices(written)
    assert devices is not None
    ids = {place: config[2] | config[3] << 8 for place, config in devices.items()}
    assert ids[0, 0] == 0x1541 and ids[1, 0] == 0x5243 and ids[7, 0] == 0x1533
    assert ids[16, 0] == 0x5229 and ids[17, 0] == 0x7101
    assert acer_setup.chipset_devices({**written, (0, 0): {0xF5, 0xF6}}) is None


def box(title: str, lines: list[str]) -> Screen:
    """A box of IBM's setup by Acer, in its patterned background."""
    screen = Screen()
    rows = ["┌" + "─" * 40 + "┐", f"│{title:^40}│", "├" + "─" * 40 + "┤"]
    rows += [f"│ {line:<39}│" for line in lines] + ["└" + "─" * 40 + "┘"]
    for row in range(22):
        text = rows[row - 1] if 0 < row <= len(rows) else "░" * 42
        screen.write(
            0, row, f"{'░' * 19}{text}{'░' * 19}".replace("•", "\x07").encode("cp437"), 0x1F
        )
    return screen


def test_the_boxes_of_ibms_setup_by_acer() -> None:
    menu = box("Main Menu", ["Select a Menu:", "", "• System Information", "• Disk Drives"])
    assert acer_setup.box_title(menu) == "Main Menu"
    assert acer_setup.box_entries(menu) == [("System Information", 0), ("Disk Drives", 1)]
    drives = ["Floppy Drive A ---- [1.44MB, 3.5-inch]", "", "• IDE Primary Channel Master"]
    page = box("Disk Drives", drives)  # (the setting above the entry is a step of its own)
    assert acer_setup.box_title(page) == "Disk Drives"
    assert acer_setup.box_entries(page) == [("IDE Primary Channel Master", 1)]
    assert acer_setup.box_title(Screen()) == ""


class FakeEmulator:
    """Shows one screen after another, the next one after each key."""

    def __init__(self, screens: list[Screen]) -> None:
        self.screens, self.keys = screens, list[list[int]]()
        self.stopped_reason, self.nx450 = "waiting for a key", False
        self.pci_devices = {(0, 0): bytearray(256)}
        self.pm_regs = bytearray(256)
        self.board_chips: dict[int, object] = {}
        self.smbus_devices: dict[int, bytearray] = {}

    def press_keys(self, keys: list[int], paced: bool = False) -> None:
        self.keys.append(keys)

    def run(self, cs: int, ip: int) -> Screen:
        return self.screens[0]

    def resume(self) -> Screen:
        return self.screens[len(self.keys)]


def acer_start(
    monkeypatch: pytest.MonkeyPatch, screens: list[Screen]
) -> tuple[list[list[int]], list[str]]:
    """The keys the driver presses on these screens, and the entries it finds."""
    emu = FakeEmulator(screens)
    monkeypatch.setattr(bios_emu, "BiosEmulator", lambda *_args, **_options: emu)
    entries = object.__new__(acer_setup.AcerSetup)._start(bytes(0x20000))[2]
    return emu.keys, entries


def lines(*rows: str) -> Screen:
    screen = Screen()
    for row, text in enumerate(rows):
        screen.write(0, row, text.replace("•", "\x07").encode("cp437"), 0x1F)
    return screen


@pytest.mark.parametrize(
    "prompt, key",
    [
        ("Press Ctrl_Alt_Esc to enter setup", acer_setup.CTRL_ALT_ESC),
        ("Press F2 key to enter Setup", [0x3C, 0xBC]),
        ("Press <Del> to enter Setup", [0x53, 0xD3]),
        ("Press <F1> to enter Setup or <Enter> to continue...", [0x3B, 0xBB]),
    ],
)
def test_acers_prompts_get_their_key(
    monkeypatch: pytest.MonkeyPatch, prompt: str, key: list[int]
) -> None:
    menu = lines("         Setup Utility", "", "  • System Information", "", "  <ALT+H>  Key Help")
    assert acer_start(monkeypatch, [lines(prompt), menu]) == ([key], ["System Information"])
    with pytest.raises(ValueError, match="did not offer setup"):
        acer_start(monkeypatch, [lines("Memory Good"), menu])


def test_acers_warning_box_is_closed_before_the_menu_is_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    head = ("╒" + "═" * 20 + "╕", "│    BIOS Utility    │", "╘" + "═" * 20 + "╛", "")
    menu = lines(*head, "  System Information", "  Power Management", "  Exit Setup Utility")
    warning = "The following POST errors have been automatically configured:"
    boxed = lines(*head, "  System Information", "▄" * 20, "  WARNING", warning)
    prompt = lines("Press F2 key to enter Setup")
    keys, entries = acer_start(monkeypatch, [prompt, boxed, menu])
    assert keys == [acer_setup.F2, acer_setup.SPACE]
    assert entries == ["System Information", "Power Management", "Exit Setup Utility"]
    assert "Exit Setup Utility" in acer_setup.ABORT  # (never opened: the setup would start anew)
    keys, _ = acer_start(monkeypatch, [prompt, menu])
    assert keys == [acer_setup.F2]


def test_acers_setup_page_that_pgdn_changes_does_not_count_as_scrolled() -> None:
    lines = ["Setup Utility", "Boot Options"] + [f"Item {i} ---- [Enabled ]" for i in range(8)]
    lines += ["Help of the item", "<ALT+H>  Key Help"]
    page = "\n".join(lines)
    changed = page.replace("Item 0 ---- [Enabled ]", "Item 0 ---- [Disabled]")
    assert acer_setup.same_page(page, page) and acer_setup.same_page(page, changed)
    assert not acer_setup.same_page(page, page.replace("Item", "Port"))


def test_a_latch_reads_back_what_was_written() -> None:
    latch = acer_setup.Latch()
    assert latch.read(0x4A0) == 0xFF
    latch.write(0x4A0, 0x35)
    assert latch.read(0x4A0) == 0x35


def test_the_it8661_opens_with_the_plug_and_play_key() -> None:
    chip = acer_setup.It8661()
    assert chip.KEY[:4] == b"\x6a\xb5\xda\xed" and chip.KEY[-1] == 0x39
    assert chip.read(0x3F1) == 0xFF
    for value in b"\x86\x61\x55\x55":
        chip.write(0x279, value)
    for value in chip.KEY:
        chip.write(0x3F0, value)
    chip.write(0x3F0, 0x20)
    assert chip.read(0x3F1) == 0x86 and chip.read(0x371) == 0xFF
    for device, value in ((0, 0x11), (1, 0x22)):  # (from 30h on a register per device)
        for reg, data in ((0x07, device), (0x60, value)):
            chip.write(0x3F0, reg)
            chip.write(0x3F1, data)
    assert chip.read(0x3F1) == 0x22
    chip.write(0x3F0, 0x02)
    chip.write(0x3F1, 0x02)  # closed again
    assert chip.read(0x3F1) == 0xFF


def test_sqx_distance_tables_have_a_bit_count_per_code() -> None:
    # 48/50/52 codes with a base each and one past the end; the 8 MB table 54 without it
    for mb, codes in ((1, 48), (2, 50), (4, 52), (8, 54)):
        bases, extra = sqx.BASE[mb]
        assert len(extra) == codes
        assert len(bases) == codes + (mb != 8)


def test_a_micro_channel_ps2_bios_is_named_as_one_without_setup() -> None:
    raw = bytearray(b"\xff" * 0x20000)
    raw[0x100:0x110] = b"IBM 1981, 1987 "
    raw[-16:] = bytes.fromhex("ea5be000f030342f31312f383800f834")  # model byte F8h
    assert "Reference Diskette" in screen_tools._unsupported_family(bytes(raw))
    raw[0x200:0x205] = b"SETUP"  # (a setup in the ROM: not this case)
    assert "Reference Diskette" not in screen_tools._unsupported_family(bytes(raw))


def test_an_ibm_surepath_bios_is_named() -> None:
    raw = bytearray(b"\xff" * 0x20000)
    raw[0x1D14E:0x1D16B] = b"SurePath(tm) BIOS Version 1.2"
    assert "IBM SurePath BIOS" in screen_tools._unsupported_family(bytes(raw))
    raw[0x100:0x110] = b"IBM PC Co. BIOS "  # (the later core keeps its own name)
    assert "IBM PC Company BIOS" in screen_tools._unsupported_family(bytes(raw))


def test_a_dell_image_whose_board_is_not_known_names_the_machine() -> None:
    raw = bytearray(0x70000)  # 448 KB of a 512 KB chip
    raw[0x1000:0x1011] = b"Dell System 9999\0"
    message = screen_tools._unsupported_family(bytes(raw))
    assert '"Dell System 9999"' in message and "memory controller" in message
    raw += bytes(0x10000)  # (the whole chip: not this case)
    assert "memory controller" not in screen_tools._unsupported_family(bytes(raw))


def test_winbios_entry_is_the_longest_run_of_calls_before_the_setup_loader() -> None:
    runtime = bytearray(0x10000)
    sig, loader = 0xC016, 0xBFE4
    runtime[sig : sig + 8] = b"AMIBIOSS"
    runtime[loader : loader + 6] = b"\xb8\x02\x00\xbf" + struct.pack("<H", sig)  # mov ax,2

    def call(at: int, to: int) -> bytes:
        return b"\xe8" + struct.pack("<H", (to - at - 3) & 0xFFFF)

    runtime[0xA6C1:0xA6C5] = b"\x90\x90\x1f\x07"  # POST: one call, then the loader
    runtime[0xA6C5:0xA6C8] = call(0xA6C5, 0xC084)
    runtime[0xA6C8:0xA6CB] = call(0xA6C8, loader)
    setup = bytearray(b"\xe9\x00\x00")  # (a jmp before the run)
    for code in (
        call(0xBF58, 0xA62B),
        b"\x9c",  # pushf
        call(0xBF5C, 0xC08A),
        b"\xb8\x00\x10",  # mov ax,1000h
        call(0xBF62, 0xC093),
        call(0xBF65, 0xC084),
        call(0xBF68, loader),
    ):
        setup += code
    runtime[0xBF55 : 0xBF55 + len(setup)] = setup
    assert winbios_setup.find_entry(bytes(runtime)) == 0xBF58


def test_phoenix_release_6_type_2_loader_is_found_from_its_two_calls() -> None:
    # je over "call <mov ax, cs:[7FE5h] / ret>" and "call <jmp to the decompressor>"
    seg = bytearray(0x10000)

    def near(at: int, opcode: int, to: int) -> None:
        seg[at] = opcode
        seg[at + 1 : at + 3] = ((to - at - 3) & 0xFFFF).to_bytes(2, "little")

    seg[0x7C7B:0x7C7D] = b"\x74\x06"
    near(0x7C7D, 0xE8, 0x77E0)
    near(0x7C80, 0xE8, 0x343F)
    seg[0x77E0:0x77E5] = b"\x2e\xa1\xe5\x7f\xc3"
    near(0x343F, 0xE9, 0x79E6)
    assert phx2._decompressor(bytes(0x10000) + bytes(seg)) == (0xF79E6, 0x7FE5)


class _Pages:
    """A setup of pages {path of opened entries: rows} for the readers that press keys:
    capture() of the tabbed AMIBIOS 7, and the emulator calls of Intel's Express BIOS."""

    def __init__(self, pages: dict[tuple[str, ...], list[str]], shown: int = 22) -> None:
        self.pages, self.shown, self.path, self.row = pages, shown, (), 0
        self.video_mode, self.stopped_reason = 7, "waiting for a key"

    def snapshot(self) -> tuple:
        return self.path, self.row

    def restore(self, state: tuple) -> None:
        self.path, self.row = state

    def resume(self) -> None:
        pass

    def key(self, name: str) -> None:
        rows = self.pages[self.path]
        if name == "down":
            self.row = (self.row + 1) % len(rows)
        elif self.path + (rows[self.row],) in self.pages:
            self.path, self.row = self.path + (rows[self.row],), 0


def test_intel_express_opens_the_pages_behind_its_entries(monkeypatch: pytest.MonkeyPatch) -> None:
    pages = _Pages(
        {
            (): ["System Date  Jan 01", "Floppy Options  Press Enter", "Set User Password  Press"],
            ("Floppy Options  Press Enter",): ["Floppy A:  Installed"],
            ("Set User Password  Press",): ["Enter Password"],
        }
    )

    def drawn(emu: _Pages) -> Screen:
        screen = Screen(80, 24)
        title = emu.path[-1].split("  ")[0] if emu.path else "Main   Advanced   Exit"
        screen.write(3, 0, title.encode(), 0x0F)
        for n, text in enumerate(emu.pages[emu.path]):
            screen.write(3, 3 + n, text.encode(), 0x70 if n == emu.row else 0x0F)
        return screen

    monkeypatch.setattr(intelexp_setup, "current_screen", drawn)
    names = {intelexp_setup.NEXT: "down", intelexp_setup.OPEN: "enter"}
    monkeypatch.setattr(intelexp_setup, "ring_key", lambda emu, *key: emu.key(names[key]))
    setup = object.__new__(intelexp_setup.IntelExpressSetup)
    setup.emu = pages  # type: ignore[assignment]
    opened = setup._open_entries(drawn(pages))
    assert [title for title, _, _ in opened] == ["Floppy Options"]  # (no password dialog)
    assert pages.snapshot() == ((), 0)  # (the setup is left where it was)


def test_tabbed_amibios7_opens_entries_below_the_panel(monkeypatch: pytest.MonkeyPatch) -> None:
    # (T845S: the last ► entries of Advanced only show after scrolling)
    rows = [f"Item {n}" for n in range(20)] + ["\x10 Video Configuration"]
    setup = object.__new__(ami7_setup.AmiBios7)
    setup.tabbed, setup.plain = True, False

    def capture(rights: int, keys: list[int] | None = None) -> tuple[Screen, str]:
        keys, screen = keys or [], Screen(80, 25)
        if keys[-len(ami7_setup.ENTER) :] == ami7_setup.ENTER:
            screen.write(4, 5, b"Primary Display", 0x17)
            return screen, "waiting for a key"
        at = len(keys) // len(ami7_setup.DOWN) % len(rows)
        first = max(0, at - 15)
        for n, text in enumerate(rows[first : first + 16]):
            attr = ami7_setup.TABBED_CURSOR if first + n == at else 0x17
            screen.write(2, 4 + n, text.encode("latin-1"), attr)
        return screen, "waiting for a key"

    page, end = capture(0)[0], capture(0, ami7_setup.DOWN * 20)[0]
    monkeypatch.setattr(setup, "capture", capture)
    monkeypatch.setattr(
        setup, "_scrolled", lambda r, k, s: [(end, "")] if s.text() == page.text() else []
    )
    out: list = []
    setup._open_submenus(0, [], "Advanced", page, out, 1)
    assert [title for title, _, _ in out] == ["Advanced (2)", "Advanced > Video Configuration"]


def test_a_winbios_without_a_default_window_has_no_defaults_to_load() -> None:
    windows = ["Set Date, Time", "Change Password", "Detect Hard Disk"]
    setup = object.__new__(winbios_setup.WinBios)

    def capture(keys: list) -> tuple[Screen, str]:
        screen = Screen()
        screen.write(0, 24, windows[len(keys) % len(windows)].encode(), 0x07)
        return screen, "waiting for a key"

    setup.capture = capture  # type: ignore[method-assign, assignment]
    assert setup._default_window() is None  # (the third Tab is back at the first window)
    windows[2] = "Load Optimal Settings"
    assert setup._default_window() == (2, 1)


def test_amibios_7_types_f2_where_del_changes_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    typed: list[tuple[list[int], str]] = []

    class Boots:
        """An emulator whose POST boots each time without a pause."""

        def __init__(self, *_args: object, **_kwargs: object) -> None:
            self.pci_devices, self.vga_card_rom = {(0, 0): b""}, None
            self.stopped_reason = "booting (INT 19h)"

        def use_processor(self, _signature: object) -> None: ...

        def press_keys(self, keys: list[int], when_text: str = "") -> None:
            typed.append((keys, when_text))

        def run(self, *_at: int) -> Screen:
            return Screen()

        def on_mono_page(self) -> bool:
            return False

    monkeypatch.setattr(bios_emu, "BiosEmulator", Boots)
    setup = object.__new__(ami7_setup.AmiBios7)
    with pytest.raises(ValueError):
        setup._start(bytes(0x10000), b"", False)
    assert typed == [(ami7_setup.DEL, "DEL")]
    typed.clear()
    with pytest.raises(ValueError):
        setup._start(bytes(0x10000), ami7_setup.F2_PROMPT, False)
    assert typed == [(ami7_setup.DEL, "DEL"), (ami7_setup.F2, "Press F2")]


def test_a_grand_champion_board_with_amibios_7_has_a_xeon(monkeypatch: pytest.MonkeyPatch) -> None:
    class Started(Exception):
        """POST would start now."""

    def run(emu: bios_emu.BiosEmulator, *_at: int) -> Screen:
        raise Started(hex(emu._reset_signature()), emu.cpu_p4_signature, emu.cpu_brand)

    monkeypatch.setattr(bios_emu.BiosEmulator, "run", run)
    setup = object.__new__(ami7_setup.AmiBios7)
    setup.signature = (0x0681, False)  # (from the BIOS's own table: a Pentium III)
    with pytest.raises(Started) as started:
        setup._start(bytes(0x10000), bios_emu.GRAND_CHAMPION, False)
    assert started.value.args == (hex(bios_emu.P4_SIGNATURE), True, ami7_setup.XEON)
    with pytest.raises(Started) as started:
        setup._start(bytes(0x10000), bios_emu.SERVERWORKS_TABLE, False)
    assert started.value.args[:2] == ("0x681", False)


def test_intels_setup_takes_a_yes_no_dialog_for_no_page(monkeypatch: pytest.MonkeyPatch) -> None:
    def page(lines: list[str]) -> Screen:
        screen = Screen()
        for i, line in enumerate(lines):
            data = line.encode("cp437")
            screen.chars[3 + i][1 : 1 + len(data)] = data
        return screen

    entries = ["", " \u25ba Exit Saving Changes".replace("\u25ba", "\x10")] + ["  some text"] * 14
    dialog = entries[:5] + ["Save changes?"] * 10 + ["      [Yes]       [No]"]
    opened = ["  Another page, line " + str(i) for i in range(18)]
    setup = intel_setup.IntelSetup.__new__(intel_setup.IntelSetup)
    for shown, pages in ((dialog, []), (opened, ["Exit > Exit Saving Changes"])):
        monkeypatch.setattr(setup, "capture", lambda *_, shown=shown: (page(shown), ""))
        out: list = []
        setup._open_submenus(5, [], "Exit", page(entries), out, 2)
        assert [title for title, _, _ in out] == pages


def express_image(size: int, modules: list[tuple[int, bytes]]) -> bytes:
    """An Intel Express image of 64 KB blocks: the packed modules (offset, data), their table
    in the boot block on top, the reset vector."""
    base = 0x100000000 - size
    image = bytearray(b"\xff" * size)
    table = size - 0x4000
    for n, (at, data) in enumerate(modules):
        image[at : at + len(data)] = data
        entry = struct.pack("<6I", n, base + at, len(data), 2 * len(data), 0, 0)
        image[table + 24 * n : table + 24 * n + 24] = entry
    image[-0x2000:-0x1FFC] = struct.pack("<I", base + table)
    image[-16:-11] = b"\xea\x5b\xe0\x00\xf0"
    return bytes(image)


def test_a_packed_express_module_ends_in_a_zero_byte() -> None:
    data = random.Random(5).randbytes(0x100).replace(b"\0", b"\1")
    right = express_image(0x20000, [(0x100, data + b"\0")])
    wrong = express_image(0x20000, [(0x100, data + b"\1")])
    assert screen_tools._module_table_score(right) == 3
    assert screen_tools._module_table_score(wrong) == -3


def test_the_blocks_of_a_512_kb_express_image_go_where_its_table_says() -> None:
    rnd = random.Random(6)
    sizes = (0x9000, 0xA000, 0xB000, 0xC000)
    parts = [rnd.randbytes(n).replace(b"\0", b"\1") + b"\0" for n in sizes]
    parts[2] = intelexp_setup.SIGNATURE + parts[2]
    slots = (1, 2, 4, 6)  # (blocks 0, 3 and 5 are empty)
    image = express_image(0x80000, [(n * 0x10000, p) for n, p in zip(slots, parts)])
    blocks = [image[n * 0x10000 : (n + 1) * 0x10000] for n in (6, 7, 1, 4, 2)]
    parts = [
        bytes(0x52) + bytes((n, 0)) + struct.pack("<I", 0x10000) + b"\0\0FLASH" + bytes(0x41) + b
        for n, b in enumerate(blocks)
    ]
    assert screen_tools._by_module_table(bytes(b"\xff" * 0x80000), parts) == image


@pytest.mark.parametrize("vector_first", (True, False))
def test_dells_560l_image_has_the_half_with_the_reset_vector_on_top(
    monkeypatch: pytest.MonkeyPatch, vector_first: bool
) -> None:
    vector = b"\xea\x5b\xe0\x00\xf0"
    main = bytearray(b"\x11" * 0x10000)
    other = bytearray(b"\x22" * 0x10000)
    main[0xFFF0:0xFFF5] = other[0xFFF0:0xFFF5] = vector
    if not vector_first:
        main[0xFFF0:0xFFF5] = bytes(5)
    main[0:9] = b"DELLBIOS\0"
    data = b"program" + bytes(main + other) + screen_tools.bios_emu.DELL_MARK
    monkeypatch.setattr(screen_tools.lzexe, "is_packed", lambda raw: True)
    monkeypatch.setattr(screen_tools.lzexe, "unpack", lambda raw: data)
    halves = (other, main) if vector_first else (main, other)
    assert screen_tools._dell_lzexe_image(b"") == bytes(halves[0] + halves[1])


def test_a_program_of_a_flash_chips_size_is_not_the_image() -> None:
    # Phoenix's crisis disk: BIOS.WPH with PHLASH16's data behind the image, and WINCRIS.EXE,
    # which is 256 KB (Quanta NK14X)
    image = b"MZ".ljust(0x80000 - 16, b"\x11") + b"\xe9\x40\xba".ljust(16, b"\0")
    program = b"MZ".ljust(0x40000, b"\0")
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("WINCRIS.EXE", program)
        z.writestr("BIOS.WPH", image + b"BC\xd6\xf1".ljust(0x5072, b"\0"))
    assert screen_tools._unzipped(buf.getvalue()) == image
    assert screen_tools._is_program(program) and not screen_tools._is_program(image)


def test_a_hiflex_setup_whose_letters_the_update_leaves_out(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # (Zida BXi98-ATX: the lower 128 KB are empty, and POST copies them)
    runtime = {"data": b"\x90" + ami_hiflex_setup.LANGUAGE_COPY}
    monkeypatch.setattr(ami_hiflex_setup, "_modules", lambda rom: [runtime])
    update = b"\xff" * 0x20000 + b"\x90" * 0x20000
    assert ami_hiflex_setup.language_block_missing(update)
    assert not ami_hiflex_setup.language_block_missing(b"\x55" * 0x20000 + update[0x20000:])
    runtime["data"] = b"\x90"  # (a setup in text mode copies none)
    assert not ami_hiflex_setup.language_block_missing(update)


def microcode(signature: int) -> bytes:
    return struct.pack("<IIIIII", 1, 3, 0x02171999, signature, 0x1234ABCD, 1) + bytes(24)


def test_intels_post_gets_a_processor_the_board_can_feed() -> None:
    katmai, coppermine = 0x673, 0x683
    updates = microcode(0x651) + microcode(katmai)
    assert intel_setup.processor(updates) == (katmai, False)
    assert intel_setup.processor(updates + microcode(coppermine)) == (katmai, False)
    assert intel_setup.processor(microcode(coppermine)) == (coppermine, False)
    assert intel_setup.processor(microcode(0xF12)) is None  # (a Pentium 4)
    assert intel_setup.processor(b"") is None


def test_the_end_of_an_intel_bios_is_named_as_such(monkeypatch: pytest.MonkeyPatch) -> None:
    image = b"8W1L100A.86A.0001 AMIBIOSC".ljust(0x20000, b"\0")
    runtime = {"id": 2, "data": b""}
    below = {"error": "module pointer 0xDE1A8 is outside the image"}
    monkeypatch.setattr(ami, "extract", lambda _: ({}, [runtime, below]))
    with pytest.raises(ValueError, match="only the end of the BIOS"):
        intel_setup.IntelSetup(image)
    # a damaged header says nothing about what is missing
    broken = {"error": "sizes in the header point outside the image"}
    monkeypatch.setattr(ami, "extract", lambda _: ({}, [runtime, broken]))
    with pytest.raises(ValueError, match="chipset is not emulated"):
        intel_setup.IntelSetup(image)


def test_intels_submenu_mark_is_found_in_text_mode_too() -> None:
    screen = Screen()
    for row, line in (
        (4, b"  \x10 IDE Configuration"),
        (5, b"   \x10 Boot Settings  "),
        (6, b"   text"),
    ):
        screen.chars[row][0 : len(line)] = line
    found = intel_setup.IntelSetup.submenus(screen)
    assert found == [(0, "IDE Configuration"), (1, "Boot Settings")]


def test_a_split_update_whose_system_bios_ends_below_a_small_boot_block(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def part(kind: int, number: int, data: bytes) -> bytes:
        header = bytearray(160)
        header[0x20], header[0x52] = kind, number
        header[0x54:0x58] = struct.pack("<I", len(data))
        header[0x5A:0x5F] = b"FLASH"
        return bytes(header) + data

    boot = bytearray(b"\x90" * 0x4000)
    boot[-16:-11] = b"\xea\x5b\xe0\x00\xf0"
    parts = [part(1, n, bytes((n,)) * 0x10000) for n in range(7)]
    parts += [part(1, 7, b"\x07" * 0x8000), part(0, 0, bytes(boot))]

    def modules(image: bytes) -> tuple[dict, list]:  # (the list is where the headers put it)
        return {}, [{}] if image[0x77FFF] == 7 and image[0x78000] == 0xFF else [{"error": ""}]

    monkeypatch.setattr(screen_tools.ami, "extract", modules)
    image = screen_tools._intel_split(parts)
    assert image is not None and len(image) == 0x80000
    assert image[0x70000:0x78000] == b"\x07" * 0x8000 and image[-0x4000:] == bytes(boot)


def test_ami8_tabs_whose_pages_have_no_title() -> None:
    pages = [b"\x41\x5e\x0d\x43\x00\x00", b"\x42\x01\x00\x01\x00\x00\x00\x00\x00"] + [
        b"\x41" + bytes((n, 1)) + b"\x00" for n in range(3)
    ]
    first, pointers = 0x0D94, []
    for page in pages:
        pointers.append(first + sum(len(p) for p in pages[: len(pointers)]))
    tabs = b"".join(
        b"\x42" + struct.pack("<HBHH", 0x40 + n, 1, p, 1) for n, p in enumerate(pointers)
    )
    slab = b"\xcc" * 0x2000 + tabs + b"\x00" + b"".join(pages) + b"\xcc" * 64
    found = ami8_static_setup._find_base(slab)
    assert found == (0x2000 + len(tabs) + 1 - first, 0x2000, pointers, "tabs")


def test_an_intel_board_built_for_a_pc_maker_is_intels_own() -> None:
    assert intel_setup.is_intel_own(b"4S4R100A.86A.0017.P10 AMIBIOSC")
    assert intel_setup.is_intel_own(b"4F4JZ0XB.15A.0011.P09 AMIBIOSC")
    assert not intel_setup.is_intel_own(b"4F4JZ0XB.15A.0011.P09")  # (a PhoenixBIOS)
    assert not intel_setup.is_intel_own(b"FILE.15Ax AMIBIOSC")


def test_dells_image_with_packed_texts_ends_in_front_of_dells_trailer(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    image = bytearray(b"\x11" * 0x40000)
    image[0:18] = b"ik\xe0Copyright 1985-"
    image[-16:] = b"\xe9\x3d\xc0" + b"\xff" * 13
    data = b"program" + bytes(image) + b"\x01\x02\x03\x04$RBUT\x01\x00\x01"
    monkeypatch.setattr(screen_tools.lzexe, "is_packed", lambda raw: True)
    monkeypatch.setattr(screen_tools.lzexe, "unpack", lambda raw: data)
    assert screen_tools._dell_lzexe_image(b"") == image


def test_micro_firmwares_image_ends_in_front_of_the_second_boot_block() -> None:
    main = bytearray(b"\x90" * 0x18000)
    main[-0x2000:] = bytes(range(256)) * 0x20
    main[-16:] = b"\xea\x5b\xe0\x00\xf003/20/98\x00\xfc\x9b"
    program = b"MZ\xe0\x01\x02\x00".ljust(0x3E0, b"\x01")
    raw = program + b"\x55" * 0x90 + main + b"\x66" * 0x80 + main[-0x2000:]
    assert screen_tools._unzipped(raw) == b"\xff" * 0x8000 + main
    assert screen_tools._micro_firmware_image(raw[:-1] + b"\x00") is None


def test_acers_first_setup_menu_is_read_from_its_frame() -> None:
    menu = Screen()
    rows = ["╒" + "═" * 78 + "╕", "BIOS Setup Utility", "╞" + "═" * 78 + "╡", ""]
    rows += ["System Configuration Setup", "", "System Security Setup"]
    rows += ["╞" + "═" * 78 + "╡", "F1  = Help, Esc = Exit", "╘" + "═" * 78 + "╛"]
    for row, text in enumerate(rows):
        line = text if len(text) == 80 else "│" + (" " * 25 + text).ljust(78) + "│"
        for col, ch in enumerate(line.encode("cp437")):
            menu.put(col, row, ch, 0x1F)
    assert acer_setup.has_menu(menu.text())
    assert acer_setup.menu_entries(menu) == ["System Configuration Setup", "System Security Setup"]
    assert not acer_setup.has_menu("── Setup Utility ──")


def zipped(files: dict[str, bytes]) -> zipfile.ZipFile:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        for name, data in files.items():
            archive.writestr(name, data)
    return zipfile.ZipFile(buffer)


def test_the_two_chips_are_found_among_other_files() -> None:
    image = bytes(0x7FF0) + b"\xea\x5b\xe0\x00\xf005/15/87\xfc\x00\x00"
    even, odd = image[::2], image[1::2]
    photo, video = bytes(0x9001), b"\x55\xaa".ljust(0x8000, b"\1")
    files = {"PBU7.BIN": odd, "PBU7.jpg": photo, "PBU6.BIN": even, "vga.bin": video}
    assert screen_tools._rom_pair(zipped(files)) == image * 2
    files["PBU6.BIN"] = bytes(0x4000)
    assert screen_tools._rom_pair(zipped(files)) is None
    # two chips of a card
    assert screen_tools._rom_pair(zipped({"1": video, "2": bytes(0x8000)})) == video


def test_one_of_two_chips_is_told() -> None:
    image = bytes(0xFFF0) + b"\xea\x5b\xe0\x00\xf004/30/90\x00\xfc\x00"
    assert screen_tools._paired_halves(image[::2]) == image[::2]
    assert "every second byte" in screen_tools._unsupported_family(image[::2])
    assert screen_tools._paired_halves(image[1::2] + image[::2]) == image


def test_a_bios_that_only_asks_for_setup_has_none() -> None:
    reset = b"\xea\x5b\xe0\x00\xf0".ljust(16, b"\xfc")
    asks = b"Battery bad, RUN SETUP.".ljust(0x7FF0, b"\0") + reset
    assert "program on a diskette" in screen_tools._unsupported_family(asks)
    own = b"Battery bad, RUN SETUP. ESC leaves SETUP".ljust(0x7FF0, b"\0") + reset
    assert "program on a diskette" not in screen_tools._unsupported_family(own)


def test_the_upper_half_of_an_amibios_lacks_the_setup() -> None:
    half = (screen_tools.AMI_1991 + b"07/07/91").ljust(0x8000, b"\0")
    assert "lower half" in screen_tools._unsupported_family(half)
    whole = b"SETUP PROGRAM".ljust(0x8000, b"\0") + half
    assert "lower half" not in screen_tools._unsupported_family(whole)

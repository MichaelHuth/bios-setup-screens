"""Images out of the makers' update packages (Compaq's Softpaqs, Dell's programs, InstallShield
cabinets, Sun's patches), each packed here from our own bytes."""

from __future__ import annotations

import io
import struct
import zipfile
import zlib

import pytest

import dellpfs
import delllz
import installshield
import screen_tools
import softpaq
from minirom import HALT, rom

DISKETTE = 1474560


# --- Compaq: DCL streams in a ROM file and a QuickRestore diskette ------------------------------


def dcl_stream(data: bytes) -> bytes:
    """The bytes as literals of a DCL stream (binary mode, 1 KB window), with the end code."""
    bits = "".join("0" + f"{byte:08b}"[::-1] for byte in data) + "1" + "0000000" + "1" * 8
    bits += "0" * (-len(bits) % 8)
    return b"\0\x04" + bytes(int(bits[i : i + 8][::-1], 2) for i in range(0, len(bits), 8))


def test_a_dcl_stream_tells_its_length() -> None:
    packed = dcl_stream(b"SETUP" * 9)
    data, used = softpaq.explode_stream(packed + b"behind", 45)
    assert data == b"SETUP" * 9
    assert len(packed) - 3 <= used <= len(packed)


def test_a_rom_files_blocks_are_taken_one_behind_the_other() -> None:
    # (as literals, 00 04 after six bytes come out as 00 04 on a byte boundary with a whole
    # block behind them: what looks like the start of a stream)
    first, last = b"\xff" * 6 + b"\0\x04" + b"\xff" * 0xFFF8, rom(HALT)
    raw = struct.pack("<I", 0x20000).ljust(0x4A, b"\xff")
    raw += dcl_stream(first + b"\xff" * 16) + b"\xff" * 9 + dcl_stream(last)
    assert softpaq.rom_image(raw) == first + last


def quickrestore(data: bytes) -> bytes:
    packed = dcl_stream(data)
    header = bytearray(b"QRST".ljust(0x400, b"\0"))
    struct.pack_into("<III", header, 0x31D, 0x400, len(packed), zlib.crc32(packed))
    return bytes(header) + packed


def test_a_quickrestore_diskette_is_unpacked(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(softpaq, "DISKETTE", 512)
    disk = bytes(range(256)) * 2
    assert softpaq.qrst(quickrestore(disk)) == disk
    assert softpaq.qrst(quickrestore(disk)[:-9]) is None  # (cut short: the CRC-32 differs)
    assert softpaq.qrst(quickrestore(disk[:-1])) is None
    assert softpaq.qrst(b"QRST") is None


# --- Dell: DELL_LZ ------------------------------------------------------------------------------


def test_a_dell_lz_block_has_bytes_copies_and_runs() -> None:
    copy = struct.pack("<H", 3 << 4 | 4)  # (three back, six bytes)
    run = b"\0" + struct.pack("<H", 300) + b"-"
    block = b"\x40" + bytes((0b00011000,)) + b"abc" + copy + run + b"xyz"
    assert delllz._block(block) == b"abcabcabc" + b"-" * 300 + b"xyz"
    assert delllz._block(b"\x80as it is") == b"as it is"
    for wrong in (b"\x41abc", b"\x40\x80" + struct.pack("<H", 9 << 4)):
        with pytest.raises(ValueError):
            delllz._block(wrong)
    with pytest.raises(ValueError):  # (runs that would fill the memory)
        delllz._block(b"\x40" + (b"\xff" + b"\0\xff\xff-" * 8) * 1000)


def dell_lz(size: int, data: bytes) -> bytes:
    out = b"program DELL_LZ_00000\0text" + delllz.MAGIC + struct.pack("<I", size)
    for at in range(0, len(data), 0x8000):
        out += struct.pack("<H", len(data[at : at + 0x8000]) + 1) + b"\x80" + data[at : at + 0x8000]
    return out


def test_a_dell_lz_diskette_is_taken_only_whole(monkeypatch: pytest.MonkeyPatch) -> None:
    disk = bytes(range(256)) * (DISKETTE // 256)
    assert delllz.disk_image(dell_lz(DISKETTE, disk)) == disk
    assert delllz.disk_image(dell_lz(DISKETTE, disk[:-0x9000])) is None
    assert delllz.disk_image(b"no such diskette") is None
    monkeypatch.setattr(screen_tools, "_from_disk", lambda img: img[:16])
    assert screen_tools._diskette_program(dell_lz(DISKETTE, disk)) == disk[:16]


# --- Dell: PFS containers -----------------------------------------------------------------------


def pfs(entries: list[tuple[bytes, bytes]]) -> bytes:
    body = b""
    for data, metadata in entries:
        sizes = struct.pack("<4I", len(data), 3, len(metadata), 5)
        body += bytes(16) + struct.pack("<I", 1) + bytes(20) + sizes + bytes(16)
        body += data + b"sig" + metadata + b"msign"
    return dellpfs.PFS + struct.pack("<II", 1, len(body)) + body


def section(container: bytes) -> bytes:
    mark = b"\xaa\xee\xaa\x76\x1b\xec\xbb\x20\xf1\xe6\x51"
    return bytes(4) + mark + b"\x99" + zlib.compress(container)


def chunk(address: int, data: bytes) -> tuple[bytes, bytes]:
    return bytes(dellpfs.CHUNK_HEADER) + data, struct.pack("<Q", address).ljust(25, b"\0")


def test_a_pfs_containers_chunks_go_to_their_addresses() -> None:
    top = 1 << 32
    low, high = b"\x11" * 0x10000, rom(HALT)
    bios = pfs([chunk(top - 0x10000, high), chunk(top - 0x180000, low)])
    raw = b"MZ program" + section(b"something else") + section(pfs([(b"notes", b""), (bios, b"")]))
    image = dellpfs.image(raw)
    assert image is not None and len(image) == 0x200000
    assert image[0x80000:0x90000] == low and image[-0x10000:] == high
    assert image[:0x80000] == b"\xff" * 0x80000
    assert screen_tools._unzipped(raw) == image


def test_a_pfs_container_without_chunks_gives_its_firmware_volumes() -> None:
    whole = b"_FVH".rjust(44, b"\0").ljust(0x100000, b"\xff")
    assert dellpfs.image(section(pfs([(b"notes", b""), (whole, b"")]))) == whole
    assert dellpfs.image(section(pfs([(b"notes", b"")]))) is None
    assert dellpfs.image(b"no container") is None


# --- InstallShield 5 and 6 ----------------------------------------------------------------------


def cabinet(version: int, files: dict[str, bytes]) -> dict[str, bytes]:
    """The header and the volumes of a setup: the files packed in two chunks each."""
    volume, places = bytearray(installshield.MAGIC.ljust(0x40, b"\0")), []
    for data in files.values():
        half, at = len(data) // 2, len(volume)
        for part in (data[:half], data[half:]):
            coder = zlib.compressobj(9, zlib.DEFLATED, -15)
            packed = coder.compress(part) + coder.flush()
            volume += struct.pack("<H", len(packed)) + packed
        places.append((at, len(volume) - at))
    count, record = len(files), 0x57 if version == 6 else 0x33
    records = 4 * count if version == 5 else 0
    names = records + count * record
    table, text = bytearray(names), b""
    for n, (name, (at, stored)) in enumerate(zip(files, places)):
        length, here = len(files[name]), records + n * record
        if version == 6:
            struct.pack_into("<HQQQ", table, here, installshield.PACKED, length, stored, at)
            struct.pack_into("<I", table, here + 0x3A, names + len(text))
            struct.pack_into("<H", table, here + 0x55, 2)
        else:
            struct.pack_into("<I", table, 4 * n, here)
            struct.pack_into(
                "<IIHII", table, here, names + len(text), 0, installshield.PACKED, length, stored
            )
            struct.pack_into("<I", table, here + 0x26, at)
        text += name.encode() + b"\0"
    header = bytearray(0x240)
    header[:4] = installshield.MAGIC
    struct.pack_into("<I", header, 4, version << 12 | 0x01000000)
    struct.pack_into("<I", header, 0xC, 0x200)
    struct.pack_into("<I", header, 0x200 + 0xC, 0x40)  # (the table, from the descriptor)
    struct.pack_into("<I", header, 0x200 + 0x28, count)
    volumes = {f"data{2 if version == 6 else 1}.cab": bytes(volume)}
    return {"data1.hdr": bytes(header) + bytes(table) + text} | volumes


@pytest.mark.parametrize("version", (5, 6))
def test_an_installshield_setup_gives_its_flash_image(version: int) -> None:
    files = {"readme.txt": b"about it", "BIOS.ROM": b"\xff" * 0x10000 + rom(HALT)}
    parts = cabinet(version, files)
    found = installshield.members(parts["data1.hdr"])
    assert [(m.name, m.size) for m in found] == [(n, len(d)) for n, d in files.items()]
    assert screen_tools._installshield_file(parts) == files["BIOS.ROM"]
    held = io.BytesIO()
    with zipfile.ZipFile(held, "w") as archive:
        for name, data in parts.items():
            archive.writestr("Disk1/" + name, data)
    assert screen_tools._unzipped(held.getvalue()) == files["BIOS.ROM"]


def test_a_damaged_installshield_setup_gives_none() -> None:
    parts = cabinet(6, {"BIOS.ROM": rom(HALT)})
    assert screen_tools._installshield_file({"data1.hdr": parts["data1.hdr"]}) is None
    parts["data2.cab"] = parts["data2.cab"][:0x60]
    assert screen_tools._installshield_file(parts) is None
    assert screen_tools._installshield_file({"data1.hdr": parts["data1.hdr"][:0x230]}) is None
    assert screen_tools._installshield_file({}) is None


# --- what is not a PC BIOS ----------------------------------------------------------------------


def test_suns_flash_updates_are_named() -> None:
    held = io.BytesIO()
    with zipfile.ZipFile(held, "w") as archive:
        archive.writestr(
            "flash-update", b"\x7fELF\x01\x02".ljust(18, b"\0") + b"\0\x02" + bytes(99)
        )
    with pytest.raises(ValueError, match="SPARC"):
        screen_tools._unzipped(held.getvalue())


def test_two_makers_own_bioses_are_named() -> None:
    ibm = b"\0(C) COPYRIGHT IBM CORPORATION 1981, 1994 ALL"
    assert "IBM's own" in screen_tools._unsupported_family(ibm)
    assert "SurePath" in screen_tools._unsupported_family(ibm + b"SurePath")
    general = b"\0 Embedded BIOS (tm) Version "
    assert "knows no setup program" in screen_tools._unsupported_family(general)
    appliance = screen_tools._unsupported_family(general + b"Whistle InterJet")
    assert "no setup program was found" in appliance

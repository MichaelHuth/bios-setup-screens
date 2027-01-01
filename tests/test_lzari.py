"""Tests for LZARI, with a packer for the round trip."""

from __future__ import annotations

import lzari


def pack(symbols: list[int | tuple[int, int]]) -> bytes:
    """Packs bytes and (distance, length) pairs with the coder that unpack() undoes."""
    count = 256 - lzari.THRESHOLD + lzari.LOOKAHEAD
    freq = [1] * count  # by symbol; the decoder's order only matters among equal counts
    order = list(range(count))
    place = [0] * (lzari.WINDOW + 1)
    for i in range(lzari.WINDOW, 0, -1):
        place[i - 1] = place[i] + 10000 // (i + 200)
    low, high, waiting, bits = 0, 4 * lzari.QUARTER, 0, ""

    def put(above: int, below: int, total: int) -> None:
        nonlocal low, high, waiting, bits
        span = high - low
        low, high = low + span * below // total, low + span * above // total
        while True:
            if high <= 2 * lzari.QUARTER:
                bits += "0" + "1" * waiting
                waiting = shift = 0
            elif low >= 2 * lzari.QUARTER:
                bits += "1" + "0" * waiting
                waiting, shift = 0, 2 * lzari.QUARTER
            elif low >= lzari.QUARTER and high <= 3 * lzari.QUARTER:
                waiting += 1
                shift = lzari.QUARTER
            else:
                return
            low, high = 2 * (low - shift), 2 * (high - shift)

    for item in symbols:
        char = item if isinstance(item, int) else item[1] + 255 - lzari.THRESHOLD
        at = order.index(char)
        put(sum(freq[at:]), sum(freq[at + 1 :]), sum(freq))
        first = freq.index(freq[at])
        order[first], order[at] = order[at], order[first]
        freq[first] += 1
        if not isinstance(item, int):
            put(place[item[0] - 1], place[item[0]], place[0])
    bits += ("0" + "1" * (waiting + 1)) if low < lzari.QUARTER else ("1" + "0" * (waiting + 1))
    bits += "0" * (-len(bits) % 8)
    return int(bits, 2).to_bytes(len(bits) // 8, "big")


def test_lzari_is_unpacked() -> None:
    text = b"Serial Port 1 (COM): Auto. "
    assert lzari.unpack(pack([*text, (27, 27), (54, 27)]), 81) == text * 3
    assert lzari.unpack(pack([*b"abc", (3 + 5, 4)]), 7) == b"abc    "  # (the window)
    many = bytes(i * i % 251 for i in range(3000))
    assert lzari.unpack(pack([*many]), 3000) == many

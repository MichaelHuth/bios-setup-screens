"""LZARI by Haruhiko Okumura (1989): LZSS with a 4 KB window and an adaptive arithmetic coder.
Compaq's Computer Setup and Intel's own firmware (OR840) are packed with it."""

from __future__ import annotations

WINDOW, LOOKAHEAD, THRESHOLD = 4096, 60, 2
QUARTER = 1 << 15


def unpack(data: bytes, size: int) -> bytes:
    """The first `size` bytes of what is packed in `data` (the coder has no end mark)."""
    count = 256 - THRESHOLD + LOOKAHEAD
    freq = [0] + [1] * count
    cum = list(range(count, -1, -1))
    symbols = [0, *range(count)]
    place = [0] * (WINDOW + 1)
    for i in range(WINDOW, 0, -1):
        place[i - 1] = place[i] + 10000 // (i + 200)
    low, high, bits = 0, 4 * QUARTER, len(data) * 8
    value, at = int.from_bytes(data[:3], "big") >> 7, 17
    out = bytearray()
    window, r = bytearray(b" " * WINDOW), WINDOW - LOOKAHEAD

    def narrow(table: list[int], size: int) -> int:
        """The symbol the value lies in, and the coder's next interval."""
        nonlocal low, high, value, at
        span = high - low
        x = ((value - low + 1) * table[0] - 1) // span
        i, j = 1, size
        while i < j:
            k = (i + j) // 2
            if table[k] > x:
                i = k + 1
            else:
                j = k
        high = low + span * table[i - 1] // table[0]
        low += span * table[i] // table[0]
        while True:
            if low >= 2 * QUARTER:
                shift = 2 * QUARTER
            elif low >= QUARTER and high <= 3 * QUARTER:
                shift = QUARTER
            elif high > 2 * QUARTER:
                return i
            else:
                shift = 0
            low, high = 2 * (low - shift), 2 * (high - shift)
            bit = data[at >> 3] >> (7 - (at & 7)) & 1 if at < bits else 0
            value = 2 * (value - shift) + bit
            at += 1

    while len(out) < size and at < bits + 17:
        i = narrow(cum, count)
        char = symbols[i]
        if cum[0] >= QUARTER - 1:  # the model's counts are halved
            total = 0
            for k in range(count, 0, -1):
                cum[k] = total
                freq[k] = (freq[k] + 1) >> 1
                total += freq[k]
            cum[0] = total
        k = i
        while freq[k] == freq[k - 1]:
            k -= 1
        if k < i:
            symbols[k], symbols[i] = symbols[i], symbols[k]
        freq[k] += 1
        for n in range(k):
            cum[n] += 1
        if char < 256:
            chunk = bytes([char])
        else:
            start = r - narrow(place, WINDOW)
            chunk = b""
            for n in range(char - 255 + THRESHOLD):
                chunk += window[(start + n) % WINDOW :][:1]
                window[(r + n) % WINDOW] = chunk[n]
        for c in chunk:
            window[r] = c
            r = (r + 1) % WINDOW
        out += chunk
    return bytes(out[:size])

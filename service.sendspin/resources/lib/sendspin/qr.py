"""Small QR code encoder (ISO/IEC 18004) and PNG writer, standard library only.

Byte mode, error correction level M, versions 1-15 (up to 412 bytes): enough for a
party-mode join link. Kodi on Android cannot install packages, hence our own.

    matrix = encode("https://example.org/?join=ABC")   # list of rows of 0/1
    png = to_png(matrix, scale=8)                       # bytes of a PNG file
"""

import struct
import zlib

# Level M, per version: (EC codewords per block, [(blocks, data codewords per block), ...])
_BLOCKS_M = {
    1: (10, [(1, 16)]), 2: (16, [(1, 28)]), 3: (26, [(1, 44)]), 4: (18, [(2, 32)]),
    5: (24, [(2, 43)]), 6: (16, [(4, 27)]), 7: (18, [(4, 31)]), 8: (22, [(2, 38), (2, 39)]),
    9: (22, [(3, 36), (2, 37)]), 10: (26, [(4, 43), (1, 44)]), 11: (30, [(1, 50), (4, 51)]),
    12: (22, [(6, 36), (2, 37)]), 13: (22, [(8, 37), (1, 38)]), 14: (24, [(4, 40), (5, 41)]),
    15: (24, [(5, 41), (5, 42)]),
}
_ALIGN = {
    1: [], 2: [6, 18], 3: [6, 22], 4: [6, 26], 5: [6, 30], 6: [6, 34], 7: [6, 22, 38],
    8: [6, 24, 42], 9: [6, 26, 46], 10: [6, 28, 50], 11: [6, 30, 54], 12: [6, 32, 58],
    13: [6, 34, 62], 14: [6, 26, 46, 66], 15: [6, 26, 48, 70],
}
_REMAINDER_BITS = {v: 0 if v == 1 else 7 if v <= 6 else 0 if v <= 13 else 3 for v in _BLOCKS_M}
_EC_M = 0b00  # format bits for level M

# GF(256) with the QR polynomial x^8 + x^4 + x^3 + x^2 + 1
_EXP = [0] * 512
_LOG = [0] * 256
_x = 1
for _i in range(255):
    _EXP[_i] = _x
    _LOG[_x] = _i
    _x <<= 1
    if _x & 0x100:
        _x ^= 0x11D
for _i in range(255, 512):
    _EXP[_i] = _EXP[_i - 255]


def _gf_mul(a, b):
    return 0 if a == 0 or b == 0 else _EXP[_LOG[a] + _LOG[b]]


def _rs_ec(data, n):
    """Reed-Solomon error correction codewords for ``data``."""
    gen = [1]
    for i in range(n):
        gen = [a ^ _gf_mul(b, _EXP[i]) for a, b in zip(gen + [0], [0] + gen)]
    rem = [0] * n
    for byte in data:
        factor = byte ^ rem[0]
        rem = rem[1:] + [0]
        for j in range(n):
            rem[j] ^= _gf_mul(gen[j + 1], factor)
    return rem


def _data_capacity(version):
    _, groups = _BLOCKS_M[version]
    return sum(blocks * size for blocks, size in groups)


def _codewords(data, version):
    count_bits = 8 if version <= 9 else 16
    capacity = _data_capacity(version)
    bits = [0, 1, 0, 0]  # byte mode
    bits += [(len(data) >> i) & 1 for i in range(count_bits - 1, -1, -1)]
    for byte in data:
        bits += [(byte >> i) & 1 for i in range(7, -1, -1)]
    bits += [0] * min(4, capacity * 8 - len(bits))  # terminator
    bits += [0] * (-len(bits) % 8)
    words = [int("".join(map(str, bits[i:i + 8])), 2) for i in range(0, len(bits), 8)]
    i = 0
    while len(words) < capacity:
        words.append((0xEC, 0x11)[i % 2])
        i += 1
    # split into blocks, add EC, interleave
    ec_len, groups = _BLOCKS_M[version]
    blocks, pos = [], 0
    for count, size in groups:
        for _ in range(count):
            blocks.append(words[pos:pos + size])
            pos += size
    ecs = [_rs_ec(b, ec_len) for b in blocks]
    out = []
    for i in range(max(len(b) for b in blocks)):
        out += [b[i] for b in blocks if i < len(b)]
    for i in range(ec_len):
        out += [e[i] for e in ecs]
    return out


def _bch(value, poly, bits):
    v = value << bits
    top = poly.bit_length() - 1
    while v.bit_length() - 1 >= top:
        v ^= poly << (v.bit_length() - 1 - top)
    return (value << bits) | v


class _Grid:
    def __init__(self, version):
        self.version = version
        self.size = 17 + 4 * version
        n = self.size
        self.m = [[0] * n for _ in range(n)]
        self.fixed = [[False] * n for _ in range(n)]
        self._function_patterns()

    def set(self, r, c, v, fixed=True):
        self.m[r][c] = v
        self.fixed[r][c] = fixed

    def _finder(self, r0, c0):
        for r in range(-1, 8):
            for c in range(-1, 8):
                rr, cc = r0 + r, c0 + c
                if 0 <= rr < self.size and 0 <= cc < self.size:
                    ring = max(abs(r - 3), abs(c - 3))
                    self.set(rr, cc, 1 if ring in (0, 1, 3) else 0)

    def _function_patterns(self):
        n = self.size
        self._finder(0, 0)
        self._finder(0, n - 7)
        self._finder(n - 7, 0)
        for i in range(8, n - 8):  # timing
            self.set(6, i, (i + 1) % 2)
            self.set(i, 6, (i + 1) % 2)
        centres = _ALIGN[self.version]
        last = len(centres) - 1
        for i, r in enumerate(centres):
            for j, c in enumerate(centres):
                if (i, j) in ((0, 0), (0, last), (last, 0)):
                    continue  # these would overlap a finder
                for dr in range(-2, 3):
                    for dc in range(-2, 3):
                        self.set(r + dr, c + dc, 1 if max(abs(dr), abs(dc)) != 1 else 0)
        self.set(n - 8, 8, 1)  # dark module
        for i in range(9):  # reserve format areas
            if not self.fixed[8][i]:
                self.set(8, i, 0)
            if not self.fixed[i][8]:
                self.set(i, 8, 0)
        for i in range(8):
            self.set(8, n - 1 - i, 0)
            if i < 7:
                self.set(n - 1 - i, 8, 0)
        if self.version >= 7:
            info = _bch(self.version, 0x1F25, 12)
            for i in range(18):
                bit = (info >> i) & 1
                self.set(n - 11 + i % 3, i // 3, bit)
                self.set(i // 3, n - 11 + i % 3, bit)

    def place(self, codewords):
        bits = []
        for w in codewords:
            bits += [(w >> i) & 1 for i in range(7, -1, -1)]
        bits += [0] * _REMAINDER_BITS[self.version]
        n, i = self.size, 0
        col, upward = n - 1, True
        while col > 0:
            if col == 6:
                col -= 1
            rows = range(n - 1, -1, -1) if upward else range(n)
            for r in rows:
                for c in (col, col - 1):
                    if not self.fixed[r][c]:
                        self.m[r][c] = bits[i] if i < len(bits) else 0
                        i += 1
            upward = not upward
            col -= 2

    def format_bits(self, mask):
        n, m = self.size, self.m
        info = _bch((_EC_M << 3) | mask, 0x537, 10) ^ 0x5412
        bit = [(info >> i) & 1 for i in range(15)]  # bit[0] is the least significant
        for i in range(6):  # first copy, around the top-left finder
            m[i][8] = bit[i]
        m[7][8], m[8][8], m[8][7] = bit[6], bit[7], bit[8]
        for i in range(9, 15):
            m[8][14 - i] = bit[i]
        for i in range(8):  # second copy: top-right row, then bottom-left column
            m[8][n - 1 - i] = bit[i]
        for i in range(8, 15):
            m[n - 15 + i][8] = bit[i]


_MASKS = [
    lambda r, c: (r + c) % 2 == 0,
    lambda r, c: r % 2 == 0,
    lambda r, c: c % 3 == 0,
    lambda r, c: (r + c) % 3 == 0,
    lambda r, c: (r // 2 + c // 3) % 2 == 0,
    lambda r, c: (r * c) % 2 + (r * c) % 3 == 0,
    lambda r, c: ((r * c) % 2 + (r * c) % 3) % 2 == 0,
    lambda r, c: ((r + c) % 2 + (r * c) % 3) % 2 == 0,
]


def _penalty(m):
    n = len(m)
    score = 0
    lines = m + [list(col) for col in zip(*m)]
    for line in lines:  # runs of 5+ same colour
        run, prev = 0, None
        for v in line:
            if v == prev:
                run += 1
            else:
                if run >= 5:
                    score += run - 2
                run, prev = 1, v
        if run >= 5:
            score += run - 2
    for r in range(n - 1):  # 2x2 blocks
        for c in range(n - 1):
            if m[r][c] == m[r][c + 1] == m[r + 1][c] == m[r + 1][c + 1]:
                score += 3
    pat1, pat2 = [1, 0, 1, 1, 1, 0, 1, 0, 0, 0, 0], [0, 0, 0, 0, 1, 0, 1, 1, 1, 0, 1]
    for line in lines:  # finder-like patterns
        for i in range(n - 10):
            seg = line[i:i + 11]
            if seg == pat1 or seg == pat2:
                score += 40
    dark, total = sum(map(sum, m)), n * n
    score += (-(-abs(dark * 20 - total * 10) // total) - 1) * 10  # 10 points per 5% off half dark
    return score


def encode(text, version=None, mask=None):
    """QR matrix (rows of 0/1, no quiet zone) for ``text`` (str or bytes)."""
    data = text.encode("utf-8") if isinstance(text, str) else bytes(text)
    if version is None:
        version = next((v for v in sorted(_BLOCKS_M)
                        if len(data) + (2 if v <= 9 else 3) <= _data_capacity(v)), None)
        if version is None:
            raise ValueError("too long for a QR code here (%d bytes)" % len(data))
    words = _codewords(data, version)
    best = None
    for k in ([mask] if mask is not None else range(8)):
        g = _Grid(version)
        g.place(words)
        for r in range(g.size):
            for c in range(g.size):
                if not g.fixed[r][c] and _MASKS[k](r, c):
                    g.m[r][c] ^= 1
        g.format_bits(k)
        score = _penalty(g.m) if mask is None else 0
        if best is None or score < best[0]:
            best = (score, g.m)
    return best[1]


def to_png(matrix, scale=8, border=4):
    """A black-on-white PNG of ``matrix`` with a quiet zone of ``border`` modules."""
    n = len(matrix)
    size = (n + 2 * border) * scale
    rows = []
    blank = b"\xff" * size
    for _ in range(border * scale):
        rows.append(blank)
    for line in matrix:
        px = b"\xff" * (border * scale) + b"".join(b"\x00" * scale if v else b"\xff" * scale for v in line) \
            + b"\xff" * (border * scale)
        rows.extend([px] * scale)
    for _ in range(border * scale):
        rows.append(blank)
    raw = b"".join(b"\x00" + r for r in rows)

    def chunk(kind, body):
        return struct.pack(">I", len(body)) + kind + body + struct.pack(">I", zlib.crc32(kind + body) & 0xFFFFFFFF)

    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", size, size, 8, 0, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(raw, 9)) + chunk(b"IEND", b""))

"""ISO/IEC 18004 QR Code Model 2, Byte mode."""

from dataclasses import dataclass
from itertools import groupby, product

# Total codewords, then (number of blocks, ECC codewords per block).
_TOTAL = (26, 44, 70, 100, 134, 172, 196, 242, 292, 346, 404, 466, 532, 581, 655, 733, 815)
_BLOCKS = {
    "L": ((1, 7), (1, 10), (1, 15), (1, 20), (1, 26), (2, 18), (2, 20), (2, 24), (2, 30), (4, 18),
          (4, 20), (4, 24), (4, 26), (4, 30), (6, 22), (6, 24), (6, 28)),
    "M": ((1, 10), (1, 16), (1, 26), (2, 18), (2, 24), (4, 16), (4, 18), (4, 22), (5, 22), (5, 26),
          (5, 30), (8, 22), (9, 22), (9, 24), (10, 24), (10, 28), (11, 28)),
    "Q": ((1, 13), (1, 22), (2, 18), (2, 26), (4, 18), (4, 24), (6, 18), (6, 22), (8, 20), (8, 24),
          (8, 28), (10, 26), (12, 24), (16, 20), (12, 30), (17, 24), (16, 28)),
    "H": ((1, 17), (1, 28), (2, 22), (4, 16), (4, 22), (4, 28), (5, 26), (6, 26), (8, 24), (8, 28),
          (11, 24), (11, 28), (16, 22), (16, 24), (18, 24), (16, 30), (19, 28)),
}
_ALIGN = ((), (6, 18), (6, 22), (6, 26), (6, 30), (6, 34), (6, 22, 38), (6, 24, 42),
          (6, 26, 46), (6, 28, 50), (6, 30, 54), (6, 32, 58), (6, 34, 62), (6, 26, 46, 66),
          (6, 26, 48, 70), (6, 26, 50, 74), (6, 30, 54, 78))
_FORMAT_LEVEL = {"L": 1, "M": 0, "Q": 3, "H": 2}
_MASKS = (
    lambda x, y: (x + y) % 2 == 0,
    lambda x, y: y % 2 == 0,
    lambda x, y: x % 3 == 0,
    lambda x, y: (x + y) % 3 == 0,
    lambda x, y: (y // 2 + x // 3) % 2 == 0,
    lambda x, y: x * y % 2 + x * y % 3 == 0,
    lambda x, y: (x * y % 2 + x * y % 3) % 2 == 0,
    lambda x, y: ((x + y) % 2 + x * y % 3) % 2 == 0,
)


@dataclass(frozen=True)
class QrMatrix:
    version: int
    size: int
    ec_level: str
    mask: int
    modules: tuple[tuple[bool, ...], ...]


def _gf_mul(a, b):
    value = 0
    while b:
        if b & 1:
            value ^= a
        b >>= 1
        a <<= 1
        if a & 0x100:
            a ^= 0x11D
    return value


def _generator(degree):
    coeffs, root = [1], 1
    for _ in range(degree):
        product_coeffs = coeffs + [0]
        for j, value in enumerate(coeffs):
            product_coeffs[j + 1] ^= _gf_mul(value, root)
        coeffs, root = product_coeffs, _gf_mul(root, 2)
    return coeffs[1:]


def _parity(data, generator):
    remainder = [0] * len(generator)
    for byte in data:
        factor = remainder.pop(0) ^ byte
        remainder.append(0)
        for j, coefficient in enumerate(generator):
            remainder[j] ^= _gf_mul(coefficient, factor)
    return remainder


def _pack(data, width, capacity):
    bits = [0, 1, 0, 0]  # Byte mode indicator.
    bits.extend(len(data) >> i & 1 for i in reversed(range(width)))
    for byte in data:
        bits.extend(byte >> i & 1 for i in range(7, -1, -1))
    bits.extend([0] * min(4, capacity * 8 - len(bits)))
    bits.extend([0] * (-len(bits) % 8))
    codewords = [sum(bit << (7 - j) for j, bit in enumerate(bits[i:i + 8]))
                 for i in range(0, len(bits), 8)]
    codewords.extend((0xEC, 0x11)[i % 2] for i in range(capacity - len(codewords)))
    return codewords


def _interleave(codewords, block_count, ecc):
    short, longer = divmod(len(codewords), block_count)
    blocks, offset = [], 0
    for i in range(block_count):
        size = short + (i >= block_count - longer)
        blocks.append(codewords[offset:offset + size])
        offset += size
    generator = _generator(ecc)
    data = [block[i] for i in range(short + bool(longer)) for block in blocks if i < len(block)]
    parity = [_parity(block, generator) for block in blocks]
    return data + [word for column in zip(*parity) for word in column]


def _bch(value, degree, polynomial):
    remainder = value << degree
    for shift in range(value.bit_length() - 1, -1, -1):
        if remainder & (1 << (shift + degree)):
            remainder ^= polynomial << shift
    return value << degree | remainder


def _format(matrix, level, mask):
    size = len(matrix)
    bits = _bch(_FORMAT_LEVEL[level] * 8 + mask, 10, 0x537) ^ 0x5412
    near = [(8, y) for y in (0, 1, 2, 3, 4, 5, 7, 8)] + [(x, 8) for x in (7, 5, 4, 3, 2, 1, 0)]
    far = [(size - 1 - x, 8) for x in range(8)] + [(8, size - 7 + y) for y in range(7)]
    for i, ((x, y), (u, v)) in enumerate(zip(near, far)):
        matrix[y][x] = matrix[v][u] = bool(bits >> i & 1)
    matrix[size - 8][8] = True


def _functions(version, level):
    size = version * 4 + 17
    matrix = [[None] * size for _ in range(size)]
    for i in range(size):
        matrix[6][i] = matrix[i][6] = i % 2 == 0
    for cx, cy in ((3, 3), (size - 4, 3), (3, size - 4)):
        for y in range(max(0, cy - 4), min(size, cy + 5)):
            for x in range(max(0, cx - 4), min(size, cx + 5)):
                matrix[y][x] = max(abs(cx - x), abs(cy - y)) not in (2, 4)
    centers = _ALIGN[version - 1]
    if centers:
        last = centers[-1]
        for cx, cy in product(centers, repeat=2):
            if (cx, cy) in ((6, 6), (last, 6), (6, last)):
                continue
            for dy, dx in product(range(-2, 3), repeat=2):
                matrix[cy + dy][cx + dx] = max(abs(dx), abs(dy)) != 1
    _format(matrix, level, 0)
    if version >= 7:
        bits = _bch(version, 12, 0x1F25)
        for i in range(18):
            x, y = size - 11 + i % 3, i // 3
            matrix[y][x] = matrix[x][y] = bool(bits >> i & 1)
    return matrix


def _positions(matrix):
    size = len(matrix)
    right, upward = size - 1, True
    while right > 0:
        if right == 6:
            right -= 1
        for y in (range(size - 1, -1, -1) if upward else range(size)):
            for x in (right, right - 1):
                if matrix[y][x] is None:
                    yield x, y
        right -= 2
        upward = not upward


def _line_penalty(line):
    runs = [(value, sum(1 for _ in run)) for value, run in groupby(line)]
    penalty = sum(length - 2 for _, length in runs if length >= 5)
    # The surrounding quiet area is light. Check the 1:1:3:1:1 ratio
    # and its qualifying light run on either side.
    width = len(line)
    lengths = [length for _, length in runs]
    if runs[0][0]:
        lengths.insert(0, width)
    else:
        lengths[0] += width
    if runs[-1][0]:
        lengths.append(width)
    else:
        lengths[-1] += width
    for i in range(1, len(lengths) - 5, 2):
        a, b, c, d, e = lengths[i:i + 5]
        if b == d == e == a and c == 3 * a:
            left, right = lengths[i - 1], lengths[i + 5]
            penalty += 40 * ((left >= 4 * a and right >= a) + (right >= 4 * a and left >= a))
    return penalty


def _penalty(matrix):
    n = len(matrix)
    runs = sum(map(_line_penalty, matrix)) + sum(map(_line_penalty, zip(*matrix)))
    boxes = sum(matrix[y][x] == matrix[y + 1][x] == matrix[y][x + 1] == matrix[y + 1][x + 1]
                for y in range(n - 1) for x in range(n - 1))
    dark = sum(map(sum, matrix))
    return runs + boxes * 3 + abs(20 * dark - 10 * n * n) // (n * n) * 10


def encode_matrix(data: str | bytes, *, ec_level: str = "M", min_version: int = 1,
                  max_version: int = 10, _public_url=False) -> QrMatrix:
    if not isinstance(data, (str, bytes)):
        raise TypeError("QR data must be str or bytes")
    if not isinstance(ec_level, str) or ec_level not in _BLOCKS:
        raise ValueError("Invalid QR error correction level")
    if (type(min_version) is not int or type(max_version) is not int
            or not 1 <= min_version <= max_version <= (17 if _public_url else 10)):
        raise ValueError("Invalid QR version range")
    data = data.encode("utf-8") if isinstance(data, str) else data
    for version in range(min_version, max_version + 1):
        blocks, ecc = _BLOCKS[ec_level][version - 1]
        capacity = _TOTAL[version - 1] - blocks * ecc
        width = 8 if version < 10 else 16
        if 4 + width + 8 * len(data) <= 8 * capacity:
            break
    else:
        raise ValueError("Data does not fit within the requested QR version range")
    words = _interleave(_pack(data, width, capacity), blocks, ecc)
    base = _functions(version, ec_level)
    cells = [(x, y, words[i // 8] >> (7 - i % 8) & 1 if i < 8 * len(words) else 0)
             for i, (x, y) in enumerate(_positions(base))]
    best_score = float("inf")
    for mask, applies in enumerate(_MASKS):
        matrix = [row[:] for row in base]
        for x, y, bit in cells:
            matrix[y][x] = bool(bit) ^ applies(x, y)
        _format(matrix, ec_level, mask)
        score = _penalty(matrix)
        if score < best_score:
            best_score, chosen = score, mask
            modules = tuple(map(tuple, matrix))
    return QrMatrix(version, len(base), ec_level, chosen, modules)

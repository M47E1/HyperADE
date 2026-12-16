"""Check the rendered symbol without using the encoder's internal helpers."""

import re
import unittest
import xml.etree.ElementTree as ET
from dataclasses import replace
from itertools import product
from unittest.mock import patch

from hyperade_qr import build_mobile_connect_url, build_public_https_url, encode_matrix, mobile_connect_qr
from hyperade_qr import public_https_qr, render_svg

# ISO Table 9, expressed as explicit data lengths in individual blocks,
# followed by ECC words per block. No derivation from encoder metadata.
_TABLE = (
    (([19], 7), ([16], 10), ([13], 13), ([9], 17)),
    (([34], 10), ([28], 16), ([22], 22), ([16], 28)),
    (([55], 15), ([44], 26), ([17, 17], 18), ([13, 13], 22)),
    (([80], 20), ([32, 32], 18), ([24, 24], 26), ([9] * 4, 16)),
    (([108], 26), ([43, 43], 24), ([15, 15, 16, 16], 18), ([11, 11, 12, 12], 22)),
    (([68, 68], 18), ([27] * 4, 16), ([19] * 4, 24), ([15] * 4, 28)),
    (([78, 78], 20), ([31] * 4, 18), ([14, 14] + [15] * 4, 18), ([13] * 4 + [14], 26)),
    (([97, 97], 24), ([38, 38, 39, 39], 22), ([18] * 4 + [19] * 2, 22), ([14] * 4 + [15] * 2, 26)),
    (([116, 116], 30), ([36] * 3 + [37] * 2, 22), ([16] * 4 + [17] * 4, 20), ([12] * 4 + [13] * 4, 24)),
    (([68, 68, 69, 69], 18), ([43] * 4 + [44], 26), ([19] * 6 + [20] * 2, 24), ([15] * 6 + [16] * 2, 28)),
    (([81] * 4, 20), ([50] + [51] * 4, 30), ([22] * 4 + [23] * 4, 28), ([12] * 3 + [13] * 8, 24)),
    (([92] * 2 + [93] * 2, 24), ([36] * 6 + [37] * 2, 22), ([20] * 4 + [21] * 6, 26), ([14] * 7 + [15] * 4, 28)),
    (([107] * 4, 26), ([37] * 8 + [38], 22), ([20] * 8 + [21] * 4, 24), ([11] * 12 + [12] * 4, 22)),
    (([115] * 3 + [116], 30), ([40] * 4 + [41] * 5, 24), ([16] * 11 + [17] * 5, 20), ([12] * 11 + [13] * 5, 24)),
    (([87] * 5 + [88], 22), ([41] * 5 + [42] * 5, 24), ([24] * 5 + [25] * 7, 30), ([12] * 11 + [13] * 7, 24)),
    (([98] * 5 + [99], 24), ([45] * 7 + [46] * 3, 28), ([19] * 15 + [20] * 2, 24), ([15] * 3 + [16] * 13, 30)),
    (([107] + [108] * 5, 28), ([46] * 10 + [47], 28), ([22] + [23] * 15, 28), ([14] * 2 + [15] * 17, 28)),
)
_VERSION_WORDS = (0x07C94, 0x085BC, 0x09A99, 0x0A4D3, 0x0BBF6, 0x0C762, 0x0D847, 0x0E60D,
                  0x0F928, 0x10B78, 0x1145D)
_FINDER = ("1111111", "1000001", "1011101", "1011101", "1011101", "1000001", "1111111")
_ALIGN = ("11111", "10001", "10101", "10001", "11111")
_X = "{http://www.w3.org/2000/svg}"
_TICKET = "a0" * 32


def _require(condition, message):
    if not condition:
        raise AssertionError(message)


def _gf_tables():
    powers = [1]
    for _ in range(254):
        value = powers[-1] * 2
        powers.append(value ^ 285 if value >= 256 else value)
    return powers, {value: exponent for exponent, value in enumerate(powers)}


def _read_word(matrix, points):
    return sum(int(matrix[r][c]) << index for index, (r, c) in enumerate(points))


def verify_symbol(symbol):
    """Return (decoded version, EC level, mask, exact Byte segment)."""
    matrix = symbol.modules
    n = len(matrix)
    v = (n - 17) // 4
    _require(1 <= v <= 17 and 17 + 4 * v == n and all(len(row) == n for row in matrix), "size")
    _require(all(type(module) is bool for row in matrix for module in row), "module data type")

    # Read both copies in bit order. Validate BCH by dividing the received
    # codeword, rather than building parity from the encoder's ECC setting.
    near = ([(r, 8) for r in range(9) if r != 6]
            + [(8, c) for c in range(7, -1, -1) if c != 6])
    far = [(8, c) for c in range(n - 1, n - 9, -1)] + [(r, 8) for r in range(n - 7, n)]
    a, b = (_read_word(matrix, points) for points in (near, far))
    _require(a == b, "format copies")
    fmt = a ^ 0b101010000010010
    rem = fmt
    while rem.bit_length() >= 11:
        rem ^= 0b10100110111 << (rem.bit_length() - 11)
    _require(rem == 0, "format BCH")
    level, mask = "MLHQ"[fmt >> 13], (fmt >> 10) & 7
    reserved = set(near + far)

    if v >= 7:
        corner = [(r, c) for r in range(6) for c in range(n - 11, n - 8)]
        transposed = [(c, r) for r, c in corner]
        for copy in (corner, transposed):
            _require(_read_word(matrix, copy) == _VERSION_WORDS[v - 7], "version BCH")
            reserved.update(copy)
    for row, col in ((0, 0), (0, n - 7), (n - 7, 0)):
        for r in range(max(0, row - 1), min(n, row + 8)):
            for c in range(max(0, col - 1), min(n, col + 8)):
                expected = (row <= r < row + 7 and col <= c < col + 7
                            and _FINDER[r - row][c - col] == "1")
                _require(matrix[r][c] == expected, "finder or separator")
                reserved.add((r, c))
    if v > 1:
        last = n - 7
        centers = [6, last] if v <= 6 else [6, (last + 6) // 2, last]
        if v >= 14:
            spacing = (20, 22, 24, 24)[v - 14]
            centers = [6, last - 2 * spacing, last - spacing, last]
        for row, col in product(centers, centers):
            if (row, col) not in ((6, 6), (6, last), (last, 6)):
                for dr, dc in product(range(5), repeat=2):
                    r, c = row + dr - 2, col + dc - 2
                    _require(matrix[r][c] == (_ALIGN[dr][dc] == "1"), "alignment pattern")
                    reserved.add((r, c))
    for index in range(n):
        for p in ((6, index), (index, 6)):
            if p not in reserved:
                _require(matrix[p[0]][p[1]] == (index % 2 == 0), "timing pattern")
                reserved.add(p)
    _require(matrix[n - 8][8], "dark module")
    reserved.add((n - 8, 8))

    columns = [col for col in reversed(range(n)) if col != 6]
    bitstream = []
    for strip, (right, left) in enumerate(zip(columns[::2], columns[1::2])):
        for run in range(n):
            row = run if strip % 2 else n - 1 - run
            for col in (right, left):
                if (row, col) in reserved:
                    continue
                p = row * col
                tests = ((row + col) % 2, row % 2, col % 3, (row + col) % 3,
                         (row // 2 + col // 3) % 2, p % 2 + p % 3,
                         (p % 2 + p % 3) % 2, ((row + col) % 2 + p % 3) % 2)
                bitstream.append(str(int(matrix[row][col] ^ (tests[mask] == 0))))

    lengths, correction = _TABLE[v - 1]["LMQH".index(level)]
    end = 8 * (sum(lengths) + len(lengths) * correction)
    _require(len(bitstream) - end == (7 if 2 <= v <= 6 else 3 if v >= 14 else 0), "remainder count")
    _require("1" not in bitstream[end:], "nonzero remainder bits")
    words = iter(int("".join(bitstream[i:i + 8]), 2) for i in range(0, end, 8))
    blocks = [[] for _ in lengths]
    for offset in range(max(lengths)):
        for block, length in zip(blocks, lengths):
            if offset < length:
                block.append(next(words))
    for _ in range(correction):
        for block in blocks:
            block.append(next(words))
    _require(next(words, None) is None, "unused codewords")
    powers, logs = _gf_tables()
    for block_number, block in enumerate(blocks):
        # Evaluate the received polynomial at every generator root using
        # log/antilog multiplication and Horner's rule.
        for exponent in range(correction):
            syndrome = 0
            for byte in block:
                syndrome = (powers[(logs[syndrome] + exponent) % 255] if syndrome else 0) ^ byte
            _require(syndrome == 0, f"RS syndrome: block {block_number}, exponent {exponent}")
    bits = "".join(f"{byte:08b}" for block, length in zip(blocks, lengths) for byte in block[:length])
    _require(bits[:4] == "0100", "Byte indicator")
    length_end = 12 if v < 10 else 20
    bytes_end = length_end + 8 * int(bits[4:length_end], 2)
    _require(bytes_end <= len(bits), "data length")
    terminator_end = min(bytes_end + 4, len(bits))
    padding_start = (terminator_end + 7) // 8 * 8
    _require("1" not in bits[bytes_end:padding_start], "terminator or bit padding")
    for i, pos in enumerate(range(padding_start, len(bits), 8)):
        _require(int(bits[pos:pos + 8], 2) == (236, 17)[i % 2], "padding byte")
    return v, level, mask, bytes(int(bits[i:i + 8], 2) for i in range(length_end, bytes_end, 8))


class QrTests(unittest.TestCase):
    def test_all_versions_and_levels(self):
        for version, level in product(range(1, 11), "LMQH"):
            with self.subTest(version=version, level=level):
                lengths, _ = _TABLE[version - 1]["LMQH".index(level)]
                prefix = "包é"
                size = sum(lengths) - len(prefix.encode()) - (2 if version < 10 else 3)
                for payload in (prefix, prefix + "x" * size):
                    qr = encode_matrix(payload, ec_level=level, min_version=version, max_version=version)
                    self.assertEqual(qr.size, 17 + 4 * version)
                    self.assertEqual(verify_symbol(qr), (version, level, qr.mask, payload.encode("utf-8")))

    def test_verifier_catches_corruption(self):
        qr = encode_matrix(b"\x00\xffxyz", min_version=7)
        for y, x, error in ((0, 8, "format"), (0, qr.size - 11, "version"),
                            (qr.size - 1, qr.size - 1, "syndrome")):
            rows = [list(row) for row in qr.modules]
            rows[y][x] = not rows[y][x]
            with self.assertRaisesRegex(AssertionError, error):
                verify_symbol(replace(qr, modules=tuple(map(tuple, rows))))
        self.assertEqual(verify_symbol(qr)[3], b"\x00\xffxyz")

    def test_each_mask_can_be_read_and_lowest_penalty_wins(self):
        # Force each candidate to win once without replacing its mask logic,
        # then check selection using an independent penalty calculation.
        payload = b"mask candidates"
        candidates = []
        for wanted in range(8):
            with patch("hyperade_qr.encoder._penalty", side_effect=[abs(wanted - i) for i in range(8)]):
                candidate = encode_matrix(payload, min_version=2)
            self.assertEqual(verify_symbol(candidate), (2, "M", wanted, payload))
            candidates.append(candidate)

        def reference_penalty(candidate):
            matrix = candidate.modules
            n = candidate.size
            rows_columns = ["".join(str(int(cell)) for cell in line)
                            for line in (*matrix, *zip(*matrix))]
            score = sum(len(run[0]) - 2 for line in rows_columns
                        for run in re.finditer(r"0{5,}|1{5,}", line))
            for row in rows_columns:
                padded = "0" * n + row + "0" * n
                # Count each orientation independently, including overlap.
                for unit in range(1, n // 7 + 1):
                    core = "1" * unit + "0" * unit + "1" * (3 * unit) + "0" * unit + "1" * unit
                    # The side with one light unit may have a longer run,
                    # but internal runs must be exact.
                    short, long = "0" * unit, "0" * (4 * unit)
                    score += 40 * sum(padded.startswith(pattern, i)
                                      for pattern in (long + core + short, short + core + long)
                                      for i in range(len(padded)))
            score += 3 * sum(len({matrix[y][x], matrix[y][x + 1], matrix[y + 1][x], matrix[y + 1][x + 1]}) == 1
                             for y in range(n - 1) for x in range(n - 1))
            dark = sum(map(sum, matrix))
            return score + 10 * int(abs(100 * dark / n**2 - 50) / 5)

        self.assertEqual(encode_matrix(payload, min_version=2), min(candidates, key=reference_penalty))

    def test_capacity_and_validation(self):
        self.assertEqual(verify_symbol(encode_matrix(""))[3], b"")
        self.assertEqual(encode_matrix(b"x" * 17, ec_level="L").version, 1)
        self.assertEqual(encode_matrix(b"x" * 18, ec_level="L").version, 2)
        self.assertEqual(encode_matrix(b"x" * 271, ec_level="L").version, 10)
        with self.assertRaises(ValueError):
            encode_matrix(b"x" * 272, ec_level="L")
        for kwargs in ({"min_version": 0}, {"max_version": 11}, {"min_version": True},
                       {"min_version": 3, "max_version": 2}, {"ec_level": "X"}):
            with self.subTest(kwargs=kwargs), self.assertRaises(ValueError):
                encode_matrix("x", **kwargs)
        with self.assertRaises(TypeError):
            encode_matrix(bytearray(b"x"))

    def test_svg_contains_exact_matrix_as_merged_runs(self):
        text = "QR & 包"
        qr = encode_matrix(text)
        svg = ET.fromstring(render_svg(text, title='a<&>"题', dark="#ABC"))
        self.assertEqual(svg.find(_X + "title").text, 'a<&>"题')
        self.assertEqual(svg.get("viewBox"), f"0 0 {qr.size + 8} {qr.size + 8}")
        self.assertEqual(svg.get("width"), str((qr.size + 8) * 6))
        self.assertIsNone(svg.find(_X + "rect"))
        path, = svg.findall(_X + "path")
        self.assertEqual(path.get("fill"), "#abc")
        runs = re.findall(r"M(\d+) (\d+)h(\d+)v1h-\3z", path.get("d"))
        self.assertLess(len(runs), sum(map(sum, qr.modules)))
        painted = {(int(x) + dx - 4, int(y) - 4) for x, y, length in runs for dx in range(int(length))}
        self.assertEqual(painted, {(x, y) for y, row in enumerate(qr.modules) for x, bit in enumerate(row) if bit})
        bg = ET.fromstring(render_svg("a", light="white", border=0, module_size=1))
        self.assertEqual(bg.find(_X + "rect").get("fill"), "white")
        for kwargs in ({"dark": 'red" onload="bad'}, {"light": "url(https://example.invalid)"},
                       {"dark": "notacolor"}, {"title": "\0"}, {"border": -1}, {"module_size": False}):
            with self.subTest(kwargs=kwargs), self.assertRaises(ValueError):
                render_svg("x", **kwargs)

    def test_mobile_ticket_and_ip_policy(self):
        expected = "http://100.100.10.2:18089/"
        for level in "LMQH":
            with self.subTest(level=level):
                bundle = mobile_connect_qr("100.100.10.2", 18089, ec_level=level)
                self.assertEqual(bundle["url"], expected)
                qr = encode_matrix(bundle["url"], ec_level=level)
                self.assertEqual(verify_symbol(qr)[3], expected.encode())
                self.assertEqual((bundle["version"], bundle["size"], bundle["ec_level"]),
                                 (qr.version, qr.size, level))
                self.assertEqual(bundle["svg"], render_svg(expected, ec_level=level))
                ET.fromstring(bundle["svg"])
        for host in ("127.20.1.1", "192.168.20.1", "10.0.1.1", "172.31.0.1", "::1", "[fd7a:115c:a1e0::42]"):
            url = build_mobile_connect_url(host, 1)
            self.assertEqual(("[" in url), ":" in host)
            self.assertNotIn("?", url)
        for host in ("8.8.8.8", "localhost", "0.0.0.0", "127.1", "169.254.1.1", "::1%eth0",
                     "224.1.1.1", "::ffff:127.0.0.1", "fd00::1", "100.128.0.1", "172.32.0.1"):
            with self.subTest(host=host), self.assertRaises(ValueError):
                build_mobile_connect_url(host, 123, _TICKET)
        self.assertIn("[2606:4700::1111]", build_mobile_connect_url(
            "2606:4700::1111", 443, scheme="https", allow_public=True))
        with self.assertRaises(ValueError):
            build_mobile_connect_url("8.8.8.8", 80, _TICKET, allow_public=True)
        for port, ticket in ((0, _TICKET), (65536, _TICKET), (True, _TICKET), ("80", _TICKET),
                             (80, "a" * 63), (80, "Ａ" * 64), (80, _TICKET + "\n")):
            with self.subTest(port=port, ticket=ticket), self.assertRaises(ValueError):
                build_mobile_connect_url("127.0.0.1", port, ticket)

    def test_tickets_are_loopback_only_by_default(self):
        for host, authority in (("127.20.1.1", "127.20.1.1"), ("[::1]", "[::1]")):
            with self.subTest(host=host):
                self.assertEqual(mobile_connect_qr(host, 123, _TICKET)["url"],
                                 f"http://{authority}:123/?ticket={_TICKET}")
        for host, authority in (("100.100.10.2", "100.100.10.2"), ("192.168.0.2", "192.168.0.2"),
                                ("fd7a:115c:a1e0::42", "[fd7a:115c:a1e0::42]")):
            with self.subTest(host=host):
                base = f"http://{authority}:123/"
                self.assertEqual(build_mobile_connect_url(host, 123, None), base)
                with self.assertRaisesRegex(ValueError, "loopback-only"):
                    build_mobile_connect_url(host, 123, _TICKET)
                with self.assertRaisesRegex(ValueError, "loopback-only"):
                    mobile_connect_qr(host, 123, _TICKET)
                bundle = mobile_connect_qr(host, 123, _TICKET, allow_remote_ticket=True)
                self.assertEqual(bundle["url"], base + "?ticket=" + _TICKET)
                self.assertEqual(verify_symbol(encode_matrix(bundle["url"]))[3], bundle["url"].encode())

    def test_public_https_qr_contains_only_hostname(self):
        for host in ("mobile.example.com", "9-a.example", "xn--bcher-kva.example"):
            expected = f"https://{host}/"
            self.assertEqual(build_public_https_url(host), expected)
            qr = public_https_qr(host, ec_level="Q", title="Phone setup")
            self.assertEqual(qr["url"], expected)
            self.assertEqual(qr["svg"], render_svg(expected, ec_level="Q", title="Phone setup"))
            self.assertEqual(verify_symbol(encode_matrix(expected, ec_level="Q"))[3], expected.encode())
        longest = ".".join(["a" * 63] * 3 + ["b" * 61])
        self.assertEqual(len(longest), 253)
        self.assertEqual(build_public_https_url(longest), f"https://{longest}/")
        expected = f"https://{longest}/"
        for level, version in zip("LMQH", (10, 12, 15, 17)):
            matrix = encode_matrix(expected, ec_level=level, max_version=17, _public_url=True)
            svg = public_https_qr(longest, ec_level=level)
            self.assertEqual(svg["version"], version)
            self.assertEqual(verify_symbol(matrix)[3], expected.encode())
            painted = {(int(x) + dx - 4, int(y) - 4) for x, y, width in
                       re.findall(r"M(\d+) (\d+)h(\d+)v1h-\3z", svg["svg"]) for dx in range(int(width))}
            self.assertEqual(painted, {(x, y) for y, row in enumerate(matrix.modules) for x, bit in enumerate(row) if bit})

    def test_public_https_hostname_rejections(self):
        for host in ("", None, "localhost", "www.localhost", "hub.local", "hub.internal", "x",
                     "8.8.8.8", "127.1", "0x7f.0x01", "0177.0001", "::1", "[::1]", "xn--é.example",
                     "Mobile.example", "a.example/hi", "a.example?x=1", "a.example#fragment", "a.example:443",
                     "a@b.example", "https://b.example", "a.example.", "a..example", "a_.example",
                     "-a.example", "a-.example", "a.example\n", "a" * 64 + ".example",
                     ".".join(["a" * 63] * 4)):
            with self.subTest(host=host), self.assertRaises(ValueError):
                public_https_qr(host)

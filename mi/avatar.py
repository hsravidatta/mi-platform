"""Tiny PNG avatar (initials on a coloured circle) without an imaging library: a 5x7 bitmap font, zlib and the PNG
chunk format. Used by the Graph emulator's /me/photo/$value so 'Sync photo from Microsoft 365' works in the demo."""
from __future__ import annotations

import hashlib
import struct
import zlib

FONT = {  # 5x7, one string per row, '#' = on
    "A": ".###.|#...#|#...#|#####|#...#|#...#|#...#", "B": "####.|#...#|#...#|####.|#...#|#...#|####.",
    "C": ".###.|#...#|#....|#....|#....|#...#|.###.", "D": "####.|#...#|#...#|#...#|#...#|#...#|####.",
    "E": "#####|#....|#....|####.|#....|#....|#####", "F": "#####|#....|#....|####.|#....|#....|#....",
    "G": ".###.|#...#|#....|#.###|#...#|#...#|.####", "H": "#...#|#...#|#...#|#####|#...#|#...#|#...#",
    "I": ".###.|..#..|..#..|..#..|..#..|..#..|.###.", "J": "..###|...#.|...#.|...#.|...#.|#..#.|.##..",
    "K": "#...#|#..#.|#.#..|##...|#.#..|#..#.|#...#", "L": "#....|#....|#....|#....|#....|#....|#####",
    "M": "#...#|##.##|#.#.#|#.#.#|#...#|#...#|#...#", "N": "#...#|#...#|##..#|#.#.#|#..##|#...#|#...#",
    "O": ".###.|#...#|#...#|#...#|#...#|#...#|.###.", "P": "####.|#...#|#...#|####.|#....|#....|#....",
    "Q": ".###.|#...#|#...#|#...#|#.#.#|#..#.|.##.#", "R": "####.|#...#|#...#|####.|#.#..|#..#.|#...#",
    "S": ".####|#....|#....|.###.|....#|....#|####.", "T": "#####|..#..|..#..|..#..|..#..|..#..|..#..",
    "U": "#...#|#...#|#...#|#...#|#...#|#...#|.###.", "V": "#...#|#...#|#...#|#...#|#...#|.#.#.|..#..",
    "W": "#...#|#...#|#...#|#.#.#|#.#.#|#.#.#|.#.#.", "X": "#...#|#...#|.#.#.|..#..|.#.#.|#...#|#...#",
    "Y": "#...#|#...#|.#.#.|..#..|..#..|..#..|..#..", "Z": "#####|....#|...#.|..#..|.#...|#....|#####",
}
PALETTE = [(14, 116, 144), (124, 58, 237), (5, 150, 105), (190, 18, 60), (180, 83, 9), (37, 99, 235), (219, 39, 119)]


def initials(name: str) -> str:
    parts = [p for p in name.replace(".", " ").replace("@", " ").split() if p[:1].isalpha()]
    return "".join(p[0].upper() for p in parts[:2]) or "?"


def png(name: str, size: int = 128) -> bytes:
    text = "".join(c for c in initials(name) if c in FONT)[:2] or "A"
    bg = PALETTE[int(hashlib.sha1(name.encode()).hexdigest(), 16) % len(PALETTE)]
    scale = max(2, size // 16)
    tw, th = len(text) * 6 * scale - scale, 7 * scale
    ox, oy = (size - tw) // 2, (size - th) // 2
    r2 = (size / 2) ** 2
    rows = []
    for y in range(size):
        row = bytearray([0])
        for x in range(size):
            dx, dy = x - size / 2 + .5, y - size / 2 + .5
            if dx * dx + dy * dy > r2:
                row += bytes((0, 0, 0, 0))
                continue
            px = bg
            gx, gy = x - ox, y - oy
            if 0 <= gx < tw and 0 <= gy < th:
                ci, cx = divmod(gx // scale, 6)
                if cx < 5 and FONT[text[ci]].split("|")[gy // scale][cx] == "#":
                    px = (255, 255, 255)
            row += bytes((*px, 255))
        rows.append(bytes(row))

    def chunk(kind: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data) & 0xFFFFFFFF)
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", size, size, 8, 6, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(b"".join(rows), 9)) + chunk(b"IEND", b""))

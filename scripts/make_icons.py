"""Draw the installable app's icons (Phase 9.5) into web/public/icons/.

    python scripts/make_icons.py

Logr's mark, as the navigation draws it (web/components/Nav.tsx): a white "L"
on a rounded square in the accent colour. "any" icons have transparent
corners; "maskable" ones (and Apple's touch icon) fill the whole square and
keep the mark inside the middle 80%, which every mask shape leaves visible.

Standard library only, and deterministic: tests/test_pwa.py redraws them and
compares the bytes with the committed files.
"""

from __future__ import annotations

import math
import struct
import zlib
from functools import lru_cache
from pathlib import Path

OUT = Path(__file__).resolve().parents[1] / "web" / "public" / "icons"
ACCENT = (79, 70, 229)  # --accent in web/app/globals.css (light)
INK = (255, 255, 255)  # --accent-ink

# The mark in the navigation's 24-unit box: the square and the L's two strokes.
SQUARE = (2.0, 2.0, 22.0, 22.0, 6.0)  # x0, y0, x1, y1, corner radius
STROKES = (((8.0, 7.0), (8.0, 17.0)), ((8.0, 17.0), (16.0, 17.0)))
STROKE_HALF = 1.2


def _rounded_rect(x: float, y: float, x0: float, y0: float, x1: float, y1: float, r: float) -> float:
    """Signed distance to a rounded rectangle (negative inside)."""
    cx, cy, hx, hy = (x0 + x1) / 2, (y0 + y1) / 2, (x1 - x0) / 2 - r, (y1 - y0) / 2 - r
    qx, qy = abs(x - cx) - hx, abs(y - cy) - hy
    return math.hypot(max(qx, 0.0), max(qy, 0.0)) + min(max(qx, qy), 0.0) - r


def _segment(x: float, y: float, a: tuple[float, float], b: tuple[float, float]) -> float:
    """Distance to the segment a-b."""
    bx, by = b[0] - a[0], b[1] - a[1]
    px, py = x - a[0], y - a[1]
    h = min(max((px * bx + py * by) / (bx * bx + by * by), 0.0), 1.0)
    return math.hypot(px - bx * h, py - by * h)


def _png(size: int, rows: list[bytes]) -> bytes:
    def chunk(kind: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data) & 0xFFFFFFFF)

    raw = b"".join(b"\x00" + row for row in rows)  # filter type 0 on every row
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", size, size, 8, 6, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(raw, 9)) + chunk(b"IEND", b""))


def render(size: int, maskable: bool) -> bytes:
    """One icon, ``size`` pixels square, antialiased by distance (one sample a pixel)."""
    # The L's farthest corner is 34% of the size from the centre: inside the
    # maskable safe zone (a circle of 40%) at the navigation's own scale.
    unit = size / 24.0
    rows = []
    for j in range(size):
        y = (j + 0.5) / unit
        row = bytearray()
        for i in range(size):
            x = (i + 0.5) / unit
            bg = 1.0 if maskable else min(max(0.5 - _rounded_rect(x, y, *SQUARE) * unit, 0.0), 1.0)
            d = min(_segment(x, y, a, b) for a, b in STROKES) - STROKE_HALF
            ink = min(max(0.5 - d * unit, 0.0), 1.0)
            if bg <= 0.0:
                row += b"\x00\x00\x00\x00"
                continue
            row += bytes(round(c * (1 - ink) + k * ink) for c, k in zip(ACCENT, INK, strict=True))
            row.append(round(255 * bg))
        rows.append(bytes(row))
    return _png(size, rows)


@lru_cache(maxsize=1)
def render_all() -> dict[str, bytes]:
    return {
        "icon-192.png": render(192, maskable=False),
        "icon-512.png": render(512, maskable=False),
        "maskable-192.png": render(192, maskable=True),
        "maskable-512.png": render(512, maskable=True),
        "apple-touch-icon.png": render(180, maskable=True),  # iOS rounds the corners itself
    }


def main() -> None:
    OUT.mkdir(parents=True, exist_ok=True)
    for name, data in render_all().items():
        (OUT / name).write_bytes(data)
        print(f"{OUT / name} ({len(data)} bytes)")


if __name__ == "__main__":
    main()

"""Bespoke GRUB theme assets from the standard library only.

Every artefact the ``ephemeros-unified`` boot theme needs is generated here in
pure Python: PNGs are hand-assembled (signature, ``IHDR``/``IDAT``/``IEND``
chunks, zlib deflate, filter type 0) and the ``.pf2`` font is written in GRUB's
own PFF2 layout.  No Pillow, no cairo, no font download -- the ISO build runs
this inside a bare ``base-devel`` chroot.

File formats implemented
------------------------
PNG (8-bit RGBA, non-interlaced)::

    \\x89PNG\\r\\n\\x1a\\n   signature
    IHDR   width height bitdepth=8 colortype=6 compression filter interlace
    IDAT   zlib stream of (filter byte 0 + RGBA row) for every scanline
    IEND

PFF2 (``grub-core/font/font.c``, big-endian throughout)::

    FILE   struct grub_font_info: magic "PFF2", family_size, style_size,
           pixels_per_em, ascent, descent, max_advance, max_width, flags,
           num_chars                       -> 10 x uint32 = 40 bytes
    NAME   family_size bytes, NUL terminated   ("Ephemeros")
    FAMI   style_size bytes, NUL terminated    ("Regular")
    CHIX   num_chars x struct char_index_entry (unicode, string_offset)
    DATA   per glyph: struct grub_glyph_info (dec_size, enc_size, width,
           height, xoffset, yoffset, device) followed by the 1bpp bitmap with
           every row padded to a 32-bit word.  ``string_offset`` is relative to
           the first byte of DATA, i.e. to the end of CHIX.

The raster typeface is a hand-authored 5x11 pixel grid (ASCII 32..126) scaled
by an integer factor, so ``terminal-font`` and the theme's ``font`` properties
resolve to something legible instead of GRUB's microscopic built-in fallback.
"""

from __future__ import annotations

import math
import shutil
import struct
import subprocess
import zlib
from pathlib import Path
from typing import Sequence

from .palettes import ThemePalette

__all__ = [
    "ASSET_NAMES",
    "FONT_FAMILY",
    "FONT_PTSZ",
    "FONT_STYLE",
    "GLYPHS",
    "PANEL_TILES",
    "PNG_SIGNATURE",
    "SELECT_TILES",
    "TILE_CHARS",
    "Canvas",
    "Painter",
    "build_pf2",
    "png_rgba_bytes",
    "render_grub_assets",
    "render_logo_png",
    "render_theme_txt",
    "render_wallpaper_png",
    "tiles_for",
    "write_pf2",
    "write_png_rgba",
]

PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"
PFF2_MAGIC = b"PFF2"
PFF2_FILE_HEADER = b"FILE\x00\x00\x00\x04PFF2"

#: The nine 9-slice suffixes GRUB expects in ``style = "name_*.png"``.
TILE_CHARS = ("nw", "n", "ne", "w", "c", "e", "sw", "s", "se")
PANEL_TILES = [f"panel_{suffix}.png" for suffix in TILE_CHARS]
SELECT_TILES = [f"select_{suffix}.png" for suffix in TILE_CHARS]

ASSET_NAMES = [
    "background.png",
    "logo.png",
    *PANEL_TILES,
    *SELECT_TILES,
    "ephemeros.pf2",
    "theme.txt",
]

RGB = tuple[int, int, int]

FONT_FAMILY = "Ephemeros"
FONT_STYLE = "Regular"
FONT_PTSZ = 22
FONT_SCALE = 2
FONT_ADVANCE_COLS = 6

#: 9-slice geometry: the corner tiles are ``TILE_C`` px, the stretchable middle
#: ``TILE_M`` px, so the reference card is ``(2 * TILE_C + TILE_M)`` square.
TILE_C = 12
TILE_M = 8
TILE_REF = TILE_C * 2 + TILE_M

WHITE: RGB = (255, 255, 255)
BLACK: RGB = (0, 0, 0)


def _mix(left: RGB, right: RGB, weight: float) -> RGB:
    """Blend two RGB triples, clamped to 0..1."""

    weight = 0.0 if weight < 0 else 1.0 if weight > 1 else weight
    return (
        round(left[0] + (right[0] - left[0]) * weight),
        round(left[1] + (right[1] - left[1]) * weight),
        round(left[2] + (right[2] - left[2]) * weight),
    )


# --------------------------------------------------------------------------
# png
# --------------------------------------------------------------------------


def _chunk(tag: bytes, data: bytes) -> bytes:
    crc = zlib.crc32(tag + data) & 0xFFFFFFFF
    return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", crc)


def png_rgba_bytes(width: int, height: int, rgba: bytes | bytearray) -> bytes:
    """Assemble an 8-bit RGBA PNG around a row-major ``rgba`` buffer."""

    if width <= 0 or height <= 0:
        raise ValueError(f"bad PNG size {width}x{height}")
    if len(rgba) != width * height * 4:
        raise ValueError(f"expected {width * height * 4} bytes, got {len(rgba)}")
    stride = width * 4
    raw = bytearray(stride * height + height)
    for row in range(height):
        offset = row * (stride + 1)
        raw[offset] = 0  # filter type: None
        raw[offset + 1 : offset + 1 + stride] = rgba[row * stride : (row + 1) * stride]
    header = struct.pack(">IIBBBBB", width, height, 8, 6, 0, 0, 0)
    return (
        PNG_SIGNATURE
        + _chunk(b"IHDR", header)
        + _chunk(b"IDAT", zlib.compress(bytes(raw), 9))
        + _chunk(b"IEND", b"")
    )


def write_png_rgba(path: Path, width: int, height: int, rgba: bytes | bytearray) -> Path:
    """Write *rgba* as a valid PNG at *path* and return the path."""

    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(png_rgba_bytes(width, height, bytes(rgba)))
    return path


# --------------------------------------------------------------------------
# canvas & painter
# --------------------------------------------------------------------------


class Canvas:
    """A straight-alpha RGBA8 raster with the primitives these assets need."""

    __slots__ = ("width", "height", "r", "g", "b", "a")

    def __init__(self, width: int, height: int, matte: RGB = BLACK, alpha: int = 0) -> None:
        self.width = width
        self.height = height
        count = width * height
        self.r = bytearray([matte[0]]) * count
        self.g = bytearray([matte[1]]) * count
        self.b = bytearray([matte[2]]) * count
        self.a = bytearray([alpha]) * count

    def set(self, x: int, y: int, rgb: RGB, alpha: int = 255) -> None:
        """Over-composite a single pixel."""

        if not 0 <= x < self.width or not 0 <= y < self.height or alpha <= 0:
            return
        index = y * self.width + x
        if alpha >= 255:
            self.r[index], self.g[index], self.b[index] = rgb
            self.a[index] = 255
            return
        ia = 255 - alpha
        self.r[index] = (self.r[index] * ia + rgb[0] * alpha) // 255
        self.g[index] = (self.g[index] * ia + rgb[1] * alpha) // 255
        self.b[index] = (self.b[index] * ia + rgb[2] * alpha) // 255
        self.a[index] = min(255, self.a[index] + (255 - self.a[index]) * alpha // 255)

    def span(self, x0: int, x1: int, y: int, rgb: RGB, alpha: int = 255) -> None:
        """Over-composite the half-open run ``[x0, x1)`` of row *y*."""

        if not 0 <= y < self.height or alpha <= 0:
            return
        lo = max(0, int(math.floor(x0)))
        hi = min(self.width, int(math.ceil(x1)))
        if hi <= lo:
            return
        start = y * self.width + lo
        stop = y * self.width + hi
        count = stop - start
        if alpha >= 255:
            self.r[start:stop] = bytes((rgb[0],)) * count
            self.g[start:stop] = bytes((rgb[1],)) * count
            self.b[start:stop] = bytes((rgb[2],)) * count
            self.a[start:stop] = bytes((255,)) * count
            return
        ia = 255 - alpha
        red, green, blue = rgb
        self.r[start:stop] = bytes(
            [(value * ia + red * alpha) // 255 for value in self.r[start:stop]]
        )
        self.g[start:stop] = bytes(
            [(value * ia + green * alpha) // 255 for value in self.g[start:stop]]
        )
        self.b[start:stop] = bytes(
            [(value * ia + blue * alpha) // 255 for value in self.b[start:stop]]
        )
        self.a[start:stop] = bytes(
            [min(255, value + (255 - value) * alpha // 255) for value in self.a[start:stop]]
        )

    def rect(self, x0: int, y0: int, x1: int, y1: int, rgb: RGB, alpha: int = 255) -> None:
        for y in range(int(y0), int(y1)):
            self.span(x0, x1, y, rgb, alpha)

    def vline(self, x: int, y0: int, y1: int, rgb: RGB, alpha: int = 255) -> None:
        for y in range(max(0, int(y0)), min(self.height, int(y1))):
            self.span(x, x + 1, y, rgb, alpha)

    def blit(self, source: Canvas, src_x: int, src_y: int, x0: int, y0: int, width: int, height: int) -> None:
        """Copy a sub-rectangle of *source* into this canvas (no blending)."""

        if width <= 0 or height <= 0:
            return
        if src_x < 0 or src_y < 0 or x0 < 0 or y0 < 0:
            raise ValueError("negative blit rectangle")
        if src_x + width > source.width or src_y + height > source.height:
            raise ValueError("blit rectangle leaves the source")
        if x0 + width > self.width or y0 + height > self.height:
            raise ValueError("blit rectangle leaves the destination")
        for row in range(height):
            origin = (src_y + row) * source.width + src_x
            target = (y0 + row) * self.width + x0
            stop = target + width
            self.r[target:stop] = source.r[origin : origin + width]
            self.g[target:stop] = source.g[origin : origin + width]
            self.b[target:stop] = source.b[origin : origin + width]
            self.a[target:stop] = source.a[origin : origin + width]

    def to_rgba(self) -> bytes:
        """Interleave the channels into the buffer :func:`write_png_rgba` wants."""

        data = bytearray(self.width * self.height * 4)
        data[0::4] = self.r
        data[1::4] = self.g
        data[2::4] = self.b
        data[3::4] = self.a
        return bytes(data)


class Painter:
    """Hard-edged drawing into a ``ss``-times supersampled canvas.

    :meth:`finish` box-averages it back down: that is all the antialiasing
    these assets need and it keeps the whole thing integer arithmetic.
    """

    __slots__ = ("ow", "oh", "ss", "canvas")

    def __init__(self, width: int, height: int, ss: int = 3, matte: RGB = BLACK) -> None:
        self.ow = width
        self.oh = height
        self.ss = ss
        self.canvas = Canvas(width * ss, height * ss, matte=matte, alpha=0)

    def rrect(
        self,
        x0: float,
        y0: float,
        x1: float,
        y1: float,
        radius: float,
        rgb: RGB,
        alpha: int = 255,
    ) -> None:
        """Rounded rectangle fill -- the 9-slice and card building block."""

        ss = self.ss
        radius = max(0.0, min(radius, (x1 - x0) / 2.0, (y1 - y0) / 2.0))
        first = max(0, int(math.floor(y0 * ss)))
        last = min(self.oh * ss, int(math.ceil(y1 * ss)))
        for sub in range(first, last):
            sy = (sub + 0.5) / ss
            inset = 0.0
            if sy < y0 + radius:
                dy = y0 + radius - sy
                inset = radius - math.sqrt(max(0.0, radius * radius - dy * dy))
            elif sy > y1 - radius:
                dy = sy - (y1 - radius)
                inset = radius - math.sqrt(max(0.0, radius * radius - dy * dy))
            self.canvas.span((x0 + inset) * ss, (x1 - inset) * ss, sub, rgb, alpha)

    def disc(
        self, cx: float, cy: float, rx: float, ry: float, rgb: RGB, alpha: int = 255
    ) -> None:
        ss = self.ss
        first = max(0, int(math.floor((cy - ry) * ss)))
        last = min(self.oh * ss, int(math.ceil((cy + ry) * ss)))
        for sub in range(first, last):
            sy = (sub + 0.5) / ss - cy
            norm = (sy / ry) ** 2
            if norm >= 1.0:
                continue
            half = rx * math.sqrt(1.0 - norm)
            self.canvas.span((cx - half) * ss, (cx + half) * ss, sub, rgb, alpha)

    def polygon(
        self, points: Sequence[tuple[float, float]], rgb: RGB, alpha: int = 255
    ) -> None:
        """Convex polygon fill by analytic scanline coverage."""

        ss = self.ss
        count = len(points)
        ys = [point[1] for point in points]
        first = max(0, int(math.floor(min(ys) * ss)))
        last = min(self.oh * ss, int(math.ceil(max(ys) * ss)))
        for sub in range(first, last):
            sy = (sub + 0.5) / ss
            crossings: list[float] = []
            for index in range(count):
                ax, ay = points[index]
                bx, by = points[(index + 1) % count]
                if (ay <= sy < by) or (by <= sy < ay):
                    crossings.append(ax + (sy - ay) * (bx - ax) / (by - ay))
            if len(crossings) < 2:
                continue
            crossings.sort()
            for left, right in zip(crossings[0::2], crossings[1::2]):
                self.canvas.span(left * ss, right * ss, sub, rgb, alpha)

    def stroke(
        self,
        p0: tuple[float, float],
        p1: tuple[float, float],
        thickness: float,
        rgb: RGB,
        alpha: int = 255,
    ) -> None:
        """A segment as a filled quad, so lines antialias like the rest."""

        dx = p1[0] - p0[0]
        dy = p1[1] - p0[1]
        length = math.hypot(dx, dy) or 1.0
        nx = -dy / length * thickness / 2.0
        ny = dx / length * thickness / 2.0
        self.polygon(
            [
                (p0[0] + nx, p0[1] + ny),
                (p1[0] + nx, p1[1] + ny),
                (p1[0] - nx, p1[1] - ny),
                (p0[0] - nx, p0[1] - ny),
            ],
            rgb,
            alpha,
        )

    def finish(self) -> Canvas:
        ss = self.ss
        source = self.canvas
        width = source.width
        samples = ss * ss
        out = Canvas(self.ow, self.oh, matte=BLACK, alpha=0)
        for row in range(self.oh):
            acc_r = [0] * self.ow
            acc_g = [0] * self.ow
            acc_b = [0] * self.ow
            acc_a = [0] * self.ow
            for sub in range(row * ss, (row + 1) * ss):
                base = sub * width
                for source_row, target in (
                    (source.r, acc_r),
                    (source.g, acc_g),
                    (source.b, acc_b),
                    (source.a, acc_a),
                ):
                    window = source_row[base : base + self.ow * ss]
                    for offset in range(ss):
                        segment = window[offset::ss]
                        target[:] = [total + value for total, value in zip(target, segment)]
            start = row * self.ow
            stop = start + self.ow
            out.r[start:stop] = bytes([min(255, value // samples) for value in acc_r])
            out.g[start:stop] = bytes([min(255, value // samples) for value in acc_g])
            out.b[start:stop] = bytes([min(255, value // samples) for value in acc_b])
            out.a[start:stop] = bytes([min(255, value // samples) for value in acc_a])
        return out


# --------------------------------------------------------------------------
# background & wallpaper
# --------------------------------------------------------------------------


def _stops(palette: ThemePalette) -> list[tuple[float, RGB]]:
    """The vertical ramp: lifted at the top, settled towards the surface tones."""

    bg = palette.rgb("bg")
    return [
        (0.00, _mix(bg, (0, 0, 0) if not palette.is_light else WHITE, 0.18)),
        (0.30, _mix(bg, palette.rgb("accent"), 0.055)),
        (0.58, _mix(bg, palette.rgb("secondary"), 0.05)),
        (0.82, _mix(bg, palette.rgb("surface"), 0.55)),
        (1.00, _mix(bg, palette.rgb("surface_alt"), 0.80)),
    ]


def _ramp_at(stops: list[tuple[float, RGB]], position: float) -> RGB:
    position = min(1.0, max(0.0, position))
    for index in range(len(stops) - 1):
        start, start_rgb = stops[index]
        stop, stop_rgb = stops[index + 1]
        if position <= stop:
            span = stop - start or 1.0
            return _mix(start_rgb, stop_rgb, (position - start) / span)
    return stops[-1][1]


def _soft_field(palette: ThemePalette, cw: int, ch: int) -> Canvas:
    """The smooth half of a scene: ramps, lateral hue shift, glows, vignette."""

    canvas = Canvas(cw, ch, matte=palette.rgb("bg"), alpha=255)
    stops = _stops(palette)
    accent = palette.rgb("accent")
    secondary = palette.rgb("secondary")
    ink = WHITE if palette.is_light else BLACK
    centres = (
        (0.18 * cw, 0.12 * ch, 0.70 * cw, _mix(accent, palette.rgb("surface"), 0.30), 0.26),
        (0.86 * cw, 0.34 * ch, 0.55 * cw, _mix(secondary, palette.rgb("surface"), 0.38), 0.20),
        (0.54 * cw, 1.05 * ch, 0.80 * cw, _mix(palette.rgb("border"), accent, 0.45), 0.15),
    )
    for y in range(ch):
        ny = y / max(1, ch - 1)
        base = _ramp_at(stops, ny)
        ribbon = 0.40 + 0.12 * math.sin(ny * 4.1 + 0.6)
        for x in range(cw):
            nx = x / max(1, cw - 1)
            red, green, blue = base
            left = max(0.0, 1.0 - nx / 0.55) ** 2
            right = max(0.0, (nx - 0.45) / 0.55) ** 2
            red += (accent[0] - red) * left * 0.070
            green += (accent[1] - green) * left * 0.062
            blue += (accent[2] - blue) * left * 0.050
            red += (secondary[0] - red) * right * 0.058
            green += (secondary[1] - green) * right * 0.050
            blue += (secondary[2] - blue) * right * 0.044
            band = abs(ny - ribbon)
            if band < 0.17:
                veil = (1.0 - band / 0.17) ** 2 * 0.10
                red += (accent[0] - red) * veil
                green += (accent[1] - green) * veil
                blue += (accent[2] - blue) * veil
            for gx, gy, gr, colour, strength in centres:
                dx = (x - gx) / gr
                dy = (y - gy) / (gr * 0.62)
                d2 = dx * dx + dy * dy
                if d2 < 1.0:
                    veil = (1.0 - d2) ** 2 * strength
                    red += (colour[0] - red) * veil
                    green += (colour[1] - green) * veil
                    blue += (colour[2] - blue) * veil
            vx = (nx - 0.5) * 2.0
            vy = (ny - 0.5) * 2.0
            depth = 0.20 * (vx * vx * 0.7 + vy * vy * 0.3)
            red += (ink[0] - red) * depth
            green += (ink[1] - green) * depth
            blue += (ink[2] - blue) * depth
            canvas.set(x, y, (min(255, int(red)), min(255, int(green)), min(255, int(blue))))
    return canvas


def _upscale(source: Canvas, width: int, height: int) -> Canvas:
    """Bilinear enlarge with a hash dither baked in so ramps do not band."""

    out = Canvas(width, height, matte=BLACK, alpha=255)
    sw, sh = source.width, source.height
    columns = [min(sw - 1, max(0, int((x + 0.5) * sw / width - 0.5))) for x in range(width)]
    keep = (out.r, out.g, out.b)
    sources = (source.r, source.g, source.b)
    for y in range(height):
        origin = (y + 0.5) * sh / height - 0.5
        y0 = min(sh - 1, max(0, int(origin)))
        y1 = min(sh - 1, y0 + 1)
        wy = min(256, max(0, int(round((origin - y0) * 256))))
        wiy = 256 - wy
        row = y * width
        jitter = (y * 7) & 3
        for channel, data in zip(keep, sources):
            base0 = y0 * sw
            base1 = y1 * sw
            channel[row : row + width] = bytes(
                [
                    min(255, max(0, ((data[base0 + column] * wiy + data[base1 + column] * wy) >> 8)
                                 + (((index * 13 + jitter) & 3) - 1)))
                    for index, column in enumerate(columns)
                ]
            )
        out.a[row : row + width] = bytes((255,)) * width
    return out


def _contour(
    canvas: Canvas,
    cx: float,
    cy: float,
    rx: float,
    ry: float,
    thickness: float,
    rgb: RGB,
    alpha: int,
    wobble: float = 0.0,
    phase: float = 0.0,
) -> None:
    """A closed elliptical contour, painted straight into *canvas*."""

    if rx <= thickness or ry <= thickness or alpha <= 0:
        return
    inner_x = rx - thickness
    inner_y = ry - thickness
    first = max(0, int(cy - ry))
    last = min(canvas.height - 1, int(cy + ry) + 1)
    for y in range(first, last + 1):
        for offset in (0.25, 0.75):
            sy = y + offset - cy
            norm = (sy / ry) ** 2
            if norm >= 1.0:
                continue
            half_out = rx * math.sqrt(1.0 - norm)
            half_in = inner_x * math.sqrt(max(0.0, 1.0 - (sy / inner_y) ** 2))
            bend = wobble * math.sin(3.0 * math.atan2(sy, half_out + 1e-9) + phase)
            canvas.span(cx - half_out + bend, cx - half_in + bend, y, rgb, alpha)
            canvas.span(cx + half_in + bend, cx + half_out + bend, y, rgb, alpha)


def _render_scene(palette: ThemePalette, width: int, height: int, *, wallpaper: bool) -> Canvas:
    """Smooth field plus the crisp geometric overlay (grid, contours, rule)."""

    canvas = _upscale(
        _soft_field(palette, max(80, width // 8), max(48, height // 8)), width, height
    )
    accent = palette.rgb("accent")
    secondary = palette.rgb("secondary")
    foreground = palette.rgb("fg")
    grid_tone = _mix(palette.rgb("border"), foreground, 0.12)

    grid = max(28, height // 14)
    for x in range(grid, width, grid):
        canvas.vline(x, 0, height, grid_tone, 10 if palette.is_light else 14)
    for y in range(grid, height, grid):
        canvas.span(0, width, y, grid_tone, 6 if palette.is_light else 9)

    rings = 12 if wallpaper else 9
    focus_a = (0.17 * width, 0.28 * height)
    focus_b = (0.85 * width, 0.74 * height)
    for index in range(rings):
        ratio = index / max(1, rings - 1)
        radius = (0.08 + 1.05 * ratio) * height * (1.18 if wallpaper else 0.96)
        strength = int((24 - 15 * ratio) * (0.85 if palette.is_light else 1.0))
        _contour(
            canvas,
            focus_a[0],
            focus_a[1],
            radius * 1.36,
            radius,
            1.6,
            _mix(accent, foreground, 0.10),
            strength,
            wobble=radius * 0.045,
            phase=ratio * 2.2,
        )
        _contour(
            canvas,
            focus_b[0],
            focus_b[1],
            radius * 0.94,
            radius * 1.44,
            1.4,
            _mix(secondary, foreground, 0.08),
            max(5, strength - 7),
            wobble=radius * 0.038,
            phase=ratio * 1.7 + 1.1,
        )

    horizon = int(height * (0.68 if wallpaper else 0.635))
    rule = _mix(accent, foreground, 0.15)
    canvas.span(int(width * 0.04), int(width * 0.96), horizon, rule, 30)
    canvas.span(int(width * 0.04), int(width * 0.96), horizon + 1, palette.rgb("bg"), 24)
    tick = max(24, width // 60)
    for x in range(int(width * 0.04), int(width * 0.96), tick):
        canvas.vline(x, horizon - 4, horizon - 1, rule, 22)
    return canvas


# --------------------------------------------------------------------------
# logo
# --------------------------------------------------------------------------


def _render_logo(palette: ThemePalette, width: int = 320, height: int = 150) -> Canvas:
    """The Arch Ephemeros mark: a faceted prism above layered snapshot strata."""

    accent = palette.rgb("accent")
    secondary = palette.rgb("secondary")
    foreground = palette.rgb("fg")
    centre = width / 2.0
    painter = Painter(width, height, ss=3, matte=palette.rgb("bg"))

    painter.disc(centre, height * 0.50, height * 0.62, height * 0.46, accent, 22)
    painter.disc(centre, height * 0.50, height * 0.36, height * 0.28, _mix(accent, foreground, 0.3), 26)

    apex = (centre, height * 0.07)
    left = (centre - height * 0.46, height * 0.70)
    right = (centre + height * 0.46, height * 0.70)
    inner_left = (centre - height * 0.11, height * 0.70)
    inner_right = (centre + height * 0.11, height * 0.70)

    painter.polygon([apex, right, left], _mix(accent, palette.rgb("bg"), 0.55), 240)
    painter.polygon([apex, inner_left, left], _mix(accent, foreground, 0.30), 245)
    painter.polygon([apex, right, inner_right], _mix(accent, secondary, 0.40), 245)
    painter.polygon([apex, inner_right, inner_left], _mix(accent, foreground, 0.62), 250)
    painter.stroke(apex, (centre, height * 0.70), 1.5, _mix(foreground, accent, 0.35), 130)
    painter.stroke(left, right, 1.5, _mix(secondary, foreground, 0.20), 150)

    # snapshot strata: three slabs, widest first, fading downwards
    for index in range(3):
        row = height * 0.70 + 10 + index * 8
        half = height * (0.44 - index * 0.11)
        colour = accent if index == 0 else _mix(secondary, foreground, 0.12 * index)
        alpha = 165 - index * 38
        painter.rrect(centre - half, row, centre + half, row + 3.0, 1.5, colour, alpha)
        painter.rrect(centre - half * 0.42, row + 3.4, centre + half * 0.42, row + 4.6, 1.2, colour, alpha // 3)
    return painter.finish()


def render_logo_png(dest: Path, palette: ThemePalette, *, width: int = 320, height: int = 150) -> Path:
    """Write just the prism mark (handy for SDDM and the GUI's about box)."""

    return write_png_rgba(dest, width, height, _render_logo(palette, width, height).to_rgba())


# --------------------------------------------------------------------------
# 9-slice tiles
# --------------------------------------------------------------------------


def tiles_for(palette: ThemePalette, kind: str = "panel") -> dict[str, Canvas]:
    """The nine tiles of one pixmap style, keyed by ``nw`` ... ``se``."""

    if kind not in ("panel", "select"):
        raise ValueError(f"unknown tile kind {kind!r}")
    size = TILE_REF
    accent = palette.rgb("accent")
    foreground = palette.rgb("fg")
    if kind == "panel":
        border = _mix(palette.rgb("border"), accent, 0.30)
        top = _mix(palette.rgb("surface"), palette.rgb("bg"), 0.30)
        bottom = _mix(palette.rgb("surface_alt"), palette.rgb("bg"), 0.10)
        highlight = _mix(foreground, palette.rgb("surface"), 0.55)
        radius = TILE_C - 2.0
    else:
        border = _mix(accent, foreground, 0.42)
        top = _mix(accent, WHITE, 0.20)
        bottom = _mix(accent, palette.rgb("bg"), 0.26)
        highlight = _mix(accent, WHITE, 0.62)
        radius = TILE_C - 1.0

    painter = Painter(size, size, ss=4, matte=palette.rgb("bg"))
    if kind == "select":
        painter.rrect(-2.0, 0.0, size + 2.0, size, radius + 2.0, _mix(accent, foreground, 0.25), 70)
    painter.rrect(0.0, 0.0, size, size, radius, border, 255)
    for row in range(1, size - 1):
        weight = (row - 1) / max(1, size - 3)
        painter.rrect(
            1.0,
            float(row),
            float(size - 1),
            float(row + 1),
            max(0.0, radius - 1.0) if row in (1, size - 2) else 0.0,
            _mix(top, bottom, weight),
            255,
        )
    painter.rrect(radius, 1.0, size - radius, 2.0, 0.0, highlight, 150)
    painter.rrect(radius, size - 2.0, size - radius, size - 1.0, 0.0,
                  _mix(palette.rgb("bg"), border, 0.35), 190)
    card = painter.finish()

    edges = (0, TILE_C, TILE_C + TILE_M, size)
    tiles: dict[str, Canvas] = {}
    for vertical, north_south in enumerate(("n", "", "s")):
        for horizontal, west_east in enumerate(("w", "", "e")):
            suffix = (north_south + west_east) or "c"
            tiles[suffix] = _slice(card, edges, vertical, horizontal)
    return tiles


def _slice(card: Canvas, edges: tuple[int, ...], vertical: int, horizontal: int) -> Canvas:
    x0, x1 = edges[horizontal], edges[horizontal + 1]
    y0, y1 = edges[vertical], edges[vertical + 1]
    tile = Canvas(x1 - x0, y1 - y0, matte=BLACK, alpha=0)
    tile.blit(card, x0, y0, 0, 0, x1 - x0, y1 - y0)
    return tile


# --------------------------------------------------------------------------
# the raster typeface: 5 px x 11 rows, rows 0..6 above the baseline
# --------------------------------------------------------------------------

_ROWS = 11
_BASELINE = 7
_WIDTH = 5

GLYPHS: dict[str, str] = {
    " ": "...../...../...../...../...../...../...../...../...../...../.....",
    "!": "..#../..#../..#../..#../..#../...../..#../...../...../...../.....",
    '"': ".#.#./.#.#./...../...../...../...../...../...../...../...../.....",
    "#": ".#.#./#####/.#.#./.#.#./#####/.#.#./...../...../...../...../.....",
    "$": "..#../.####/#.#../.###./..#.#/####./..#../...../...../...../.....",
    "%": "##..#/##.#./..#../.#.##/#..##/...../...../...../...../...../.....",
    "&": ".##../#..#./#.#../..#../#.#.#/#..#./.##.#/...../...../...../.....",
    "'": "..#../..#../...../...../...../...../...../...../...../...../.....",
    "(": "...#./..#../.#.../.#.../.#.../..#../...#./...../...../...../.....",
    ")": ".#.../..#../...#./...#./...#./..#../.#.../...../...../...../.....",
    "*": "...../..#../#.#.#/.###./#.#.#/..#../...../...../...../...../.....",
    "+": "...../..#../..#../#####/..#../..#../...../...../...../...../.....",
    ",": "...../...../...../...../...../...../..##./..#../...../...../.....",
    "-": "...../...../...../#####/...../...../...../...../...../...../.....",
    ".": "...../...../...../...../...../...../..##./...../...../...../.....",
    "/": "....#/....#/...#./..#../.#.../#..../#..../...../...../...../.....",
    "0": ".###./#...#/#..##/#.#.#/##..#/#...#/.###./...../...../...../.....",
    "1": "..#../.##../..#../..#../..#../..#../#####/...../...../...../.....",
    "2": ".###./#...#/....#/...#./..#../.#.../#####/...../...../...../.....",
    "3": "####./....#/....#/.###./....#/....#/####./...../...../...../.....",
    "4": "...#./..##./.#.#./##..#/#####/...#./...#./...../...../...../.....",
    "5": "#####/#..../#..../####./....#/....#/####./...../...../...../.....",
    "6": "...#./..#../.#.../#..../####./#...#/.###./...../...../...../.....",
    "7": "#####/....#/...#./..#../.#.../.#.../.#.../...../...../...../.....",
    "8": ".###./#...#/#...#/.###./#...#/#...#/.###./...../...../...../.....",
    "9": ".###./#...#/#...#/.####/....#/...#./..##./...../...../...../.....",
    ":": "...../...../..##./...../...../...../..##./...../...../...../.....",
    ";": "...../...../..##./...../...../...../..##./..#../...../...../.....",
    "<": "...#./..#../.#.../#..../.#.../..#../...#./...../...../...../.....",
    "=": "...../...../...../#####/...../#####/...../...../...../...../.....",
    ">": ".#.../..#../...#./....#/...#./..#../.#.../...../...../...../.....",
    "?": ".###./#...#/#...#/..##./..#../...../..#../...../...../...../.....",
    "@": ".###./#...#/#.###/#.###/#.#.#/#..##/.###./...../...../...../.....",
    "A": ".###./#...#/#...#/#####/#...#/#...#/#...#/...../...../...../.....",
    "B": "####./#...#/#...#/####./#...#/#...#/####./...../...../...../.....",
    "C": ".###./#...#/#..../#..../#..../#...#/.###./...../...../...../.....",
    "D": "####./#...#/#...#/#...#/#...#/#...#/####./...../...../...../.....",
    "E": "#####/#..../#..../####./#..../#..../#####/...../...../...../.....",
    "F": "#####/#..../#..../####./#..../#..../#..../...../...../...../.....",
    "G": ".###./#...#/#..../#.###/#...#/#...#/.###./...../...../...../.....",
    "H": "#...#/#...#/#...#/#####/#...#/#...#/#...#/...../...../...../.....",
    "I": "#####/..#../..#../..#../..#../..#../#####/...../...../...../.....",
    "J": "..###/....#/....#/....#/....#/#...#/.###./...../...../...../.....",
    "K": "#...#/#..#./#.#../##.../#.#../#..#./#...#/...../...../...../.....",
    "L": "#..../#..../#..../#..../#..../#..../#####/...../...../...../.....",
    "M": "#...#/##.##/#.#.#/#.#.#/#...#/#...#/#...#/...../...../...../.....",
    "N": "#...#/##..#/##..#/#.#.#/#..##/#..##/#...#/...../...../...../.....",
    "O": ".###./#...#/#...#/#...#/#...#/#...#/.###./...../...../...../.....",
    "P": "####./#...#/#...#/####./#..../#..../#..../...../...../...../.....",
    "Q": ".###./#...#/#...#/#...#/#.#.#/#..#./.##.#/...../...../...../.....",
    "R": "####./#...#/#...#/####./#.#../#..#./#...#/...../...../...../.....",
    "S": ".####/#..../#..../.###./....#/....#/####./...../...../...../.....",
    "T": "#####/..#../..#../..#../..#../..#../..#../...../...../...../.....",
    "U": "#...#/#...#/#...#/#...#/#...#/#...#/.###./...../...../...../.....",
    "V": "#...#/#...#/#...#/#...#/#...#/.#.#./..#../...../...../...../.....",
    "W": "#...#/#...#/#...#/#.#.#/#.#.#/##.##/#...#/...../...../...../.....",
    "X": "#...#/#...#/.#.#./..#../.#.#./#...#/#...#/...../...../...../.....",
    "Y": "#...#/#...#/.#.#./..#../..#../..#../..#../...../...../...../.....",
    "Z": "#####/....#/...#./..#../.#.../#..../#####/...../...../...../.....",
    "[": "..###/..#../..#../..#../..#../..#../..###/...../...../...../.....",
    "\\": "#..../#..../.#.../..#../...#./....#/....#/...../...../...../.....",
    "]": "###../..#../..#../..#../..#../..#../###../...../...../...../.....",
    "^": "..#../.#.#./#...#/...../...../...../...../...../...../...../.....",
    "_": "...../...../...../...../...../...../...../#####/...../...../.....",
    "`": ".#.../..#../...../...../...../...../...../...../...../...../.....",
    "a": "...../...../.###./....#/.####/#...#/.####/...../...../...../.....",
    "b": "#..../#..../#..../####./#...#/#...#/####./...../...../...../.....",
    "c": "...../...../.###./#..../#..../#...#/.###./...../...../...../.....",
    "d": "....#/....#/....#/.####/#...#/#...#/.####/...../...../...../.....",
    "e": "...../...../.###./#...#/#####/#..../.###./...../...../...../.....",
    "f": "..##./.#.../####./.#.../.#.../.#.../.#.../...../...../...../.....",
    "g": "...../...../.####/#...#/#...#/.####/....#/.###./#...#/.###./.....",
    "h": "#..../#..../#..../####./#...#/#...#/#...#/...../...../...../.....",
    "i": "..#../...../##.../..#../..#../..#../.###./...../...../...../.....",
    "j": "....#/...../...##/....#/....#/....#/....#/#...#/.###./...../.....",
    "k": "#..../#..../#.#../##.../#.#../#..#./#...#/...../...../...../.....",
    "l": "##.../..#../..#../..#../..#../..#../.###./...../...../...../.....",
    "m": "...../...../#####/#.#.#/#.#.#/#.#.#/#...#/...../...../...../.....",
    "n": "...../...../####./#...#/#...#/#...#/#...#/...../...../...../.....",
    "o": "...../...../.###./#...#/#...#/#...#/.###./...../...../...../.....",
    "p": "...../...../####./#...#/#...#/####./#..../#..../#..../...../.....",
    "q": "...../...../.####/#...#/#...#/.####/....#/....#/....#/...../.....",
    "r": "...../...../#.##./##.../#..../#..../#..../...../...../...../.....",
    "s": "...../...../.####/#..../.###./....#/####./...../...../...../.....",
    "t": ".#.../.#.../####./.#.../.#.../..##./...#./...../...../...../.....",
    "u": "...../...../#...#/#...#/#...#/#...#/.####/...../...../...../.....",
    "v": "...../...../#...#/#...#/#...#/.#.#./..#../...../...../...../.....",
    "w": "...../...../#...#/#...#/#.#.#/#.#.#/.#.#./...../...../...../.....",
    "x": "...../...../#...#/.#.#./..#../.#.#./#...#/...../...../...../.....",
    "y": "...../...../#...#/#...#/#...#/.####/....#/.###./#...#/.###./.....",
    "z": "...../...../#####/...#./..#../.#.../#####/...../...../...../.....",
    "{": "...##/..#../..#../.##../..#../..#../...##/...../...../...../.....",
    "|": "..#../..#../..#../..#../..#../..#../..#../..#../...../...../.....",
    "}": "##.../..#../..#../..##./..#../..#../##.../...../...../...../.....",
    "~": "...../...../.#..#/#.#.#/#..#./...../...../...../...../...../.....",
    "\x7f": "...../...../...../...../...../...../...../...../...../...../.....",
}


def _split_glyph(char: str) -> list[int]:
    """Row bitmasks (MSB = leftmost) of one 5x11 glyph definition."""

    pattern = GLYPHS.get(char)
    if pattern is None:
        return _split_glyph("?") if char != "?" else [0] * _ROWS
    rows = pattern.split("/")
    if len(rows) != _ROWS:
        raise ValueError(f"glyph {char!r} declares {len(rows)} rows, need {_ROWS}")
    masks = []
    for row in rows:
        if len(row) != _WIDTH:
            raise ValueError(f"glyph {char!r} row {row!r} is not {_WIDTH} px wide")
        if set(row) - {".", "#"}:
            raise ValueError(f"glyph {char!r} row {row!r} has unknown pixels")
        masks.append(int("".join("1" if bit == "#" else "0" for bit in row), 2))
    return masks


def _raster_glyph(char: str, scale: int) -> tuple[int, int, int, int, list[int]]:
    """Scaled glyph as ``(width, height, xoffset, yoffset, row_words)``."""

    masks = _split_glyph(char)
    ink = [index for index, row in enumerate(masks) if row]
    if not ink:
        return 0, 0, 0, 0, []
    top, bottom = ink[0], ink[-1]
    columns = [bit for mask in masks for bit in range(_WIDTH) if mask & (1 << (_WIDTH - 1 - bit))]
    left, right = min(columns), max(columns)
    width = (right - left + 1) * scale
    height = (bottom - top + 1) * scale
    xoffset = left * scale + max(1, scale // 2)
    yoffset = (_BASELINE - top) * scale
    rows: list[int] = []
    for index in range(top, bottom + 1):
        line = 0
        for column in range(left, right + 1):
            bit = 1 if masks[index] & (1 << (_WIDTH - 1 - column)) else 0
            for _ in range(scale):
                line = (line << 1) | bit
        for _ in range(scale):
            rows.append(line)
    return width, height, xoffset, (_BASELINE - bottom) * scale, rows


def _pff2_section(tag: bytes, payload: bytes) -> bytes:
    """Encode a 4-byte ASCII section tag + big-endian uint32 length + payload."""

    return tag + struct.pack(">I", len(payload)) + payload


def build_pf2(
    *,
    family: str = FONT_FAMILY,
    style: str = FONT_STYLE,
    pixels_per_em: int = FONT_PTSZ,
    scale: int = FONT_SCALE,
    chars: Sequence[int] = tuple(range(32, 127)),
) -> bytes:
    """Serialise the scaled ASCII grid as a GNU GRUB2 tagged-section PFF2 font."""

    name_str = f"{family} {style} {pixels_per_em}"
    advance = FONT_ADVANCE_COLS * scale
    ascent = _BASELINE * scale
    descent = max(1, (_ROWS - _BASELINE - 1) * scale)
    glyphs: list[tuple[int, int, int, int, int, bytes]] = []
    max_w = 0
    max_h = 0
    for code in sorted(chars):
        width, height, xoffset, yoffset, rows = _raster_glyph(chr(code), scale)
        max_w = max(max_w, width)
        max_h = max(max_h, height)
        total_bits = width * height
        bitmap = bytearray((total_bits + 7) // 8)
        bit_pos = 0
        for line in rows:
            for bit in range(width):
                if line & (1 << (width - 1 - bit)):
                    bitmap[bit_pos // 8] |= 0x80 >> (bit_pos % 8)
                bit_pos += 1
        glyphs.append((code, width, height, xoffset, yoffset, bytes(bitmap)))

    preamble = b"".join(
        [
            _pff2_section(b"FILE", PFF2_MAGIC),
            _pff2_section(b"NAME", name_str.encode("ascii") + b"\x00"),
            _pff2_section(b"FAMI", family.encode("ascii") + b"\x00"),
            _pff2_section(b"WEIG", b"normal\x00"),
            _pff2_section(b"SLAN", style.lower().encode("ascii") + b"\x00"),
            _pff2_section(b"PTSZ", struct.pack(">H", pixels_per_em)),
            _pff2_section(b"MAXW", struct.pack(">H", max_w or advance)),
            _pff2_section(b"MAXH", struct.pack(">H", max_h or ascent + descent)),
            _pff2_section(b"ASCE", struct.pack(">H", ascent)),
            _pff2_section(b"DESC", struct.pack(">H", descent)),
        ]
    )
    chix_len = len(glyphs) * 9
    data_header = b"DATA" + struct.pack(">I", 0xFFFFFFFF)
    data_start = len(preamble) + 8 + chix_len + len(data_header)

    chix_entries = bytearray()
    body = bytearray()
    for code, width, height, xoffset, yoffset, bitmap in glyphs:
        abs_offset = data_start + len(body)
        chix_entries += struct.pack(">IBI", code, 0, abs_offset)
        body += struct.pack(">HHhhh", width, height, xoffset, yoffset, advance)
        body += bitmap

    chix_sec = _pff2_section(b"CHIX", bytes(chix_entries))
    if not preamble.startswith(PFF2_FILE_HEADER) or not body:
        raise AssertionError("PFF2 build failure: missing FILE section or empty DATA")
    return preamble + chix_sec + data_header + bytes(body)


def _external_pf2(path: Path, size: int) -> bool:
    """Use ``grub-mkfont`` when it exists and produced a PFF2 file."""

    mkfont = shutil.which("grub-mkfont")
    if not mkfont:
        return False
    candidates = [
        "/usr/share/fonts/TTF/DejaVuSansMono.ttf",
        "/usr/share/fonts/truetype/dejavu/DejaVuSansMono.ttf",
        "/usr/share/fonts/dejavu/DejaVuSansMono.ttf",
    ]
    root = Path("/usr/share/fonts")
    if root.is_dir():
        candidates += sorted(str(found) for found in root.rglob("*.ttf"))[:4]
    for candidate in dict.fromkeys(candidates):
        if not Path(candidate).is_file():
            continue
        try:
            subprocess.run(
                [mkfont, "-o", str(path), f"--size={size}", "--name", FONT_FAMILY, candidate],
                check=True,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=90,
            )
        except (OSError, subprocess.SubprocessError):
            continue
        if path.is_file() and path.read_bytes()[:12] == PFF2_FILE_HEADER and path.stat().st_size > 256:
            return True
    return False


def write_pf2(path: Path, *, size: int = FONT_PTSZ, prefer_external: bool = True) -> Path:
    """Write ``ephemeros.pf2``: ``grub-mkfont`` when available, stdlib raster else."""

    path.parent.mkdir(parents=True, exist_ok=True)
    if prefer_external and _external_pf2(path, size):
        return path
    path.write_bytes(build_pf2(pixels_per_em=size))
    return path


# --------------------------------------------------------------------------
# theme.txt
# --------------------------------------------------------------------------


def render_theme_txt(palette: ThemePalette, *, width: int = 1280, height: int = 720) -> str:
    """A strictly valid GNU GRUB2 gfxmenu theme.  Never emits a semicolon."""

    shade = palette.shift("bg", -0.35 if not palette.is_light else 0.10)
    return f"""\
# Ephemeros GRUB gfxmenu theme - {palette.palette_id}
# Generated by scripts/render_grub_assets.py (ephemeros.grub_assets).
# Every asset sits next to this file. Install ephemeros.pf2 into
# ($prefix)/fonts as well when the font name must resolve before the theme
# directory is readable.

title-text: ""
title-color: "{palette.fg}"
title-font: "{FONT_FAMILY} {FONT_STYLE} {FONT_PTSZ}"
message-color: "{palette.muted}"
message-bg-color: "{palette.surface}"
terminal-font: "{FONT_FAMILY} {FONT_STYLE} {FONT_PTSZ}"
terminal-box: "panel_*.png"
terminal-left: "8%"
terminal-top: "12%"
terminal-width: "84%"
terminal-height: "76%"
terminal-border: "0"
desktop-image: "background.png"
desktop-color: "{palette.bg}"

+ hbox {{
    left = 0%
    top = 4%
    width = 100%
    height = {int(height * 0.17)}

    + image {{
        file = "logo.png"
        top = 0
        left = 0%
        width = 100%
        height = 100%
    }}
}}

+ boot_menu {{
    left = 12%
    top = 27%
    width = 76%
    height = 50%
    item_font = "{FONT_FAMILY} {FONT_STYLE} {FONT_PTSZ}"
    item_color = "{palette.fg}"
    selected_item_font = "{FONT_FAMILY} {FONT_STYLE} {FONT_PTSZ}"
    selected_item_color = "{palette.selected_fg}"
    item_pixmap_style = "panel_*.png"
    selected_item_pixmap_style = "select_*.png"
    icon_height = 32
    item_icon_space = 12
    item_height = {int(height * 0.085)}
    item_padding = {int(height * 0.021)}
    item_spacing = {int(height * 0.017)}
}}

+ hbox {{
    left = 12%
    top = 80%
    width = 76%
    height = {int(height * 0.08)}

    + progress_bar {{
        id = "__timeout__"
        left = 0%
        top = 0
        width = 100%
        height = 8
        show_text = true
        bar_color = "{palette.accent}"
        fg_color = "{palette.accent}"
        bg_color = "{shade}"
        border_color = "{palette.border}"
        text_color = "{palette.fg}"
        text = "@TIMEOUT_NOTIFICATION_LONG@"
        font = "{FONT_FAMILY} {FONT_STYLE} {FONT_PTSZ}"
    }}
}}

+ vbox {{
    left = 12%
    top = 91%
    width = 76%
    height = {int(height * 0.06)}

    + label {{
        text = "Arch Ephemeros - immutable snapshots"
        font = "{FONT_FAMILY} {FONT_STYLE} {FONT_PTSZ}"
        color = "{palette.muted}"
        align = "center"
    }}
}}
"""


# --------------------------------------------------------------------------
# entry points
# --------------------------------------------------------------------------


def render_grub_assets(
    theme_dir: Path,
    palette: ThemePalette,
    *,
    width: int = 1280,
    height: int = 720,
    logo_width: int = 320,
    logo_height: int = 150,
    font_size: int = FONT_PTSZ,
    with_theme: bool = True,
    prefer_external_font: bool = True,
) -> list[Path]:
    """Write every bespoke asset of one GRUB theme into *theme_dir*."""

    theme_dir.mkdir(parents=True, exist_ok=True)
    written: list[Path] = []

    background = _render_scene(palette, width, height, wallpaper=False)
    written.append(write_png_rgba(theme_dir / "background.png", width, height, background.to_rgba()))

    logo = _render_logo(palette, logo_width, logo_height)
    written.append(write_png_rgba(theme_dir / "logo.png", logo_width, logo_height, logo.to_rgba()))

    for kind, names in (("panel", PANEL_TILES), ("select", SELECT_TILES)):
        tiles = tiles_for(palette, kind)
        for name in names:
            tile = tiles[name[len(kind) + 1 : -4]]
            written.append(
                write_png_rgba(theme_dir / name, tile.width, tile.height, tile.to_rgba())
            )

    written.append(write_pf2(theme_dir / "ephemeros.pf2", size=font_size,
                             prefer_external=prefer_external_font))
    if with_theme:
        theme_txt = theme_dir / "theme.txt"
        theme_txt.write_text(render_theme_txt(palette, width=width, height=height), "utf-8")
        written.append(theme_txt)
    return written


def render_wallpaper_png(
    dest: Path, palette: ThemePalette, *, width: int = 1920, height: int = 1080
) -> Path:
    """Offline desktop / SDDM wallpaper for *palette* (no network fetches)."""

    scene = _render_scene(palette, width, height, wallpaper=True)
    return write_png_rgba(dest, width, height, scene.to_rgba())

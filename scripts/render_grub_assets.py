#!/usr/bin/env python3
"""Regenerate the bespoke GRUB theme assets (pure stdlib, no Pillow).

    python3 scripts/render_grub_assets.py                 # nordic-frost -> system/grub/themes/ephemeros-unified
    python3 scripts/render_grub_assets.py --palette terracotta-warm --out /tmp/grub
    python3 scripts/render_grub_assets.py --check         # render to a temp dir and verify

``--all-palettes`` writes one theme directory per palette, which is what the
ISO build uses when the presets are allowed to drive the boot menu colours.
"""

from __future__ import annotations

import argparse
import struct
import sys
import tempfile
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "src"))

from ephemeros.grub_assets import (  # noqa: E402
    PANEL_TILES,
    PNG_SIGNATURE,
    SELECT_TILES,
    render_grub_assets,
    render_theme_txt,
    render_wallpaper_png,
)
from ephemeros.palettes import THEME_PALETTES, get_palette, list_palettes  # noqa: E402

DEFAULT_THEME_DIR = REPO_ROOT / "system" / "grub" / "themes" / "ephemeros-unified"
EXPECTED_PNGS = ["background.png", "logo.png", *PANEL_TILES, *SELECT_TILES]


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument(
        "--palette",
        default="nordic-frost",
        choices=sorted(THEME_PALETTES),
        help="palette id (default: nordic-frost)",
    )
    parser.add_argument(
        "--out",
        type=Path,
        default=None,
        help=f"theme directory to write (default: {DEFAULT_THEME_DIR})",
    )
    parser.add_argument("--width", type=int, default=1280, help="background width")
    parser.add_argument("--height", type=int, default=720, help="background height")
    parser.add_argument(
        "--wallpaper",
        type=Path,
        default=None,
        help="also render a desktop/SDDM wallpaper PNG at this path",
    )
    parser.add_argument(
        "--all-palettes",
        action="store_true",
        help="write <out>/<palette-id>/ for every palette instead of one theme",
    )
    parser.add_argument(
        "--check",
        action="store_true",
        help="render into a temp dir and verify every asset, write nothing",
    )
    parser.add_argument("--quiet", action="store_true", help="do not list written files")
    return parser.parse_args(argv)


def verify(directory: Path, *, label: str = "") -> list[str]:
    """Return a list of problems with the rendered theme in *directory*."""

    problems: list[str] = []
    prefix = f"{label}: " if label else ""
    for name in EXPECTED_PNGS:
        path = directory / name
        if not path.is_file():
            problems.append(f"{prefix}missing {name}")
            continue
        blob = path.read_bytes()
        if not blob.startswith(PNG_SIGNATURE):
            problems.append(f"{prefix}{name} is not a PNG")
            continue
        if b"IEND" not in blob[-32:]:
            problems.append(f"{prefix}{name} has no IEND chunk")
        try:
            width, height, depth, colour = struct.unpack(">IIBB", blob[16 : 16 + 10][:10])
        except struct.error:
            problems.append(f"{prefix}{name} has an unreadable IHDR")
            continue
        if width == 0 or height == 0 or depth != 8 or colour != 6:
            problems.append(f"{prefix}{name} is not 8-bit RGBA (IHDR {width}x{height})")
    font = directory / "ephemeros.pf2"
    if not font.is_file():
        problems.append(f"{prefix}missing ephemeros.pf2")
    else:
        blob = font.read_bytes()
        if not blob.startswith(b"PFF2"):
            problems.append(f"{prefix}ephemeros.pf2 has no PFF2 magic")
        if len(blob) < 512:
            problems.append(f"{prefix}ephemeros.pf2 is only {len(blob)} bytes")
        else:
            info = struct.unpack(">10I", blob[:40])
            chars = info[9]
            if chars < 90:
                problems.append(f"{prefix}ephemeros.pf2 carries {chars} glyphs")
            index_at = 40 + info[1] + info[2]
            first = struct.unpack(">2I", blob[index_at : index_at + 8])
            if first[0] != 32 or first[1] != 0:
                problems.append(f"{prefix}ephemeros.pf2 CHIX does not start at U+0020")
    theme_txt = directory / "theme.txt"
    if not theme_txt.is_file():
        problems.append(f"{prefix}missing theme.txt")
    else:
        text = theme_txt.read_text(encoding="utf-8")
        if ";" in text:
            problems.append(f"{prefix}theme.txt contains ';'")
        if text.count("{") != text.count("}"):
            problems.append(f"{prefix}theme.txt has unbalanced braces")
        for directive in ("desktop-image", "boot_menu", "panel_*.png", "select_*.png",
                          "logo.png", "background.png", "ephemeros.pf2"):
            if directive not in text:
                problems.append(f"{prefix}theme.txt never mentions {directive}")
    return problems


def write_theme(directory: Path, palette_id: str, args: argparse.Namespace) -> list[Path]:
    palette = get_palette(palette_id)
    written = render_grub_assets(
        directory, palette, width=args.width, height=args.height, prefer_external_font=False
    )
    if not any(path.name == "theme.txt" for path in written):  # pragma: no cover - defensive
        directory.joinpath("theme.txt").write_text(
            render_theme_txt(palette, width=args.width, height=args.height), "utf-8"
        )
    return written


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)

    if args.check:
        problems: list[str] = []
        with tempfile.TemporaryDirectory(prefix="ephemeros-grub-") as tmp:
            root = Path(tmp)
            for palette in list_palettes():
                directory = root / palette.palette_id
                write_theme(directory, palette.palette_id, args)
                problems += verify(directory, label=palette.palette_id)
        if problems:
            print("check FAILED:", file=sys.stderr)
            for problem in problems:
                print(f"  - {problem}", file=sys.stderr)
            return 1
        print(f"check OK: {len(THEME_PALETTES)} palettes, {len(EXPECTED_PNGS) + 2} assets each")
        return 0

    targets: list[tuple[Path, str]]
    if args.all_palettes:
        base = args.out or DEFAULT_THEME_DIR.parent
        targets = [(base / palette.palette_id, palette.palette_id) for palette in list_palettes()]
    else:
        targets = [(args.out or DEFAULT_THEME_DIR, args.palette)]

    for directory, palette_id in targets:
        written = write_theme(directory, palette_id, args)
        if args.wallpaper is not None:
            destination = (
                args.wallpaper
                if len(targets) == 1
                else args.wallpaper.parent / f"{args.wallpaper.stem}-{palette_id}{args.wallpaper.suffix}"
            )
            written.append(
                render_wallpaper_png(destination, get_palette(palette_id))
            )
        problems = verify(directory, label=palette_id)
        if problems:
            for problem in problems:
                print(f"error: {problem}", file=sys.stderr)
            return 1
        if not args.quiet:
            print(f"{palette_id} -> {directory} ({len(written)} assets)")
            for path in written:
                print(f"  {path.name:<20} {path.stat().st_size:>9,d} B")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

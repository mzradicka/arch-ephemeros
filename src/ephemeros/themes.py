"""Switchable GRUB and anime SDDM themes.

Two independent surfaces are managed here:

* **SDDM greeter** — three upstream Qt6 themes are known
  (:data:`SDDM_THEME_SPECS`): Keyitdev's *sddm-astronaut-theme*, Darkkal44's
  *qylock* and uiriansan's *SilentSDDM*.  Installation clones (or updates)
  the upstream git repository into ``/usr/share/sddm/themes`` and copies any
  bundled ``Fonts/`` into a local font directory; switching writes an atomic
  ``/etc/sddm.conf.d/10-ephemeros.conf`` fragment and remembers the choice in
  ``<persist>/.state/sddm_theme``.

* **GRUB gfxmenu** — either ``preset-sync`` (the boot menu adopts the colour
  palette of the active preset) or ``unified`` (one fixed palette for every
  preset).  :func:`set_grub_theme_mode` renders
  ``<boot>/grub/themes/ephemeros/theme.txt`` plus a ``ephemeros-theme.cfg``
  fragment, writes the bespoke assets (``background.png``, ``logo.png``,
  ``panel_*.png``, ``select_*.png``, ``ephemeros.pf2``) from
  :mod:`ephemeros.grub_assets` in the same directory, persists the choice and
  the palette in ``<persist>/.state``, keeps ``GRUB_THEME=`` in sync in
  ``/etc/default/grub`` and can re-run ``grub-mkconfig``.

* **Colour palettes** — the four :mod:`ephemeros.palettes` ids are wired
  through :func:`apply_system_palette`, which records the active palette in
  ``base.yaml`` / ``<persist>/.state/theme_palette``, refreshes the GRUB
  assets, regenerates GTK/KDE/Konsole/kitty drop-ins under ``$HOME`` and
  forwards the choice to ``ephemeros-dotsctl`` when that helper is installed.

Every shell-out goes through :class:`~ephemeros.runner.CommandRunner` and
every write goes through :func:`~ephemeros.config.atomic_write_text`, so
``--dry-run`` and unit tests can drive the whole module without touching a
real system.
"""

from __future__ import annotations

import shutil
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Sequence

from .config import DEFAULT_PERSIST_MOUNT, atomic_write_text
from .grub_assets import render_grub_assets, render_theme_txt
from .palettes import (
    DEFAULT_PALETTE,
    THEME_PALETTES,
    ThemePalette,
    get_palette,
    hex_to_rgb,
    list_palettes,
    mix_rgb,
    render_gnome_css,
    render_gnome_dconf,
    render_kde_kdeglobals,
    render_kitty_colors,
    render_konsole_colorscheme,
)
from .runner import CommandResult, CommandRunner, EphemerosError, SubprocessRunner

__all__ = [
    "GRUB_THEME_MODES",
    "DEFAULT_SDDM_THEMES_DIR",
    "DEFAULT_SDDM_CONF_DIR",
    "DEFAULT_GRUB_THEMES_DIR",
    "DEFAULT_GRUB_DEFAULT_FILE",
    "DEFAULT_FONTS_DIR",
    "SDDM_CONF_FILENAME",
    "SDDM_THEME_SPECS",
    "GRUB_PRESET_PALETTES",
    "DEFAULT_PALETTE",
    "THEME_PALETTES",
    "ThemePalette",
    "get_palette",
    "list_palettes",
    "render_grub_assets",
    "ThemeError",
    "GrubPalette",
    "SddmThemeSpec",
    "SddmThemeInfo",
    "SddmStatus",
    "GrubThemeStatus",
    "GrubThemeResult",
    "render_sddm_conf",
    "list_sddm_themes",
    "get_sddm_status",
    "install_sddm_theme",
    "switch_sddm_theme",
    "render_grub_theme_txt",
    "get_grub_theme_status",
    "set_grub_theme_mode",
    "apply_system_palette",
]

GRUB_THEME_MODES = ("preset-sync", "unified")

DEFAULT_SDDM_THEMES_DIR = Path("/usr/share/sddm/themes")
DEFAULT_SDDM_CONF_DIR = Path("/etc/sddm.conf.d")
DEFAULT_GRUB_THEMES_DIR = Path("grub/themes")
DEFAULT_GRUB_DEFAULT_FILE = Path("/etc/default/grub")
DEFAULT_FONTS_DIR = Path("/usr/local/share/fonts/ephemeros-sddm")

SDDM_CONF_FILENAME = "10-ephemeros.conf"
SDDM_METADATA_FILENAME = "metadata.desktop"
GRUB_THEME_DIRNAME = "ephemeros"
GRUB_THEME_CFG_NAME = "ephemeros-theme.cfg"

SDDM_STATE_FILE = "sddm_theme"
GRUB_MODE_STATE_FILE = "grub_theme_mode"
GRUB_NAME_STATE_FILE = "grub_theme_name"
GRUB_PALETTE_STATE_FILE = "grub_theme_palette"
THEME_PALETTE_STATE_FILE = "theme_palette"
DEFAULT_GRUB_THEME_NAME = "golden"
DOTSCTL_COMMAND = "ephemeros-dotsctl"


# --------------------------------------------------------------------------
# errors
# --------------------------------------------------------------------------


class ThemeError(EphemerosError):
    """A theme name, mode or on-disk theme is invalid or missing."""

    code = "THEME_ERROR"

    def __init__(self, message: str = "", *, code: str | None = None) -> None:
        super().__init__(message, code=code or self.code)


# --------------------------------------------------------------------------
# palettes & specs
# --------------------------------------------------------------------------


@dataclass(frozen=True)
class GrubPalette:
    """gfxmenu colours for one GRUB theme variant (all values are #rrggbb)."""

    background: str
    foreground: str
    accent: str
    selected_foreground: str


GRUB_PRESET_PALETTES: dict[str, GrubPalette] = {
    # The four Ephemeros colour palettes (ephemeros.palettes), mirrored so
    # `bootloader theme --theme <id>` validates against gfxmenu colours too.
    "editorial-light": GrubPalette(
        background="#f6f3ec",
        foreground="#1f2428",
        accent="#1e4fd6",
        selected_foreground="#ffffff",
    ),
    "nordic-frost": GrubPalette(
        background="#161b22",
        foreground="#e5ecf4",
        accent="#6cc4e8",
        selected_foreground="#0b1117",
    ),
    "terracotta-warm": GrubPalette(
        background="#1b1512",
        foreground="#f3e7dc",
        accent="#e06d44",
        selected_foreground="#170e0a",
    ),
    "midnight-indigo": GrubPalette(
        background="#0f1021",
        foreground="#e8eaf8",
        accent="#7c74ff",
        selected_foreground="#090a16",
    ),
    # Warm amber on espresso — the immutable golden snapshot.
    "golden": GrubPalette(
        background="#141007",
        foreground="#f2d38a",
        accent="#f5b700",
        selected_foreground="#1a1400",
    ),
    # Soft rose pastels of the casual Lucid/Caelestia desktop.
    "casual": GrubPalette(
        background="#241f2e",
        foreground="#ead9f0",
        accent="#f5a4b8",
        selected_foreground="#2a1c22",
    ),
    # Catppuccin Mocha blue for the work (plasma/gnome) preset.
    "work": GrubPalette(
        background="#1e1e2e",
        foreground="#cdd6f4",
        accent="#89b4fa",
        selected_foreground="#11111b",
    ),
    # Deep slate / pro cyan for focus-niri.
    "focus-niri": GrubPalette(
        background="#0d1117",
        foreground="#d5e3eb",
        accent="#39d0d8",
        selected_foreground="#04141a",
    ),
    # Deliberately plain monochrome fallback.
    "plain-hyprland": GrubPalette(
        background="#111111",
        foreground="#d8d8d8",
        accent="#ffffff",
        selected_foreground="#000000",
    ),
    # Mauve anime-unified palette used in "unified" mode.
    "unified": GrubPalette(
        background="#16121f",
        foreground="#e9daff",
        accent="#cba6f7",
        selected_foreground="#1e1030",
    ),
}


@dataclass(frozen=True)
class SddmThemeSpec:
    """Where an upstream SDDM theme lives and what it needs to run."""

    name: str
    repo: str
    dir_name: str
    qt6_deps: tuple[str, ...]
    greeter_env: str = ""


SDDM_THEME_SPECS: dict[str, SddmThemeSpec] = {
    "astronaut": SddmThemeSpec(
        name="astronaut",
        repo="https://github.com/Keyitdev/sddm-astronaut-theme.git",
        dir_name="sddm-astronaut-theme",
        qt6_deps=("sddm", "qt6-svg", "qt6-virtualkeyboard", "qt6-multimedia-ffmpeg"),
        greeter_env="",
    ),
    "qylock": SddmThemeSpec(
        name="qylock",
        repo="https://github.com/Darkkal44/qylock.git",
        dir_name="qylock",
        qt6_deps=(
            "sddm",
            "qt6-svg",
            "qt6-virtualkeyboard",
            "qt6-declarative",
            "qt6-5compat",
            "qt6-multimedia-ffmpeg",
        ),
        greeter_env="",
    ),
    "silent": SddmThemeSpec(
        name="silent",
        repo="https://github.com/uiriansan/SilentSDDM.git",
        dir_name="silent",
        qt6_deps=(
            "sddm",
            "qt6-svg",
            "qt6-virtualkeyboard",
            "qt6-declarative",
            "qt6-5compat",
        ),
        greeter_env=(
            "QML2_IMPORT_PATH=/usr/share/sddm/themes/silent/components/,"
            "QT_IM_MODULE=qtvirtualkeyboard"
        ),
    ),
}


@dataclass(frozen=True)
class SddmThemeInfo:
    """One SDDM theme as seen on disk, relative to the current greeter conf."""

    name: str
    dir_name: str
    repo: str
    installed: bool
    active: bool
    known: bool = True


@dataclass
class SddmStatus:
    """Result of :func:`get_sddm_status`."""

    current: str | None = None
    themes: list[SddmThemeInfo] = field(default_factory=list)
    conf_path: Path = DEFAULT_SDDM_CONF_DIR / SDDM_CONF_FILENAME
    themes_dir: Path = DEFAULT_SDDM_THEMES_DIR


@dataclass
class GrubThemeStatus:
    """Persisted GRUB theme mode plus how much of it is actually rendered."""

    mode: str = GRUB_THEME_MODES[0]
    theme_name: str = DEFAULT_GRUB_THEME_NAME
    palette: str | None = None
    theme_txt: Path = DEFAULT_GRUB_THEMES_DIR / GRUB_THEME_DIRNAME / "theme.txt"
    cfg: Path = Path("grub") / GRUB_THEME_CFG_NAME
    rendered: bool = False
    persisted: bool = False


@dataclass
class GrubThemeResult:
    """What :func:`set_grub_theme_mode` changed."""

    mode: str
    theme_name: str
    theme_txt: Path
    cfg: Path
    palette: str | None = None
    written: list[Path] = field(default_factory=list)
    assets: list[Path] = field(default_factory=list)
    grub_default: Path | None = None
    mkconfig: CommandResult | None = None


# --------------------------------------------------------------------------
# internal helpers
# --------------------------------------------------------------------------


def _sddm_spec(name: str) -> SddmThemeSpec:
    if not isinstance(name, str) or name not in SDDM_THEME_SPECS:
        known = ", ".join(sorted(SDDM_THEME_SPECS))
        raise ThemeError(
            f"unknown sddm theme {name!r} (expected one of: {known})",
            code="INVALID_THEME",
        )
    return SDDM_THEME_SPECS[name]


def _state_path(persist_dir: Path, filename: str) -> Path:
    return Path(persist_dir) / ".state" / filename


def _read_state(persist_dir: Path, filename: str) -> str | None:
    try:
        value = _state_path(persist_dir, filename).read_text(encoding="utf-8").strip()
    except (OSError, UnicodeDecodeError):
        return None
    return value or None


def _write_state(persist_dir: Path, filename: str, value: str) -> Path:
    path = _state_path(persist_dir, filename)
    atomic_write_text(path, f"{value}\n")
    return path


def _read_current_theme(conf_path: Path) -> str | None:
    """Extract ``[Theme] Current=`` from an sddm fragment without configparser."""

    try:
        raw = conf_path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return None
    in_theme = False
    for line in raw.splitlines():
        stripped = line.strip()
        if stripped.startswith("[") and stripped.endswith("]"):
            in_theme = stripped.lower() == "[theme]"
            continue
        if not in_theme or stripped.startswith("#") or "=" not in stripped:
            continue
        key, _, value = stripped.partition("=")
        if key.strip().lower() == "current":
            return value.strip() or None
    return None


# --------------------------------------------------------------------------
# SDDM
# --------------------------------------------------------------------------


def render_sddm_conf(name: str) -> str:
    """Render the ``10-ephemeros.conf`` fragment selecting theme *name*."""

    spec = _sddm_spec(name)
    lines = [
        "# Managed by ephemeros — switch with `ephemeros-ctl sddm switch <name>`.",
        "[General]",
    ]
    if spec.greeter_env:
        lines.append(f"GreeterEnvironment={spec.greeter_env}")
    lines.extend(
        [
            "",
            "[Theme]",
            f"Current={spec.dir_name}",
            "InputMethod=qtvirtualkeyboard",
            "",
        ]
    )
    return "\n".join(lines)


def list_sddm_themes(
    *,
    themes_dir: Path = DEFAULT_SDDM_THEMES_DIR,
    conf_dir: Path = DEFAULT_SDDM_CONF_DIR,
) -> list[SddmThemeInfo]:
    """Describe every known theme plus any foreign theme directory on disk."""

    root = Path(themes_dir)
    current = _read_current_theme(Path(conf_dir) / SDDM_CONF_FILENAME)

    infos: list[SddmThemeInfo] = []
    known_dirs: set[str] = set()
    for spec in SDDM_THEME_SPECS.values():
        known_dirs.add(spec.dir_name)
        installed = (root / spec.dir_name).is_dir()
        infos.append(
            SddmThemeInfo(
                name=spec.name,
                dir_name=spec.dir_name,
                repo=spec.repo,
                installed=installed,
                active=current == spec.dir_name,
            )
        )

    for extra in sorted((p for p in root.glob("*") if p.is_dir()), key=lambda p: p.name):
        if extra.name in known_dirs:
            continue
        infos.append(
            SddmThemeInfo(
                name=extra.name,
                dir_name=extra.name,
                repo="",
                installed=True,
                active=current == extra.name,
                known=False,
            )
        )
    return infos


def get_sddm_status(
    *,
    themes_dir: Path = DEFAULT_SDDM_THEMES_DIR,
    conf_dir: Path = DEFAULT_SDDM_CONF_DIR,
) -> SddmStatus:
    """Current greeter theme, per-theme installed/active flags."""

    conf = Path(conf_dir) / SDDM_CONF_FILENAME
    return SddmStatus(
        current=_read_current_theme(conf),
        themes=list_sddm_themes(themes_dir=themes_dir, conf_dir=conf_dir),
        conf_path=conf,
        themes_dir=Path(themes_dir),
    )


_OFFLINE_THEME_CONF = """\
[SddmGreeterTheme]
Name={dir_name}
Description=ephemeros offline placeholder for the {name} theme
Author=ephemeros
Version=1
License=MIT
Type=sddm-theme
Main=Main.qml
"""

_OFFLINE_MAIN_QML = """\
import QtQuick 2.15
import QtQuick.Controls 2.15

Rectangle {{
    anchors.fill: parent
    color: "#101018"

    Text {{
        anchors.centerIn: parent
        text: "ephemeros: {name} theme not installed (offline placeholder)"
        color: "#e6e6f0"
        font.pixelSize: 18
    }}
}}
"""


def _copy_theme_fonts(theme_dir: Path, fonts_dir: Path) -> list[Path]:
    """Copy ``<theme>/Fonts/*`` into *fonts_dir*; no-op when absent."""

    source = theme_dir / "Fonts"
    if not source.is_dir():
        return []
    target_root = Path(fonts_dir)
    target_root.mkdir(parents=True, exist_ok=True)
    copied: list[Path] = []
    for entry in sorted(source.iterdir(), key=lambda p: p.name):
        destination = target_root / entry.name
        if entry.is_dir():
            shutil.copytree(entry, destination, dirs_exist_ok=True)
        else:
            shutil.copy2(entry, destination)
        copied.append(destination)
    return copied


def install_sddm_theme(
    name: str,
    *,
    themes_dir: Path = DEFAULT_SDDM_THEMES_DIR,
    fonts_dir: Path = DEFAULT_FONTS_DIR,
    runner: CommandRunner | None = None,
    offline: bool = False,
) -> Path:
    """Install (or refresh) SDDM theme *name* and return its theme directory.

    With ``offline=True`` a deterministic minimal ``theme.conf`` +
    ``Main.qml`` placeholder is written instead of touching the network.
    Otherwise the upstream repository is cloned with ``git clone --depth 1``
    (or updated with ``git pull --ff-only`` when the directory exists) via
    *runner*, and any bundled ``Fonts/`` directory is copied into *fonts_dir*.
    """

    spec = _sddm_spec(name)
    root = Path(themes_dir)
    root.mkdir(parents=True, exist_ok=True)
    target = root / spec.dir_name

    if offline:
        target.mkdir(parents=True, exist_ok=True)
        conf_text = _OFFLINE_THEME_CONF.format(dir_name=spec.dir_name, name=spec.name)
        atomic_write_text(target / "theme.conf", conf_text)
        atomic_write_text(target / SDDM_METADATA_FILENAME, conf_text)
        atomic_write_text(target / "Main.qml", _OFFLINE_MAIN_QML.format(name=spec.name))
        return target

    executor = runner if runner is not None else SubprocessRunner()
    if target.is_dir() and (target / ".git").exists():
        executor.run(["git", "-C", str(target), "pull", "--ff-only"])
    else:
        executor.run(["git", "clone", "--depth", "1", spec.repo, str(target)])

    _copy_theme_fonts(target, Path(fonts_dir))
    return target


def switch_sddm_theme(
    name: str,
    *,
    conf_dir: Path = DEFAULT_SDDM_CONF_DIR,
    themes_dir: Path = DEFAULT_SDDM_THEMES_DIR,
    persist_dir: Path = DEFAULT_PERSIST_MOUNT,
    allow_uninstalled: bool = False,
) -> Path:
    """Point sddm at theme *name* and remember the choice in ``.state``.

    Raises :class:`ThemeError` with ``code="THEME_NOT_INSTALLED"`` when the
    theme directory is missing, unless *allow_uninstalled* is set.
    """

    spec = _sddm_spec(name)
    installed = Path(themes_dir).joinpath(spec.dir_name).is_dir()
    if not installed and not allow_uninstalled:
        raise ThemeError(
            f"sddm theme {name!r} is not installed under {themes_dir}; "
            "run `ephemeros-ctl sddm install` first",
            code="THEME_NOT_INSTALLED",
        )

    conf_path = Path(conf_dir) / SDDM_CONF_FILENAME
    atomic_write_text(conf_path, render_sddm_conf(name))
    _write_state(Path(persist_dir), SDDM_STATE_FILE, name)
    return conf_path


# --------------------------------------------------------------------------
# GRUB
# --------------------------------------------------------------------------


def _grub_palette(theme_name: str) -> GrubPalette:
    try:
        return GRUB_PRESET_PALETTES[theme_name]
    except KeyError:
        known = ", ".join(sorted(GRUB_PRESET_PALETTES))
        raise ThemeError(
            f"unknown grub theme palette {theme_name!r} (expected one of: {known})",
            code="INVALID_THEME",
        ) from None


def _relative_luminance(colour: str) -> int:
    red, green, blue = hex_to_rgb(colour)
    return (red * 299 + green * 587 + blue * 114) // 1000


def _synth_theme_palette(name: str, grub: GrubPalette) -> ThemePalette:
    """Derive a full :class:`ThemePalette` from a legacy 4-colour gfxmenu set."""

    base = THEME_PALETTES[DEFAULT_PALETTE]
    return ThemePalette(
        palette_id=name,
        title=name.title(),
        is_light=_relative_luminance(grub.background) > _relative_luminance(grub.foreground),
        bg=grub.background,
        surface=mix_rgb(hex_to_rgb(grub.background), hex_to_rgb(grub.foreground), 0.10),
        surface_alt=mix_rgb(hex_to_rgb(grub.background), hex_to_rgb(grub.foreground), 0.16),
        border=mix_rgb(hex_to_rgb(grub.background), hex_to_rgb(grub.accent), 0.40),
        fg=grub.foreground,
        muted=mix_rgb(hex_to_rgb(grub.foreground), hex_to_rgb(grub.background), 0.45),
        accent=grub.accent,
        secondary=mix_rgb(hex_to_rgb(grub.accent), hex_to_rgb(grub.foreground), 0.30),
        selected_fg=grub.selected_foreground,
        success=base.success,
        warning=base.warning,
        danger=base.danger,
    )


def _resolve_theme_palette(theme_name: str, palette_id: str | None = None) -> ThemePalette:
    """Explicit palette id first, then the theme name, then the legacy mirror."""

    if palette_id:
        if not isinstance(palette_id, str) or palette_id not in THEME_PALETTES:
            known = ", ".join(sorted(THEME_PALETTES))
            raise ThemeError(
                f"unknown palette {palette_id!r} (expected one of: {known})",
                code="INVALID_PALETTE",
            )
        return THEME_PALETTES[palette_id]
    if isinstance(theme_name, str) and theme_name in THEME_PALETTES:
        return THEME_PALETTES[theme_name]
    return _synth_theme_palette(theme_name, _grub_palette(theme_name))


def render_grub_theme_txt(
    theme_name: str, *, palette_id: str | None = None, with_assets: bool = False
) -> str:
    """Render the gfxmenu ``theme.txt`` for *theme_name*.

    With ``with_assets`` the bespoke asset-aware layout is emitted -- the same
    one :func:`~ephemeros.grub_assets.render_grub_assets` writes ``background``,
    ``logo``, ``panel_*.png``, ``select_*.png`` and ``ephemeros.pf2`` for.  The
    plain form is the legacy colour-only theme.  Neither ever emits a
    semicolon.
    """

    palette = _resolve_theme_palette(theme_name, palette_id)
    if with_assets:
        return render_theme_txt(palette)
    return f"""\
# ephemeros GRUB gfxmenu theme - {theme_name}
# Generated by ephemeros.themes - edit the blueprint, not /boot.

title-text: ""
desktop-color: "{palette.bg}"
terminal-font: "Fixed 16"

+ hbox {{
    left = 8%
    top = 6%
    width = 84%
    height = 44

    + label {{
        width = 100%
        height = 100%
        text = "Arch Ephemeros"
        color = "{palette.accent}"
        align = "left"
    }}
}}

+ boot_menu {{
    left = 8%
    top = 18%
    width = 84%
    height = 60%
    item_spacing = 8
    item_height = 36
    item_padding = 10
    item_color = "{palette.fg}"
    selected_item_color = "{palette.accent}"
}}

+ hbox {{
    left = 8%
    top = 84%
    width = 84%
    height = 40

    + label {{
        id = "__timeout__"
        width = 100%
        height = 100%
        text = "@TIMEOUT_NOTIFICATION_LONG@"
        color = "{palette.accent}"
        align = "center"
    }}
}}
"""


def _render_grub_theme_cfg(mode: str, theme_name: str, theme_txt: Path) -> str:
    return (
        "# ephemeros GRUB theme fragment - managed by ephemeros.themes\n"
        f"# mode={mode} theme={theme_name}\n"
        "# GRUB_THEME in the sysconfig file remains authoritative; this\n"
        "# fragment only applies the theme when grub-mkconfig has not run.\n"
        "if [ -z \"${theme}\" -a -s ${prefix}/themes/ephemeros/theme.txt ]; then\n"
        "    set theme=${prefix}/themes/ephemeros/theme.txt\n"
        "    export theme\n"
        "fi\n"
        f"# rendered theme: {theme_txt}\n"
    )


def _set_grub_theme_line(path: Path, theme_txt: Path) -> Path:
    """Point ``GRUB_THEME=`` in *path* at *theme_txt* (adding it if absent)."""

    line = f'GRUB_THEME="{theme_txt}"'
    try:
        existing = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        existing = ""

    lines = existing.splitlines()
    replaced = False
    for index, current in enumerate(lines):
        stripped = current.strip()
        if stripped.startswith("GRUB_THEME=") and not stripped.startswith("#"):
            lines[index] = line
            replaced = True
    if not replaced:
        lines.append(line)

    text = "\n".join(lines)
    if not text.endswith("\n"):
        text += "\n"
    atomic_write_text(path, text)
    return path


def get_grub_theme_status(
    *,
    persist_dir: Path = DEFAULT_PERSIST_MOUNT,
    boot_dir: Path = Path("/boot"),
) -> GrubThemeStatus:
    """Read the persisted GRUB theme mode/name/palette and whether rendered."""

    boot = Path(boot_dir)
    persist = Path(persist_dir)
    theme_txt = boot / DEFAULT_GRUB_THEMES_DIR / GRUB_THEME_DIRNAME / "theme.txt"
    cfg = boot / "grub" / GRUB_THEME_CFG_NAME
    mode = _read_state(persist, GRUB_MODE_STATE_FILE) or GRUB_THEME_MODES[0]
    name = _read_state(persist, GRUB_NAME_STATE_FILE) or DEFAULT_GRUB_THEME_NAME
    return GrubThemeStatus(
        mode=mode,
        theme_name=name,
        palette=_read_state(persist, GRUB_PALETTE_STATE_FILE),
        theme_txt=theme_txt,
        cfg=cfg,
        rendered=theme_txt.is_file() and cfg.is_file(),
        persisted=(
            _state_path(persist, GRUB_MODE_STATE_FILE).is_file()
            and _state_path(persist, GRUB_NAME_STATE_FILE).is_file()
        ),
    )


def set_grub_theme_mode(
    mode: str,
    *,
    preset: str | None = None,
    theme_name: str | None = None,
    palette: str | None = None,
    with_assets: bool = True,
    persist_dir: Path = DEFAULT_PERSIST_MOUNT,
    boot_dir: Path = Path("/boot"),
    grub_default_path: Path | None = None,
    runner: CommandRunner | None = None,
    run_mkconfig: bool = True,
) -> GrubThemeResult:
    """Render, persist and activate the GRUB theme for *mode*.

    ``preset-sync`` uses the palette of *preset* (falling back to
    *theme_name*, then to the golden snapshot); ``unified`` always uses the
    unified palette.  An explicit ``palette`` id from
    :mod:`ephemeros.palettes` overrides the theme's own colours.  With
    *with_assets* the bespoke PNG/PFF2 artwork is rendered into
    ``<boot_dir>/grub/themes/ephemeros/`` and ``theme.txt`` references it.
    The theme is rendered under *boot_dir*, the choice is persisted under
    ``<persist_dir>/.state``, ``GRUB_THEME=`` is updated only when
    *grub_default_path* is given or *boot_dir* is the real ``/boot``, and
    ``grub-mkconfig`` is invoked through *runner* when one is supplied.
    """

    if mode not in GRUB_THEME_MODES:
        raise ThemeError(
            f"invalid grub theme mode {mode!r} (expected one of: "
            + ", ".join(GRUB_THEME_MODES)
            + ")",
            code="INVALID_THEME_MODE",
        )

    if mode == "unified":
        resolved = "unified"
    else:
        resolved = theme_name or preset or DEFAULT_GRUB_THEME_NAME
    theme_palette = _resolve_theme_palette(resolved, palette)

    boot = Path(boot_dir)
    persist = Path(persist_dir)
    theme_dir = boot / DEFAULT_GRUB_THEMES_DIR / GRUB_THEME_DIRNAME
    theme_txt = theme_dir / "theme.txt"
    cfg = boot / "grub" / GRUB_THEME_CFG_NAME

    assets: list[Path] = []
    if with_assets:
        assets = render_grub_assets(theme_dir, theme_palette, with_theme=False)
    atomic_write_text(
        theme_txt,
        render_grub_theme_txt(resolved, palette_id=palette, with_assets=with_assets),
    )
    atomic_write_text(cfg, _render_grub_theme_cfg(mode, resolved, theme_txt))

    written = [theme_txt, cfg, *assets]
    written.append(_write_state(persist, GRUB_MODE_STATE_FILE, mode))
    written.append(_write_state(persist, GRUB_NAME_STATE_FILE, resolved))
    written.append(_write_state(persist, GRUB_PALETTE_STATE_FILE, theme_palette.palette_id))

    grub_default: Path | None = None
    if grub_default_path is not None or boot == Path("/boot"):
        target = Path(grub_default_path) if grub_default_path is not None else (
            DEFAULT_GRUB_DEFAULT_FILE
        )
        grub_default = _set_grub_theme_line(target, theme_txt)
        written.append(grub_default)

    mkconfig: CommandResult | None = None
    if runner is not None and run_mkconfig:
        mkconfig = runner.run(
            ["grub-mkconfig", "-o", str(boot / "grub" / "grub.cfg")]
        )

    return GrubThemeResult(
        mode=mode,
        theme_name=resolved,
        theme_txt=theme_txt,
        cfg=cfg,
        palette=theme_palette.palette_id,
        written=written,
        assets=assets,
        grub_default=grub_default,
        mkconfig=mkconfig,
    )


# --------------------------------------------------------------------------
# system-wide palette application
# --------------------------------------------------------------------------

_BASE_PALETTE_ANCHORS = (
    "sddm_theme:",
    "grub_theme_mode:",
    "bootloader:",
    "hostname:",
    "username:",
    "version:",
)


def _update_base_theme_palette(path: Path, palette_id: str) -> Path:
    """Set ``theme_palette:`` in *path*, preserving every other line."""

    line = f"theme_palette: {palette_id}"
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        atomic_write_text(path, line + "\n")
        return path

    lines = text.splitlines()
    for index, current in enumerate(lines):
        stripped = current.strip()
        if stripped.startswith("theme_palette:") and not stripped.startswith("#"):
            lines[index] = line
            break
    else:
        insert_at = 0
        for index, current in enumerate(lines):
            stripped = current.strip()
            if current[:1] in (" ", "#", ""):
                continue
            if any(stripped.startswith(anchor) for anchor in _BASE_PALETTE_ANCHORS):
                insert_at = index + 1
        lines.insert(insert_at, line)

    updated = "\n".join(lines)
    if not updated.endswith("\n"):
        updated += "\n"
    atomic_write_text(path, updated)
    return path


def _palette_home_dropins(palette: ThemePalette, home: Path) -> dict[Path, str]:
    """GTK/KDE/Konsole/kitty/dconf fragments rendered from one palette."""

    return {
        home / ".config" / "gtk-3.0" / "gtk.css": render_gnome_css(palette, "gtk-3.0"),
        home / ".config" / "gtk-4.0" / "gtk.css": render_gnome_css(palette, "gtk-4.0"),
        home / ".config" / "dconf" / f"ephemeros-{palette.palette_id}.ini":
            render_gnome_dconf(palette, "dconf"),
        home / ".config" / "kdeglobals": render_kde_kdeglobals(palette),
        home / ".local" / "share" / "konsole" / f"ephemeros-{palette.palette_id}.colorscheme":
            render_konsole_colorscheme(palette),
        home / ".config" / "kitty" / f"ephemeros-{palette.palette_id}.conf":
            render_kitty_colors(palette),
    }


def _notify_dotsctl(palette_id: str, *, runner: CommandRunner | None = None) -> dict[str, Any]:
    """Best-effort ``ephemeros-dotsctl palette set``; never raises."""

    executable = shutil.which(DOTSCTL_COMMAND)
    if not executable:
        return {"installed": False, "ok": None, "error": "not on PATH"}
    executor = runner if runner is not None else SubprocessRunner()
    try:
        result = executor.run([executable, "palette", "set", palette_id], check=False)
    except (EphemerosError, OSError) as exc:  # missing helper, sandbox, ...
        return {"installed": True, "ok": False, "error": str(exc)}
    return {
        "installed": True,
        "ok": result.ok,
        "returncode": result.returncode,
        "argv": list(result.argv),
    }


def apply_system_palette(
    palette_id: str,
    *,
    persist_dir: Path,
    config_dir: Path,
    home_dir: Path,
    boot_dir: Path | None = None,
    runner: CommandRunner | None = None,
    run_grub: bool = True,
    run_dots: bool = True,
) -> dict[str, Any]:
    """Make palette *palette_id* the machine-wide colour theme.

    Records the choice in ``base.yaml`` (``theme_palette``) and
    ``<persist>/.state/theme_palette``, refreshes the bespoke GRUB assets
    through :func:`set_grub_theme_mode` (kept in the persisted mode),
    regenerates GTK/KDE/Konsole/kitty palette drop-ins under *home_dir* and
    forwards the change to ``ephemeros-dotsctl`` when it is installed.
    """

    if not isinstance(palette_id, str) or palette_id not in THEME_PALETTES:
        known = ", ".join(sorted(THEME_PALETTES))
        raise ThemeError(
            f"unknown palette {palette_id!r} (expected one of: {known})",
            code="INVALID_PALETTE",
        )
    palette = THEME_PALETTES[palette_id]

    persist = Path(persist_dir)
    config = Path(config_dir)
    home = Path(home_dir)

    data: dict[str, Any] = {"palette": palette_id, "title": palette.title}

    base_path = config / "base.yaml"
    if base_path.is_file():
        data["base_yaml"] = _update_base_theme_palette(base_path, palette_id)
    else:
        data["base_yaml"] = None

    state_path = _write_state(persist, THEME_PALETTE_STATE_FILE, palette_id)
    data["state_path"] = state_path

    dropins = _palette_home_dropins(palette, home)
    for path, text in dropins.items():
        atomic_write_text(path, text)
    data["dropins"] = list(dropins)

    data["grub"] = None
    if run_grub and boot_dir is not None and Path(boot_dir).exists():
        status = get_grub_theme_status(persist_dir=persist, boot_dir=Path(boot_dir))
        result = set_grub_theme_mode(
            status.mode,
            theme_name=status.theme_name,
            palette=palette_id,
            persist_dir=persist,
            boot_dir=Path(boot_dir),
            runner=runner,
        )
        data["grub"] = {
            "mode": result.mode,
            "theme_name": result.theme_name,
            "palette": result.palette,
            "theme_txt": result.theme_txt,
            "assets": result.assets,
        }

    data["dotsctl"] = _notify_dotsctl(palette_id, runner=runner) if run_dots else None
    return data

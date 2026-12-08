"""The four Ephemeros colour palettes and their dotfile renderers.

:mod:`ephemeros.themes` owns *which* palette a boot or greeter surface uses.
This module owns the palette definitions themselves and turns one into the
concrete dotfile fragments the presets ship: GNOME CSS and ``dconf`` drops,
KDE colour schemes and Kvantum themes, Konsole palettes, kitty colours,
waybar CSS and fuzzel colours.

Everything here is pure stdlib string work: rendering a palette never touches
the filesystem, so the GUI, the installer and the preset builder can all call
it from a dry run.

Token names are stable -- ``bg``, ``surface``, ``surface_alt``, ``border``,
``fg``, ``muted``, ``accent``, ``secondary``, ``selected_fg``, ``success``,
``warning``, ``danger`` -- because the generated configs reference them.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, replace

__all__ = [
    "DEFAULT_PALETTE",
    "PALETTE_PRESETS",
    "THEME_PALETTES",
    "ThemePalette",
    "get_palette",
    "hex_to_rgb",
    "list_palettes",
    "mix_rgb",
    "palette_of",
    "render_fuzzel_colors",
    "render_gnome_css",
    "render_gnome_dconf",
    "render_kde_colors",
    "render_kde_kdeglobals",
    "render_kitty_colors",
    "render_kvantum_kvconfig",
    "render_konsole_colorscheme",
    "render_waybar_palette_css",
    "rgb_to_hex",
]

DEFAULT_PALETTE = "nordic-frost"
FONT_STACK = "JetBrainsMono Nerd Font"

HEX_RE = re.compile(r"^#[0-9a-f]{6}$")

#: Preferred palette per shipped preset; the rest use :data:`DEFAULT_PALETTE`.
PALETTE_PRESETS: dict[str, str] = {
    "casual": "midnight-indigo",
    "focus-niri": "nordic-frost",
    "plain-hyprland": "nordic-frost",
    "work": "nordic-frost",
}


def hex_to_rgb(value: str) -> tuple[int, int, int]:
    """``"#6cc4e8"`` -> ``(108, 196, 232)``."""

    if not HEX_RE.match(value):
        raise ValueError(f"not a #rrggbb colour: {value!r}")
    return (int(value[1:3], 16), int(value[3:5], 16), int(value[5:7], 16))


def rgb_to_hex(rgb: tuple[int, int, int]) -> str:
    """``(108, 196, 232)`` -> ``"#6cc4e8"`` (clamped to the byte range)."""

    return "#{:02x}{:02x}{:02x}".format(*(max(0, min(255, int(v))) for v in rgb))


def mix_rgb(left: tuple[int, int, int], right: tuple[int, int, int], weight: float) -> str:
    """Blend two RGB triples, ``weight`` being how much of *right* to use."""

    weight = max(0.0, min(1.0, weight))
    return rgb_to_hex(
        (
            round(left[0] + (right[0] - left[0]) * weight),
            round(left[1] + (right[1] - left[1]) * weight),
            round(left[2] + (right[2] - left[2]) * weight),
        )
    )


@dataclass(frozen=True)
class ThemePalette:
    """One complete colour palette, every token a ``#rrggbb`` string."""

    palette_id: str
    title: str
    is_light: bool
    bg: str
    surface: str
    surface_alt: str
    border: str
    fg: str
    muted: str
    accent: str
    secondary: str
    selected_fg: str
    success: str
    warning: str
    danger: str

    # -- colour maths ---------------------------------------------------
    def rgb(self, token: str) -> tuple[int, int, int]:
        """RGB triple of the token called *token*."""

        return hex_to_rgb(getattr(self, token))

    def triple(self, token: str) -> str:
        """``"r,g,b"`` of a token, the form KDE and Konsole want."""

        red, green, blue = self.rgb(token)
        return f"{red},{green},{blue}"

    def mix(self, token: str, other: str, weight: float) -> str:
        """Blend a token towards another token or a literal ``#rrggbb``."""

        return mix_rgb(self._colour(token), self._colour(other), weight)

    def _colour(self, token_or_hex: str) -> tuple[int, int, int]:
        if HEX_RE.match(token_or_hex):
            return hex_to_rgb(token_or_hex)
        value = getattr(self, token_or_hex, None)
        if isinstance(value, str) and HEX_RE.match(value):
            return hex_to_rgb(value)
        raise ValueError(f"not a token or colour: {token_or_hex!r}")

    def shift(self, token: str, amount: float) -> str:
        """Lighten (positive *amount*) or darken (negative) a token."""

        target = "#ffffff" if amount >= 0 else "#000000"
        return mix_rgb(self.rgb(token), hex_to_rgb(target), abs(amount))

    @property
    def shadow(self) -> str:
        """Near-black used for drop shadows, tinted by the palette bg."""

        return self.shift("bg", -0.75)

    @property
    def highlight(self) -> str:
        """The lightest readable tint, for inner highlights."""

        return self.shift("surface", 0.5 if self.is_light else 0.32)

    def with_id(self, palette_id: str, title: str = "", **overrides: str) -> ThemePalette:
        """A copy under a new id, with individual tokens overridden."""

        return replace(
            self,
            palette_id=palette_id,
            title=title or palette_id.title(),
            **overrides,
        )


# --------------------------------------------------------------------------
# the suite
# --------------------------------------------------------------------------

THEME_PALETTES: dict[str, ThemePalette] = {
    # Warm paper, ink text, one confident ultramarine.  Daytime editing.
    "editorial-light": ThemePalette(
        palette_id="editorial-light",
        title="Editorial Light",
        is_light=True,
        bg="#f6f3ec",
        surface="#ebe5d9",
        surface_alt="#dfd7c7",
        border="#cfc5b2",
        fg="#1f2428",
        muted="#5c636a",
        accent="#1e4fd6",
        secondary="#b84a27",
        selected_fg="#ffffff",
        success="#227a4b",
        warning="#a6680c",
        danger="#c2362b",
    ),
    # Glacier blue on graphite: the Ephemeros house palette.
    "nordic-frost": ThemePalette(
        palette_id="nordic-frost",
        title="Nordic Frost",
        is_light=False,
        bg="#161b22",
        surface="#1f2630",
        surface_alt="#27303d",
        border="#364254",
        fg="#e5ecf4",
        muted="#93a4b8",
        accent="#6cc4e8",
        secondary="#8fa8d6",
        selected_fg="#0b1117",
        success="#5ec492",
        warning="#e0b25c",
        danger="#e06c75",
    ),
    # Clay and ember, the golden-snapshot lineage of the golden preset.
    "terracotta-warm": ThemePalette(
        palette_id="terracotta-warm",
        title="Terracotta Warm",
        is_light=False,
        bg="#1b1512",
        surface="#271e19",
        surface_alt="#332720",
        border="#4a382e",
        fg="#f3e7dc",
        muted="#b89f8d",
        accent="#e06d44",
        secondary="#ebb05d",
        selected_fg="#170e0a",
        success="#7fb872",
        warning="#ebb05d",
        danger="#e05656",
    ),
    # Deep indigo night with a teal counterweight.
    "midnight-indigo": ThemePalette(
        palette_id="midnight-indigo",
        title="Midnight Indigo",
        is_light=False,
        bg="#0f1021",
        surface="#181a33",
        surface_alt="#222547",
        border="#343866",
        fg="#e8eaf8",
        muted="#979cc4",
        accent="#7c74ff",
        secondary="#4ad4c5",
        selected_fg="#090a16",
        success="#4ad4c5",
        warning="#f0b865",
        danger="#f26b8a",
    ),
}


def get_palette(palette_id: str | None) -> ThemePalette:
    """Palette *palette_id*; unknown or missing ids give the house default."""

    if not palette_id:
        return THEME_PALETTES[DEFAULT_PALETTE]
    if palette_id not in THEME_PALETTES:
        raise KeyError(
            f"unknown palette {palette_id!r}, expected one of "
            + ", ".join(sorted(THEME_PALETTES))
        )
    return THEME_PALETTES[palette_id]


def list_palettes() -> list[ThemePalette]:
    """Every palette, in declaration order."""

    return list(THEME_PALETTES.values())


def palette_of(preset_name: str | None = None, palette_id: str | None = None) -> ThemePalette:
    """Explicit id first, then the preset's preference, then the default."""

    if palette_id:
        return get_palette(palette_id)
    return get_palette(PALETTE_PRESETS.get(preset_name or "", DEFAULT_PALETTE))


# --------------------------------------------------------------------------
# internals
# --------------------------------------------------------------------------


def _header(palette: ThemePalette, what: str) -> str:
    return (
        f"# Ephemeros palette {palette.palette_id} ({palette.title}) -- {what}\n"
        "# Generated by ephemeros.palettes from the blueprint, do not hand-edit."
    )


def _css_header(palette: ThemePalette, what: str) -> str:
    return (
        f"/* Ephemeros palette {palette.palette_id} ({palette.title}) -- {what}\n"
        "   Generated by ephemeros.palettes from the blueprint, do not hand-edit. */\n"
    )


def _terminal_ramp(palette: ThemePalette) -> list[str]:
    """The sixteen ANSI slots: greys first, then the semantic colours."""

    if palette.is_light:
        normal_black = palette.shift("fg", 0.1)
        bright_black = palette.muted
        normal_white = palette.shift("bg", -0.35)
    else:
        normal_black = palette.shift("bg", 0.28)
        bright_black = palette.muted
        normal_white = palette.shift("fg", -0.28)
    return [
        normal_black,
        palette.danger,
        palette.success,
        palette.warning,
        palette.accent,
        palette.secondary,
        palette.mix("accent", "success", 0.55),
        normal_white,
        bright_black,
        palette.shift("danger", 0.16),
        palette.shift("success", 0.16),
        palette.shift("warning", 0.16),
        palette.shift("accent", 0.2),
        palette.shift("secondary", 0.2),
        palette.mix("secondary", "success", 0.5),
        palette.shift("fg", 0.35 if palette.is_light else 0.6),
    ]


# --------------------------------------------------------------------------
# GNOME / GTK
# --------------------------------------------------------------------------


def render_gnome_css(palette: ThemePalette, what: str = "gtk-4.0") -> str:
    """Libadwaita colour overrides plus the rules GTK needs to honour them."""

    ink = "#ffffff" if palette.is_light else "#000000"
    shade = palette.mix("surface", ink, 0.08 if palette.is_light else 0.35)
    out = [
        _css_header(palette, what),
        "",
        f"@define-color base_color {palette.bg};",
        f"@define-color window_bg_color {palette.bg};",
        f"@define-color window_fg_color {palette.fg};",
        f"@define-color view_bg_color {palette.surface};",
        f"@define-color view_fg_color {palette.fg};",
        f"@define-color headerbar_bg_color {palette.surface};",
        f"@define-color headerbar_fg_color {palette.fg};",
        f"@define-color card_bg_color {palette.surface_alt};",
        f"@define-color card_fg_color {palette.fg};",
        f"@define-color popover_bg_color {palette.surface};",
        f"@define-color popover_fg_color {palette.fg};",
        f"@define-color accent_color {palette.accent};",
        f"@define-color accent_bg_color {palette.accent};",
        f"@define-color accent_fg_color {palette.selected_fg};",
        f"@define-color destructive_color {palette.danger};",
        f"@define-color warning_color {palette.warning};",
        f"@define-color success_color {palette.success};",
        f"@define-color borderline {palette.border};",
        f"@define-color mutedtext {palette.muted};",
        f"@define-color shaded {shade};",
        "",
        "window {",
        "    background-color: @window_bg_color;",
        "    color: @window_fg_color;",
        "}",
        "",
        "headerbar {",
        "    background-color: @headerbar_bg_color;",
        "    color: @headerbar_fg_color;",
        "    border-bottom: 1px solid @borderline;",
        "    border-radius: 12px;",
        "    font-weight: 600;",
        "}",
        "",
        "entry,",
        "textview,",
        "treeview.view {",
        "    background-color: @view_bg_color;",
        "    color: @view_fg_color;",
        "    border-radius: 10px;",
        "}",
        "",
        "button {",
        "    border-radius: 10px;",
        "    border: 1px solid @borderline;",
        "}",
        "",
        "button.suggested-action {",
        "    background-color: @accent_bg_color;",
        "    color: @accent_fg_color;",
        "    border: none;",
        "}",
        "",
        "popover,",
        "menu {",
        "    background-color: @popover_bg_color;",
        "    color: @popover_fg_color;",
        "}",
        "",
        "row:selected,",
        "treeview.view:selected {",
        "    background-color: @accent_bg_color;",
        "    color: @accent_fg_color;",
        "}",
        "",
        ".osd,",
        "tooltip.background {",
        "    background-color: @shaded;",
        "    color: @window_fg_color;",
        "}",
        "",
    ]
    return "\n".join(out)


def render_gnome_dconf(palette: ThemePalette, what: str = "gnome") -> str:
    """A ``dconf load`` fragment: theme, typography, workspaces, night light."""

    scheme = "prefer-light" if palette.is_light else "prefer-dark"
    temperature = 4000 if palette.is_light else 3400
    out = [
        _header(palette, what),
        "",
        "[org/gnome/desktop/interface]",
        f"color-scheme='{scheme}'",
        "gtk-theme='Adwaita'",
        "icon-theme='Adwaita'",
        "cursor-theme='Adwaita'",
        f"font-name='{FONT_STACK} 11'",
        f"document-font-name='{FONT_STACK} 11'",
        f"monospace-font-name='{FONT_STACK} 11'",
        "text-scaling-factor=1.0",
        "enable-animations=false",
        "show-battery-percentage=true",
        "clock-show-seconds=false",
        "cursor-size=24",
        "",
        "[org/gnome/desktop/wm/preferences]",
        "button-layout='appmenu:minimize,maximize,close'",
        f"titlebar-font='{FONT_STACK} Bold 11'",
        "num-workspaces=6",
        "",
        "[org/gnome/desktop/wm/keybindings]",
        "switch-to-workspace-1=['<Super>1']",
        "switch-to-workspace-2=['<Super>2']",
        "switch-to-workspace-3=['<Super>3']",
        "switch-to-workspace-4=['<Super>4']",
        "close=['<Super>q']",
        "",
        "[org/gnome/shell/keybindings]",
        "toggle-message-tray=['<Super>n']",
        "",
        "[org/gnome/mutter]",
        "experimental-features=['scale-monitor-framebuffer']",
        "dynamic-tracker=false",
        "",
        "[org/gnome/settings-daemon/plugins/color]",
        "night-light-schedule-automatic=false",
        "night-light-schedule-from=21.0",
        "night-light-schedule-to=7.0",
        f"night-light-temperature=uint32 {temperature}",
        "",
        "[org/gnome/shell]",
        "disable-user-extensions=false",
        "favorite-apps=['kitty.desktop', 'org.gnome.Nautilus.desktop']",
        "",
    ]
    return "\n".join(out)


# --------------------------------------------------------------------------
# KDE Plasma
# --------------------------------------------------------------------------


def _kde_common(palette: ThemePalette) -> list[str]:
    return [
        "[ColorEffects:Disabled]",
        f"Color={palette.triple('muted')}",
        "ColorAmount=0.1",
        "ColorEffect=0",
        "ContrastAmount=0.45",
        "ContrastEffect=1",
        "IntensityAmount=0.1",
        "IntensityEffect=2",
        "",
        "[ColorEffects:Inactive]",
        f"Color={palette.triple('surface_alt')}",
        "ColorAmount=0.02",
        "ColorEffect=2",
        "ContrastAmount=0.1",
        "ContrastEffect=2",
        "Enable=false",
        "IntensityAmount=0",
        "IntensityEffect=0",
        "",
        "[Colors]",
        f"BackgroundAlternate={palette.triple('surface')}",
        f"BackgroundNormal={palette.triple('bg')}",
        f"DecorationFocus={palette.triple('accent')}",
        f"DecorationHover={palette.triple('secondary')}",
        f"ForegroundActive={palette.triple('accent')}",
        f"ForegroundDefine={palette.triple('secondary')}",
        f"ForegroundInactive={palette.triple('muted')}",
        f"ForegroundLink={palette.triple('accent')}",
        f"ForegroundNegative={palette.triple('danger')}",
        f"ForegroundNeutral={palette.triple('warning')}",
        f"ForegroundPositive={palette.triple('success')}",
        f"ForegroundVisited={palette.triple('secondary')}",
        "",
    ]


def render_kde_colors(palette: ThemePalette) -> str:
    """A KDE ``.colors`` scheme, the colour half of ``kdeglobals``."""

    out = _kde_common(palette) + [
        "[General]",
        f"ColorScheme=ephemeros-{palette.palette_id}",
        f"Name={palette.title}",
        "shadeSystemFont=None",
        "",
        "[WM]",
        f"ActiveBackground={palette.triple('surface')}",
        f"ActiveBlend={palette.triple('accent')}",
        f"ActiveForeground={palette.triple('fg')}",
        f"ActiveTitle1={palette.triple('surface_alt')}",
        f"ActiveTitle2={palette.triple('border')}",
        f"InactiveBackground={palette.triple('bg')}",
        f"InactiveBlend={palette.triple('muted')}",
        f"InactiveForeground={palette.triple('muted')}",
        f"InactiveTitle1={palette.triple('bg')}",
        f"InactiveTitle2={palette.triple('surface_alt')}",
        "",
    ]
    return "\n".join(out)


def render_kde_kdeglobals(palette: ThemePalette) -> str:
    """``~/.config/kdeglobals``: colour scheme, fonts, window decorations."""

    out = [
        _header(palette, "plasma / kdeglobals"),
        "",
        "[General]",
        f"ColorScheme=ephemeros-{palette.palette_id}",
        "TerminalCommand=kitty",
        "XftAntialias=true",
        "XftHintStyle=hintslight,hinting",
        "XftRGBA=rgb",
        f"font={FONT_STACK},11,-1,5,50,0,0,0,0,0",
        f"menuFont={FONT_STACK},10,-1,5,50,0,0,0,0,0",
        f"smallestReadableFont={FONT_STACK},8,-1,5,50,0,0,0,0,0",
        "",
    ] + _kde_common(palette) + [
        "[KDE]",
        "contrast=7",
        "widgetStyle=Breeze",
        "",
        "[KWin]",
        "blurBackgroundEnabled=true",
        "borderActiveFade=100",
        "",
        "[WM]",
        f"ActiveColorScheme=ephemeros-{palette.palette_id}",
        f"InactiveColorScheme=ephemeros-{palette.palette_id}",
        "BorderSizeActive=1",
        "BorderSizeInactive=1",
        "ShadowStrength=64",
        "TitleAlignment=Center",
        "",
    ]
    return "\n".join(out)


def render_kvantum_kvconfig(palette: ThemePalette) -> str:
    """A Kvantum theme that re-tints Breeze rather than shipping artwork."""

    out = [
        _header(palette, "kvantum"),
        "",
        "[General]",
        "X11DragAndDropMenusToFirefox=false",
        "AnimateToolButtonPause=false",
        "PreferCompilerButton=false",
        "KvantumCompat=true",
        f"MenuShadowColor={palette.shadow},115",
        f"WindowShadowColor={palette.shadow},128",
        f"ToolTipShadowColor={palette.shadow},102",
        f"ComboBoxShadow={palette.shadow},102",
        f"WindowShapeColor={palette.bg}",
        "MenuBlur=32",
        "ToolbarBlur=32",
        "ToolTipBlur=32",
        "ComboBoxBlur=32",
        "MenuBarBlur=32",
        "MenuItemsHaveBlur=true",
        "MenuShadow=1",
        "Hacks=menuInApplauncher",
        "",
        "[WM]",
        f"ActiveShadowColor={palette.shadow},140",
        f"InactiveShadowColor={palette.shadow},90",
        f"ActiveTextColor={palette.fg}",
        f"InactiveTextColor={palette.muted}",
        f"MenuFrameHeight=28",
        "",
    ]
    return "\n".join(out)


def render_konsole_colorscheme(palette: ThemePalette) -> str:
    """A Konsole ``.colorscheme`` with the palette mapped onto the ANSI slots."""

    out = [
        _header(palette, "konsole"),
        "",
        "[General]",
        f"Name=Ephemeros {palette.title}",
        "Description=",
        "Alias=",
        "",
        "[Background]",
        f"Color={palette.triple('bg')}",
        "ColorType=Color16",
        "Opacity=255",
        "",
        "[Foreground]",
        f"Color={palette.triple('fg')}",
        "ColorType=Color16",
        "",
        "[Cursor]",
        f"Color={palette.triple('accent')}",
        "ColorType=Color16",
        "",
        "[Selection]",
        f"Color={palette.triple('accent')}",
        "ColorType=Color16",
        "",
        "[BoldText]",
        "Color=UseSelectionColor",
        "",
    ]
    for index, colour in enumerate(_terminal_ramp(palette)):
        red, green, blue = hex_to_rgb(colour)
        out.append(f"[Color{index}]")
        out.append(f"Color={red},{green},{blue}")
        out.append("")
    return "\n".join(out)


# --------------------------------------------------------------------------
# terminal, bar, launcher
# --------------------------------------------------------------------------


def render_kitty_colors(palette: ThemePalette, what: str = "kitty") -> str:
    """The colour half of a kitty config (no fonts, no keybinds)."""

    out = [
        _header(palette, f"kitty / {what}"),
        "",
        f"background {palette.bg}",
        f"foreground {palette.fg}",
        f"selection_background {palette.accent}",
        f"selection_foreground {palette.selected_fg}",
        f"cursor {palette.accent}",
        f"cursor_text_color {palette.selected_fg}",
        f"url_color {palette.secondary}",
        f"active_border_color {palette.accent}",
        f"inactive_border_color {palette.border}",
        f"active_tab_background {palette.surface}",
        f"active_tab_foreground {palette.fg}",
        f"inactive_tab_background {palette.bg}",
        f"inactive_tab_foreground {palette.muted}",
        f"bell_border_color {palette.warning}",
        f"error_bg {palette.danger}",
        f"error_fg {palette.selected_fg}",
        f"warn_bg {palette.warning}",
        f"warn_fg {palette.selected_fg}",
        "",
    ]
    out += [f"color{index} {colour}" for index, colour in enumerate(_terminal_ramp(palette))]
    out.append("")
    return "\n".join(out)


def render_waybar_palette_css(palette: ThemePalette, what: str = "waybar") -> str:
    """The ``@define-color`` block a waybar ``style.css`` imports."""

    tint = palette.shift("surface", -0.08 if palette.is_light else 0.06)
    out = [
        _css_header(palette, what),
        "",
        f"@define-color bar_bg {palette.bg};",
        f"@define-color bar_surface {palette.surface};",
        f"@define-color bar_surface_alt {palette.surface_alt};",
        f"@define-color bar_border {palette.border};",
        f"@define-color bar_text {palette.fg};",
        f"@define-color bar_muted {palette.muted};",
        f"@define-color accent {palette.accent};",
        f"@define-color secondary {palette.secondary};",
        f"@define-color success {palette.success};",
        f"@define-color warning {palette.warning};",
        f"@define-color danger {palette.danger};",
        f"@define-color selected_fg {palette.selected_fg};",
        f"@define-color tint {tint};",
        "",
    ]
    return "\n".join(out)


def render_fuzzel_colors(palette: ThemePalette) -> str:
    """The ``[colors]`` section of a ``fuzzel.ini``."""

    out = [
        _header(palette, "fuzzel"),
        "",
        "[colors]",
        f"background={palette.bg}",
        f"text={palette.fg}",
        f"match={palette.secondary}",
        f"selection={palette.accent}",
        f"selection-match={palette.selected_fg}",
        f"selection-text={palette.selected_fg}",
        f"indicator={palette.danger}",
        f"highlight={palette.accent}",
        "",
    ]
    return "\n".join(out)

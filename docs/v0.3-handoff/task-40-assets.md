# Task T40-assets: 4-Palette Suite, Pure-Python GRUB Theme Assets, Work Overhaul & Curated Plain Hyprland (Refs #41)

Working directory: `/home/linear/Documents/AntigravityWorkspace/arch-ephemeros`

## Scope & Owned Files
Create/edit ONLY these files:
- `src/ephemeros/palettes.py` (new)
- `src/ephemeros/grub_assets.py` (new)
- `scripts/render_grub_assets.py` (new)
- `system/grub/themes/**` (regenerated bespoke `ephemeros-unified/` and/or palette theme assets + `theme.txt`)
- `blueprint-template/presets/work/**`
- `blueprint-template/presets/plain-hyprland/**`

CRITICAL: Do NOT edit `tests/test_blueprint_template.py`, `src/ephemeros/themes.py`, or `blueprint-template/presets/casual/**` (those belong to `T40-wire` in Layer 2). Read `tests/test_blueprint_template.py` and `blueprint-template/presets/work/` + `plain-hyprland/` first so every syntax guard (`SecretGuardTests`, `DotfileSyntaxTests`, `PresetSchemaTests`, `WorkPresetTests`) is respected! Notice `SecretGuardTests` FORBIDS `"mzradicka"`, `"linear"`, emails, and tokens inside `blueprint-template/**`.

## Exact Requirements
1. **`src/ephemeros/palettes.py`:**
   Define dataclass `ThemePalette` + `THEME_PALETTES` (`dict[str, ThemePalette]`) + `get_palette(palette_id: str | None) -> ThemePalette` + `list_palettes() -> list[ThemePalette]`:
   - `editorial-light` (`is_light=True`, `#f6f3ec` bg, `#ebe5d9` surface, `#dfd7c7` surface_alt, `#cfc5b2` border, `#1f2428` fg, `#5c636a` muted, `#1e4fd6` accent, `#b84a27` secondary, `#ffffff` selected_fg, `#227a4b` success, `#a6680c` warning, `#c2362b` danger)
   - `nordic-frost` (`is_light=False`, `#161b22` bg, `#1f2630` surface, `#27303d` surface_alt, `#364254` border, `#e5ecf4` fg, `#93a4b8` muted, `#6cc4e8` accent, `#8fa8d6` secondary, `#0b1117` selected_fg, `#5ec492` success, `#e0b25c` warning, `#e06c75` danger)
   - `terracotta-warm` (`is_light=False`, `#1b1512` bg, `#271e19` surface, `#332720` surface_alt, `#4a382e` border, `#f3e7dc` fg, `#b89f8d` muted, `#e06d44` accent, `#ebb05d` secondary, `#170e0a` selected_fg, `#7fb872` success, `#ebb05d` warning, `#e05656` danger)
   - `midnight-indigo` (`is_light=False`, `#0f1021` bg, `#181a33` surface, `#222547` surface_alt, `#343866` border, `#e8eaf8` fg, `#979cc4` muted, `#7c74ff` accent, `#4ad4c5` secondary, `#090a16` selected_fg, `#4ad4c5` success, `#f0b865` warning, `#f26b8a` danger)
   Add palette renderer functions producing clean theme configs for `work` / `plain-hyprland` / runtime switching (`render_gnome_css`, `render_gnome_dconf`, `render_kde_colors`, `render_kvantum_kvconfig`, `render_konsole_colorscheme`, `render_kitty_colors`, `render_waybar_palette_css`, `render_fuzzel_colors`).

2. **`src/ephemeros/grub_assets.py` & `scripts/render_grub_assets.py`:**
   - Pure-Python stdlib (`zlib`, `struct`, `math`) PNG & valid PFF2 (`.pf2`) bitmap font generator with ZERO external dependencies (`Pillow` NOT required!):
     - `write_png_rgba(path, width, height, rgba_bytes)` -> valid PNG (`\x89PNG\r\n\x1a\n`).
     - `render_grub_assets(theme_dir: Path, palette: ThemePalette, *, width: int = 1280, height: int = 720) -> list[Path]`:
       Creates genuinely pretty, refined assets matching `palette`:
       - `background.png` (subtle multi-stop mesh/aurora gradient with geometric topographic/grid rings & soft corner glow, editorial-clean light or atmospheric dark matching `palette.is_light`)
       - `logo.png` (crisp vector-rasterized geometric Arch Ephemeros prism/layered-snapshot mark at top)
       - 9-slice `panel_*.png` (`panel_nw.png`, `panel_n.png`, `panel_ne.png`, `panel_w.png`, `panel_c.png`, `panel_e.png`, `panel_sw.png`, `panel_s.png`, `panel_se.png` — rounded frosted card with 1px tinted border)
       - 9-slice `select_*.png` (`select_nw.png`, `select_n.png`, `select_ne.png`, `select_w.png`, `select_c.png`, `select_e.png`, `select_sw.png`, `select_s.png`, `select_se.png` — crisp rounded accent highlight pill!)
       - `ephemeros.pf2` (or use `grub-mkfont` when available with clean stdlib PFF2 ASCII 32..126 glyph fallback using `FILE` -> `PFF2`, `NAME`, `FAMI`, `WEIG`, `SLAN`, `PTSZ`, `MAXW`, `MAXH`, `ASCE`, `DESC`, `CHIX`, `DATA` sections so GRUB never falls back to microscopic/missing font!). Check GRUB PFF2 binary format carefully (`PFF2` section lengths/big-endian structs)!
     - `render_wallpaper_png(dest: Path, palette: ThemePalette, *, width: int = 1920, height: int = 1080) -> Path` for desktop/SDDM offline wallpaper fallback!
   - `scripts/render_grub_assets.py`:
     - No args: writes regenerated `system/grub/themes/ephemeros-unified/` (`nordic-frost` default) + clean `theme.txt` using `panel_*.png`, `select_*.png`, `logo.png`, `background.png`, `ephemeros.pf2` (ZERO semicolons `;`, strictly valid GNU GRUB2 `gfxmenu` directives!).
     - `--palette <id>` / `--out <dir>` / `--check` (`--check` renders into temp dir and verifies all expected PNGs + valid PNG header + non-zero `ephemeros.pf2` + `theme.txt` free of `;`).
   - Run `scripts/render_grub_assets.py` so `system/grub/themes/ephemeros-unified/` is committed fresh and up to date!

3. **`blueprint-template/presets/work/` Overhaul:**
   - Read existing `blueprint-template/presets/work/preset.yaml` and existing dot packages first!
   - Keep `preset.yaml` schema valid and include packages for GNOME, KDE Plasma, Focus Niri, Focus Hyprland (check existing packages and enrich cleanly with `niri`, `hyprland`, `waybar`, `fuzzel`, `mako`, `kitty`, `swww`, `wl-clipboard`, `gnome-shell`, `gnome-tweaks`, `plasma-desktop`, `kvantum`, `konsole`, `dolphin`).
   - Configure `shell_variants` inside `work/preset.yaml`:
     - `gnome`: session `gnome`, custom-themed GNOME (not Catppuccin Mocha/dark-only! Use `nordic-frost` + `editorial-light` friendly Libadwaita/GTK4 custom overrides, `dconf`/gsettings drop-in script/ini, top-bar typography, clean workspace/font setup, kitty + git).
     - `plasma`: session `plasma`, custom KDE Plasma look (Breeze/Kvantum + `kdeglobals` + custom `.colors` + Konsole colorscheme + panel geometry matching `nordic-frost`, with editorial/frost accent tokens rather than generic mocha).
     - `focus-niri`: session `niri`, **integrating `focus-niri` cleanly into `work`!** Copy/enhance the full `focus-niri` dotfiles (`niri`, `waybar`, `fuzzel`, `mako`, `kitty`, `nvim`, `tmux`, `git`) and restyle them around the custom `nordic-frost` + light/dark adaptive palette tokens (NOT Catppuccin Mocha!). Validate `config.kdl` balanced braces, `waybar` valid JSONC, valid CSS!
     - `focus-hyprland`: session `hyprland`, **NEW focus tiling workstation variant!** Uses Hyprland (`hyprland.lua` with `hl.config`/`hl.bind` for 0.57+ AND `hyprland.conf`), clean distraction-free dwindle/master workflow, matching `waybar`, `fuzzel`, `mako`, `kitty`, `nvim`, `tmux`, `git` with cohesive `nordic-frost` styling!
   - Keep `default_session: "gnome"` or `"plasma"` or keep existing `work` tests satisfied — check `tests/test_blueprint_template.py` first to be 100% certain!

4. **`blueprint-template/presets/plain-hyprland/` Upgrade:**
   - Replace bare yellow-warning stock feel with a **curated, clean minimal setup** (NOT 100% raw stock!):
     - Valid `hyprland.lua` (Hyprland 0.57+ `hl.config`/`hl.bind`/`hl.on` with clean layout, keybinds Super+Return kitty, Super+D fuzzel, Super+Q killactive, workspaces 1..9, startup bar+wallpaper) + matching `hyprland.conf`.
     - Minimal crisp `waybar` (workspaces + title + clock + network/audio), `fuzzel`, `kitty`, `dunst`/`mako` (keep package list lean and matching `preset.yaml`).

## Verification & Commit
Run exact gate:
```bash
cd /home/linear/Documents/AntigravityWorkspace/arch-ephemeros
PYTHONPATH=src python3 scripts/render_grub_assets.py
python3 -m compileall -q src/ephemeros/palettes.py src/ephemeros/grub_assets.py scripts/render_grub_assets.py
PYTHONPATH=src python3 scripts/render_grub_assets.py --check
PYTHONPATH=src python3 -m unittest tests.test_blueprint_template -k "work or plain_hyprland or DotfileSyntax or SecretGuard" -v
```
When all tests pass, stage ONLY your owned files and commit:
`feat(themes): add 4-palette engine, bespoke GRUB assets, curated plain-hyprland, and work focus variants (Refs #41)`

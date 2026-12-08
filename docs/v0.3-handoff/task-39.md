# Task T39-repo: Create New Public Repo mzradicka/ephemeros-dots + Settings Manager (Refs #40)

Working directory: `/home/linear/Documents/AntigravityWorkspace/ephemeros-dots`

## Scope & Owned Files
Create a brand-new standalone repository at `/home/linear/Documents/AntigravityWorkspace/ephemeros-dots` (check first if it exists; initialize git cleanly on `main` branch if new, add `.gitignore`, `LICENSE` MIT, `README.md`, `pyproject.toml`, `install.sh`, `src/ephemeros_dots/...`, `dots/...`, `system/desktop/ephemeros-dots-settings.desktop`, `tests/...`).

## Vision & Architecture
Build **Ephemeros Dots** — a best-of-both-worlds hybrid combining:
- **Caelestia** vibes: crisp floating pill modules in Waybar (workspaces, window title, clock/calendar, audio/network/battery/quick-settings button), cohesive SwayNC control center / notification drawer, Fuzzel top-center pill launcher, smooth Wlogout glass grid.
- **Lucid** ergonomics: subtle frosted glass geometry (`blur`, clean 1px tinted borders, balanced gaps & rounding), smooth fluid animations in Hyprland, sleek column focus indicators in Niri, and an intuitive **Lucid-inspired Settings Manager (`ephemeros-dots-settings`)** where look & commands/keybinds can be edited live!

CRITICAL: Must work seamlessly across **BOTH Hyprland (`hyprland.lua` for 0.57+ AND `hyprland.conf`) AND Niri (`config.kdl`)** with parity keybinds, unified palette tokens, and shared Waybar/Fuzzel/SwayNC/Kitty/Wlogout styling!

## Exact Components to Build
1. **`pyproject.toml` + `src/ephemeros_dots/`**:
   - Python >= 3.11 package (`setuptools`), dependencies minimal (`PyYAML>=6.0` optional or pure JSON config so zero heavy deps), optional `gui = ["PySide6>=6.6"]`.
   - Scripts:
     - `ephemeros-dotsctl = "ephemeros_dots.cli:main"`
     - `ephemeros-dots-settings = "ephemeros_dots.settings_gui:main"`

2. **`src/ephemeros_dots/palettes.py`**:
   Match all 4 non-mocha custom palettes cleanly:
   - `editorial-light` (Warm Ivory `#f6f3ec`, Deep Ink `#1f2428`, Cobalt `#1e4fd6`, Terracotta `#b84a27`, `is_light=True`)
   - `nordic-frost` (Fjord Slate `#161b22`, Frost Mist `#e5ecf4`, Glacier Cyan `#6cc4e8`, Periwinkle `#8fa8d6`, `is_light=False`)
   - `terracotta-warm` (Espresso Umber `#1b1512`, Parchment `#f3e7dc`, Terracotta `#e06d44`, Amber `#ebb05d`, `is_light=False`)
   - `midnight-indigo` (Midnight `#0f1021`, Lavender `#e8eaf8`, Electric Indigo `#7c74ff`, Mint `#4ad4c5`, `is_light=False`)
   Include font, radius, gaps, blur, opacity tokens + wallpaper hex generator/SVG-to-PNG crisp gradient wallpaper helper (`render_wallpaper_png`) so wallpapers always exist offline with zero external network required!

3. **`src/ephemeros_dots/schema.py`**:
   - Config JSON (`~/.config/ephemeros-dots/config.json`) with clean validation (`DotsValidationError`):
     - `look`: `palette` (`nordic-frost` default), `accent` (hex override or empty = palette accent), `opacity` (`0.6`..`1.0`), `radius` (`0`..`24`), `gaps_in` (`0`..`24`), `gaps_out` (`0`..`32`), `border_size` (`1`..`4`), `blur` (`bool`), `font` (`"JetBrainsMono Nerd Font"`), `ui_font` (`"Inter"`), `wallpaper` (`""` or path)
     - `commands`: `terminal` (`"kitty"`), `launcher` (`"fuzzel"`), `browser` (`"firefox"`), `files` (`"thunar"`), `notifications` (`"swaync-client -t -sw"`), `logout` (`"wlogout"`), `screenshot` (`'grim -g "$(slurp)" - | wl-copy'`), `lock` (`"hyprlock"`), `settings` (`"ephemeros-dots-settings"`), `control_center` (`"ephemeros-ui"`)
     - `keybinds`: editable list of `{id, label, mod, key, command_key}` (default bindings matching both Hyprland and Niri: Super+Return terminal, Super+D / Super+Space launcher, Super+B browser, Super+E files, Super+Q close, Super+Shift+S screenshot, Super+N notifications, Super+Comma settings, Super+Shift+C control_center, Super+Escape logout, workspaces 1..9).

4. **`src/ephemeros_dots/renderers.py`**:
   Deterministically render complete ready-to-run dotfiles from config into `dots/` or `~/.config/ephemeros-dots/rendered/` for:
   - `hypr/.config/hypr/hyprland.lua` (valid Lua using `hl.config`, `hl.bind`, `hl.on`, etc. for Hyprland 0.57+)
   - `hypr/.config/hypr/hyprland.conf` (compatible fallback for Hyprland <=0.56)
   - `niri/.config/niri/config.kdl` (valid KDL with matching binds, layout focus-ring/border colors, animations, spawn-at-startup waybar/swaync/swww, pillar spacing, window rules)
   - `waybar/.config/waybar/config.jsonc` + `style.css` (Caelestia floating pills + Lucid translucent frosted surface; includes BOTH `hyprland/workspaces` AND `niri/workspaces` so the exact same bar works cleanly under whichever compositor is active!)
   - `fuzzel/.config/fuzzel/fuzzel.ini` (matching palette + rounded pill + prompt)
   - `swaync/.config/swaync/config.json` + `style.css` (quick toggles + media + crisp theme colors)
   - `kitty/.config/kitty/kitty.conf` (cursor, ANSI 16 colors harmonizing with light/dark palette, padding, opacity)
   - `wlogout/.config/wlogout/layout` + `style.css`
   - GTK/Qt look helpers (`~/.config/gtk-3.0/settings.ini`, `~/.config/gtk-4.0/gtk.css`) + generated offline PNG wallpaper (`wallpaper.png`).

5. **`src/ephemeros_dots/stow.py` + `reload.py`**:
   - Atomic symlink/copy deployer with backup journal at `~/.local/state/ephemeros-dots/state.json` + `reset` restore.
   - `reload.py`: detects active Hyprland (`HYPRLAND_INSTANCE_SIGNATURE`) and/or Niri (`NIRI_SOCKET`), triggers `hyprctl reload` / `niri msg action load-config-file`, reloads `waybar`, `swaync-client -rs -R`, `swww img` without crashing if run offline/headless (`dry_run=True` or no sockets).

6. **`src/ephemeros_dots/cli.py` (`ephemeros-dotsctl`)**:
   - Supports `--json` envelope (`{"ok": true/false, "command": ..., "data": ...}`) + `--dry-run`, `--home`, `--config`, `--state-dir`, `--no-reload`.
   - Subcommands: `apply`, `palette list|set <id>`, `set <section.key> <val>`, `bind list|set <id> <mod> <key> <command_key>`, `status`, `reset`, `reload`.

7. **`src/ephemeros_dots/settings_gui.py` (`ephemeros-dots-settings`)**:
   - Sleek PySide6 Settings app inspired by Lucid Settings:
     - Adapts its own QSS live to the selected 4-palette theme!
     - **Look Tab**: 4 clickable palette swatch cards (`Editorial Light`, `Nordic Frost`, `Terracotta Warm`, `Midnight Indigo`), accent color picker/hex input, opacity slider, corner radius spin, inner/outer gaps spins, border spin, blur toggle, font & wallpaper selector + live preview swatch strip.
     - **Commands & Keybinds Tab**: editable command rows (`terminal`, `launcher`, `browser`, `files`, `screenshot`, `lock`, `settings`, `control_center`, etc.) + interactive keybind table (`Action`, `Mod`, `Key`, `Command Key`) + Reset Defaults + `Apply & Live Reload` button.
     - Testable cleanly with `QT_QPA_PLATFORM=offscreen`.

8. **Pre-rendered `dots/` tree + `install.sh` + `system/desktop/ephemeros-dots-settings.desktop`**:
   - Include pre-rendered `nordic-frost` defaults under `dots/{hypr,niri,waybar,fuzzel,swaync,kitty,wlogout}/...` so tools like Stow or `arch-ephemeros` `apply_dots` can consume `dots/` directly too!
   - `install.sh`: `--dry-run`, `--apply`, `--compositor <auto|hyprland|niri|both>`, `--palette <id>`, `--bin-dir`, `--prefix` — installs package into `~/.local/share/ephemeros-dots/venv`, links `ephemeros-dotsctl` & `ephemeros-dots-settings`, installs `.desktop` launcher.

9. **`tests/`**:
   - Comprehensive unittest coverage (`tests/test_palettes_and_renderers.py`, `tests/test_cli_and_stow.py`, `tests/test_settings_gui.py`): verifies Hyprland Lua balanced braces + `hl.config`, valid Niri KDL balanced braces, valid JSONC/CSS, config edits regenerating both Hyprland and Niri outputs, Stow apply+backup+reset round-trip, `--json` CLI commands, and PySide6 Settings GUI instantiation & apply flow under `QT_QPA_PLATFORM=offscreen`.

## Verification & Commit
Run exact gate:
```bash
cd /home/linear/Documents/AntigravityWorkspace/ephemeros-dots
bash -n install.sh
python3 -m compileall -q src tests
QT_QPA_PLATFORM=offscreen PYTHONPATH=src python3 -m unittest discover -s tests -v
bash install.sh --dry-run
```
Ensure zero secret/token strings anywhere, clean `.gitignore` (`__pycache__/`, `*.pyc`, `.venv/`, `build/`, `dist/`, `*.egg-info/`), commit cleanly on `main`:
`feat: initial ephemeros-dots Caelestia+Lucid dual-compositor dotfiles and settings manager`

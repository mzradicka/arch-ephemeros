# arch-ephemeros v0.3.0 + ephemeros-dots — Architectural Specification

## 1. Goal & Invariants

**Goal:** Deliver `arch-ephemeros` `v0.3.0` and the new public sibling repository `mzradicka/ephemeros-dots`, fixing unprivileged CLI/Control Center permission and session-switching bugs (`#38`), launching the dual-compositor `ephemeros-dots` (Caelestia + Lucid) suite (`#40`), introducing a custom 4-palette theme suite + bespoke pure-Python GRUB gfxmenu theme + `work` overhaul + curated `plain-hyprland` (`#41`), redesigning the PySide6 Control Center & `TutorialDialog` (`#39`), shipping a Calamares-grade Wayland graphical live ISO installer (`#42`), and publishing clean release notes, real VM screenshots, and human-voiced documentation (`#43`).

### Hard Invariants (Must Never Break)
1. **Plain Arch Core:** Zero CachyOS, Garuda, or third-party vendor repositories/kernels in `iso/packages.x86_64`, `iso/pacman.conf`, `blueprint-template/base.yaml`, or `scripts/bootstrap.sh`. Standard `core`/`extra` (+ `paru` AUR in blueprint) only.
2. **Atomic Btrfs Subvolume Model:** Preserve `@golden-root` / `@golden-home` (immutable baselines), `@presets/<name>-{root,home}`, `@live-root` / `@live-home` (disposable CoW snapshots), and `@persist` (`/persist`). Early-boot reset hook (`system/mkinitcpio/hooks/ephemeros`) refuses reset if either baseline subvolume is missing.
3. **Zero Credential Leaks:**
   - `ephemeros-ctl link-account --show` and `ephemeros-ctl status` never read/emit tokens (`ghp_`, `gho_`, `github_pat_`, PEM keys).
   - `account.yaml` stays strictly outside git/blueprint trees (`0o600` under `/persist/.state/account.yaml` or `~/.config/ephemeros/local/account.yaml`).
   - `blueprint-template/` MUST continue passing `tests/test_blueprint_template.py::SecretGuardTests` (`FORBIDDEN_STRINGS` including `"mzradicka"`, `"linear"`, email regex, PEM headers). Reference `ephemeros-dots` inside `blueprint-template/` via local command (`ephemeros-dotsctl`) rather than embedding personal GitHub handles.
4. **Headless Serial QEMU E2E Preservation:** `scripts/vm-test.sh --mode e2e` (`scripts/vm_serial_driver.py`) MUST continue working over `console=ttyS0,115200`:
   - `bootstrap.sh --disk /dev/vda --bootloader grub --preset casual --vm-serial --unattended` keeps identical CLI flags/semantics.
   - `casual` MUST retain `lucid` and `niri` shell variants alongside `ephemeros-dots` so Phase 6 (`dots apply --preset casual --variant lucid` -> `--variant niri` -> `dots reset`) passes.
   - `work` preset MUST remain at `blueprint-template/presets/work` so Phase 8 (`schedule-reset preset:work`) passes.
   - Wayland live GUI autostart in `iso/` MUST trigger ONLY on `/dev/tty1` when DRM exists and NOT on `/dev/ttyS0`.
5. **Commit Hygiene:** Every commit references its issue (`Refs #N` for partial layers, `Closes #N` for final task completion across `#38`..`#43`).

---

## 2. Task DAG (Strict Non-Overlapping File Ownership)

```
Layer 1 (Parallel)
 ├── T38-core       (Closes #38)
 ├── T39-repo       (Refs #40)
 └── T40-assets     (Refs #41)
        │
        ▼ (after Layer 1 merges)
Layer 2 (Parallel)
 ├── T40-wire       (Closes #41)  [depends: T38-core, T39-repo, T40-assets]
 ├── T41-gui        (Closes #39)  [depends: T38-core, T40-assets]
 └── T42-installer  (Closes #42)  [depends: T38-core, T39-repo, T40-assets]
        │
        ▼ (after Layer 2 merges)
Layer 3 (Sequential Sign-off)
 └── T43-release    (Closes #40, #43) [depends: T40-wire, T41-gui, T42-installer]
```

---

## 3. Pass/Fail Gates (Exit Code `0` Required)

### Per-Subtask Gates
- **`T38-core`:**
  ```bash
  cd /home/linear/Documents/AntigravityWorkspace/arch-ephemeros
  python3 -m compileall -q src/ephemeros tests
  QT_QPA_PLATFORM=offscreen PYTHONPATH=src python3 -m unittest \
    tests.test_packages tests.test_config tests.test_dotfiles tests.test_sessions tests.test_btrfs -v
  ```
- **`T39-repo`:**
  ```bash
  cd /home/linear/Documents/AntigravityWorkspace/ephemeros-dots
  bash -n install.sh
  python3 -m compileall -q src tests
  QT_QPA_PLATFORM=offscreen PYTHONPATH=src python3 -m unittest discover -s tests -v
  bash install.sh --dry-run
  ```
- **`T40-assets`:**
  ```bash
  cd /home/linear/Documents/AntigravityWorkspace/arch-ephemeros
  python3 -m compileall -q src/ephemeros/palettes.py src/ephemeros/grub_assets.py scripts/render_grub_assets.py
  PYTHONPATH=src python3 scripts/render_grub_assets.py --check
  PYTHONPATH=src python3 -m unittest tests.test_blueprint_template -k "work or plain_hyprland or DotfileSyntax or SecretGuard" -v
  ```
- **`T40-wire`:**
  ```bash
  cd /home/linear/Documents/AntigravityWorkspace/arch-ephemeros
  python3 -m compileall -q src tests
  QT_QPA_PLATFORM=offscreen PYTHONPATH=src python3 -m unittest \
    tests.test_themes tests.test_cli tests.test_blueprint_template -v
  ```
- **`T41-gui`:**
  ```bash
  cd /home/linear/Documents/AntigravityWorkspace/arch-ephemeros
  python3 -m compileall -q src/ephemeros/gui.py tests/test_gui.py
  QT_QPA_PLATFORM=offscreen PYTHONPATH=src python3 -m unittest tests.test_gui -v
  ```
- **`T42-installer`:**
  ```bash
  cd /home/linear/Documents/AntigravityWorkspace/arch-ephemeros
  python3 -m compileall -q src/ephemeros/installer_gui.py tests/test_installer_gui.py tests/test_iso_profile.py
  bash -n install.sh scripts/bootstrap.sh scripts/build-iso.sh \
    iso/profiledef.sh iso/airootfs/usr/local/bin/ephemeros-live-setup \
    iso/airootfs/usr/local/bin/ephemeros-live-gui
  bash scripts/build-iso.sh --check
  QT_QPA_PLATFORM=offscreen PYTHONPATH=src python3 -m unittest \
    tests.test_iso_profile tests.test_installer_gui tests.test_vm_harness -v
  ```

---

## 4. Contracts & Edge Cases

### 4.1 `ephemeros.packages` (`T38-core`)
```python
def get_installed_pacman(runner: CommandRunner) -> tuple[set[str], set[str]]:
    native_all = _names(runner.run(["pacman", "-Qqe"], check=True).stdout)
    res = runner.run(["pacman", "-Qqm"], check=False)
    if res.returncode == 0:
        foreign = _names(res.stdout)
    elif res.returncode == 1 and not (res.stderr or "").strip() and not (res.stdout or "").strip():
        foreign = set()
    else:
        raise CommandError(res)
    return native_all - foreign, foreign
```

### 4.2 `ephemeros.config` & `ephemeros.cli` Path/User Resolution (`T38-core`)
- `DEFAULT_ETC_BLUEPRINT_DIR = Path("/etc/ephemeros/blueprint")`
- `THEME_PALETTE_IDS = ("editorial-light", "nordic-frost", "terracotta-warm", "midnight-indigo")`
- `DEFAULT_THEME_PALETTE = "nordic-frost"`
- `resolve_blueprint_dir(explicit: Path | None = None, persist_dir: Path = DEFAULT_PERSIST_MOUNT) -> Path`
- `resolve_invoking_user(explicit_home: Path | None = None, *, base_username: str | None = None) -> tuple[Path, str | None, tuple[int, int] | None]`
- `resolve_dots_state_dir(home_dir: Path, persist_dir: Path = DEFAULT_PERSIST_MOUNT, *, env: Mapping[str, str] | None = None) -> Path`
- `--home` alias on `_global_flags()` (`dest="home_dir"`).
- `PermissionError` mapped to `EphemerosError(..., code="PERMISSION_DENIED")`.

### 4.3 `ephemeros.dotfiles`, `ephemeros.sessions`, `ephemeros.btrfs` (`T38-core`)
- `apply_dots(..., owner_ids: tuple[int, int] | None = None)`
- `reset_dots(..., owner_ids: tuple[int, int] | None = None)`
- `switch_session(..., owner_ids: tuple[int, int] | None = None)`
- `ensure_persist_shared_permissions(persist_dir: Path, username: str) -> list[Path]`
- `apply_dots` classifies ancestor directory symlinks cleanly per `conflict_policy`; `chown_tree_entry` applies `os.lchown` when `euid == 0` and `owner_ids` is set; `_resolve_variant_packages` handles empty `dot_packages` + populated `shell_variants`; `Context` aliases `focus-niri` to `("work", variant or "focus-niri")` when `presets/focus-niri` is absent; `reload_desktop` detects `/run/user/<pkexec_uid>/` Wayland/Hyprland/Niri sockets when running under `pkexec`.

### 4.4 `ephemeros.palettes`, `ephemeros.grub_assets`, `ephemeros.themes` (`T40-assets` + `T40-wire`)
- 4 palettes: `editorial-light`, `nordic-frost`, `terracotta-warm`, `midnight-indigo`.
- `grub_assets.render_grub_assets(theme_dir: Path, palette: ThemePalette, *, width: int = 1280, height: int = 720) -> list[Path]` produces pure-Python PNGs (`background.png`, `logo.png`, 9-slice `panel_*.png` & `select_*.png`) and valid PFF2 `ephemeros.pf2`, plus `render_wallpaper_png()`.
- No `;` in generated GRUB `theme.txt`.

### 4.5 `ephemeros-dots` (`T39-repo`)
- Dual-compositor Caelestia + Lucid dotfiles for Hyprland (`hyprland.lua` + `hyprland.conf`) and Niri (`config.kdl`) + shared `waybar`, `fuzzel`, `swaync`, `kitty`, `wlogout`.
- CLI `ephemeros-dotsctl` (`apply`, `palette list|set`, `set <key> <val>`, `bind list|set`, `status`, `reset`, `reload`) + PySide6 `ephemeros-dots-settings` (`Look` + `Commands & Keybinds` tabs).

### 4.6 `ephemeros.gui` (`T41-gui`)
- 5-section left nav rail (`nav_rail` + `section_stack`), `build_qss(palette_id)`, status pills, `launch_dots_settings_button`, `palette_combo` + `apply_palette_button`, `error_banner`, `log_drawer`, and 4-card `TutorialDialog` preserving existing `objectName`s.

### 4.7 `ephemeros.installer_gui` & Live ISO (`T42-installer`)
- 7-step PySide6 wizard (`parse_lsblk_json`, `password_strength`, `build_bootstrap_argv`), Wayland `labwc` autostart strictly on `/dev/tty1` when DRM exists (`ttyS0` remains headless bash).

# Changelog

All notable changes to this project are documented here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/) and this project
adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html) for its
CLI surface and blueprint schema.

## [Unreleased]

### Added

- Nothing yet. Add entries under `Unreleased` between releases.

## [0.3.0] - 2026-12-08

The usability, custom-theme, and graphical-installer release: Control Center commands and unprivileged permissions work cleanly out of the box, the entire UI/onboarding tour is redesigned, dual-compositor `ephemeros-dots` launches alongside a 4-palette non-mocha suite and bespoke GRUB theme, and the Live ISO boots directly into a Calamares-grade PySide6 installer.

### Added

- **Unified `ephemeros-dots` (Hyprland + Niri)** (`mzradicka/ephemeros-dots`): Caelestia + Lucid hybrid dotfiles shipped as the default `casual` shell variant with parity keybinds, dual-compositor Waybar, Fuzzel, SwayNC, Kitty, and `ephemeros-dots-settings` (live look/palette editor + editable commands & keybinds).
- **4-palette adaptive theme engine & custom GRUB theme** (`src/ephemeros/palettes.py`, `src/ephemeros/grub_assets.py`): `Editorial Light`, `Nordic Frost` (default), `Terracotta Warm`, and `Midnight Indigo` palettes rendered to pure-Python GRUB gfxmenu artwork (`background.png`, `logo.png`, 9-slice cards/highlight pills, tagged-section PFF2 font), SDDM, GTK 3/4, KDE/Kvantum/Konsole, Kitty, Waybar, and Fuzzel (`ephemeros-ctl theme list|status|apply`).
- **Integrated `work` preset & curated `plain-hyprland`**: `focus-niri` is integrated directly into `work` alongside new `focus-hyprland`, custom-themed `gnome` and `plasma` profiles; `plain-hyprland` now ships a clean curated minimal compositor setup instead of bare defaults.
- **Calamares-grade Live ISO graphical installer** (`src/ephemeros/installer_gui.py`, `ephemeros-installer`): 7-step PySide6 wizard (`Welcome`, `Region & Keyboard`, `Btrfs Storage`, `User Account`, `Preset & Palette`, `Summary`, `Live Install & Reboot`) autostarted inside a minimal `labwc` Wayland session on `tty1` while keeping headless `ttyS0` E2E intact.
- **Redesigned Control Center & Tutorial** (`src/ephemeros/gui.py`): 5-section navigation rail (`Overview`, `Sessions & Dots`, `Themes & Boot`, `Packages & Persistence`, `Updates & Sync`), live multi-palette QSS (`build_qss`), status pills, `ephemeros-dots-settings` launcher, actionable error banner + log drawer, and rebuilt 4-card `TutorialDialog`.

### Fixed

- `get_installed_pacman`: handle `pacman -Qqm` exit code `1` with zero foreign packages so `ephemeros-ctl diff` no longer fails on clean installs.
- Unprivileged `ephemeros-ctl status` & `dots apply`: degrade gracefully when `/mnt/ephemeros-top` is unmounted or unprivileged, preserve `wheel` `2775` permissions on shared blueprint/dots state dirs, and resolve the invoking user's `$HOME` (`PKEXEC_UID` / `SUDO_USER`) instead of `/root` on `pkexec session switch`.
- Switch `casual` wallpaper management from missing `swww`/AUR `wlogout` to official Arch `awww` (with `swww` fallback) and move `wlogout` to AUR.
- Fix Hyprland 0.57 `hl.curve` (2-point pairs), `hl.animation` (single table), `hl.layer_rule` (`match.namespace`) Lua API syntax and export `QT_QPA_PLATFORM="wayland;xcb"` system-wide.

### Changed

- Simplified GitHub Releases (`release.yml`) to attach focused artifacts (`.iso`, `.iso.sha256`, `install.sh`, `SHA256SUMS`) and pull release notes directly from this changelog.
- Updated README with real VM captures across GRUB, SDDM, `ephemeros-dots`, `ephemeros-ui`, `TutorialDialog`, `ephemeros-dots-settings`, and `ephemeros-installer`.

## [0.2.0] - 2026-12-08

The themed release: GRUB becomes the default bootloader with switchable
gfxmenu theme modes, the greeter becomes a swappable anime SDDM theme manager,
the blueprint template ships four fully-themed presets (`casual`, `work`,
`focus-niri`, `plain-hyprland`), sessions get a shared manager, and first-boot
onboarding gains a persistent opt-out tutorial.

### Added

**Bootloader & themes**

- GRUB entry generation (`src/ephemeros/btrfs.py`): `bootloader sync
  --type grub` renders `/boot/grub/ephemeros.cfg` (managed header, live/golden/
  preset menu entries with `--class`, microcode and `root=UUID=…
  rootflags=subvol=@live-root`), installs the `/etc/grub.d/42_ephemeros`
  snippet that sources it, and can run `grub-mkconfig -o /boot/grub/grub.cfg`
  (`--no-mkconfig` skips it, `--grub-etc-dir` relocates the snippet); `auto`
  detection now recognises a GRUB ESP.
- Switchable GRUB gfxmenu theme modes (`src/ephemeros/themes.py`):
  `ephemeros-ctl bootloader theme --mode preset-sync|unified [--preset … |
  --theme …]` renders `<boot>/grub/themes/ephemeros/theme.txt` +
  `ephemeros-theme.cfg` from `GRUB_PRESET_PALETTES` (golden/casual/work/
  focus-niri/plain-hyprland/unified), keeps `GRUB_THEME=` in
  `/etc/default/grub` in sync and persists the choice to
  `@persist/.state/grub_theme_mode` / `grub_theme_name`.
- Anime SDDM theme manager (`src/ephemeros/themes.py`): known themes
  `astronaut` ([Keyitdev/sddm-astronaut-theme](https://github.com/Keyitdev/sddm-astronaut-theme)),
  `qylock` ([Darkkal44/qylock](https://github.com/Darkkal44/qylock)) and
  `silent` ([uiriansan/SilentSDDM](https://github.com/uiriansan/SilentSDDM));
  `sddm list|status|install|switch` with `--offline` placeholders, bundled
  `Fonts/` copying, per-theme Qt6 dependency specs and a GreeterEnvironment
  for `silent`; activation writes `/etc/sddm.conf.d/10-ephemeros.conf` and
  journals the selection in `@persist/.state/sddm_theme`.
- Shared session manager (`src/ephemeros/sessions.py`): `session list` merges
  installed Wayland/X11 `.desktop` entries with preset-declared sessions;
  `session switch <id> [--preset … --variant …]` journals
  `@persist/.state/active_session`, mirrors SDDM's `[Last] Session=` in
  `state.conf` and re-stows the matching variant's dot packages with a live
  reload (`--no-dots`, `--no-reload`, `--sddm-state` available).
- Persistent-opt-out login tutorial (`src/ephemeros/gui.py`): four-page
  `TutorialDialog` welcome tour reachable via `ephemeros-ui --tutorial` or
  `--tutorial-autostart`, autostarted through
  `/etc/xdg/autostart/ephemeros-tutorial.desktop`; "Don't show at startup"
  writes `@persist/.state/tutorial_disabled` so the opt-out survives resets,
  and `ephemeros-ctl tutorial status|enable|disable` manages it from the CLI.
- Variant-aware dotfiles: `dots apply --variant <name>` links the shell
  variant's `dot_packages` and records `active_variant` in the journal; live
  reload now also covers Niri (`niri msg action load-config-file`,
  `waybar`/`swaybg`/`swaync`/`mako` restarts) and KDE (KWin reconfigure via
  `qdbus6`) / GNOME sessions, each probed by environment.
- `ephemeros-ctl status` additionally reports the tutorial opt-out, the active
  session and the GRUB mode / SDDM theme from `@persist`.

**Blueprint**

- Lean themed `base.yaml`: `bootloader: grub`, `grub_theme_mode: preset-sync`,
  `sddm_theme: astronaut`, `default_preset: casual`, `paru` (AUR), `grub`,
  `efibootmgr`, `sddm` and the Qt6 theme dependencies, expanded
  `protected_packages`.
- Four presets replace the old two: **`casual`** (Hyprland + Niri with the
  `lucid`, `caelestia` and `niri` shell variants delivered by
  `upstream_installers` incl. [caelestia-dots/shell](https://github.com/caelestia-dots/shell)),
  **`work`** (KDE Plasma / GNOME in Catppuccin Mocha Dark via Kvantum,
  Konsole, dconf and GTK overrides), **`focus-niri`** (scrolling-tiling Niri
  with mako, tmux, Neovim) and **`plain-hyprland`** (stock reference).
- `preset.yaml` schema gains `default_session`, `sessions`, `shell_variants`
  (`session`, `dot_packages`, `upstream_installer`, `description`) and
  `upstream_installers` (`name`, `repo`, `url`, `command`, `shell_variant`)
  (`src/ephemeros/config.py`).
- System assets: `system/sddm/10-ephemeros.conf`,
  `system/grub/themes/ephemeros-unified/theme.txt`,
  `system/xdg/ephemeros-tutorial.desktop`.

**Installer, bootstrap, ISO, VM harness**

- `bootstrap.sh` defaults to `--bootloader grub` + `--preset casual`, installs
  GRUB with `grub-install --no-nvram --removable` (standard *and* fallback EFI
  paths so OVMF without preserved NVRAM boots), seeds the GRUB theme assets,
  drops the SDDM drop-in, enables `sddm.service` + `graphical.target`, and
  installs the tutorial autostart entry.
- `install.sh` additionally installs the XDG autostart entry, the SDDM
  drop-in, the GRUB theme assets and the new systemd/initrd units.
- ISO profile bumped to `arch-ephemeros-0.2.0` (live env stays minimal: GRUB +
  `efibootmgr` join the installer tooling); `ephemeros-live-setup` defaults to
  `--bootloader grub`.
- QEMU E2E harness: the install phase runs `bootstrap.sh --bootloader grub
  --preset casual --vm-serial`; the disk phase asserts the GRUB layout
  (`grub.cfg`, `ephemeros.cfg`, `42_ephemeros`), the SDDM drop-in and the
  tutorial autostart file, hot-swaps `casual` variants (`lucid` → `niri`) via
  `dots apply --variant`, exercises `tutorial disable`, and after the
  `golden` and `preset:work` resets asserts the tutorial opt-out, persistent
  files and `~/.config` ownership survived.

### Changed

- Default reset/boot flow now leads with GRUB; `systemd-boot` and `limine`
  remain first-class (`bootloader sync --type …`, `base.yaml bootloader:`).
- `bootstrap.sh --bootloader` default is `grub` (was `systemd-boot`);
  `REQUIRED_PACKAGES` trimmed since the blueprint `base.yaml` now carries the
  desktop layer.
- Docs and showcase refresh for the themed presets and r/unixporn-inspired
  upstreams.

### Fixed

- `prepare_persist_dirs` now chowns intermediate home parent directories, so
  `~/.config` comes back owned by the user (with sane permissions) after a
  preset reset (verified in the VM E2E harness).

### Removed

- The `dev-work` preset from `blueprint-template/` — superseded by `work`,
  `casual` and `focus-niri`.

## [0.1.1] - 2026-12-07

Patch release for the ISO build path.

### Fixed

- `scripts/build-iso.sh` creates the `mkarchiso` work directory before
  building, so full ISO builds no longer fail on a missing `work/` path.

## [0.1.0] - 2026-12-07

First alpha release: a minimal plain-Arch + Hyprland workstation whose root and
home are disposable Btrfs snapshots, with a persistent `@persist` divide, live
preset swapping, and secret-free GitHub blueprint sync.

### Added

**Core and layout**

- `src/ephemeros/` package: `btrfs`, `config`, `dotfiles`, `github_sync`,
  `packages`, `runner`, `cli`, `gui` modules with Python ≥ 3.11, `PyYAML` as the
  only required dependency and `PySide6` as the optional `[gui]` extra.
- Btrfs volume manager: discovers `@golden-root`, `@golden-home`, `@presets/*`,
  `@live-root`, `@live-home`, `@persist`, and reports them for `status`;
  recursive subvolume deletion that clears nested children first.
- Boot-time reset scheduler writing `@persist/.state/reset_target`,
  `auto_reset`, `default_reset_target` and `active_baseline` atomically.
- `@persist` bind-mount model with always-on bindings plus user paths, and
  generated `persist.mount` / per-binding systemd `.mount` units.

**Early boot and system integration**

- `system/mkinitcpio/install/ephemeros` + `system/mkinitcpio/hooks/ephemeros`:
  the early-boot hook that snapshots the chosen baseline or preset into
  `@live-root`/`@live-home` before the real root is mounted, driven by the
  `ephemeros.reset=` and `ephemeros.auto=` kernel parameters and the persisted
  state, and which refuses to reset when a baseline is incomplete.
- systemd units: `ephemeros-persist-prepare.service`,
  `ephemeros-session-reset.service`, `ephemeros-updater.service` and a weekly
  `ephemeros-updater.timer`.
- polkit action `org.ephemeros.ctl.policy` for the `pkexec` bridge and the
  `ephemeros-ui.desktop` entry.
- Bootloader entry generation for `systemd-boot` (loader entries) and `limine`
  (managed block in `limine.conf`) with microcode and `rootflags=subvol=@live-root`.

**CLI**

- `ephemeros-ctl` with a strict `--json` envelope (`{"ok": true, "data": ...}` /
  `{"ok": false, "error": {...}}`) and global flags `--json`, `--dry-run`,
  `--config-dir`, `--persist-dir`, `--top-mount`, `--boot-dir`, `--home-dir`,
  `--state-dir`.
- Commands: `status`, `diff`, `reset`, `schedule-reset`, `rollback-golden`,
  `bootloader sync`, `persist list|add|remove|prepare|sync`,
  `dots apply|reset|diff|reload`, `pkg diff|clean|promote`, `update-golden`,
  `blueprint status|pull|push`, `github repos|status|clone`, `link-account`.

**Dotfiles and packages**

- Pure-Python, Stow-compatible dotfile engine: per-package trees mirrored onto
  `$HOME`, an `active-dots.json` journal so switching is reversible, conflict
  policies `backup|fail|overwrite`, backups instead of deletions, and live
  desktop reload via `hyprctl reload` plus a restart of running
  `waybar`/`hyprpaper`/`swaybg` daemons.
- Package layer for pacman/AUR/Flatpak: declared-vs-installed diff, ephemeral
  cleanup that respects `protected_packages`, `promote` writing decisions back to
  the blueprint, and offline `systemd-nspawn` update of `@golden-root` with
  rollback.

**GitHub sync and safety**

- Blueprint pull/push, remote repository listing, and `link-account` storing the
  identity in `/persist/.state/account.yaml` (`0600`, never in git) — tokens stay
  in `gh`/SSH, nothing sensitive is ever pushed.
- Secret gate on the push path (`SECRET_DETECTED`) covering secret-shaped
  filenames and credential patterns, run both before and after staging.

**Installer, ISO, VM harness**

- `install.sh`: curl-friendly, idempotent installer with `--repo-url`, `--ref`,
  `--prefix`, `--with-gui`, `--bootstrap`, `--dry-run`; creates a
  `--system-site-packages` venv, links entrypoints, and installs polkit/desktop/
  systemd files when run as root.
- `scripts/bootstrap.sh`: unattended disk bootstrap (GPT + 512 MiB FAT32 ESP +
  Btrfs), subvolume creation, pacstrap from the blueprint package set, user and
  locale setup, ephemeros install into `/opt/arch-ephemeros`, mkinitcpio hook
  wiring, `systemd-boot` or `limine` installation, persist/bootloader sync, and
  golden→live plus golden→preset snapshots; `--disk`, `--target`, `--user`,
  `--hostname`, `--bootloader`, `--blueprint`, `--preset`, `--auto-reset`,
  `--unattended`, `--dry-run`.
- `iso/` ArchISO profile overlay (autologin, motd, `ephemeros-live-setup`) and
  `scripts/build-iso.sh` with `--check`, `--out`, `--work`, `--version`; full
  builds stage upstream `releng`, overlay `iso/`, inject the repo into the
  airootfs and append a serial console for headless verification.
- `scripts/vm-test.sh` + `scripts/vm_serial_driver.py`: QEMU/KVM + OVMF harness
  with `--preflight`, `--mode iso|disk|e2e`, `--iso`, `--disk`, `--download-iso`,
  `--keep-artifacts`, `--no-kvm`, `--direct-kernel`, `--memory`, `--cpus`, driving
  the guest over a serial console (no SSH).

**GUI**

- `ephemeros-ui`: PySide6 control center and tray that delegates every action to
  `ephemeros-ctl --json` through `CliBridge`, runs calls on a thread pool, and
  prefixes privileged operations with `pkexec`.

**Blueprint template**

- `blueprint-template/`: secret-free starter with `base.yaml`, `projects.yaml`,
  and the `plain-hyprland` and `dev-work` presets (Hyprland, Waybar, kitty,
  generic git config).

**Tooling, CI, docs**

- `tests/`: 363 unittest cases covering config schemas, Btrfs layout, dotfile
  engine, packages, GitHub sync, CLI/GUI, installer and bootstrap scripts, the
  ISO profile and the VM harness, with a fake runner and no root/network need.
- `.github/workflows/ci.yml` (Python 3.12/3.13 byte-compile, `bash -n`,
  unittest, ISO profile check, secret-leak scan) and
  `.github/workflows/release.yml` (checks, sdist/wheel + `install.sh` + SHA256,
  best-effort ISO in an Arch container, GitHub release).
- Issue forms (`bug_report.yml`, `feature_request.yml`), PR checklist template,
  `README.md`, `CONTRIBUTING.md`, and `docs/architecture.md`,
  `docs/bootloader.md`, `docs/blueprint-guide.md`, `docs/vm-testing.md`.

### Known limitations

- Alpha: reset, bootstrap and ISO paths have been exercised mainly in QEMU;
  hardware-specific boot setups (RAID, LUKS, TPM, SD cards) are untested.
- `install.sh` and `bootstrap.sh` are not packaged as an AUR package yet; the
  tooling is installed into `/opt/arch-ephemeros/.venv`.
- Only Hyprland gets a live desktop reload; other compositors need a manual
  `dots reload`.
- ISO artefacts in CI depend on loop devices being available in the container.

[Unreleased]: https://github.com/mzradicka/arch-ephemeros/compare/v0.2.0...HEAD
[0.2.0]: https://github.com/mzradicka/arch-ephemeros/releases/tag/v0.2.0
[0.1.1]: https://github.com/mzradicka/arch-ephemeros/releases/tag/v0.1.1
[0.1.0]: https://github.com/mzradicka/arch-ephemeros/releases/tag/v0.1.0

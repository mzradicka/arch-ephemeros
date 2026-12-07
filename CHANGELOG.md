# Changelog

All notable changes to this project are documented here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/) and this project
adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html) for its
CLI surface and blueprint schema.

## [Unreleased]

### Added

- Nothing yet. Add entries under `Unreleased` between releases.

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

[Unreleased]: https://github.com/mzradicka/arch-ephemeros/compare/v0.1.0...HEAD
[0.1.0]: https://github.com/mzradicka/arch-ephemeros/releases/tag/v0.1.0

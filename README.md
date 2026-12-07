# arch-ephemeros

**Ephemeral Arch Linux workstations with persistent state.**

A minimal, plain Arch install (no CachyOS, no vendored kernel tweaks) whose root
and home are *disposable*: every boot rebuilds them as Btrfs copy-on-write
snapshots of a pristine golden baseline or of a selected preset, while a single
`@persist` subvolume keeps exactly what you declared permanent. Hyprland
presets swap live without a reboot, and your whole machine definition —
packages, dotfiles, projects — is a plain git repo you can push to GitHub and
re-clone on new hardware.

| Piece | What it is |
| --- | --- |
| `install.sh` | curl-able, idempotent installer; builds a venv, links `ephemeros-ctl` / `ephemeros-ui`, drops polkit + desktop + systemd units |
| `scripts/bootstrap.sh` | unattended partition → subvolume → pacstrap → bootloader → snapshot installer for a whole disk |
| `scripts/build-iso.sh` | ArchISO profile overlay + `mkarchiso` builder (`--check` validates without root) |
| `scripts/vm-test.sh` | QEMU/KVM + OVMF harness that boots the ISO/disk and drives it over a serial console |
| `ephemeros-ctl` | the CLI: status, diff, reset, dots, pkg, persist, blueprint, github, link-account |
| `ephemeros-ui` | PySide6 control center / tray; every action shells out to `ephemeros-ctl --json`, privileged ones via `pkexec` |
| `system/mkinitcpio/hooks/ephemeros` | the early-boot reset that happens *before* the real root is mounted |

---

## How it works

One Btrfs filesystem, five top-level subvolumes, three mounts:

```text
/dev/diskX  Btrfs  (label: ephemeros, mount: compress=zstd:8,noatime)
│
├── @golden-root          pristine Arch + Hyprland baseline   ─┐ never edited
├── @golden-home          pristine baseline of $HOME          ─┘ while you work
│
├── @presets/
│   ├── plain-hyprland-root  ├── plain-hyprland-home          preset snapshot pair
│   ├── dev-work-root        └── dev-work-home                preset snapshot pair
│   └── ...
│
├── @live-root      ┐ writable CoW snapshots created at boot  ─┐  /      (rootflags=subvol=@live-root)
├── @live-home      ┘ deleted + recreated every boot          ─┘  /home (rootflags=subvol=@live-home)
│
└── @persist          ── the ONLY state that survives ────────     /persist
    ├── .state/           account.yaml (0600), reset_target, auto_reset,
    │                     default_reset_target, active_baseline, root_uuid
    ├── blueprint/        git clone of your blueprint repo
    ├── projects/         persistent checkouts
    ├── data/  system/    bind-mounted paths from base.yaml
    └── ...

/dev/diskY  FAT32 ESP (label: EPHEMEROS, 512 MiB)  → /boot  (systemd-boot or limine entries)
```

Boot flow:

1. `systemd-boot` / `limine` loads `@live-root` with `rootflags=subvol=@live-root`.
2. The `ephemeros` mkinitcpio hook mounts the top-level subvolume, reads the
   requested target (kernel param `ephemeros.reset=` → `@persist/.state/reset_target`
   → `@persist/.state/auto_reset` + `default_reset_target`), deletes the old
   `@live-root`/`@live-home` and snapshots the baseline or preset in their place.
   If either source subvolume is missing, the reset is **refused** and the
   existing live pair is kept.
3. Real init: `persist.mount` + the generated bind-mount units restore
   `/persist`; `ephemeros-persist-prepare.service` seeds the state dirs;
   `ephemeros-session-reset.service` re-arms the reset when the session ends.

Because CoW snapshots are created in milliseconds and share all unchanged
extents, "restore to factory state" costs a reboot, not an install.

---

## Requirements

- Arch Linux, x86_64, up to date (`base`, `linux`, `btrfs-progs`, `mkinitcpio`, `systemd`)
- A disk you are willing to repartition for `bootstrap.sh` (512 MiB FAT32 ESP + the rest Btrfs)
- Python ≥ 3.11 (`PyYAML` for the core, `PySide6` for `ephemeros-ui`)
- `git` and `github-cli` for blueprint sync
- QEMU (`qemu-system-x86_64`), `/dev/kvm`, and OVMF (`edk2-ovmf`) for the VM harness

---

## Quick start

### Option 1 — Bootable ISO

Build the live/installer ISO on an Arch host (needs root and the `archiso` package):

```bash
bash scripts/build-iso.sh --check            # validate iso/ profile, no root needed
sudo bash scripts/build-iso.sh --version 0.1.0 --out build --work work/iso
# -> build/arch-ephemeros-0.1.0-x86_64.iso (+ .sha256)
```

Flash or attach it, boot, log in (tty1 autologs in as `root`), then:

```bash
ephemeros-live-setup --disk /dev/vda --dry-run          # print the full plan
ephemeros-live-setup --disk /dev/vda                    # install
ephemeros-live-setup --disk /dev/vda --preset dev-work --unattended
```

`ephemeros-live-setup` is a thin wrapper around `scripts/bootstrap.sh` that
defaults to `--user arch --hostname ephemeros --bootloader systemd-boot` and
passes every other flag straight through. Reboot into a machine that resets
itself every boot.

### Option 2 — `curl` the installer

From an existing Arch host, install just the tooling (venv + entrypoints +
system units), then run the disk bootstrap yourself:

```bash
curl -fsSL https://raw.githubusercontent.com/mzradicka/arch-ephemeros/main/install.sh | bash -s -- --dry-run
curl -fsSL https://raw.githubusercontent.com/mzradicka/arch-ephemeros/main/install.sh | sudo bash -s -- --with-gui --bootstrap -- --disk /dev/sda
```

`install.sh` flags:

| Flag | Effect |
| --- | --- |
| `--repo-url <url>` | repo to clone when not run from a checkout (default `https://github.com/mzradicka/arch-ephemeros.git`) |
| `--ref <branch/tag>` | branch or tag to install (default `main`) |
| `--prefix <dir>` | install root; venv at `<dir>/.venv` (default `/opt/arch-ephemeros`) |
| `--with-gui` | also install the `[gui]` extra (PySide6) |
| `--bootstrap` | hand off to `scripts/bootstrap.sh`; args after `--` are forwarded |
| `--dry-run` | print every planned action, change nothing, exit 0 |

Run as root it also installs the polkit action, the `ephemeros-ui.desktop`
entry, and enables `ephemeros-persist-prepare.service` + `ephemeros-updater.timer`.
As a normal user it only links entrypoints into `~/.local/bin`.

### Option 3 — Test in a QEMU/KVM VM first

```bash
scripts/vm-test.sh --preflight                                  # host toolchain check
scripts/vm-test.sh --mode iso --download-iso                     # boot an Arch ISO, smoke-test live env
scripts/vm-test.sh --mode e2e --iso build/arch-ephemeros-0.1.0-x86_64.iso
```

The `e2e` mode installs to a disk image, boots it, mutates state, resets, and
verifies the reset actually discarded the change. See
[docs/vm-testing.md](docs/vm-testing.md) for `--disk`, `--no-kvm`,
`--direct-kernel`, `--memory`, `--cpus` and the serial-driver internals.

---

## Day-to-day use

Every command has a machine-readable form: `ephemeros-ctl --json <verb>` emits
exactly one `{"ok": true, "data": {...}}` / `{"ok": false, "error": {...}}`
envelope, which is what `ephemeros-ui` consumes.

```bash
ephemeros-ctl status                     # volumes, active preset, account, drift
ephemeros-ctl diff --preset dev-work     # package + dotfile + persist drift vs. a preset
sudo ephemeros-ctl update-golden         # offline pacman update of @golden-root in a nspawn sandbox
sudo ephemeros-ctl rollback-golden       # rotate back to the previous golden pair
```

### Live dotfile / preset swapping (no reboot)

```bash
sudo ephemeros-ctl dots apply --preset dev-work
sudo ephemeros-ctl dots apply --preset dev-work --pkg hypr --pkg waybar
sudo ephemeros-ctl dots apply --preset dev-work --conflict-policy overwrite --no-reload
ephemeros-ctl dots diff
sudo ephemeros-ctl dots reset --no-restore
```

`dots apply` is a pure-Python, Stow-compatible engine: it links `dots/<pkg>/**`
from the preset onto `$HOME`, journals every link in
`~/.local/state/ephemeros/active-dots.json`, moves conflicting files into a
backup store instead of deleting them, and finishes with a live `hyprctl reload`
(plus a restart of the running `waybar` / `hyprpaper` / `swaybg` daemons) so the
desktop repaints with the new theme, keybinds and bar. Outside a Hyprland
session the reload is a clean no-op. Switching presets is unlink-previous →
link-new → reload; nothing is reinstalled and the session keeps running.

### Zero-reboot and scheduled resets

```bash
sudo ephemeros-ctl reset golden --now                  # reset + reboot now
sudo ephemeros-ctl reset preset:dev-work --now --kexec # skip firmware via kexec
sudo ephemeros-ctl schedule-reset preset:dev-work      # reset on the next boot
sudo ephemeros-ctl schedule-reset --clear              # keep the current live pair
sudo ephemeros-ctl schedule-reset --auto on            # reset on every boot
```

Targets are `golden`, `plain`, `preset:<name>`, `keep`. Boot entries for the
same targets are generated by `ephemeros-ctl bootloader sync`, so you can pick
a reset straight from the firmware menu (see [docs/bootloader.md](docs/bootloader.md)).

### Keep packages tidy

```bash
ephemeros-ctl pkg diff --preset dev-work
sudo ephemeros-ctl pkg clean --preset plain-hyprland
sudo ephemeros-ctl pkg promote neovim tmux --kind pacman --target preset:dev-work
sudo ephemeros-ctl pkg promote hyprland --kind pacman --target base
```

`pkg clean` removes what you installed during the session but the blueprint
never declared, respecting `protected_packages`. `pkg promote` writes the
decision back into `base.yaml` / `preset.yaml` so the next reset keeps it.

### Blueprint sync with GitHub

```bash
sudo ephemeros-ctl link-account --username you --name "Your Name" \
  --email you@example.com --repo you/blueprint
sudo ephemeros-ctl blueprint pull --repo https://github.com/you/blueprint.git
sudo ephemeros-ctl blueprint push -m "preset: add waybar popup"
ephemeros-ctl github repos --counts
ephemeros-ctl github clone you/project --permanent
```

The blueprint is the machine, in git: `base.yaml`, `projects.yaml`, and one
directory per preset. See [docs/blueprint-guide.md](docs/blueprint-guide.md).

---

## Security and credential safety

- **Identity and tokens never enter the blueprint.** `ephemeros-ctl link-account`
  writes `/persist/.state/account.yaml` (`0600`, mode-checked on load) with
  `github_username`, `git_name`, `git_email`, `blueprint_repo`, `default_branch`,
  `auth_mode`. That file lives on the persistence subvolume, is git-ignored, and
  is not part of any push. `link-account --show` prints it; `link-account --unlink`
  deletes it. GitHub authentication itself stays in `gh`'s own keyring/config.
- **Push is gated.** `ephemeros-ctl blueprint push` scans the tree *before*
  staging and again after, refusing with `SECRET_DETECTED` on secret-shaped
  filenames (`.env*`, `*.key`, `*.pem`, `id_rsa*`, `id_ed25519*`, `account.yaml`,
  `local-config.yaml`) and on content patterns (`ghp_…`, `github_pat_…`, `AKIA…`,
  PEM private-key headers). The scan is a backstop, not a licence to commit secrets.
- **Nothing is pushed automatically.** Pulls are opt-in; the weekly
  `ephemeros-updater.timer` only updates the golden baseline offline, it never
  syncs state to a remote.
- **Destructive actions are explicit.** `bootstrap.sh` refuses a disk that is
  not a `/dev/...` block device, prompts before overwriting partition tables
  (`--unattended` opts out), and `--dry-run` prints the entire plan while
  touching nothing. The mkinitcpio hook aborts a reset when a baseline
  subvolume is missing instead of deleting live data.
- **Privilege separation.** `ephemeros-ui` runs unprivileged and shells out to
  `pkexec` for mutating verbs, governed by
  `system/polkit/org.ephemeros.ctl.policy`.
- **CI guard.** `.github/workflows/ci.yml` greps every tracked file for
  credential patterns and secret-looking filenames on each push and PR.

---

## Repository layout

```text
arch-ephemeros/
├── install.sh                     curl-able installer
├── src/ephemeros/                 cli, gui, btrfs, config, dotfiles, github_sync, packages, runner
├── scripts/                       bootstrap.sh, build-iso.sh, vm-test.sh, vm_serial_driver.py
├── system/                        mkinitcpio hook+install, systemd units/timer, polkit, desktop entry
├── iso/                           ArchISO profile overlay (profiledef.sh, packages.x86_64, airootfs/)
├── blueprint-template/            secret-free starter blueprint (2 presets)
├── tests/                         unittest suite (363 tests, no network, no root)
├── docs/                          architecture, bootloader, blueprint guide, VM testing
└── .github/                       CI + release workflows, issue forms, PR template
```

## Documentation

- [docs/architecture.md](docs/architecture.md) — subvolume model, reset state machine, systemd/polkit integration
- [docs/bootloader.md](docs/bootloader.md) — `systemd-boot` and `limine` entries and kernel cmdline parameters
- [docs/blueprint-guide.md](docs/blueprint-guide.md) — `base.yaml`, `preset.yaml`, `projects.yaml`, dot packages
- [docs/vm-testing.md](docs/vm-testing.md) — QEMU/KVM + OVMF harness, serial driver, CI notes
- [CONTRIBUTING.md](CONTRIBUTING.md) — commits, issue-per-task flow, running the tests
- [CHANGELOG.md](CHANGELOG.md) — release history
- [LICENSE](LICENSE) — MIT

## Status & license

Alpha (`0.1.0`). The reset path is destructive by design: run it in a VM first,
and keep a backup of anything you cannot afford to lose. MIT licensed.

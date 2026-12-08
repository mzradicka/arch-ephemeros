# Arch Ephemeros

**Break it. Reboot. It's gone.** — an ephemeral Arch Linux workstation that
heals itself, dressed like your r/unixporn post.

Arch Ephemeros is a plain, minimal Arch install (no CachyOS, no vendored kernel
tweaks) whose root and home are *disposable*: every boot or logout rebuilds them
as Btrfs copy-on-write snapshots of a lean `@golden-root` baseline or of a
selected preset, while a single `@persist` subvolume keeps exactly what you
declared permanent — your files, projects, presets, GRUB/SDDM theme choices and
session selection. Hot-swap a full desktop theme without a reboot, break the
system on purpose, then reboot into a factory-fresh machine that still knows
your WiFi, your SSH keys and your dotfiles. The whole machine definition is a
plain git repo (the *blueprint*) you can push to GitHub and re-clone on new
hardware.

```text
v0.2.0 · MIT · plain Arch · Btrfs CoW · GRUB / systemd-boot / Limine · Hyprland / Niri / KDE Plasma / GNOME
```

---

## Showcase

Every pixel below is upstream work that Arch Ephemeros installs, themes and
switches for you — full credits at the bottom.

| | |
|:--:|:--:|
| ![Casual desktop — Lucid Hyprland shell](https://raw.githubusercontent.com/Sn3akyy1/lucid/main/assets/desktop.webp) | ![SDDM astronaut — anime/cosmic greeter](https://raw.githubusercontent.com/Keyitdev/screenshots/master/sddm-astronaut-theme/master/astronaut.png) |
| **`casual` preset** — Hyprland + [Lucid](https://github.com/Sn3akyy1/lucid) dots | **`sddm switch astronaut`** — [sddm-astronaut-theme](https://github.com/Keyitdev/sddm-astronaut-theme) |
| ![SDDM qylock — pixel-art anime login](https://raw.githubusercontent.com/Darkkal44/qylock/main/Assets/pixel_night_city.gif) | ![SDDM silent — Catppuccin Mocha](https://raw.githubusercontent.com/uiriansan/SilentSDDM/main/docs/previews/catppuccin-mocha.png) |
| **`sddm switch qylock`** — [qylock](https://github.com/Darkkal44/qylock) pixel-art login | **`sddm switch silent`** — [SilentSDDM](https://github.com/uiriansan/SilentSDDM), Catppuccin Mocha |
| ![Anime GRUB boot menu theme](https://raw.githubusercontent.com/xandemon/anime-grub-theme/main/previews/gojo-satoru.png) | |
| **GRUB theme modes** — anime boot-menu inspiration from [xandemon/anime-grub-theme](https://github.com/xandemon/anime-grub-theme) | |

---

## Feature matrix

| | |
| --- | --- |
| **Lean `@golden-root`** | The pristine baseline is a *small* plain-Arch system: `base`, `linux`, `btrfs-progs`, `mkinitcpio`, `grub`, `sddm`, Qt6 theme deps, PipeWire — plus `paru` from the AUR. Compositors and desktops come from the presets; `update-golden` refreshes the baseline offline in a `systemd-nspawn` sandbox with rollback. |
| **Btrfs CoW resets** | `@live-root` / `@live-home` are deleted and re-snapshotted in milliseconds by an initramfs hook (`ephemeros.reset=` kernel param, `schedule-reset`, auto-reset on every boot, or straight from the boot menu). `@persist` is the only state that survives — files, blueprint, projects, bindings. |
| **Bootloaders & GRUB theme modes** | `systemd-boot`, `Limine` and **GRUB** (`/etc/grub.d/42_ephemeros` → `grub/ephemeros.cfg`, optional `grub-mkconfig`). GRUB ships two theme modes: **`preset-sync`** re-renders the boot menu in the active preset's palette, **`unified`** freezes one anime palette for every entry — `ephemeros-ctl bootloader theme --mode unified`. |
| **Swappable anime SDDM themes** | **`astronaut`** (cosmic/anime), **`qylock`** (pixel-art anime), **`silent`** (Catppuccin Mocha). `ephemeros-ctl sddm install <name>` clones the upstream repo, `sddm switch <name>` writes `/etc/sddm.conf.d/10-ephemeros.conf` and journals the choice in `@persist` so it survives every reset. |
| **Presets & hot-swap** | One preset = packages + dot packages + services + sessions. Switch live with `dots apply --preset <p> --variant <v>` — no reboot, the compositor repaints. |
| **Session switching** | A shared session manager discovers Wayland/X11 sessions (`/usr/share/wayland-sessions`, `/usr/share/xsessions`) merged with preset-declared ones; `session switch hyprland` journals the choice, mirrors it into SDDM's last-session and re-stows the matching variant dots. |
| **Welcome tutorial with persistent opt-out** | Every new user gets a 4-page interactive tour (`ephemeros-ui --tutorial`, autostarted via `/etc/xdg/autostart/ephemeros-tutorial.desktop`). "Don't show at startup" writes `@persist/.state/tutorial_disabled` — the opt-out itself survives resets; `tutorial enable` brings it back. |

### Preset & hot-swap matrix

| Preset | Sessions | Shell variants | Look |
| --- | --- | --- | --- |
| **`casual`** *(default)* | Hyprland, Niri | `lucid` (Hyprland + [Lucid](https://github.com/Sn3akyy1/lucid) dots), `caelestia` ([Caelestia](https://github.com/caelestia-dots/shell) Quickshell), `niri` | frosted dark glass, Material-3-ish, blue/lavender |
| **`work`** | KDE Plasma, GNOME | `plasma`, `gnome` | [Catppuccin](https://catppuccin.com/) Mocha Dark across Kvantum, Konsole, dconf and GTK 3/4 |
| **`focus-niri`** | Niri | — | quiet scrolling-tiling deep-work setup: mako, tmux, Neovim |
| **`plain-hyprland`** | Hyprland | — | stock Hyprland + Waybar + kitty reference |

---

## How it works

One Btrfs filesystem, six top-level subvolumes, three mounts:

```text
/dev/diskX  Btrfs  (label: ephemeros, mount: compress=zstd:8,noatime)
│
├── @golden-root          pristine lean Arch baseline             ─┐ never edited
├── @golden-home          pristine baseline of $HOME              ─┘ while you work
│
├── @presets/
│   ├── casual-root           ├── casual-home                     preset snapshot pair
│   ├── work-root             ├── work-home                       preset snapshot pair
│   ├── focus-niri-root       ├── focus-niri-home                 preset snapshot pair
│   └── plain-hyprland-root   └── plain-hyprland-home             preset snapshot pair
│
├── @live-root      ┐ writable CoW snapshots created at boot      ─┐  /      (rootflags=subvol=@live-root)
├── @live-home      ┘ deleted + recreated every boot              ─┘  /home (rootflags=subvol=@live-home)
│
└── @persist          ── the ONLY state that survives ────────────     /persist
    ├── .state/           account.yaml (0600), reset_target, auto_reset,
    │                     default_reset_target, active_baseline, root_uuid,
    │                     sddm_theme, grub_theme_mode, active_session,
    │                     tutorial_disabled, permanent_paths.json
    ├── blueprint/        git clone of your blueprint repo
    ├── projects/         persistent checkouts
    ├── data/  system/    bind-mounted paths from base.yaml
    └── ...

/dev/diskY  FAT32 ESP (label: EPHEMEROS, 512 MiB)  → /boot
            (GRUB / systemd-boot / limine entries, kernels, GRUB themes)
```

Boot flow:

1. **GRUB**, `systemd-boot` or `limine` loads `@live-root` with
   `rootflags=subvol=@live-root` — one menu entry per reset target.
2. The `ephemeros` initramfs hook (with a systemd-initrd wrapper) mounts the
   top-level subvolume, reads the requested target (kernel param
   `ephemeros.reset=` → `@persist/.state/reset_target` → `auto_reset` +
   `default_reset_target`), deletes the old `@live-root`/`@live-home` and
   snapshots the baseline or preset in their place. If either source is
   missing, the reset is **refused** and the existing live pair is kept.
3. Real init: `persist.mount` + generated bind-mount units restore
   `/persist`; `ephemeros-persist-prepare.service` seeds state dirs and
   bindings; `ephemeros-session-reset.service` re-arms the reset when the
   session ends — so with auto-reset on, *every logout lands on a fresh
   machine*. SDDM comes up with your persisted anime theme.

Because CoW snapshots share all unchanged extents, "restore to factory state"
costs a reboot, not an install.

---

## Requirements

- Arch Linux, x86_64, up to date (`base`, `linux`, `btrfs-progs`, `mkinitcpio`, `systemd`)
- A disk you are willing to repartition for `bootstrap.sh` (512 MiB FAT32 ESP + the rest Btrfs)
- Python ≥ 3.11 (`PyYAML` for the core, `PySide6` for `ephemeros-ui`)
- `git` and `github-cli` for blueprint sync; `paru` (AUR) for optional shell layers
- QEMU (`qemu-system-x86_64`), `/dev/kvm` and OVMF (`edk2-ovmf`) for the VM harness

---

## Quick start

### 1 — Bootable ISO

Build the live/installer ISO on an Arch host (needs root and the `archiso` package):

```bash
bash scripts/build-iso.sh --check                       # validate iso/ profile, no root
sudo bash scripts/build-iso.sh --out build --work work/iso
# -> build/arch-ephemeros-0.2.0-x86_64.iso (+ .sha256)
```

Flash or attach it, boot, log in (tty1 autologs in as `root`), then:

```bash
ephemeros-live-setup --disk /dev/vda --dry-run   # print the full plan
ephemeros-live-setup --disk /dev/vda             # install (GRUB + SDDM + casual)
ephemeros-live-setup --disk /dev/vda --preset work --unattended
```

`ephemeros-live-setup` wraps `scripts/bootstrap.sh` and defaults to
`--user arch --hostname ephemeros --bootloader grub --preset casual`. GRUB is
installed with `--no-nvram --removable`, so the result boots on bare metal,
UEFI VMs (OVMF without preserved NVRAM) and the QEMU harness alike.

### 2 — `curl` the installer

From an existing Arch host, install just the tooling (venv + entrypoints +
system units), then run the disk bootstrap yourself:

```bash
curl -fsSL https://raw.githubusercontent.com/mzradicka/arch-ephemeros/main/install.sh | bash -s -- --dry-run
curl -fsSL https://raw.githubusercontent.com/mzradicka/arch-ephemeros/main/install.sh | sudo bash -s -- --with-gui --bootstrap -- --disk /dev/sda
```

| Flag | Effect |
| --- | --- |
| `--repo-url <url>` | repo to clone when not run from a checkout |
| `--ref <branch/tag>` | branch or tag to install (default `main`) |
| `--prefix <dir>` | install root; venv at `<dir>/.venv` (default `/opt/arch-ephemeros`) |
| `--with-gui` | also install the `[gui]` extra (PySide6) |
| `--bootstrap` | hand off to `scripts/bootstrap.sh`; args after `--` are forwarded |
| `--dry-run` | print every planned action, change nothing, exit 0 |

Run as root it also drops the polkit rule, the app + tutorial-autostart desktop
entries, the SDDM drop-in, the GRUB theme assets and the systemd units.

### 3 — Test in a QEMU/KVM VM first

```bash
scripts/vm-test.sh --preflight                                    # host toolchain check
scripts/vm-test.sh --mode iso --download-iso                      # smoke-test a live ISO
scripts/vm-test.sh --mode e2e --iso build/arch-ephemeros-0.2.0-x86_64.iso
```

The `e2e` mode installs to a disk image with GRUB + the `casual` preset, boots
it, hot-swaps preset variants, disables the tutorial, resets to `golden` and to
`preset:work`, and asserts ephemeral files vanish while `@persist` (including
the theme/session/tutorial state) survives. See
[docs/vm-testing.md](docs/vm-testing.md).

### 4 — Day-to-day CLI cheatsheet

Every command has a machine-readable form: `ephemeros-ctl --json <verb>` emits
exactly one `{"ok": true, "data": {...}}` / `{"ok": false, "error": {...}}`
envelope — which is what `ephemeros-ui` consumes.

```bash
ephemeros-ctl status                          # volumes, preset, themes, session, tutorial, drift

# presets & shell variants — live, no reboot
sudo ephemeros-ctl dots apply --preset casual --variant lucid
sudo ephemeros-ctl dots apply --preset work --variant gnome
ephemeros-ctl dots diff && sudo ephemeros-ctl dots reset

# sessions, greeter & boot themes
ephemeros-ctl session list
sudo ephemeros-ctl session switch hyprland
sudo ephemeros-ctl sddm install qylock && sudo ephemeros-ctl sddm switch qylock
sudo ephemeros-ctl bootloader theme --mode unified
sudo ephemeros-ctl bootloader sync            # regenerate GRUB/systemd-boot/limine entries

# resets
sudo ephemeros-ctl reset golden --now
sudo ephemeros-ctl schedule-reset preset:casual --auto on

# packages & persistence
ephemeros-ctl pkg diff --preset work
sudo ephemeros-ctl pkg promote neovim --kind pacman --target preset:work
sudo ephemeros-ctl persist add /data/vms
sudo ephemeros-ctl tutorial disable           # persistent opt-out, survives resets

# blueprint & GitHub
sudo ephemeros-ctl blueprint pull && sudo ephemeros-ctl blueprint push -m "preset: new waybar popup"
ephemeros-ctl github repos --counts
```

### 5 — Control Center GUI

`ephemeros-ui` (or the desktop entry) is a PySide6 tray + window where every
button shells out to `ephemeros-ctl --json`, privileged verbs via `pkexec`:

- **Live Diff & Reset** — drift, reset targets, auto-reset arming
- **Base & Presets** — preset switcher with **Hot-Swap Live (No Reboot)**, plus a
  *Desktop Session, SDDM & GRUB* box (session switch, theme apply, theme mode)
- **GitHub Project Viewer**, **Local Account Link**
- Flags: `--tutorial`, `--tutorial-autostart`, `--tray`, `--minimized`,
  `--config-dir`, `--persist-dir`

---

## Architecture & security notes

- **Identity and tokens never enter the blueprint.** `link-account` writes
  `/persist/.state/account.yaml` (`0600`, never pushed); GitHub authentication
  stays in `gh`'s own keyring. The push path scans before *and* after staging
  and refuses secret-shaped files or `ghp_…`/PEM content with
  `SECRET_DETECTED`. CI greps every tracked file for the same patterns.
- **Theme/session/tutorial state lives in `@persist`** (`.state/sddm_theme`,
  `grub_theme_mode`, `active_session`, `tutorial_disabled`), so a golden reset
  rebuilds the system but never loses your choices.
- **Destructive actions are explicit**: `bootstrap.sh` prompts before
  partitioning (`--unattended` opts out), `--dry-run` plans without touching,
  and the initramfs hook refuses to reset when a baseline is incomplete.
- Full write-up: [docs/architecture.md](docs/architecture.md),
  [docs/bootloader.md](docs/bootloader.md),
  [docs/blueprint-guide.md](docs/blueprint-guide.md),
  [docs/vm-testing.md](docs/vm-testing.md).

---

## Upstream credits

The eye candy is upstream; we install, theme and switch it. Thank you:

| Project | Used for |
| --- | --- |
| [`Sn3akyy1/lucid`](https://github.com/Sn3akyy1/lucid) | Lucid Hyprland shell + dots in `casual` (`lucid` variant, via `upstream_installers`) |
| [`Keyitdev/sddm-astronaut-theme`](https://github.com/Keyitdev/sddm-astronaut-theme) | SDDM `astronaut` anime/cosmic greeter (screenshots hosted at [`Keyitdev/screenshots`](https://github.com/Keyitdev/screenshots)) |
| [`Darkkal44/qylock`](https://github.com/Darkkal44/qylock) | SDDM `qylock` pixel-art anime login theme |
| [`uiriansan/SilentSDDM`](https://github.com/uiriansan/SilentSDDM) | SDDM `silent` theme (Catppuccin Mocha preview) |
| [`xandemon/anime-grub-theme`](https://github.com/xandemon/anime-grub-theme) | anime GRUB boot-menu inspiration for the GRUB theme modes |
| [`caelestia-dots/shell`](https://github.com/caelestia-dots/shell) | optional Caelestia Quickshell shell variant in `casual` (`caelestia`, via `upstream_installers`) |
| [Catppuccin](https://catppuccin.com/) | Mocha Dark palette across the `work` preset (KDE Plasma & GNOME) and `silent` |
| [r/unixporn](https://www.reddit.com/r/unixporn/) | perpetual community inspiration |

---

## Repository layout

```text
arch-ephemeros/
├── install.sh                     curl-able installer
├── src/ephemeros/                 cli, gui, btrfs, config, dotfiles, sessions,
│                                  themes, packages, github_sync, runner
├── scripts/                       bootstrap.sh, build-iso.sh, vm-test.sh, vm_serial_driver.py
├── system/                        mkinitcpio hook+install+initrd wrapper, systemd units,
│                                  polkit, desktop entries, SDDM drop-in, GRUB theme, XDG autostart
├── iso/                           ArchISO profile overlay (lean live installer)
├── blueprint-template/            secret-free starter (casual / work / focus-niri / plain-hyprland)
├── tests/                         unittest suite (529 tests, no network, no root)
├── docs/                          architecture, bootloader, blueprint guide, VM testing
└── .github/                       CI + release workflows, issue forms, PR template
```

## Documentation

- [docs/architecture.md](docs/architecture.md) — subvolume model, reset state machine, sessions/themes, systemd/polkit integration
- [docs/bootloader.md](docs/bootloader.md) — GRUB / systemd-boot / limine entries, kernel cmdline, GRUB theme modes
- [docs/blueprint-guide.md](docs/blueprint-guide.md) — `base.yaml`, `preset.yaml`, shell variants, `projects.yaml`, dot packages
- [docs/vm-testing.md](docs/vm-testing.md) — QEMU/KVM + OVMF harness, serial driver, E2E phases
- [CONTRIBUTING.md](CONTRIBUTING.md) · [CHANGELOG.md](CHANGELOG.md) · [LICENSE](LICENSE)

## Status & license

`0.2.0` — themed era: GRUB + anime SDDM + four presets + persistent onboarding.
The reset path is destructive by design: run it in a VM first, and keep a
backup of anything you cannot afford to lose. MIT licensed.

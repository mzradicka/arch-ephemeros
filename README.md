# Arch Ephemeros

**Break it. Reboot. It's gone.** — and everything you actually cared about is
still there.

Arch Ephemeros is a plain Arch Linux install whose root and home are disposable.
Every boot (or logout) rebuilds `/` and `/home` as instant Btrfs copy-on-write
snapshots of a lean baseline or of a preset you picked. Exactly one subvolume,
`@persist`, keeps what you declared permanent: your files, SSH keys, WiFi,
dotfiles, blueprint, theme and session choices. So you can:

- **Test anything without fear.** Install the random AUR package, hack the
  config, wreck the system — a reboot lands you on a factory-fresh machine that
  still knows who you are.
- **Hot-swap your whole desktop.** Hyprland, Niri, KDE Plasma, GNOME — each
  preset is a snapshot pair plus dot packages. Switch without a reboot, switch
  palettes while you're logged in.
- **Keep your machine as a git repo.** The blueprint (packages, presets,
  dotfiles, persistent paths) is a plain YAML + dots repository. Push it to
  GitHub, re-clone it on new hardware, `bootstrap.sh` the machine back into
  existence.

```text
v0.3.0 · MIT · plain Arch · Btrfs CoW · GRUB / systemd-boot / Limine · Hyprland / Niri / KDE Plasma / GNOME
```

Every screenshot on this page was captured from our own QEMU/KVM VMs running
this release — nothing here is borrowed eye candy.

---

## Showcase

### The desktop — `ephemeros-dots` (Hyprland + Niri)

Our sister project [`mzradicka/ephemeros-dots`](https://github.com/mzradicka/ephemeros-dots)
is the default `casual` shell: one JSON config renders a complete, cohesive
rice for both Hyprland and Niri — floating-pill Waybar, frosted SwayNC, Fuzzel,
Kitty, Wlogout, GTK tokens and a generated wallpaper.

| | |
|:--:|:--:|
| ![Casual Hyprland desktop — ephemeros-dots in Nordic Frost](docs/screenshots/desktop-casual.png) | ![ephemeros-dots-settings — live palette, look and keybind editor](docs/screenshots/dots-settings.png) |
| **`casual` / `ephemeros-dots`** — Hyprland, Nordic Frost palette | **`ephemeros-dots-settings`** — every slider live-previews and applies without a logout |

### The Control Center — redesigned in `0.3.0`

A PySide6 tray + window where every button shells out to
`ephemeros-ctl --json`. Five sections (Overview, Sessions & Dots, Themes &
Boot, Packages & Persistence, Updates & Sync), live multi-palette styling,
status pills and an actionable error banner. The same engine themes the
onboarding tour.

| | |
|:--:|:--:|
| ![Control Center — Nordic Frost](docs/screenshots/control-center.png) | ![Control Center — Editorial Light](docs/screenshots/control-center-editorial.png) |
| **Nordic Frost** (default palette) | **Editorial Light** — the theme engine does light mode too |
| ![First-boot tutorial](docs/screenshots/desktop-tutorial.png) | |
| **`ephemeros-ui --tutorial`** — 4-card first-boot tour; the opt-out survives resets | |

### Boot, login, install

| | |
|:--:|:--:|
| ![Bespoke GRUB theme](docs/screenshots/grub-menu.png) | ![SDDM astronaut greeter](docs/screenshots/sddm-login.png) |
| **GRUB** — bespoke gfxmenu theme generated from pure-Python PNG + PFF2 artwork, re-coloured by `bootloader theme` | **SDDM** — switchable upstream greeter (`sddm switch astronaut\|qylock\|silent`) |
| ![Live ISO graphical installer](docs/screenshots/installer.png) | |
| **`ephemeros-installer`** — 7-step Calamares-grade wizard on a live `labwc` Wayland session | |

---

## Presets & palettes

Four hand-tuned colour palettes drive everything — GRUB, SDDM, GTK 3/4,
KDE/Kvantum/Konsole, Kitty, Waybar, Fuzzel and the `ephemeros-dots` renderer:

| Palette id | Look |
| --- | --- |
| `editorial-light` | warm paper light theme, blue accent |
| `nordic-frost` *(default)* | cool dark slate, ice-blue accent |
| `terracotta-warm` | dark charcoal, burnt-orange accent |
| `midnight-indigo` | deep indigo night, violet accent |

```bash
sudo ephemeros-ctl theme apply nordic-frost   # re-themes GRUB + GTK/KDE + dots in one step
ephemeros-ctl theme list                      # all palette ids
```

Three presets, each a snapshot pair (`@presets/<name>-{root,home}`) you can
reset to or boot directly from the GRUB menu:

| Preset | Sessions | Shell variants | What it is |
| --- | --- | --- | --- |
| **`casual`** *(default)* | Hyprland, Niri | `ephemeros-dots` (Hyprland), `ephemeros-dots-niri` (Niri), `lucid`, `caelestia`, `niri` | the full rice: official Arch `awww` wallpapers, `wlogout` from AUR, everything themed by the active palette |
| **`work`** | KDE Plasma, GNOME, Niri, Hyprland | `plasma`, `gnome`, `focus-niri`, `focus-hyprland` | big-desktop profiles **custom-themed across the four Ephemeros palettes** (no stock/other-flavour presets), plus the quiet deep-work tiling setups folded in from the old `focus-niri` preset |
| **`plain-hyprland`** | Hyprland | — | curated minimal reference: Hyprland + Waybar + Fuzzel + Kitty, cleanly styled, nothing else |

Switch live, no reboot:

```bash
sudo ephemeros-ctl dots apply --preset casual --variant ephemeros-dots
sudo ephemeros-ctl dots apply --preset work --variant focus-niri
```

---

## How it works

One Btrfs filesystem, subvolumes, three mounts:

```text
/dev/diskX  Btrfs  (label: ephemeros, mount: compress=zstd:8,noatime)
│
├── @golden-root / @golden-home    pristine lean Arch baseline     ─┐ never edited
├── @presets/<name>-{root,home}    one snapshot pair per preset    ─┘ while you work
├── @live-root  → /                deleted + re-snapshotted every boot
├── @live-home  → /home            deleted + re-snapshotted every boot
└── @persist    → /persist         ── the ONLY state that survives
    ├── .state/                    account, reset target, sddm_theme,
    │                              theme_palette, active_session, tutorial opt-out …
    ├── blueprint/                 git clone of your machine definition
    ├── projects/ data/ system/    persistent paths + bind sources

/dev/diskY  FAT32 ESP (label: EPHEMEROS, 512 MiB) → /boot
            (GRUB / systemd-boot / limine entries, kernels, GRUB theme assets)
```

1. The bootloader loads `@live-root` with `rootflags=subvol=@live-root` — one
   menu entry per reset target.
2. The `ephemeros` initramfs hook resolves the target (kernel param
   `ephemeros.reset=` → `@persist/.state/reset_target` → auto-reset), deletes
   the old live pair and snapshots the baseline or preset in its place. Missing
   baseline ⇒ the reset is refused, never guessed.
3. Generated systemd mount units restore `/persist` and your bindings;
   `ephemeros-session-reset.service` re-arms the reset when the session ends —
   with auto-reset on, every logout lands on a fresh machine. SDDM comes up with
   your persisted greeter and palette; the desktop with your persisted
   preset/variant.

Snapshots share all unchanged extents, so "restore to factory state" costs a
reboot, not an install.

---

## Quick start

### Option A — the Live ISO (recommended)

Build the ISO on an Arch host (needs root + `archiso`; artifacts also on GitHub
Releases):

```bash
bash scripts/build-iso.sh --check                      # validate profile, no root
sudo bash scripts/build-iso.sh --out build --work work/iso
# -> build/arch-ephemeros-0.3.0-x86_64.iso (+ .sha256)
```

Boot it. `tty1` autologs in and starts a minimal `labwc` Wayland session with
**`ephemeros-installer`** — a 7-step wizard (Welcome → Region & Keyboard →
Btrfs Storage → User Account → Preset & Palette → Summary → Live Install &
Reboot). Prefer a terminal? Same thing as a one-liner:

```bash
ephemeros-live-setup --disk /dev/vda --dry-run    # print the full plan
ephemeros-live-setup --disk /dev/vda --preset casual --palette nordic-frost
```

Both wrap `scripts/bootstrap.sh` (default: user `arch`, hostname `ephemeros`,
GRUB with `--no-nvram --removable`, so it boots on bare metal, OVMF VMs and the
harness alike).

### Option B — one line on an existing Arch machine

```bash
curl -fsSL https://raw.githubusercontent.com/mzradicka/arch-ephemeros/main/install.sh | bash -s -- --dry-run
curl -fsSL https://raw.githubusercontent.com/mzradicka/arch-ephemeros/main/install.sh | sudo bash -s -- --with-gui --bootstrap -- --disk /dev/sda
```

`install.sh` sets up the venv and entrypoints (`ephemeros-ctl`, `ephemeros-ui`,
`ephemeros-installer`), the systemd units, polkit rule, desktop entries, GRUB
theme assets and SDDM drop-in; `--bootstrap` hands off to `scripts/bootstrap.sh`
for the disk work.

### Test in a VM first (you should)

```bash
scripts/vm-test.sh --preflight                        # host toolchain check
scripts/vm-test.sh --mode gui --rebuild               # interactive desktop VM: installs the
                                                      # whole stack, then boots SDDM in a window
                                                      # (login arch / arch)
scripts/vm-test.sh --mode e2e                         # full headless contract: install → boot →
                                                      # hot-swap variants → golden & preset
                                                      # resets → persistence assertions
```

See [docs/vm-testing.md](docs/vm-testing.md).

### Day-to-day CLI

Every command has a machine-readable form — `ephemeros-ctl --json <verb>` emits
one `{"ok": true, "data": …}` envelope, which is exactly what the GUI consumes.

```bash
ephemeros-ctl status                                   # volumes, preset, palette, themes, drift

sudo ephemeros-ctl dots apply --preset casual --variant ephemeros-dots   # hot-swap, no reboot
ephemeros-ctl dots diff && sudo ephemeros-ctl dots reset

ephemeros-ctl session list
sudo ephemeros-ctl session switch hyprland
sudo ephemeros-ctl theme apply terracotta-warm
sudo ephemeros-ctl sddm switch qylock
sudo ephemeros-ctl bootloader theme --mode preset-sync --palette midnight-indigo
sudo ephemeros-ctl bootloader sync

sudo ephemeros-ctl reset golden --now
sudo ephemeros-ctl schedule-reset preset:casual --auto on

sudo ephemeros-ctl persist add /data/vms
sudo ephemeros-ctl pkg promote neovim --kind pacman --target preset:work
sudo ephemeros-ctl blueprint push -m "preset: new waybar popup"
```

### Control Center GUI

`ephemeros-ui` (or its desktop entry) drives all of the above from a tray +
window: Overview, Sessions & Dots, Themes & Boot, Packages & Persistence,
Updates & Sync — privileged verbs go through `pkexec`. Flags: `--tutorial`,
`--tutorial-autostart`, `--tray`, `--minimized`, `--config-dir`, `--persist-dir`.

---

## Architecture & security notes

- **No secrets in git, ever.** `link-account` writes `/persist/.state/account.yaml`
  (`0600`, never pushed); GitHub auth stays in `gh`'s keyring. `blueprint push`
  scans before *and* after staging and refuses secret-shaped files or
  `ghp_…`/PEM content with `SECRET_DETECTED`. CI greps tracked files the same way.
- **Look and feel is persistent state.** SDDM theme, palette, GRUB mode, active
  session and the tutorial opt-out live in `@persist/.state/` — a golden reset
  rebuilds the OS but never loses your choices.
- **Destructive actions are explicit.** `bootstrap.sh` prompts before
  partitioning (`--unattended` opts out), everything supports `--dry-run`, and
  the initramfs hook refuses to reset when a baseline is incomplete.
- Deep dives: [docs/architecture.md](docs/architecture.md) ·
  [docs/bootloader.md](docs/bootloader.md) ·
  [docs/blueprint-guide.md](docs/blueprint-guide.md) ·
  [docs/vm-testing.md](docs/vm-testing.md)

---

## Upstream credits

The greeters and shells we install, theme and switch are upstream work. Thank
you:

| Project | Used for |
| --- | --- |
| [`mzradicka/ephemeros-dots`](https://github.com/mzradicka/ephemeros-dots) | the default `casual` Hyprland + Niri dots and `ephemeros-dots-settings` (this project's own companion repo) |
| [`Keyitdev/sddm-astronaut-theme`](https://github.com/Keyitdev/sddm-astronaut-theme) | SDDM `astronaut` greeter |
| [`Darkkal44/qylock`](https://github.com/Darkkal44/qylock) | SDDM `qylock` pixel-art login theme |
| [`uiriansan/SilentSDDM`](https://github.com/uiriansan/SilentSDDM) | SDDM `silent` theme |
| [`Sn3akyy1/lucid`](https://github.com/Sn3akyy1/lucid) | optional `lucid` Hyprland shell variant in `casual` |
| [`caelestia-dots/shell`](https://github.com/caelestia-dots/shell) | optional `caelestia` Quickshell variant in `casual` |

---

## Repository layout

```text
arch-ephemeros/
├── install.sh                     curl-able installer
├── src/ephemeros/                 cli, gui (Control Center + Tutorial), installer_gui,
│                                  btrfs, config, dotfiles, sessions, themes, palettes,
│                                  grub_assets, packages, github_sync, runner
├── scripts/                       bootstrap.sh, build-iso.sh, vm-test.sh, vm_serial_driver.py
├── system/                        mkinitcpio hook + initrd unit, systemd units, polkit,
│                                  desktop entries, SDDM drop-in, GRUB fallback theme, XDG autostart
├── iso/                           ArchISO profile (live installer: labwc + ephemeros-installer)
├── blueprint-template/            secret-free starter (casual / work / plain-hyprland)
├── tests/                         unittest suite (676 tests, no network, no root)
├── docs/                          architecture, bootloader, blueprint guide, VM testing,
│                                  screenshots/ (real VM captures)
└── .github/                       CI + release workflows, issue forms, PR template
```

## Status & license

`0.3.0` — the usability release: graphical live installer, 4-palette theme
engine, bespoke GRUB artwork, unified `ephemeros-dots`, redesigned Control
Center. The reset path is destructive **by design**: run it in a VM first
(`scripts/vm-test.sh --mode gui`), and keep a backup of anything you cannot
afford to lose. MIT licensed.

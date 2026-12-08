# Bootloader and kernel command line

arch-ephemeros boots a writable Btrfs snapshot and tells the initramfs hook what
to rebuild it from. Everything on the kernel command line therefore has
architectural meaning. This page documents the generated entries for all three
supported bootloaders (**GRUB** — the default since `0.2.0` — `systemd-boot` and
`Limine`), the exact parameters they set, and the switchable GRUB theme modes.

---

## 1. Kernel parameters

| Parameter | Value | Meaning |
| --- | --- | --- |
| `root` | `UUID=<uuid>` | partition holding all `@*` subvolumes (standard mkinitcpio) |
| `rootflags` | `subvol=@live-root` | mount the *live* snapshot as `/`, never a baseline |
| `rw` | — | the live pair is writable by design |
| `ephemeros.reset` | `golden` \| `plain` \| `preset:<name>` \| `keep` | force this reset for the boot, overriding the persisted schedule |
| `ephemeros.auto` | `1` | reset on every boot using `@persist/.state/default_reset_target` (fallback `golden`) |

`root`, `rootflags`, `rw` and `rootdelay` are consumed by mkinitcpio's `base`
and `filesystems` hooks; the `ephemeros` hook only reads `ephemeros.*` (parsing
`/proc/cmdline` directly, because BusyBox ash does not expose dotted parameters
in the environment) and then calls `default_mount_handler`.

Generation of the common tail lives in `_live_options()`:

```text
root=UUID=<root-uuid> rootflags=subvol=@live-root rw [ephemeros.reset=<target>] [ephemeros.auto=1]
```

`ephemeros.reset=` is omitted on the plain "live" entry, and `ephemeros.auto=1`
appears only when auto-reset is enabled in
`/persist/.state/auto_reset`.

---

## 2. Regenerating entries

```bash
sudo ephemeros-ctl bootloader sync                       # --type auto
sudo ephemeros-ctl bootloader sync --type grub
sudo ephemeros-ctl bootloader sync --type systemd-boot --root-uuid <uuid>
sudo ephemeros-ctl bootloader sync --type limine
```

- `--type` accepts `auto`, `grub`, `systemd-boot`, `limine` (default `auto`).
- `auto` probes `--boot-dir` in order: a Limine config (`/boot/limine.conf` or
  `/boot/limine/limine.conf`, or `EFI/limine`) → `systemd-boot` (`/boot/loader`)
  → `grub` (`/boot/grub`, `EFI/GRUB` or `EFI/arch`); if none match it raises
  `BOOTLOADER_NOT_FOUND`.
- `--root-uuid` overrides the detected UUID; the persisted
  `/persist/.state/root_uuid` (written by `bootstrap.sh`) is the fallback.
- `--grub-etc-dir` relocates the grub.d snippet (default `/etc/grub.d` when the
  boot dir is `/boot`); `--no-mkconfig` skips running `grub-mkconfig`.
- Files are written atomically and only managed files are touched.

The preset list comes from the blueprint checkout (every directory under
`presets/`, i.e. `ctx.blueprint_presets()`), so adding a preset and re-syncing
produces a new menu entry; stale `ephemeros-preset-*.conf` entries are deleted.

---

## 3. GRUB (default)

Installed by `bootstrap.sh` so it boots on firmware, VMs (OVMF without
preserved NVRAM) and the harness alike:

```bash
grub-install --target=x86_64-efi --efi-directory=/boot --bootloader-id=GRUB --no-nvram --removable
grub-mkconfig -o /boot/grub/grub.cfg
```

`--removable` also drops the standard fallback at `EFI/BOOT/BOOTX64.EFI`.
`ephemeros-ctl bootloader sync --type grub` writes a single managed file with
every ephemeros menu entry — live, reset-to-golden and one reset-to-preset per
blueprint preset:

```text
/boot/grub/ephemeros.cfg        # Managed by arch-ephemeros
```

Each `menuentry` carries `--class` labels, loads `btrfs`, locates the boot
volume with `search --no-floppy --file --set=root /vmlinuz-linux`, then sets the
`root=… rootflags=subvol=@live-root rw [ephemeros.reset=…]` options documented
above and the detected microcode. The file is kept out of the hand-maintained
`grub.cfg` via a small grub.d hook:

```sh
/etc/grub.d/42_ephemeros        # #!/bin/sh, mode 0755, prints the source line
echo 'source "${prefix}/ephemeros.cfg"'
```

so `grub-mkconfig` re-emits the source line on every regeneration, and
`ephemeros.cfg` begins by sourcing `ephemeros-theme.cfg` to pick up the gfxmenu
theme (below).

---

## 4. GRUB theme modes

`src/ephemeros/themes.py` renders a self-contained gfxmenu theme and offers two
modes (mirrored in `base.yaml` as `grub_theme_mode`):

| Mode | Palette source | Effect |
| --- | --- | --- |
| `preset-sync` | the active preset (falls back to the theme name, then the golden baseline) | the boot menu re-colours to match the desktop you are running |
| `unified` | a fixed mauve `unified` palette | one consistent boot theme for every preset |

```bash
sudo ephemeros-ctl bootloader theme --mode preset-sync --preset work
sudo ephemeros-ctl bootloader theme --mode preset-sync --palette terracotta-warm
sudo ephemeros-ctl bootloader theme --mode unified
sudo ephemeros-ctl bootloader theme --mode unified --no-mkconfig
```

`bootloader theme` renders `<boot>/grub/themes/ephemeros/theme.txt` plus the
`ephemeros-theme.cfg` fragment (both managed), persists
`grub_theme_mode` / `grub_theme_name` / `grub_theme_palette` under
`@persist/.state`, keeps the `GRUB_THEME=` line in `/etc/default/grub` in sync
(when `--grub-default` is given or the boot dir is the real `/boot`), and runs
`grub-mkconfig` unless `--no-mkconfig`. `--palette <id>` (an explicit
`editorial-light` / `nordic-frost` / `terracotta-warm` / `midnight-indigo`)
wins over `--preset`. Palettes live in `GRUB_PRESET_PALETTES` — the four
Ephemeros colour palettes plus the preset mirrors `golden`, `casual`, `work`,
`focus-niri`, `plain-hyprland` and the fixed mauve `unified` — each a
background, foreground, accent and selected-foreground triple.

**Pure-Python artwork (`src/ephemeros/grub_assets.py`).** A gfxmenu theme needs
PNGs and a bitmap font; GRUB ships neither generator. `grub_assets.py` renders
the entire theme from stdlib only (`zlib` + `struct`, no Pillow, no cairo, no
downloads):

- `background.png` — palette-graded soft field + wallpaper scene per resolution;
- `logo.png` — the Ephemeros mark tinted to the active palette;
- 9-slice panel tiles — card, button and highlight-pill pieces referenced by
  `theme.txt`;
- a **PFF2 font** — GRUB's big-endian bitmap format (`FILE`/`CHIX`/`DATA`
  sections), assembled glyph-by-glyph from a built-in stroke rasteriser,
  tagged per `theme.txt` section so each element picks its own size.

`render_grub_assets()` writes it all; `render_theme_txt()` emits the matching
gfxmenu layout. The bundled `system/grub/themes/ephemeros-unified/theme.txt` is
a static fallback seeded by the installer; `bootstrap.sh` and `install.sh` copy
it to `/boot/grub/themes/ephemeros-unified/`. An invalid mode raises
`ThemeError` (`INVALID_THEME_MODE`), an unknown palette `INVALID_THEME`.

![GRUB boot menu with the bespoke ephemeros theme (real VM capture)](screenshots/grub-menu.png)

---

## 5. systemd-boot

Installed by `bootstrap.sh` as:

```bash
bootctl --esp-path=/boot --no-variables install
printf 'default ephemeros-live.conf\ntimeout 5\n' > /boot/loader/loader.conf
```

so the default entry keeps the current session and the menu times out after
5 seconds. Entries live in `/boot/loader/entries/`:

| File | Title | Reset parameter |
| --- | --- | --- |
| `ephemeros-live.conf` | `Arch Ephemeros (live, ephemeral)` | none (keep the current `@live-*`) |
| `ephemeros-reset-golden.conf` | `Arch Ephemeros (reset to golden)` | `ephemeros.reset=golden` |
| `ephemeros-preset-<name>.conf` | `Arch Ephemeros (reset to preset <name>)` | `ephemeros.reset=preset:<name>` |

Example generated file (`# Managed by arch-ephemeros` is the management header):

```text
# Managed by arch-ephemeros
title Arch Ephemeros (reset to golden)
linux /vmlinuz-linux
initrd /intel-ucode.img
initrd /initramfs-linux.img
options root=UUID=1234abcd-5678-90ab-cdef-0123456789ab rootflags=subvol=@live-root rw ephemeros.reset=golden
```

Microcode initrds are detected from `/boot` (`intel-ucode.img`,
`amd-ucode.img`) and inserted before `initramfs-linux.img`.

To boot once with a different target: select the entry, press `e`, and edit the
`options` line (append `ephemeros.reset=preset:work`, or change it to
`keep`).

---

## 6. Limine

Installed by `bootstrap.sh` as:

```bash
limine install --uefi <disk> <esp-part>
limine install --bios <disk>
limine deploy --runtime-dir=/boot
```

Entries are appended into a managed block inside the existing
`/boot/limine.conf` (or `/boot/limine/limine.conf`) so user config outside the
markers survives regeneration:

```text
# BEGIN EPHEMEROS MANAGED ENTRIES
/boot_entry
    title: Arch Ephemeros (live, ephemeral)
    protocol: linux
    kernel_path: boot():/vmlinuz-linux
    module_path: boot():/intel-ucode.img
    module_path: boot():/initramfs-linux.img
    kernel_cmdline: root=UUID=1234abcd-5678-90ab-cdef-0123456789ab rootflags=subvol=@live-root rw
/end_entry

/boot_entry
    title: Arch Ephemeros (reset to golden)
    protocol: linux
    kernel_path: boot():/vmlinuz-linux
    module_path: boot():/initramfs-linux.img
    kernel_cmdline: root=UUID=... rootflags=subvol=@live-root rw ephemeros.reset=golden
/end_entry

/boot_entry
    title: Arch Ephemeros (reset to preset work)
    protocol: linux
    kernel_path: boot():/vmlinuz-linux
    module_path: boot():/initramfs-linux.img
    kernel_cmdline: root=UUID=... rootflags=subvol=@live-root rw ephemeros.reset=preset:work
/end_entry
# END EPHEMEROS MANAGED ENTRIES
```

Paths are `boot():`-relative to the boot volume, matching Limine's
`protocol: linux` entry syntax; edit with `Ctrl-E` at the menu for a one-off
change.

---

## 7. ESP layout expectations

```text
/boot                             FAT32 ESP (label EPHEMEROS, 512 MiB)
├── EFI/BOOT/BOOTX64.EFI          fallback shim (GRUB --removable path)
├── EFI/GRUB/                     grub.efi (grub mode)
├── EFI/systemd/                  systemd-boot binaries (systemd-boot mode)
├── EFI/limine/                   limine.efi (limine mode)
├── loader/loader.conf            default ephemeros-live.conf, timeout 5
├── loader/entries/ephemeros-*.conf   (systemd-boot mode)
├── limine.conf                   user config + managed block (limine mode)
├── grub/grub.cfg                 grub-mkconfig output, sources ephemeros.cfg
├── grub/ephemeros.cfg            managed menu entries (grub mode)
├── grub/ephemeros-theme.cfg      managed gfxmenu include (theme mode)
├── grub/themes/ephemeros/        rendered theme.txt (bootloader theme)
├── grub/themes/ephemeros-unified/  installer-seeded unified fallback theme
├── vmlinuz-linux
├── initramfs-linux.img           includes the `ephemeros` hook
└── intel-ucode.img / amd-ucode.img
```

Because the ESP is shared, kernel and initramfs come from `/boot` rather than
`/` — which is what makes an offline `update-golden` swap safe: the new
`initramfs-linux.img` is copied to `/boot` (the old one kept as
`initramfs-linux.img.bak`) while `/` is still the running snapshot.

---

## 8. Troubleshooting

| Symptom | Check |
| --- | --- |
| Boots into the old session instead of resetting | `cat /persist/.state/reset_target`, `ephemeros-ctl status`; confirm the entry you picked carries `ephemeros.reset=` |
| `ephemeros: baseline '…' is incomplete; refusing to reset` | `btrfs subvolume list /` at the top level — the preset/golden pair is missing; boot `golden` |
| Reset happens even when unwanted | `ephemeros-ctl schedule-reset --clear`, `--auto off`; look for `ephemeros.auto=1` on the cmdline |
| No menu entries after adding a preset | `sudo ephemeros-ctl bootloader sync` (entries are generated, not edited by hand) |
| GRUB menu shows no ephemeros entries | confirm `/etc/grub.d/42_ephemeros` is executable and `source ephemeros.cfg` is present in `/boot/grub/grub.cfg`, then re-run `grub-mkconfig` (drop `--no-mkconfig`) |
| GRUB theme not applied | `sudo ephemeros-ctl bootloader theme --mode preset-sync --preset <name>`, check `/etc/default/grub` `GRUB_THEME=` and that `theme.txt` exists under `/boot/grub/themes/ephemeros/` |
| Wrong UUID after cloning a disk | `blkid`, rewrite `/persist/.state/root_uuid`, then `bootloader sync` + `persist sync` |
| Blank screen on UEFI-only firmware | GRUB installs `--removable` so `EFI/BOOT/BOOTX64.EFI` should boot; for systemd-boot verify `bootctl --esp-path=/boot status`, or reinstall limine with `--uefi` |

The VM harness asserts the presence of these entries; see
[vm-testing.md](vm-testing.md).

# Bootloader and kernel command line

arch-ephemeros boots a writable Btrfs snapshot and tells the initramfs hook what
to rebuild it from. Everything on the kernel command line therefore has
architectural meaning. This page documents the generated entries for both
supported bootloaders and the exact parameters they set.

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
sudo ephemeros-ctl bootloader sync --type systemd-boot --root-uuid <uuid>
sudo ephemeros-ctl bootloader sync --type limine
```

- `--type` accepts `auto`, `systemd-boot`, `limine` (default `auto`).
- `auto` picks `limine` when a Limine config exists under `--boot-dir`
  (`/boot/limine.conf` or `/boot/limine/limine.conf`), otherwise `systemd-boot`.
- `--root-uuid` overrides the detected UUID; the persisted
  `/persist/.state/root_uuid` (written by `bootstrap.sh`) is the fallback.
- Files are written atomically and only managed files are touched.

The preset list comes from the blueprint checkout (every directory under
`presets/`, i.e. `ctx.blueprint_presets()`), so adding a preset and re-syncing
produces a new menu entry; stale `ephemeros-preset-*.conf` entries are deleted.

---

## 3. systemd-boot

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
`options` line (append `ephemeros.reset=preset:dev-work`, or change it to
`keep`).

---

## 4. Limine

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
    title: Arch Ephemeros (reset to preset dev-work)
    protocol: linux
    kernel_path: boot():/vmlinuz-linux
    module_path: boot():/initramfs-linux.img
    kernel_cmdline: root=UUID=... rootflags=subvol=@live-root rw ephemeros.reset=preset:dev-work
/end_entry
# END EPHEMEROS MANAGED ENTRIES
```

Paths are `boot():`-relative to the boot volume, matching Limine's
`protocol: linux` entry syntax; edit with `Ctrl-E` at the menu for a one-off
change.

---

## 5. ESP layout expectations

```text
/boot                             FAT32 ESP (label EPHEMEROS, 512 MiB)
├── EFI/BOOT/BOOTX64.EFI          fallback shim
├── EFI/systemd/                  systemd-boot binaries (systemd-boot mode)
├── EFI/limine/                   limine.efi (limine mode)
├── loader/loader.conf            default ephemeros-live.conf, timeout 5
├── loader/entries/ephemeros-*.conf
├── limine.conf                   user config + managed block (limine mode)
├── vmlinuz-linux
├── initramfs-linux.img           includes the `ephemeros` hook
└── intel-ucode.img / amd-ucode.img
```

Because the ESP is shared, kernel and initramfs come from `/boot` rather than
`/` — which is what makes an offline `update-golden` swap safe: the new
`initramfs-linux.img` is copied to `/boot` (the old one kept as
`initramfs-linux.img.bak`) while `/` is still the running snapshot.

---

## 6. Troubleshooting

| Symptom | Check |
| --- | --- |
| Boots into the old session instead of resetting | `cat /persist/.state/reset_target`, `ephemeros-ctl status`; confirm the entry you picked carries `ephemeros.reset=` |
| `ephemeros: baseline '…' is incomplete; refusing to reset` | `btrfs subvolume list /` at the top level — the preset/golden pair is missing; boot `golden` |
| Reset happens even when unwanted | `ephemeros-ctl schedule-reset --clear`, `--auto off`; look for `ephemeros.auto=1` on the cmdline |
| No menu entries after adding a preset | `sudo ephemeros-ctl bootloader sync` (entries are generated, not edited by hand) |
| Wrong UUID after cloning a disk | `blkid`, rewrite `/persist/.state/root_uuid`, then `bootloader sync` + `persist sync` |
| Blank screen on UEFI-only firmware | verify `bootctl --esp-path=/boot status`, or reinstall limine with `--uefi` |

The VM harness asserts the presence of these entries; see
[vm-testing.md](vm-testing.md).

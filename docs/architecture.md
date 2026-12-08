# Architecture

This document describes how an arch-ephemeros host is put together: the Btrfs
volume model, the reset state machine, the boot-time hook, the session/palette
theme layer, the systemd/polkit integration, and the Python module boundaries
(including the `ephemeros-installer` live-ISO wizard and the companion
`ephemeros-dots` dot engine it deploys).

- Command-line details: [`../README.md`](../README.md)
- Boot entries and kernel parameters: [bootloader.md](bootloader.md)
- Blueprint schema: [blueprint-guide.md](blueprint-guide.md)
- Verification in QEMU: [vm-testing.md](vm-testing.md)

---

## 1. Design invariants

1. **The running system is disposable.** `/` (`@live-root`) and `/home`
   (`@live-home`) are CoW snapshots that may be destroyed at any boot. Anything
   worth keeping must live under `/persist` or inside a preset snapshot.
2. **The baseline is read-only by convention.** `@golden-root` / `@golden-home`
   and `@presets/<name>-{root,home}` are only ever *sources* of snapshots; they
   are written by `bootstrap.sh`, `pkg promote` and `update-golden`, never by the
   running session.
3. **A reset never runs without its source.** If either the root or home source
   subvolume of the requested target is missing, the hook refuses to delete the
   live pair and boots it unchanged.
4. **Persistence is a registry, not a directory habit.** Every bind is declared
   (defaults + `permanent_paths.json`) and materialised as a systemd `.mount`
   unit, so boot order is explicit and no reset has to "restore files".
5. **Look and feel is persistent state.** The chosen SDDM theme, colour
   palette, GRUB theme mode, active session and tutorial opt-out live as small
   files in `@persist/.state/` — a reset rebuilds the OS but never loses them.
6. **No secrets in git.** Identity/credential material lives in
   `/persist/.state/`; the push path scans before and after staging.
7. **Plain Arch.** Packages come from `core`/`extra` (+ `paru` for declared AUR
   entries); nothing in this repo assumes a vendor repo or custom kernel.

---

## 2. Volume and mount model

One Btrfs filesystem holds all subvolumes of a single disk (label `ephemeros`),
plus a 512 MiB FAT32 ESP (label `EPHEMEROS`) mounted at `/boot`.

| Subvolume | Mounted at | Lifetime | Written by |
| --- | --- | --- | --- |
| `@golden-root` | — (source only) | across updates | `bootstrap.sh`, `update-golden`, `rollback-golden` |
| `@golden-home` | — (source only) | stable | `bootstrap.sh` |
| `@presets/<name>-root` / `-home` | — (source only) | stable | `bootstrap.sh` (cache), `pkg promote` + reset |
| `@live-root` | `/` | one session | everything at runtime |
| `@live-home` | `/home` | one session | everything at runtime |
| `@persist` | `/persist` | permanent | state, bindings, blueprint, projects |
| `@golden-root.staging` / `@golden-root.prev` | — | during an update | `update-golden` |

Mount options used by `bootstrap.sh`:

```bash
mount -o subvol=/,compress=zstd:8,noatime <root-part> /mnt          # top-level, for subvolume work
mount -o subvol=@golden-root,compress=zstd:8,noatime <root-part> /mnt
mount -o subvol=@golden-home,compress=zstd:8,noatime <root-part> /mnt/home
mount -o subvol=@persist,compress=zstd:8,noatime <root-part> /mnt/persist
mount <esp-part> /mnt/boot                                          # FAT32 ESP
```

`/` at runtime uses `rootflags=subvol=@live-root` on the kernel command line
(see [bootloader.md](bootloader.md)); `/home` and `/persist` come from the
generated mount units.

### Layout

```text
top-level (subvolid=5)
├── @golden-root ──────────────── baseline root (lean: grub, sddm, Qt6 deps in base.yaml)
├── @golden-home ──────────────── baseline home
├── @presets
│   ├── casual-root              per-preset snapshot pairs
│   ├── casual-home
│   ├── work-root
│   ├── work-home
│   └── plain-hyprland-root      (+ plain-hyprland-home)
├── @live-root ────────────────── / (rebuilt at boot)
├── @live-home ────────────────── /home (rebuilt at boot)
└── @persist ──────────────────── /persist
    ├── .state/
    │   ├── account.yaml             0600, never pushed
    │   ├── reset_target             pending one-shot target
    │   ├── auto_reset               "1" | "0"
    │   ├── default_reset_target     "golden" | "plain" | "preset:<name>"
    │   ├── active_baseline          what the current session was built from
    │   ├── root_uuid                cached UUID of the root partition
    │   ├── permanent_paths.json     user-added bind registry
    │   ├── sddm_theme               active greeter theme (astronaut|qylock|silent)
    │   ├── theme_palette            active colour palette (nordic-frost, …)
    │   ├── grub_theme_mode          preset-sync | unified
    │   ├── grub_theme_name          rendered GRUB theme name (e.g. golden, work)
    │   ├── grub_theme_palette       rendered GRUB palette id (e.g. nordic-frost)
    │   ├── active_session           last selected desktop session
    │   ├── tutorial_disabled        "1" once the welcome tour is opted out
    │   └── local-config.yaml        machine overrides (ignored by git)
    ├── blueprint/               git clone of the blueprint repo
    ├── projects/                persistent checkouts
    ├── data/  system/           bind sources (ssh, gh, NetworkManager, ...)
    └── scratch/                 ephemeral clones
```

---

## 3. Reset resolution

Target priority, first match wins (implemented in
`system/mkinitcpio/hooks/ephemeros`):

```text
1. ephemeros.reset=<target>   (kernel cmdline, except "keep")   ← boot menu choice
2. @persist/.state/reset_target                                 ← `schedule-reset`, `reset`
3. auto-reset on (ephemeros.auto=1 or .state/auto_reset == "1")
     → .state/default_reset_target, else "golden"               ← `schedule-reset --auto on`
4. none of the above → keep the existing @live-* pair           ← "resume this session"
```

Then the target maps onto sources:

| Target | Root source | Home source | Notes |
| --- | --- | --- | --- |
| `golden` | `@golden-root` | `@golden-home` | factory state |
| `plain` | `@golden-root` | `@golden-home` | baseline without preset dotfiles |
| `preset:<name>` | `@presets/<name>-root` | `@presets/<name>-home` | name must match `[a-z0-9][a-z0-9_-]*` |
| `keep` | — | — | explicit no-op, clears `reset_target` |

Success path:

```text
delete @live-root (recursively)      ─┐
delete @live-home (recursively)      ─┤ both must succeed
snapshot <src-root> → @live-root     ─┤
snapshot <src-home> → @live-home     ─┘ then write .state/active_baseline, remove .state/reset_target
```

The hook mounts the top-level subvolume (`-o subvolid=5`) at `/mnt_ephemeros_top`
only for the duration of the operation and unmounts it before handing control to
`default_mount_handler`. Deletion is recursive with descendants sorted in
reverse lexicographic order, so nested subvolumes (e.g.
`@live-root/var/lib/machines`) are removed before their parent. If any step
fails, the hook logs and falls back to mounting whatever is still there rather
than leaving the machine unbootable.

Because a snapshot shares all unchanged extents, reset cost is metadata, not I/O:
no copy, no restore, no reinstall.

---

## 4. Userspace session flow

| Unit | When | Command |
| --- | --- | --- |
| `ephemeros-initrd-reset.service` | inside the initramfs (`/etc/initrd-release`), between `initrd-root-device.target` and `sysroot.mount` | `/usr/bin/ephemeros-initrd-reset` — systemd-initrd wrapper around the BusyBox hook |
| `persist.mount` (generated) | `local-fs.target` | `mount -o subvol=@persist UUID=<root-uuid>` |
| `ephemeros-persist-prepare.service` | `sysinit.target`, after `persist.mount` | `ephemeros-ctl persist prepare` |
| generated `*.mount` bind units | after `persist.mount`, wanted by `multi-user.target` | bind-mount each registered path from `/persist/...` |
| `ephemeros-session-reset.service` | `multi-user.target`, on stop | `ephemeros-ctl schedule-reset --if-auto` |
| `ephemeros-updater.service` + `.timer` | weekly, persistent | `ephemeros-ctl update-golden --json` |

`ephemeros-persist-prepare.service` and `ephemeros-updater.timer` are enabled by
`install.sh`; `bootstrap.sh` additionally enables `persist.mount`,
`ephemeros-session-reset.service`, `ephemeros-persist-prepare.service` and
`NetworkManager.service`, installs the `/etc/xdg/autostart/ephemeros-tutorial.desktop`
welcome-tour entry and the `/etc/sddm.conf.d/10-ephemeros.conf` greeter drop-in,
and — when SDDM is present — enables `sddm.service` with
`graphical.target` as default; hosts without a greeter stay on
`multi-user.target`. The mkinitcpio `install/ephemeros` builder adds the hook
script and, on systemd initramfs, also embeds and enables
`ephemeros-initrd-reset.service`.

`schedule-reset --if-auto` is what makes the "resets every boot" behaviour
self-arming: on session teardown it only writes a target when auto-reset is on,
so manual/scheduled targets stay untouched.

---

## 5. Persistence bindings

Two sources define the set:

- **Always-on defaults** (`default_persist_bindings(username)`):

  | Name | `/persist` path | Target | Mode |
  | --- | --- | --- | --- |
  | `nm-connections` | `system/NetworkManager/system-connections` | `/etc/NetworkManager/system-connections` | `0700` |
  | `ssh` | `system/ssh` | `/home/<user>/.ssh` | `0700` |
  | `gh-auth` | `system/gh` | `/home/<user>/.config/gh` | `0700` |
  | `projects` | `projects` | `/home/<user>/Projects` | `0755` |

- **User/blueprint paths**: `permanent_paths` in `base.yaml` / `projects.yaml`
  and `ephemeros-ctl persist add <absolute-path>`, stored as
  `/persist/.state/permanent_paths.json`.

`persist sync` materialises the registry:

```text
/etc/systemd/system/persist.mount        # What=UUID=<root-uuid> Where=/persist
                                         # Type=btrfs Options=subvol=@persist,compress=zstd,noatime
                                         # Before=local-fs.target WantedBy=local-fs.target
/etc/systemd/system/<escaped>.mount      # one bind per path: What=/persist/... Where=<target>
                                         # Options=bind, RequiresMountsFor=/persist,
                                         # After=persist.mount Before=local-fs.target,
                                         # WantedBy=multi-user.target
```

Every generated unit carries the `# Managed by arch-ephemeros` header; units with
that header that no longer map to a binding are removed, and units without it are
never touched. Targets that normalise onto a system root (`/`, `/boot`, `/etc`,
`/usr`, `/var`, `/persist`, `/dev`, `/proc`, `/sys`) are rejected with
`INVALID_PERSIST_PATH`. `persist prepare` creates each bind source, applies its
mode and owner, and — when the persist directory is still empty while the live
target already has content — copies the live content into `@persist` so the first
reset does not lose it.

---

## 6. Golden baseline updates

`ephemeros-ctl update-golden` (and the weekly timer) never updates the running
system:

```text
snapshot @golden-root → @golden-root.staging
systemd-nspawn -D <staging> --resolv-conf=copy-host --bind-ro=/etc/pacman.d/mirrorlist \
                 pacman -Syu --noconfirm
systemd-nspawn -D <staging> mkinitcpio -P
copy vmlinuz-linux / initramfs-linux.img out of the staging tree
  (previous /boot files kept as <name>.bak)
rotate: @golden-root → @golden-root.prev, @golden-root.staging → @golden-root
```

A failed update restores `@golden-root` and raises `UpdateFailedError`;
`update-golden --rollback` or `rollback-golden` swaps the `@golden-*` pair with
its `.prev` backup. `--lock-file` (default `/run/ephemeros-updater.lock`) keeps
concurrent runs out of each other.

---

## 7. Dotfiles, variants and live reload

`src/ephemeros/dotfiles.py` is a pure-Python, Stow-compatible engine:

- A preset ships `dots/<pkg>/**` mirroring `$HOME`; `dot_packages` in
  `preset.yaml` selects which are linked.
- A preset can declare **shell variants** (`shell_variants:`). `apply` with a
  `variant` links that variant's `dot_packages` (precedence: *variant* >
  explicit `--pkg` > preset `dot_packages`), so one preset can offer several
  complete desktops (e.g. `casual` →
  `ephemeros-dots`/`ephemeros-dots-niri`/`lucid`/`caelestia`/`niri`, `work` →
  `plasma`/`gnome`/`focus-niri`/`focus-hyprland`). The chosen variant is
  journalled as `active_variant`.
- `apply` unlinks what the previous package set linked, symlinks the new tree,
  and journals the mapping in `~/.local/state/ephemeros/active-dots.json`.
- Existing non-managed files are moved into a backup store
  (`.../backups/`) under the `backup` policy — never deleted; `fail` aborts,
  `overwrite` replaces.
- `reset` reverses the journal and restores backups unless `--no-restore`.
- `reload_desktop` probes each compositor **independently** and reloads only
  what is actually running: Hyprland (`HYPRLAND_INSTANCE_SIGNATURE` →
  `hyprctl reload`, then restart `waybar`/`hyprpaper`/`swaybg`), Niri
  (`NIRI_SOCKET` → `niri msg action load-config-file`, restart
  `waybar`/`swaybg`/`swaync`/`mako`), KDE (`KDE_FULL_SESSION`/`XDG_CURRENT_DESKTOP`
  → `qdbus6 org.kde.KWin /KWin reconfigure`) and GNOME. Outside every known
  session it is a clean no-op, so installs, CI and headless runs never fail on
  it.

---

## 8. Sessions and themes

Two modules keep the "look and feel is persistent state" invariant.

### 8.1 Sessions (`src/ephemeros/sessions.py`)

`list_sessions` merges installed Wayland/X11 `.desktop` entries (from
`/usr/share/wayland-sessions` and `/usr/share/xsessions`) with the sessions
every preset declares (`default_session` / `sessions`) and flags the active
one from `@persist/.state/active_session`. `switch_session` journals the
selection, mirrors SDDM's `[Last] Session=` in `state.conf` (when that path is
writable), resolves which preset/variant owns the session and re-stows the
matching dot packages through `apply_dots`, ending with a live reload. The CLI
wraps it as `session list` / `session switch`.

### 8.2 Colour palettes and GRUB/SDDM themes (`src/ephemeros/palettes.py`, `themes.py`, `grub_assets.py`)

- **4-palette engine** — `THEME_PALETTES` in `palettes.py` defines
  `editorial-light`, `nordic-frost` (default), `terracotta-warm` and
  `midnight-indigo`. `apply_system_palette` (`ephemeros-ctl theme apply <id>`)
  records the choice in `base.yaml` / `@persist/.state/theme_palette` and
  re-themes in one step: GRUB artwork (via `grub_assets`), GTK 3/4,
  KDE/Kvantum/Konsole colour schemes, GNOME CSS, Kitty colours and the
  `ephemeros-dots` renderer (`--no-grub` / `--no-dots` skip parts).
- **Bespoke GRUB gfxmenu** — `set_grub_theme_mode` renders
  `<boot>/grub/themes/ephemeros/theme.txt` and `ephemeros-theme.cfg` from a
  `GRUB_PRESET_PALETTES` entry (the four colour palettes plus
  `golden`/`casual`/`work`/`focus-niri`/`plain-hyprland`/`unified` mirrors),
  persists `grub_theme_mode` / `grub_theme_name` / `grub_theme_palette` under
  `@persist/.state`,
  keeps `GRUB_THEME=` in `/etc/default/grub` in sync and (optionally) runs
  `grub-mkconfig`. Mode `preset-sync` adopts the active preset's palette;
  mode `unified` freezes the one `unified` palette for every entry. All PNG
  artwork and the PFF2 font are generated in pure Python by
  `grub_assets.py` — no image libraries, no downloads.
- **SDDM greeter** — three upstream Qt6 themes are known in
  `SDDM_THEME_SPECS`: `astronaut` (Keyitdev), `qylock` (Darkkal44) and
  `silent` (uiriansan). `install_sddm_theme` clones (or updates) the upstream
  repo into `/usr/share/sddm/themes` and copies bundled `Fonts/`, or writes an
  `--offline` placeholder; `switch_sddm_theme` writes
  `/etc/sddm.conf.d/10-ephemeros.conf` and remembers the choice in
  `@persist/.state/sddm_theme`. Unknown names raise `ThemeError`
  (`INVALID_THEME`), switching an uninstalled theme raises `THEME_NOT_INSTALLED`
  unless `--allow-uninstalled`.

The CLI exposes `bootloader theme`, `theme list|status|apply`,
`sddm list|status|install|switch` and `session list|switch`; the GUI's
"Themes & Boot" section drives the same verbs (privileged ones via `pkexec`).

---

## 9. Module map

```text
src/ephemeros/
├── runner.py        CommandRunner protocol, SubprocessRunner, FakeRunner (dry-run/tests)
├── config.py        YAML schemas: BaseConfig (bootloader: grub|systemd-boot|limine,
│                    grub_theme_mode, sddm_theme, theme_palette), PresetConfig (default_session,
│                    sessions, shell_variants, upstream_installers), ProjectsConfig,
│                    AccountConfig; tutorial opt-out state; atomic_write_text; validation codes
├── btrfs.py         volume discovery, reset scheduling, persist bindings + mount units,
│                    systemd-boot / limine / GRUB entry generation (42_ephemeros grub.d)
├── dotfiles.py      stow-style engine, variant-aware journal, backups, multi-desktop reload
├── sessions.py      Wayland/X11 session discovery + switch, SDDM last-session mirror
├── palettes.py      4-palette theme engine (THEME_PALETTES), colour math, GTK/KDE/Kitty
│                    renderers, pure-stdlib wallpaper PNGs
├── grub_assets.py   bespoke GRUB gfxmenu artwork: pure-Python PNG canvas + PFF2 font,
│                    theme.txt rendering — no image libs, no downloads
├── themes.py        palette application (theme apply), switchable GRUB palettes +
│                    anime SDDM theme manager
├── packages.py      declared-vs-installed diff, cleanup, promote, nspawn golden update
├── github_sync.py   blueprint pull/push, gh repos/status/clone, secret gate, account link
├── cli.py           argparse tree + strict {"ok", "data"|"error"} envelope
├── installer_gui.py PySide6 7-step live installer (ephemeros-installer, labwc autostart)
└── gui.py           PySide6 Control Center (5-section nav, live QSS) + TutorialDialog + tray;
                     CliBridge → `ephemeros-ctl --json`; pkexec
```

Boundaries worth respecting: config validation raises `ConfigValidationError`
with a stable `code`; volume operations raise `BtrfsError`; theme/session
operations raise `ThemeError` / `SessionError`; credential issues raise
`CredentialLeakError` (`SECRET_DETECTED`). The CLI is the only layer that turns
exceptions into envelopes and exit codes, and the GUI consumes only envelopes —
never internals.

Privileged CLI verbs (`PRIVILEGED_SUBCOMMANDS` — `reset`, `schedule-reset`,
`rollback-golden`, `bootloader`, `persist`, `update-golden` — plus `pkg clean`
and the `sddm install|switch`, `session switch` and `tutorial enable|disable`
pairs) are prefixed with `pkexec` by the GUI, authorised through
`system/polkit/org.ephemeros.ctl.policy`.

---

## 10. Trust boundaries

| Boundary | Mechanism |
| --- | --- |
| user ↔ system mutation | polkit action + `pkexec` for the CLI, no setuid helpers |
| host ↔ GitHub | explicit `blueprint pull`/`push`, `gh`-provided auth, secret scan before/after staging |
| session ↔ persistence | only registered bind targets cross the divide |
| boot ↔ disk | mkinitcpio hook (+ initrd systemd unit), no root filesystem writable before the snapshot swap |
| tests ↔ host | `FakeRunner`/`CommandRunner` injection; nothing real executes during `unittest` |

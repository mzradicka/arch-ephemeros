# Architecture

This document describes how an arch-ephemeros host is put together: the Btrfs
volume model, the reset state machine, the boot-time hook, the systemd/polkit
integration, and the Python module boundaries.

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
5. **No secrets in git.** Identity/credential material lives in
   `/persist/.state/`; the push path scans before and after staging.
6. **Plain Arch.** Packages come from `core`/`extra`; nothing in this repo
   assumes a vendor repo or custom kernel.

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
├── @golden-root ──────────────── baseline root
├── @golden-home ──────────────── baseline home
├── @presets
│   ├── plain-hyprland-root      per-preset snapshot pairs
│   ├── plain-hyprland-home
│   ├── dev-work-root
│   └── dev-work-home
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
| `persist.mount` (generated) | `local-fs.target` | `mount -o subvol=@persist UUID=<root-uuid>` |
| `ephemeros-persist-prepare.service` | `sysinit.target`, after `persist.mount` | `ephemeros-ctl persist prepare` |
| generated `*.mount` bind units | after `persist.mount`, wanted by `multi-user.target` | bind-mount each registered path from `/persist/...` |
| `ephemeros-session-reset.service` | `multi-user.target`, on stop | `ephemeros-ctl schedule-reset --if-auto` |
| `ephemeros-updater.service` + `.timer` | weekly, persistent | `ephemeros-ctl update-golden --json` |

`ephemeros-persist-prepare.service` and `ephemeros-updater.timer` are enabled by
`install.sh`; `bootstrap.sh` additionally enables `persist.mount`,
`ephemeros-session-reset.service`, `ephemeros-persist-prepare.service` and
`NetworkManager.service`, and sets `multi-user.target` as default (the Hyprland
session is started by the user).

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

## 7. Dotfiles

`src/ephemeros/dotfiles.py` is a pure-Python, Stow-compatible engine:

- A preset ships `dots/<pkg>/**` mirroring `$HOME`; `dot_packages` in
  `preset.yaml` selects which are linked.
- `apply` unlinks what the previous package set linked, symlinks the new tree,
  and journals the mapping in `~/.local/state/ephemeros/active-dots.json`.
- Existing non-managed files are moved into a backup store
  (`.../backups/`) under the `backup` policy — never deleted; `fail` aborts,
  `overwrite` replaces.
- `reset` reverses the journal and restores backups unless `--no-restore`.
- `reload` runs `hyprctl reload` and restarts the running
  `waybar`/`hyprpaper`/`swaybg` daemons; it is a no-op outside a Hyprland
  session (`HYPRLAND_INSTANCE_SIGNATURE` unset), so installs and CI never fail
  on it.

---

## 8. Module map

```text
src/ephemeros/
├── runner.py        CommandRunner protocol, SubprocessRunner, FakeRunner (dry-run/tests)
├── config.py        YAML schemas: BaseConfig, PresetConfig, ProjectsConfig,
│                    AccountConfig; atomic_write_text(..., mode=0o600); validation codes
├── btrfs.py         volume discovery, reset scheduling, persist bindings + mount units,
│                    systemd-boot / limine entry generation
├── dotfiles.py      stow-style engine, journal, backups, live desktop reload
├── packages.py      declared-vs-installed diff, cleanup, promote, nspawn golden update
├── github_sync.py   blueprint pull/push, gh repos/status/clone, secret gate, account link
├── cli.py           argparse tree + strict {"ok", "data"|"error"} envelope
└── gui.py           PySide6 window/tray; CliBridge → `ephemeros-ctl --json`; pkexec
```

Boundaries worth respecting: config validation raises `ConfigValidationError`
with a stable `code`; volume operations raise `BtrfsError`; credential issues
raise `CredentialLeakError` (`SECRET_DETECTED`). The CLI is the only layer that
turns exceptions into envelopes and exit codes, and the GUI consumes only
envelopes — never internals.

Privileged CLI verbs (`PRIVILEGED_SUBCOMMANDS`, plus `pkg clean`) are prefixed
with `pkexec` by the GUI, authorised through
`system/polkit/org.ephemeros.ctl.policy`.

---

## 9. Trust boundaries

| Boundary | Mechanism |
| --- | --- |
| user ↔ system mutation | polkit action + `pkexec` for the CLI, no setuid helpers |
| host ↔ GitHub | explicit `blueprint pull`/`push`, `gh`-provided auth, secret scan before/after staging |
| session ↔ persistence | only registered bind targets cross the divide |
| boot ↔ disk | mkinitcpio hook, no root filesystem writable before the snapshot swap |
| tests ↔ host | `FakeRunner`/`CommandRunner` injection; nothing real executes during `unittest` |

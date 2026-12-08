# VM testing

arch-ephemeros destroys disk state for a living, so its reset path has to be
verified on real hardware-ish conditions. That is what `scripts/vm-test.sh`
(front-end) and `scripts/vm_serial_driver.py` (engine) do: boot a UEFI QEMU
guest, drive it over its **serial console** — no SSH, no network in the guest —
and assert the Btrfs reset handshake actually happened.

---

## 1. Host requirements

| Need | Package (Arch) | Checked by `--preflight` |
| --- | --- | --- |
| `qemu-system-x86_64` | `qemu-desktop` / `qemu-base` | yes |
| `/dev/kvm` (or fall back to TCG) | KVM module + user in the `kvm` group | yes |
| OVMF firmware | `edk2-ovmf` (`/usr/share/ovmf/OVMF_CODE_4M.fd`, `OVMF_VARS_4M.fd`) | yes (code file) |
| Btrfs tooling | `btrfs-progs` (`btrfs`) | yes |
| FAT tooling | `dosfstools` (`mkfs.fat` or `mkfs.vfat`) | yes |
| Python 3 | `python` | yes |
| Driver present | `scripts/vm_serial_driver.py` | yes (+ its `--self-check`) |

```bash
scripts/vm-test.sh --preflight
```

```text
vm-test: preflight
  OK    qemu-system-x86_64 binary
  OK    /dev/kvm device node
  OK    OVMF CODE firmware
  OK    btrfs tool
  OK    mkfs.fat
  OK    python interpreter
  OK    vm_serial_driver.py present
  OK    driver self-check
vm-test: preflight passed
```

`--preflight` is fast, rootless and safe on any host — including CI runners
without KVM, where it reports `FAIL` instead of hanging.

---

## 2. Getting an ISO

Either build the project ISO (full build needs root + `archiso` on Arch; the
profile is stamped `0.3.0` by default):

```bash
sudo bash scripts/build-iso.sh --out build --work work/iso
# build/arch-ephemeros-0.3.0-x86_64.iso
```

or let the harness fetch a stock Arch ISO:

```bash
scripts/vm-test.sh --mode iso --download-iso
# GET https://geo.mirror.pkgbuild.com/iso/latest/archlinux-x86_64.iso -> build/archlinux-x86_64.iso
```

`build-iso.sh` appends `console=ttyS0,115200` to every staged
`boot/loader/entries/*.conf` and `syslinux/*.conf`, so a project ISO already
speaks serial on both BIOS and UEFI paths. Note the two live consoles: the
harness talks to the **serial** `ttyS0` root shell (headless), while a human on
the same ISO gets root autologin on **`tty1`**, where root's `.bash_profile`
starts `ephemeros-live-gui`: a minimal `labwc` Wayland session whose autostart
opens the graphical installer (`ephemeros.nogui=1` on the kernel cmdline keeps
it console-only). The serial path never depends on the graphical one.

---

## 3. Modes

```bash
scripts/vm-test.sh --mode iso   --iso <path>            # live-environment smoke test
scripts/vm-test.sh --mode disk  --iso <path> [--disk build/vm-disk.img]
scripts/vm-test.sh --mode e2e   --iso <path>            # default mode
scripts/vm-test.sh --mode gui   [--rebuild]             # interactive desktop VM (SDL)
```

| Mode | What it does |
| --- | --- |
| `iso` | Boots the ISO, waits for a root shell on the serial console, verifies `ephemeros-ctl --help` answers and/or mounts the `ephemeros` 9p share. Proves the media is bootable and the tooling is on it. |
| `disk` | Runs the installed-disk verification phases directly against an existing `--disk` (the driver's `_phase_installed_disk`; `e2e` is the full name to use). |
| `e2e` | The full contract, in order: 1) boot the ISO with a 16 GiB sparse virtio disk plus the repo over 9p; 2) run `bootstrap.sh --disk /dev/vda --bootloader grub --preset casual --vm-serial --unattended` from `/mnt_repo` and wire `serial-getty@ttyS0` root autologin; 3) reboot onto the installed disk — GRUB is installed `--no-nvram --removable`, so OVMF without preserved NVRAM boots it; 4) verify `@live-root`, `@live-home` and `@persist` are mounted, the GRUB layout exists (`/boot/grub/grub.cfg`, `/boot/grub/ephemeros.cfg`, `/etc/grub.d/42_ephemeros`; legacy systemd-boot disks fall back to entry checks), the SDDM astronaut theme is installed, the SDDM drop-in `/etc/sddm.conf.d/10-ephemeros.conf` and the autostart `/etc/xdg/autostart/ephemeros-tutorial.desktop` landed; 5) seed ephemeral files, a persistent project and a NetworkManager profile; 6) live variant switch with `ephemeros-ctl dots apply --preset casual --variant lucid` → `--variant niri` → `dots reset`, asserting the `kitty.conf` / `niri/config.kdl` symlinks appear and disappear; 6b) `tutorial disable` writes the `@persist/.state/tutorial_disabled` marker; 7) schedule a `golden` reset, reboot, assert the ephemeral files are **gone** while the persistent ones — including the tutorial opt-out — **survived**; 8) schedule `preset:work`, reboot, assert `active_baseline` matches, the tutorial is still disabled, persistent files survived, and `~/.config` came back user-owned after `persist prepare`. |
| `gui` | Human-sized mode: if the disk is absent (or `--rebuild`), provisions it headlessly first via the driver's `install-only` mode (same ISO bootstrap as `e2e`), then launches a **graphical** QEMU (`-display sdl,gl=on`, virtio-vga-gl, 4 GiB / 4 vCPUs by default, `QEMU_DISPLAY` / `MEMORY` / `CPUS` overridable) straight into SDDM. Login `arch` / `arch` (override with `VM_GUI_PASSWORD`). Disk default: `build/vm-gui-disk.img`. |

### Options

| Flag | Meaning |
| --- | --- |
| `--iso <path>` | ISO to boot (Arch ISO or `arch-ephemeros` ISO) |
| `--disk <path>` | guest disk image (default `build/vm-disk.img`, `build/vm-gui-disk.img` in `gui` mode) |
| `--rebuild` | `gui` mode: delete the disk image and re-provision it from scratch |
| `--download-iso` | fetch `archlinux-x86_64.iso` into `build/` when `--iso` is absent |
| `--no-kvm` | force TCG emulation (`-machine q35`, no `-cpu host`) |
| `--direct-kernel` | extract `vmlinuz`/`initramfs` from the ISO with bsdtar and direct-boot with `console=ttyS0,115200 rw archiso_img_dev=cdrom` |
| `--keep-artifacts` | keep the OVMF vars copy and scratch files |
| `--memory <mb>` / `--cpus <n>` | guest sizing (defaults 2048 MiB / 2 vCPUs; 4096 MiB / 4 vCPUs in `gui` mode) |
| `--preflight` | toolchain + self-check only, no VM |

Environment overrides: `OVMF_CODE_PATH`, `ARCH_LATEST_URL`, `EPH_VM_WORK`
(scratch directory; defaults next to the ISO, e.g. `build/vm-smoke`),
`VM_GUI_PASSWORD` (`gui` login password, default `arch`), `QEMU_DISPLAY`
(`gui` QEMU display, default `sdl`), `OVMF_VARS_TEMPLATE`.

---

## 4. How the driver works

`build_qemu_argv()` produces a deterministic command line:

```text
qemu-system-x86_64
  -machine q35,accel=kvm            (or plain q35 with --no-kvm)
  -cpu host                         (KVM only)
  -m 2048 -smp 2
  -display none -serial stdio
  -drive if=pflash,format=raw,readonly=on,file=/usr/share/ovmf/OVMF_CODE_4M.fd
  -drive if=pflash,format=raw,file=<work>/ovmf-vars.fd
  -drive file=<disk>,format=raw,if=virtio
  -cdrom <iso>
  -virtfs local,path=<repo>,mount_tag=ephemeros,security_model=none,readonly=on
  -netdev user,id=net0 -device virtio-net-pci,netdev=net0
  -boot order=<d|c>                 (or -kernel/-initrd/-append for direct boot)
```

`SerialSession` is a context manager around the QEMU child process using a
`pty`:

- readiness: waits up to the boot timeout (240 s for `iso`, 300 s for `e2e`),
  either for a `login:` prompt or for a `true` command to answer cleanly
  (idle 3 s), so autologin and banner noise both work;
- every command is wrapped with the sentinel `echo "__EPH_RC=$?__"` and parsed by
  `__EPH_RC=(\d+)__`, so `run_cmd()` always returns an exact
  `(stdout, returncode)` pair regardless of what the guest printed;
- per-command timeout defaults to 60 s (`iso`) / 180 s (`e2e`); the in-guest
  `bootstrap.sh` step is given a 1800 s budget;
- before running `bootstrap.sh`, the install phase mounts the repo share (plus
  a sibling `ephemeros-dots` checkout over a second 9p tag when present) and
  swaps in a **fast mirrorlist**: `reflector.service` is stopped and
  `geo.mirror.pkgbuild.com` + the Rackspace mirror are *prepended* to
  `/etc/pacman.d/mirrorlist`, so pacstrap downloads don't wander off to dead
  regional mirrors;
- failures raise `HarnessError` or `SerialTimeout`, and `SerialTimeout` carries
  the last 400 characters of console output for post-mortem reading.

Equivalent manual run (what the harness effectively does):

```bash
qemu-system-x86_64 -machine q35,accel=kvm -cpu host -m 4096 -smp 2 \
  -display none -serial stdio \
  -drive if=pflash,format=raw,readonly=on,file=/usr/share/ovmf/OVMF_CODE_4M.fd \
  -drive if=pflash,format=raw,file=build/vm-ovmf-vars.fd \
  -cdrom build/arch-ephemeros-0.3.0-x86_64.iso \
  -netdev user,id=net0 -device virtio-net-pci,netdev=net0
```

Inside the guest the interesting assertions are:

```bash
findmnt -no SOURCE /                      # ... 2 rootflags=subvol=@live-root
btrfs subvolume list / | grep -E '@(golden|live|presets|persist)'
cat /persist/.state/active_baseline
ls /boot/grub/grub.cfg /boot/grub/ephemeros.cfg /etc/grub.d/42_ephemeros   # GRUB mode
grep -h options /boot/loader/entries/ephemeros-*.conf                      # legacy systemd-boot disks
test -f /etc/sddm.conf.d/10-ephemeros.conf                                 # greeter drop-in
test -f /etc/xdg/autostart/ephemeros-tutorial.desktop                      # tutorial autostart
cat /persist/.state/tutorial_disabled
```

---

## 5. Relationship to CI

- `tests/test_vm_harness.py` covers `build_qemu_argv`, the sentinel parser and
  `SerialSession` plumbing, and `python3 scripts/vm_serial_driver.py --self-check`
  validates the builder plus a real `sh` round-trip — all without QEMU, so CI
  stays fast and KVM-free.
- GitHub-hosted CI runners generally have no `/dev/kvm`, so actual VM boots are a
  **local / self-hosted** step. Run them before touching `bootstrap.sh`, the
  mkinitcpio hook, `btrfs.py` or the ISO profile, and paste the tail into the PR
  (see [../CONTRIBUTING.md](../CONTRIBUTING.md)).
- `.github/workflows/release.yml` builds the ISO inside an Arch container where
  loop devices may be unavailable; that step tolerates failure, which is another
  reason the local `--mode e2e` run is the authoritative check.

---

## 6. Troubleshooting

| Symptom | Fix |
| --- | --- |
| `/dev/kvm` missing / `FAIL /dev/kvm device node` | load `kvm_intel` or `kvm_amd`, add your user to the `kvm` group, or run with `--no-kvm` (expect minutes, not seconds) |
| `OVMF CODE firmware FAIL` | install `edk2-ovmf`, or point `OVMF_CODE_PATH=/usr/share/edk2/ovmf/OVMF_CODE.secboot.fd` at whatever your distro ships |
| No console output at all | the ISO is a stock Arch image without a serial line: use `--direct-kernel`, or boot the ISO built by `scripts/build-iso.sh` |
| `SerialTimeout: console not ready within …s` | TCG is too slow or the guest dropped to a bootloader menu: raise `--memory`/`--cpus`, drop `--no-kvm`, inspect the printed tail |
| `16G virtio disk /dev/vda not present` | the disk image failed to create; delete `build/vm-disk.img` and re-run |
| Leftover artifacts | they live under `EPH_VM_WORK` / `build/` (`vm-disk.img`, `vm-smoke/`, `*-ovmf-vars.fd`, `extract/`); all git-ignored, remove with `rm -rf build/vm-* work/iso` |

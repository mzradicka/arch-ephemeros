#!/usr/bin/env bash
# vm-test.sh -- drive the QEMU/KVM + OVMF VM test harness for arch-ephemeros.
#
# Thin bash front-end over scripts/vm_serial_driver.py. --preflight validates
# the host toolchain (qemu, /dev/kvm, OVMF, btrfs, dosfstools) and runs the
# driver's dependency-free self-check. The run modes (iso | disk | e2e) boot a
# real guest; the heavy lifting lives in the Python driver.
set -euo pipefail

SCRIPT_PATH="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)/$(basename -- "${BASH_SOURCE[0]}")"
REPO_ROOT="$(dirname -- "$(dirname -- "$SCRIPT_PATH")")"
DRIVER="$REPO_ROOT/scripts/vm_serial_driver.py"

OVMF_CODE_PATH="${OVMF_CODE_PATH:-/usr/share/ovmf/OVMF_CODE_4M.fd}"
ARCH_LATEST_URL="${ARCH_LATEST_URL:-https://geo.mirror.pkgbuild.com/iso/latest/archlinux-x86_64.iso}"

PREFLIGHT=0
MODE="e2e"
ISO=""
DISK="build/vm-disk.img"
DISK_SET=0
DOWNLOAD_ISO=0
REBUILD=0
KEEP_ARTIFACTS=0
NO_KVM=0
DIRECT_KERNEL=0
MEMORY=""
CPUS=""

usage() {
  cat <<'EOF'
Usage: scripts/vm-test.sh [OPTIONS]

Options:
  --preflight          Validate the host toolchain + run the driver self-check
                       (qemu-system-x86_64, /dev/kvm, OVMF_CODE_4M.fd, btrfs,
                       mkfs.fat). Exits 0 on success, 1 on any missing tool.
  --mode <iso|disk|e2e|gui>
                       VM flow to run (default: e2e).
                         iso  -- boot an ISO and smoke-test the live env
                         disk -- install then boot the target disk end-to-end
                         e2e  -- full install -> boot -> mutate -> reset checks
                         gui  -- provision (if needed) and launch graphical SDL VM
  --iso <path>         Arch or arch-ephemeros ISO to boot.
  --disk <path>        Guest disk image (default: build/vm-disk.img, or build/vm-gui-disk.img in gui mode).
  --rebuild            Force recreating the disk in --mode gui.
  --download-iso       Fetch the latest archlinux-x86_64.iso into build/ when
                       --iso is not given.
  --keep-artifacts     Do not delete the OVMF vars / scratch artifacts.
  --no-kvm             Force TCG emulation (no /dev/kvm).
  --direct-kernel      Extract vmlinuz/initramfs via bsdtar and direct-boot.
  --memory <mb>        Guest RAM in MiB (default from driver).
  --cpus <n>           Guest vCPUs (default from driver).
  -h, --help           Show this help and exit.

Full VM runs need KVM, an Arch ISO and several minutes. --preflight is fast and
safe to run on any host.
EOF
}

err() {
  echo "vm-test: error: $*" >&2
}

python_bin() {
  if command -v python3 >/dev/null 2>&1; then
    echo "python3"
  elif command -v python >/dev/null 2>&1; then
    echo "python"
  else
    return 1
  fi
}

# ------------------------------------------------------------------ flags ---

while (( $# > 0 )); do
  case "$1" in
    --preflight)     PREFLIGHT=1; shift ;;
    --mode)          [[ $# -ge 2 && -n "$2" && "$2" != -* ]] || { err "--mode requires iso|disk|e2e"; exit 2; }
                     MODE="$2"; shift 2 ;;
    --mode=*)        MODE="${1#*=}"; shift ;;
    --iso)           [[ $# -ge 2 && -n "$2" && "$2" != -* ]] || { err "--iso requires a path"; exit 2; }
                     ISO="$2"; shift 2 ;;
    --iso=*)         ISO="${1#*=}"; shift ;;
    --disk)          [[ $# -ge 2 && -n "$2" && "$2" != -* ]] || { err "--disk requires a path"; exit 2; }
                     DISK="$2"; DISK_SET=1; shift 2 ;;
    --disk=*)        DISK="${1#*=}"; DISK_SET=1; shift ;;
    --download-iso)  DOWNLOAD_ISO=1; shift ;;
    --rebuild)       REBUILD=1; shift ;;
    --keep-artifacts) KEEP_ARTIFACTS=1; shift ;;
    --no-kvm)        NO_KVM=1; shift ;;
    --direct-kernel) DIRECT_KERNEL=1; shift ;;
    --memory)        [[ $# -ge 2 && -n "$2" && "$2" != -* ]] || { err "--memory requires MiB"; exit 2; }
                     MEMORY="$2"; shift 2 ;;
    --memory=*)      MEMORY="${1#*=}"; shift ;;
    --cpus)          [[ $# -ge 2 && -n "$2" && "$2" != -* ]] || { err "--cpus requires a value"; exit 2; }
                     CPUS="$2"; shift 2 ;;
    --cpus=*)        CPUS="${1#*=}"; shift ;;
    -h|--help)       usage; exit 0 ;;
    *)               usage >&2; err "unknown option: $1"; exit 2 ;;
  esac
done

case "$MODE" in
  iso|disk|e2e|gui) ;;
  *) err "invalid --mode '$MODE' (expected iso, disk, e2e or gui)"; exit 2 ;;
esac
if [[ "$MODE" == "gui" && "$DISK_SET" -eq 0 ]]; then
  DISK="build/vm-gui-disk.img"
fi

# -------------------------------------------------------------- preflight ---

preflight() {
  local rc=0
  local py
  py="$(python_bin || true)"

  check() {
    local label="$1"; shift
    if "$@" >/dev/null 2>&1; then
      echo "  OK    $label"
    else
      echo "  FAIL  $label" >&2
      rc=1
    fi
  }

  echo "vm-test: preflight"
  check "qemu-system-x86_64 binary" command -v qemu-system-x86_64
  check "/dev/kvm device node"      test -e /dev/kvm
  check "OVMF CODE firmware"        test -f "$OVMF_CODE_PATH"
  check "btrfs tool"                command -v btrfs
  if command -v mkfs.fat >/dev/null 2>&1; then
    echo "  OK    mkfs.fat"
  elif command -v mkfs.vfat >/dev/null 2>&1; then
    echo "  OK    mkfs.fat (via mkfs.vfat)"
  else
    echo "  FAIL  mkfs.fat not found" >&2
    rc=1
  fi
  check "python interpreter"        test -n "$py"
  check "vm_serial_driver.py present" test -f "$DRIVER"

  if [[ -n "$py" && -f "$DRIVER" ]]; then
    if "$py" "$DRIVER" --self-check; then
      echo "  OK    driver self-check"
    else
      echo "  FAIL  driver self-check" >&2
      rc=1
    fi
  fi

  if (( rc )); then
    echo "vm-test: preflight FAILED" >&2
    return 1
  fi
  echo "vm-test: preflight passed"
  return 0
}

if (( PREFLIGHT )); then
  preflight
  exit $?
fi

# --------------------------------------------------------------- run modes ---

py="$(python_bin || true)"
[[ -n "$py" ]] || { err "python3 not found"; exit 1; }
[[ -f "$DRIVER" ]] || { err "driver not found: $DRIVER"; exit 1; }

# Resolve/prepare the disk image path (relative to the repo root).
case "$DISK" in
  /*) DISK_ABS="$DISK" ;;
  *)  DISK_ABS="$REPO_ROOT/$DISK" ;;
esac
mkdir -p "$(dirname -- "$DISK_ABS")"

# Resolve the ISO: explicit --iso, or auto-download into build/.
if [[ -z "$ISO" && $DOWNLOAD_ISO -eq 1 ]]; then
  ISO="$REPO_ROOT/build/archlinux-x86_64.iso"
  mkdir -p "$(dirname -- "$ISO")"
  if [[ ! -f "$ISO" ]]; then
    echo "vm-test: downloading $ARCH_LATEST_URL -> $ISO"
    if command -v curl >/dev/null 2>&1; then
      curl -fL --retry 3 -o "$ISO" "$ARCH_LATEST_URL"
    elif command -v wget >/dev/null 2>&1; then
      wget -O "$ISO" "$ARCH_LATEST_URL"
    else
      err "need curl or wget to --download-iso"; exit 1
    fi
  fi
fi

if [[ "$MODE" == "gui" ]]; then
  if (( REBUILD )) || [[ ! -f "$DISK_ABS" ]]; then
    rm -f "$DISK_ABS"
    if [[ -z "$ISO" && -f "$REPO_ROOT/build/archlinux-x86_64.iso" ]]; then
      ISO="$REPO_ROOT/build/archlinux-x86_64.iso"
    fi
    [[ -n "$ISO" ]] || { err "--mode gui needs an ISO to provision $DISK_ABS (pass --iso or --download-iso)"; exit 1; }
    [[ -f "$ISO" ]] || { err "ISO not found: $ISO"; exit 1; }
    install_args=("$DRIVER" "--mode" "install-only" "--disk" "$DISK_ABS" "--iso" "$ISO" "--repo-root" "$REPO_ROOT" "--password" "${VM_GUI_PASSWORD:-arch}")
    (( NO_KVM )) && install_args+=("--no-kvm")
    (( DIRECT_KERNEL )) || command -v bsdtar >/dev/null 2>&1 && install_args+=("--direct-kernel")
    [[ -n "$MEMORY" ]] && install_args+=("--memory" "$MEMORY")
    [[ -n "$CPUS" ]] && install_args+=("--cpus" "$CPUS")
    echo "vm-test: provisioning interactive VM disk at $DISK_ABS..."
    "$py" "${install_args[@]}"
  fi
  GUI_VARS="$(dirname -- "$DISK_ABS")/gui-ovmf-vars.fd"
  OVMF_VARS_TMPL="${OVMF_VARS_TEMPLATE:-/usr/share/ovmf/OVMF_VARS_4M.fd}"
  [[ -f "$GUI_VARS" ]] || cp "$OVMF_VARS_TMPL" "$GUI_VARS"
  GUI_MEM="${MEMORY:-4096}"
  GUI_CPUS="${CPUS:-4}"
  GUI_DISP="${QEMU_DISPLAY:-sdl}"
  echo "vm-test: launching interactive desktop VM (SDDM login: user 'arch' / password '${VM_GUI_PASSWORD:-arch}')"
  qemu_args=(
    qemu-system-x86_64 -machine q35,accel=kvm -cpu host
    -m "$GUI_MEM" -smp "$GUI_CPUS"
    -drive "if=pflash,format=raw,readonly=on,file=$OVMF_CODE_PATH"
    -drive "if=pflash,format=raw,file=$GUI_VARS"
    -drive "file=$DISK_ABS,format=raw,if=virtio"
    -device virtio-vga-gl -display "${GUI_DISP},gl=on"
    -netdev user,id=net0 -device virtio-net-pci,netdev=net0
  )
  (( NO_KVM )) && qemu_args=(
    qemu-system-x86_64 -machine q35 -m "$GUI_MEM" -smp "$GUI_CPUS"
    -drive "if=pflash,format=raw,readonly=on,file=$OVMF_CODE_PATH"
    -drive "if=pflash,format=raw,file=$GUI_VARS"
    -drive "file=$DISK_ABS,format=raw,if=virtio"
    -device virtio-vga-gl -display "${GUI_DISP},gl=on"
    -netdev user,id=net0 -device virtio-net-pci,netdev=net0
  )
  exec "${qemu_args[@]}"
fi

if [[ -z "$ISO" && "$MODE" != "disk" ]]; then
  usage >&2
  err "--mode $MODE needs --iso <path> (or --download-iso)"
  exit 2
fi
if [[ -n "$ISO" ]]; then
  [[ -f "$ISO" ]] || { err "ISO not found: $ISO"; exit 1; }
elif [[ "$MODE" == "disk" ]]; then
  [[ -f "$DISK_ABS" ]] || { err "--mode disk without --iso requires existing disk: $DISK_ABS"; exit 1; }
fi

driver_args=("$DRIVER" "--mode" "$MODE" "--disk" "$DISK_ABS" "--repo-root" "$REPO_ROOT")
[[ -n "$ISO" ]] && driver_args+=("--iso" "$ISO")
(( NO_KVM )) && driver_args+=("--no-kvm")
(( DIRECT_KERNEL )) && driver_args+=("--direct-kernel")
(( KEEP_ARTIFACTS )) && driver_args+=("--keep-artifacts")
[[ -n "$MEMORY" ]] && driver_args+=("--memory" "$MEMORY")
[[ -n "$CPUS" ]] && driver_args+=("--cpus" "$CPUS")

echo "vm-test: running mode=$MODE"
exec "$py" "${driver_args[@]}"

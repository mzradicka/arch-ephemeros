#!/usr/bin/env bash
# build-iso.sh -- build the Arch Ephemeros live/installer ISO from iso/.
#
# --check validates the ArchISO profile overlay without root or mkarchiso.
# A full build stages the upstream archiso `releng` profile, overlays iso/,
# injects this repo into airootfs/opt/arch-ephemeros, forces a serial
# console for headless QEMU verification, and runs mkarchiso as root.
set -euo pipefail

SCRIPT_PATH="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)/$(basename -- "${BASH_SOURCE[0]}")"
REPO_ROOT="$(dirname -- "$(dirname -- "$SCRIPT_PATH")")"
PROFILE_DIR="$REPO_ROOT/iso"
RELENG_DIR="/usr/share/archiso/configs/releng"

MODE="build"
OUT_DIR="build"
WORK_DIR="work/iso"
VERSION="0.3.0"
SERIAL_CONSOLE="console=ttyS0,115200"
# Sibling ephemeros-dots checkout bundled into the live system so the dots
# editor works offline; override with EPHEMEROS_DOTS_DIR=...
DOTS_DIR="${EPHEMEROS_DOTS_DIR:-$REPO_ROOT/../ephemeros-dots}"

usage() {
  cat <<'EOF'
Usage: scripts/build-iso.sh [OPTIONS]

Options:
  --check           Validate the iso/ ArchISO profile (structure, bash
                    syntax, packages, zero secrets). No root or archiso
                    installation required.
  --out <dir>       Output directory for the built ISO (default: build/).
  --work <dir>      mkarchiso work directory (default: work/iso).
  --version <ver>   ISO version stamped into profiledef.sh (default: 0.3.0).
  -h, --help        Show this help and exit.

Full builds require root and the `archiso` package (mkarchiso).
The sibling ephemeros-dots checkout (EPHEMEROS_DOTS_DIR, default
../ephemeros-dots) is bundled into airootfs/opt/ephemeros-dots when present.
EOF
}

err() {
  echo "build-iso: error: $*" >&2
  exit 1
}

# ---------------------------------------------------------------- check ---

check_profile() {
  local required=(
    "profiledef.sh"
    "packages.x86_64"
    "pacman.conf"
    "airootfs/etc/motd"
    "airootfs/root/.bash_profile"
    "airootfs/etc/labwc/autostart"
    "airootfs/etc/labwc/rc.xml"
    "airootfs/etc/systemd/system/getty@tty1.service.d/autologin.conf"
    "airootfs/usr/local/bin/ephemeros-live-setup"
    "airootfs/usr/local/bin/ephemeros-live-gui"
    "airootfs/usr/local/bin/ephemeros-ctl"
    "airootfs/usr/local/bin/ephemeros-ui"
    "airootfs/usr/local/bin/ephemeros-installer"
    "airootfs/usr/local/bin/ephemeros-dotsctl"
    "airootfs/usr/local/bin/ephemeros-dots-settings"
  )
  local f
  for f in "${required[@]}"; do
    [[ -f "$PROFILE_DIR/$f" ]] || err "missing profile file: iso/$f"
  done
  for f in airootfs/usr/local/bin/ephemeros-live-setup \
    airootfs/usr/local/bin/ephemeros-live-gui \
    airootfs/usr/local/bin/ephemeros-ctl \
    airootfs/usr/local/bin/ephemeros-ui \
    airootfs/usr/local/bin/ephemeros-installer \
    airootfs/usr/local/bin/ephemeros-dotsctl \
    airootfs/usr/local/bin/ephemeros-dots-settings \
    airootfs/etc/labwc/autostart; do
    [[ -x "$PROFILE_DIR/$f" ]] || err "iso/$f is not executable"
  done

  # Shell syntax (builder itself, profiledef, live launcher + wrappers).
  bash -n "$SCRIPT_PATH" || err "syntax error in scripts/build-iso.sh"
  bash -n "$PROFILE_DIR/profiledef.sh" || err "syntax error in iso/profiledef.sh"
  bash -n "$PROFILE_DIR/airootfs/root/.bash_profile" ||
    err "syntax error in iso/airootfs/root/.bash_profile"
  for f in airootfs/usr/local/bin/ephemeros-live-setup \
    airootfs/usr/local/bin/ephemeros-live-gui \
    airootfs/usr/local/bin/ephemeros-ctl \
    airootfs/usr/local/bin/ephemeros-ui \
    airootfs/usr/local/bin/ephemeros-installer \
    airootfs/usr/local/bin/ephemeros-dotsctl \
    airootfs/usr/local/bin/ephemeros-dots-settings \
    airootfs/etc/labwc/autostart; do
    bash -n "$PROFILE_DIR/$f" || err "syntax error in iso/$f"
  done
  [[ -x "$PROFILE_DIR/airootfs/usr/local/bin/ephemeros-live-setup" ]] ||
    err "iso/airootfs/usr/local/bin/ephemeros-live-setup is not executable"

  # profiledef.sh contract (sourced in a subshell, never executed further).
  (
    set -eu
    # Same pre-declaration mkarchiso performs before sourcing profiledef.sh,
    # so the associative-array bracket syntax below parses correctly.
    declare -gA file_permissions
    # shellcheck disable=SC1091
    source "$PROFILE_DIR/profiledef.sh"
    [[ "$iso_name" == "arch-ephemeros" ]]
    [[ -n "$iso_label" && -n "$iso_publisher" && -n "$iso_application" ]]
    [[ -n "$iso_version" ]]
    [[ "$install_dir" == "arch" ]]
    [[ "$arch" == "x86_64" ]]
    [[ "$pacman_conf" == "pacman.conf" ]]
    [[ " ${buildmodes[*]} " == *" iso "* ]]
    [[ " ${bootmodes[*]} " == *" bios.syslinux.mbr "* ]]
    [[ " ${bootmodes[*]} " == *" uefi-x64.systemd-boot.esp "* ]]
    [[ "${file_permissions[/usr/local/bin/ephemeros-live-setup]:-}" == "0:0:755" ]]
    [[ "${file_permissions[/usr/local/bin/ephemeros-live-gui]:-}" == "0:0:755" ]]
    [[ "${file_permissions[/usr/local/bin/ephemeros-installer]:-}" == "0:0:755" ]]
  ) || err "iso/profiledef.sh violates the arch-ephemeros profile contract"

  # packages.x86_64: non-empty, minimal plain Arch, zero vendor bloat.
  local count pkg
  count="$(grep -Ecve '^[[:space:]]*(#|$)' "$PROFILE_DIR/packages.x86_64")"
  (( count > 0 )) || err "iso/packages.x86_64 lists no packages"
  if grep -qi 'cachyos' "$PROFILE_DIR/packages.x86_64"; then
    err "iso/packages.x86_64 must stay on plain Arch (CachyOS reference found)"
  fi
  for pkg in base linux linux-firmware btrfs-progs dosfstools arch-install-scripts \
    networkmanager git github-cli python python-yaml mkinitcpio grub efibootmgr \
    labwc foot pyside6 qt6-wayland mesa seatd polkit xkeyboard-config wl-clipboard \
    ttf-jetbrains-mono-nerd ttf-dejavu python-setuptools python-wheel; do
    grep -qxF "$pkg" "$PROFILE_DIR/packages.x86_64" ||
      err "iso/packages.x86_64 missing required package: $pkg"
  done

  # pacman.conf: standard Arch repos, default signature policy.
  local sect
  for sect in '\[options\]' '\[core\]' '\[extra\]'; do
    grep -Eq "$sect" "$PROFILE_DIR/pacman.conf" ||
      err "iso/pacman.conf missing section: $sect"
  done
  grep -qF 'SigLevel    = Required DatabaseOptional' "$PROFILE_DIR/pacman.conf" ||
    err "iso/pacman.conf must use 'SigLevel = Required DatabaseOptional'"
  grep -qF '/etc/pacman.d/mirrorlist' "$PROFILE_DIR/pacman.conf" ||
    err "iso/pacman.conf must include /etc/pacman.d/mirrorlist"

  # airootfs contract.
  grep -q 'ephemeros-live-setup' "$PROFILE_DIR/airootfs/etc/motd" ||
    err "iso/airootfs/etc/motd must mention ephemeros-live-setup"
  grep -q 'ephemeros-ctl' "$PROFILE_DIR/airootfs/etc/motd" ||
    err "iso/airootfs/etc/motd must mention ephemeros-ctl"
  grep -q 'ephemeros-live-gui' "$PROFILE_DIR/airootfs/etc/motd" ||
    err "iso/airootfs/etc/motd must mention ephemeros-live-gui"
  grep -qF -- '--autologin root' \
    "$PROFILE_DIR/airootfs/etc/systemd/system/getty@tty1.service.d/autologin.conf" ||
    err "autologin.conf must configure tty1 root autologin"
  # The Wayland autostart must stay strictly on tty1 (serial e2e console
  # on ttyS0 has to remain a plain root bash) with nogui + respawn guards.
  grep -q '"/dev/tty1"' "$PROFILE_DIR/airootfs/root/.bash_profile" ||
    err "root/.bash_profile must gate the live GUI on /dev/tty1"
  grep -q 'ephemeros.nogui=1' "$PROFILE_DIR/airootfs/root/.bash_profile" ||
    err "root/.bash_profile must honour ephemeros.nogui=1"
  grep -q '/run/ephemeros-gui-started' "$PROFILE_DIR/airootfs/root/.bash_profile" ||
    err "root/.bash_profile must guard against respawn loops via /run/ephemeros-gui-started"
  grep -q 'ephemeros-installer' "$PROFILE_DIR/airootfs/etc/labwc/autostart" ||
    err "etc/labwc/autostart must launch ephemeros-installer"

  scan_secrets
}

scan_secrets() {
  local hits
  hits="$(find "$PROFILE_DIR" "$REPO_ROOT/scripts" \( \
    -name '.env' -o -name '.env.*' -o -name '*.pem' -o -name '*.key' \
    -o -name 'id_rsa*' -o -name 'id_ed25519*' -o -name '*.token' \
    -o -name 'account.yaml' -o -name 'local-config.yaml' \) 2>/dev/null || true)"
  [[ -z "$hits" ]] || err "secret-looking files inside the ISO profile:
$hits"
  if grep -rElq 'ghp_[A-Za-z0-9]{36}|github_pat_[A-Za-z0-9_]{22,}|AKIA[0-9A-Z]{16}|-----BEGIN [A-Z ]*PRIVATE KEY-----' \
    "$PROFILE_DIR" "$REPO_ROOT/scripts" 2>/dev/null; then
    err "credential/token pattern found in iso/ or scripts/"
  fi
}

# ---------------------------------------------------------------- build ---

build_iso() {
  command -v mkarchiso >/dev/null 2>&1 ||
    err "mkarchiso not found -- install the 'archiso' package (pacman -S archiso)"
  [[ $EUID -eq 0 ]] || err "building the ISO requires root (mkarchiso); use 'sudo bash scripts/build-iso.sh' or 'scripts/build-iso.sh --check' for validation"
  [[ -d $RELENG_DIR ]] || err "upstream releng profile not found at $RELENG_DIR"

  check_profile

  [[ $OUT_DIR == /* ]] || OUT_DIR="$REPO_ROOT/$OUT_DIR"
  [[ $WORK_DIR == /* ]] || WORK_DIR="$REPO_ROOT/$WORK_DIR"
  mkdir -p "$OUT_DIR" "$WORK_DIR"

  local staging="$OUT_DIR/.profile-staging"
  rm -rf "$staging"
  mkdir -p "$staging"
  echo "==> Staging releng profile from $RELENG_DIR"
  cp -a "$RELENG_DIR/." "$staging/"

  echo "==> Overlaying iso/ profile"
  cp -a "$PROFILE_DIR/." "$staging/"
  sed -i "s/^iso_version=.*/iso_version=\"$VERSION\"/" "$staging/profiledef.sh"

  echo "==> Injecting repo into airootfs/opt/arch-ephemeros"
  local inject="$staging/airootfs/opt/arch-ephemeros"
  mkdir -p "$inject"
  tar -C "$REPO_ROOT" \
    --exclude='./.git' --exclude='./plans' --exclude='./build' \
    --exclude='./work' --exclude='./releases' --exclude='./local' \
    --exclude='./secrets' --exclude='./latest' \
    --exclude='__pycache__' --exclude='*.pyc' --exclude='.venv' \
    --exclude='*.iso' --exclude='*.img' --exclude='*.qcow2' \
    -cf - . | tar -C "$inject" -xf -
  chmod 755 "$inject/install.sh" 2>/dev/null || true
  find "$inject/scripts" -maxdepth 1 -name '*.sh' -exec chmod 755 {} + 2>/dev/null || true

  if [[ -d "$DOTS_DIR/src" ]]; then
    echo "==> Bundling ephemeros-dots from $DOTS_DIR into airootfs/opt/ephemeros-dots"
    local dots_inject="$staging/airootfs/opt/ephemeros-dots"
    mkdir -p "$dots_inject"
    tar -C "$DOTS_DIR" \
      --exclude='./.git' --exclude='__pycache__' --exclude='*.pyc' --exclude='.venv' \
      --exclude='./build' --exclude='./work' --exclude='./releases' --exclude='./latest' \
      -cf - . | tar -C "$dots_inject" -xf -
    chmod 755 "$dots_inject/install.sh" 2>/dev/null || true
  else
    echo "==> No sibling ephemeros-dots checkout ($DOTS_DIR); the target clones it from GitHub instead"
  fi

  echo "==> Appending $SERIAL_CONSOLE to loader/syslinux configs (headless QEMU)"
  local conf
  while IFS= read -r -d '' conf; do
    grep -q 'console=ttyS0' "$conf" && continue
    sed -i -E "/^(options|APPEND|append)([[:space:]]|\$)/ s/[[:space:]]*\$/ $SERIAL_CONSOLE/" "$conf"
  done < <(find "$staging" \( -path '*/boot/loader/entries/*.conf' -o -path '*/syslinux/*.conf' \) -type f -print0)

  echo "==> Running mkarchiso (out=$OUT_DIR work=$WORK_DIR)"
  mkarchiso -v -w "$WORK_DIR" -o "$OUT_DIR" "$staging"
  rm -rf "$staging"

  local iso="$OUT_DIR/arch-ephemeros-${VERSION}-x86_64.iso"
  if [[ ! -f $iso ]]; then
    iso="$(find "$OUT_DIR" -maxdepth 1 -name '*.iso' -type f -printf '%T@ %p\n' |
      sort -rn | head -n1 | cut -d' ' -f2- || true)"
  fi
  [[ -n "$iso" && -f "$iso" ]] || err "mkarchiso finished but no ISO was produced in $OUT_DIR"
  (cd "$(dirname "$iso")" && sha256sum "$(basename "$iso")" > "$(basename "$iso").sha256")
  echo "==> ISO:    $iso"
  echo "==> SHA256: $iso.sha256"
}

# ----------------------------------------------------------------- main ---

while (( $# > 0 )); do
  case "$1" in
    --check)
      MODE="check"
      shift
      ;;
    --out)
      [[ $# -ge 2 && -n $2 && $2 != -* ]] || err "--out requires a directory"
      OUT_DIR="$2"
      shift 2
      ;;
    --work)
      [[ $# -ge 2 && -n $2 && $2 != -* ]] || err "--work requires a directory"
      WORK_DIR="$2"
      shift 2
      ;;
    --version)
      [[ $# -ge 2 && -n $2 && $2 != -* ]] || err "--version requires a value"
      [[ $2 =~ ^[A-Za-z0-9._-]+$ ]] || err "invalid version string: $2"
      VERSION="$2"
      shift 2
      ;;
    -h | --help)
      usage
      exit 0
      ;;
    *)
      err "unknown option: $1 (see --help)"
      ;;
  esac
done

case "$MODE" in
  check)
    check_profile
    echo "build-iso: iso/ profile check passed"
    ;;
  build)
    build_iso
    ;;
esac

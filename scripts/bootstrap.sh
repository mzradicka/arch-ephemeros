#!/usr/bin/env bash
# bootstrap.sh -- unattended Arch + ephemeros host bootstrap from a live ISO.
#
# Partitions <disk> (512MiB FAT32 ESP + remaining Btrfs), creates the
# @golden-root / @golden-home / @presets / @persist subvolume layout, pacstraps
# a plain Arch desktop base from the blueprint (v0.3.0 defaults: GRUB
# bootloader, SDDM greeter, casual preset, nordic-frost palette), installs
# arch-ephemeros into /opt/arch-ephemeros plus ephemeros-dots into
# /opt/ephemeros-dots inside the target, wires the mkinitcpio ephemeros hook,
# installs the bootloader, generates @persist mount units and boot entries via
# ephemeros-ctl, renders the bespoke GRUB theme + wallpaper from the chosen
# palette, and snapshots the golden pair into @live-* plus a cached
# preset. Run as root from an Arch ISO. --dry-run prints the full plan and
# touches nothing. The script itself stores no credentials; user passwords are
# only ever set via --password (process args, never files) or passwd.
set -euo pipefail

SCRIPT_PATH="$(cd -- "$(dirname -- "${BASH_SOURCE[0]:-$0}")" >/dev/null 2>&1 && pwd)/$(basename -- "${BASH_SOURCE[0]:-$0}")"
REPO_ROOT="$(dirname -- "$(dirname -- "$SCRIPT_PATH")")"

DISK=""
TARGET="/mnt"
USERNAME="arch"
SYSTEM_HOSTNAME="ephemeros"
BOOTLOADER="grub"
BLUEPRINT=""
PRESET="casual"
USER_PASSWORD=""
LOCALE="en_US.UTF-8"
KEYMAP="us"
TIMEZONE="UTC"
# Empty until set by --palette / --grub-mode / --sddm-theme; the blueprint
# fills whatever the CLI left open, the script's own defaults close the rest.
PALETTE=""
GRUB_MODE=""
SDDM_THEME=""
SKIP_PRESET_PACKAGES=0
AUTO_RESET=0
UNATTENDED=0
VM_SERIAL=0
DRY_RUN=0

# Minimal set the installer itself always needs; the full desktop list comes
# from blueprint base.yaml (grub, sddm, qt6-*, ...). Kept lean on purpose.
REQUIRED_PACKAGES=(
  base linux btrfs-progs dosfstools networkmanager git
  python python-yaml python-pip python-setuptools python-wheel polkit efibootmgr
)
FALLBACK_PACKAGES=(
  base linux linux-firmware mkinitcpio systemd openssh
  btrfs-progs dosfstools networkmanager sudo polkit git github-cli
  python python-yaml python-pip python-setuptools python-wheel
)

usage() {
  cat <<'EOF'
Usage: scripts/bootstrap.sh [OPTIONS]

Options:
  --disk <dev>             Target disk to partition (required), e.g. /dev/vda.
  --target <mount>         Install mount point (default: /mnt).
  --user <name>            Primary user to create (default: arch).
  --hostname <name>        Machine hostname (default: ephemeros).
  --bootloader <system>    grub | systemd-boot | limine (default: grub).
  --blueprint <url|path>   Blueprint repo/dir providing base.yaml
                           (default: bundled blueprint-template/).
  --preset <name>          Preset to cache as a snapshot (default: casual).
  --password <pw>          Set initial password for --user non-interactively.
  --locale <locale>        System LANG/locale (default: en_US.UTF-8).
  --keymap <map>           vconsole keymap, e.g. us, cz-qwertz, de, uk (default: us).
  --timezone <zone>        zoneinfo path, e.g. Europe/Prague (default: UTC).
  --palette <id>           Theme palette: editorial-light, nordic-frost,
                           terracotta-warm, midnight-indigo (default: nordic-frost).
  --sddm-theme <theme>     Anime greeter theme: astronaut, qylock, silent
                           (default: astronaut; all three are installed).
  --grub-mode <mode>       GRUB theme mode: preset-sync | unified (default: preset-sync).
  --skip-preset-packages   Keep @live-root lean instead of installing --preset packages.
  --auto-reset             Enable auto_reset=1 in @persist/.state/auto_reset.
  --unattended             No interactive prompts (no passwd prompts).
  --vm-serial              Install serial-getty@ttyS0 autologin + ttyS0 console (for VM tests).
  --dry-run                Validate flags, print the full plan, exit 0.
  -h, --help               Show this help and exit.

Run from a booted Arch ISO as root. --disk is destructive: existing
partitions on the target disk are overwritten.
EOF
}

say() {
  printf 'bootstrap: %s\n' "$*"
}

fail() {
  printf 'bootstrap: error: %s\n' "$*" >&2
  exit 1
}

# run <cmd...> executes the command, or only prints it in dry-run mode.
run() {
  if (( DRY_RUN )); then
    printf 'bootstrap: [dry-run] %s\n' "$*"
  else
    "$@"
  fi
}

# chrun <cmd...> runs a command inside the target via arch-chroot.
chrun() {
  run arch-chroot "$TARGET" "$@"
}

# ------------------------------------------------------------------ flags ---

while [[ $# -gt 0 ]]; do
  case "$1" in
    --disk)        [[ $# -ge 2 && -n "$2" ]] || fail "--disk requires a value"
                   DISK="$2"; shift 2 ;;
    --disk=*)      DISK="${1#*=}"; shift ;;
    --target)      [[ $# -ge 2 && -n "$2" ]] || fail "--target requires a value"
                   TARGET="$2"; shift 2 ;;
    --target=*)    TARGET="${1#*=}"; shift ;;
    --user)        [[ $# -ge 2 && -n "$2" ]] || fail "--user requires a value"
                   USERNAME="$2"; shift 2 ;;
    --user=*)      USERNAME="${1#*=}"; shift ;;
    --hostname)    [[ $# -ge 2 && -n "$2" ]] || fail "--hostname requires a value"
                   SYSTEM_HOSTNAME="$2"; shift 2 ;;
    --hostname=*)  SYSTEM_HOSTNAME="${1#*=}"; shift ;;
    --bootloader)  [[ $# -ge 2 && -n "$2" ]] || fail "--bootloader requires a value"
                   BOOTLOADER="$2"; shift 2 ;;
    --bootloader=*) BOOTLOADER="${1#*=}"; shift ;;
    --blueprint)   [[ $# -ge 2 && -n "$2" ]] || fail "--blueprint requires a value"
                   BLUEPRINT="$2"; shift 2 ;;
    --blueprint=*) BLUEPRINT="${1#*=}"; shift ;;
    --preset)      [[ $# -ge 2 && -n "$2" ]] || fail "--preset requires a value"
                   PRESET="$2"; shift 2 ;;
    --preset=*)    PRESET="${1#*=}"; shift ;;
    --password)    [[ $# -ge 2 ]] || fail "--password requires a value"
                   USER_PASSWORD="$2"; shift 2 ;;
    --password=*)  USER_PASSWORD="${1#*=}"; shift ;;
    --locale)      [[ $# -ge 2 && -n "$2" ]] || fail "--locale requires a value"
                   LOCALE="$2"; shift 2 ;;
    --locale=*)    LOCALE="${1#*=}"; shift ;;
    --keymap)      [[ $# -ge 2 && -n "$2" ]] || fail "--keymap requires a value"
                   KEYMAP="$2"; shift 2 ;;
    --keymap=*)    KEYMAP="${1#*=}"; shift ;;
    --timezone)    [[ $# -ge 2 && -n "$2" ]] || fail "--timezone requires a value"
                   TIMEZONE="$2"; shift 2 ;;
    --timezone=*)  TIMEZONE="${1#*=}"; shift ;;
    --palette)     [[ $# -ge 2 && -n "$2" ]] || fail "--palette requires a value"
                   PALETTE="$2"; shift 2 ;;
    --palette=*)   PALETTE="${1#*=}"; shift ;;
    --sddm-theme)  [[ $# -ge 2 && -n "$2" ]] || fail "--sddm-theme requires a value"
                   SDDM_THEME="$2"; shift 2 ;;
    --sddm-theme=*) SDDM_THEME="${1#*=}"; shift ;;
    --grub-mode)   [[ $# -ge 2 && -n "$2" ]] || fail "--grub-mode requires a value"
                   GRUB_MODE="$2"; shift 2 ;;
    --grub-mode=*) GRUB_MODE="${1#*=}"; shift ;;
    --skip-preset-packages) SKIP_PRESET_PACKAGES=1; shift ;;
    --auto-reset)  AUTO_RESET=1; shift ;;
    --unattended)  UNATTENDED=1; shift ;;
    --vm-serial)   VM_SERIAL=1; shift ;;
    --dry-run)     DRY_RUN=1; shift ;;
    -h|--help)     usage; exit 0 ;;
    *)             usage >&2; fail "unknown option: $1" ;;
  esac
done

# -------------------------------------------------------------- validation --

[[ -n "$DISK" ]] || { usage >&2; fail "--disk is required (e.g. --disk /dev/vda)"; }
[[ "${DISK:0:5}" == "/dev/" ]] || fail "--disk must be a device path under /dev (got: $DISK)"

case "$BOOTLOADER" in
  grub|systemd-boot|limine) ;;
  *) fail "invalid --bootloader '$BOOTLOADER' (expected grub, systemd-boot or limine)" ;;
esac

[[ -n "$TARGET" && "${TARGET:0:1}" == "/" ]] || fail "--target must be an absolute path"
TARGET="${TARGET%/}"
[[ -n "$TARGET" ]] || TARGET="/"

[[ "$USERNAME" =~ ^[a-z_][a-z0-9_-]*$ ]] || fail "invalid --user name: $USERNAME"
[[ "$SYSTEM_HOSTNAME" =~ ^[A-Za-z0-9]([A-Za-z0-9-]*[A-Za-z0-9])?$ ]] ||
  fail "invalid --hostname: $SYSTEM_HOSTNAME"
[[ "$PRESET" =~ ^[A-Za-z0-9][A-Za-z0-9._-]*$ ]] || fail "invalid --preset name: $PRESET"
[[ "$LOCALE" =~ ^[A-Za-z]{2,4}_[A-Za-z]{2}(\.[A-Za-z0-9-]+)?$ ]] ||
  fail "invalid --locale '$LOCALE' (expected e.g. en_US.UTF-8)"
[[ "$KEYMAP" =~ ^[a-z0-9][a-z0-9._-]*$ ]] || fail "invalid --keymap '$KEYMAP'"
[[ "$TIMEZONE" =~ ^[A-Za-z0-9_-]+(/[A-Za-z0-9_-]+)*$ ]] ||
  fail "invalid --timezone '$TIMEZONE' (expected a zoneinfo path such as Europe/Prague)"
case "$PALETTE" in
  ""|editorial-light|nordic-frost|terracotta-warm|midnight-indigo) ;;
  *) fail "invalid --palette '$PALETTE' (expected editorial-light, nordic-frost, terracotta-warm or midnight-indigo)" ;;
esac
case "$GRUB_MODE" in
  ""|preset-sync|unified) ;;
  *) fail "invalid --grub-mode '$GRUB_MODE' (expected preset-sync or unified)" ;;
esac
case "$SDDM_THEME" in
  ""|astronaut|qylock|silent) ;;
  *) fail "invalid --sddm-theme '$SDDM_THEME' (expected astronaut, qylock or silent)" ;;
esac

if (( ! DRY_RUN )); then
  [[ "$(id -u)" -eq 0 ]] || fail "bootstrap must run as root (use the Arch ISO)"
  [[ -b "$DISK" ]] || fail "--disk $DISK is not a block device"
  for tool in parted mkfs.vfat mkfs.btrfs pacstrap arch-chroot mount blkid; do
    command -v "$tool" >/dev/null 2>&1 || fail "required tool not found: $tool"
  done
  if ! (( UNATTENDED )); then
    read -r -p "bootstrap: about to DESTROY partition tables on $DISK. Proceed? [y/N] " reply || reply="N"
    [[ "${reply:-N}" =~ ^[Yy] ]] || fail "aborted by user"
  fi
fi

# Partition device nodes: nvme0n1/mmcblk0 style names take a 'p' separator.
if [[ "$DISK" =~ [0-9]$ ]]; then
  ESP_PART="${DISK}p1"
  ROOT_PART="${DISK}p2"
else
  ESP_PART="${DISK}1"
  ROOT_PART="${DISK}2"
fi

# --------------------------------------------------------------- blueprint --

BLUEPRINT_SRC="${BLUEPRINT:-$REPO_ROOT/blueprint-template}"
BLUEPRINT_LOCAL="$BLUEPRINT_SRC"
case "$BLUEPRINT_SRC" in
  *://*|git@*)
    say "blueprint is a URL; cloning it first"
    BLUEPRINT_LOCAL="$TARGET/.ephemeros-blueprint-clone"
    run rm -rf "$BLUEPRINT_LOCAL"
    run git clone --depth 1 "$BLUEPRINT_SRC" "$BLUEPRINT_LOCAL"
    ;;
  *)
    if (( ! DRY_RUN )); then
      [[ -d "$BLUEPRINT_SRC" ]] || fail "blueprint path not found: $BLUEPRINT_SRC"
    fi
    ;;
esac

# collect_packages <base.yaml> prints the pacman package list (YAML first,
# awk fallback, empty when neither yields anything).
collect_packages() {
  local yaml="$1"
  local pkg
  [[ -f "$yaml" ]] || return 0
  if command -v python3 >/dev/null 2>&1; then
    python3 - "$yaml" <<'PY' 2>/dev/null || true
import sys
try:
    import yaml
except Exception:
    sys.exit(0)
try:
    data = yaml.safe_load(open(sys.argv[1], encoding="utf-8"))
except Exception:
    sys.exit(0)
for pkg in ((data or {}).get("packages") or {}).get("pacman") or []:
    print(pkg)
PY
    return 0
  fi
  awk '/^packages:[[:space:]]*$/{inp=1; next}
       inp && /^[[:space:]]+pacman:/{sub=1; next}
       inp && sub && /^[[:space:]]+-[[:space:]]+/{print $2; next}
       inp && sub && /^[[:space:]]*[A-Za-z]/{exit}
       inp && !sub && /^[^[:space:]]/{exit}' "$yaml"
}

PACKAGES=()
while IFS= read -r pkg; do
  [[ -n "$pkg" ]] && PACKAGES+=("$pkg")
done < <(collect_packages "$BLUEPRINT_LOCAL/base.yaml")
if ((${#PACKAGES[@]} == 0)); then
  say "no packages parsed from blueprint; using minimal fallback set"
  PACKAGES=("${FALLBACK_PACKAGES[@]}")
fi
for req in "${REQUIRED_PACKAGES[@]}"; do
  found=0
  for pkg in "${PACKAGES[@]}"; do
    [[ "$pkg" == "$req" ]] && found=1 && break
  done
  (( found )) || PACKAGES+=("$req")
done
if [[ "$BOOTLOADER" == "limine" ]] && [[ ! " ${PACKAGES[*]} " == *" limine "* ]]; then
  PACKAGES+=(limine)
fi
if [[ "$BOOTLOADER" == "grub" ]]; then
  for p in grub efibootmgr; do
    [[ " ${PACKAGES[*]} " == *" $p "* ]] || PACKAGES+=("$p")
  done
fi

# GRUB theme mode, palette and SDDM theme resolve as: explicit CLI flag >
# blueprint base.yaml > v0.3.0 script defaults. Read host-side so the dry-run
# plan prints the resolved values too.
PALETTE_BLUEPRINT=""
GRUB_MODE_BLUEPRINT=""
SDDM_THEME_BLUEPRINT=""
if [[ -f "$BLUEPRINT_LOCAL/base.yaml" ]]; then
  theme_mode="$(awk '/^grub_theme_mode:[[:space:]]*/ {print $2; exit}' "$BLUEPRINT_LOCAL/base.yaml" 2>/dev/null || true)"
  case "$theme_mode" in
    preset-sync|unified) GRUB_MODE_BLUEPRINT="$theme_mode" ;;
  esac
  sddm_cfg="$(awk '/^sddm_theme:[[:space:]]*/ {print $2; exit}' "$BLUEPRINT_LOCAL/base.yaml" 2>/dev/null || true)"
  case "$sddm_cfg" in
    astronaut|qylock|silent) SDDM_THEME_BLUEPRINT="$sddm_cfg" ;;
  esac
  palette_cfg="$(awk '/^theme_palette:[[:space:]]*/ {print $2; exit}' "$BLUEPRINT_LOCAL/base.yaml" 2>/dev/null || true)"
  case "$palette_cfg" in
    editorial-light|nordic-frost|terracotta-warm|midnight-indigo) PALETTE_BLUEPRINT="$palette_cfg" ;;
  esac
fi
GRUB_MODE="${GRUB_MODE:-${GRUB_MODE_BLUEPRINT:-preset-sync}}"
SDDM_THEME="${SDDM_THEME:-${SDDM_THEME_BLUEPRINT:-astronaut}}"
PALETTE="${PALETTE:-${PALETTE_BLUEPRINT:-nordic-frost}}"

PRESET_PACKAGES=()
PRESET_VARIANT=""
if (( ! SKIP_PRESET_PACKAGES )) && [[ -f "$BLUEPRINT_LOCAL/presets/$PRESET/preset.yaml" ]]; then
  while IFS= read -r pkg; do
    [[ -n "$pkg" ]] && PRESET_PACKAGES+=("$pkg")
  done < <(collect_packages "$BLUEPRINT_LOCAL/presets/$PRESET/preset.yaml")
  if command -v python3 >/dev/null 2>&1; then
    PRESET_VARIANT="$(python3 - "$BLUEPRINT_LOCAL/presets/$PRESET/preset.yaml" <<'PY' 2>/dev/null || true
import sys
try:
    import yaml
    data = yaml.safe_load(open(sys.argv[1], encoding="utf-8")) or {}
except Exception:
    sys.exit(0)
variants = data.get("shell_variants") or {}
if isinstance(variants, dict) and variants:
    default_sess = data.get("default_session") or ""
    for vname, vspec in variants.items():
        if isinstance(vspec, dict) and vspec.get("session") == default_sess:
            print(vname)
            sys.exit(0)
    print(next(iter(variants)))
PY
)"
  fi
fi

say "bootstrapping '$SYSTEM_HOSTNAME' user=$USERNAME disk=$DISK bootloader=$BOOTLOADER preset=$PRESET sddm_theme=$SDDM_THEME"
say "locale=$LOCALE keymap=$KEYMAP timezone=$TIMEZONE palette=$PALETTE grub_mode=$GRUB_MODE"
say "packages: ${PACKAGES[*]}"
if (( DRY_RUN )); then
  say "dry-run: validating flags and printing the plan only"
  ROOT_UUID="DRY-RUN-ROOT-UUID"
  ESP_UUID="DRY-RUN-ESP-UUID"
else
  ROOT_UUID=""
  ESP_UUID=""
fi

# ------------------------------------------------------------ partitioning --

say "partitioning $DISK: 512MiB FAT32 ESP + Btrfs root"
run parted -s "$DISK" mklabel gpt
run parted -s "$DISK" mkpart ephemeros-esp fat32 1MiB 513MiB
run parted -s "$DISK" set 1 esp on
run parted -s "$DISK" mkpart ephemeros-root 513MiB 100%
run partprobe "$DISK"
run udevadm settle

run mkfs.vfat -F 32 -n EPHEMEROS "$ESP_PART"
run mkfs.btrfs -f -L ephemeros "$ROOT_PART"

# -------------------------------------------------------------- subvolumes --

say "creating btrfs subvolumes @golden-root @golden-home @presets @persist"
run mkdir -p "$TARGET"
run mount -o subvol=/,compress=zstd:8,noatime "$ROOT_PART" "$TARGET"
run btrfs subvolume create "$TARGET/@golden-root"
run btrfs subvolume create "$TARGET/@golden-home"
run btrfs subvolume create "$TARGET/@presets"
run btrfs subvolume create "$TARGET/@persist"
run umount "$TARGET"

run mount -o subvol=@golden-root,compress=zstd:8,noatime "$ROOT_PART" "$TARGET"
run mkdir -p "$TARGET/boot" "$TARGET/home" "$TARGET/persist"
run mount "$ESP_PART" "$TARGET/boot"
run mount -o subvol=@golden-home,compress=zstd:8,noatime "$ROOT_PART" "$TARGET/home"
run mount -o subvol=@persist,compress=zstd:8,noatime "$ROOT_PART" "$TARGET/persist"

# ------------------------------------------------------------- base install -

say "pacstrap into $TARGET"
run pacstrap -K "$TARGET" "${PACKAGES[@]}"

# ---------------------------------------------------------- system config ---

chrun /usr/bin/sh -c "echo '$SYSTEM_HOSTNAME' > /etc/hostname"
chrun /usr/bin/sh -c "echo 'LANG=$LOCALE' > /etc/locale.conf"
chrun /usr/bin/sh -c "echo 'KEYMAP=$KEYMAP' > /etc/vconsole.conf"
chrun /usr/bin/sh -c "grep -q '^QT_QPA_PLATFORM=' /etc/environment 2>/dev/null || echo 'QT_QPA_PLATFORM=\"wayland;xcb\"' >> /etc/environment"
chrun /usr/bin/sh -c "test -f /etc/locale.gen || touch /etc/locale.gen; sed -i 's/^#[[:space:]]*\($LOCALE[[:space:]].*\)/\1/' /etc/locale.gen; grep -q '^[[:space:]]*$LOCALE' /etc/locale.gen || echo '$LOCALE UTF-8' >> /etc/locale.gen; locale-gen"
chrun /usr/bin/sh -c "ln -sf '/usr/share/zoneinfo/$TIMEZONE' /etc/localtime"
say "creating user $USERNAME (wheel)"
chrun useradd -m -G wheel -s /usr/bin/bash "$USERNAME"
if [[ -n "$USER_PASSWORD" ]]; then
  say "setting password for $USERNAME via --password"
  if (( DRY_RUN )); then
    printf 'bootstrap: [dry-run] chpasswd (%s)\n' "$USERNAME"
  else
    printf '%s:%s\n' "$USERNAME" "$USER_PASSWORD" | arch-chroot "$TARGET" chpasswd
  fi
elif (( ! DRY_RUN && ! UNATTENDED )); then
  say "setting passwords interactively (nothing is stored by this script)"
  chrun passwd "$USERNAME"
  chrun passwd root
fi
chrun /usr/bin/sh -c "echo '%wheel ALL=(ALL:ALL) ALL' > /etc/sudoers.d/wheel"
chrun /usr/bin/sh -c "chmod 0440 /etc/sudoers.d/wheel"

# ----------------------------------------------------- ephemeros install ----

say "installing arch-ephemeros into $TARGET/opt/arch-ephemeros"
run mkdir -p "$TARGET/opt/arch-ephemeros"
run /usr/bin/sh -c "cp -a '$REPO_ROOT/src' '$REPO_ROOT/pyproject.toml' '$REPO_ROOT/system' '$REPO_ROOT/blueprint-template' '$TARGET/opt/arch-ephemeros/'"
chrun /usr/bin/sh -c "python3 -m venv --system-site-packages /opt/arch-ephemeros/.venv"
chrun /opt/arch-ephemeros/.venv/bin/pip install --no-build-isolation --no-deps /opt/arch-ephemeros
chrun ln -sfn /opt/arch-ephemeros/.venv/bin/ephemeros-ctl /usr/local/bin/ephemeros-ctl
chrun ln -sfn /opt/arch-ephemeros/.venv/bin/ephemeros-ui /usr/local/bin/ephemeros-ui
chrun ln -sfn /opt/arch-ephemeros/.venv/bin/ephemeros-installer /usr/local/bin/ephemeros-installer
chrun install -Dm644 /opt/arch-ephemeros/system/polkit/org.ephemeros.ctl.policy /usr/share/polkit-1/actions/org.ephemeros.ctl.policy
chrun install -Dm644 /opt/arch-ephemeros/system/desktop/ephemeros-ui.desktop /usr/share/applications/ephemeros-ui.desktop
chrun install -Dm644 /opt/arch-ephemeros/system/xdg/ephemeros-tutorial.desktop /etc/xdg/autostart/ephemeros-tutorial.desktop
chrun install -Dm644 /opt/arch-ephemeros/system/sddm/10-ephemeros.conf /etc/sddm.conf.d/10-ephemeros.conf
chrun /usr/bin/sh -c "mkdir -p /boot/grub/themes/ephemeros-unified && cp -r /opt/arch-ephemeros/system/grub/themes/ephemeros-unified/. /boot/grub/themes/ephemeros-unified/"
chrun /usr/bin/sh -c 'for u in /opt/arch-ephemeros/system/systemd/*.service /opt/arch-ephemeros/system/systemd/*.timer; do [ "${u##*/}" = "ephemeros-initrd-reset.service" ] || install -Dm644 "$u" "/etc/systemd/system/${u##*/}"; done'

# --------------------------------------------------------- ephemeros-dots ---

# The dots suite ships next to the repo on the live ISO (/opt/ephemeros-dots)
# and as a sibling checkout on dev hosts; clone the public repo as a fallback
# so ephemeros-dotsctl / ephemeros-dots-settings work immediately in @live-*
# and @presets/casual-* on the installed machine.
DOTS_BUNDLED=""
for dots_cand in "$REPO_ROOT/../ephemeros-dots" "/mnt_dots" "/opt/ephemeros-dots"; do
  if [[ -f "$dots_cand/pyproject.toml" ]]; then DOTS_BUNDLED="$dots_cand"; break; fi
done
say "installing ephemeros-dots into $TARGET/opt/ephemeros-dots"
if (( DRY_RUN )) || [[ -n "$DOTS_BUNDLED" ]]; then
  say "using bundled ephemeros-dots checkout: ${DOTS_BUNDLED:-/opt/ephemeros-dots (live ISO)}"
  run rm -rf "$TARGET/opt/ephemeros-dots"
  run mkdir -p "$TARGET/opt"
  run /usr/bin/sh -c "cp -a '${DOTS_BUNDLED:-/opt/ephemeros-dots}' '$TARGET/opt/ephemeros-dots' && rm -rf '$TARGET/opt/ephemeros-dots/.git'"
else
  say "no bundled ephemeros-dots found; cloning the public repo into the target"
  if ! run git clone --depth 1 https://github.com/mzradicka/ephemeros-dots.git "$TARGET/opt/ephemeros-dots" \
     && ! run git clone --depth 1 https://github.com/mzradicka/ephemeros-dots.git "$TARGET/opt/ephemeros-dots"; then
    say "warning: ephemeros-dots clone failed (offline?); dots tools unavailable until re-install"
  fi
fi
if (( DRY_RUN )) || [[ -f "$TARGET/opt/ephemeros-dots/pyproject.toml" ]]; then
  chrun /usr/bin/sh -c "python3 -m venv --system-site-packages /opt/ephemeros-dots/.venv"
  chrun /opt/ephemeros-dots/.venv/bin/pip install --no-build-isolation --no-deps /opt/ephemeros-dots
  chrun ln -sfn /opt/ephemeros-dots/.venv/bin/ephemeros-dotsctl /usr/local/bin/ephemeros-dotsctl
  chrun ln -sfn /opt/ephemeros-dots/.venv/bin/ephemeros-dots-settings /usr/local/bin/ephemeros-dots-settings
  chrun /usr/bin/sh -c '[ -f /opt/ephemeros-dots/system/desktop/ephemeros-dots-settings.desktop ] && install -Dm644 /opt/ephemeros-dots/system/desktop/ephemeros-dots-settings.desktop /usr/share/applications/ephemeros-dots-settings.desktop || true'
fi

# ------------------------------------------------------- mkinitcpio hook ----

say "installing the ephemeros mkinitcpio hook"
chrun install -Dm644 /opt/arch-ephemeros/system/mkinitcpio/install/ephemeros /etc/initcpio/install/ephemeros
chrun install -Dm755 /opt/arch-ephemeros/system/mkinitcpio/hooks/ephemeros /etc/initcpio/hooks/ephemeros
chrun install -Dm755 /opt/arch-ephemeros/system/mkinitcpio/ephemeros-initrd-reset /usr/bin/ephemeros-initrd-reset
chrun install -Dm644 /opt/arch-ephemeros/system/systemd/ephemeros-initrd-reset.service /usr/lib/systemd/system/ephemeros-initrd-reset.service
chrun sed -i '/HOOKS=/ { /ephemeros/! s/ filesystems/ ephemeros filesystems/ }' /etc/mkinitcpio.conf
chrun mkinitcpio -P

# -------------------------------------------------------------- bootloader --

if [[ "$BOOTLOADER" == "systemd-boot" ]]; then
  say "installing systemd-boot to the ESP"
  chrun bootctl --esp-path=/boot --no-variables install
  chrun /usr/bin/sh -c "mkdir -p /boot/loader && printf 'default ephemeros-live.conf\ntimeout 5\n' > /boot/loader/loader.conf"
elif [[ "$BOOTLOADER" == "limine" ]]; then
  say "installing limine to $DISK"
  chrun limine install --uefi "$DISK" "$ESP_PART"
  chrun limine install --bios "$DISK"
  chrun limine deploy --runtime-dir=/boot
else
  say "installing GRUB to the ESP (standard + removable fallback so OVMF without NVRAM boots too)"
  chrun grub-install --target=x86_64-efi --efi-directory=/boot --bootloader-id=GRUB --no-nvram --removable
  chrun /usr/bin/sh -c "mkdir -p /etc/default && { test -f /etc/default/grub || printf 'GRUB_DEFAULT=0\nGRUB_TIMEOUT=5\nGRUB_CMDLINE_LINUX_DEFAULT=\"quiet\"\n' > /etc/default/grub; }"
  chrun /usr/bin/sh -c 'if grep -q "^GRUB_DEFAULT=" /etc/default/grub; then sed -i "s|^GRUB_DEFAULT=.*|GRUB_DEFAULT=\"Arch Ephemeros (live, ephemeral)\"|" /etc/default/grub; else echo "GRUB_DEFAULT=\"Arch Ephemeros (live, ephemeral)\"" >> /etc/default/grub; fi'
  chrun /usr/bin/sh -c "grep -q '^GRUB_DISABLE_SUBMENU=' /etc/default/grub || echo 'GRUB_DISABLE_SUBMENU=y' >> /etc/default/grub"
  chrun /usr/bin/sh -c "grep -q '^GRUB_DISABLE_OS_PROBER=' /etc/default/grub || echo 'GRUB_DISABLE_OS_PROBER=true' >> /etc/default/grub"
  chrun /usr/bin/sh -c 'for g in 10_linux 20_linux_xen 30_os-prober 30_uefi-firmware 31_efi_bootnext; do [ -e "/etc/grub.d/$g" ] && chmod -x "/etc/grub.d/$g"; done'
  say "rendering the bespoke GRUB gfxmenu theme (mode=$GRUB_MODE preset=$PRESET palette=$PALETTE)"
  chrun /usr/local/bin/ephemeros-ctl bootloader theme --mode "$GRUB_MODE" --preset "$PRESET" --no-mkconfig --theme "$PALETTE"
  say "rendering the desktop wallpaper from the $PALETTE palette (ephemeros.grub_assets.render_wallpaper_png)"
  chrun env EPHEMEROS_PALETTE="$PALETTE" /opt/arch-ephemeros/.venv/bin/python -c '
import os
from pathlib import Path
from ephemeros.grub_assets import render_wallpaper_png
from ephemeros.palettes import get_palette
Path("/usr/share/backgrounds").mkdir(parents=True, exist_ok=True)
render_wallpaper_png(Path("/usr/share/backgrounds/ephemeros-wallpaper.png"),
                     get_palette(os.environ["EPHEMEROS_PALETTE"]))
' || say "warning: wallpaper render failed (offline or missing venv); continuing"
fi

# -------------------------------------------- persist state + blueprint -----

say "seeding @persist with the blueprint + state directory"
run mkdir -p "$TARGET/persist/.state" "$TARGET/persist/blueprint"
run cp -a "$BLUEPRINT_LOCAL/." "$TARGET/persist/blueprint/"
if (( AUTO_RESET )); then
  run /usr/bin/sh -c "printf '1\n' > '$TARGET/persist/.state/auto_reset'"
  run /usr/bin/sh -c "printf 'preset:%s\n' '$PRESET' > '$TARGET/persist/.state/default_reset_target'"
fi
if (( ! DRY_RUN )); then
  ROOT_UUID="$(blkid -s UUID -o value "$ROOT_PART")"
  ESP_UUID="$(blkid -s UUID -o value "$ESP_PART")"
fi
run /usr/bin/sh -c "printf '%s\n' '$ROOT_UUID' > '$TARGET/persist/.state/root_uuid'"

say "linking /etc/ephemeros/blueprint -> /persist/blueprint and sharing state dirs"
run mkdir -p "$TARGET/etc/ephemeros"
run ln -sfn /persist/blueprint "$TARGET/etc/ephemeros/blueprint"
run mkdir -p "$TARGET/persist/state" "$TARGET/persist/state/dots"
chrun /usr/bin/sh -c "chown -R '$USERNAME':wheel /persist/state /persist/blueprint && chmod 2775 /persist/state /persist/state/dots /persist/blueprint"
chrun /usr/bin/sh -c "test -f /persist/.state/account.yaml && chmod 600 /persist/.state/account.yaml || true"

say "writing /etc/fstab for /home (@live-home) and /boot (ESP)"
run /usr/bin/sh -c "cat > '$TARGET/etc/fstab' <<FSTAB
# Generated by arch-ephemeros bootstrap.sh
UUID=$ROOT_UUID  /home  btrfs  rw,noatime,compress=zstd:8,subvol=@live-home  0  0
UUID=$ESP_UUID   /boot  vfat   rw,relatime,fmask=0022,dmask=0022,codepage=437,iocharset=ascii,shortname=mixed,utf8,errors=remount-ro  0  2
FSTAB"

chrun /usr/local/bin/ephemeros-ctl persist sync --root-uuid "$ROOT_UUID"
chrun /usr/local/bin/ephemeros-ctl bootloader sync --type "$BOOTLOADER" --root-uuid "$ROOT_UUID"
say "installing SDDM anime/styled themes (astronaut, qylock, silent; active=$SDDM_THEME)"
if (( DRY_RUN )); then
  for sddm_t in astronaut qylock silent; do
    chrun /usr/local/bin/ephemeros-ctl sddm install "$sddm_t"
  done
  chrun /usr/local/bin/ephemeros-ctl sddm switch "$SDDM_THEME"
  echo "bootstrap: [dry-run] cache upstream lucid/caelestia repos -> /persist/blueprint/.upstream/"
else
  for sddm_t in astronaut qylock silent; do
    chrun /usr/local/bin/ephemeros-ctl sddm install "$sddm_t" ||
      chrun /usr/local/bin/ephemeros-ctl sddm install "$sddm_t" --offline
  done
  chrun /usr/local/bin/ephemeros-ctl sddm switch "$SDDM_THEME"
  mkdir -p "$TARGET/persist/blueprint/.upstream"
  git clone --depth 1 --filter=blob:none --no-checkout https://github.com/Sn3akyy1/lucid.git "$TARGET/persist/blueprint/.upstream/lucid" >/dev/null 2>&1 || true
  git clone --depth 1 https://github.com/caelestia-dots/shell.git "$TARGET/persist/blueprint/.upstream/caelestia" >/dev/null 2>&1 || true
fi
if (( VM_SERIAL )); then
  say "enabling ttyS0 serial console + autologin for VM testing"
  chrun /usr/bin/sh -c "mkdir -p /etc/systemd/system/serial-getty@ttyS0.service.d && printf '[Service]\nExecStart=\nExecStart=-/sbin/agetty --autologin root --keep-baud 115200,57600,38400,9600 %%I linux\n' > /etc/systemd/system/serial-getty@ttyS0.service.d/autologin.conf"
  chrun /usr/bin/sh -c 'for f in /boot/loader/entries/ephemeros-*.conf; do [ -f "$f" ] && sed -i "s/^options /options console=ttyS0,115200 /" "$f"; done; if [ -f /boot/limine.conf ]; then sed -i "s/kernel_cmdline: /kernel_cmdline: console=ttyS0,115200 /" /boot/limine.conf; fi; if [ -f /boot/grub/ephemeros.cfg ]; then sed -i "s#^\([[:space:]]*linux /[^ ]* \)#\1console=ttyS0,115200 #" /boot/grub/ephemeros.cfg; fi'
  if [[ "$BOOTLOADER" == "grub" ]]; then
    chrun /usr/bin/sh -c 'touch /etc/default/grub; grep -q "^GRUB_CMDLINE_LINUX_DEFAULT=" /etc/default/grub || echo "GRUB_CMDLINE_LINUX_DEFAULT=\"quiet\"" >> /etc/default/grub; sed -i "/^GRUB_CMDLINE_LINUX_DEFAULT=/ { /console=ttyS0,115200/! s/\"\([^\"]*\)\"/\"\1 console=ttyS0,115200\"/ }" /etc/default/grub'
    chrun grub-mkconfig -o /boot/grub/grub.cfg
  fi
fi
chrun systemctl daemon-reload
chrun systemctl enable persist.mount NetworkManager.service
chrun /usr/bin/sh -c 'for u in /etc/systemd/system/*.mount; do [ -f "$u" ] && grep -q "Managed by arch-ephemeros" "$u" && systemctl enable "${u##*/}"; done'
chrun systemctl enable ephemeros-persist-prepare.service ephemeros-session-reset.service
chrun systemctl enable ephemeros-updater.timer
if (( DRY_RUN )); then
  say "planned: enable sddm.service + graphical.target when /usr/bin/sddm exists, else stay on multi-user.target"
  chrun systemctl enable sddm.service
  chrun systemctl set-default graphical.target
elif [[ -x "$TARGET/usr/bin/sddm" ]]; then
  say "enabling sddm.service + graphical.target (serial-getty@ttyS0 coexists cleanly)"
  chrun systemctl enable sddm.service
  chrun systemctl set-default graphical.target
else
  say "sddm not installed in the target; keeping multi-user.target"
  chrun systemctl set-default multi-user.target
fi

# --------------------------------------------------------------- snapshots --

say "snapshotting @golden-root -> @live-root and @golden-home -> @live-home"
TOP_AUX="$TARGET/.ephemeros-top"
run mkdir -p "$TOP_AUX"
run mount -o subvol=/ "$ROOT_PART" "$TOP_AUX"
run btrfs subvolume snapshot "$TOP_AUX/@golden-root" "$TOP_AUX/@live-root"
run btrfs subvolume snapshot "$TOP_AUX/@golden-home" "$TOP_AUX/@live-home"
run btrfs subvolume snapshot "$TOP_AUX/@golden-root" "$TOP_AUX/@presets/$PRESET-root"
run btrfs subvolume snapshot "$TOP_AUX/@golden-home" "$TOP_AUX/@presets/$PRESET-home"
if (( ! DRY_RUN )); then
  # Snapshot the tuned work baseline first so focus-niri can CoW-alias it.
  for pname in work; do
    if [[ -d "$TARGET/persist/blueprint/presets/$pname" && ! -d "$TOP_AUX/@presets/$pname-root" ]]; then
      btrfs subvolume snapshot "$TOP_AUX/@golden-root" "$TOP_AUX/@presets/$pname-root"
      btrfs subvolume snapshot "$TOP_AUX/@golden-home" "$TOP_AUX/@presets/$pname-home"
    fi
  done
  for pdir in "$TARGET/persist/blueprint/presets"/*; do
    [[ -d "$pdir" ]] || continue
    pname="${pdir##*/}"
    if [[ ! -d "$TOP_AUX/@presets/${pname}-root" ]]; then
      src_root="$TOP_AUX/@golden-root"
      src_home="$TOP_AUX/@golden-home"
      if [[ "$pname" == "focus-niri" && -d "$TOP_AUX/@presets/work-root" ]]; then
        src_root="$TOP_AUX/@presets/work-root"
        src_home="$TOP_AUX/@presets/work-home"
      fi
      btrfs subvolume snapshot "$src_root" "$TOP_AUX/@presets/${pname}-root"
      btrfs subvolume snapshot "$src_home" "$TOP_AUX/@presets/${pname}-home"
    fi
  done
  if [[ ! -d "$TOP_AUX/@presets/focus-niri-root" && -d "$TOP_AUX/@presets/work-root" ]]; then
    btrfs subvolume snapshot "$TOP_AUX/@presets/work-root" "$TOP_AUX/@presets/focus-niri-root"
    btrfs subvolume snapshot "$TOP_AUX/@presets/work-home" "$TOP_AUX/@presets/focus-niri-home"
  fi
else
  say "dry-run: @presets/focus-niri-{root,home} are CoW-aliased from @presets/work-{root,home}"
fi
run umount "$TOP_AUX"
run rmdir "$TOP_AUX"
if (( ! SKIP_PRESET_PACKAGES )); then
  say "switching mount to @live-root / @live-home and provisioning preset '$PRESET' (keeping @golden-root lean)"
  run umount "$TARGET/boot"
  run umount "$TARGET/persist"
  run umount "$TARGET/home"
  run umount "$TARGET"
  run mount -o subvol=@live-root,compress=zstd:8,noatime "$ROOT_PART" "$TARGET"
  run mount "$ESP_PART" "$TARGET/boot"
  run mount -o subvol=@live-home,compress=zstd:8,noatime "$ROOT_PART" "$TARGET/home"
  run mount -o subvol=@persist,compress=zstd:8,noatime "$ROOT_PART" "$TARGET/persist"
  if (( ${#PRESET_PACKAGES[@]} > 0 )); then
    chrun pacman -S --needed --noconfirm "${PRESET_PACKAGES[@]}"
  fi
  DOTS_ARGS=(--home-dir "/home/$USERNAME" --state-dir "/home/$USERNAME/.local/state/ephemeros" dots apply --preset "$PRESET" --no-reload)
  [[ -n "$PRESET_VARIANT" ]] && DOTS_ARGS+=(--variant "$PRESET_VARIANT")
  if (( DRY_RUN )); then
    chrun /usr/local/bin/ephemeros-ctl "${DOTS_ARGS[@]}"
    chrun chown -R "$USERNAME:$USERNAME" "/home/$USERNAME"
    echo "bootstrap: [dry-run] refresh @presets/$PRESET-root and @presets/$PRESET-home from @live-*"
  else
    chrun /usr/bin/sh -c '[ -x /usr/bin/uwsm ] || rm -f /usr/share/wayland-sessions/hyprland-uwsm.desktop'
    if [[ -f "$TARGET/persist/blueprint/presets/casual/dots/niri/.config/niri/config.kdl" ]]; then
      chrun /usr/bin/sh -c 'mkdir -p /etc/niri && install -m644 /persist/blueprint/presets/casual/dots/niri/.config/niri/config.kdl /etc/niri/config.kdl'
    fi
    chrun /usr/local/bin/ephemeros-ctl "${DOTS_ARGS[@]}"
    chrun /usr/local/bin/ephemeros-ctl persist prepare
    chrun chown -R "$USERNAME:$USERNAME" "/home/$USERNAME"
    printf 'preset:%s\n' "$PRESET" > "$TARGET/persist/.state/active_baseline"
    mkdir -p "$TOP_AUX"
    mount -o subvol=/ "$ROOT_PART" "$TOP_AUX"
    for kind in root home; do
      if [[ -d "$TOP_AUX/@presets/$PRESET-$kind" ]]; then
        btrfs subvolume delete "$TOP_AUX/@presets/$PRESET-$kind"
      fi
      btrfs subvolume snapshot "$TOP_AUX/@live-$kind" "$TOP_AUX/@presets/$PRESET-$kind"
    done
    umount "$TOP_AUX"
    rmdir "$TOP_AUX"
  fi
fi

# ----------------------------------------------------------------- finish ---

if (( DRY_RUN )); then
  say "dry-run complete; no partitions were touched"
  exit 0
fi

run /usr/bin/sh -c "echo 'root = $ROOT_PART, golden = @golden-*, live = @live-*' > '$TARGET/etc/ephemeros-bootstrap.info'"
say "bootstrap complete. Review, then: umount -R $TARGET && reboot"

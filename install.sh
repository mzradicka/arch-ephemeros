#!/usr/bin/env bash
# install.sh -- curl-friendly installer for arch-ephemeros.
#
# Usage (one-liner):  curl -fsSL <raw-url>/install.sh | bash [-s -- <flags>]
#
# Idempotently places the repo at <prefix> (or installs straight from the
# checkout it was run from), builds a venv at <prefix>/.venv with
# --system-site-packages, installs the package (plus the [gui] extra with
# --with-gui), symlinks ephemeros-ctl / ephemeros-ui / ephemeros-installer into
# a bin directory and,
# when running as root, drops the polkit rule, desktop entries (app + tutorial
# autostart), the SDDM drop-in, the GRUB theme assets and the systemd
# units/timers into their system locations. --dry-run prints the plan
# (including the root-only steps) and changes nothing.
set -euo pipefail

REPO_URL="https://github.com/mzradicka/arch-ephemeros.git"
REF="main"
PREFIX="/opt/arch-ephemeros"
BIN_DIR=""
WITH_GUI=0
RUN_BOOTSTRAP=0
DRY_RUN=0
BOOTSTRAP_ARGS=()

usage() {
  cat <<'EOF'
Usage: install.sh [OPTIONS] [-- <bootstrap args>]

Options:
  --repo-url <url>    Repo to clone when not run from a checkout
                      (default: https://github.com/mzradicka/arch-ephemeros.git).
  --ref <branch/tag>  Branch or tag to install (default: main).
  --prefix <dir>      Install root, venv lives at <dir>/.venv
                      (default: /opt/arch-ephemeros).
  --bin-dir <dir>     Directory for the ephemeros-ctl / ephemeros-ui /
                      ephemeros-installer symlinks
                      (default: /usr/local/bin as root, ~/.local/bin otherwise).
  --with-gui          Also install the PySide6 extra (.[gui]).
  --bootstrap         Hand off to scripts/bootstrap.sh after installing.
                      Extra arguments after `--` are forwarded to it.
  --dry-run           Print every planned action; modify nothing; exit 0.
  -h, --help          Show this help and exit.
EOF
}

say() {
  printf 'install: %s\n' "$*"
}

fail() {
  printf 'install: error: %s\n' "$*" >&2
  exit 1
}

# run <cmd...> executes the command, or only prints it in dry-run mode.
run() {
  if (( DRY_RUN )); then
    printf 'install: [dry-run] %s\n' "$*"
  else
    "$@"
  fi
}

# ------------------------------------------------------------------ flags ---

while [[ $# -gt 0 ]]; do
  case "$1" in
    --repo-url)   [[ $# -ge 2 && -n "$2" ]] || fail "--repo-url requires a value"
                  REPO_URL="$2"; shift 2 ;;
    --repo-url=*) REPO_URL="${1#*=}"; shift ;;
    --ref)        [[ $# -ge 2 && -n "$2" ]] || fail "--ref requires a value"
                  REF="$2"; shift 2 ;;
    --ref=*)      REF="${1#*=}"; shift ;;
    --prefix)     [[ $# -ge 2 && -n "$2" ]] || fail "--prefix requires a value"
                  PREFIX="$2"; shift 2 ;;
    --prefix=*)   PREFIX="${1#*=}"; shift ;;
    --bin-dir)    [[ $# -ge 2 && -n "$2" ]] || fail "--bin-dir requires a value"
                  BIN_DIR="$2"; shift 2 ;;
    --bin-dir=*)  BIN_DIR="${1#*=}"; shift ;;
    --with-gui)   WITH_GUI=1; shift ;;
    --bootstrap)  RUN_BOOTSTRAP=1; shift ;;
    --dry-run)    DRY_RUN=1; shift ;;
    -h|--help)    usage; exit 0 ;;
    --)           shift; BOOTSTRAP_ARGS=("$@"); break ;;
    *)            usage >&2; fail "unknown option: $1" ;;
  esac
done

if [[ -z "${PREFIX}" || "${PREFIX:0:1}" != "/" ]]; then
  fail "--prefix must be an absolute path (got: ${PREFIX:-<empty>})"
fi
PREFIX="${PREFIX%/}"
[[ -n "$PREFIX" ]] || PREFIX="/"
if [[ -n "$BIN_DIR" ]]; then
  [[ "${BIN_DIR:0:1}" == "/" ]] || fail "--bin-dir must be an absolute path (got: $BIN_DIR)"
  BIN_DIR="${BIN_DIR%/}"
  [[ -n "$BIN_DIR" ]] || BIN_DIR="/"
fi

# --------------------------------------------------------- source discovery -

looks_like_repo() {
  [[ -f "$1/pyproject.toml" && -f "$1/src/ephemeros/cli.py" ]]
}

SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]:-$0}")" >/dev/null 2>&1 && pwd || printf '%s' "$PWD")"
SOURCE_DIR=""
if looks_like_repo "$SCRIPT_DIR"; then
  SOURCE_DIR="$SCRIPT_DIR"
elif looks_like_repo "$PWD"; then
  SOURCE_DIR="$PWD"
fi

# ------------------------------------------------------------ repo placement

if [[ -n "$SOURCE_DIR" ]]; then
  say "using local checkout as source: $SOURCE_DIR"
  if [[ "$SOURCE_DIR" == "$PREFIX" && -d "$PREFIX/.git" ]]; then
    run git -C "$PREFIX" fetch --all --tags --prune
    run git -C "$PREFIX" checkout "$REF"
  fi
else
  say "no checkout found; installing from $REPO_URL ($REF) into $PREFIX"
  if [[ -d "$PREFIX/.git" ]]; then
    run git -C "$PREFIX" remote set-url origin "$REPO_URL"
    run git -C "$PREFIX" fetch --all --tags --prune
    run git -C "$PREFIX" checkout "$REF"
    run git -C "$PREFIX" pull --ff-only
  else
    run mkdir -p "$(dirname -- "$PREFIX")"
    run git clone --branch "$REF" "$REPO_URL" "$PREFIX"
  fi
  SOURCE_DIR="$PREFIX"
fi

# --------------------------------------------------------------------- venv -

PYTHON="${PYTHON:-python3}"
VENV_DIR="$PREFIX/.venv"
run mkdir -p "$PREFIX"
run "$PYTHON" -m venv --system-site-packages "$VENV_DIR"

PKG_SPEC="$SOURCE_DIR"
if (( WITH_GUI )); then
  PKG_SPEC="$SOURCE_DIR[gui]"
fi
run "$VENV_DIR/bin/pip" install --no-build-isolation --upgrade "$PKG_SPEC"

# ------------------------------------------------------------------ bindir --

if [[ -n "$BIN_DIR" ]]; then
  say "using custom bin directory: $BIN_DIR"
elif [[ "$(id -u)" -eq 0 ]]; then
  BIN_DIR="/usr/local/bin"
else
  BIN_DIR="${HOME:-/root}/.local/bin"
  say "not running as root; linking entrypoints into $BIN_DIR"
fi
run mkdir -p "$BIN_DIR"
run ln -sfn "$VENV_DIR/bin/ephemeros-ctl" "$BIN_DIR/ephemeros-ctl"
run ln -sfn "$VENV_DIR/bin/ephemeros-ui" "$BIN_DIR/ephemeros-ui"
run ln -sfn "$VENV_DIR/bin/ephemeros-installer" "$BIN_DIR/ephemeros-installer"

# --------------------------------------------------- root-only system files -

# In dry-run the root plan is printed even on unprivileged hosts; run() never
# executes anything in that mode, so this stays safe and fully printable.
if [[ "$(id -u)" -eq 0 ]] || (( DRY_RUN )); then
  run install -Dm644 "$SOURCE_DIR/system/polkit/org.ephemeros.ctl.policy" \
    /usr/share/polkit-1/actions/org.ephemeros.ctl.policy
  run install -Dm644 "$SOURCE_DIR/system/desktop/ephemeros-ui.desktop" \
    /usr/share/applications/ephemeros-ui.desktop
  if [[ -f "$SOURCE_DIR/system/xdg/ephemeros-tutorial.desktop" ]]; then
    run install -Dm644 "$SOURCE_DIR/system/xdg/ephemeros-tutorial.desktop" \
      /etc/xdg/autostart/ephemeros-tutorial.desktop
  fi
  if [[ -f "$SOURCE_DIR/system/sddm/10-ephemeros.conf" ]]; then
    run install -Dm644 "$SOURCE_DIR/system/sddm/10-ephemeros.conf" \
      /etc/sddm.conf.d/10-ephemeros.conf
  fi
  GRUB_THEME_SRC="$SOURCE_DIR/system/grub/themes/ephemeros-unified"
  if [[ -d "$GRUB_THEME_SRC" ]]; then
    if (( DRY_RUN )); then
      run mkdir -p /boot/grub/themes/ephemeros-unified
      run /usr/bin/sh -c \
        "cp -r '$GRUB_THEME_SRC/.' /boot/grub/themes/ephemeros-unified/"
      [[ -d /boot/grub ]] ||
        say "note: /boot/grub is not present on this host; the plan targets it once GRUB is installed"
    elif [[ -d /boot/grub ]]; then
      run mkdir -p /boot/grub/themes/ephemeros-unified
      run /usr/bin/sh -c \
        "cp -r '$GRUB_THEME_SRC/.' /boot/grub/themes/ephemeros-unified/"
    else
      say "note: /boot/grub not present; skipping GRUB theme assets (bootstrap.sh installs them)"
    fi
  fi
  shopt -s nullglob
  for unit in "$SOURCE_DIR"/system/systemd/*.service "$SOURCE_DIR"/system/systemd/*.timer; do
    base_unit="$(basename -- "$unit")"
    if [[ "$base_unit" == "ephemeros-initrd-reset.service" ]]; then
      run install -Dm644 "$unit" "/usr/lib/systemd/system/$base_unit"
    else
      run install -Dm644 "$unit" "/etc/systemd/system/$base_unit"
    fi
  done
  shopt -u nullglob
  run install -Dm644 "$SOURCE_DIR/system/mkinitcpio/install/ephemeros" /etc/initcpio/install/ephemeros
  run install -Dm755 "$SOURCE_DIR/system/mkinitcpio/hooks/ephemeros" /etc/initcpio/hooks/ephemeros
  run install -Dm755 "$SOURCE_DIR/system/mkinitcpio/ephemeros-initrd-reset" /usr/bin/ephemeros-initrd-reset
  # Shared blueprint location used by the CLI/GUI even before @persist is
  # mounted (bootstrap.sh points it at /persist/blueprint during install).
  run /usr/bin/sh -c "mkdir -p /etc/ephemeros && { [ -e /etc/ephemeros/blueprint ] || [ -L /etc/ephemeros/blueprint ] || ln -sfn /persist/blueprint /etc/ephemeros/blueprint; }"
  # ephemeros-dots sibling checkout: bundle it so ephemeros-dotsctl and
  # ephemeros-dots-settings are immediately usable on this host.
  DOTS_SIBLING="$(dirname -- "$SOURCE_DIR")/ephemeros-dots"
  if [[ -f "$DOTS_SIBLING/pyproject.toml" ]]; then
    say "sibling ephemeros-dots checkout found: $DOTS_SIBLING"
    run mkdir -p /opt/ephemeros-dots
    run /usr/bin/sh -c "cp -a '$DOTS_SIBLING/.' /opt/ephemeros-dots/ && rm -rf /opt/ephemeros-dots/.git"
    run "$VENV_DIR/bin/pip" install --no-build-isolation --no-deps /opt/ephemeros-dots
    run ln -sfn "$VENV_DIR/bin/ephemeros-dotsctl" "$BIN_DIR/ephemeros-dotsctl"
    run ln -sfn "$VENV_DIR/bin/ephemeros-dots-settings" "$BIN_DIR/ephemeros-dots-settings"
  else
    say "no sibling ephemeros-dots checkout; install https://github.com/mzradicka/ephemeros-dots for the dots editor"
  fi
  run systemctl daemon-reload
  run systemctl enable ephemeros-persist-prepare.service ephemeros-updater.timer
else
  say "skipping polkit/desktop/systemd integration (requires root)"
fi

# ---------------------------------------------------------------- bootstrap -

if (( RUN_BOOTSTRAP )); then
  BOOTSTRAP_SCRIPT="$SOURCE_DIR/scripts/bootstrap.sh"
  [[ -f "$BOOTSTRAP_SCRIPT" ]] || fail "bootstrap script not found: $BOOTSTRAP_SCRIPT"
  say "handing off to $BOOTSTRAP_SCRIPT"
  if (( DRY_RUN )); then
    printf 'install: [dry-run] bash %s' "$BOOTSTRAP_SCRIPT"
    if ((${#BOOTSTRAP_ARGS[@]} > 0)); then
      printf ' %s' "${BOOTSTRAP_ARGS[@]}"
    fi
    printf '\n'
  else
    if ((${#BOOTSTRAP_ARGS[@]} > 0)); then
      exec bash "$BOOTSTRAP_SCRIPT" "${BOOTSTRAP_ARGS[@]}"
    else
      exec bash "$BOOTSTRAP_SCRIPT"
    fi
  fi
fi

if (( DRY_RUN )); then
  say "dry-run complete; nothing was changed"
else
  say "installed into $PREFIX (venv: $VENV_DIR, entrypoints: $BIN_DIR)"
fi
exit 0

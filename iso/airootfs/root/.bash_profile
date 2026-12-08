# Arch Ephemeros live ISO -- root login shell profile.
#
# Auto-launch the Wayland graphical installer session, but strictly only
# on the physical tty1 console with real DRM hardware and no ephemeros.nogui=1
# on the kernel command line. The serial headless console (/dev/ttyS0) used
# by scripts/vm-test.sh --mode e2e therefore stays a pure auto-logged-in
# root bash. /run/ephemeros-gui-started guarantees a single attempt per
# boot: exiting the GUI session drops to the bash prompt instead of respawning
# labwc in an infinite loop.
if [[ "$(tty 2>/dev/null || true)" == "/dev/tty1" ]] &&
   compgen -G "/dev/dri/card*" >/dev/null &&
   ! grep -q "ephemeros.nogui=1" /proc/cmdline &&
   command -v labwc >/dev/null 2>&1 &&
   [[ ! -e /run/ephemeros-gui-started ]] &&
   [[ -x /usr/local/bin/ephemeros-live-gui ]]; then
  : > /run/ephemeros-gui-started
  echo "ephemeros: starting the graphical installer on tty1 (exit it to return here)."
  ephemeros-live-gui
  echo "ephemeros: live GUI session ended -- back to the shell."
fi

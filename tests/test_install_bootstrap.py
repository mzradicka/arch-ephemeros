"""Contract tests for the curlable install.sh and scripts/bootstrap.sh."""

from __future__ import annotations

import os
import subprocess
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
INSTALL_SH = ROOT / "install.sh"
BOOTSTRAP_SH = ROOT / "scripts" / "bootstrap.sh"


def run_bash(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["bash", *args],
        cwd=str(ROOT),
        capture_output=True,
        text=True,
        timeout=120,
    )


class InstallerFileTests(unittest.TestCase):
    def test_files_exist_and_are_executable(self) -> None:
        for script in (INSTALL_SH, BOOTSTRAP_SH):
            self.assertTrue(script.is_file(), f"missing {script}")
            self.assertTrue(os.access(script, os.X_OK), f"{script.name} is not chmod +x")

    def test_shebang_and_strict_mode(self) -> None:
        for script in (INSTALL_SH, BOOTSTRAP_SH):
            text = script.read_text(encoding="utf-8")
            self.assertEqual(text.splitlines()[0], "#!/usr/bin/env bash")
            self.assertIn("set -euo pipefail", text)

    def test_bash_syntax(self) -> None:
        for script in (INSTALL_SH, BOOTSTRAP_SH):
            result = run_bash("-n", str(script.relative_to(ROOT)))
            self.assertEqual(
                result.returncode, 0, f"bash -n failed for {script.name}: {result.stderr}"
            )


class InstallScriptTests(unittest.TestCase):
    def test_help_lists_flags_and_exits_zero(self) -> None:
        result = run_bash("install.sh", "--help")
        self.assertEqual(result.returncode, 0, result.stderr)
        for flag in (
            "--repo-url",
            "--ref",
            "--prefix",
            "--bin-dir",
            "--with-gui",
            "--bootstrap",
            "--dry-run",
        ):
            self.assertIn(flag, result.stdout)

    def test_dry_run_prints_planned_venv_and_symlink_actions(self) -> None:
        result = run_bash("install.sh", "--dry-run")
        self.assertEqual(result.returncode, 0, result.stderr)
        out = result.stdout
        self.assertIn("[dry-run]", out)
        self.assertIn("python3 -m venv --system-site-packages /opt/arch-ephemeros/.venv", out)
        self.assertIn("pip install --no-build-isolation", out)
        self.assertIn("ln -sfn", out)
        self.assertIn("ephemeros-ctl", out)
        self.assertIn("ephemeros-ui", out)
        self.assertIn("dry-run complete", out)

    def test_dry_run_with_gui_and_custom_prefix(self) -> None:
        result = run_bash("install.sh", "--dry-run", "--with-gui", "--prefix", "/srv/eph")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("[gui]", result.stdout)
        self.assertIn("/srv/eph/.venv", result.stdout)

    def test_dry_run_bootstrap_handoff(self) -> None:
        result = run_bash("install.sh", "--dry-run", "--bootstrap", "--", "--disk", "/dev/vda")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("scripts/bootstrap.sh", result.stdout)
        self.assertIn("--disk /dev/vda", result.stdout)

    def test_dry_run_custom_bin_dir(self) -> None:
        result = run_bash("install.sh", "--dry-run", "--bin-dir", "/usr/local/sbin")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("/usr/local/sbin/ephemeros-ctl", result.stdout)
        self.assertIn("/usr/local/sbin/ephemeros-ui", result.stdout)

    def test_dry_run_relative_bin_dir_fails(self) -> None:
        result = run_bash("install.sh", "--dry-run", "--bin-dir", "relative/bin")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("--bin-dir", result.stderr)

    def test_dry_run_plans_v020_desktop_integration(self) -> None:
        # Root-only steps are printed by --dry-run even on unprivileged hosts.
        result = run_bash("install.sh", "--dry-run")
        self.assertEqual(result.returncode, 0, result.stderr)
        out = result.stdout
        self.assertIn("/usr/share/applications/ephemeros-ui.desktop", out)
        self.assertIn("/etc/xdg/autostart/ephemeros-tutorial.desktop", out)
        self.assertIn("/etc/sddm.conf.d/10-ephemeros.conf", out)
        self.assertIn("/boot/grub/themes/ephemeros-unified", out)
        self.assertIn("install -Dm644", out)

    def test_unknown_option_fails(self) -> None:
        result = run_bash("install.sh", "--no-such-flag")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("unknown option", result.stderr)


class BootstrapScriptTests(unittest.TestCase):
    DRY_BASE = ("scripts/bootstrap.sh", "--dry-run", "--unattended")

    def test_help_lists_flags_and_exits_zero(self) -> None:
        result = run_bash("scripts/bootstrap.sh", "--help")
        self.assertEqual(result.returncode, 0, result.stderr)
        for flag in (
            "--disk",
            "--target",
            "--user",
            "--hostname",
            "--bootloader",
            "--blueprint",
            "--preset",
            "--auto-reset",
            "--unattended",
            "--dry-run",
            "--locale",
            "--keymap",
            "--timezone",
            "--palette",
            "--sddm-theme",
            "--grub-mode",
        ):
            self.assertIn(flag, result.stdout)

    def test_dry_run_systemd_boot_plan(self) -> None:
        result = run_bash(
            *self.DRY_BASE,
            "--disk",
            "/dev/vda",
            "--user",
            "arch",
            "--bootloader",
            "systemd-boot",
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        out = result.stdout
        for subvol in (
            "@golden-root",
            "@golden-home",
            "@live-root",
            "@live-home",
            "@persist",
            "@presets",
        ):
            self.assertIn(subvol, out)
        self.assertIn("btrfs subvolume create", out)
        self.assertIn("btrfs subvolume snapshot", out)
        self.assertIn("pacstrap -K /mnt", out)
        self.assertIn("parted", out)
        self.assertIn("mkfs.btrfs", out)
        # systemd-boot branch stays untouched by the v0.2.0 GRUB default.
        self.assertIn("bootctl --esp-path=/boot --no-variables install", out)
        self.assertNotIn("grub-install", out)
        self.assertIn("bootloader sync --type systemd-boot", out)

    def test_dry_run_default_bootloader_and_preset_v020(self) -> None:
        result = run_bash(*self.DRY_BASE, "--disk", "/dev/vda")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("bootloader=grub", result.stdout)
        self.assertIn("preset=casual", result.stdout)

    def test_dry_run_grub_bootloader_plan(self) -> None:
        result = run_bash(
            *self.DRY_BASE,
            "--disk",
            "/dev/vda",
            "--bootloader",
            "grub",
            "--preset",
            "casual",
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        out = result.stdout
        self.assertIn(
            "grub-install --target=x86_64-efi --efi-directory=/boot "
            "--bootloader-id=GRUB --no-nvram --removable",
            out,
        )
        self.assertIn("GRUB_DEFAULT=", out)
        self.assertIn("Arch Ephemeros (live, ephemeral)", out)
        self.assertIn("GRUB_DISABLE_SUBMENU=y", out)
        self.assertIn("GRUB_DISABLE_OS_PROBER=true", out)
        self.assertIn("bootloader theme --mode preset-sync --preset casual --no-mkconfig", out)
        self.assertIn("bootloader sync --type grub", out)
        self.assertIn("/boot/grub/themes/ephemeros-unified", out)
        self.assertIn("/etc/sddm.conf.d/10-ephemeros.conf", out)
        self.assertIn("/etc/xdg/autostart/ephemeros-tutorial.desktop", out)
        self.assertIn("enable sddm.service", out)
        self.assertIn("set-default graphical.target", out)
        self.assertNotIn("bootctl", out)
        # pacstrap list must carry the GRUB tooling packages.
        packages_line = next(ln for ln in out.splitlines() if ln.startswith("bootstrap: packages:"))
        for pkg in ("grub", "efibootmgr", "base", "linux", "btrfs-progs", "dosfstools",
                    "networkmanager", "git", "python", "python-yaml", "python-pip",
                    "python-setuptools", "python-wheel", "polkit"):
            self.assertIn(pkg, packages_line.split())

    def test_dry_run_vm_serial_grub_console(self) -> None:
        result = run_bash(*self.DRY_BASE, "--disk", "/dev/vda", "--vm-serial")
        self.assertEqual(result.returncode, 0, result.stderr)
        out = result.stdout
        self.assertIn("serial-getty@ttyS0", out)
        self.assertIn("/boot/grub/ephemeros.cfg", out)
        self.assertIn("linux /[^ ]* ", out)
        self.assertIn("console=ttyS0,115200", out)
        self.assertIn("GRUB_CMDLINE_LINUX_DEFAULT", out)
        self.assertIn("grub-mkconfig -o /boot/grub/grub.cfg", out)

    def test_dry_run_installs_mkinitcpio_hook_and_ctl_steps(self) -> None:
        result = run_bash(*self.DRY_BASE, "--disk", "/dev/vda")
        self.assertEqual(result.returncode, 0, result.stderr)
        out = result.stdout
        self.assertIn("/etc/initcpio/install/ephemeros", out)
        self.assertIn("/etc/initcpio/hooks/ephemeros", out)
        self.assertIn("ephemeros filesystems", out)
        self.assertIn("mkinitcpio -P", out)
        self.assertIn("grub-install --target=x86_64-efi", out)
        self.assertIn("ephemeros-ctl persist sync", out)
        self.assertIn("ephemeros-ctl bootloader sync", out)
        self.assertIn("/opt/arch-ephemeros", out)

    def test_dry_run_limine_bootloader(self) -> None:
        result = run_bash(*self.DRY_BASE, "--disk", "/dev/nvme0n1", "--bootloader", "limine")
        self.assertEqual(result.returncode, 0, result.stderr)
        out = result.stdout
        self.assertIn("limine install", out)
        self.assertIn("bootloader sync --type limine", out)
        self.assertNotIn("bootctl", out)
        self.assertNotIn("grub-install", out)
        # nvme-style disk names take a 'p' partition separator.
        self.assertIn("/dev/nvme0n1p1", out)

    def test_dry_run_auto_reset_writes_state(self) -> None:
        result = run_bash(*self.DRY_BASE, "--disk", "/dev/vda", "--auto-reset")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("/persist/.state/auto_reset", result.stdout)

    def test_invalid_bootloader_exits_nonzero(self) -> None:
        result = run_bash(*self.DRY_BASE, "--disk", "/dev/vda", "--bootloader", "foo")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("bootloader", result.stderr)

    def test_missing_disk_exits_nonzero(self) -> None:
        result = run_bash(*self.DRY_BASE)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("--disk", result.stderr)

    def test_missing_disk_exits_nonzero_without_dry_run(self) -> None:
        result = run_bash("scripts/bootstrap.sh", "--unattended")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("--disk", result.stderr)


class BootstrapV030Tests(unittest.TestCase):
    """v0.3.0 contract: locale/keymap/timezone/theming flags + dots + perms."""

    DRY_BASE = ("scripts/bootstrap.sh", "--dry-run", "--unattended", "--disk", "/dev/vda")

    def dry(self, *extra: str) -> str:
        result = run_bash(*self.DRY_BASE, *extra)
        self.assertEqual(result.returncode, 0, result.stderr)
        return result.stdout

    def test_dry_run_applies_locale_keymap_timezone(self) -> None:
        out = self.dry(
            "--locale", "cs_CZ.UTF-8",
            "--keymap", "cz-qwertz",
            "--timezone", "Europe/Prague",
        )
        self.assertIn("locale=cs_CZ.UTF-8", out)
        self.assertIn("keymap=cz-qwertz", out)
        self.assertIn("timezone=Europe/Prague", out)
        self.assertIn("LANG=cs_CZ.UTF-8", out)
        self.assertIn("KEYMAP=cz-qwertz", out)
        self.assertIn("/usr/share/zoneinfo/Europe/Prague", out)
        self.assertIn("locale-gen", out)

    def test_dry_run_defaults_stay_v020_compatible(self) -> None:
        out = self.dry()
        self.assertIn("LANG=en_US.UTF-8", out)
        self.assertIn("KEYMAP=us", out)
        self.assertIn("/usr/share/zoneinfo/UTC", out)
        self.assertIn("palette=nordic-frost", out)
        self.assertIn("grub_mode=preset-sync", out)

    def test_dry_run_theming_flags_flow_to_ctl(self) -> None:
        out = self.dry(
            "--palette", "terracotta-warm",
            "--sddm-theme", "qylock",
            "--grub-mode", "unified",
            "--bootloader", "grub",
        )
        self.assertIn(
            "bootloader theme --mode unified --preset casual --no-mkconfig "
            "--theme terracotta-warm",
            out,
        )
        self.assertIn("sddm switch qylock", out)
        for sddm_t in ("astronaut", "qylock", "silent"):
            self.assertIn(f"sddm install {sddm_t}", out)

    def test_no_external_anime_grub_clone_and_wallpaper_rendered(self) -> None:
        out = self.dry("--bootloader", "grub")
        self.assertNotIn("xandemon", out)
        self.assertIn("render_wallpaper_png", out)
        self.assertIn("/usr/share/backgrounds/ephemeros-wallpaper.png", out)
        self.assertIn("EPHEMEROS_PALETTE=nordic-frost", out)

    def test_dry_run_installs_bundled_ephemeros_dots(self) -> None:
        out = self.dry()
        self.assertIn("/opt/ephemeros-dots", out)
        self.assertIn("ephemeros-dotsctl", out)
        self.assertIn("ephemeros-dots-settings", out)
        self.assertIn("python3 -m venv --system-site-packages /opt/ephemeros-dots/.venv", out)
        self.assertIn("mzradicka/ephemeros-dots.git", (BOOTSTRAP_SH).read_text(encoding="utf-8"))

    def test_dry_run_blueprint_link_and_shared_permissions(self) -> None:
        out = self.dry()
        self.assertIn("ln -sfn /persist/blueprint /mnt/etc/ephemeros/blueprint", out)
        self.assertIn("chown -R", out)
        self.assertIn("chmod 2775 /persist/state /persist/state/dots /persist/blueprint", out)
        self.assertIn("chmod 600 /persist/.state/account.yaml", out)

    def test_dry_run_focus_niri_aliases_work_baseline(self) -> None:
        out = self.dry()
        self.assertIn("focus-niri", out)
        self.assertIn("@presets/work-{root,home}", out)

    def test_invalid_theming_and_region_flags_exit_nonzero(self) -> None:
        for flag, value in (
            ("--locale", "not a locale"),
            ("--keymap", "US!"),
            ("--timezone", "/etc/passwd"),
            ("--palette", "catppuccin"),
            ("--sddm-theme", "tokyo-ghoul"),
            ("--grub-mode", "chaotic"),
        ):
            result = run_bash(*self.DRY_BASE, flag, value)
            self.assertNotEqual(result.returncode, 0, f"{flag} {value} must fail")
            self.assertIn(flag, result.stderr)


class InstallScriptV030Tests(unittest.TestCase):
    def test_dry_run_links_installer_entrypoint(self) -> None:
        result = run_bash("install.sh", "--dry-run")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("ephemeros-installer", result.stdout)
        self.assertIn("ln -sfn", result.stdout)

    def test_dry_run_plans_blueprint_link_and_dots(self) -> None:
        result = run_bash("install.sh", "--dry-run")
        self.assertEqual(result.returncode, 0, result.stderr)
        out = result.stdout
        self.assertIn("/etc/ephemeros/blueprint", out)
        self.assertIn("/persist/blueprint", out)
        self.assertIn("ephemeros-dots", out)

    def test_dry_run_custom_bin_dir_links_installer_too(self) -> None:
        result = run_bash("install.sh", "--dry-run", "--bin-dir", "/usr/local/sbin")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("/usr/local/sbin/ephemeros-installer", result.stdout)

"""Contract tests for the ArchISO profile overlay and scripts/build-iso.sh."""

from __future__ import annotations

import os
import shutil
import subprocess
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
ISO = ROOT / "iso"
BUILD_SCRIPT = ROOT / "scripts/build-iso.sh"
PROFILEDEF = ISO / "profiledef.sh"
PACKAGES = ISO / "packages.x86_64"
PACMAN_CONF = ISO / "pacman.conf"
MOTD = ISO / "airootfs/etc/motd"
AUTOLOGIN = ISO / "airootfs/etc/systemd/system/getty@tty1.service.d/autologin.conf"
LIVE_SETUP = ISO / "airootfs/usr/local/bin/ephemeros-live-setup"
LIVE_GUI = ISO / "airootfs/usr/local/bin/ephemeros-live-gui"
BASH_PROFILE = ISO / "airootfs/root/.bash_profile"
LABWC_AUTOSTART = ISO / "airootfs/etc/labwc/autostart"
LABWC_RC = ISO / "airootfs/etc/labwc/rc.xml"
LIVE_WRAPPERS = (
    "ephemeros-ctl",
    "ephemeros-ui",
    "ephemeros-installer",
    "ephemeros-dotsctl",
    "ephemeros-dots-settings",
)

BASH = shutil.which("bash")


def run(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run(list(args), capture_output=True, text=True, check=False)


def package_lines(text: str) -> set[str]:
    return {
        line.strip()
        for line in text.splitlines()
        if line.strip() and not line.strip().startswith("#")
    }


@unittest.skipUnless(BASH, "bash is required")
class ShellSyntaxTests(unittest.TestCase):
    def test_bash_n_on_all_profile_scripts(self) -> None:
        scripts = [str(BUILD_SCRIPT), str(PROFILEDEF), str(LIVE_SETUP), str(LIVE_GUI),
                   str(BASH_PROFILE), str(LABWC_AUTOSTART)]
        scripts += [str(ISO / "airootfs/usr/local/bin" / name) for name in LIVE_WRAPPERS]
        result = run(BASH, "-n", *scripts)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_builder_and_live_launcher_scripts_are_executable(self) -> None:
        for path in (BUILD_SCRIPT, LIVE_SETUP, LIVE_GUI, BASH_PROFILE, LABWC_AUTOSTART):
            self.assertTrue(os.access(path, os.X_OK), f"{path} is not executable")

    def test_builder_and_live_setup_have_shebangs_and_are_executable(self) -> None:
        for path in (BUILD_SCRIPT, LIVE_SETUP, LIVE_GUI):
            self.assertTrue(os.access(path, os.X_OK), f"{path} is not executable")
            self.assertEqual(
                path.read_text(encoding="utf-8").splitlines()[0],
                "#!/usr/bin/env bash",
            )

    def test_wrappers_delegate_to_bundled_repos(self) -> None:
        for name in LIVE_WRAPPERS:
            path = ISO / "airootfs/usr/local/bin" / name
            self.assertTrue(os.access(path, os.X_OK), f"{path} is not executable")
            text = path.read_text(encoding="utf-8")
            target = "/opt/ephemeros-dots" if name.startswith("ephemeros-dots") else "/opt/arch-ephemeros"
            self.assertIn(target, text, f"{name} must delegate to {target}")
        installer = (ISO / "airootfs/usr/local/bin/ephemeros-installer").read_text(encoding="utf-8")
        self.assertIn("ephemeros.installer_gui", installer)


@unittest.skipUnless(BASH, "bash is required")
class CheckModeTests(unittest.TestCase):
    def test_check_exits_zero_without_root_or_mkarchiso(self) -> None:
        result = run(BASH, str(BUILD_SCRIPT), "--check")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("check passed", result.stdout)

    def test_help_exits_zero(self) -> None:
        result = run(BASH, str(BUILD_SCRIPT), "--help")
        self.assertEqual(result.returncode, 0, result.stderr)
        for flag in ("--check", "--out", "--work", "--version"):
            self.assertIn(flag, result.stdout)

    def test_unknown_option_fails(self) -> None:
        result = run(BASH, str(BUILD_SCRIPT), "--nope")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("unknown option", result.stderr)


class ProfiledefTests(unittest.TestCase):
    def setUp(self) -> None:
        self.text = PROFILEDEF.read_text(encoding="utf-8")

    @unittest.skipUnless(BASH, "bash is required")
    def test_contract_values_via_sourcing(self) -> None:
        probe = (
            # mkarchiso pre-declares file_permissions as associative before
            # sourcing profiledef.sh; mirror that here.
            "declare -gA file_permissions && "
            "source '" + str(PROFILEDEF) + "' && "
            "printf '%s\\n' \"$iso_name\" \"$iso_label\" \"$iso_publisher\" "
            "\"$iso_application\" \"$iso_version\" \"$install_dir\" \"$arch\" "
            "\"$pacman_conf\" \"${buildmodes[*]}\" \"${bootmodes[*]}\" "
            "\"${file_permissions[/usr/local/bin/ephemeros-live-setup]}\" "
            "\"${file_permissions[/usr/local/bin/ephemeros-live-gui]}\" "
            "\"${file_permissions[/usr/local/bin/ephemeros-installer]}\" "
            "\"${file_permissions[/usr/local/bin/ephemeros-dotsctl]}\" "
            "\"${file_permissions[/etc/labwc/autostart]}\""
        )
        result = run(BASH, "-c", probe)
        self.assertEqual(result.returncode, 0, result.stderr)
        values = result.stdout.splitlines()
        self.assertEqual(values[0], "arch-ephemeros")
        self.assertEqual(values[1], "EPHEMEROS_030")
        self.assertEqual(values[2], "arch-ephemeros")
        self.assertEqual(values[3], "Arch Ephemeros Live & Installer ISO")
        self.assertEqual(values[4], "0.3.0")
        self.assertEqual(values[5], "arch")
        self.assertEqual(values[6], "x86_64")
        self.assertEqual(values[7], "pacman.conf")
        self.assertEqual(values[8], "iso")
        for bootmode in (
            "bios.syslinux.mbr",
            "bios.syslinux.eltorito",
            "uefi-ia32.systemd-boot.esp",
            "uefi-x64.systemd-boot.esp",
            "uefi-ia32.systemd-boot.eltorito",
            "uefi-x64.systemd-boot.eltorito",
        ):
            self.assertIn(bootmode, values[9])
        self.assertEqual(values[10], "0:0:755")
        # v0.3.0 live GUI session files ship world-executable as root-owned.
        self.assertEqual(values[11], "0:0:755")
        self.assertEqual(values[12], "0:0:755")
        self.assertEqual(values[13], "0:0:755")
        self.assertEqual(values[14], "0:0:755")


class PackagesTests(unittest.TestCase):
    def setUp(self) -> None:
        self.text = PACKAGES.read_text(encoding="utf-8")

    def test_required_packages_present(self) -> None:
        lines = package_lines(self.text)
        for pkg in (
            "base",
            "linux",
            "linux-firmware",
            "btrfs-progs",
            "dosfstools",
            "parted",
            "gptfdisk",
            "arch-install-scripts",
            "networkmanager",
            "git",
            "github-cli",
            "python",
            "python-yaml",
            "python-pip",
            "python-setuptools",
            "python-wheel",
            "mkinitcpio",
            "syslinux",
            "edk2-shell",
            "grub",
            "efibootmgr",
        ):
            self.assertIn(pkg, lines, f"missing package: {pkg}")

    def test_live_wayland_gui_packages_present(self) -> None:
        lines = package_lines(self.text)
        for pkg in (
            "labwc",
            "foot",
            "pyside6",
            "qt6-wayland",
            "mesa",
            "seatd",
            "ttf-jetbrains-mono-nerd",
            "ttf-dejavu",
            "xkeyboard-config",
            "wl-clipboard",
            "polkit",
        ):
            self.assertIn(pkg, lines, f"missing live GUI package: {pkg}")

    def test_no_cachyos_or_vendor_bloat(self) -> None:
        self.assertNotIn("cachyos", self.text.lower())

    def test_not_empty(self) -> None:
        self.assertGreaterEqual(len(package_lines(self.text)), 10)


class AirootfsTests(unittest.TestCase):
    def test_motd_points_to_setup_and_ctl(self) -> None:
        text = MOTD.read_text(encoding="utf-8")
        self.assertIn("ephemeros-live-setup", text)
        self.assertIn("ephemeros-ctl", text)
        self.assertIn("(v0.3.0)", text)
        self.assertIn("--preset casual", text)
        self.assertIn("ephemeros-live-gui", text)
        self.assertIn("ephemeros.nogui=1", text)

    def test_bash_profile_gates_gui_on_tty1_only(self) -> None:
        text = BASH_PROFILE.read_text(encoding="utf-8")
        self.assertIn('"/dev/tty1"', text)
        self.assertIn("/dev/dri/card", text)
        self.assertIn("ephemeros.nogui=1", text)
        self.assertIn("command -v labwc", text)
        self.assertIn("/run/ephemeros-gui-started", text)
        self.assertIn("ephemeros-live-gui", text)
        # Headless serial e2e (ttyS0) must stay a plain root bash shell.
        self.assertNotIn('/dev/ttyS0" ]] ', text)
        self.assertNotIn('== "/dev/ttyS0"', text)

    def test_labwc_rc_is_valid_xml_with_keymap(self) -> None:
        import xml.etree.ElementTree as ET

        root = ET.fromstring(LABWC_RC.read_text(encoding="utf-8"))
        self.assertEqual(root.tag, "labwc_config")
        self.assertIsNotNone(root.find("keyboard/keymap"))
        autostart = LABWC_AUTOSTART.read_text(encoding="utf-8")
        self.assertIn("ephemeros-installer", autostart)

    def test_autologin_unit_configures_root_tty1(self) -> None:
        text = AUTOLOGIN.read_text(encoding="utf-8")
        self.assertIn("[Service]", text)
        self.assertIn("ExecStart=", text)
        self.assertIn("agetty", text)
        self.assertIn("--autologin root", text)

    def test_pacman_conf_sections_and_siglevel(self) -> None:
        text = PACMAN_CONF.read_text(encoding="utf-8")
        for section in ("[options]", "[core]", "[extra]"):
            self.assertIn(section, text)
        self.assertRegex(text, r"SigLevel\s*=\s*Required DatabaseOptional")
        self.assertIn("/etc/pacman.d/mirrorlist", text)


@unittest.skipUnless(BASH, "bash is required")
class LiveSetupTests(unittest.TestCase):
    def test_dry_run_works_cleanly(self) -> None:
        result = run(BASH, str(LIVE_SETUP), "--dry-run")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("would execute", result.stdout)
        self.assertIn("/opt/arch-ephemeros/scripts/bootstrap.sh", result.stdout)

    def test_dry_run_applies_defaults_and_passes_through(self) -> None:
        result = run(
            BASH, str(LIVE_SETUP), "--dry-run", "--disk", "/dev/vda", "--unattended"
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        for expected in (
            "--user arch",
            "--hostname ephemeros",
            "--bootloader grub",
            "--disk /dev/vda",
            "--unattended",
        ):
            self.assertIn(expected, result.stdout)

    def test_help_exits_zero(self) -> None:
        result = run(BASH, str(LIVE_SETUP), "--help")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("--dry-run", result.stdout)
        self.assertIn("--bootloader grub", result.stdout)
        self.assertIn("--preset casual", result.stdout)


class BuilderContractTests(unittest.TestCase):
    def setUp(self) -> None:
        self.text = BUILD_SCRIPT.read_text(encoding="utf-8")

    def test_version_defaults_to_030(self) -> None:
        self.assertIn('VERSION="0.3.0"', self.text)
        self.assertIn("default: 0.3.0", self.text)

    def test_ephemeros_dots_sibling_bundling(self) -> None:
        self.assertIn("EPHEMEROS_DOTS_DIR", self.text)
        self.assertIn("airootfs/opt/ephemeros-dots", self.text)

    def test_live_gui_files_checked_in_profile_check(self) -> None:
        for expected in (
            "airootfs/usr/local/bin/ephemeros-live-gui",
            "airootfs/root/.bash_profile",
            "airootfs/etc/labwc/autostart",
            "airootfs/etc/labwc/rc.xml",
            "ephemeros.nogui=1",
            "/run/ephemeros-gui-started",
        ):
            self.assertIn(expected, self.text)

    def test_grub_tooling_required_in_profile_check(self) -> None:
        self.assertRegex(self.text, r"mkinitcpio grub efibootmgr")

    def test_build_mode_requires_root_and_mkarchiso(self) -> None:
        self.assertIn("mkarchiso", self.text)
        self.assertRegex(self.text, r"\$EUID\s*-eq\s*0")

    def test_releng_staging_and_overlay(self) -> None:
        self.assertIn("/usr/share/archiso/configs/releng", self.text)
        self.assertIn("airootfs/opt/arch-ephemeros", self.text)

    def test_repo_injection_exclusions(self) -> None:
        for excluded in (".git", "plans", "build", "work", "*.iso", "*.img",
                         "local", "secrets"):
            self.assertIn(excluded, self.text)

    def test_serial_console_injection(self) -> None:
        self.assertIn("console=ttyS0,115200", self.text)
        self.assertIn("boot/loader/entries", self.text)
        self.assertIn("syslinux", self.text)

    def test_mkarchiso_invocation_and_checksum(self) -> None:
        self.assertRegex(
            self.text, r"mkarchiso -v -w \"\$WORK_DIR\" -o \"\$OUT_DIR\""
        )
        self.assertIn("sha256sum", self.text)


if __name__ == "__main__":
    unittest.main()

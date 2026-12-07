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

    def test_dry_run_installs_mkinitcpio_hook_and_ctl_steps(self) -> None:
        result = run_bash(*self.DRY_BASE, "--disk", "/dev/vda")
        self.assertEqual(result.returncode, 0, result.stderr)
        out = result.stdout
        self.assertIn("/etc/initcpio/install/ephemeros", out)
        self.assertIn("/etc/initcpio/hooks/ephemeros", out)
        self.assertIn("ephemeros filesystems", out)
        self.assertIn("mkinitcpio -P", out)
        self.assertIn("bootctl", out)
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

"""Contract tests for the QEMU/OVMF VM harness (scripts/vm-test.sh + driver).

These exercise only the deterministic, dependency-free parts of the harness:

* shell syntax of ``scripts/vm-test.sh`` (``bash -n``) and its ``--preflight``.
* :func:`build_qemu_argv` output for ISO/disk/KVM/TCG/OVMF/9p.
* :class:`SerialSession` exit-code sentinel parsing against a *local* dummy
  Python echo child and a real POSIX shell -- no QEMU guest is ever booted.
"""

from __future__ import annotations

import importlib.util
import os
import shutil
import subprocess
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
VM_TEST = ROOT / "scripts" / "vm-test.sh"
DRIVER = ROOT / "scripts" / "vm_serial_driver.py"
BASH = shutil.which("bash")


def _load_driver():
    spec = importlib.util.spec_from_file_location("vm_serial_driver", DRIVER)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    # Register before exec: @dataclass resolves cls.__module__ via sys.modules.
    sys.modules[spec.name] = module
    try:
        spec.loader.exec_module(module)
    except BaseException:
        sys.modules.pop(spec.name, None)
        raise
    return module


drv = _load_driver()


def value_after(argv: list[str], flag: str) -> str:
    assert flag in argv, f"{flag} missing from {argv}"
    index = argv.index(flag)
    assert index + 1 < len(argv), f"{flag} has no value"
    return argv[index + 1]


def has_host_tools() -> bool:
    return bool(
        shutil.which("qemu-system-x86_64")
        and Path("/dev/kvm").exists()
        and Path(drv.DEFAULT_OVMF_CODE).is_file()
        and shutil.which("btrfs")
        and (shutil.which("mkfs.fat") or shutil.which("mkfs.vfat"))
    )


class ShellSyntaxTests(unittest.TestCase):
    @unittest.skipUnless(BASH, "bash is required")
    def test_bash_n_passes(self) -> None:
        result = subprocess.run(
            [BASH, "-n", str(VM_TEST)], cwd=str(ROOT), capture_output=True, text=True
        )
        self.assertEqual(result.returncode, 0, result.stderr)

    @unittest.skipUnless(BASH, "bash is required")
    def test_script_is_executable_with_shebang_and_strict_mode(self) -> None:
        self.assertTrue(os.access(VM_TEST, os.X_OK), "vm-test.sh is not chmod +x")
        text = VM_TEST.read_text(encoding="utf-8")
        self.assertEqual(text.splitlines()[0], "#!/usr/bin/env bash")
        self.assertIn("set -euo pipefail", text)

    @unittest.skipUnless(BASH, "bash is required")
    def test_help_lists_flags_and_exits_zero(self) -> None:
        result = subprocess.run(
            [BASH, str(VM_TEST), "--help"], cwd=str(ROOT), capture_output=True, text=True
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        for flag in (
            "--preflight",
            "--mode",
            "--iso",
            "--disk",
            "--keep-artifacts",
            "--download-iso",
        ):
            self.assertIn(flag, result.stdout)

    @unittest.skipUnless(BASH, "bash is required")
    def test_invalid_mode_fails(self) -> None:
        result = subprocess.run(
            [BASH, str(VM_TEST), "--mode", "bogus"], cwd=str(ROOT), capture_output=True, text=True
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("mode", result.stderr)

    @unittest.skipUnless(BASH, "bash is required")
    def test_unknown_option_fails(self) -> None:
        result = subprocess.run(
            [BASH, str(VM_TEST), "--no-such-flag"], cwd=str(ROOT), capture_output=True, text=True
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("unknown option", result.stderr)


class PreflightTests(unittest.TestCase):
    @unittest.skipUnless(BASH, "bash is required")
    @unittest.skipUnless(has_host_tools(), "host is missing QEMU/KVM/OVMF/btrfs tooling")
    def test_preflight_exits_zero_when_tools_present(self) -> None:
        result = subprocess.run(
            [BASH, str(VM_TEST), "--preflight"], cwd=str(ROOT), capture_output=True, text=True
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("preflight passed", result.stdout)
        self.assertIn("self-check OK", result.stdout)

    def test_driver_self_check_passes_without_qemu(self) -> None:
        # The self-check is pure-python + a dummy shell; it must never boot a VM.
        result = subprocess.run(
            [sys.executable, str(DRIVER), "--self-check"],
            cwd=str(ROOT),
            capture_output=True,
            text=True,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("self-check OK", result.stdout)


class BuildQemuArgvTests(unittest.TestCase):
    CODE = Path("/usr/share/ovmf/OVMF_CODE_4M.fd")
    VARS = Path("/tmp/vm-ovmf-vars.fd")

    def test_iso_mode(self) -> None:
        argv = drv.build_qemu_argv(
            disk_path=None,
            iso_path=Path("/tmp/arch.iso"),
            ovmf_code=self.CODE,
            ovmf_vars=self.VARS,
            kvm=True,
        )
        self.assertEqual(argv[0], drv.QEMU_BINARY)
        self.assertIn("-cdrom", argv)
        self.assertEqual(value_after(argv, "-cdrom"), "/tmp/arch.iso")
        self.assertEqual(value_after(argv, "-machine"), "q35,accel=kvm")
        self.assertIn("-cpu", argv)
        self.assertEqual(value_after(argv, "-boot"), "order=d")
        # headless + serial
        self.assertEqual(value_after(argv, "-display"), "none")
        self.assertEqual(value_after(argv, "-serial"), "stdio")
        # user networking with virtio nic
        self.assertIn("user,id=net0", argv)
        self.assertIn("virtio-net-pci,netdev=net0", argv)
        # an ISO-only boot must not add a virtio disk drive
        self.assertFalse([a for a in argv if "if=virtio" in a])

    def test_disk_mode(self) -> None:
        argv = drv.build_qemu_argv(
            disk_path=Path("/tmp/vm-disk.img"),
            iso_path=None,
            ovmf_code=self.CODE,
            ovmf_vars=self.VARS,
            kvm=True,
        )
        virtio = [a for a in argv if "if=virtio" in a]
        self.assertEqual(len(virtio), 1, argv)
        self.assertIn("format=raw", virtio[0])
        self.assertIn("/tmp/vm-disk.img", virtio[0])
        self.assertNotIn("-cdrom", argv)
        self.assertEqual(value_after(argv, "-boot"), "order=c")

    def test_iso_plus_disk_boot_order(self) -> None:
        argv = drv.build_qemu_argv(
            disk_path=Path("/tmp/vm-disk.img"),
            iso_path=Path("/tmp/arch.iso"),
            ovmf_code=self.CODE,
            ovmf_vars=self.VARS,
        )
        self.assertEqual(value_after(argv, "-boot"), "order=dc")

    def test_kvm_vs_tcg(self) -> None:
        kvm = drv.build_qemu_argv(
            disk_path=Path("/tmp/d.img"),
            iso_path=None,
            ovmf_code=self.CODE,
            ovmf_vars=self.VARS,
            kvm=True,
        )
        self.assertEqual(value_after(kvm, "-machine"), "q35,accel=kvm")
        self.assertEqual(value_after(kvm, "-cpu"), "host")

        tcg = drv.build_qemu_argv(
            disk_path=Path("/tmp/d.img"),
            iso_path=None,
            ovmf_code=self.CODE,
            ovmf_vars=self.VARS,
            kvm=False,
        )
        self.assertEqual(value_after(tcg, "-machine"), "q35")
        self.assertNotIn("-cpu", tcg)
        self.assertNotIn("accel=kvm", " ".join(tcg))

    def test_ovmf_pflash_pair(self) -> None:
        argv = drv.build_qemu_argv(
            disk_path=None,
            iso_path=Path("/tmp/a.iso"),
            ovmf_code=self.CODE,
            ovmf_vars=self.VARS,
        )
        pflash = [a for a in argv if "if=pflash" in a]
        self.assertEqual(len(pflash), 2, argv)
        code = [a for a in pflash if str(self.CODE) in a]
        vars_ = [a for a in pflash if str(self.VARS) in a]
        self.assertEqual(len(code), 1)
        self.assertEqual(len(vars_), 1)
        self.assertIn("readonly=on", code[0])
        self.assertNotIn("readonly", vars_[0])

    def test_share_dir_9p_flags(self) -> None:
        argv = drv.build_qemu_argv(
            disk_path=Path("/tmp/d.img"),
            iso_path=None,
            ovmf_code=self.CODE,
            ovmf_vars=self.VARS,
            share_dir=Path("/srv/arch-ephemeros"),
        )
        self.assertIn("-virtfs", argv)
        virtfs = value_after(argv, "-virtfs")
        self.assertIn("local,path=/srv/arch-ephemeros", virtfs)
        self.assertIn("mount_tag=ephemeros", virtfs)
        self.assertIn("security_model=none", virtfs)
        self.assertIn("readonly=on", virtfs)

    def test_direct_kernel_boot(self) -> None:
        argv = drv.build_qemu_argv(
            disk_path=None,
            iso_path=Path("/tmp/a.iso"),
            ovmf_code=self.CODE,
            ovmf_vars=self.VARS,
            kernel=Path("/tmp/vmlinuz-linux"),
            initrd=Path("/tmp/initramfs-linux.img"),
            append="console=ttyS0,115200 rw",
        )
        self.assertEqual(value_after(argv, "-kernel"), "/tmp/vmlinuz-linux")
        self.assertEqual(value_after(argv, "-initrd"), "/tmp/initramfs-linux.img")
        self.assertEqual(value_after(argv, "-append"), "console=ttyS0,115200 rw")
        # direct boot overrides media boot order.
        self.assertNotIn("-boot", argv)

    def test_memory_and_smp(self) -> None:
        argv = drv.build_qemu_argv(
            disk_path=None,
            iso_path=None,
            ovmf_code=self.CODE,
            ovmf_vars=self.VARS,
            memory_mb=4096,
            cpus=4,
        )
        self.assertEqual(value_after(argv, "-m"), "4096")
        self.assertEqual(value_after(argv, "-smp"), "4")


# Dummy child that speaks the SerialSession sentinel protocol: it reads one
# command per line, runs it through a shell, echoes combined output, then
# answers the sentinel line with the previous exit code.
DUMMY_CHILD = (
    "import subprocess, sys\n"
    "last = 0\n"
    "while True:\n"
    "    line = sys.stdin.readline()\n"
    "    if not line:\n"
    "        break\n"
    "    line = line.rstrip('\\n')\n"
    "    if line.startswith('echo \"__EPH_RC'):\n"
    "        sys.stdout.write('__EPH_RC=%d__\\n' % last)\n"
    "        sys.stdout.flush()\n"
    "        continue\n"
    "    p = subprocess.run(line, shell=True, capture_output=True, text=True)\n"
    "    sys.stdout.write((p.stdout or '') + (p.stderr or ''))\n"
    "    sys.stdout.flush()\n"
    "    last = p.returncode\n"
)


class SerialSessionTests(unittest.TestCase):
    def test_sentinel_parsing_with_python_dummy_child(self) -> None:
        with drv.SerialSession([sys.executable, "-u", "-c", DUMMY_CHILD], timeout=10.0) as term:
            ok = term.run_cmd("echo hello world")
            self.assertEqual(ok.returncode, 0, ok)
            self.assertEqual(ok.stdout, "hello world")

            nonzero = term.run_cmd("exit 42")
            self.assertEqual(nonzero.returncode, 42, nonzero)

            silent = term.run_cmd("true")
            self.assertTrue(silent.ok, silent)
            self.assertEqual(silent.stdout, "")

            # stdout and exit status stay independent / deterministic.
            both = term.run_cmd("printf 'no-newline'; exit 7")
            self.assertEqual(both.returncode, 7, both)
            self.assertIn("no-newline", both.stdout)

    @unittest.skipUnless(shutil.which("sh"), "POSIX shell required")
    def test_sentinel_parsing_with_real_shell(self) -> None:
        with drv.SerialSession([shutil.which("sh") or "sh"], timeout=10.0) as term:
            self.assertEqual(term.run_cmd("true").returncode, 0)
            self.assertEqual(term.run_cmd("false").returncode, 1)
            alpha = term.run_cmd("printf 'alpha'")
            self.assertEqual(alpha.stdout, "alpha")
            self.assertEqual(alpha.returncode, 0)
            self.assertEqual(term.run_cmd("(exit 9)").returncode, 9)

    @unittest.skipUnless(shutil.which("sh"), "POSIX shell required")
    def test_wait_ready_answers_true(self) -> None:
        with drv.SerialSession([shutil.which("sh") or "sh"], timeout=5.0) as term:
            term.wait_ready(timeout=15.0, idle=3.0)

    def test_expect_times_out(self) -> None:
        with drv.SerialSession([sys.executable, "-u", "-c", DUMMY_CHILD], timeout=1.0) as term:
            with self.assertRaises(drv.SerialTimeout):
                term.expect("NEVER_APPEARS_xyz", timeout=0.5)


class ExtractHelperTests(unittest.TestCase):
    def test_parse_size(self) -> None:
        self.assertEqual(drv._parse_size("16G"), 16 * 1024**3)
        self.assertEqual(drv._parse_size("512M"), 512 * 1024**2)
        self.assertEqual(drv._parse_size("4096"), 4096)

    def test_extract_kernel_requires_bsdtar(self) -> None:
        # With a nonexistent ISO the helper must fail cleanly, not hang.
        if shutil.which("bsdtar") is None:
            self.skipTest("bsdtar not installed")
        with self.assertRaises(drv.HarnessError):
            drv.extract_kernel_from_iso(Path("/nonexistent/arch.iso"), Path("/tmp/eph-x"))


class FullE2EFlowContractTests(unittest.TestCase):
    """Source-level contract for the v0.2.0 e2e flow (no VM is booted here).

    The installed-disk phases must drive GRUB + SDDM + tutorial autostart,
    exercise casual preset variant switching and prove the tutorial opt-out
    survives Btrfs resets scheduled via the (existing) ``work`` preset.
    """

    @classmethod
    def setUpClass(cls) -> None:
        cls.driver_text = DRIVER.read_text(encoding="utf-8")

    def test_install_phase_uses_grub_and_casual(self) -> None:
        for expected in (
            "--bootloader grub",
            "--preset casual",
            "--vm-serial",
            "--unattended",
        ):
            self.assertIn(expected, self.driver_text)

    def test_boot_and_desktop_layout_probes(self) -> None:
        for expected in (
            "test -f /boot/grub/grub.cfg",
            "test -f /boot/grub/ephemeros.cfg",
            "test -e /etc/grub.d/42_ephemeros",
            "test -f /etc/sddm.conf.d/10-ephemeros.conf",
            "test -f /etc/xdg/autostart/ephemeros-tutorial.desktop",
        ):
            self.assertIn(expected, self.driver_text)

    def test_dotfile_variant_switching_and_reset(self) -> None:
        self.assertIn("dots apply --preset casual --variant lucid", self.driver_text)
        self.assertIn("dots apply --preset casual --variant niri", self.driver_text)
        self.assertIn("dots reset --no-reload", self.driver_text)

    def test_tutorial_opt_out_persistence_flow(self) -> None:
        for expected in (
            "ephemeros-ctl --json tutorial status",
            "ephemeros-ctl tutorial disable",
            "/persist/.state/tutorial_disabled",
            "ephemeros-ctl schedule-reset preset:work",
            "cat /persist/.state/active_baseline",
            "ephemeros-ctl persist prepare",
            ".config",
        ):
            self.assertIn(expected, self.driver_text)

    def test_removed_dev_work_preset_not_referenced(self) -> None:
        self.assertNotIn("dev-work", self.driver_text)

    def test_cli_surface_is_backwards_compatible(self) -> None:
        for flag in (
            "--self-check",
            "--mode",
            "--iso",
            "--disk",
            "--repo-root",
            "--ovmf-code",
            "--ovmf-vars-template",
            "--memory",
            "--cpus",
            "--no-kvm",
            "--direct-kernel",
            "--keep-artifacts",
        ):
            self.assertIn(flag, self.driver_text)
        self.assertTrue(callable(drv.run_iso_smoke))
        self.assertTrue(callable(drv.run_full_e2e))


if __name__ == "__main__":
    unittest.main()

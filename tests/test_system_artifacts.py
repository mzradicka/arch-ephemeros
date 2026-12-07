"""Static contract tests for the mkinitcpio hook, systemd units and polkit policy."""

from __future__ import annotations

import configparser
import re
import shutil
import subprocess
import unittest
import xml.etree.ElementTree as ET
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
INSTALL_SCRIPT = ROOT / "system/mkinitcpio/install/ephemeros"
HOOK_SCRIPT = ROOT / "system/mkinitcpio/hooks/ephemeros"
INITRD_RESET_SCRIPT = ROOT / "system/mkinitcpio/ephemeros-initrd-reset"
SYSTEMD_DIR = ROOT / "system/systemd"
POLICY_FILE = ROOT / "system/polkit/org.ephemeros.ctl.policy"


class MkinitcpioArtifactTests(unittest.TestCase):
    def test_install_script_contract(self) -> None:
        text = INSTALL_SCRIPT.read_text(encoding="utf-8")
        self.assertTrue(text.startswith("#!/bin/bash\n"))
        for snippet in (
            "build()",
            "help()",
            "add_binary btrfs",
            "add_binary sort",
            "add_module btrfs",
            "add_runscript",
        ):
            self.assertIn(snippet, text)

    def test_hook_is_ash_and_sets_mount_handler(self) -> None:
        text = HOOK_SCRIPT.read_text(encoding="utf-8")
        self.assertEqual(text.splitlines()[0], "#!/usr/bin/ash")
        self.assertIn("run_hook()", text)
        self.assertIn('mount_handler="ephemeros_mount_handler"', text)

    def test_hook_parses_kernel_cmdline(self) -> None:
        text = HOOK_SCRIPT.read_text(encoding="utf-8")
        self.assertIn("/proc/cmdline", text)
        self.assertIn("ephemeros.reset=", text)
        self.assertIn("ephemeros.auto=", text)

    def test_hook_has_no_bashisms(self) -> None:
        text = HOOK_SCRIPT.read_text(encoding="utf-8")
        patterns = {
            "[[": r"\[\[",
            "]]": r"\]\]",
            "declare": r"(?m)^\s*declare\b",
            "local -a": r"\blocal\s+-a\b",
            "function keyword": r"(?m)^\s*function\s+",
            "case folding expansion": r"\$\{[A-Za-z_][A-Za-z0-9_]*(,,|\^\^)",
        }
        for label, pattern in patterns.items():
            self.assertIsNone(
                re.search(pattern, text),
                msg=f"bashism ({label}) found in hooks/ephemeros",
            )

    def test_hook_maps_targets_and_validates_presets(self) -> None:
        text = HOOK_SCRIPT.read_text(encoding="utf-8")
        self.assertIn('"@golden-root"', text)
        self.assertIn('"@golden-home"', text)
        self.assertIn('"@presets/$_ephemeros_preset-root"', text)
        self.assertIn('"@presets/$_ephemeros_preset-home"', text)
        self.assertIn("*[!a-z0-9_-]*", text)

    def test_hook_reset_contract_and_ordering(self) -> None:
        text = HOOK_SCRIPT.read_text(encoding="utf-8")
        self.assertIn('resolve_device "$root" "$rootdelay"', text)
        self.assertIn("subvolid=5", text)
        self.assertIn("btrfs subvolume list -o", text)
        self.assertIn("sort -r", text)
        self.assertIn("btrfs subvolume snapshot", text)
        self.assertIn('default_mount_handler "$1"', text)

        root_check = text.index('[ -d "$_ephemeros_top/$_ephemeros_src_root" ]')
        home_check = text.index('[ -d "$_ephemeros_top/$_ephemeros_src_home" ]')
        live_delete = text.index('_delete_subvol_recursive "$_ephemeros_top/@live-root"')
        snapshot = text.index('btrfs subvolume snapshot "$_ephemeros_top/$_ephemeros_src_root"')
        baseline_write = text.index("active_baseline")
        clear_schedule = text.index('rm -f "$_ephemeros_top/@persist/.state/reset_target"')

        # Both baseline sources are validated before any live subvolume is
        # deleted, and state is only committed after both snapshots.
        self.assertLess(root_check, live_delete)
        self.assertLess(home_check, live_delete)
        self.assertLess(live_delete, snapshot)
        self.assertLess(snapshot, baseline_write)
        self.assertLess(baseline_write, clear_schedule)

    @unittest.skipUnless(shutil.which("bash"), "bash is required")
    def test_shell_scripts_parse_with_bash(self) -> None:
        result = subprocess.run(
            ["bash", "-n", str(INSTALL_SCRIPT), str(HOOK_SCRIPT), str(INITRD_RESET_SCRIPT)],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_initrd_systemd_reset_unit_and_wrapper(self) -> None:
        wrapper = INITRD_RESET_SCRIPT.read_text(encoding="utf-8")
        self.assertIn(". /hooks/ephemeros", wrapper)
        self.assertIn("ephemeros_mount_handler", wrapper)
        unit = SYSTEMD_DIR / "ephemeros-initrd-reset.service"
        self.assertTrue(unit.is_file())
        parser = configparser.ConfigParser(interpolation=None, strict=True)
        parser.optionxform = str
        parser.read_string(unit.read_text(encoding="utf-8"))
        self.assertEqual(parser["Unit"]["ConditionPathExists"], "/etc/initrd-release")
        self.assertEqual(parser["Unit"]["Before"], "sysroot.mount initrd-root-fs.target")
        self.assertEqual(parser["Service"]["ExecStart"], "/usr/bin/ephemeros-initrd-reset")


class SystemdUnitTests(unittest.TestCase):
    def _unit(self, name: str) -> configparser.ConfigParser:
        path = SYSTEMD_DIR / name
        self.assertTrue(path.is_file(), f"missing unit {path}")
        parser = configparser.ConfigParser(interpolation=None, strict=True)
        parser.optionxform = str
        parser.read_string(path.read_text(encoding="utf-8"))
        return parser

    def test_persist_prepare_service(self) -> None:
        unit = self._unit("ephemeros-persist-prepare.service")
        self.assertEqual(unit["Unit"]["After"], "persist.mount")
        self.assertEqual(
            unit["Unit"]["Before"], "local-fs.target NetworkManager.service"
        )
        self.assertEqual(unit["Service"]["Type"], "oneshot")
        self.assertEqual(unit["Service"]["RemainAfterExit"], "yes")
        self.assertEqual(
            unit["Service"]["ExecStart"], "/usr/local/bin/ephemeros-ctl persist prepare"
        )

    def test_session_reset_service(self) -> None:
        unit = self._unit("ephemeros-session-reset.service")
        self.assertEqual(unit["Service"]["Type"], "oneshot")
        self.assertEqual(unit["Service"]["RemainAfterExit"], "yes")
        self.assertEqual(unit["Service"]["ExecStart"], "/bin/true")
        self.assertEqual(
            unit["Service"]["ExecStop"],
            "/usr/local/bin/ephemeros-ctl schedule-reset --if-auto",
        )
        self.assertEqual(unit["Install"]["WantedBy"], "multi-user.target")

    def test_updater_service_and_timer(self) -> None:
        service = self._unit("ephemeros-updater.service")
        self.assertEqual(service["Service"]["Type"], "oneshot")
        self.assertEqual(
            service["Service"]["ExecStart"],
            "/usr/local/bin/ephemeros-ctl update-golden --json",
        )

        timer = self._unit("ephemeros-updater.timer")
        self.assertEqual(timer["Timer"]["OnCalendar"], "weekly")
        self.assertEqual(timer["Timer"]["Persistent"], "true")
        self.assertEqual(timer["Timer"]["RandomizedDelaySec"], "1h")
        self.assertEqual(timer["Install"]["WantedBy"], "timers.target")


class PolkitPolicyTests(unittest.TestCase):
    def test_policy_is_valid_xml_and_defines_action(self) -> None:
        raw = POLICY_FILE.read_text(encoding="utf-8")
        self.assertIn("<!DOCTYPE policyconfig", raw)

        root = ET.parse(POLICY_FILE).getroot()
        self.assertEqual(root.tag, "policyconfig")

        actions = root.findall("action")
        self.assertEqual(len(actions), 1)
        action = actions[0]
        self.assertEqual(action.get("id"), "org.ephemeros.ctl.run")

        defaults = action.find("defaults")
        self.assertIsNotNone(defaults)
        assert defaults is not None
        expected = {
            "allow_any": "auth_admin",
            "allow_inactive": "auth_admin",
            "allow_active": "auth_admin_keep",
        }
        for tag, value in expected.items():
            node = defaults.find(tag)
            self.assertIsNotNone(node, f"missing <{tag}>")
            assert node is not None
            self.assertEqual(node.text, value)

        annotations = action.findall("annotate")
        exec_paths = [
            node.text
            for node in annotations
            if node.get("key") == "org.freedesktop.policykit.exec.path"
        ]
        self.assertEqual(exec_paths, ["/usr/local/bin/ephemeros-ctl"])


if __name__ == "__main__":
    unittest.main()

"""Tests for the ``ephemeros-ui`` Qt control center and its pkexec bridge.

Everything runs against a fake :class:`~ephemeros.gui.CliBridge` executor:
no network, no root, no ``gh``. ``QT_QPA_PLATFORM=offscreen`` keeps Qt happy
in headless CI.
"""

from __future__ import annotations

import configparser
import json
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from typing import Any, Sequence
from unittest import mock

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from ephemeros import gui
from ephemeros.runner import EphemerosError

ROOT = Path(__file__).resolve().parents[1]
DESKTOP_FILE = ROOT / "system/desktop/ephemeros-ui.desktop"

BASE_YAML = """version: 1
username: arch
hostname: ephemeros
bootloader: systemd-boot
auto_reset: false
packages:
  pacman:
  - base
  - git
  - hyprland
  aur:
  - visual-studio-code-bin
  flatpak: []
protected_packages:
- vim
permanent_paths: []
default_preset: plain-hyprland
"""

VARIANT_PRESET_YAML = """name: dev-work
description: preset with two shell variants
shell_variants:
  lucid:
    session: hyprland
    dot_packages:
    - waybar-lucid
  caelestia:
    session: hyprland
    dot_packages:
    - quickshell
"""

STATUS_DATA: dict[str, Any] = {
    "btrfs": {
        "active_baseline": "golden",
        "reset_target": None,
        "auto_reset": True,
        "subvolumes": ["@live-root", "@live-home", "@golden-root", "@golden-home"],
        "presets": ["dev-work", "plain-hyprland"],
    },
    "dots": {
        "active_preset": "dev-work",
        "managed_links": 7,
        "broken_links": [],
        "modified_targets": [".config/hypr/hyprland.conf"],
    },
    "account": {
        "linked": True,
        "github_username": "octocat",
        "blueprint_repo": "octocat/blueprint",
    },
    "blueprint_path": "/persist/blueprint",
    "persist_dir": "/persist",
    "top_mount": "/mnt/ephemeros-top",
    "dry_run": False,
}

DIFF_DATA: dict[str, Any] = {
    "preset": None,
    "packages": {
        "extra_pacman": ["naughty-app", "zz-experiment"],
        "missing_pacman": ["git"],
        "extra_aur": ["some-aur-helper"],
        "missing_aur": [],
        "extra_flatpak": [],
        "missing_flatpak": [],
    },
    "dots": {
        "active_preset": "dev-work",
        "active_links": {".config/hypr/hyprland.conf": "/persist/blueprint/dots"},
        "broken_links": [".config/systemd/user/stale.service"],
        "modified_targets": [],
    },
    "permanent_paths": [],
    "declared_permanent_paths": [],
}

REPOS_DATA: dict[str, Any] = {
    "repos": [
        {
            "name": "blueprint",
            "name_with_owner": "octocat/blueprint",
            "description": "system blueprint",
            "is_private": False,
            "default_branch": "main",
            "url": "https://github.com/octocat/blueprint",
            "open_prs": 2,
            "open_issues": 3,
            "local_location": "persist",
            "local_path": "/persist/projects/blueprint",
            "git_branch": "main",
            "dirty_count": 1,
        },
        {
            "name": "scratch-thing",
            "name_with_owner": "octocat/scratch-thing",
            "description": "",
            "is_private": True,
            "default_branch": "trunk",
            "url": "https://github.com/octocat/scratch-thing",
            "open_prs": None,
            "open_issues": 0,
            "local_location": "none",
            "local_path": None,
            "git_branch": None,
            "dirty_count": 0,
        },
    ],
    "projects_dir": "/persist/projects",
    "scratch_dir": "/persist/scratch",
    "counts": True,
    "limit": 50,
}

DEFAULT_RESPONSES: dict[tuple[str, ...], Any] = {
    ("status",): STATUS_DATA,
    ("diff",): DIFF_DATA,
    ("github", "repos"): REPOS_DATA,
    ("github", "clone"): {
        "repo": "octocat/tool",
        "permanent": True,
        "path": "/persist/projects/tool",
    },
    ("dots", "reset"): {
        "preset": "dev-work",
        "linked": [],
        "removed": ["/home/arch/.config/stale"],
        "backed_up": [],
        "reloaded_components": ["hyprland"],
    },
    ("dots", "apply"): {
        "preset": "plain-hyprland",
        "linked": ["/home/arch/.config/hypr/hyprland.conf"],
        "removed": [],
        "backed_up": [],
        "reloaded_components": ["hyprland"],
    },
    ("pkg", "clean"): {
        "removed": ["naughty-app", "zz-experiment", "some-aur-helper"],
        "dry_run": False,
        "diff": DIFF_DATA["packages"],
    },
    ("pkg", "promote"): {
        "kind": "pacman",
        "target": "/persist/blueprint/base.yaml",
        "packages": ["firefox"],
    },
    ("schedule-reset",): {
        "auto_reset": None,
        "scheduled": None,
        "cleared": True,
        "reset_file": None,
    },
    ("persist", "add"): {"binding": {"target_path": "/data/vms"}, "custom_paths": ["/data/vms"]},
    ("blueprint", "push"): {
        "blueprint_path": "/persist/blueprint",
        "message": "gui: update blueprint",
        "result": {"returncode": 0, "ok": True, "stdout": "", "stderr": ""},
    },
    ("link-account",): {
        "linked": True,
        "path": "/persist/.state/account.yaml",
        "account": {"github_username": "octocat", "blueprint_repo": "octocat/blueprint"},
        "auth_mode": "gh-cli",
    },
}


def subargv(argv: Sequence[str]) -> list[str]:
    """Return the subcommand part of an argv (everything after ``--json``)."""

    return list(argv[argv.index("--json") + 1 :])


class FakeExecutor:
    """CliBridge executor: canned envelopes keyed by leading subargs."""

    def __init__(
        self,
        responses: dict[tuple[str, ...], Any] | None = None,
        failures: dict[tuple[str, ...], tuple[str, str]] | None = None,
    ) -> None:
        self.responses = dict(DEFAULT_RESPONSES)
        if responses:
            self.responses.update(responses)
        self.failures = failures or {}
        self.calls: list[list[str]] = []

    def __call__(self, argv: list[str]) -> tuple[int, str, str]:
        self.calls.append(list(argv))
        sub = tuple(subargv(argv))
        for size in (len(sub), 2, 1):
            key = sub[:size]
            if key in self.failures:
                error, code = self.failures[key]
                envelope = {"ok": False, "command": " ".join(key), "error": error, "code": code}
                return 1, json.dumps(envelope), ""
            if key in self.responses:
                data = self.responses[key]
                envelope = {"ok": True, "command": " ".join(key), "data": data}
                return 0, json.dumps(envelope) + "\n", ""
        envelope = {"ok": True, "command": " ".join(sub), "data": {}}
        return 0, json.dumps(envelope), ""

    def subcalls(self) -> list[list[str]]:
        return [subargv(argv) for argv in self.calls]

    def last(self) -> list[str]:
        return subargv(self.calls[-1])

    def last_argv(self, *head: str) -> list[str]:
        """Full argv of the most recent call whose subargs start with *head*."""
        for argv in reversed(self.calls):
            if subargv(argv)[: len(head)] == list(head):
                return argv
        raise AssertionError(f"no call matching {head} in {self.subcalls()}")

    def count(self, *head: str) -> int:
        return sum(1 for call in self.subcalls() if call[: len(head)] == list(head))


class AsNonRoot:
    """Context manager pinning ``os.geteuid()`` for deterministic pkexec logic."""

    def __init__(self, euid: int = 1000) -> None:
        self.euid = euid
        self._patcher = mock.patch.object(gui.os, "geteuid", return_value=self.euid)

    def __enter__(self) -> "AsNonRoot":
        self._patcher.start()
        return self

    def __exit__(self, *exc: object) -> None:
        self._patcher.stop()


# --------------------------------------------------------------------------
# CliBridge: argv construction
# --------------------------------------------------------------------------


class CliBridgeArgvTests(unittest.TestCase):
    def test_privileged_subcommand_set(self) -> None:
        self.assertEqual(
            set(gui.PRIVILEGED_SUBCOMMANDS),
            {
                "reset",
                "schedule-reset",
                "rollback-golden",
                "bootloader",
                "persist",
                "update-golden",
            },
        )

    def test_privileged_pairs_set(self) -> None:
        self.assertEqual(
            set(gui._PRIVILEGED_PAIRS),
            {
                ("pkg", "clean"),
                ("sddm", "install"),
                ("sddm", "switch"),
                ("session", "switch"),
                ("tutorial", "enable"),
                ("tutorial", "disable"),
            },
        )

    def test_pkexec_prepended_for_new_privileged_pairs(self) -> None:
        bridge = gui.CliBridge()
        with AsNonRoot():
            for subargs in (
                ["pkg", "clean"],
                ["sddm", "install", "qylock"],
                ["sddm", "switch", "astronaut"],
                ["session", "switch", "hyprland", "--preset", "casual"],
                ["tutorial", "enable"],
                ["tutorial", "disable"],
                ["bootloader", "theme", "--mode", "unified"],
            ):
                with self.subTest(subargs=subargs):
                    self.assertTrue(bridge.needs_root(subargs))
                    self.assertEqual(bridge.build_argv(subargs)[0], "pkexec")

    def test_pkexec_omitted_for_new_read_only_pairs(self) -> None:
        bridge = gui.CliBridge()
        with AsNonRoot():
            for subargs in (
                ["sddm", "list"],
                ["sddm", "status"],
                ["session", "list"],
                ["tutorial", "status"],
                ["dots", "apply", "--preset", "casual", "--variant", "lucid"],
            ):
                with self.subTest(subargs=subargs):
                    self.assertFalse(bridge.needs_root(subargs))
                    argv = bridge.build_argv(subargs)
                    self.assertEqual(argv[0], "ephemeros-ctl")
                    self.assertNotIn("pkexec", argv)

    def test_pkexec_prepended_for_privileged_commands_as_non_root(self) -> None:
        bridge = gui.CliBridge()
        with AsNonRoot():
            for subargs in (
                ["reset", "golden", "--now"],
                ["schedule-reset", "--auto", "on"],
                ["rollback-golden"],
                ["bootloader", "sync"],
                ["persist", "add", "/data"],
                ["update-golden"],
                ["pkg", "clean"],
            ):
                with self.subTest(subargs=subargs):
                    self.assertEqual(bridge.build_argv(subargs)[0], "pkexec")

    def test_pkexec_omitted_for_unprivileged_commands(self) -> None:
        bridge = gui.CliBridge()
        with AsNonRoot():
            for subargs in (
                ["status"],
                ["diff"],
                ["dots", "apply", "--preset", "dev-work"],
                ["github", "repos", "--counts"],
                ["pkg", "diff"],
                ["pkg", "promote", "firefox", "--kind", "pacman", "--target", "base"],
                ["link-account", "--show"],
                ["blueprint", "push"],
            ):
                with self.subTest(subargs=subargs):
                    argv = bridge.build_argv(subargs)
                    self.assertEqual(argv[0], "ephemeros-ctl")
                    self.assertNotIn("pkexec", argv)

    def test_pkexec_omitted_when_already_root(self) -> None:
        bridge = gui.CliBridge()
        with AsNonRoot(0):
            argv = bridge.build_argv(["reset", "golden"])
        self.assertEqual(argv, ["ephemeros-ctl", "--json", "reset", "golden"])

    def test_requires_root_override(self) -> None:
        bridge = gui.CliBridge()
        with AsNonRoot():
            self.assertEqual(bridge.build_argv(["status"], requires_root=True)[0], "pkexec")
            self.assertEqual(
                bridge.build_argv(["reset", "golden"], requires_root=False)[0],
                "ephemeros-ctl",
            )

    def test_global_flags_and_json_precede_subargs(self) -> None:
        bridge = gui.CliBridge(
            ctl_bin="/usr/local/bin/ephemeros-ctl",
            config_dir="/tmp/cfg",
            persist_dir="/tmp/persist",
            top_mount="/tmp/top",
            boot_dir="/tmp/boot",
        )
        argv = bridge.build_argv(["pkg", "diff"], requires_root=False)
        self.assertEqual(
            argv,
            [
                "/usr/local/bin/ephemeros-ctl",
                "--config-dir",
                "/tmp/cfg",
                "--persist-dir",
                "/tmp/persist",
                "--top-mount",
                "/tmp/top",
                "--boot-dir",
                "/tmp/boot",
                "--json",
                "pkg",
                "diff",
            ],
        )

    def test_empty_subargs_rejected(self) -> None:
        with self.assertRaises(EphemerosError):
            gui.CliBridge().build_argv([])


# --------------------------------------------------------------------------
# CliBridge: envelope parsing
# --------------------------------------------------------------------------


class CliBridgeInvokeTests(unittest.TestCase):
    def test_ok_envelope_returns_data(self) -> None:
        seen: list[list[str]] = []

        def executor(argv: list[str]) -> tuple[int, str, str]:
            seen.append(argv)
            envelope = {"ok": True, "command": "status", "data": {"dry_run": True}}
            return 0, json.dumps(envelope) + "\n", ""

        bridge = gui.CliBridge(executor=executor)
        self.assertEqual(bridge.invoke(["status"]), {"dry_run": True})
        self.assertIn("--json", seen[0])

    def test_envelope_survives_surrounding_noise(self) -> None:
        def executor(argv: list[str]) -> tuple[int, str, str]:
            payload = json.dumps({"ok": True, "command": "status", "data": {"n": 1}})
            return 0, f"pkexec: noise on stdout\n{payload}\n", ""

        bridge = gui.CliBridge(executor=executor)
        self.assertEqual(bridge.invoke(["status"], requires_root=False), {"n": 1})

    def test_error_envelope_raises_with_code(self) -> None:
        def executor(argv: list[str]) -> tuple[int, str, str]:
            envelope = {
                "ok": False,
                "command": "reset",
                "error": "missing root UUID",
                "code": "MISSING_ROOT_UUID",
            }
            return 1, json.dumps(envelope), ""

        bridge = gui.CliBridge(executor=executor)
        with self.assertRaises(EphemerosError) as caught:
            bridge.invoke(["reset", "golden"])
        self.assertEqual(caught.exception.code, "MISSING_ROOT_UUID")
        self.assertIn("missing root UUID", str(caught.exception))

    def test_invalid_json_raises(self) -> None:
        bridge = gui.CliBridge(executor=lambda argv: (0, "not json at all\n", ""))
        with self.assertRaises(EphemerosError):
            bridge.invoke(["status"])

    def test_missing_envelope_uses_stderr(self) -> None:
        bridge = gui.CliBridge(executor=lambda argv: (1, "", "pkexec: cancelled"))
        with self.assertRaises(EphemerosError) as caught:
            bridge.invoke(["reset", "golden"])
        self.assertIn("cancelled", str(caught.exception))


# --------------------------------------------------------------------------
# MainWindow
# --------------------------------------------------------------------------


class MainWindowTestCase(unittest.TestCase):
    synchronous = True

    def setUp(self) -> None:
        self.app = gui.QApplication.instance() or gui.QApplication([])
        self._euid = mock.patch.object(gui.os, "geteuid", return_value=1000)
        self._euid.start()
        self.addCleanup(self._euid.stop)

        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        config_dir = Path(self.tmp.name) / "blueprint"
        (config_dir / "presets").mkdir(parents=True)
        (config_dir / "base.yaml").write_text(BASE_YAML, encoding="utf-8")
        self.config_dir = config_dir

        self.executor = FakeExecutor()
        bridge = gui.CliBridge(
            executor=self.executor,
            config_dir=config_dir,
            persist_dir=Path(self.tmp.name) / "persist",
        )
        self.window = gui.MainWindow(bridge, synchronous=self.synchronous)
        self.addCleanup(self.window.quit)

    def grab(self, cls, name: str) -> Any:
        widget = self.window.findChild(cls, name)
        self.assertIsNotNone(widget, f"missing widget {name!r}")
        assert widget is not None
        return widget

    def click(self, name: str) -> None:
        from PySide6.QtWidgets import QPushButton

        self.grab(QPushButton, name).click()

    def drag_done(self) -> None:
        """Let queued cross-thread signals land on the GUI thread."""
        self.window._pool.waitForDone(5000)
        self.app.processEvents()


class MainWindowTabTests(MainWindowTestCase):
    def test_four_named_tabs_in_order(self) -> None:
        tabs = self.grab(gui.QTabWidget, "tab_widget")
        self.assertEqual(tabs.count(), 4)
        names = [tabs.widget(index).objectName() for index in range(tabs.count())]
        self.assertEqual(names, ["tab_diff", "tab_presets", "tab_github", "tab_account"])

    def test_tray_only_when_system_tray_available(self) -> None:
        if gui.QSystemTrayIcon.isSystemTrayAvailable():
            self.assertIsInstance(self.window.tray_icon, gui.QSystemTrayIcon)
        else:
            self.assertIsNone(self.window.tray_icon)

    def test_startup_refreshes_status_and_diff(self) -> None:
        self.assertGreaterEqual(self.executor.count("status"), 1)
        self.assertGreaterEqual(self.executor.count("diff"), 1)

    def test_status_populates_widgets(self) -> None:
        from PySide6.QtWidgets import QCheckBox, QComboBox, QLabel, QLineEdit

        self.assertEqual(
            self.grab(QLabel, "baseline_value_label").text(), "golden"
        )
        self.assertTrue(self.grab(QCheckBox, "auto_reset_check").isChecked())
        combo = self.grab(QComboBox, "preset_combo")
        self.assertEqual(combo.count(), 2)
        self.assertEqual(combo.currentText(), "dev-work")
        username = self.grab(QLineEdit, "gh_username_edit").text()
        self.assertEqual(username, "octocat")
        self.assertEqual(
            self.grab(QLineEdit, "blueprint_repo_edit").text(), "octocat/blueprint"
        )
        from PySide6.QtWidgets import QPlainTextEdit

        dots_text = self.grab(QPlainTextEdit, "dots_diff_view").toPlainText()
        self.assertIn("dev-work", dots_text)
        self.assertIn(".config/hypr/hyprland.conf", dots_text)

    def test_diff_populates_package_lists(self) -> None:
        from PySide6.QtWidgets import QListWidget

        temp = [
            self.grab(QListWidget, "temp_packages_list").item(index).text()
            for index in range(self.grab(QListWidget, "temp_packages_list").count())
        ]
        self.assertEqual(
            temp, ["naughty-app (pacman)", "zz-experiment (pacman)", "some-aur-helper (aur)"]
        )
        permanent = [
            self.grab(QListWidget, "permanent_packages_list").item(index).text()
            for index in range(self.grab(QListWidget, "permanent_packages_list").count())
        ]
        self.assertIn("base (pacman)", permanent)
        self.assertIn("visual-studio-code-bin (aur)", permanent)

    def test_github_table_populated(self) -> None:
        from PySide6.QtWidgets import QTableWidget

        table = self.grab(QTableWidget, "repos_table")
        self.click("refresh_repos_button")
        self.assertEqual(table.rowCount(), 2)
        self.assertEqual(table.item(0, 0).text(), "octocat/blueprint")
        self.assertEqual(table.item(0, 1).text(), "main")
        self.assertEqual(table.item(0, 2).text(), "1")
        self.assertEqual(table.item(0, 3).text(), "2")
        self.assertEqual(table.item(1, 1).text(), "trunk")  # default_branch fallback
        self.assertEqual(table.item(1, 3).text(), "-")  # open_prs None

    def test_account_warning_label_mentions_local_account_file(self) -> None:
        from PySide6.QtWidgets import QLabel

        text = self.grab(QLabel, "account_warning_label").text()
        self.assertIn("@persist/.state/account.yaml", text)


class MainWindowActionTests(MainWindowTestCase):
    def test_live_clean_uses_pkexec_pkg_clean(self) -> None:
        self.click("live_clean_button")
        argv = self.executor.last_argv("pkg", "clean")
        self.assertEqual(argv[0], "pkexec")
        self.assertEqual(subargv(argv), ["pkg", "clean"])

    def test_full_reset_uses_pkexec_and_now(self) -> None:
        self.click("full_reset_button")
        argv = self.executor.last_argv("reset")
        self.assertEqual(argv[0], "pkexec")
        self.assertEqual(subargv(argv), ["reset", "golden", "--now"])

    def test_live_reset_dots_needs_no_root(self) -> None:
        self.click("live_reset_dots_button")
        argv = self.executor.last_argv("dots", "reset")
        self.assertEqual(argv[0], "ephemeros-ctl")
        self.assertGreaterEqual(self.executor.count("status"), 2)  # refreshed after

    def test_auto_reset_toggle_schedules_reset(self) -> None:
        from PySide6.QtWidgets import QCheckBox

        check = self.grab(QCheckBox, "auto_reset_check")
        check.setChecked(False)  # toggled fires schedule-reset --auto off
        argv = self.executor.last_argv("schedule-reset")
        self.assertEqual(subargv(argv), ["schedule-reset", "--auto", "off"])
        self.assertEqual(argv[0], "pkexec")

    def test_hot_swap_applies_preset_without_reboot(self) -> None:
        from PySide6.QtWidgets import QComboBox

        combo = self.grab(QComboBox, "preset_combo")
        combo.setCurrentText("plain-hyprland")
        self.click("hot_swap_button")
        argv = self.executor.last_argv("dots", "apply")
        self.assertEqual(argv[0], "ephemeros-ctl")
        self.assertEqual(subargv(argv), ["dots", "apply", "--preset", "plain-hyprland"])

    def test_add_package_promotes_to_base_without_root(self) -> None:
        from PySide6.QtWidgets import QLineEdit

        self.grab(QLineEdit, "package_name_edit").setText("firefox")
        self.click("add_package_button")
        argv = self.executor.last_argv("pkg", "promote")
        self.assertEqual(argv[0], "ephemeros-ctl")
        self.assertEqual(
            subargv(argv),
            ["pkg", "promote", "firefox", "--kind", "pacman", "--target", "base"],
        )

    def test_add_path_uses_pkexec_persist_add(self) -> None:
        from PySide6.QtWidgets import QLineEdit

        self.grab(QLineEdit, "permanent_path_edit").setText("/data/vms")
        self.click("add_path_button")
        argv = self.executor.last_argv("persist", "add")
        self.assertEqual(argv[0], "pkexec")
        self.assertEqual(subargv(argv), ["persist", "add", "/data/vms"])

    def test_push_blueprint(self) -> None:
        self.click("push_blueprint_button")
        self.assertEqual(
            self.executor.last(), ["blueprint", "push", "-m", "gui: update blueprint"]
        )

    def test_clone_permanent_and_temporary(self) -> None:
        from PySide6.QtWidgets import QLineEdit

        self.grab(QLineEdit, "clone_repo_edit").setText("octocat/tool")
        self.click("clone_permanent_button")
        argv = self.executor.last_argv("github", "clone")
        self.assertEqual(argv[0], "ephemeros-ctl")
        self.assertEqual(subargv(argv), ["github", "clone", "octocat/tool", "--permanent"])
        self.click("clone_temporary_button")
        argv = self.executor.last_argv("github", "clone")
        self.assertEqual(subargv(argv), ["github", "clone", "octocat/tool", "--scratch"])

    def test_link_and_unlink_account(self) -> None:
        from PySide6.QtWidgets import QLineEdit

        fields = {
            "gh_username_edit": "octocat",
            "git_name_edit": "Octo Cat",
            "git_email_edit": "octocat@example.com",
            "blueprint_repo_edit": "octocat/blueprint",
        }
        for name, value in fields.items():
            self.grab(QLineEdit, name).setText(value)
        self.click("link_account_button")
        self.assertEqual(
            self.executor.last(),
            [
                "link-account",
                "--username",
                "octocat",
                "--name",
                "Octo Cat",
                "--email",
                "octocat@example.com",
                "--repo",
                "octocat/blueprint",
            ],
        )
        self.click("unlink_account_button")
        self.assertEqual(self.executor.last(), ["link-account", "--unlink"])

    def test_link_account_requires_all_fields(self) -> None:
        calls_before = len(self.executor.calls)
        self.click("link_account_button")
        self.assertEqual(len(self.executor.calls), calls_before)
        self.assertIn("MISSING_ARGUMENT", self.window.status_bar.currentMessage())

    def test_refresh_all_requeries(self) -> None:
        before = self.executor.count("status")
        self.click("refresh_all_button")
        self.assertEqual(self.executor.count("status"), before + 1)

    def test_error_envelope_reported_in_status_bar(self) -> None:
        self.executor.failures[("github", "repos")] = ("gh: not installed", "GITHUB_MISSING")
        self.click("refresh_repos_button")
        message = self.window.status_bar.currentMessage()
        self.assertIn("GITHUB_MISSING", message)
        self.assertIn("gh: not installed", message)


class MainWindowDesktopControlsTests(MainWindowTestCase):
    """T20 controls: variant switcher, session, SDDM themes, GRUB mode, tutorial."""

    def refresh_with(self, **extra: Any) -> None:
        status = dict(STATUS_DATA)
        status.update(extra)
        self.executor.responses[("status",)] = status
        self.window.refresh_all()

    def test_open_tutorial_button_opens_dialog(self) -> None:
        self.click("open_tutorial_button")
        dialog = self.grab(gui.TutorialDialog, "tutorial_dialog")
        self.assertIs(dialog, self.window._tutorial_dialog)
        self.assertGreaterEqual(dialog.tutorial_pages.count(), 4)
        self.assertFalse(dialog.tutorial_back_button.isEnabled())
        self.assertTrue(dialog.tutorial_next_button.isEnabled())
        self.assertFalse(dialog.dont_show_again_check.isChecked())

    def test_tutorial_button_reflects_persisted_disabled_state(self) -> None:
        self.refresh_with(tutorial={"disabled": True})
        self.assertTrue(self.window._tutorial_disabled)
        self.click("open_tutorial_button")
        dialog = self.grab(gui.TutorialDialog, "tutorial_dialog")
        self.assertTrue(dialog.dont_show_again_check.isChecked())
        self.assertTrue(dialog._initial_disabled)

    def test_tray_menu_offers_show_tutorial(self) -> None:
        texts = [action.text() for action in self.window._tray_menu().actions()]
        self.assertIn("Show Tutorial", texts)
        self.assertIn("Show / Hide", texts)
        self.assertIn("Quit", texts)

    def test_variant_combo_starts_at_preset_default(self) -> None:
        from PySide6.QtWidgets import QComboBox

        combo = self.grab(QComboBox, "variant_combo")
        self.assertEqual(combo.count(), 1)  # no presets on disk in the fixture
        self.assertEqual(combo.itemText(0), "(preset default)")
        self.assertEqual(combo.currentData(), "")

    def test_variant_combo_passes_variant_flag(self) -> None:
        from PySide6.QtWidgets import QComboBox

        preset_dir = self.config_dir / "presets" / "dev-work"
        preset_dir.mkdir(parents=True)
        (preset_dir / "preset.yaml").write_text(VARIANT_PRESET_YAML, encoding="utf-8")
        self.window.refresh_all()  # active preset is dev-work

        combo = self.grab(QComboBox, "variant_combo")
        texts = [combo.itemText(index) for index in range(combo.count())]
        self.assertEqual(texts, ["(preset default)", "caelestia", "lucid"])

        combo.setCurrentIndex(combo.findData("lucid"))
        self.click("hot_swap_button")
        argv = self.executor.last_argv("dots", "apply")
        self.assertEqual(argv[0], "ephemeros-ctl")
        self.assertEqual(
            subargv(argv), ["dots", "apply", "--preset", "dev-work", "--variant", "lucid"]
        )

    def test_preset_change_resets_variant_combo(self) -> None:
        from PySide6.QtWidgets import QComboBox

        preset_dir = self.config_dir / "presets" / "dev-work"
        preset_dir.mkdir(parents=True)
        (preset_dir / "preset.yaml").write_text(VARIANT_PRESET_YAML, encoding="utf-8")
        self.window.refresh_all()
        variant = self.grab(QComboBox, "variant_combo")
        variant.setCurrentIndex(variant.findData("caelestia"))
        self.grab(QComboBox, "preset_combo").setCurrentText("plain-hyprland")
        self.assertEqual(variant.count(), 1)  # plain-hyprland declares no variants here
        self.assertEqual(variant.currentData(), "")

    def test_session_switch_uses_pkexec(self) -> None:
        from PySide6.QtWidgets import QComboBox

        combo = self.grab(QComboBox, "session_combo")
        if combo.findData("hyprland") < 0:
            combo.addItem("hyprland (wayland)", "hyprland")
        combo.setCurrentIndex(combo.findData("hyprland"))
        self.click("switch_session_button")
        argv = self.executor.last_argv("session", "switch")
        self.assertEqual(argv[0], "pkexec")
        # active preset from status is appended
        self.assertEqual(
            subargv(argv), ["session", "switch", "hyprland", "--preset", "dev-work"]
        )

    def test_apply_sddm_switches_theme_without_installing(self) -> None:
        from PySide6.QtWidgets import QComboBox

        combo = self.grab(QComboBox, "sddm_theme_combo")
        self.assertEqual(
            [combo.itemText(i) for i in range(combo.count())],
            ["astronaut", "qylock", "silent"],
        )
        combo.setCurrentIndex(combo.findData("qylock"))
        self.click("apply_sddm_button")
        argv = self.executor.last_argv("sddm", "switch")
        self.assertEqual(argv[0], "pkexec")
        self.assertEqual(subargv(argv), ["sddm", "switch", "qylock"])
        self.assertEqual(self.executor.count("sddm", "install"), 0)

    def test_apply_sddm_installs_missing_theme_first(self) -> None:
        from PySide6.QtWidgets import QComboBox

        self.refresh_with(
            sddm={
                "themes": [
                    {"name": "astronaut", "installed": False},
                    {"name": "qylock", "installed": True},
                ]
            },
            themes={"grub_mode": "preset-sync", "sddm_theme": "astronaut"},
        )
        combo = self.grab(QComboBox, "sddm_theme_combo")
        self.assertEqual(combo.currentData(), "astronaut")
        self.click("apply_sddm_button")
        theme_calls = [
            call[:2]
            for call in self.executor.subcalls()
            if call[:2] in (["sddm", "install"], ["sddm", "switch"])
        ]
        self.assertEqual(theme_calls, [["sddm", "install"], ["sddm", "switch"]])
        install_argv = self.executor.last_argv("sddm", "install")
        switch_argv = self.executor.last_argv("sddm", "switch")
        self.assertEqual(subargv(install_argv), ["sddm", "install", "astronaut"])
        self.assertEqual(subargv(switch_argv), ["sddm", "switch", "astronaut"])
        self.assertEqual(install_argv[0], "pkexec")
        self.assertEqual(switch_argv[0], "pkexec")

    def test_apply_grub_mode_uses_pkexec_bootloader_theme(self) -> None:
        from PySide6.QtWidgets import QComboBox

        combo = self.grab(QComboBox, "grub_mode_combo")
        self.assertEqual(
            [combo.itemText(i) for i in range(combo.count())],
            ["preset-sync", "unified"],
        )
        combo.setCurrentIndex(combo.findData("unified"))
        self.click("apply_grub_theme_button")
        argv = self.executor.last_argv("bootloader", "theme")
        self.assertEqual(argv[0], "pkexec")
        self.assertEqual(subargv(argv), ["bootloader", "theme", "--mode", "unified"])

    def test_status_populates_session_grub_and_sddm_widgets(self) -> None:
        from PySide6.QtWidgets import QComboBox

        self.refresh_with(
            tutorial={"disabled": True},
            session={"active": "hyprland"},
            themes={"grub_mode": "unified", "sddm_theme": "qylock"},
        )
        self.assertEqual(self.grab(QComboBox, "session_combo").currentData(), "hyprland")
        self.assertEqual(self.grab(QComboBox, "grub_mode_combo").currentData(), "unified")
        self.assertEqual(
            self.grab(QComboBox, "sddm_theme_combo").currentData(), "qylock"
        )

    def test_startup_without_tutorial_keys_degrades_gracefully(self) -> None:
        # STATUS_DATA fixture omits tutorial/session/themes keys entirely.
        self.assertEqual(self.executor.count("tutorial"), 0)
        self.assertEqual(self.executor.count("sddm"), 0)
        self.assertEqual(self.executor.count("session"), 0)
        self.assertEqual(self.executor.count("bootloader"), 0)
        self.assertFalse(self.window._tutorial_disabled)


class MainWindowThreadedTests(MainWindowTestCase):
    synchronous = False

    def test_background_refresh_populates_widgets(self) -> None:
        self.drag_done()
        from PySide6.QtWidgets import QLabel

        self.assertEqual(self.grab(QLabel, "baseline_value_label").text(), "golden")

    def test_background_action_does_not_raise(self) -> None:
        self.click("live_clean_button")
        self.drag_done()
        self.assertGreaterEqual(self.executor.count("pkg", "clean"), 1)


class MainWindowLifecycleTests(MainWindowTestCase):
    def test_quit_shuts_pool_down(self) -> None:
        self.window.show()
        self.window.quit()
        self.assertTrue(self.window._pool.waitForDone(10))
        self.assertFalse(self.window.isVisible())


# --------------------------------------------------------------------------
# TutorialDialog
# --------------------------------------------------------------------------


class TutorialDialogTests(unittest.TestCase):
    def setUp(self) -> None:
        self.app = gui.QApplication.instance() or gui.QApplication([])
        self._euid = mock.patch.object(gui.os, "geteuid", return_value=1000)
        self._euid.start()
        self.addCleanup(self._euid.stop)
        self.executor = FakeExecutor()
        self.bridge = gui.CliBridge(executor=self.executor)

    def make_dialog(self, **kwargs: Any) -> gui.TutorialDialog:
        dialog = gui.TutorialDialog(self.bridge, synchronous=True, **kwargs)
        self.addCleanup(dialog.close)
        return dialog

    def test_dialog_contract(self) -> None:
        dialog = self.make_dialog()
        self.assertEqual(dialog.objectName(), "tutorial_dialog")
        self.assertEqual(dialog.tutorial_pages.objectName(), "tutorial_pages")
        self.assertGreaterEqual(dialog.tutorial_pages.count(), 4)
        self.assertFalse(dialog.dont_show_again_check.isChecked())

    def test_page_content_mentions_core_concepts(self) -> None:
        dialog = self.make_dialog()
        texts = []
        for index in range(dialog.tutorial_pages.count()):
            page = dialog.tutorial_pages.widget(index)
            for label in page.findChildren(gui.QLabel):
                texts.append(label.text())
        blob = " ".join(texts)
        for token in (
            "@golden-root",
            "@persist",
            "casual",
            "focus-niri",
            "preset-sync",
            "unified",
            "astronaut",
            "qylock",
            "silent",
            "ephemeros-ctl",
        ):
            self.assertIn(token, blob)

    def test_next_and_back_navigate_pages(self) -> None:
        dialog = self.make_dialog()
        self.assertEqual(dialog.tutorial_pages.currentIndex(), 0)
        self.assertFalse(dialog.tutorial_back_button.isEnabled())
        dialog.tutorial_next_button.click()
        self.assertEqual(dialog.tutorial_pages.currentIndex(), 1)
        self.assertTrue(dialog.tutorial_back_button.isEnabled())
        for _ in range(dialog.tutorial_pages.count()):
            dialog.tutorial_next_button.click()
        self.assertEqual(
            dialog.tutorial_pages.currentIndex(), dialog.tutorial_pages.count() - 1
        )
        self.assertFalse(dialog.tutorial_next_button.isEnabled())
        dialog.tutorial_back_button.click()
        self.assertEqual(dialog.tutorial_pages.currentIndex(), 2)

    def test_dont_show_again_finishes_with_pkexec_tutorial_disable(self) -> None:
        dialog = self.make_dialog()
        dialog.dont_show_again_check.setChecked(True)
        dialog.tutorial_finish_button.click()
        argv = self.executor.last_argv("tutorial", "disable")
        self.assertEqual(argv[0], "pkexec")
        self.assertEqual(subargv(argv), ["tutorial", "disable"])
        self.assertEqual(self.executor.count("tutorial", "enable"), 0)
        self.assertEqual(
            dialog.result(), gui.QDialog.DialogCode.Accepted
        )
        self.assertFalse(dialog.isVisible())

    def test_leaving_unchecked_runs_no_tutorial_command(self) -> None:
        dialog = self.make_dialog()
        dialog.tutorial_finish_button.click()
        self.assertEqual(self.executor.count("tutorial"), 0)
        self.assertEqual(dialog.result(), gui.QDialog.DialogCode.Accepted)

    def test_unchecking_when_initially_disabled_re_enables(self) -> None:
        dialog = self.make_dialog(initial_disabled=True)
        self.assertTrue(dialog.dont_show_again_check.isChecked())
        dialog.dont_show_again_check.setChecked(False)
        dialog.tutorial_finish_button.click()
        argv = self.executor.last_argv("tutorial", "enable")
        self.assertEqual(argv[0], "pkexec")
        self.assertEqual(subargv(argv), ["tutorial", "enable"])
        self.assertEqual(self.executor.count("tutorial", "disable"), 0)

    def test_threaded_finish_still_dispatches_disable(self) -> None:
        dialog = gui.TutorialDialog(self.bridge, synchronous=False)
        self.addCleanup(dialog.close)
        dialog.dont_show_again_check.setChecked(True)
        dialog.tutorial_finish_button.click()
        dialog._pool.waitForDone(5000)
        self.app.processEvents()
        argv = self.executor.last_argv("tutorial", "disable")
        self.assertEqual(argv[0], "pkexec")
        self.assertEqual(subargv(argv), ["tutorial", "disable"])


# --------------------------------------------------------------------------
# entrypoint
# --------------------------------------------------------------------------


class MainEntrypointTests(unittest.TestCase):
    def _run_main(self, argv: list[str]) -> Any:
        with mock.patch.object(gui, "QApplication") as app_cls, mock.patch.object(
            gui, "MainWindow"
        ) as window_cls:
            app_cls.instance.return_value = None
            app_cls.return_value.exec.return_value = 0
            window = window_cls.return_value
            window.tray_icon = None
            code = gui.main(argv)
        self.assertEqual(code, 0)
        return window_cls, window

    def test_normal_start_shows_window(self) -> None:
        window_cls, window = self._run_main([])
        window.show.assert_called_once()
        window.hide.assert_not_called()
        window.showMinimized.assert_not_called()

    def test_minimized_with_tray_stays_hidden(self) -> None:
        with mock.patch.object(gui, "QApplication") as app_cls, mock.patch.object(
            gui, "MainWindow"
        ) as window_cls:
            app_cls.instance.return_value = None
            app_cls.return_value.exec.return_value = 0
            window = window_cls.return_value
            window.tray_icon = object()
            self.assertEqual(gui.main(["--minimized"]), 0)
        window.show.assert_not_called()
        window.showMinimized.assert_not_called()

    def test_minimized_without_tray_starts_minimized(self) -> None:
        window_cls, window = self._run_main(["--minimized"])
        window.showMinimized.assert_called_once()
        window.show.assert_not_called()

    def test_tray_flag_hides_main_window(self) -> None:
        window_cls, window = self._run_main(["--tray"])
        window.hide.assert_called_once()

    def test_path_flags_reach_the_bridge(self) -> None:
        window_cls, _ = self._run_main(
            ["--config-dir", "/tmp/ui-cfg", "--persist-dir", "/tmp/ui-persist"]
        )
        bridge = window_cls.call_args.args[0]
        self.assertIsInstance(bridge, gui.CliBridge)
        self.assertEqual(str(bridge.config_dir), "/tmp/ui-cfg")
        self.assertEqual(str(bridge.persist_dir), "/tmp/ui-persist")
        self.assertIsNone(bridge.top_mount)


class MainTutorialEntrypointTests(unittest.TestCase):
    """``--tutorial`` / ``--tutorial-autostart`` gating in ``gui.main``."""

    def _run(
        self,
        argv: list[str],
        *,
        status: dict[str, Any] | None = None,
        error: Exception | None = None,
    ):
        with mock.patch.object(gui, "QApplication") as app_cls, mock.patch.object(
            gui, "MainWindow"
        ) as window_cls, mock.patch.object(
            gui, "TutorialDialog"
        ) as dialog_cls, mock.patch.object(gui, "CliBridge") as bridge_cls:
            app_cls.instance.return_value = None
            app_cls.return_value.exec.return_value = 0
            window_cls.return_value.tray_icon = None
            bridge = bridge_cls.return_value
            if error is not None:
                bridge.invoke.side_effect = error
            else:
                bridge.invoke.return_value = status if status is not None else {}
            handled: list = []
            code = gui.main(argv, tutorial_handler=handled.append)
        self.calls = {
            "app_exec": app_cls.return_value.exec.call_count,
            "window": window_cls.call_count,
            "dialog": dialog_cls.call_count,
            "dialog_instance": dialog_cls.return_value,
            "dialog_kwargs": (
                dialog_cls.call_args.kwargs if dialog_cls.call_count else {}
            ),
            "bridge_subargs": [
                call.args[0] for call in bridge.invoke.call_args_list
            ],
            "handled": handled,
            "window_instance": window_cls.return_value,
        }
        return code

    def test_tutorial_flag_opens_dialog_even_when_disabled(self) -> None:
        code = self._run(["--tutorial"], status={"disabled": True})
        self.assertEqual(code, 0)
        self.assertEqual(self.calls["bridge_subargs"], [["tutorial", "status"]])
        self.assertEqual(self.calls["window"], 1)
        self.assertEqual(self.calls["dialog"], 1)
        self.assertTrue(self.calls["dialog_kwargs"].get("initial_disabled"))
        self.assertIs(
            self.calls["dialog_kwargs"].get("parent"), self.calls["window_instance"]
        )
        self.assertEqual(self.calls["handled"], [self.calls["dialog_instance"]])
        self.assertEqual(self.calls["app_exec"], 1)

    def test_tutorial_autostart_skips_everything_when_disabled(self) -> None:
        code = self._run(["--tutorial-autostart"], status={"disabled": True})
        self.assertEqual(code, 0)
        self.assertEqual(self.calls["window"], 0)
        self.assertEqual(self.calls["dialog"], 0)
        self.assertEqual(self.calls["app_exec"], 0)
        self.assertEqual(self.calls["handled"], [])
        self.assertEqual(self.calls["bridge_subargs"], [["tutorial", "status"]])

    def test_tutorial_autostart_opens_dialog_when_enabled(self) -> None:
        code = self._run(["--tutorial-autostart"], status={"disabled": False})
        self.assertEqual(code, 0)
        self.assertEqual(self.calls["window"], 1)
        self.assertEqual(self.calls["dialog"], 1)
        self.assertFalse(self.calls["dialog_kwargs"].get("initial_disabled"))
        self.assertEqual(len(self.calls["handled"]), 1)
        self.assertEqual(self.calls["app_exec"], 1)

    def test_broken_tutorial_status_still_onboards(self) -> None:
        code = self._run(
            ["--tutorial-autostart"],
            error=EphemerosError("no ephemeros-ctl", code="EXECUTION_FAILED"),
        )
        self.assertEqual(code, 0)
        self.assertEqual(self.calls["dialog"], 1)
        self.assertFalse(self.calls["dialog_kwargs"].get("initial_disabled"))
        self.assertEqual(self.calls["handled"], [self.calls["dialog_instance"]])

    def test_no_tutorial_flags_never_query_status_gate(self) -> None:
        code = self._run([])
        self.assertEqual(code, 0)
        self.assertEqual(self.calls["bridge_subargs"], [])
        self.assertEqual(self.calls["dialog"], 0)
        self.assertEqual(self.calls["window"], 1)

    def test_arg_parser_tutorial_flags(self) -> None:
        parser = gui.build_arg_parser()
        defaults = parser.parse_args([])
        self.assertFalse(defaults.tutorial)
        self.assertFalse(defaults.tutorial_autostart)
        args = parser.parse_args(["--tutorial", "--tutorial-autostart"])
        self.assertTrue(args.tutorial)
        self.assertTrue(args.tutorial_autostart)
        helps = {
            action.dest: action.help
            for action in parser._actions
            if getattr(action, "help", None)
        }
        self.assertEqual(helps["tutorial"], "open the interactive welcome tutorial")
        self.assertEqual(
            helps["tutorial_autostart"],
            "open the welcome tutorial unless disabled in @persist",
        )


# --------------------------------------------------------------------------
# desktop entry
# --------------------------------------------------------------------------


class DesktopEntryTests(unittest.TestCase):
    def setUp(self) -> None:
        self.assertTrue(DESKTOP_FILE.is_file(), f"missing {DESKTOP_FILE}")
        self.text = DESKTOP_FILE.read_text(encoding="utf-8")
        parser = configparser.ConfigParser(interpolation=None, strict=True)
        parser.optionxform = str
        parser.read_string(self.text)
        self.entry = parser["Desktop Entry"]

    def test_required_keys(self) -> None:
        self.assertTrue(self.text.startswith("[Desktop Entry]"))
        self.assertEqual(self.entry["Type"], "Application")
        self.assertEqual(self.entry["Name"], "Arch Ephemeros Control Center")
        self.assertEqual(self.entry["Exec"], "/usr/local/bin/ephemeros-ui")
        self.assertEqual(self.entry["Categories"], "System;Settings;")
        self.assertEqual(self.entry["Terminal"], "false")

    def test_no_run_command_in_exec(self) -> None:
        for token in ("sh -c", "pkexec", "python"):
            self.assertNotIn(token, self.entry["Exec"])

    @unittest.skipUnless(shutil.which("desktop-file-validate"), "needs desktop-file-validate")
    def test_validates_with_xdg_tooling(self) -> None:
        result = subprocess.run(
            ["desktop-file-validate", str(DESKTOP_FILE)],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)


if __name__ == "__main__":
    unittest.main()

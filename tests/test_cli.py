"""Tests for the ``ephemeros-ctl`` entrypoint and its strict ``--json`` envelope."""

from __future__ import annotations

import contextlib
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any, Mapping, Sequence
from unittest import mock

from ephemeros import cli
from ephemeros.github_sync import LOCAL_REPO_FIELDS
from ephemeros.packages import UpdateResult
from ephemeros.runner import CommandError, CommandResult

BASE_YAML = """version: 1
username: arch
hostname: ephemeros
bootloader: systemd-boot
auto_reset: false
packages:
  pacman:
  - base
  - git
  aur: []
  flatpak: []
protected_packages:
- vim
permanent_paths: []
default_preset: plain-hyprland
"""

DEV_WORK_YAML = """version: 1
name: dev-work
description: development workstation preset
packages:
  pacman:
  - ripgrep
  aur:
  - yay
  flatpak: []
dot_packages:
- git
services: []
"""

PLAIN_HYPRLAND_YAML = """version: 1
name: plain-hyprland
description: minimal hyprland preset
packages:
  pacman: []
  aur: []
  flatpak:
  - org.gimp.GIMP
dot_packages:
- hypr
services: []
"""

PACMAN_NATIVE = "base\ngit\nvim\nhtop\n"
PACMAN_FOREIGN = "yay\ntrizen\n"
FLATPAK_APPS = "org.gimp.GIMP\norg.mozilla.firefox\n"
SUBVOL_LIST = """ID 256 gen 12 top level 5 path @golden-root
ID 257 gen 12 top level 5 path @golden-home
ID 258 gen 12 top level 5 path @presets/dev-work-root
ID 259 gen 12 top level 5 path @presets/dev-work-home
ID 260 gen 12 top level 5 path @persist
"""

GIT_STATUS_V2 = """# branch.oid 1234567890abcdef
# branch.head main
# branch.ab +1 -2
? dirty-file
"""


class ScriptedRunner:
    """Records argv and answers from a canned ``argv -> (rc, out, err)`` table."""

    def __init__(self, scripts: Mapping[str, tuple[int, str, str]] | None = None) -> None:
        self.scripts = dict(scripts or {})
        self.history: list[tuple[str, ...]] = []

    def run(
        self,
        argv: Sequence[str],
        *,
        cwd: Path | None = None,
        env: Mapping[str, str] | None = None,
        check: bool = True,
        input_text: str | None = None,
    ) -> CommandResult:
        command = tuple(str(part) for part in argv)
        self.history.append(command)
        code, stdout, stderr = self.scripts.get(" ".join(command), (0, "", ""))
        result = CommandResult(command, code, stdout, stderr)
        if check and code != 0:
            raise CommandError(result)
        return result

    def commands(self) -> list[str]:
        return [" ".join(item) for item in self.history]

    def ran(self, needle: str) -> bool:
        return any(needle == command for command in self.commands())


class CliTestCase(unittest.TestCase):
    """Shared blueprint / persist / home fixture."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name).resolve()
        self.addCleanup(self._tmp.cleanup)

        self.persist = self.tmp / "persist"
        self.blueprint = self.persist / "blueprint"
        self.home = self.tmp / "home" / "arch"
        self.state = self.tmp / "state"
        self.top = self.tmp / "top"
        self.boot = self.tmp / "boot"
        for directory in (self.persist / ".state", self.home, self.state, self.top, self.boot):
            directory.mkdir(parents=True, exist_ok=True)

        self.write(self.blueprint / "base.yaml", BASE_YAML)
        self.write(self.blueprint / "presets" / "dev-work" / "preset.yaml", DEV_WORK_YAML)
        self.write(self.blueprint / "presets" / "plain-hyprland" / "preset.yaml", PLAIN_HYPRLAND_YAML)
        self.write(
            self.blueprint
            / "presets"
            / "plain-hyprland"
            / "dots"
            / "hypr"
            / ".config"
            / "hypr"
            / "hyprland.conf",
            "input workspace 1, output DP-1\n",
        )
        self.write(
            self.blueprint
            / "presets"
            / "dev-work"
            / "dots"
            / "git"
            / ".gitconfig",
            "[user]\n    name = arch\n",
        )
        self.write(
            self.blueprint / "projects.yaml",
            "version: 1\npermanent_paths: []\nprojects:\n"
            "- name: arch-ephemeros\n  repo: me/arch-ephemeros\n  path: /persist/projects/arch-ephemeros\n",
        )

        self.runner = ScriptedRunner(
            {
                "pacman -Qqe": (0, PACMAN_NATIVE, ""),
                "pacman -Qqm": (0, PACMAN_FOREIGN, ""),
                "flatpak list --app --columns=application": (0, FLATPAK_APPS, ""),
                f"btrfs subvolume list {self.top}": (0, SUBVOL_LIST, ""),
            }
        )
        self._patcher = mock.patch.object(cli, "build_runner", lambda dry_run: self.runner)
        self._patcher.start()
        self.addCleanup(self._patcher.stop)

    # -- helpers ----------------------------------------------------------

    def write(self, path: Path, text: str) -> Path:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
        return path

    def common_flags(self) -> list[str]:
        return [
            "--config-dir",
            str(self.blueprint),
            "--persist-dir",
            str(self.persist),
            "--top-mount",
            str(self.top),
            "--boot-dir",
            str(self.boot),
            "--home-dir",
            str(self.home),
            "--state-dir",
            str(self.state),
        ]

    def cli(self, *argv: str, expect: int = 0) -> dict[str, Any]:
        """Run ``main`` with ``--json`` appended and return the parsed envelope."""

        stream = io.StringIO()
        with contextlib.redirect_stdout(stream):
            code = cli.main(list(argv))
        text = stream.getvalue()
        self.assertEqual(code, expect, f"exit {code} for {argv}: {text!r}")
        self.assertTrue(text.endswith("\n"), f"envelope must end with a newline: {text!r}")
        lines = text.strip().splitlines()
        self.assertEqual(len(lines), 1, f"stdout must be one JSON line, got {text!r}")
        payload = json.loads(lines[0])
        self.assertIsInstance(payload, dict)
        self.assertIn("ok", payload)
        self.assertIn("command", payload)
        return payload

    def cli_plain(self, *argv: str) -> tuple[int, str]:
        stream = io.StringIO()
        with contextlib.redirect_stdout(stream):
            code = cli.main(list(argv))
        return code, stream.getvalue()

    def envelope(self, *argv: str, expect: int = 0, flags: Sequence[str] | None = None) -> dict[str, Any]:
        payload = self.cli("--json", *(flags if flags is not None else self.common_flags()), *argv, expect=expect)
        return payload

    def data(self, *argv: str, expect: int = 0, flags: Sequence[str] | None = None) -> dict[str, Any]:
        return self.envelope(*argv, expect=expect, flags=flags)["data"]

    # -- tests ------------------------------------------------------------

    def test_json_flag_works_before_and_after_subcommand(self) -> None:
        before = self.cli("--json", *self.common_flags(), "status")
        after = self.cli(*self.common_flags(), "status", "--json")
        self.assertEqual(before, after)
        self.assertTrue(before["ok"])
        self.assertEqual(before["command"], "status")
        self.assertEqual(after["command"], "status")

    def test_nested_subcommand_accepts_json_after_group_and_leaf(self) -> None:
        first = self.cli("--json", *self.common_flags(), "persist", "list")
        second = self.cli(*self.common_flags(), "persist", "--json", "list")
        third = self.cli(*self.common_flags(), "persist", "list", "--json")
        self.assertEqual(first, second)
        self.assertEqual(second, third)
        self.assertEqual(first["command"], "persist list")

    def test_status_reports_volumes_dots_account_and_blueprint(self) -> None:
        self.data("link-account", "--username", "octo", "--name", "Octo", "--email",
                  "octo@example.com", "--repo", "octo/blueprint", "--no-verify")
        data = self.data("status")

        self.assertEqual(data["btrfs"]["active_baseline"], "golden")
        self.assertEqual(data["btrfs"]["presets"], ["dev-work"])
        self.assertIn("@persist", data["btrfs"]["subvolumes"])
        self.assertFalse(data["btrfs"]["auto_reset"])
        self.assertIsNone(data["dots"]["active_preset"])
        self.assertEqual(data["account"]["github_username"], "octo")
        self.assertEqual(data["account"]["blueprint_repo"], "octo/blueprint")
        self.assertEqual(Path(data["blueprint_path"]), self.blueprint)
        self.assertFalse(data["dry_run"])

    def test_status_never_leaks_credentials(self) -> None:
        account = self.persist / ".state" / "account.yaml"
        account.write_text(
            "github_username: octo\ngit_name: Octo\ngit_email: octo@example.com\n"
            "blueprint_repo: octo/blueprint\ndefault_branch: main\nlinked_at: '2026-01-01T00:00:00Z'\n"
            "auth_mode: gh-cli\ntoken: ghp_" + "A" * 24 + "\n",
            encoding="utf-8",
        )
        rendered = json.dumps(self.data("status"))
        self.assertIn("octo", rendered)
        self.assertNotIn("ghp_", rendered)
        self.assertNotIn("token", rendered)
        self.assertNotIn("git_email", rendered)

    def test_diff_combines_packages_dots_and_permanent_paths(self) -> None:
        self.data("persist", "add", "/home/arch/secrets-vault")
        data = self.data("diff", "--preset", "dev-work")

        self.assertEqual(data["preset"], "dev-work")
        self.assertEqual(data["packages"]["extra_pacman"], ["htop", "vim"])
        self.assertEqual(data["packages"]["missing_pacman"], ["ripgrep"])
        self.assertEqual(data["packages"]["missing_aur"], [])
        self.assertEqual(data["packages"]["extra_aur"], ["trizen"])
        self.assertEqual(data["packages"]["extra_flatpak"], ["org.gimp.GIMP", "org.mozilla.firefox"])
        self.assertEqual(data["packages"]["missing_flatpak"], [])
        self.assertEqual(data["permanent_paths"], ["/home/arch/secrets-vault"])
        self.assertIn("active_preset", data["dots"])
        self.assertEqual(data["declared_permanent_paths"], [])

    def test_diff_reports_missing_base_config(self) -> None:
        (self.blueprint / "base.yaml").unlink()
        payload = self.envelope("diff", expect=1)
        self.assertFalse(payload["ok"])
        self.assertEqual(payload["code"], "CONFIG_VALIDATION_ERROR")
        self.assertEqual(payload["command"], "diff")

    def test_reset_on_reboot_schedules_handshake(self) -> None:
        data = self.data("reset", "golden")
        self.assertEqual(data["mode"], "on-reboot")
        self.assertEqual(data["target"], "golden")
        self.assertEqual((self.persist / ".state" / "reset_target").read_text().strip(), "golden")
        self.assertFalse(any("systemctl" in command for command in self.runner.commands()))

    def test_reset_plain_is_a_preset_alias(self) -> None:
        data = self.data("reset", "plain")
        self.assertEqual(data["target"], "preset:plain")
        self.assertEqual((self.persist / ".state" / "reset_target").read_text().strip(), "preset:plain")

    def test_reset_now_rebuilds_live_and_reboots(self) -> None:
        for name in ("@golden-root", "@golden-home", "@live-root", "@live-home"):
            (self.top / name).mkdir()
        data = self.data("reset", "golden", "--now")
        self.assertEqual(data["mode"], "live")
        self.assertEqual(Path(data["live_root"]), self.top / "@live-root")
        self.assertEqual(data["active_baseline"], "golden")
        self.assertTrue(self.runner.ran("systemctl reboot"))
        self.assertTrue(self.runner.ran("btrfs subvolume snapshot " + str(self.top / "@golden-root") + " " + str(self.top / "@live-root")))
        self.assertFalse((self.persist / ".state" / "reset_target").exists())

    def test_reset_now_kexec(self) -> None:
        for name in ("@golden-root", "@golden-home"):
            (self.top / name).mkdir()
        self.data("reset", "golden", "--now", "--kexec")
        self.assertTrue(self.runner.ran("systemctl kexec"))
        self.assertFalse(self.runner.ran("systemctl reboot"))

    def test_reset_keep_clears_pending_handshake(self) -> None:
        schedule = self.write(self.persist / ".state" / "reset_target", "golden\n")
        data = self.data("reset", "keep")
        self.assertEqual(data["mode"], "keep")
        self.assertTrue(data["cleared"])
        self.assertFalse(schedule.exists())

    def test_reset_rejects_invalid_target(self) -> None:
        payload = self.envelope("reset", "Golden AI", expect=1)
        self.assertFalse(payload["ok"])
        self.assertEqual(payload["code"], "INVALID_PRESET_NAME")
        self.assertEqual(payload["command"], "reset")

    def test_schedule_reset_auto_clear_and_if_auto(self) -> None:
        auto_file = self.persist / ".state" / "auto_reset"

        data = self.data("schedule-reset", "--auto", "on")
        self.assertTrue(data["auto_reset"])
        self.assertEqual(auto_file.read_text().strip(), "1")

        data = self.data("schedule-reset", "--auto", "off")
        self.assertFalse(data["auto_reset"])
        self.assertEqual(auto_file.read_text().strip(), "0")

        self.data("schedule-reset", "preset:dev-work")
        self.assertEqual((self.persist / ".state" / "reset_target").read_text().strip(), "preset:dev-work")
        data = self.data("schedule-reset", "--clear")
        self.assertTrue(data["cleared"])
        self.assertFalse((self.persist / ".state" / "reset_target").exists())

        auto_file.write_text("1\n", encoding="utf-8")
        self.write(self.persist / ".state" / "default_reset_target", "preset:plain-hyprland\n")
        data = self.data("schedule-reset", "--if-auto")
        self.assertEqual(data["scheduled"], "preset:plain-hyprland")
        self.assertEqual(data["auto_reset"], True)
        self.assertEqual((self.persist / ".state" / "reset_target").read_text().strip(), "preset:plain-hyprland")

        self.write(self.persist / ".state" / "reset_target", "unused\n")
        auto_file.write_text("0\n", encoding="utf-8")
        data = self.data("schedule-reset", "--if-auto")
        self.assertIsNone(data["scheduled"])
        self.assertIn("skipped", data)

        auto_file.write_text("1\n", encoding="utf-8")
        (self.persist / ".state" / "default_reset_target").unlink()
        (self.persist / ".state" / "reset_target").unlink()
        data = self.data("schedule-reset", "--if-auto")
        self.assertEqual(data["scheduled"], "golden")

    def test_schedule_reset_without_target_reports_pending(self) -> None:
        self.write(self.persist / ".state" / "reset_target", "preset:dev-work\n")
        data = self.data("schedule-reset")
        self.assertEqual(data["pending"], "preset:dev-work")
        self.assertFalse(data["cleared"])

    def test_reset_now_falls_back_to_schedule_when_top_not_mounted(self) -> None:
        flags = self.common_flags()
        flags[flags.index("--top-mount") + 1] = str(self.tmp / "unmounted-top")
        data = self.data("reset", "preset:dev-work", "--now", flags=flags)
        self.assertEqual(data["mode"], "reboot")
        self.assertEqual(data["target"], "preset:dev-work")
        self.assertEqual(
            (self.persist / ".state" / "reset_target").read_text().strip(), "preset:dev-work"
        )
        self.assertTrue(self.runner.ran("systemctl reboot"))
        self.assertFalse(any(command.startswith("btrfs subvolume snapshot") for command in self.runner.commands()))

    def test_reset_now_dry_run_refuses_missing_baseline(self) -> None:
        payload = self.envelope("reset", "golden", "--now", expect=1)
        self.assertEqual(payload["code"], "SUBVOLUME_NOT_FOUND")
        self.assertIn("@golden-root", payload["error"])
        self.assertFalse((self.persist / ".state" / "reset_target").exists())

    def test_reset_requires_a_target(self) -> None:
        payload = self.cli("--json", *self.common_flags(), "reset", expect=2)
        self.assertEqual(payload["code"], "INVALID_ARGUMENTS")
        self.assertEqual(payload["command"], "reset")

    def test_reset_rejects_conflicting_now_and_on_reboot(self) -> None:
        payload = self.cli("--json", *self.common_flags(), "reset", "golden", "--now", "--on-reboot", expect=2)
        self.assertEqual(payload["code"], "INVALID_ARGUMENTS")

    def test_schedule_reset_auto_rejects_unknown_value(self) -> None:
        payload = self.envelope("schedule-reset", "--auto", "sometimes", expect=2)
        self.assertEqual(payload["code"], "INVALID_ARGUMENTS")
        self.assertEqual(payload["command"], "schedule-reset")

    def test_rollback_golden_swaps_previous_pair(self) -> None:
        golden = self.write(self.top / "@golden-root" / "marker", "new\n")
        self.write(self.top / "@golden-root.prev" / "marker", "old\n")
        data = self.data("rollback-golden")
        self.assertTrue(data["rolled_back"])
        self.assertEqual((golden.parent / "marker").read_text(), "old\n")

    def test_rollback_golden_without_backup_fails(self) -> None:
        payload = self.envelope("rollback-golden", expect=1)
        self.assertFalse(payload["ok"])
        self.assertEqual(payload["code"], "SUBVOLUME_NOT_FOUND")

    def test_bootloader_sync_writes_entries(self) -> None:
        data = self.data("bootloader", "sync", "--type", "systemd-boot", "--root-uuid", "abcd-1234")
        entries = self.boot / "loader" / "entries"
        names = sorted(path.name for path in entries.iterdir())
        self.assertEqual(
            names,
            [
                "ephemeros-live.conf",
                "ephemeros-preset-dev-work.conf",
                "ephemeros-preset-plain-hyprland.conf",
                "ephemeros-reset-golden.conf",
            ],
        )
        self.assertEqual([Path(name).parent for name in data["entries"]][0], entries)
        self.assertIn("root=UUID=abcd-1234", (entries / "ephemeros-live.conf").read_text())
        self.assertEqual(data["presets"], ["dev-work", "plain-hyprland"])

    def test_bootloader_sync_auto_detects_and_limine_block(self) -> None:
        self.write(self.boot / "limine.conf", "/boot_entry\n    title: existing\n/end_entry\n")
        data = self.data("bootloader", "sync", "--root-uuid", "uuid-1")
        body = Path(data["entries"][0]).read_text()
        self.assertEqual(data["bootloader"], "auto")
        self.assertIn("# BEGIN EPHEMEROS MANAGED ENTRIES", body)
        self.assertIn("title: existing", body)
        self.assertIn("root=UUID=uuid-1", body)

    def test_bootloader_sync_requires_root_uuid(self) -> None:
        payload = self.envelope("bootloader", "sync", expect=1)
        self.assertEqual(payload["code"], "MISSING_ROOT_UUID")
        self.assertIn("root UUID", payload["error"])

    def test_bootloader_sync_limine_type_override(self) -> None:
        payload = self.envelope("bootloader", "sync", "--type", "limine", "--root-uuid", "u")
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["data"]["bootloader"], "limine")
        self.assertTrue((self.boot / "limine.conf").exists())

    def test_persist_add_list_remove(self) -> None:
        added = self.data("persist", "add", "/home/arch/Notes")["binding"]
        self.assertEqual(added["target_path"], "/home/arch/Notes")
        self.assertEqual(added["name"], "custom-home-arch-Notes")
        self.assertEqual(added["owner"], "arch:arch")

        listing = self.data("persist", "list")
        names = [binding["name"] for binding in listing["bindings"]]
        self.assertIn("ssh", names)
        self.assertIn("custom-home-arch-Notes", names)
        self.assertEqual(listing["custom_paths"], ["/home/arch/Notes"])
        self.assertEqual(listing["username"], "arch")

        removed = self.data("persist", "remove", "/home/arch/Notes/")
        self.assertTrue(removed["removed"])
        self.assertEqual(removed["custom_paths"], [])
        self.assertFalse(self.data("persist", "remove", "/home/arch/Notes")["removed"])

    def test_persist_add_refuses_system_root(self) -> None:
        payload = self.envelope("persist", "add", "/boot", expect=1)
        self.assertEqual(payload["code"], "INVALID_PERSIST_PATH")
        self.assertEqual(payload["command"], "persist add")

    def test_persist_prepare_creates_binding_directories(self) -> None:
        def fake(persist_dir: Path, bindings, runner=None):
            created = []
            for binding in bindings:
                path = Path(persist_dir) / binding.persist_rel
                path.mkdir(parents=True, exist_ok=True)
                created.append(path)
            return created

        self.data("persist", "add", "/home/arch/Notes")
        with mock.patch.object(cli, "prepare_persist_dirs", fake):
            data = self.data("persist", "prepare")

        self.assertTrue((self.persist / "system" / "ssh").is_dir())
        self.assertTrue((self.persist / "user" / "home" / "arch" / "Notes").is_dir())
        self.assertEqual(len(data["created"]), len(data["bindings"]))
        self.assertEqual(Path(data["created"][-1]), self.persist / "user" / "home" / "arch" / "Notes")
        self.assertIn("nm-connections", [binding["name"] for binding in data["bindings"]])

    def test_persist_prepare_can_select_bindings(self) -> None:
        def fake(persist_dir: Path, bindings, runner=None):
            return [Path(persist_dir) / binding.persist_rel for binding in bindings]

        with mock.patch.object(cli, "prepare_persist_dirs", fake):
            data = self.data("persist", "prepare", "--name", "projects")
        self.assertEqual(len(data["bindings"]), 1)
        self.assertEqual(Path(data["created"][0]), self.persist / "projects")

        payload = self.envelope("persist", "prepare", "--name", "nope", expect=1)
        self.assertEqual(payload["code"], "BINDING_NOT_FOUND")

    def test_persist_sync_writes_mount_units(self) -> None:
        self.data("persist", "add", "/home/arch/Notes")
        units_dir = self.tmp / "systemd"
        data = self.data(
            "persist", "sync", "--root-uuid", "dead-beef", "--systemd-dir", str(units_dir)
        )
        written = sorted(Path(unit).name for unit in data["units"])
        self.assertEqual(Path(data["units"][0]).parent, units_dir)
        self.assertIn("persist.mount", written)
        self.assertIn("home-arch-.ssh.mount", written)
        self.assertIn("home-arch-Notes.mount", written)
        self.assertEqual(data["root_uuid"], "dead-beef")
        self.assertEqual(data["username"], "arch")
        body = (units_dir / "persist.mount").read_text()
        self.assertIn("What=UUID=dead-beef", body)
        self.assertIn("Options=subvol=@persist", body)
        self.assertIn("# Managed by arch-ephemeros", body)
        bind = (units_dir / "home-arch-Notes.mount").read_text()
        self.assertIn("Options=bind", bind)
        self.assertIn("Where=/home/arch/Notes", bind)

    def test_persist_sync_requires_root_uuid(self) -> None:
        payload = self.envelope("persist", "sync", expect=1)
        self.assertEqual(payload["code"], "MISSING_ROOT_UUID")
        self.assertEqual(payload["command"], "persist sync")

    def test_dots_apply_diff_reset(self) -> None:
        applied = self.data("dots", "apply", "--preset", "plain-hyprland", "--pkg", "hypr")
        link = self.home / ".config" / "hypr" / "hyprland.conf"
        source = self.blueprint / "presets" / "plain-hyprland" / "dots" / "hypr" / ".config" / "hypr" / "hyprland.conf"
        self.assertTrue(link.is_symlink())
        self.assertEqual(Path(applied["linked"][0]), link)
        self.assertEqual(applied["preset"], "plain-hyprland")
        self.assertEqual(link.resolve(), source)
        self.assertEqual(Path(applied["preset_dir"]), self.blueprint / "presets" / "plain-hyprland")
        self.assertEqual(applied["backed_up"], [])

        diff = self.data("dots", "diff")
        self.assertEqual(diff["active_preset"], "plain-hyprland")
        self.assertEqual(len(diff["active_links"]), 1)
        self.assertEqual(diff["broken_links"], [])
        self.assertEqual(diff["modified_targets"], [])

        drift = self.data("diff")
        self.assertEqual(drift["dots"]["active_preset"], "plain-hyprland")

        reset = self.data("dots", "reset")
        self.assertEqual(Path(reset["removed"][0]), link)
        self.assertFalse(link.exists())
        self.assertEqual(self.data("dots", "diff")["active_preset"], None)

    def test_dots_apply_creates_backups_and_reset_restores_them(self) -> None:
        target = self.home / ".config" / "hypr" / "hyprland.conf"
        self.write(target, "local override\n")
        applied = self.data("dots", "apply", "--preset", "plain-hyprland", "--pkg", "hypr")
        self.assertEqual(len(applied["backed_up"]), 1)
        self.assertTrue(target.is_symlink())
        reset = self.data("dots", "reset")
        self.assertTrue(target.is_file())
        self.assertEqual(target.read_text(), "local override\n")
        self.assertEqual(len(reset["backed_up"]), 1)

    def test_dots_apply_rejects_bad_preset_names_and_packages(self) -> None:
        payload = self.envelope("dots", "apply", "--preset", "Bad Preset", expect=1)
        self.assertEqual(payload["code"], "INVALID_PRESET_NAME")
        self.assertEqual(payload["command"], "dots apply")

        payload = self.envelope("dots", "apply", "--preset", "missing", expect=1)
        self.assertEqual(payload["code"], "PRESET_NOT_FOUND")

        payload = self.envelope("dots", "apply", "--preset", "plain-hyprland", "--pkg", "nope", expect=1)
        self.assertEqual(payload["code"], "DOT_PACKAGE_NOT_FOUND")

    def test_dots_reload_is_headless_noop(self) -> None:
        with mock.patch.dict("os.environ", {}, clear=True):
            data = self.data("dots", "reload")
        self.assertEqual(data["reloaded"], [])

    def test_pkg_diff_clean_and_promote(self) -> None:
        diff = self.data("pkg", "diff", "--preset", "dev-work")["packages"]
        self.assertEqual(diff["extra_pacman"], ["htop", "vim"])
        self.assertEqual(diff["missing_pacman"], ["ripgrep"])

        cleaned = self.data("pkg", "clean", "--dry-run", "--preset", "dev-work")
        self.assertEqual(
            cleaned["removed"], ["htop", "trizen", "org.gimp.GIMP", "org.mozilla.firefox"]
        )
        self.assertTrue(cleaned["dry_run"])
        self.assertFalse(any(command.startswith("pacman -Rns") for command in self.runner.commands()))

        cleaned = self.data("pkg", "clean", "--no-aur", "--no-flatpak", "--preset", "plain-hyprland")
        self.assertEqual(cleaned["removed"], ["htop"])
        self.assertTrue(self.runner.ran("pacman -Rns --noconfirm htop"))

        promoted = self.data("pkg", "promote", "yay", "git-lfs", "--kind", "aur", "--target", "preset:dev-work")
        self.assertEqual(promoted["packages"], ["git-lfs", "yay"])
        self.assertIn("git-lfs", (self.blueprint / "presets" / "dev-work" / "preset.yaml").read_text())

        promoted = self.data("pkg", "promote", "htop", "--kind", "pacman", "--target", "base")
        self.assertEqual(promoted["packages"], ["base", "git", "htop"])
        self.assertIn("htop", (self.blueprint / "base.yaml").read_text())

    def test_pkg_promote_rejects_unknown_target(self) -> None:
        payload = self.envelope("pkg", "promote", "x", "--kind", "pacman", "--target", "ghost", expect=1)
        self.assertEqual(payload["code"], "INVALID_PROMOTE_TARGET")

        payload = self.envelope(
            "pkg", "promote", "x", "--kind", "aur", "--target", "preset:Bad Name", expect=1
        )
        self.assertEqual(payload["code"], "INVALID_PRESET_NAME")

        payload = self.envelope(
            "pkg", "promote", "x", "--kind", "aur", "--target", "preset:ghost", expect=1
        )
        self.assertEqual(payload["code"], "CONFIG_VALIDATION_ERROR")

    def test_pkg_promote_rejects_unknown_kind(self) -> None:
        payload = self.envelope("pkg", "promote", "x", "--kind", "zym", "--target", "base", expect=2)
        self.assertFalse(payload["ok"])
        self.assertEqual(payload["code"], "INVALID_ARGUMENTS")

    def test_update_golden_invokes_offline_updater(self) -> None:
        captured: dict[str, Any] = {}

        def fake(top_mount: Path, boot_dir: Path, runner, **kwargs):
            captured["top"] = top_mount
            captured["boot"] = boot_dir
            captured.update(kwargs)
            return UpdateResult(
                success=True,
                updated_count=4,
                staging_subvol="@golden-root.staging",
                backup_subvol="@golden-root.prev",
                message="4 packages upgraded",
            )

        with mock.patch.object(cli, "update_golden_offline", fake):
            data = self.data("update-golden", "--lock-file", str(self.tmp / "updater.lock"))
        self.assertEqual(data["action"], "update")
        self.assertEqual(data["result"]["updated_count"], 4)
        self.assertEqual(Path(captured["top"]), self.top)
        self.assertEqual(Path(captured["lock_file"]), self.tmp / "updater.lock")

    def test_update_golden_rollback_flag(self) -> None:
        self.write(self.top / "@golden-root" / "marker", "new\n")
        self.write(self.top / "@golden-root.prev" / "marker", "old\n")
        data = self.data("update-golden", "--rollback")
        self.assertEqual(data["action"], "rollback")
        self.assertTrue((self.top / "@golden-root" / "marker").read_text() == "old\n")

    def test_blueprint_status_pull_and_push(self) -> None:
        status = self.data("blueprint", "status")
        self.assertEqual(Path(status["blueprint_path"]), self.blueprint)
        self.assertEqual(status["presets"], ["dev-work", "plain-hyprland"])
        self.assertEqual(status["default_preset"], "plain-hyprland")
        self.assertFalse(status["is_git"])
        self.assertEqual([project["name"] for project in status["projects"]], ["arch-ephemeros"])

        payload = self.envelope("blueprint", "pull", expect=1)
        self.assertEqual(payload["code"], "MISSING_BLUEPRINT_REPO")

        pulled = self.data("blueprint", "pull", "--repo", "https://github.com/octo/blueprint")
        self.assertTrue(pulled["result"]["ok"])
        self.assertTrue(
            self.runner.ran(f"git clone https://github.com/octo/blueprint {self.blueprint}")
        )

        self.runner.scripts[" ".join(["git", "-C", str(self.blueprint), "status", "--porcelain"])] = (
            0,
            "?? base.yaml\n",
            "",
        )
        pushed = self.data("blueprint", "push", "-m", "blueprint: sync presets")
        self.assertEqual(pushed["message"], "blueprint: sync presets")
        self.assertTrue(
            self.runner.ran(" ".join(["git", "-C", str(self.blueprint), "add", "-A"]))
        )
        self.assertTrue(
            self.runner.ran(" ".join(["git", "-C", str(self.blueprint), "commit", "-m", "blueprint: sync presets"]))
        )
        self.assertTrue(self.runner.ran(" ".join(["git", "-C", str(self.blueprint), "push"])))

    def test_blueprint_push_refuses_secrets(self) -> None:
        self.write(self.blueprint / "id_ed25519", "-----BEGIN OPENSSH PRIVATE KEY-----\n")
        payload = self.envelope("blueprint", "push", expect=1)
        self.assertFalse(payload["ok"])
        self.assertEqual(payload["code"], "SECRET_DETECTED")
        self.assertEqual(payload["command"], "blueprint push")
        self.assertFalse(any(command.startswith("git -C") for command in self.runner.commands()))

    def test_blueprint_push_refuses_token_in_contents(self) -> None:
        self.write(self.blueprint / "notes.md", "token = ghp_" + "B" * 24 + "\n")
        payload = self.envelope("blueprint", "push", expect=1)
        self.assertEqual(payload["code"], "SECRET_DETECTED")

    def test_github_repos_status_clone(self) -> None:
        projects = self.persist / "projects"
        self.write(projects / "dev-work" / ".git" / "HEAD", "ref: refs/heads/main\n")
        self.runner.scripts["gh repo list --limit 50 --json " + LOCAL_REPO_FIELDS] = (
            0,
            json.dumps(
                [
                    {
                        "name": "dev-work",
                        "nameWithOwner": "octo/dev-work",
                        "description": "dots",
                        "isPrivate": True,
                        "defaultBranchRef": {"name": "main"},
                        "url": "https://github.com/octo/dev-work",
                    },
                    {
                        "name": "elsewhere",
                        "nameWithOwner": "octo/elsewhere",
                        "description": None,
                        "isPrivate": False,
                        "defaultBranchRef": None,
                        "url": "https://github.com/octo/elsewhere",
                    },
                ]
            ),
            "",
        )
        self.runner.scripts[" ".join(["git", "-C", str(projects / "dev-work"), "status", "--porcelain=v2", "--branch"])] = (
            0,
            GIT_STATUS_V2,
            "",
        )

        data = self.data("github", "repos", "--limit", "50")
        self.assertEqual(data["limit"], 50)
        self.assertEqual([repo["name_with_owner"] for repo in data["repos"]], ["octo/dev-work", "octo/elsewhere"])
        first, second = data["repos"]
        self.assertEqual(first["local_location"], "persist")
        self.assertEqual(first["git_branch"], "main")
        self.assertEqual(first["dirty_count"], 1)
        self.assertIsNone(first["open_prs"])
        self.assertEqual(second["local_location"], "none")
        self.assertEqual(Path(data["projects_dir"]), projects)
        self.assertEqual(Path(data["scratch_dir"]), self.persist / "scratch")

        counts = self.data("github", "repos", "--counts")
        self.assertEqual(counts["counts"], True)
        self.assertEqual(counts["repos"][0]["open_prs"], 0)
        self.assertEqual(counts["repos"][0]["open_issues"], 0)

        status = self.data("github", "status", str(projects / "dev-work"))
        self.assertEqual(Path(status["path"]), projects / "dev-work")
        self.assertEqual(status["repo"]["branch"], "main")
        self.assertEqual(status["repo"]["ahead"], 1)
        self.assertEqual(status["repo"]["behind"], 2)
        self.assertEqual(status["repo"]["dirty_count"], 1)

        clone = self.data("github", "clone", "octo/new-kid", "--permanent")
        self.assertEqual(Path(clone["path"]), projects / "new-kid")
        self.assertTrue(clone["permanent"])
        self.assertTrue(self.runner.ran(f"gh repo clone octo/new-kid {projects / 'new-kid'}"))

        scratch = self.data("github", "clone", "octo/trial", "--scratch")
        self.assertFalse(scratch["permanent"])
        self.assertEqual(Path(scratch["path"]), self.persist / "scratch" / "trial")

    def test_github_clone_validation(self) -> None:
        payload = self.envelope("github", "clone", "not-a-repo", "--permanent", expect=1)
        self.assertEqual(payload["code"], "INVALID_REPO_NAME")

        self.data("github", "clone", "octo/dupe", "--permanent")
        self.write(self.persist / "projects" / "dupe" / "file", "x\n")
        payload = self.envelope("github", "clone", "octo/dupe", "--permanent", expect=1)
        self.assertEqual(payload["code"], "REPO_ALREADY_CLONED")

    def test_github_clone_requires_destination_flag(self) -> None:
        payload = self.envelope("github", "clone", "octo/x", expect=2)
        self.assertEqual(payload["code"], "INVALID_ARGUMENTS")
        self.assertEqual(payload["command"], "github clone")

    def test_link_account_show_unlink_and_link(self) -> None:
        shown = self.data("link-account", "--show")
        self.assertFalse(shown["account"]["linked"])
        self.assertIsNone(shown["account"]["github_username"])
        self.assertEqual(Path(shown["path"]), self.persist / ".state" / "account.yaml")

        linked = self.data(
            "link-account",
            "--username",
            "octo",
            "--name",
            "Octo Cat",
            "--email",
            "octo@example.com",
            "--repo",
            "octo/blueprint",
            "--no-verify",
        )
        self.assertTrue(linked["linked"])
        self.assertEqual(linked["account"], {"github_username": "octo", "blueprint_repo": "octo/blueprint"})
        account = Path(linked["path"])
        self.assertTrue(account.exists())
        self.assertEqual(account.stat().st_mode & 0o777, 0o600)
        self.assertIn("gh-cli", json.dumps(linked))
        self.assertTrue(self.runner.ran("git config --global user.name Octo Cat"))
        self.assertFalse(self.runner.ran("gh auth status"))

        shown = self.data("link-account", "--show")
        self.assertTrue(shown["account"]["linked"])
        self.assertEqual(shown["account"]["github_username"], "octo")

        self.assertTrue(self.data("link-account", "--unlink")["unlinked"])
        self.assertFalse(account.exists())
        self.assertFalse(self.data("link-account", "--unlink")["unlinked"])
        self.assertFalse(self.data("link-account", "--show")["account"]["linked"])

    def test_link_account_verifies_gh_by_default(self) -> None:
        self.runner.scripts["gh auth status"] = (1, "", "not logged in")
        payload = self.envelope(
            "link-account",
            "--username",
            "octo",
            "--name",
            "Octo",
            "--email",
            "octo@example.com",
            "--repo",
            "octo/blueprint",
            expect=1,
        )
        self.assertEqual(payload["code"], "COMMAND_FAILED")
        self.assertFalse((self.persist / ".state" / "account.yaml").exists())

    def test_link_account_requires_all_identity_fields(self) -> None:
        payload = self.envelope("link-account", "--username", "octo", expect=1)
        self.assertEqual(payload["code"], "MISSING_ARGUMENT")
        self.assertIn("--name", payload["error"])

    def test_invalid_cli_arguments_exit_two(self) -> None:
        payload = self.cli("--json", *self.common_flags(), "no-such-command", expect=2)
        self.assertFalse(payload["ok"])
        self.assertEqual(payload["code"], "INVALID_ARGUMENTS")

        payload = self.cli(*self.common_flags(), "persist", "add", "--json", expect=2)
        self.assertEqual(payload["code"], "INVALID_ARGUMENTS")
        self.assertEqual(payload["command"], "persist add")

        stream = io.StringIO()
        errors = io.StringIO()
        with contextlib.redirect_stdout(stream), contextlib.redirect_stderr(errors):
            code = cli.main(["--json"])
        self.assertEqual(code, 2)
        self.assertEqual(stream.getvalue().strip().count("\n"), 0)
        self.assertEqual(json.loads(stream.getvalue())["code"], "INVALID_ARGUMENTS")

    def test_unexpected_failure_still_produces_valid_json(self) -> None:
        def explode(top_mount: Path, persist_dir: Path, runner):
            raise RuntimeError("disk on fire")

        with mock.patch.object(cli, "get_status", explode):
            payload = self.envelope("status", expect=1)
        self.assertFalse(payload["ok"])
        self.assertEqual(payload["code"], "UNEXPECTED_ERROR")
        self.assertEqual(payload["command"], "status")
        self.assertEqual(payload["error"], "disk on fire")

        stream = io.StringIO()
        errors = io.StringIO()
        with mock.patch.object(cli, "get_status", explode):
            with contextlib.redirect_stdout(stream), contextlib.redirect_stderr(errors):
                code = cli.main(self.common_flags() + ["status"])
        self.assertEqual(code, 1)
        self.assertEqual(stream.getvalue(), "")
        self.assertIn("disk on fire", errors.getvalue())

    def test_json_mode_output_is_single_line_with_string_paths(self) -> None:
        text = ""
        stream = io.StringIO()
        with contextlib.redirect_stdout(stream):
            cli.main(["--json"] + self.common_flags() + ["status"])
        text = stream.getvalue()
        self.assertEqual(len(text.strip().splitlines()), 1)
        self.assertNotIn("PosixPath", text)
        self.assertNotIn("WindowsPath", text)
        payload = json.loads(text)
        self.assertEqual(sorted(payload), ["command", "data", "ok"])

    def test_human_output_without_json_flag(self) -> None:
        code, text = self.cli_plain(*self.common_flags(), "status")
        self.assertEqual(code, 0)
        self.assertFalse(text.lstrip().startswith("{"))
        self.assertIn("[status]", text)
        self.assertIn("blueprint_path", text)

        code, text = self.cli_plain(*self.common_flags(), "rollback-golden")
        self.assertEqual(code, 1)
        self.assertEqual(text, "")

    def test_jsonable_converts_dataclasses_paths_and_sets(self) -> None:
        from dataclasses import dataclass

        @dataclass
        class Inner:
            path: Path
            tags: set[str]

        rendered = cli.jsonable({"inner": Inner(Path("/tmp/x"), {"b", "a"}), "list": [Path("/y")]})
        self.assertEqual(rendered, {"inner": {"path": "/tmp/x", "tags": ["a", "b"]}, "list": ["/y"]})

    def test_module_help_exits_zero(self) -> None:
        env = dict(os.environ, PYTHONPATH=str(Path(__file__).resolve().parents[1] / "src"))
        result = subprocess.run(
            [sys.executable, "-m", "ephemeros.cli", "--help"],
            capture_output=True,
            text=True,
            env=env,
            check=False,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("usage: ephemeros-ctl", result.stdout)

    def test_subcommand_help_lists_global_flags(self) -> None:
        stream = io.StringIO()
        with contextlib.redirect_stdout(stream), self.assertRaises(SystemExit) as raised:
            cli.main(["persist", "sync", "--help"])
        self.assertEqual(raised.exception.code, 0)
        text = stream.getvalue()
        self.assertIn("--root-uuid", text)
        self.assertIn("--json", text)

    def test_bootloader_sync_grub_type(self) -> None:
        grub_etc = self.tmp / "grub-d"
        data = self.data(
            "bootloader", "sync", "--type", "grub", "--root-uuid", "u-9",
            "--grub-etc-dir", str(grub_etc),
        )
        self.assertEqual(data["bootloader"], "grub")
        cfg = self.boot / "grub" / "ephemeros.cfg"
        script = grub_etc / "42_ephemeros"
        self.assertEqual([Path(entry) for entry in data["entries"]], [cfg, script])
        body = cfg.read_text()
        self.assertIn('menuentry "Arch Ephemeros (live, ephemeral)"', body)
        self.assertIn('menuentry "Arch Ephemeros (reset to preset dev-work)"', body)
        self.assertIn("root=UUID=u-9", body)
        self.assertTrue(script.is_file())
        self.assertTrue(self.runner.ran(f"grub-mkconfig -o {self.boot / 'grub' / 'grub.cfg'}"))

        self.runner.history.clear()
        self.data("bootloader", "sync", "--type", "grub", "--root-uuid", "u-9", "--no-mkconfig")
        self.assertFalse(self.runner.ran(f"grub-mkconfig -o {self.boot / 'grub' / 'grub.cfg'}"))

        payload = self.envelope("bootloader", "sync", "--type", "zym", "--root-uuid", "u", expect=2)
        self.assertEqual(payload["code"], "INVALID_ARGUMENTS")
        self.assertEqual(payload["command"], "bootloader sync")

    def test_bootloader_theme_unified_and_preset_sync(self) -> None:
        data = self.data("bootloader", "theme", "--mode", "unified")
        theme_txt = self.boot / "grub" / "themes" / "ephemeros" / "theme.txt"
        self.assertEqual(data["mode"], "unified")
        self.assertEqual(data["theme_name"], "unified")
        self.assertEqual(data["palette"], "unified")
        self.assertEqual(Path(data["theme_txt"]), theme_txt)
        body = theme_txt.read_text()
        self.assertIn("#16121f", body)
        # bespoke assets land next to theme.txt
        self.assertIn('desktop-image: "background.png"', body)
        self.assertIn('item_pixmap_style = "panel_*.png"', body)
        self.assertTrue((theme_txt.parent / "background.png").is_file())
        self.assertTrue((theme_txt.parent / "ephemeros.pf2").is_file())
        self.assertTrue(Path(data["cfg"]).is_file())
        self.assertIsNone(data["grub_default"])
        self.assertEqual((self.persist / ".state" / "grub_theme_mode").read_text().strip(), "unified")
        self.assertEqual((self.persist / ".state" / "grub_theme_name").read_text().strip(), "unified")
        self.assertEqual((self.persist / ".state" / "grub_theme_palette").read_text().strip(), "unified")
        self.assertTrue(self.runner.ran(f"grub-mkconfig -o {self.boot / 'grub' / 'grub.cfg'}"))

        grub_default = self.write(
            self.tmp / "etc-default-grub", 'GRUB_THEME="/old/theme.txt"\nGRUB_TIMEOUT=5\n'
        )
        self.runner.history.clear()
        data = self.data(
            "bootloader", "theme", "--mode", "preset-sync", "--preset", "plain-hyprland",
            "--grub-default", str(grub_default), "--no-mkconfig",
        )
        self.assertEqual(data["mode"], "preset-sync")
        self.assertEqual(data["theme_name"], "plain-hyprland")
        self.assertIsNone(data["mkconfig"])
        self.assertEqual(Path(data["grub_default"]), grub_default)
        lines = grub_default.read_text().splitlines()
        self.assertIn(f'GRUB_THEME="{theme_txt}"', lines)
        self.assertIn("GRUB_TIMEOUT=5", lines)
        self.assertFalse(any(command.startswith("grub-mkconfig") for command in self.runner.commands()))
        self.assertEqual(
            (self.persist / ".state" / "grub_theme_mode").read_text().strip(), "preset-sync"
        )
        self.assertEqual(
            (self.persist / ".state" / "grub_theme_name").read_text().strip(), "plain-hyprland"
        )

        data = self.data(
            "bootloader", "theme", "--mode", "unified", "--palette", "editorial-light",
            "--no-mkconfig",
        )
        self.assertEqual(data["palette"], "editorial-light")
        self.assertIn("#f6f3ec", theme_txt.read_text())
        self.assertEqual(
            (self.persist / ".state" / "grub_theme_palette").read_text().strip(),
            "editorial-light",
        )

        payload = self.envelope("bootloader", "theme", "--mode", "bogus", expect=2)
        self.assertEqual(payload["code"], "INVALID_ARGUMENTS")
        payload = self.envelope("bootloader", "theme", "--mode", "preset-sync", "--theme", "nope", expect=1)
        self.assertEqual(payload["code"], "INVALID_THEME")
        self.assertEqual(payload["command"], "bootloader theme")
        payload = self.envelope(
            "bootloader", "theme", "--mode", "preset-sync", "--palette", "nope", expect=1
        )
        self.assertEqual(payload["code"], "INVALID_PALETTE")
        self.assertEqual(payload["command"], "bootloader theme")

    def test_sddm_list_status_install_and_switch(self) -> None:
        themes_dir = self.tmp / "sddm-themes"
        conf_dir = self.tmp / "sddm-conf"
        fonts_dir = self.tmp / "sddm-fonts"
        common = ["--themes-dir", str(themes_dir), "--conf-dir", str(conf_dir)]

        listing = self.data("sddm", "list", *common)
        self.assertEqual([theme["name"] for theme in listing["themes"]], ["astronaut", "qylock", "silent"])
        self.assertTrue(all(not theme["installed"] for theme in listing["themes"]))

        status = self.data("sddm", "status", *common)
        self.assertIsNone(status["current"])
        self.assertEqual(Path(status["conf_path"]), conf_dir / "10-ephemeros.conf")
        self.assertEqual(Path(status["themes_dir"]), themes_dir)

        installed = self.data(
            "sddm", "install", "astronaut", "--offline",
            "--themes-dir", str(themes_dir), "--fonts-dir", str(fonts_dir),
        )
        target = themes_dir / "sddm-astronaut-theme"
        self.assertEqual(Path(installed["path"]), target)
        self.assertTrue(installed["offline"])
        self.assertIn("ephemeros offline placeholder", (target / "theme.conf").read_text())
        self.assertIn("Rectangle", (target / "Main.qml").read_text())
        self.assertFalse(any(command.startswith("git clone") for command in self.runner.commands()))

        self.data("sddm", "install", "qylock", "--themes-dir", str(themes_dir), "--fonts-dir", str(fonts_dir))
        self.assertTrue(
            any(
                command.startswith(f"git clone --depth 1 https://github.com/Darkkal44/qylock.git")
                for command in self.runner.commands()
            )
        )

        payload = self.envelope("sddm", "switch", "silent", *common, expect=1)
        self.assertEqual(payload["code"], "THEME_NOT_INSTALLED")
        self.assertEqual(payload["command"], "sddm switch")

        payload = self.envelope("sddm", "switch", "nope", *common, expect=2)
        self.assertEqual(payload["code"], "INVALID_ARGUMENTS")

        switched = self.data("sddm", "switch", "astronaut", *common)
        conf = conf_dir / "10-ephemeros.conf"
        self.assertEqual(Path(switched["conf_path"]), conf)
        self.assertIn("Current=sddm-astronaut-theme", conf.read_text())
        self.assertEqual(Path(switched["state_path"]), self.persist / ".state" / "sddm_theme")
        self.assertEqual((self.persist / ".state" / "sddm_theme").read_text().strip(), "astronaut")

        status = self.data("sddm", "status", *common)
        self.assertEqual(status["current"], "sddm-astronaut-theme")
        astronaut = next(theme for theme in status["themes"] if theme["name"] == "astronaut")
        self.assertTrue(astronaut["installed"])
        self.assertTrue(astronaut["active"])

        self.data("sddm", "switch", "silent", *common, "--allow-uninstalled")
        self.assertIn("GreeterEnvironment=QML2_IMPORT_PATH", conf.read_text())
        self.assertEqual((self.persist / ".state" / "sddm_theme").read_text().strip(), "silent")

    def test_session_list_and_switch(self) -> None:
        wayland = self.tmp / "wayland-sessions"
        self.write(
            wayland / "hyprland.desktop",
            "[Desktop Entry]\nName=Hyprland\nExec=Hyprland\nDesktopNames=Hyprland;\n",
        )
        x11 = self.tmp / "xsessions"
        self.write(x11 / "plasma.desktop", "[Desktop Entry]\nName=Plasma\nExec=startplasma-x11\n")
        dirs = ["--wayland-dir", str(wayland), "--x11-dir", str(x11)]

        listing = self.data("session", "list", *dirs)
        self.assertEqual([session["id"] for session in listing["sessions"]], ["hyprland", "plasma"])
        self.assertTrue(all(session["installed"] for session in listing["sessions"]))
        self.assertEqual(listing["sessions"][0]["session_type"], "wayland")
        self.assertEqual(listing["sessions"][1]["session_type"], "x11")

        payload = self.envelope("session", "switch", "ghost", *dirs, expect=1)
        self.assertEqual(payload["code"], "SESSION_NOT_FOUND")
        self.assertEqual(payload["command"], "session switch")

        sddm_state = self.tmp / "sddm-state" / "state.conf"
        sddm_state.parent.mkdir()
        data = self.data(
            "session", "switch", "hyprland", "--no-dots", "--no-reload",
            "--sddm-state", str(sddm_state), *dirs,
        )
        self.assertEqual(data["session"], "hyprland")
        self.assertTrue(data["installed"])
        self.assertTrue(data["sddm_updated"])
        self.assertEqual(sddm_state.read_text(), "[Last]\nSession=hyprland.desktop\n")
        self.assertEqual(Path(data["state_file"]), self.persist / ".state" / "active_session")
        self.assertEqual((self.persist / ".state" / "active_session").read_text().strip(), "hyprland")
        self.assertIsNone(data["preset"])
        self.assertEqual(data["dots_linked"], [])

        self.write(
            self.blueprint / "presets" / "focus-niri" / "preset.yaml",
            "version: 1\nname: focus-niri\npackages: {}\ndot_packages: []\n"
            "default_session: niri\nshell_variants:\n  zsh:\n    session: niri\n"
            "    dot_packages:\n    - niri\n",
        )
        self.write(
            self.blueprint / "presets" / "focus-niri" / "dots" / "niri" / ".config" / "niri" / "config.kdl",
            "input mod-key \"Mod\"\n",
        )
        data = self.data(
            "session", "switch", "niri", "--preset", "focus-niri", "--variant", "zsh", "--no-reload",
            "--sddm-state", str(sddm_state), *dirs,
        )
        self.assertEqual(data["session"], "niri")
        self.assertFalse(data["installed"])
        self.assertEqual(data["preset"], "focus-niri")
        self.assertEqual(data["variant"], "zsh")
        self.assertEqual(Path(data["dots_linked"][0]), self.home / ".config" / "niri" / "config.kdl")
        self.assertEqual((self.persist / ".state" / "active_session").read_text().strip(), "niri")
        sessions = self.data("session", "list", *dirs)["sessions"]
        self.assertEqual([session["id"] for session in sessions], ["hyprland", "niri", "plasma"])
        niri = next(session for session in sessions if session["id"] == "niri")
        self.assertTrue(niri["active"])
        self.assertEqual(niri["presets"], ["focus-niri"])

    def test_dots_apply_with_shell_variant(self) -> None:
        preset = self.blueprint / "presets" / "shells"
        self.write(
            preset / "preset.yaml",
            "version: 1\nname: shells\npackages: {}\ndot_packages:\n- git\n"
            "shell_variants:\n  zsh:\n    session: hyprland\n    dot_packages:\n    - zsh\n",
        )
        self.write(preset / "dots" / "git" / ".gitconfig", "[user]\n    name = arch\n")
        self.write(preset / "dots" / "zsh" / ".zshrc", "eval starship init zsh\n")

        payload = self.envelope("dots", "apply", "--preset", "shells", "--variant", "ghost", expect=1)
        self.assertEqual(payload["code"], "SHELL_VARIANT_NOT_FOUND")
        self.assertFalse((self.home / ".zshrc").exists())

        data = self.data("dots", "apply", "--preset", "shells", "--variant", "zsh")
        self.assertEqual([Path(link) for link in data["linked"]], [self.home / ".zshrc"])
        self.assertEqual(data["variant"], "zsh")
        self.assertEqual(data["preset"], "shells")

    def test_tutorial_status_disable_and_enable(self) -> None:
        marker = self.persist / ".state" / "tutorial_disabled"

        data = self.data("tutorial", "status")
        self.assertFalse(data["disabled"])
        self.assertEqual(Path(data["state_path"]), marker)

        payload = self.envelope("tutorial", expect=2)
        self.assertEqual(payload["code"], "INVALID_ARGUMENTS")
        self.assertEqual(payload["command"], "tutorial")

        data = self.data("tutorial", "disable")
        self.assertTrue(data["disabled"])
        self.assertEqual(Path(data["state_path"]), marker)
        self.assertEqual(marker.read_text().strip(), "1")
        self.assertTrue(self.data("tutorial", "status")["disabled"])
        self.assertTrue(self.data("status")["tutorial"]["disabled"])

        data = self.data("tutorial", "enable")
        self.assertFalse(data["disabled"])
        self.assertFalse(marker.exists())

    def test_status_reports_tutorial_session_and_themes(self) -> None:
        data = self.data("status")
        self.assertEqual(data["tutorial"], {"disabled": False})
        self.assertIsNone(data["session"]["active"])
        self.assertEqual(data["themes"]["grub_mode"], "preset-sync")
        self.assertEqual(data["themes"]["sddm_theme"], "astronaut")
        self.assertEqual(data["themes"]["palette"], "nordic-frost")
        self.assertEqual(data["themes"]["grub"]["mode"], "preset-sync")
        self.assertFalse(data["themes"]["grub"]["rendered"])
        self.assertEqual(data["base"]["theme_palette"], "nordic-frost")
        self.assertEqual(data["base"]["default_preset"], "plain-hyprland")
        for key in ("btrfs", "dots", "account", "blueprint_path", "persist_dir", "top_mount", "dry_run"):
            self.assertIn(key, data)

        self.write(self.persist / ".state" / "tutorial_disabled", "1\n")
        self.write(self.persist / ".state" / "active_session", "hyprland\n")
        self.write(self.persist / ".state" / "grub_theme_mode", "unified\n")
        self.write(self.persist / ".state" / "sddm_theme", "qylock\n")
        data = self.data("status")
        self.assertTrue(data["tutorial"]["disabled"])
        self.assertEqual(data["session"]["active"], "hyprland")
        themes_block = data["themes"]
        self.assertEqual(themes_block["grub_mode"], "unified")
        self.assertEqual(themes_block["sddm_theme"], "qylock")
        self.assertEqual(themes_block["sddm"], {"current": "qylock"})
        self.assertEqual(themes_block["palette"], "nordic-frost")
        self.assertEqual(themes_block["grub"]["mode"], "unified")
        self.assertNotIn("PosixPath", json.dumps(data))

    def test_theme_list_and_status(self) -> None:
        listing = self.data("theme", "list")
        self.assertEqual(
            [palette["palette_id"] for palette in listing["palettes"]],
            ["editorial-light", "nordic-frost", "terracotta-warm", "midnight-indigo"],
        )
        self.assertEqual(listing["active"], "nordic-frost")
        self.assertTrue(listing["palettes"][0]["title"])

        status = self.data("theme", "status")
        self.assertEqual(status["palette"], "nordic-frost")
        self.assertEqual(status["grub"]["mode"], "preset-sync")
        self.assertEqual(status["grub"]["theme_name"], "golden")
        self.assertIsNone(status["grub"]["palette"])
        self.assertFalse(status["grub"]["rendered"])

        payload = self.envelope("theme", "apply", "bogus", expect=1)
        self.assertEqual(payload["code"], "INVALID_PALETTE")
        self.assertEqual(payload["command"], "theme apply")

    def test_theme_apply_rewrites_base_state_and_grub(self) -> None:
        with mock.patch("ephemeros.themes.shutil.which", lambda name: None):
            data = self.data("theme", "apply", "midnight-indigo")
        self.assertEqual(data["palette"], "midnight-indigo")
        self.assertEqual(data["title"], "Midnight Indigo")
        self.assertEqual(data["state_path"], str(self.persist / ".state" / "theme_palette"))
        self.assertEqual((self.persist / ".state" / "theme_palette").read_text().strip(), "midnight-indigo")
        base_text = (self.blueprint / "base.yaml").read_text()
        self.assertIn("theme_palette: midnight-indigo", base_text)
        self.assertEqual(base_text.count("theme_palette:"), 1)

        theme_txt = self.boot / "grub" / "themes" / "ephemeros" / "theme.txt"
        self.assertEqual(data["grub"]["mode"], "preset-sync")
        self.assertEqual(data["grub"]["palette"], "midnight-indigo")
        self.assertIn("#0f1021", theme_txt.read_text())
        self.assertIn('desktop-image: "background.png"', theme_txt.read_text())
        self.assertTrue((theme_txt.parent / "logo.png").is_file())
        self.assertEqual((self.persist / ".state" / "grub_theme_palette").read_text().strip(), "midnight-indigo")
        self.assertTrue(self.runner.ran(f"grub-mkconfig -o {self.boot / 'grub' / 'grub.cfg'}"))

        for dropin in (
            self.home / ".config/gtk-4.0/gtk.css",
            self.home / ".config/kdeglobals",
            self.home / ".config/kitty/ephemeros-midnight-indigo.conf",
        ):
            with self.subTest(dropin=str(dropin)):
                self.assertTrue(dropin.is_file(), dropin)

        self.assertFalse(data["dotsctl"]["installed"])
        status = self.data("status")
        self.assertEqual(status["themes"]["palette"], "midnight-indigo")
        self.assertEqual(status["base"]["theme_palette"], "midnight-indigo")

    def test_theme_apply_skips_grub_and_dots(self) -> None:
        data = self.data("theme", "apply", "editorial-light", "--no-grub", "--no-dots")
        self.assertIsNone(data["grub"])
        self.assertIsNone(data["dotsctl"])
        self.assertFalse((self.boot / "grub" / "themes" / "ephemeros" / "theme.txt").exists())
        self.assertFalse(any(command.startswith("ephemeros-dotsctl") for command in self.runner.commands()))


if __name__ == "__main__":  # pragma: no cover
    unittest.main()

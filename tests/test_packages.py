"""Tests for package inventory, diffing, cleanup, promotion and the offline updater."""

from __future__ import annotations

import fcntl
import json
import shutil
import tempfile
import unittest
from pathlib import Path
from typing import Mapping, Sequence

from ephemeros.config import (
    BaseConfig,
    PackageSet,
    PresetConfig,
    load_base_config,
    load_preset_config,
    save_base_config,
    save_preset_config,
)
from ephemeros.packages import (
    BOOT_ARTIFACTS,
    CORE_PROTECTED_PACKAGES,
    PackageDiff,
    PackageError,
    UpdateFailedError,
    UpdateLockedError,
    UpdateResult,
    clean_live_packages,
    diff_packages,
    get_installed_flatpak,
    get_installed_pacman,
    promote_packages,
    update_golden_offline,
)
from ephemeros.runner import CommandError, CommandResult, EphemerosError


class ScriptedRunner:
    """Returns canned results keyed by the joined argv; records history."""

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


class UpdaterRunner:
    """Emulates btrfs subvolumes and systemd-nspawn on a plain temp tree."""

    def __init__(
        self,
        *,
        fail_nspawn: bool = False,
        upgrades: int = 2,
        empty_initramfs: bool = False,
    ) -> None:
        self.history: list[tuple[str, ...]] = []
        self.fail_nspawn = fail_nspawn
        self.upgrades = upgrades
        self.empty_initramfs = empty_initramfs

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
        ok = CommandResult(command, 0, "", "")

        if command[:3] == ("btrfs", "subvolume", "snapshot"):
            shutil.copytree(command[3], command[4])
            return ok
        if command[:3] == ("btrfs", "subvolume", "delete"):
            target = Path(command[3])
            if target.is_dir():
                shutil.rmtree(target)
            elif target.exists():
                target.unlink()
            return ok
        if command[0] == "systemd-nspawn":
            root = Path(command[command.index("-D") + 1])
            if "mkinitcpio" in command:
                return ok
            if self.fail_nspawn:
                result = CommandResult(command, 1, "", "nspawn: pacman -Syu failed")
                if check:
                    raise CommandError(result)
                return result
            boot = root / "boot"
            boot.mkdir(parents=True, exist_ok=True)
            (boot / "vmlinuz-linux").write_text("new kernel")
            (boot / "initramfs-linux.img").write_text("" if self.empty_initramfs else "new init")
            stdout = "".join(f"upgrading pkg{i} (1.0-1 -> 1.1-1)\n" for i in range(self.upgrades))
            return CommandResult(command, 0, stdout, "")
        return ok


class InstalledPackagesTests(unittest.TestCase):
    def test_get_installed_pacman_splits_native_and_aur(self) -> None:
        runner = ScriptedRunner(
            {
                "pacman -Qqe": (0, "base\nlinux\nyay\nvim\n", ""),
                "pacman -Qqm": (0, "yay\n", ""),
            }
        )
        native, aur = get_installed_pacman(runner)
        self.assertEqual(native, {"base", "linux", "vim"})
        self.assertEqual(aur, {"yay"})
        self.assertEqual(runner.history, [("pacman", "-Qqe"), ("pacman", "-Qqm")])

    def test_get_installed_pacman_propagates_failure(self) -> None:
        runner = ScriptedRunner({"pacman -Qqe": (1, "", "error: database not found")})
        with self.assertRaises(CommandError):
            get_installed_pacman(runner)

    def test_get_installed_pacman_accepts_empty_foreign_output(self) -> None:
        runner = ScriptedRunner(
            {
                "pacman -Qqe": (0, "base\nlinux\n", ""),
                "pacman -Qqm": (1, "", ""),
            }
        )
        native, aur = get_installed_pacman(runner)
        self.assertEqual(native, {"base", "linux"})
        self.assertEqual(aur, set())
        self.assertEqual(runner.history, [("pacman", "-Qqe"), ("pacman", "-Qqm")])

    def test_get_installed_pacman_whitespace_only_foreign_failure_is_empty(self) -> None:
        runner = ScriptedRunner(
            {
                "pacman -Qqe": (0, "base\n", ""),
                "pacman -Qqm": (1, "  \n", "\n"),
            }
        )
        native, aur = get_installed_pacman(runner)
        self.assertEqual(native, {"base"})
        self.assertEqual(aur, set())

    def test_get_installed_pacman_foreign_error_output_raises(self) -> None:
        runner = ScriptedRunner(
            {
                "pacman -Qqe": (0, "base\n", ""),
                "pacman -Qqm": (1, "", "error: unable to open database file"),
            }
        )
        with self.assertRaises(CommandError) as ctx:
            get_installed_pacman(runner)
        self.assertEqual(ctx.exception.code, "COMMAND_FAILED")
        self.assertIn("-Qqm", " ".join(ctx.exception.result.argv))

    def test_get_installed_pacman_foreign_unexpected_code_raises(self) -> None:
        runner = ScriptedRunner(
            {
                "pacman -Qqe": (0, "base\n", ""),
                "pacman -Qqm": (2, "", "signal"),
            }
        )
        with self.assertRaises(CommandError):
            get_installed_pacman(runner)

    def test_get_installed_flatpak_lists_apps(self) -> None:
        runner = ScriptedRunner(
            {
                "flatpak list --app --columns=application": (
                    0,
                    "org.gimp.GIMP\n\norg.mozilla.firefox\n",
                    "",
                )
            }
        )
        self.assertEqual(
            get_installed_flatpak(runner), {"org.gimp.GIMP", "org.mozilla.firefox"}
        )

    def test_get_installed_flatpak_missing_binary(self) -> None:
        runner = ScriptedRunner(
            {"flatpak list --app --columns=application": (127, "", "flatpak: command not found")}
        )
        self.assertEqual(get_installed_flatpak(runner), set())

    def test_get_installed_flatpak_nonzero(self) -> None:
        runner = ScriptedRunner({"flatpak list --app --columns=application": (1, "", "boom")})
        # check=False must be used, otherwise the fake would raise CommandError
        self.assertEqual(get_installed_flatpak(runner), set())


class CoreProtectedTests(unittest.TestCase):
    def test_constants(self) -> None:
        self.assertIsInstance(CORE_PROTECTED_PACKAGES, frozenset)
        for name in (
            "base",
            "linux",
            "linux-lts",
            "linux-zen",
            "systemd",
            "btrfs-progs",
            "mkinitcpio",
            "networkmanager",
            "hyprland",
            "python",
            "python-yaml",
            "ephemeros",
            "sudo",
            "polkit",
            "glibc",
            "filesystem",
            "pacman",
            "git",
            "bash",
        ):
            self.assertIn(name, CORE_PROTECTED_PACKAGES)


class DiffPackagesTests(unittest.TestCase):
    def _runner(self) -> ScriptedRunner:
        return ScriptedRunner(
            {
                "pacman -Qqe": (0, "base\ngit\nfirefox\npavucontrol\nvim\nyay\n", ""),
                "pacman -Qqm": (0, "yay\n", ""),
                "flatpak list --app --columns=application": (
                    0,
                    "org.gimp.GIMP\norg.mozilla.firefox\n",
                    "",
                ),
            }
        )

    def test_diff_combines_base_and_preset(self) -> None:
        base = BaseConfig(
            packages=PackageSet(
                pacman=["git", "hyprland", "base"], aur=["yay"], flatpak=["org.gimp.GIMP"]
            )
        )
        preset = PresetConfig(name="dev", packages=PackageSet(pacman=["kitty"], aur=["btop"]))
        diff = diff_packages(base, preset, self._runner())
        self.assertEqual(diff.extra_pacman, ["firefox", "pavucontrol", "vim"])
        self.assertEqual(diff.missing_pacman, ["hyprland", "kitty"])
        self.assertEqual(diff.extra_aur, [])
        self.assertEqual(diff.missing_aur, ["btop"])
        self.assertEqual(diff.extra_flatpak, ["org.mozilla.firefox"])
        self.assertEqual(diff.missing_flatpak, [])

    def test_diff_without_preset(self) -> None:
        base = BaseConfig(packages=PackageSet(pacman=["kitty"]))
        diff = diff_packages(base, None, self._runner())
        self.assertIn("kitty", diff.missing_pacman)
        self.assertNotIn("btop", diff.missing_aur)  # preset aur list ignored entirely


def _dirty_diff() -> PackageDiff:
    return PackageDiff(
        extra_pacman=["linux", "vim", "base", "yay", "nvidia-open"],
        missing_pacman=["hyprland"],
        extra_aur=["aur-junk", "yay"],
        missing_aur=[],
        extra_flatpak=["org.mozilla.firefox"],
        missing_flatpak=[],
    )


class CleanLivePackagesTests(unittest.TestCase):
    def test_protected_packages_are_preserved(self) -> None:
        runner = ScriptedRunner()
        removed = clean_live_packages(_dirty_diff(), ["nvidia-open"], runner)
        pacman_cmds = [cmd for cmd in runner.history if cmd[0] == "pacman"]
        self.assertEqual(len(pacman_cmds), 1)
        cmd = pacman_cmds[0]
        self.assertEqual(cmd[:3], ("pacman", "-Rns", "--noconfirm"))
        victims = set(cmd[3:])
        self.assertEqual(victims, {"vim", "yay", "aur-junk"})
        self.assertFalse({"linux", "base", "nvidia-open", "hyprland"} & victims)
        self.assertIn(("flatpak", "uninstall", "-y", "org.mozilla.firefox"), runner.history)
        self.assertEqual(removed, ["vim", "yay", "aur-junk", "org.mozilla.firefox"])

    def test_dry_run_executes_nothing(self) -> None:
        runner = ScriptedRunner()
        removed = clean_live_packages(_dirty_diff(), ["nvidia-open"], runner, dry_run=True)
        self.assertEqual(runner.history, [])
        self.assertEqual(removed, ["vim", "yay", "aur-junk", "org.mozilla.firefox"])

    def test_include_aur_false_skips_aur(self) -> None:
        runner = ScriptedRunner()
        removed = clean_live_packages(_dirty_diff(), [], runner, include_aur=False)
        cmd = next(c for c in runner.history if c[0] == "pacman")
        self.assertNotIn("aur-junk", cmd)
        self.assertNotIn("aur-junk", removed)
        self.assertIn("yay", cmd)  # still present via extra_pacman, dedup holds

    def test_include_flatpak_false_skips_flatpak(self) -> None:
        runner = ScriptedRunner()
        removed = clean_live_packages(_dirty_diff(), [], runner, include_flatpak=False)
        self.assertFalse([c for c in runner.history if c[0] == "flatpak"])
        self.assertNotIn("org.mozilla.firefox", removed)

    def test_nothing_to_remove_runs_no_commands(self) -> None:
        runner = ScriptedRunner()
        removed = clean_live_packages(PackageDiff(), ["linux"], runner)
        self.assertEqual(runner.history, [])
        self.assertEqual(removed, [])


class PromotePackagesTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name).resolve()
        self.addCleanup(self._tmp.cleanup)

    def test_promote_to_base_dedupes_and_sorts(self) -> None:
        path = self.tmp / "base.yaml"
        save_base_config(path, BaseConfig(packages=PackageSet(pacman=["git", "yay", "fzf"])))
        result = promote_packages(["yay", "topgrade", "git", "topgrade"], "pacman", path)
        self.assertEqual(result, ["fzf", "git", "topgrade", "yay"])
        reloaded = load_base_config(path)
        self.assertEqual(reloaded.packages.pacman, result)
        self.assertEqual(reloaded.packages.aur, [])  # other kinds untouched
        self.assertFalse([p for p in self.tmp.iterdir() if p.name.endswith(".tmp")])

    def test_promote_flatpak_to_base(self) -> None:
        path = self.tmp / "base.yaml"
        save_base_config(path, BaseConfig(packages=PackageSet(flatpak=["org.gimp.GIMP"])))
        result = promote_packages(["org.gimp.GIMP", "org.vlc.VLC"], "flatpak", path)
        self.assertEqual(result, ["org.gimp.GIMP", "org.vlc.VLC"])
        self.assertEqual(load_base_config(path).packages.flatpak, result)

    def test_promote_to_preset(self) -> None:
        preset_dir = self.tmp / "presets" / "dev"
        save_preset_config(
            preset_dir,
            PresetConfig(name="dev", packages=PackageSet(aur=["btop"], pacman=["kitty"])),
        )
        result = promote_packages(["btop", "visual-studio-code-bin"], "aur", preset_dir / "preset.yaml")
        self.assertEqual(result, ["btop", "visual-studio-code-bin"])
        reloaded = load_preset_config(preset_dir)
        self.assertEqual(reloaded.packages.aur, result)
        self.assertEqual(reloaded.packages.pacman, ["kitty"])

    def test_promote_from_sibling_target_in_preset_dir(self) -> None:
        preset_dir = self.tmp / "presets" / "work"
        save_preset_config(preset_dir, PresetConfig(name="work", packages=PackageSet()))
        stray = preset_dir / "extras.yaml"
        stray.write_text("packages:\n  pacman: []\n", encoding="utf-8")
        result = promote_packages(["gopass"], "pacman", stray)
        self.assertEqual(result, ["gopass"])
        # writes land in preset.yaml, not in the stray target
        self.assertEqual(load_preset_config(preset_dir).packages.pacman, ["gopass"])
        self.assertEqual(stray.read_text(encoding="utf-8"), "packages:\n  pacman: []\n")

    def test_unknown_kind_raises_package_error(self) -> None:
        path = self.tmp / "base.yaml"
        save_base_config(path, BaseConfig())
        with self.assertRaises(PackageError) as ctx:
            promote_packages(["x"], "gem", path)  # type: ignore[arg-type]
        self.assertEqual(ctx.exception.code, "PACKAGE_ERROR")
        self.assertIsInstance(ctx.exception, EphemerosError)


class UpdateGoldenOfflineTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name).resolve()
        self.addCleanup(self._tmp.cleanup)

        self.top = self.tmp / "top"
        self.golden = self.top / "@golden-root"
        self.staging = self.top / "@golden-root.staging"
        self.previous = self.top / "@golden-root.prev"
        (self.golden / "boot").mkdir(parents=True)
        (self.golden / "etc").mkdir()
        (self.golden / "boot" / "vmlinuz-linux").write_text("old kernel", encoding="utf-8")
        (self.golden / "boot" / "initramfs-linux.img").write_text("old init", encoding="utf-8")
        (self.golden / "etc" / "host.conf").write_text("keep", encoding="utf-8")

        self.boot = self.tmp / "boot"
        self.boot.mkdir()
        (self.boot / "vmlinuz-linux").write_text("old kernel", encoding="utf-8")
        (self.boot / "initramfs-linux.img").write_text("old init", encoding="utf-8")

        self.persist = self.tmp / "persist"
        self.lock = self.tmp / "run" / "ephemeros-updater.lock"

    def _call(self, runner: UpdaterRunner) -> UpdateResult:
        return update_golden_offline(
            self.top, self.boot, runner, lock_file=self.lock, persist_dir=self.persist
        )

    def _status(self) -> dict:
        return json.loads((self.persist / ".state" / "updater_status.json").read_text())

    def test_success_rotates_prev(self) -> None:
        runner = UpdaterRunner(upgrades=2)
        result = self._call(runner)

        self.assertIsInstance(result, UpdateResult)
        self.assertTrue(result.success)
        self.assertEqual(result.updated_count, 2)
        self.assertEqual(result.staging_subvol, "@golden-root.staging")
        self.assertEqual(result.backup_subvol, "@golden-root.prev")

        self.assertFalse(self.staging.exists())
        self.assertTrue(self.previous.is_dir())
        self.assertEqual((self.previous / "etc" / "host.conf").read_text(), "keep")
        self.assertEqual(
            (self.golden / "boot" / "vmlinuz-linux").read_text(), "new kernel"
        )

        self.assertEqual((self.boot / "vmlinuz-linux").read_text(), "new kernel")
        self.assertEqual((self.boot / "vmlinuz-linux.bak").read_text(), "old kernel")
        self.assertEqual((self.boot / "initramfs-linux.img.bak").read_text(), "old init")

        status = self._status()
        self.assertTrue(status["success"])
        self.assertEqual(status["updated_count"], 2)

        staging_str = str(self.staging)
        self.assertIn(
            (
                "systemd-nspawn",
                "-D",
                staging_str,
                "--resolv-conf=copy-host",
                "--bind-ro=/etc/pacman.d/mirrorlist",
                "pacman",
                "-Syu",
                "--noconfirm",
            ),
            runner.history,
        )
        self.assertIn(("systemd-nspawn", "-D", staging_str, "mkinitcpio", "-P"), runner.history)
        self.assertIn(
            ("btrfs", "subvolume", "snapshot", str(self.golden), staging_str), runner.history
        )

        # lock released again after success
        with self.lock.open("a+") as handle:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)

    def test_stale_staging_is_cleaned_first(self) -> None:
        self.staging.mkdir()
        (self.staging / "junk.txt").write_text("leftover", encoding="utf-8")
        runner = UpdaterRunner()
        result = self._call(runner)
        self.assertTrue(result.success)
        delete = ("btrfs", "subvolume", "delete", str(self.staging))
        snapshot = ("btrfs", "subvolume", "snapshot", str(self.golden), str(self.staging))
        self.assertLess(runner.history.index(delete), runner.history.index(snapshot))
        self.assertFalse((self.golden / "junk.txt").exists())

    def test_lock_contention_raises_and_touches_nothing(self) -> None:
        self.lock.parent.mkdir(parents=True, exist_ok=True)
        with self.lock.open("a+") as held:
            fcntl.flock(held.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            with self.assertRaises(UpdateLockedError) as ctx:
                self._call(UpdaterRunner())
        self.assertEqual(ctx.exception.code, "UPDATER_LOCKED")
        self.assertIsInstance(ctx.exception, PackageError)
        self.assertFalse(self.staging.exists())
        self.assertFalse(self.previous.exists())
        self.assertEqual((self.golden / "boot" / "vmlinuz-linux").read_text(), "old kernel")
        self.assertFalse((self.persist / ".state" / "updater_status.json").exists())

    def test_nspawn_failure_cleans_staging_and_keeps_golden(self) -> None:
        runner = UpdaterRunner(fail_nspawn=True)
        with self.assertRaises(UpdateFailedError) as ctx:
            self._call(runner)
        self.assertEqual(ctx.exception.code, "OFFLINE_UPDATE_FAILED")
        self.assertIsInstance(ctx.exception.__cause__, CommandError)

        self.assertFalse(self.staging.exists())
        self.assertFalse(self.previous.exists())
        self.assertTrue(self.golden.is_dir())
        self.assertEqual((self.golden / "boot" / "vmlinuz-linux").read_text(), "old kernel")
        self.assertEqual((self.boot / "vmlinuz-linux").read_text(), "old kernel")
        self.assertFalse((self.boot / "vmlinuz-linux.bak").exists())

        status = self._status()
        self.assertFalse(status["success"])
        self.assertTrue(status["message"])

    def test_verification_failure_restores_copied_boot_files(self) -> None:
        # staged initramfs is empty and the real boot dir lacks an initramfs:
        # verification must fail and the copied vmlinuz must be reverted.
        for name in BOOT_ARTIFACTS:
            (self.boot / name).unlink()
        runner = UpdaterRunner(empty_initramfs=True)
        with self.assertRaises(UpdateFailedError):
            self._call(runner)
        self.assertFalse(self.staging.exists())
        self.assertFalse((self.boot / "vmlinuz-linux").exists())
        self.assertFalse((self.boot / "initramfs-linux.img").exists())
        self.assertTrue(self.golden.is_dir())
        self.assertFalse(self._status()["success"])


if __name__ == "__main__":
    unittest.main()

"""Tests for the pure-Python Stow-compatible dotfile engine."""

from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path, PurePosixPath
from typing import Mapping, Sequence
from unittest import mock

from ephemeros import dotfiles
from ephemeros.dotfiles import (
    ACTIVE_DOTS_FILENAME,
    DESKTOP_DAEMONS,
    HYPRLAND_SIGNATURE_ENV,
    NIRI_SOCKET_ENV,
    DotfileApplyResult,
    DotfileConflict,
    DotfileConflictError,
    DotfileDiff,
    apply_dots,
    diff_dots,
    plan_stow_links,
    reload_desktop,
    reset_dots,
)
from ephemeros.runner import CommandResult, DryRunRunner, EphemerosError


class FakeRunner:
    """Command double that records argv and answers ``pgrep`` from *running*."""

    def __init__(self, *, running: Sequence[str] = ()) -> None:
        self.running = set(running)
        self.history: list[tuple[str, ...]] = []
        self.envs: list[Mapping[str, str] | None] = []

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
        self.envs.append(env)
        if command[:2] == ("pgrep", "-x"):
            return CommandResult(command, 0 if command[2] in self.running else 1, "", "")
        return CommandResult(command, 0, "", "")

    def commands_named(self, binary: str) -> list[tuple[str, ...]]:
        return [command for command in self.history if command[0] == binary]


def write_file(path: Path, text: str = "content\n") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


class DotfileTestCase(unittest.TestCase):
    """Shared temp ``$HOME`` / preset / state scaffolding."""

    def setUp(self) -> None:
        holder = tempfile.TemporaryDirectory(prefix="ephemeros-dots-")
        self.addCleanup(holder.cleanup)
        self.base = Path(holder.name)
        self.home = self.base / "home"
        self.state = self.base / "state"
        self.presets = self.base / "presets"
        self.home.mkdir()
        self.state.mkdir()
        self.presets.mkdir()

    def make_preset(self, name: str, files: Mapping[str, str] | None = None) -> Path:
        root = self.presets / name
        for rel, text in (files or {}).items():
            write_file(root / "dots" / rel, text)
        write_file(root / "preset.yaml", f"name: {name}\n")
        return root

    def read_state(self) -> dict:
        payload = (self.state / ACTIVE_DOTS_FILENAME).read_text(encoding="utf-8")
        return json.loads(payload)

    def apply(self, preset_dir: Path, **kwargs):
        kwargs.setdefault("reload_hyprland", False)
        return apply_dots(preset_dir, self.home, self.state, **kwargs)

    def temp_link_leftovers(self, directory: Path) -> list[Path]:
        return sorted(path for path in directory.iterdir() if ".tmp-link" in path.name)


class PlanStowLinksTests(DotfileTestCase):
    def test_plans_every_package_into_home_relative_links(self) -> None:
        preset = self.make_preset(
            "work",
            {
                "git/.gitconfig": "[user]\n",
                "hypr/.config/hypr/hyprland.conf": "bind SUPER,RETURN\n",
                "hypr/.config/hypr/environment": "export XCURSOR_SIZE=24\n",
                "kitty/.config/kitty/kitty.conf": "font_size 11.0\n",
            },
        )

        plan = plan_stow_links(preset, self.home)

        self.assertEqual(
            set(plan),
            {
                self.home / ".gitconfig",
                self.home / ".config/hypr/hyprland.conf",
                self.home / ".config/hypr/environment",
                self.home / ".config/kitty/kitty.conf",
            },
        )
        self.assertEqual(
            plan[self.home / ".config/hypr/hyprland.conf"],
            preset / "dots/hypr/.config/hypr/hyprland.conf",
        )
        self.assertEqual(list(plan), sorted(plan, key=str))
        # preset.yaml is metadata, never a dot-package
        self.assertNotIn(self.home / "preset.yaml", plan)

    def test_packages_argument_restricts_the_plan(self) -> None:
        preset = self.make_preset(
            "work",
            {
                "git/.gitconfig": "[user]\n",
                "hypr/.config/hypr/hyprland.conf": "bind\n",
            },
        )

        plan = plan_stow_links(preset, self.home, ["git"])

        self.assertEqual(list(plan), [self.home / ".gitconfig"])
        with self.assertRaises(EphemerosError) as ctx:
            plan_stow_links(preset, self.home, ["git", "waybar"])
        self.assertEqual(ctx.exception.code, "DOT_PACKAGE_NOT_FOUND")

    def test_falls_back_to_preset_subdirectories_without_dots(self) -> None:
        preset = self.presets / "bare"
        write_file(preset / "hypr/.config/hypr/hyprland.conf", "bind\n")
        write_file(preset / "git/.gitignore", "build\n")
        write_file(preset / "preset.yaml", "name: bare\n")
        write_file(preset / ".git/config", "[core]\n")

        plan = plan_stow_links(preset, self.home)

        self.assertEqual(
            set(plan),
            {
                self.home / ".config/hypr/hyprland.conf",
                self.home / ".gitignore",
            },
        )

    def test_links_symlinked_files_and_directories_as_whole(self) -> None:
        preset = self.make_preset("work", {"foot/.config/foot/foot.conf": "term=xterm\n"})
        shared = preset / "themes"
        write_file(shared / "nord.conf", "bg=0x2e3440\n")
        link = preset / "dots/foot/.config/foot/themes"
        link.parent.mkdir(parents=True, exist_ok=True)
        os.symlink("../../../../themes", str(link))

        plan = plan_stow_links(preset, self.home)

        self.assertEqual(
            set(plan),
            {
                self.home / ".config/foot/foot.conf",
                self.home / ".config/foot/themes",
            },
        )
        self.assertEqual(plan[self.home / ".config/foot/themes"], link)

    def test_rejects_dot_packages_that_escape_the_dots_root(self) -> None:
        preset = self.make_preset("work", {"hypr/.config/hypr/hyprland.conf": "bind\n"})
        write_file(self.base / "evil/.ssh/id_ed25519", "secret\n")

        for name in ("../evil", "/etc", ".."):
            with self.subTest(package=name):
                with self.assertRaises(DotfileConflictError) as ctx:
                    plan_stow_links(preset, self.home, [name])
                self.assertEqual(ctx.exception.code, "PATH_TRAVERSAL")
                self.assertEqual(ctx.exception.conflicts[0].reason, "path_traversal")

    def test_rejects_home_relative_paths_that_escape(self) -> None:
        with self.assertRaises(DotfileConflictError) as ctx:
            dotfiles._destination(self.home, PurePosixPath("../outside"), "hypr")
        self.assertEqual(ctx.exception.code, "PATH_TRAVERSAL")
        self.assertEqual(ctx.exception.conflicts[0].target, self.base / "outside")

        with self.assertRaises(DotfileConflictError) as ctx:
            dotfiles._destination(self.home, PurePosixPath(".config"), "hypr")
        self.assertEqual(ctx.exception.conflicts[0].reason, "path_traversal")

    def test_duplicate_destination_across_packages_conflicts(self) -> None:
        preset = self.make_preset(
            "work",
            {
                "hypr/.config/hypr/hyprland.conf": "bind\n",
                "hypr-alt/.config/hypr/hyprland.conf": "bind ALT,RETURN\n",
            },
        )

        with self.assertRaises(DotfileConflictError) as ctx:
            plan_stow_links(preset, self.home)
        error = ctx.exception
        self.assertEqual(error.code, "DOTFILE_CONFLICT")
        self.assertEqual(
            error.conflicts,
            [DotfileConflict(self.home / ".config/hypr/hyprland.conf", "regular_file")],
        )

    def test_missing_preset_directory_raises(self) -> None:
        with self.assertRaises(EphemerosError) as ctx:
            plan_stow_links(self.presets / "ghost", self.home)
        self.assertEqual(ctx.exception.code, "PRESET_NOT_FOUND")


class ApplyDotsTests(DotfileTestCase):
    def test_links_files_and_records_state(self) -> None:
        preset = self.make_preset(
            "work",
            {
                "hypr/.config/hypr/hyprland.conf": "bind SUPER,RETURN\n",
                "git/.gitconfig": "[user]\nname = alex\n",
            },
        )

        result = self.apply(preset)

        self.assertIsInstance(result, DotfileApplyResult)
        self.assertEqual(result.preset, "work")
        link = self.home / ".config/hypr/hyprland.conf"
        self.assertTrue(link.is_symlink())
        self.assertEqual(link.read_text(encoding="utf-8"), "bind SUPER,RETURN\n")
        self.assertEqual(set(result.linked), {link, self.home / ".gitconfig"})
        self.assertEqual(result.removed, [])
        self.assertEqual(result.backed_up, [])
        self.assertEqual(result.reloaded_components, [])

        state = self.read_state()
        self.assertEqual(state["active_preset"], "work")
        self.assertEqual(
            state["links"],
            {
                str(link): str(preset / "dots/hypr/.config/hypr/hyprland.conf"),
                str(self.home / ".gitconfig"): str(preset / "dots/git/.gitconfig"),
            },
        )
        self.assertEqual(state["backups"], {})

    def test_reapply_is_idempotent_and_leaves_no_temp_symlinks(self) -> None:
        preset = self.make_preset("work", {"hypr/.config/hypr/hyprland.conf": "bind\n"})
        link = self.home / ".config/hypr/hyprland.conf"

        self.apply(preset)
        result = self.apply(preset)

        self.assertEqual(result.backed_up, [])
        self.assertEqual(result.removed, [])
        self.assertEqual(result.linked, [link])
        self.assertTrue(link.is_symlink())
        self.assertEqual(self.temp_link_leftovers(link.parent), [])
        self.assertEqual([path.name for path in link.parent.iterdir()], ["hyprland.conf"])

    def test_temp_symlink_is_created_beside_the_destination(self) -> None:
        preset = self.make_preset("work", {"hypr/.config/hypr/hyprland.conf": "bind\n"})
        link = self.home / ".config/hypr/hyprland.conf"
        real_symlink = os.symlink
        created: list[Path] = []

        def record(target: str, new_link: str, *args, **kwargs) -> None:
            created.append(Path(new_link))
            real_symlink(target, new_link, *args, **kwargs)

        with mock.patch("os.symlink", side_effect=record):
            self.apply(preset)

        self.assertEqual(len(created), 1)
        self.assertEqual(created[0].parent, link.parent)
        self.assertTrue(created[0].name.startswith(".hyprland.conf."))
        self.assertTrue(created[0].name.endswith(".tmp-link"))
        self.assertEqual(self.temp_link_leftovers(link.parent), [])

    def test_backup_policy_moves_conflicting_regular_file(self) -> None:
        preset = self.make_preset("work", {"git/.gitconfig": "[user]\nname = preset\n"})
        target = write_file(self.home / ".gitconfig", "[user]\nname = mine\n")

        result = self.apply(preset)

        self.assertTrue(target.is_symlink())
        self.assertEqual(target.read_text(encoding="utf-8"), "[user]\nname = preset\n")
        self.assertEqual(len(result.backed_up), 1)
        destination, backup = result.backed_up[0]
        self.assertEqual(destination, target)
        self.assertEqual(backup.read_text(encoding="utf-8"), "[user]\nname = mine\n")
        self.assertEqual(backup.parent, self.state / "backups/work")
        self.assertEqual(self.read_state()["backups"], {str(target): str(backup)})

    def test_backup_policy_parks_directories_and_foreign_symlinks(self) -> None:
        preset = self.make_preset(
            "work",
            {
                "foot/.config/foot/foot.conf": "term=xterm\n",
                "kitty/.config/kitty/kitty.conf": "font_size 11.0\n",
            },
        )
        themes = preset / "themes"
        write_file(themes / "nord.conf", "bg=0x2e3440\n")
        package_themes = preset / "dots/foot/.config/foot/themes"
        package_themes.parent.mkdir(parents=True, exist_ok=True)
        os.symlink("../../../../themes", str(package_themes))

        # the user already has a real directory and a foreign symlink there
        user_dir = self.home / ".config/foot/themes"
        write_file(user_dir / "mine.css", "old\n")
        foreign = self.home / ".config/kitty/kitty.conf"
        write_file(self.base / "elsewhere/kitty.conf", "font_size 8.0\n")
        foreign.parent.mkdir(parents=True, exist_ok=True)
        os.symlink(str(self.base / "elsewhere/kitty.conf"), str(foreign))

        result = self.apply(preset)

        self.assertTrue(user_dir.is_symlink())
        self.assertEqual(os.readlink(str(user_dir)), str(package_themes))
        self.assertTrue(foreign.is_symlink())
        kitty_src = preset / "dots/kitty/.config/kitty/kitty.conf"
        self.assertEqual(os.readlink(str(foreign)), str(kitty_src))
        parked = {str(dst): src for dst, src in result.backed_up}
        self.assertEqual(set(parked), {str(user_dir), str(foreign)})
        self.assertTrue((Path(parked[str(user_dir)]) / "mine.css").is_file())
        self.assertTrue(Path(parked[str(foreign)]).is_symlink())

    def test_fail_policy_classifies_directory_conflicts(self) -> None:
        preset = self.make_preset("work", {"foot/.config/foot/foot.conf": "term=xterm\n"})
        write_file(preset / "shared-themes/nord.conf", "bg=1\n")
        package_themes = preset / "dots/foot/.config/foot/themes"
        package_themes.parent.mkdir(parents=True, exist_ok=True)
        os.symlink("../../../../shared-themes", str(package_themes))
        occupied = write_file(self.home / ".config/foot/themes/keep.txt", "mine\n")

        with self.assertRaises(DotfileConflictError) as ctx:
            self.apply(preset, conflict_policy="fail")

        self.assertEqual(
            ctx.exception.conflicts,
            [DotfileConflict(self.home / ".config/foot/themes", "directory")],
        )
        self.assertTrue(occupied.is_file())
        self.assertFalse((self.home / ".config/foot/foot.conf").exists())

    def test_fail_policy_aborts_before_mutating_anything(self) -> None:
        preset = self.make_preset(
            "work",
            {
                "git/.gitconfig": "[user]\nname = preset\n",
                "hypr/.config/hypr/hyprland.conf": "bind\n",
            },
        )
        occupied = write_file(self.home / ".gitconfig", "mine\n")

        with self.assertRaises(DotfileConflictError) as ctx:
            self.apply(preset, conflict_policy="fail")

        self.assertEqual(ctx.exception.conflicts, [DotfileConflict(occupied, "regular_file")])
        self.assertEqual(occupied.read_text(encoding="utf-8"), "mine\n")
        self.assertFalse(occupied.is_symlink())
        self.assertFalse((self.home / ".config/hypr/hyprland.conf").exists())
        self.assertFalse((self.home / ".config/hypr").exists())
        self.assertFalse((self.state / ACTIVE_DOTS_FILENAME).exists())

    def test_fail_policy_tolerates_its_own_previous_links(self) -> None:
        preset = self.make_preset("work", {"git/.gitconfig": "[user]\n"})
        self.apply(preset)

        result = self.apply(preset, conflict_policy="fail")

        self.assertTrue((self.home / ".gitconfig").is_symlink())
        self.assertEqual(result.backed_up, [])

    def test_overwrite_policy_discards_conflicts(self) -> None:
        preset = self.make_preset("work", {"git/.gitconfig": "[user]\nname = preset\n"})
        target = write_file(self.home / ".gitconfig", "mine\n")

        result = self.apply(preset, conflict_policy="overwrite")

        self.assertTrue(target.is_symlink())
        self.assertEqual(result.backed_up, [])
        self.assertEqual(self.read_state()["backups"], {})
        self.assertFalse((self.state / "backups/work/.gitconfig").exists())

    def test_switching_presets_removes_stale_links_and_prunes_empty_dirs(self) -> None:
        preset_a = self.make_preset(
            "coding",
            {
                "hypr/.config/hypr/hyprland.conf": "bind SUPER,RETURN\n",
                "hypr/.config/hypr/environment": "export A=1\n",
                "wezterm/.config/wezterm/config.lua": "return {}\n",
            },
        )
        preset_b = self.make_preset(
            "plain", {"kitty/.config/kitty/kitty.conf": "font_size 11\n"}
        )
        write_file(self.home / ".config/wezterm/manual.txt", "keep me\n")

        self.apply(preset_a)
        self.assertTrue((self.home / ".config/wezterm/config.lua").is_symlink())
        result = self.apply(preset_b)

        self.assertEqual(
            set(result.removed),
            {
                self.home / ".config/hypr/hyprland.conf",
                self.home / ".config/hypr/environment",
                self.home / ".config/wezterm/config.lua",
            },
        )
        self.assertFalse((self.home / ".config/hypr").exists())
        self.assertFalse((self.home / ".gitconfig").exists())
        self.assertTrue((self.home / ".config").is_dir())
        self.assertFalse((self.home / ".config").is_symlink())
        self.assertTrue((self.home / ".config/wezterm").is_dir())
        self.assertTrue((self.home / ".config/wezterm/manual.txt").is_file())
        self.assertTrue((self.home / ".config/kitty/kitty.conf").is_symlink())

        state = self.read_state()
        self.assertEqual(state["active_preset"], "plain")
        self.assertEqual(list(state["links"]), [str(self.home / ".config/kitty/kitty.conf")])

    def test_same_destination_in_new_preset_replaces_link_without_backup(self) -> None:
        preset_a = self.make_preset("a", {"hypr/.config/hypr/hyprland.conf": "from-a\n"})
        preset_b = self.make_preset("b", {"hypr/.config/hypr/hyprland.conf": "from-b\n"})
        link = self.home / ".config/hypr/hyprland.conf"

        self.apply(preset_a)
        result = self.apply(preset_b)

        self.assertEqual(result.backed_up, [])
        self.assertEqual(result.removed, [])
        self.assertEqual(link.read_text(encoding="utf-8"), "from-b\n")
        self.assertEqual(link.readlink(), preset_b / "dots/hypr/.config/hypr/hyprland.conf")

    def test_leaves_untracked_files_and_replaced_links_alone(self) -> None:
        preset_a = self.make_preset("a", {"hypr/.config/hypr/hyprland.conf": "bind\n"})
        neighbour = write_file(self.home / ".config/hypr/userstyle.css", "mine\n")
        self.apply(preset_a)
        hijacked = self.home / ".config/hypr/hyprland.conf"

        result = self.apply(self.make_preset("b", {"git/.gitconfig": "[user]\n"}))

        self.assertEqual(result.removed, [hijacked])
        self.assertEqual(neighbour.read_text(encoding="utf-8"), "mine\n")
        self.assertTrue((self.home / ".config/hypr").is_dir())
        self.assertFalse(os.path.lexists(str(hijacked)))
        self.assertTrue((self.home / ".gitconfig").is_symlink())

    def test_user_replaced_managed_link_is_not_deleted(self) -> None:
        preset_a = self.make_preset("a", {"hypr/.config/hypr/hyprland.conf": "bind\n"})
        self.apply(preset_a)
        taken_over = self.home / ".config/hypr/hyprland.conf"
        taken_over.unlink()
        write_file(taken_over, "hand written\n")

        result = self.apply(self.make_preset("b", {"git/.gitconfig": "[user]\n"}))

        self.assertEqual(result.removed, [])
        self.assertEqual(taken_over.read_text(encoding="utf-8"), "hand written\n")

    def test_apply_triggers_desktop_reload_with_injected_runner(self) -> None:
        preset = self.make_preset("work", {"waybar/.config/waybar/config.jsonc": "{}\n"})
        runner = FakeRunner(running=["waybar"])

        with mock.patch.dict(os.environ, {HYPRLAND_SIGNATURE_ENV: "1234-abc"}):
            result = apply_dots(preset, self.home, self.state, runner=runner)

        self.assertEqual(result.reloaded_components, ["hyprland", "waybar"])
        self.assertEqual(runner.commands_named("hyprctl"), [("hyprctl", "reload")])
        self.assertTrue((self.home / ".config/waybar/config.jsonc").is_symlink())

    def test_invalid_conflict_policy_raises(self) -> None:
        preset = self.make_preset("work", {"git/.gitconfig": "[user]\n"})

        with self.assertRaises(EphemerosError) as ctx:
            self.apply(preset, conflict_policy="yolo")
        self.assertEqual(ctx.exception.code, "INVALID_CONFLICT_POLICY")


class ResetDotsTests(DotfileTestCase):
    def test_removes_links_and_restores_backed_up_files(self) -> None:
        preset = self.make_preset("work", {"git/.gitconfig": "[user]\nname = preset\n"})
        original = write_file(self.home / ".gitconfig", "[user]\nname = mine\n")
        backup = self.apply(preset).backed_up[0][1]

        result = reset_dots(self.home, self.state, reload_hyprland=False)

        self.assertEqual(result.preset, "")
        self.assertEqual(result.linked, [])
        self.assertEqual(result.removed, [original])
        self.assertEqual(result.backed_up, [(original, backup)])
        self.assertFalse(original.is_symlink())
        self.assertEqual(original.read_text(encoding="utf-8"), "[user]\nname = mine\n")
        self.assertFalse(os.path.lexists(str(backup)))

        state = self.read_state()
        self.assertIsNone(state["active_preset"])
        self.assertEqual(state["links"], {})
        self.assertEqual(state["backups"], {})

    def test_prunes_leaf_dirs_but_never_home_or_config(self) -> None:
        preset = self.make_preset("work", {"hypr/.config/hypr/hyprland.conf": "bind\n"})
        self.apply(preset)

        reset_dots(self.home, self.state, reload_hyprland=False)

        self.assertFalse((self.home / ".config/hypr").exists())
        self.assertTrue((self.home / ".config").is_dir())
        self.assertFalse((self.home / ".config").is_symlink())
        self.assertTrue(self.home.is_dir())

    def test_reset_without_restore_keeps_backup_on_disk(self) -> None:
        preset = self.make_preset("work", {"git/.gitconfig": "[user]\nname = preset\n"})
        original = write_file(self.home / ".gitconfig", "mine\n")
        backup = self.apply(preset).backed_up[0][1]

        result = reset_dots(self.home, self.state, restore_backups=False, reload_hyprland=False)

        self.assertEqual(result.removed, [original])
        self.assertEqual(result.backed_up, [])
        self.assertFalse(os.path.lexists(str(original)))
        self.assertTrue(backup.is_file())
        self.assertEqual(backup.read_text(encoding="utf-8"), "mine\n")

    def test_reset_refuses_to_clobber_files_the_user_created(self) -> None:
        preset = self.make_preset(
            "work",
            {
                "git/.gitconfig": "[user]\nname = preset\n",
                "hypr/.config/hypr/hyprland.conf": "bind\n",
            },
        )
        target = write_file(self.home / ".gitconfig", "mine\n")
        self.apply(preset)
        # the user dropped our symlink and wrote their own config in its place
        target.unlink()
        fresh = write_file(target, "brand new\n")

        with self.assertRaises(DotfileConflictError) as ctx:
            reset_dots(self.home, self.state, reload_hyprland=False)

        self.assertEqual(ctx.exception.conflicts, [DotfileConflict(fresh, "regular_file")])
        self.assertEqual(fresh.read_text(encoding="utf-8"), "brand new\n")
        # pre-flight abort: nothing else was undone
        self.assertTrue((self.home / ".config/hypr/hyprland.conf").is_symlink())
        self.assertTrue((self.state / ACTIVE_DOTS_FILENAME).exists())

    def test_reset_calls_reload_when_a_session_exists(self) -> None:
        self.apply(self.make_preset("work", {"hypr/.config/hypr/hyprland.conf": "bind\n"}))
        runner = FakeRunner(running=["waybar", "hyprpaper"])

        with mock.patch.dict(os.environ, {HYPRLAND_SIGNATURE_ENV: "7777-hij"}):
            result = reset_dots(self.home, self.state, runner=runner)

        self.assertEqual(result.reloaded_components, ["hyprland", "waybar", "hyprpaper"])
        self.assertEqual(runner.commands_named("hyprctl"), [("hyprctl", "reload")])

    def test_reset_without_state_is_a_noop(self) -> None:
        result = reset_dots(self.home, self.state, reload_hyprland=False)

        self.assertEqual(result.removed, [])
        self.assertEqual(result.backed_up, [])
        self.assertEqual(self.read_state()["links"], {})


class DiffDotsTests(DotfileTestCase):
    def test_empty_state_reports_nothing(self) -> None:
        diff = diff_dots(self.home, self.state)

        self.assertIsInstance(diff, DotfileDiff)
        self.assertEqual(
            diff,
            DotfileDiff(
                active_preset=None,
                active_links={},
                broken_links=[],
                modified_targets=[],
            ),
        )

    def test_detects_broken_links_and_manually_replaced_targets(self) -> None:
        preset = self.make_preset(
            "work",
            {
                "hypr/.config/hypr/hyprland.conf": "bind\n",
                "kitty/.config/kitty/kitty.conf": "font_size 11\n",
                "git/.gitconfig": "[user]\n",
            },
        )
        self.apply(preset)
        hypr = self.home / ".config/hypr/hyprland.conf"
        kitty = self.home / ".config/kitty/kitty.conf"
        git = self.home / ".gitconfig"

        (preset / "dots/hypr/.config/hypr/hyprland.conf").unlink()
        kitty.unlink()
        write_file(kitty, "font_size 6.0\n")
        git.unlink()
        write_file(self.base / "other-gitconfig", "[alias]\n")
        os.symlink(str(self.base / "other-gitconfig"), str(git))

        diff = diff_dots(self.home, self.state)

        self.assertEqual(diff.active_preset, "work")
        self.assertEqual(len(diff.active_links), 3)
        self.assertEqual(diff.broken_links, [str(hypr)])
        self.assertEqual(sorted(diff.modified_targets), sorted([str(kitty), str(git)]))

    def test_healthy_state_reports_no_drift(self) -> None:
        self.apply(self.make_preset("work", {"hypr/.config/hypr/hyprland.conf": "bind\n"}))

        diff = diff_dots(self.home, self.state)

        self.assertEqual(diff.broken_links, [])
        self.assertEqual(diff.modified_targets, [])
        self.assertEqual(
            list(diff.active_links), [str(self.home / ".config/hypr/hyprland.conf")]
        )

    def test_corrupt_state_is_reported(self) -> None:
        write_file(self.state / ACTIVE_DOTS_FILENAME, "{not json\n")

        with self.assertRaises(EphemerosError) as ctx:
            diff_dots(self.home, self.state)
        self.assertEqual(ctx.exception.code, "DOTFILE_STATE_INVALID")


class ReloadDesktopTests(DotfileTestCase):
    def test_skips_hyprctl_without_a_hyprland_session(self) -> None:
        runner = FakeRunner(running=list(DESKTOP_DAEMONS))

        with mock.patch.dict(os.environ, {}, clear=True):
            reloaded = reload_desktop(runner)

        self.assertEqual(reloaded, [])
        self.assertEqual(runner.history, [])

    def test_empty_signature_is_treated_as_no_session(self) -> None:
        runner = FakeRunner(running=list(DESKTOP_DAEMONS))

        reloaded = reload_desktop(runner, env={HYPRLAND_SIGNATURE_ENV: ""})

        self.assertEqual(reloaded, [])
        self.assertEqual(runner.history, [])

    def test_reloads_and_restarts_only_running_daemons(self) -> None:
        runner = FakeRunner(running=["waybar", "swaybg"])

        reloaded = reload_desktop(runner, env={HYPRLAND_SIGNATURE_ENV: "14872-abc"})

        self.assertEqual(reloaded, ["hyprland", "waybar", "swaybg"])
        self.assertEqual(runner.commands_named("hyprctl"), [("hyprctl", "reload")])
        self.assertEqual(
            runner.commands_named("pgrep"),
            [("pgrep", "-x", daemon) for daemon in DESKTOP_DAEMONS],
        )
        self.assertEqual(
            runner.commands_named("pkill"),
            [("pkill", "-x", "waybar"), ("pkill", "-x", "swaybg")],
        )
        self.assertEqual(
            runner.commands_named("sh"),
            [
                ("sh", "-c", "nohup waybar >/dev/null 2>&1 &"),
                ("sh", "-c", "nohup swaybg >/dev/null 2>&1 &"),
            ],
        )

    def test_uses_process_environment_when_env_is_omitted(self) -> None:
        runner = FakeRunner(running=["hyprpaper"])

        with mock.patch.dict(os.environ, {HYPRLAND_SIGNATURE_ENV: "9999-xyz"}):
            reloaded = reload_desktop(runner)

        self.assertEqual(reloaded, ["hyprland", "hyprpaper"])

    def test_dry_run_runner_reports_full_reload(self) -> None:
        runner = DryRunRunner()

        reloaded = reload_desktop(runner, env={HYPRLAND_SIGNATURE_ENV: "1-1"})

        self.assertEqual(reloaded, ["hyprland", *DESKTOP_DAEMONS])
        self.assertEqual(len(runner.history), 1 + 3 * len(DESKTOP_DAEMONS))


VARIANT_PRESET_YAML = """name: aurorae
dot_packages:
  - git
shell_variants:
  lucid:
    session: hyprland
    dot_packages: [hypr, waybar]
  caelestia:
    session: hyprland
    dot_packages: [hypr, caelestia]
  niri:
    session: niri
    dot_packages: [niri]
"""


class VariantApplyTests(DotfileTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.preset = self.presets / "aurorae"
        for rel, text in {
            "hypr/.config/hypr/hyprland.conf": "bind SUPER,RETURN\n",
            "waybar/.config/waybar/config.jsonc": "{}\n",
            "caelestia/.config/caelestia-dots/settings.conf": "wallpaper = north.png\n",
            "niri/.config/niri/config.kdl": "log-path {}\n",
            "git/.gitconfig": "[user]\n",
        }.items():
            write_file(self.preset / "dots" / rel, text)
        write_file(self.preset / "preset.yaml", VARIANT_PRESET_YAML)

    def test_variant_links_only_its_own_packages(self) -> None:
        result = self.apply(self.preset, variant="lucid")

        self.assertEqual(result.variant, "lucid")
        self.assertEqual(
            set(result.linked),
            {
                self.home / ".config/hypr/hyprland.conf",
                self.home / ".config/waybar/config.jsonc",
            },
        )
        self.assertFalse((self.home / ".config/caelestia-dots").exists())
        self.assertFalse((self.home / ".gitconfig").exists())
        self.assertEqual(self.read_state()["active_variant"], "lucid")

    def test_switching_variant_removes_the_previous_links(self) -> None:
        self.apply(self.preset, variant="lucid")

        result = self.apply(self.preset, variant="caelestia")

        self.assertEqual(result.variant, "caelestia")
        self.assertEqual(result.removed, [self.home / ".config/waybar/config.jsonc"])
        self.assertTrue((self.home / ".config/hypr/hyprland.conf").is_symlink())
        self.assertTrue(
            (self.home / ".config/caelestia-dots/settings.conf").is_symlink()
        )
        self.assertEqual(self.read_state()["active_variant"], "caelestia")

    def test_niri_variant_links_the_niri_package(self) -> None:
        result = self.apply(self.preset, variant="niri")

        self.assertEqual(result.variant, "niri")
        self.assertEqual(result.linked, [self.home / ".config/niri/config.kdl"])
        self.assertEqual(self.read_state()["active_variant"], "niri")

    def test_unknown_variant_raises_before_touching_anything(self) -> None:
        with self.assertRaises(EphemerosError) as ctx:
            self.apply(self.preset, variant="ghost")

        self.assertEqual(ctx.exception.code, "SHELL_VARIANT_NOT_FOUND")
        self.assertIn("shell variant 'ghost' not found in preset aurorae", str(ctx.exception))
        self.assertFalse((self.home / ".config").exists())
        self.assertFalse((self.state / ACTIVE_DOTS_FILENAME).exists())

    def test_explicit_packages_override_the_variant_selection(self) -> None:
        result = self.apply(self.preset, variant="lucid", packages=["git"])

        self.assertEqual(result.variant, "lucid")
        self.assertEqual(result.linked, [self.home / ".gitconfig"])
        self.assertEqual(self.read_state()["active_variant"], "lucid")

    def test_without_variant_the_preset_dot_packages_win(self) -> None:
        result = self.apply(self.preset)

        self.assertEqual(result.variant, "")
        self.assertEqual(result.linked, [self.home / ".gitconfig"])
        self.assertEqual(self.read_state()["active_variant"], "")

    def test_diff_and_reset_track_the_active_variant(self) -> None:
        self.apply(self.preset, variant="lucid")
        self.assertEqual(diff_dots(self.home, self.state).active_variant, "lucid")

        reset_dots(self.home, self.state, reload_hyprland=False)

        self.assertEqual(self.read_state()["active_variant"], "")
        self.assertIsNone(diff_dots(self.home, self.state).active_variant)


class ReloadDesktopEnvironmentTests(DotfileTestCase):
    def test_niri_socket_reloads_config_and_restarts_running_daemons(self) -> None:
        runner = FakeRunner(running=["waybar", "swaync", "hyprpaper"])

        reloaded = reload_desktop(runner, env={"NIRI_SOCKET": "/run/user/1000/niri.sock.1"})

        self.assertEqual(reloaded, ["niri", "waybar", "swaync"])
        self.assertEqual(
            runner.commands_named("niri"),
            [("niri", "msg", "action", "load-config-file")],
        )
        self.assertEqual(runner.commands_named("hyprctl"), [])
        self.assertEqual(
            runner.commands_named("pkill"),
            [("pkill", "-x", "waybar"), ("pkill", "-x", "swaync")],
        )
        self.assertEqual(
            runner.commands_named("sh"),
            [
                ("sh", "-c", "nohup waybar >/dev/null 2>&1 &"),
                ("sh", "-c", "nohup swaync >/dev/null 2>&1 &"),
            ],
        )

    def test_kde_desktop_reconfigures_kwin(self) -> None:
        runner = FakeRunner()

        reloaded = reload_desktop(runner, env={"XDG_CURRENT_DESKTOP": "KDE"})

        self.assertEqual(reloaded, ["kde"])
        self.assertEqual(
            runner.history,
            [("qdbus6", "org.kde.KWin", "/KWin", "reconfigure")],
        )

    def test_kde_full_session_also_triggers_kwin_reload(self) -> None:
        runner = FakeRunner()

        reloaded = reload_desktop(runner, env={"KDE_FULL_SESSION": "true"})

        self.assertEqual(reloaded, ["kde"])
        self.assertEqual(len(runner.commands_named("qdbus6")), 1)

    def test_gnome_desktop_appends_without_running_commands(self) -> None:
        runner = FakeRunner(running=list(dotfiles.NIRI_DAEMONS))

        reloaded = reload_desktop(runner, env={"XDG_CURRENT_DESKTOP": "ubuntu:GNOME"})

        self.assertEqual(reloaded, ["gnome"])
        self.assertEqual(runner.history, [])

    def test_nothing_set_returns_empty_with_zero_commands(self) -> None:
        runner = FakeRunner(running=["waybar", "mako"])

        reloaded = reload_desktop(runner, env={})

        self.assertEqual(reloaded, [])
        self.assertEqual(runner.history, [])


class ErrorContractTests(DotfileTestCase):
    def test_conflict_error_defaults(self) -> None:
        conflict = DotfileConflict(self.home, "directory")
        error = dotfiles.DotfileConflictError("boom", conflicts=[conflict])

        self.assertIsInstance(error, EphemerosError)
        self.assertEqual(error.code, "DOTFILE_CONFLICT")
        self.assertEqual(error.conflicts, [conflict])
        self.assertEqual(DotfileConflictError("no conflicts").conflicts, [])
        with self.assertRaises(DotfileConflictError):
            raise error


class OwnerHandoffTests(DotfileTestCase):
    """pkexec applies: every created path must belong to the invoking user."""

    def test_apply_lchowns_links_parents_backups_and_journal(self) -> None:
        preset = self.make_preset(
            "work",
            {
                "hypr/.config/hypr/hyprland.conf": "bind\n",
                "git/.gitconfig": "[user]\n",
            },
        )
        write_file(self.home / ".gitconfig", "mine\n")
        owned: list[tuple[str, int, int]] = []
        with (
            mock.patch("os.geteuid", return_value=0),
            mock.patch("os.lchown", side_effect=lambda p, u, g: owned.append((str(p), u, g))),
        ):
            result = self.apply(preset, owner_ids=(1000, 1000))

        owned_paths = {path for path, _uid, _gid in owned}
        self.assertIn(str(self.home / ".config"), owned_paths)
        self.assertIn(str(self.home / ".config/hypr"), owned_paths)
        self.assertIn(str(self.home / ".config/hypr/hyprland.conf"), owned_paths)
        self.assertIn(str(self.home / ".gitconfig"), owned_paths)
        self.assertIn(str(result.backed_up[0][1]), owned_paths)
        self.assertIn(str(self.state / "backups" / "work"), owned_paths)
        self.assertIn(str(self.state / ACTIVE_DOTS_FILENAME), owned_paths)
        self.assertTrue(all(uid == 1000 and gid == 1000 for _p, uid, gid in owned))

    def test_owner_ids_ignored_when_not_root(self) -> None:
        preset = self.make_preset("work", {"git/.gitconfig": "[user]\n"})

        with mock.patch("os.lchown") as lchown:
            self.apply(preset, owner_ids=(1000, 1000))

        lchown.assert_not_called()

    def test_reset_hands_restored_files_and_journal_back(self) -> None:
        preset = self.make_preset("work", {"git/.gitconfig": "[user]\nname = mine\n"})
        original = write_file(self.home / ".gitconfig", "mine\n")
        self.apply(preset)
        owned: list[tuple[str, int, int]] = []
        with (
            mock.patch("os.geteuid", return_value=0),
            mock.patch("os.lchown", side_effect=lambda p, u, g: owned.append((str(p), u, g))),
        ):
            reset_dots(self.home, self.state, reload_hyprland=False, owner_ids=(1000, 1000))

        owned_paths = {path for path, _uid, _gid in owned}
        self.assertIn(str(original), owned_paths)
        self.assertIn(str(self.state / ACTIVE_DOTS_FILENAME), owned_paths)


class AncestorSymlinkTests(DotfileTestCase):
    """~/.config/hypr being a symlink must never be written through."""

    def setUp(self) -> None:
        super().setUp()
        self.preset = self.make_preset(
            "work", {"hypr/.config/hypr/hyprland.conf": "bind SUPER,RETURN\n"}
        )
        self.outside = self.base / "elsewhere" / "hypr-real"
        self.outside.mkdir(parents=True)
        self.decoy = self.outside / "hyprland.conf"
        self.decoy.write_text("decoy\n", encoding="utf-8")
        self.ancestor = self.home / ".config/hypr"
        self.ancestor.parent.mkdir(parents=True, exist_ok=True)
        self.ancestor.symlink_to(self.outside)

    def test_foreign_symlink_ancestor_is_backed_up_and_replaced(self) -> None:
        result = self.apply(self.preset)

        self.assertTrue(self.ancestor.is_dir())
        self.assertFalse(self.ancestor.is_symlink())
        link = self.home / ".config/hypr/hyprland.conf"
        self.assertTrue(link.is_symlink())
        self.assertEqual(
            os.readlink(str(link)),
            str(self.preset / "dots/hypr/.config/hypr/hyprland.conf"),
        )
        self.assertEqual(self.decoy.read_text(encoding="utf-8"), "decoy\n")
        self.assertIn(str(self.ancestor), [str(dst) for dst, _backup in result.backed_up])
        self.assertIn(str(self.ancestor), self.read_state()["backups"])

    def test_overwrite_policy_drops_the_foreign_symlink(self) -> None:
        result = self.apply(self.preset, conflict_policy="overwrite")

        self.assertTrue(self.ancestor.is_dir())
        self.assertFalse(self.ancestor.is_symlink())
        self.assertEqual(result.backed_up, [])
        self.assertTrue(self.outside.is_dir())  # only the symlink is removed

    def test_fail_policy_aborts_on_the_ancestor(self) -> None:
        with self.assertRaises(DotfileConflictError) as ctx:
            self.apply(self.preset, conflict_policy="fail")

        self.assertEqual(
            ctx.exception.conflicts, [DotfileConflict(self.ancestor, "foreign_symlink")]
        )
        self.assertTrue(self.ancestor.is_symlink())
        self.assertFalse((self.state / ACTIVE_DOTS_FILENAME).exists())

    def test_managed_ancestor_symlink_is_replaced_per_policy(self) -> None:
        write_file(
            self.state / ACTIVE_DOTS_FILENAME,
            json.dumps(
                {
                    "version": 1,
                    "active_preset": "old",
                    "active_variant": "",
                    "links": {str(self.ancestor): str(self.outside)},
                    "backups": {},
                }
            ),
        )

        self.apply(self.preset)

        self.assertTrue(self.ancestor.is_dir())
        self.assertNotIn(str(self.ancestor), self.read_state()["links"])


class EmptyDotPackagesVariantTests(DotfileTestCase):
    EMPTY_YAML = """name: work
default_session: niri
shell_variants:
  focus-niri:
    session: niri
    dot_packages: [niri]
  zsh:
    session: hyprland
    dot_packages: [zsh]
"""

    def setUp(self) -> None:
        super().setUp()
        self.preset = self.presets / "work"
        write_file(self.preset / "dots/niri/.config/niri/config.kdl", "log {}\n")
        write_file(self.preset / "dots/zsh/.zshrc", "starship init zsh\n")

    def test_default_session_variant_is_applied(self) -> None:
        write_file(self.preset / "preset.yaml", self.EMPTY_YAML)

        result = self.apply(self.preset)

        self.assertEqual(result.linked, [self.home / ".config/niri/config.kdl"])
        self.assertEqual(result.variant, "focus-niri")
        self.assertFalse((self.home / ".zshrc").exists())
        self.assertEqual(self.read_state()["active_variant"], "focus-niri")

    def test_first_sorted_variant_wins_without_default_session(self) -> None:
        write_file(
            self.preset / "preset.yaml",
            self.EMPTY_YAML.replace("default_session: niri\n", ""),
        )

        result = self.apply(self.preset)

        self.assertEqual(result.variant, "focus-niri")
        self.assertEqual(result.linked, [self.home / ".config/niri/config.kdl"])

    def test_no_variants_and_no_dot_packages_links_everything(self) -> None:
        write_file(self.preset / "preset.yaml", "name: work\n")

        result = self.apply(self.preset)

        self.assertEqual(
            set(result.linked),
            {self.home / ".config/niri/config.kdl", self.home / ".zshrc"},
        )
        self.assertEqual(result.variant, "")


class PkexecReloadTests(DotfileTestCase):
    def test_hyprland_signature_is_probed_from_runtime_dir(self) -> None:
        base = self.base / "run-user"
        stale = base / "1000" / "hypr" / "999-old"
        fresh = base / "1000" / "hypr" / "12345-abcdef"
        stale.mkdir(parents=True)
        fresh.mkdir(parents=True)
        os.utime(stale, (1_000, 1_000))
        os.utime(fresh, (2_000, 2_000))
        runner = FakeRunner(running=["waybar"])

        with (
            mock.patch("os.geteuid", return_value=0),
            mock.patch.dict(os.environ, {"PKEXEC_UID": "1000"}, clear=True),
            mock.patch.object(dotfiles, "RUNTIME_USER_BASE", base),
        ):
            reloaded = reload_desktop(runner)

        self.assertIn("hyprland", reloaded)
        self.assertEqual(runner.commands_named("hyprctl"), [("hyprctl", "reload")])
        env = runner.envs[0]
        self.assertIsNotNone(env)
        assert env is not None
        self.assertEqual(env[HYPRLAND_SIGNATURE_ENV], "12345-abcdef")
        self.assertEqual(env["XDG_RUNTIME_DIR"], str(base / "1000"))

    def test_niri_socket_is_probed_from_runtime_dir(self) -> None:
        base = self.base / "run-user"
        runtime = base / "1000"
        runtime.mkdir(parents=True)
        older = runtime / "niri.wayland-1.sock"
        newer = runtime / "niri.wayland-2.sock"
        older.write_text("")
        newer.write_text("")
        os.utime(older, (1_000, 1_000))
        os.utime(newer, (2_000, 2_000))
        runner = FakeRunner(running=[])

        with (
            mock.patch("os.geteuid", return_value=0),
            mock.patch.dict(os.environ, {"PKEXEC_UID": "1000"}, clear=True),
            mock.patch.object(dotfiles, "RUNTIME_USER_BASE", base),
        ):
            reloaded = reload_desktop(runner)

        self.assertIn("niri", reloaded)
        env = runner.envs[0]
        self.assertIsNotNone(env)
        assert env is not None
        self.assertEqual(env[NIRI_SOCKET_ENV], str(newer))

    def test_probe_skipped_when_signature_already_present(self) -> None:
        base = self.base / "run-user"
        (base / "1000" / "hypr" / "1-1").mkdir(parents=True)
        runner = FakeRunner()

        with (
            mock.patch("os.geteuid", return_value=0),
            mock.patch.dict(
                os.environ,
                {"PKEXEC_UID": "1000", HYPRLAND_SIGNATURE_ENV: "4242-keep"},
                clear=True,
            ),
            mock.patch.object(dotfiles, "RUNTIME_USER_BASE", base),
        ):
            reloaded = reload_desktop(runner)

        self.assertEqual(reloaded, ["hyprland"])
        self.assertIsNone(runner.envs[0])

    def test_probe_skipped_for_unprivileged_callers(self) -> None:
        base = self.base / "run-user"
        (base / "1000" / "hypr" / "1-1").mkdir(parents=True)
        runner = FakeRunner()

        with (
            mock.patch("os.geteuid", return_value=1000),
            mock.patch.dict(os.environ, {"PKEXEC_UID": "1000"}, clear=True),
            mock.patch.object(dotfiles, "RUNTIME_USER_BASE", base),
        ):
            reloaded = reload_desktop(runner)

        self.assertEqual(reloaded, [])
        self.assertEqual(runner.history, [])

    def test_helper_returns_nothing_without_runtime_dir(self) -> None:
        self.assertEqual(dotfiles._pkexec_session_env({"PKEXEC_UID": "1000"}, self.base), {})


if __name__ == "__main__":  # pragma: no cover
    unittest.main()

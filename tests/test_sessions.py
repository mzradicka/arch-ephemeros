"""Tests for the shared Wayland/X11 session manager."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from typing import Mapping, Sequence
from unittest import mock

from ephemeros import sessions
from ephemeros.dotfiles import ACTIVE_DOTS_FILENAME, apply_dots
from ephemeros.runner import CommandResult, EphemerosError
from ephemeros.sessions import (
    ACTIVE_SESSION_FILENAME,
    DEFAULT_SDDM_CONF_DIR,
    DEFAULT_SDDM_STATE_PATH,
    DEFAULT_WAYLAND_SESSIONS_DIR,
    DEFAULT_X11_SESSIONS_DIR,
    SessionError,
    SessionInfo,
    SessionSwitchResult,
    active_session_path,
    list_sessions,
    switch_session,
)


class FakeRunner:
    """Command double that records argv and answers ``pgrep`` from *running*."""

    def __init__(self, *, running: Sequence[str] = ()) -> None:
        self.running = set(running)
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
        if command[:2] == ("pgrep", "-x"):
            return CommandResult(command, 0 if command[2] in self.running else 1, "", "")
        return CommandResult(command, 0, "", "")

    def commands_named(self, binary: str) -> list[tuple[str, ...]]:
        return [command for command in self.history if command[0] == binary]


def write_file(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def write_desktop(
    directory: Path,
    stem: str,
    name: str,
    exec_cmd: str,
    *,
    desktop_names: Sequence[str] | None = None,
) -> Path:
    lines = [f"[Desktop Entry]\nName={name}\nExec={exec_cmd}\nType=Application"]
    if desktop_names:
        lines.append("DesktopNames=" + ";".join(desktop_names))
    return write_file(directory / f"{stem}.desktop", "\n".join(lines) + "\n")


AURORAE_YAML = """name: aurorae
description: hyprland + niri bundle
default_session: hyprland
sessions:
  - niri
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

PLAIN_YAML = """name: plain
default_session: sway
"""

RETRO_YAML = """name: retro
sessions:
  - i3
shell_variants:
  basic:
    session: i3
    dot_packages: [i3-wm]
"""


class SessionTestCase(unittest.TestCase):
    """Shared config/persist/home scaffolding with two presets and .desktops."""

    def setUp(self) -> None:
        holder = tempfile.TemporaryDirectory(prefix="ephemeros-sessions-")
        self.addCleanup(holder.cleanup)
        self.base = Path(holder.name)
        self.config = self.base / "config"
        self.persist = self.base / "persist"
        self.home = self.base / "home"
        self.state = self.base / "state"
        self.wayland = self.base / "wayland-sessions"
        self.x11 = self.base / "xsessions"
        self.sddm = self.base / "sddm" / "state.conf"
        for directory in (self.config / "presets", self.persist, self.home, self.state):
            directory.mkdir(parents=True)

        write_desktop(self.wayland, "hyprland", "Hyprland", "Hyprland", desktop_names=["Hyprland"])
        write_desktop(self.wayland, "niri", "niri", "niri", desktop_names=["niri"])
        write_desktop(self.x11, "i3", "i3", "i3")

        self.make_preset("aurorae", AURORAE_YAML, {
            "hypr/.config/hypr/hyprland.conf": "bind SUPER,RETURN\n",
            "waybar/.config/waybar/config.jsonc": "{}\n",
            "caelestia/.config/caelestia-dots/settings.conf": "wallpaper = north.png\n",
            "niri/.config/niri/config.kdl": "output {}\n",
        })
        self.make_preset("plain", PLAIN_YAML, {})
        self.make_preset("retro", RETRO_YAML, {"i3-wm/.config/i3/config": "set $mod Mod4\n"})

    def make_preset(self, name: str, yaml_text: str, dots: Mapping[str, str]) -> Path:
        root = self.config / "presets" / name
        write_file(root / "preset.yaml", yaml_text)
        for rel, text in dots.items():
            write_file(root / "dots" / rel, text)
        return root

    def list(self, **kwargs):
        kwargs.setdefault("wayland_dir", self.wayland)
        kwargs.setdefault("x11_dir", self.x11)
        return list_sessions(self.config, self.persist, **kwargs)

    def by_id(self, session_id: str) -> SessionInfo:
        return next(info for info in self.list() if info.id == session_id)

    def switch(self, session_id: str, **kwargs):
        kwargs.setdefault("config_dir", self.config)
        kwargs.setdefault("persist_dir", self.persist)
        kwargs.setdefault("home_dir", self.home)
        kwargs.setdefault("state_dir", self.state)
        kwargs.setdefault("sddm_state_path", self.sddm)
        kwargs.setdefault("wayland_dir", self.wayland)
        kwargs.setdefault("x11_dir", self.x11)
        kwargs.setdefault("reload", False)
        return switch_session(session_id, **kwargs)

    def read_active_session(self) -> str:
        return (self.persist / ".state" / ACTIVE_SESSION_FILENAME).read_text(encoding="utf-8")

    def read_dots_state(self) -> dict:
        return json.loads((self.state / ACTIVE_DOTS_FILENAME).read_text(encoding="utf-8"))


class ListSessionsTests(SessionTestCase):
    def test_merges_installed_desktop_files_with_preset_declarations(self) -> None:
        infos = self.list()

        self.assertEqual([info.id for info in infos], ["hyprland", "i3", "niri", "sway"])

        hyprland = self.by_id("hyprland")
        self.assertTrue(hyprland.installed)
        self.assertEqual(hyprland.session_type, "wayland")
        self.assertEqual(hyprland.exec_cmd, "Hyprland")
        self.assertEqual(hyprland.desktop_names, ["Hyprland"])
        self.assertEqual(hyprland.desktop_file, self.wayland / "hyprland.desktop")
        self.assertEqual(hyprland.presets, ["aurorae"])

        i3 = self.by_id("i3")
        self.assertTrue(i3.installed)
        self.assertEqual(i3.session_type, "x11")
        self.assertEqual(i3.name, "i3")
        self.assertEqual(i3.desktop_names, ["i3"])  # falls back to Name
        self.assertEqual(i3.presets, ["retro"])

        sway = self.by_id("sway")
        self.assertFalse(sway.installed)
        self.assertIsNone(sway.desktop_file)
        self.assertEqual(sway.presets, ["plain"])

    def test_session_declared_by_several_presets_lists_them_all(self) -> None:
        self.make_preset("aurorae-alt", "name: aurorae-alt\ndefault_session: hyprland\n", {})

        self.assertEqual(self.by_id("hyprland").presets, ["aurorae", "aurorae-alt"])

    def test_active_flag_comes_from_persist_state(self) -> None:
        write_file(active_session_path(self.persist), "niri\n")

        self.assertTrue(self.by_id("niri").active)
        self.assertFalse(self.by_id("hyprland").active)

    def test_no_state_marks_nothing_active(self) -> None:
        self.assertEqual([info.id for info in self.list() if info.active], [])

    def test_missing_session_dirs_still_reports_preset_sessions(self) -> None:
        infos = self.list(wayland_dir=self.base / "nowhere", x11_dir=self.base / "nowhere")

        self.assertEqual([info.id for info in infos], ["hyprland", "i3", "niri", "sway"])
        self.assertTrue(all(not info.installed for info in infos))

    def test_malformed_desktop_file_degrades_gracefully(self) -> None:
        write_file(self.wayland / "broken.desktop", "not an ini section\n[[[\n")

        broken = self.by_id("broken")
        self.assertTrue(broken.installed)
        self.assertEqual(broken.name, "Broken")


class SwitchSessionTests(SessionTestCase):
    def test_records_active_session_and_sddm_last_entry(self) -> None:
        result = self.switch("hyprland", apply_dotfiles=False)

        self.assertIsInstance(result, SessionSwitchResult)
        self.assertEqual(result.session, "hyprland")
        self.assertEqual(result.preset, None)
        self.assertTrue(result.installed)
        self.assertEqual(result.state_file, self.persist / ".state" / ACTIVE_SESSION_FILENAME)
        self.assertEqual(self.read_active_session(), "hyprland\n")
        self.assertTrue(result.sddm_updated)
        self.assertEqual(self.sddm.read_text(encoding="utf-8"), "[Last]\nSession=hyprland.desktop\n")
        self.assertEqual(result.dots_linked, [])

    def test_declared_only_session_falls_back_to_the_slug(self) -> None:
        result = self.switch("sway", apply_dotfiles=False)

        self.assertFalse(result.installed)
        self.assertIn("Session=sway.desktop", self.sddm.read_text(encoding="utf-8"))

    def test_applies_explicit_preset_and_variant(self) -> None:
        result = self.switch("hyprland", preset="aurorae", variant="lucid")

        self.assertEqual(result.preset, "aurorae")
        self.assertEqual(result.variant, "lucid")
        self.assertEqual(
            set(result.dots_linked),
            {
                self.home / ".config/hypr/hyprland.conf",
                self.home / ".config/waybar/config.jsonc",
            },
        )
        self.assertTrue((self.home / ".config/hypr/hyprland.conf").is_symlink())
        self.assertFalse((self.home / ".config/niri").exists())
        state = self.read_dots_state()
        self.assertEqual(state["active_preset"], "aurorae")
        self.assertEqual(state["active_variant"], "lucid")

    def test_resolves_the_variant_bound_to_the_session(self) -> None:
        result = self.switch("niri", preset="aurorae")

        self.assertEqual(result.variant, "niri")
        self.assertEqual(result.dots_linked, [self.home / ".config/niri/config.kdl"])

    def test_prefers_the_active_dot_preset_when_it_supports_the_session(self) -> None:
        apply_dots(
            self.config / "presets/aurorae",
            self.home,
            self.state,
            variant="lucid",
            reload_hyprland=False,
        )

        result = self.switch("hyprland")

        self.assertEqual(result.preset, "aurorae")
        self.assertEqual(result.variant, "caelestia")  # first sorted variant for hyprland
        self.assertTrue((self.home / ".config/caelestia-dots/settings.conf").is_symlink())
        self.assertFalse((self.home / ".config/waybar/config.jsonc").exists())

    def test_falls_back_to_the_first_preset_declaring_the_session(self) -> None:
        result = self.switch("i3")

        self.assertEqual(result.preset, "retro")
        self.assertEqual(result.variant, "basic")
        self.assertEqual(result.dots_linked, [self.home / ".config/i3/config"])

    def test_session_without_any_preset_changes_only_the_journal(self) -> None:
        write_desktop(self.wayland, "labwc", "labwc", "labwc")

        result = self.switch("labwc")

        self.assertEqual(result.preset, None)
        self.assertEqual(result.variant, None)
        self.assertEqual(result.dots_linked, [])
        self.assertEqual(self.read_active_session(), "labwc\n")

    def test_unknown_session_raises_and_writes_nothing(self) -> None:
        with self.assertRaises(SessionError) as ctx:
            self.switch("wayfire")

        self.assertEqual(ctx.exception.code, "SESSION_NOT_FOUND")
        self.assertFalse(active_session_path(self.persist).exists())
        self.assertFalse(self.sddm.exists())

    def test_invalid_slug_raises(self) -> None:
        with self.assertRaises(SessionError) as ctx:
            self.switch("Hypr Land")

        self.assertEqual(ctx.exception.code, "SESSION_NOT_FOUND")

    def test_unknown_preset_raises(self) -> None:
        with self.assertRaises(SessionError) as ctx:
            self.switch("hyprland", preset="ghost")

        self.assertEqual(ctx.exception.code, "PRESET_NOT_FOUND")

    def test_unknown_variant_bubbles_up_from_the_dotfile_engine(self) -> None:
        with self.assertRaises(EphemerosError) as ctx:
            self.switch("hyprland", preset="aurorae", variant="ghost")

        self.assertEqual(ctx.exception.code, "SHELL_VARIANT_NOT_FOUND")

    def test_default_sddm_path_is_skipped_when_not_writable(self) -> None:
        with mock.patch("os.access", return_value=False):
            result = self.switch(
                "hyprland",
                apply_dotfiles=False,
                sddm_state_path=DEFAULT_SDDM_STATE_PATH,
            )

        self.assertFalse(result.sddm_updated)
        self.assertFalse(DEFAULT_SDDM_STATE_PATH.exists())
        self.assertEqual(self.read_active_session(), "hyprland\n")

    def test_reload_flag_routes_desktop_restart_commands(self) -> None:
        runner = FakeRunner(running=["waybar"])

        with mock.patch.dict(
            "os.environ", {sessions.dotfiles.HYPRLAND_SIGNATURE_ENV: "42-ab"}, clear=True
        ):
            result = self.switch("hyprland", preset="aurorae", reload=True, runner=runner)

        self.assertEqual(result.reloaded_components, ["hyprland", "waybar"])
        self.assertEqual(runner.commands_named("hyprctl"), [("hyprctl", "reload")])

    def test_reload_without_dotfiles_still_touches_the_desktop(self) -> None:
        runner = FakeRunner(running=["waybar"])

        with mock.patch.dict(
            "os.environ", {sessions.dotfiles.HYPRLAND_SIGNATURE_ENV: "42-ab"}, clear=True
        ):
            result = self.switch("hyprland", apply_dotfiles=False, reload=True, runner=runner)

        self.assertEqual(result.reloaded_components, ["hyprland", "waybar"])
        self.assertEqual(result.dots_linked, [])


    def test_owner_ids_are_forwarded_to_apply_dots(self) -> None:
        with mock.patch.object(sessions, "apply_dots") as fake_apply:
            fake_apply.return_value.linked = [self.home / ".config/niri/config.kdl"]
            fake_apply.return_value.reloaded_components = []
            result = self.switch("niri", preset="aurorae", owner_ids=(1000, 1000))

        self.assertEqual(
            fake_apply.call_args.kwargs["owner_ids"],
            (1000, 1000),
        )
        self.assertEqual(result.dots_linked, [self.home / ".config/niri/config.kdl"])
        self.assertEqual(result.preset, "aurorae")


WORK_INTEGRATED_YAML = """name: work
default_session: hyprland
shell_variants:
  code:
    session: hyprland
    dot_packages: [code]
  focus-niri:
    session: niri
    dot_packages: [niri]
"""


class IntegratedPresetResolutionTests(SessionTestCase):
    """``preset="focus-niri"`` keeps working after being folded into ``work``."""

    def setUp(self) -> None:
        super().setUp()
        self.make_preset(
            "work",
            WORK_INTEGRATED_YAML,
            {
                "code/.gitconfig": "[user]\n",
                "niri/.config/niri/config.kdl": "input {}\n",
            },
        )

    def test_alias_resolves_to_host_preset_and_variant(self) -> None:
        result = self.switch("niri", preset="focus-niri")

        self.assertEqual(result.preset, "work")
        self.assertEqual(result.variant, "focus-niri")
        self.assertEqual(result.dots_linked, [self.home / ".config/niri/config.kdl"])
        state = self.read_dots_state()
        self.assertEqual(state["active_preset"], "work")
        self.assertEqual(state["active_variant"], "focus-niri")

    def test_alias_honours_explicit_variant(self) -> None:
        result = self.switch("niri", preset="focus-niri", variant="code")

        self.assertEqual(result.preset, "work")
        self.assertEqual(result.variant, "code")
        self.assertEqual(result.dots_linked, [self.home / ".gitconfig"])

    def test_alias_without_host_variant_still_preset_not_found(self) -> None:
        self.make_preset("work", "name: work\ndefault_session: hyprland\n", {})

        with self.assertRaises(SessionError) as ctx:
            self.switch("niri", preset="focus-niri")

        self.assertEqual(ctx.exception.code, "PRESET_NOT_FOUND")

    def test_legacy_standalone_preset_directory_still_wins(self) -> None:
        self.make_preset(
            "focus-niri",
            "name: focus-niri\ndefault_session: niri\nshell_variants:\n"
            "  niri:\n    session: niri\n    dot_packages: [niri]\n",
            {"niri/.config/niri/config.kdl": "legacy {}\n"},
        )

        result = self.switch("niri", preset="focus-niri")

        self.assertEqual(result.preset, "focus-niri")
        self.assertEqual(result.variant, "niri")


class SessionDataclassContractTests(unittest.TestCase):
    def test_module_constants(self) -> None:
        self.assertEqual(DEFAULT_WAYLAND_SESSIONS_DIR, Path("/usr/share/wayland-sessions"))
        self.assertEqual(DEFAULT_X11_SESSIONS_DIR, Path("/usr/share/xsessions"))
        self.assertEqual(DEFAULT_SDDM_STATE_PATH, Path("/var/lib/sddm/state.conf"))
        self.assertEqual(DEFAULT_SDDM_CONF_DIR, Path("/etc/sddm.conf.d"))
        self.assertEqual(SessionError("boom").code, "SESSION_ERROR")

    def test_defaults(self) -> None:
        info = SessionInfo(id="hyprland", name="Hyprland", session_type="wayland")
        self.assertIsNone(info.desktop_file)
        self.assertEqual(info.exec_cmd, "")
        self.assertEqual(info.desktop_names, [])
        self.assertFalse(info.installed)
        self.assertEqual(info.presets, [])
        self.assertFalse(info.active)

        result = SessionSwitchResult(session="hyprland")
        self.assertIsNone(result.preset)
        self.assertIsNone(result.variant)
        self.assertFalse(result.installed)
        self.assertEqual(result.dots_linked, [])
        self.assertEqual(result.reloaded_components, [])
        self.assertFalse(result.sddm_updated)


if __name__ == "__main__":  # pragma: no cover
    unittest.main()

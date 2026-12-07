"""Tests for the secret-free blueprint template.

Verifies that ``blueprint-template/`` parses with the real config schemas,
that its dotfiles are valid, and that no personal identity or credential
material leaked into the tree.
"""

from __future__ import annotations

import json
import re
import unittest
from pathlib import Path

from ephemeros.config import (
    load_base_config,
    load_preset_config,
    load_projects_config,
)

REPO_ROOT = Path(__file__).resolve().parent.parent
BLUEPRINT = REPO_ROOT / "blueprint-template"

PRESETS = ("plain-hyprland", "dev-work")

# Strings that must never appear in a published blueprint.
FORBIDDEN_STRINGS = (
    "mzradicka",
    "etchecho-ui",
    "linear",
    "ghp_",
    "github_pat_",
    "private key",
)
# ``account.yaml`` is intentionally listed in .gitignore, so that one file is
# allowed to name it; the guard applies to every other tracked file.
FORBIDDEN_ACCOUNT_REF = "account.yaml"

EMAIL_RE = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")

REQUIRED_PACMAN = (
    "base",
    "linux",
    "btrfs-progs",
    "networkmanager",
    "hyprland",
    "kitty",
    "xdg-desktop-portal-hyprland",
    "polkit",
    "git",
    "github-cli",
    "python",
    "python-yaml",
    "python-pyside6",
    "sudo",
)


def strip_jsonc(text: str) -> str:
    """Remove ``//`` and ``/* */`` comments that live outside JSON strings."""

    out: list[str] = []
    i = 0
    length = len(text)
    in_string = False
    escaped = False
    while i < length:
        char = text[i]
        if in_string:
            out.append(char)
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == '"':
                in_string = False
            i += 1
            continue
        if char == '"':
            in_string = True
            out.append(char)
            i += 1
            continue
        if char == "/" and i + 1 < length and text[i + 1] == "/":
            while i < length and text[i] != "\n":
                i += 1
            continue
        if char == "/" and i + 1 < length and text[i + 1] == "*":
            i += 2
            while i + 1 < length and not (text[i] == "*" and text[i + 1] == "/"):
                i += 1
            i += 2
            continue
        out.append(char)
        i += 1
    return "".join(out)


def configured_files() -> list[Path]:
    return sorted(path for path in BLUEPRINT.rglob("*") if path.is_file())


class BlueprintLayoutTests(unittest.TestCase):
    def test_blueprint_root_exists(self) -> None:
        self.assertTrue(BLUEPRINT.is_dir(), f"missing {BLUEPRINT}")

    def test_expected_files_exist(self) -> None:
        expected = [
            ".gitignore",
            "README.md",
            "base.yaml",
            "projects.yaml",
            "presets/plain-hyprland/preset.yaml",
            "presets/plain-hyprland/dots/hypr/.config/hypr/hyprland.conf",
            "presets/plain-hyprland/dots/waybar/.config/waybar/config.jsonc",
            "presets/plain-hyprland/dots/waybar/.config/waybar/style.css",
            "presets/plain-hyprland/dots/kitty/.config/kitty/kitty.conf",
            "presets/dev-work/preset.yaml",
            "presets/dev-work/dots/hypr/.config/hypr/hyprland.conf",
            "presets/dev-work/dots/waybar/.config/waybar/config.jsonc",
            "presets/dev-work/dots/waybar/.config/waybar/style.css",
            "presets/dev-work/dots/kitty/.config/kitty/kitty.conf",
            "presets/dev-work/dots/git/.gitconfig",
        ]
        for relative in expected:
            with self.subTest(relative=relative):
                self.assertTrue((BLUEPRINT / relative).is_file())

    def test_gitignore_covers_local_state_and_secrets(self) -> None:
        lines = {
            line.strip()
            for line in (BLUEPRINT / ".gitignore").read_text(encoding="utf-8").splitlines()
            if line.strip() and not line.strip().startswith("#")
        }
        for pattern in ("local/", "secrets/", "account.yaml", ".env", ".env.*", "*.key", "*.pem", "hosts.yml"):
            with self.subTest(pattern=pattern):
                self.assertIn(pattern, lines)


class BaseConfigTests(unittest.TestCase):
    def test_base_yaml_loads(self) -> None:
        cfg = load_base_config(BLUEPRINT / "base.yaml")
        self.assertEqual(cfg.version, 1)
        self.assertEqual(cfg.username, "arch")
        self.assertEqual(cfg.hostname, "ephemeros")
        self.assertEqual(cfg.bootloader, "systemd-boot")
        self.assertFalse(cfg.auto_reset)
        self.assertEqual(cfg.default_preset, "plain-hyprland")

    def test_base_packages_and_paths(self) -> None:
        cfg = load_base_config(BLUEPRINT / "base.yaml")
        for package in REQUIRED_PACMAN:
            with self.subTest(package=package):
                self.assertIn(package, cfg.packages.pacman)
        self.assertTrue(cfg.protected_packages)
        self.assertTrue(cfg.permanent_paths)
        self.assertEqual(cfg.packages.aur, [])
        self.assertEqual(cfg.packages.flatpak, [])

    def test_default_preset_exists(self) -> None:
        cfg = load_base_config(BLUEPRINT / "base.yaml")
        self.assertTrue((BLUEPRINT / "presets" / cfg.default_preset / "preset.yaml").is_file())


class ProjectsConfigTests(unittest.TestCase):
    def test_projects_yaml_loads(self) -> None:
        cfg = load_projects_config(BLUEPRINT / "projects.yaml")
        self.assertEqual(cfg.version, 1)
        self.assertTrue(cfg.permanent_paths)
        self.assertEqual(cfg.projects, [])


class PresetConfigTests(unittest.TestCase):
    def test_plain_hyprland_preset(self) -> None:
        cfg = load_preset_config(BLUEPRINT / "presets" / "plain-hyprland")
        self.assertEqual(cfg.name, "plain-hyprland")
        self.assertEqual(cfg.dot_packages, ["hypr", "waybar", "kitty"])
        self.assertTrue(cfg.packages.pacman)
        self.assertEqual(cfg.services, [])

    def test_dev_work_preset(self) -> None:
        cfg = load_preset_config(BLUEPRINT / "presets" / "dev-work")
        self.assertEqual(cfg.name, "dev-work")
        self.assertEqual(cfg.dot_packages, ["hypr", "waybar", "kitty", "git"])
        for package in ("neovim", "tmux", "ripgrep", "fd", "docker"):
            with self.subTest(package=package):
                self.assertIn(package, cfg.packages.pacman)
        self.assertIn("docker.service", cfg.services)

    def test_dot_packages_have_directories(self) -> None:
        for preset in PRESETS:
            preset_dir = BLUEPRINT / "presets" / preset
            cfg = load_preset_config(preset_dir)
            for package in cfg.dot_packages:
                with self.subTest(preset=preset, package=package):
                    package_dir = preset_dir / "dots" / package
                    self.assertTrue(package_dir.is_dir())
                    self.assertTrue(any(package_dir.rglob("*")))


class DotfileContentTests(unittest.TestCase):
    def _hyprland(self, preset: str) -> str:
        return (
            BLUEPRINT
            / "presets"
            / preset
            / "dots"
            / "hypr"
            / ".config"
            / "hypr"
            / "hyprland.conf"
        ).read_text(encoding="utf-8")

    def test_plain_hyprland_bindings(self) -> None:
        conf = self._hyprland("plain-hyprland")
        self.assertIn("$mainMod = SUPER", conf)
        self.assertRegex(conf, r"bind\s*=\s*\$mainMod,\s*Return,\s*exec,\s*\$terminal")
        self.assertRegex(conf, r"bind\s*=\s*\$mainMod,\s*P,\s*exec,\s*ephemeros-ui")
        self.assertRegex(conf, r"bind\s*=\s*\$mainMod,\s*Q,\s*killactive")
        self.assertRegex(conf, r"bind\s*=\s*\$mainMod,\s*M,\s*exit")

    def test_dev_work_bindings_and_workspaces(self) -> None:
        conf = self._hyprland("dev-work")
        self.assertIn("$mainMod = SUPER", conf)
        self.assertRegex(conf, r"bind\s*=\s*\$mainMod,\s*Return,\s*exec,\s*\$terminal")
        self.assertRegex(
            conf, r"bind\s*=\s*\$mainMod\s+SHIFT,\s*E,\s*exec,\s*ephemeros-ui"
        )
        for workspace in range(1, 10):
            with self.subTest(workspace=workspace):
                self.assertIn(f"workspace, {workspace}", conf)

    def test_waybar_jsonc_is_valid_json(self) -> None:
        for preset in PRESETS:
            path = (
                BLUEPRINT
                / "presets"
                / preset
                / "dots"
                / "waybar"
                / ".config"
                / "waybar"
                / "config.jsonc"
            )
            with self.subTest(preset=preset):
                parsed = json.loads(strip_jsonc(path.read_text(encoding="utf-8")))
                self.assertIsInstance(parsed, dict)
                self.assertIn("modules-left", parsed)
                self.assertIn("modules-right", parsed)

    def test_waybar_css_is_non_empty(self) -> None:
        for preset in PRESETS:
            path = (
                BLUEPRINT
                / "presets"
                / preset
                / "dots"
                / "waybar"
                / ".config"
                / "waybar"
                / "style.css"
            )
            with self.subTest(preset=preset):
                css = path.read_text(encoding="utf-8")
                self.assertIn("window#waybar", css)
                self.assertIn("#workspaces", css)

    def test_kitty_configs_are_non_empty(self) -> None:
        for preset in PRESETS:
            path = (
                BLUEPRINT
                / "presets"
                / preset
                / "dots"
                / "kitty"
                / ".config"
                / "kitty"
                / "kitty.conf"
            )
            with self.subTest(preset=preset):
                conf = path.read_text(encoding="utf-8")
                self.assertIn("font_family", conf)
                self.assertIn("map ctrl+shift+c copy_to_clipboard", conf)

    def test_gitconfig_is_generic(self) -> None:
        path = (
            BLUEPRINT
            / "presets"
            / "dev-work"
            / "dots"
            / "git"
            / ".gitconfig"
        )
        text = path.read_text(encoding="utf-8")
        self.assertIn("defaultBranch = main", text)
        self.assertIn("rebase = false", text)
        self.assertNotIn("user.name", text)
        self.assertNotIn("user.email", text)
        self.assertNotRegex(text, r"(?im)^\s*\[user\]")
        self.assertNotRegex(text, r"(?im)^\s*name\s*=")
        self.assertNotRegex(text, r"(?im)^\s*email\s*=")


class SecretGuardTests(unittest.TestCase):
    def test_no_forbidden_strings(self) -> None:
        for path in configured_files():
            relative = path.relative_to(BLUEPRINT)
            text = path.read_text(encoding="utf-8", errors="ignore").lower()
            for needle in FORBIDDEN_STRINGS:
                with self.subTest(file=str(relative), needle=needle):
                    self.assertNotIn(needle, text)
            if relative.as_posix() != ".gitignore":
                with self.subTest(file=str(relative), needle=FORBIDDEN_ACCOUNT_REF):
                    self.assertNotIn(FORBIDDEN_ACCOUNT_REF, text)

    def test_no_email_addresses(self) -> None:
        for path in configured_files():
            text = path.read_text(encoding="utf-8", errors="ignore")
            with self.subTest(file=str(path.relative_to(BLUEPRINT))):
                self.assertIsNone(EMAIL_RE.search(text))

    def test_no_private_key_headers(self) -> None:
        for path in configured_files():
            text = path.read_text(encoding="utf-8", errors="ignore")
            with self.subTest(file=str(path.relative_to(BLUEPRINT))):
                self.assertNotIn("-----BEGIN", text)
                self.assertNotIn("PRIVATE KEY-----", text)


if __name__ == "__main__":
    unittest.main()

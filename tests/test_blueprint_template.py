"""Tests for the secret-free blueprint template.

Verifies that ``blueprint-template/`` parses with the real config schemas,
that its dotfiles are syntactically valid, and that no personal identity or
credential material leaked into the tree.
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

PRESETS = ("casual", "work", "plain-hyprland")

CASUAL_VARIANTS = {
    "ephemeros-dots": {
        "ephemeros-dots",
        "hypr-ephemeros",
        "waybar-ephemeros",
        "fuzzel-ephemeros",
        "swaync-ephemeros",
        "kitty-ephemeros",
        "wlogout-ephemeros",
    },
    "ephemeros-dots-niri": {
        "ephemeros-dots",
        "niri-ephemeros",
        "waybar-ephemeros",
        "fuzzel-ephemeros",
        "swaync-ephemeros",
        "kitty-ephemeros",
        "wlogout-ephemeros",
    },
    "lucid": {"hypr", "waybar", "fuzzel", "swaync", "kitty"},
    "caelestia": {"hypr-caelestia", "kitty"},
    "niri": {"niri", "waybar-niri", "fuzzel", "swaync", "kitty"},
}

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
    "linux-firmware",
    "btrfs-progs",
    "mkinitcpio",
    "systemd",
    "networkmanager",
    "sudo",
    "polkit",
    "git",
    "github-cli",
    "python",
    "python-yaml",
    "pyside6",
    "grub",
    "efibootmgr",
    "sddm",
    "qt6-svg",
    "qt6-virtualkeyboard",
    "qt6-declarative",
    "qt6-5compat",
    "qt6-multimedia",
    "qt6-multimedia-ffmpeg",
    "pipewire",
    "pipewire-pulse",
    "wireplumber",
    "base-devel",
)

INI_SUFFIXES = {".ini", ".kvconfig", ".colors", ".colorscheme", ".profile"}
INI_NAMES = {"kdeglobals", "kwinrc", "konsolerc"}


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


def assert_ini(path: Path) -> None:
    """Lightweight INI/KConfig validation: comments, sections, key=value."""

    for number, raw in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        line = raw.strip()
        if not line or line.startswith("#") or line.startswith(";"):
            continue
        if line.startswith("["):
            if not line.endswith("]") or len(line) < 3:
                raise AssertionError(f"{path}:{number}: malformed section {line!r}")
            continue
        if "=" not in line:
            raise AssertionError(f"{path}:{number}: expected key=value, got {line!r}")
        key = line.split("=", 1)[0].strip()
        if not key:
            raise AssertionError(f"{path}:{number}: empty key in {line!r}")


def assert_braces_balanced(path: Path, *, line_comments: bool = False) -> None:
    """Validate that ``{}`` pair up outside strings (KDL/CSS/hyprland)."""

    text = path.read_text(encoding="utf-8")
    depth = 0
    i = 0
    length = len(text)
    in_string = False
    escaped = False
    while i < length:
        char = text[i]
        if in_string:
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
            i += 1
            continue
        if line_comments and char == "/" and i + 1 < length and text[i + 1] == "/":
            while i < length and text[i] != "\n":
                i += 1
            continue
        if char == "{":
            depth += 1
        elif char == "}":
            depth -= 1
            if depth < 0:
                raise AssertionError(f"{path}: unbalanced closing brace")
        i += 1
    if in_string:
        raise AssertionError(f"{path}: unterminated string")
    if depth != 0:
        raise AssertionError(f"{path}: unbalanced braces (depth={depth})")


def assert_balanced_parens(path: Path) -> None:
    text = path.read_text(encoding="utf-8")
    if text.count("(") != text.count(")"):
        raise AssertionError(f"{path}: unbalanced parentheses")


def is_ini(path: Path) -> bool:
    if path.name == "config" and path.parent.name == "mako":
        return True
    return path.suffix in INI_SUFFIXES or path.name in INI_NAMES


def configured_files() -> list[Path]:
    return sorted(path for path in BLUEPRINT.rglob("*") if path.is_file())


def dot_packages_of(preset: str) -> list[str]:
    preset_dir = BLUEPRINT / "presets" / preset
    return load_preset_config(preset_dir).dot_packages


class BlueprintLayoutTests(unittest.TestCase):
    def test_blueprint_root_exists(self) -> None:
        self.assertTrue(BLUEPRINT.is_dir(), f"missing {BLUEPRINT}")

    def test_expected_files_exist(self) -> None:
        expected = [
            ".gitignore",
            "README.md",
            "base.yaml",
            "projects.yaml",
            # plain-hyprland
            "presets/plain-hyprland/preset.yaml",
            "presets/plain-hyprland/dots/hypr/.config/hypr/hyprland.conf",
            "presets/plain-hyprland/dots/waybar/.config/waybar/config.jsonc",
            "presets/plain-hyprland/dots/waybar/.config/waybar/style.css",
            "presets/plain-hyprland/dots/kitty/.config/kitty/kitty.conf",
            # casual
            "presets/casual/preset.yaml",
            "presets/casual/dots/hypr/.config/hypr/hyprland.conf",
            "presets/casual/dots/hypr-caelestia/.config/hypr/hyprland.conf",
            "presets/casual/dots/hypr-caelestia/.config/caelestia/shell.json",
            "presets/casual/dots/niri/.config/niri/config.kdl",
            "presets/casual/dots/waybar/.config/waybar/config.jsonc",
            "presets/casual/dots/waybar/.config/waybar/style.css",
            "presets/casual/dots/waybar-niri/.config/waybar/config.jsonc",
            "presets/casual/dots/waybar-niri/.config/waybar/style.css",
            "presets/casual/dots/fuzzel/.config/fuzzel/fuzzel.ini",
            "presets/casual/dots/swaync/.config/swaync/config.json",
            "presets/casual/dots/swaync/.config/swaync/style.css",
            "presets/casual/dots/kitty/.config/kitty/kitty.conf",
            # casual ephemeros-dots variants (pre-rendered, scoped packages)
            "presets/casual/dots/ephemeros-dots/.config/ephemeros-dots/wallpaper.png",
            "presets/casual/dots/ephemeros-dots/.config/gtk-3.0/settings.ini",
            "presets/casual/dots/ephemeros-dots/.config/gtk-4.0/gtk.css",
            "presets/casual/dots/hypr-ephemeros/.config/hypr/hyprland.conf",
            "presets/casual/dots/hypr-ephemeros/.config/hypr/hyprland.lua",
            "presets/casual/dots/waybar-ephemeros/.config/waybar/config.jsonc",
            "presets/casual/dots/waybar-ephemeros/.config/waybar/style.css",
            "presets/casual/dots/fuzzel-ephemeros/.config/fuzzel/fuzzel.ini",
            "presets/casual/dots/swaync-ephemeros/.config/swaync/config.json",
            "presets/casual/dots/swaync-ephemeros/.config/swaync/style.css",
            "presets/casual/dots/kitty-ephemeros/.config/kitty/kitty.conf",
            "presets/casual/dots/niri-ephemeros/.config/niri/config.kdl",
            "presets/casual/dots/wlogout-ephemeros/.config/wlogout/layout",
            # work
            "presets/work/preset.yaml",
            "presets/work/dots/plasma/.config/kdeglobals",
            "presets/work/dots/plasma/.config/kwinrc",
            "presets/work/dots/plasma/.local/share/color-schemes/CatppuccinMochaDark.colors",
            "presets/work/dots/kvantum/.config/Kvantum/kvantum.kvconfig",
            "presets/work/dots/kvantum/.config/Kvantum/Catppuccin-Mocha-Blue/Catppuccin-Mocha-Blue.kvconfig",
            "presets/work/dots/konsole/.config/konsolerc",
            "presets/work/dots/konsole/.local/share/konsole/CatppuccinMocha.colorscheme",
            "presets/work/dots/konsole/.local/share/konsole/Ephemeros.profile",
            "presets/work/dots/gnome/.config/dconf/catppuccin-mocha.ini",
            "presets/work/dots/gnome/.config/gtk-4.0/gtk.css",
            "presets/work/dots/gtk/.config/gtk-3.0/settings.ini",
            "presets/work/dots/gtk/.config/gtk-3.0/gtk.css",
            "presets/work/dots/gtk/.config/gtk-4.0/settings.ini",
            "presets/work/dots/kitty/.config/kitty/kitty.conf",
            "presets/work/dots/git/.gitconfig",
            # work integrated the former focus-niri preset as shell variants
            "presets/work/dots/niri/.config/niri/config.kdl",
            "presets/work/dots/waybar-niri/.config/waybar/config.jsonc",
            "presets/work/dots/waybar-niri/.config/waybar/style.css",
            "presets/work/dots/mako/.config/mako/config",
            "presets/work/dots/tmux/.config/tmux/tmux.conf",
            "presets/work/dots/nvim/.config/nvim/init.lua",
        ]
        for relative in expected:
            with self.subTest(relative=relative):
                self.assertTrue((BLUEPRINT / relative).is_file())

    def test_dev_work_preset_removed(self) -> None:
        self.assertFalse((BLUEPRINT / "presets" / "dev-work").exists())

    def test_focus_niri_preset_merged_into_work(self) -> None:
        self.assertFalse((BLUEPRINT / "presets" / "focus-niri").exists())
        cfg = load_preset_config(BLUEPRINT / "presets" / "work")
        self.assertIn("focus-niri", cfg.shell_variants)
        self.assertIn("focus-hyprland", cfg.shell_variants)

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
        self.assertEqual(cfg.bootloader, "grub")
        self.assertEqual(cfg.grub_theme_mode, "preset-sync")
        self.assertEqual(cfg.sddm_theme, "astronaut")
        self.assertEqual(cfg.theme_palette, "nordic-frost")
        self.assertFalse(cfg.auto_reset)
        self.assertEqual(cfg.default_preset, "casual")

    def test_base_packages_and_paths(self) -> None:
        cfg = load_base_config(BLUEPRINT / "base.yaml")
        for package in REQUIRED_PACMAN:
            with self.subTest(package=package):
                self.assertIn(package, cfg.packages.pacman)
        self.assertEqual(cfg.packages.aur, ["paru"])
        self.assertEqual(cfg.packages.flatpak, [])
        self.assertNotIn("hyprland", cfg.packages.pacman)
        self.assertTrue(cfg.permanent_paths)

    def test_protected_packages(self) -> None:
        cfg = load_base_config(BLUEPRINT / "base.yaml")
        for package in ("base", "linux", "systemd", "networkmanager", "grub", "sddm", "pyside6", "paru"):
            with self.subTest(package=package):
                self.assertIn(package, cfg.protected_packages)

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
        self.assertEqual(cfg.default_session, "hyprland")
        self.assertEqual(cfg.sessions, ["hyprland"])
        self.assertEqual(cfg.dot_packages, ["hypr", "waybar", "kitty"])
        self.assertTrue(cfg.packages.pacman)
        self.assertEqual(cfg.services, [])

    def test_casual_preset(self) -> None:
        cfg = load_preset_config(BLUEPRINT / "presets" / "casual")
        self.assertEqual(cfg.name, "casual")
        self.assertEqual(cfg.default_session, "hyprland")
        self.assertEqual(cfg.sessions, ["hyprland", "niri"])
        for package in ("hyprland", "niri", "waybar", "fuzzel", "swaync", "kitty", "awww"):
            with self.subTest(package=package):
                self.assertIn(package, cfg.packages.pacman)
        self.assertEqual(sorted(cfg.packages.aur), ["caelestia-cli", "quickshell-git", "wlogout"])
        self.assertEqual(set(cfg.shell_variants), set(CASUAL_VARIANTS))
        self.assertEqual(list(cfg.shell_variants)[0], "ephemeros-dots")
        self.assertEqual(cfg.shell_variants["ephemeros-dots"].session, "hyprland")
        self.assertEqual(
            set(cfg.shell_variants["ephemeros-dots"].dot_packages),
            CASUAL_VARIANTS["ephemeros-dots"],
        )
        self.assertEqual(cfg.shell_variants["ephemeros-dots-niri"].session, "niri")
        self.assertEqual(
            set(cfg.shell_variants["ephemeros-dots-niri"].dot_packages),
            CASUAL_VARIANTS["ephemeros-dots-niri"],
        )
        self.assertEqual(cfg.shell_variants["lucid"].session, "hyprland")
        self.assertEqual(cfg.shell_variants["lucid"].dot_packages, ["hypr", "waybar", "fuzzel", "swaync", "kitty"])
        self.assertEqual(cfg.shell_variants["lucid"].upstream_installer, "lucid")
        self.assertEqual(cfg.shell_variants["caelestia"].session, "hyprland")
        self.assertEqual(cfg.shell_variants["caelestia"].dot_packages, ["hypr-caelestia", "kitty"])
        self.assertEqual(cfg.shell_variants["caelestia"].upstream_installer, "caelestia")
        self.assertEqual(cfg.shell_variants["niri"].session, "niri")
        self.assertEqual(
            cfg.shell_variants["niri"].dot_packages,
            ["niri", "waybar-niri", "fuzzel", "swaync", "kitty"],
        )
        installer_urls = {item.name: item.url for item in cfg.upstream_installers}
        self.assertEqual(installer_urls["lucid"], "https://github.com/Sn3akyy1/lucid.git")
        self.assertEqual(installer_urls["caelestia"], "https://github.com/caelestia-dots/shell.git")

    def test_work_preset(self) -> None:
        cfg = load_preset_config(BLUEPRINT / "presets" / "work")
        self.assertEqual(cfg.name, "work")
        self.assertEqual(cfg.default_session, "plasma")
        self.assertEqual(cfg.sessions, ["plasma", "gnome", "niri", "hyprland"])
        for package in ("plasma-meta", "dolphin", "konsole", "kvantum", "gnome", "nautilus", "kitty"):
            with self.subTest(package=package):
                self.assertIn(package, cfg.packages.pacman)
        self.assertEqual(set(cfg.shell_variants), {"plasma", "gnome", "focus-niri", "focus-hyprland"})
        self.assertEqual(cfg.shell_variants["plasma"].session, "plasma")
        self.assertEqual(
            cfg.shell_variants["plasma"].dot_packages,
            ["plasma", "kvantum", "konsole", "git"],
        )
        self.assertEqual(cfg.shell_variants["gnome"].session, "gnome")
        self.assertEqual(
            cfg.shell_variants["gnome"].dot_packages,
            ["gnome", "gtk", "kitty", "git"],
        )
        self.assertEqual(cfg.shell_variants["focus-niri"].session, "niri")
        self.assertEqual(
            cfg.shell_variants["focus-niri"].dot_packages,
            ["niri", "waybar-niri", "fuzzel", "mako", "kitty", "tmux", "nvim", "git"],
        )
        self.assertEqual(cfg.shell_variants["focus-hyprland"].session, "hyprland")
        self.assertEqual(
            cfg.shell_variants["focus-hyprland"].dot_packages,
            ["hypr", "waybar", "fuzzel", "mako", "kitty", "tmux", "nvim", "git"],
        )

    def test_dot_packages_have_directories(self) -> None:
        for preset in PRESETS:
            preset_dir = BLUEPRINT / "presets" / preset
            cfg = load_preset_config(preset_dir)
            for package in cfg.dot_packages:
                with self.subTest(preset=preset, package=package):
                    package_dir = preset_dir / "dots" / package
                    self.assertTrue(package_dir.is_dir())
                    self.assertTrue(any(package_dir.rglob("*")))

    def test_shell_variant_dot_packages_have_directories(self) -> None:
        for preset in PRESETS:
            preset_dir = BLUEPRINT / "presets" / preset
            cfg = load_preset_config(preset_dir)
            for name, variant in cfg.shell_variants.items():
                for package in variant.dot_packages:
                    with self.subTest(preset=preset, variant=name, package=package):
                        package_dir = preset_dir / "dots" / package
                        self.assertTrue(package_dir.is_dir())
                        self.assertTrue(any(package_dir.rglob("*")))

    def test_shell_variant_sessions_are_declared(self) -> None:
        for preset in PRESETS:
            cfg = load_preset_config(BLUEPRINT / "presets" / preset)
            for name, variant in cfg.shell_variants.items():
                with self.subTest(preset=preset, variant=name):
                    self.assertIn(variant.session, cfg.sessions)

    def test_shell_variant_plans_have_no_duplicate_destinations(self) -> None:
        """`dots apply --preset casual --variant <v>` must never hit a clash."""

        from ephemeros.dotfiles import plan_stow_links

        home = Path.home()
        for preset in PRESETS:
            preset_dir = BLUEPRINT / "presets" / preset
            cfg = load_preset_config(preset_dir)
            for name, variant in cfg.shell_variants.items():
                with self.subTest(preset=preset, variant=name):
                    plan = plan_stow_links(preset_dir, home, variant.dot_packages)
                    self.assertTrue(plan)
                    sources = sorted(plan.values())
                    self.assertEqual(len(sources), len(set(sources)))


class DotfileSyntaxTests(unittest.TestCase):
    def test_json_files_parse(self) -> None:
        for path in configured_files():
            if path.suffix != ".json":
                continue
            with self.subTest(file=str(path.relative_to(BLUEPRINT))):
                parsed = json.loads(path.read_text(encoding="utf-8"))
                self.assertIsInstance(parsed, dict)

    def test_jsonc_files_parse(self) -> None:
        for path in configured_files():
            if path.suffix != ".jsonc":
                continue
            with self.subTest(file=str(path.relative_to(BLUEPRINT))):
                parsed = json.loads(strip_jsonc(path.read_text(encoding="utf-8")))
                self.assertIsInstance(parsed, dict)

    def test_ini_files_are_valid(self) -> None:
        seen = 0
        for path in configured_files():
            if not is_ini(path):
                continue
            seen += 1
            with self.subTest(file=str(path.relative_to(BLUEPRINT))):
                assert_ini(path)
        self.assertGreater(seen, 0)

    def test_kdl_files_are_balanced(self) -> None:
        seen = 0
        for path in configured_files():
            if path.suffix != ".kdl":
                continue
            seen += 1
            with self.subTest(file=str(path.relative_to(BLUEPRINT))):
                assert_braces_balanced(path, line_comments=True)
        # casual/niri, casual/niri-ephemeros and work/niri
        self.assertEqual(seen, 3)

    def test_css_files_are_balanced(self) -> None:
        for path in configured_files():
            if path.suffix != ".css":
                continue
            with self.subTest(file=str(path.relative_to(BLUEPRINT))):
                assert_braces_balanced(path)

    def test_hyprland_configs_are_balanced(self) -> None:
        for path in configured_files():
            if path.name != "hyprland.conf":
                continue
            with self.subTest(file=str(path.relative_to(BLUEPRINT))):
                assert_braces_balanced(path)

    def test_lua_is_balanced(self) -> None:
        for path in configured_files():
            if path.suffix != ".lua":
                continue
            with self.subTest(file=str(path.relative_to(BLUEPRINT))):
                text = path.read_text(encoding="utf-8")
                if path.name == "hyprland.lua":
                    self.assertIn("hl.config", text)
                    assert_braces_balanced(path)
                else:
                    self.assertIn("vim.opt", text)
                assert_balanced_parens(path)


class DotfileContentTests(unittest.TestCase):
    def _read(self, preset: str, *parts: str) -> str:
        return (BLUEPRINT / "presets" / preset / "dots" / Path(*parts)).read_text(
            encoding="utf-8"
        )

    def test_hyprland_core_bindings(self) -> None:
        configs = [
            ("casual", "hypr", ".config", "hypr", "hyprland.conf"),
            ("casual", "hypr-caelestia", ".config", "hypr", "hyprland.conf"),
            ("plain-hyprland", "hypr", ".config", "hypr", "hyprland.conf"),
        ]
        for preset, *parts in configs:
            conf = self._read(preset, *parts)
            with self.subTest(preset=preset, dots=parts[0]):
                self.assertIn("$mainMod = SUPER", conf)
                self.assertRegex(
                    conf, r"bind\s*=\s*\$mainMod,\s*Return,\s*exec,\s*\$terminal"
                )
                self.assertRegex(
                    conf, r"bind\s*=\s*\$mainMod,\s*P,\s*exec,\s*ephemeros-ui"
                )
                self.assertRegex(conf, r"bind\s*=\s*\$mainMod,\s*Q,\s*killactive")
                self.assertRegex(conf, r"bind\s*=\s*\$mainMod,\s*M,\s*exit")

    def test_niri_bindings(self) -> None:
        configs = [
            self._read("casual", "niri", ".config", "niri", "config.kdl"),
            self._read("work", "niri", ".config", "niri", "config.kdl"),
            self._read("casual", "niri-ephemeros", ".config", "niri", "config.kdl"),
        ]
        for conf in configs:
            self.assertIn("Mod+Return", conf)
            self.assertIn('spawn "kitty"', conf)
            self.assertIn('spawn "ephemeros-ui"', conf)
        self.assertIn('active-color "#89b4fa"', configs[0])
        self.assertIn("Mod+P", configs[0])
        # nordic-frost re-tinted variants (work + pre-rendered ephemeros-dots)
        self.assertIn('active-color "#6cc4e8"', configs[1])
        self.assertIn('color "#6cc4e8ff"', configs[2])
        self.assertIn("Mod+Shift+C", configs[2])

    def test_waybar_jsonc_is_valid_json(self) -> None:
        files = sorted(BLUEPRINT.rglob("waybar/config.jsonc"))
        self.assertTrue(files)
        for path in files:
            with self.subTest(file=str(path.relative_to(BLUEPRINT))):
                parsed = json.loads(strip_jsonc(path.read_text(encoding="utf-8")))
                self.assertIsInstance(parsed, dict)
                self.assertIn("modules-left", parsed)
                self.assertIn("modules-right", parsed)

    def test_waybar_css_is_non_empty(self) -> None:
        files = sorted(BLUEPRINT.rglob("waybar/style.css"))
        self.assertTrue(files)
        for path in files:
            with self.subTest(file=str(path.relative_to(BLUEPRINT))):
                css = path.read_text(encoding="utf-8")
                self.assertIn("window#waybar", css)
                self.assertIn("#workspaces", css)

    def test_kitty_configs_are_non_empty(self) -> None:
        files = sorted(BLUEPRINT.rglob("kitty/kitty.conf"))
        self.assertTrue(files)
        for path in files:
            with self.subTest(file=str(path.relative_to(BLUEPRINT))):
                conf = path.read_text(encoding="utf-8")
                self.assertIn("font_family", conf)
                self.assertIn("map ctrl+shift+c copy_to_clipboard", conf)

    def test_caelestia_shell_config(self) -> None:
        parsed = json.loads(
            self._read("casual", "hypr-caelestia", ".config", "caelestia", "shell.json")
        )
        self.assertEqual(parsed["appearance"]["mode"], "dark")
        self.assertEqual(parsed["appearance"]["primary"], "#89b4fa")

    def test_catppuccin_work_theme_colors(self) -> None:
        colors = self._read(
            "work",
            "plasma",
            ".local",
            "share",
            "color-schemes",
            "CatppuccinMochaDark.colors",
        )
        self.assertIn("30,30,46", colors)
        self.assertIn("205,214,244", colors)
        self.assertIn("137,180,250", colors)

    def test_gitconfigs_are_identity_free(self) -> None:
        for preset in ("work",):
            path = BLUEPRINT / "presets" / preset / "dots" / "git" / ".gitconfig"
            text = path.read_text(encoding="utf-8")
            with self.subTest(preset=preset):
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

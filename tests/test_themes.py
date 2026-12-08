"""Contract tests for the switchable GRUB / anime SDDM themes module (T16)."""

from __future__ import annotations

import configparser
import re
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from ephemeros import themes
from ephemeros.runner import CommandResult, EphemerosError

ROOT = Path(__file__).resolve().parents[1]
SDDM_ASSET = ROOT / "system/sddm/10-ephemeros.conf"
GRUB_ASSET = ROOT / "system/grub/themes/ephemeros-unified/theme.txt"
DESKTOP_ASSET = ROOT / "system/xdg/ephemeros-tutorial.desktop"

HEX_COLOR = re.compile(r"#[0-9a-fA-F]{6}")


class FakeRunner:
    """Records argv and can materialise side effects (e.g. a git clone)."""

    def __init__(self, on_run=None) -> None:
        self.calls: list[tuple[str, ...]] = []
        self._on_run = on_run

    def run(
        self,
        argv,
        *,
        cwd: Path | None = None,
        env=None,
        check: bool = True,
        input_text: str | None = None,
    ) -> CommandResult:
        command = tuple(str(part) for part in argv)
        self.calls.append(command)
        if self._on_run is not None:
            self._on_run(list(command))
        return CommandResult(command, 0, "", "")


class ConstantsTests(unittest.TestCase):
    def test_documented_constants(self) -> None:
        self.assertEqual(themes.GRUB_THEME_MODES, ("preset-sync", "unified"))
        self.assertEqual(themes.DEFAULT_SDDM_THEMES_DIR, Path("/usr/share/sddm/themes"))
        self.assertEqual(themes.DEFAULT_SDDM_CONF_DIR, Path("/etc/sddm.conf.d"))
        self.assertEqual(themes.DEFAULT_GRUB_THEMES_DIR, Path("grub/themes"))
        self.assertEqual(themes.DEFAULT_GRUB_DEFAULT_FILE, Path("/etc/default/grub"))
        self.assertEqual(
            themes.DEFAULT_FONTS_DIR, Path("/usr/local/share/fonts/ephemeros-sddm")
        )

    def test_sddm_theme_specs(self) -> None:
        self.assertEqual(list(themes.SDDM_THEME_SPECS), ["astronaut", "qylock", "silent"])
        expected = {
            "astronaut": (
                "https://github.com/Keyitdev/sddm-astronaut-theme.git",
                "sddm-astronaut-theme",
                ("sddm", "qt6-svg", "qt6-virtualkeyboard", "qt6-multimedia-ffmpeg"),
                "",
            ),
            "qylock": (
                "https://github.com/Darkkal44/qylock.git",
                "qylock",
                (
                    "sddm",
                    "qt6-svg",
                    "qt6-virtualkeyboard",
                    "qt6-declarative",
                    "qt6-5compat",
                    "qt6-multimedia-ffmpeg",
                ),
                "",
            ),
            "silent": (
                "https://github.com/uiriansan/SilentSDDM.git",
                "silent",
                (
                    "sddm",
                    "qt6-svg",
                    "qt6-virtualkeyboard",
                    "qt6-declarative",
                    "qt6-5compat",
                ),
                "QML2_IMPORT_PATH=/usr/share/sddm/themes/silent/components/,"
                "QT_IM_MODULE=qtvirtualkeyboard",
            ),
        }
        for name, (repo, dir_name, deps, greeter_env) in expected.items():
            spec = themes.SDDM_THEME_SPECS[name]
            self.assertEqual(spec.repo, repo, name)
            self.assertEqual(spec.dir_name, dir_name, name)
            self.assertEqual(tuple(spec.qt6_deps), deps, name)
            self.assertEqual(spec.greeter_env, greeter_env, name)

    def test_grub_palettes_are_distinct(self) -> None:
        self.assertEqual(
            set(themes.GRUB_PRESET_PALETTES),
            {
                "golden",
                "casual",
                "work",
                "focus-niri",
                "plain-hyprland",
                "unified",
            }
            | set(themes.THEME_PALETTES),
        )
        self.assertEqual(
            [palette.palette_id for palette in themes.list_palettes()],
            ["editorial-light", "nordic-frost", "terracotta-warm", "midnight-indigo"],
        )
        self.assertEqual(themes.DEFAULT_PALETTE, "nordic-frost")
        self.assertIs(themes.get_palette("nordic-frost"), themes.THEME_PALETTES["nordic-frost"])
        with self.assertRaises(KeyError):
            themes.get_palette("nope")
        for palette_id, theme in themes.THEME_PALETTES.items():
            mirror = themes.GRUB_PRESET_PALETTES[palette_id]
            self.assertEqual(mirror.background, theme.bg, palette_id)
            self.assertEqual(mirror.foreground, theme.fg, palette_id)
            self.assertEqual(mirror.accent, theme.accent, palette_id)
            self.assertEqual(mirror.selected_foreground, theme.selected_fg, palette_id)
        backgrounds = [p.background for p in themes.GRUB_PRESET_PALETTES.values()]
        self.assertEqual(len(backgrounds), len(set(backgrounds)))
        for palette in themes.GRUB_PRESET_PALETTES.values():
            for value in (
                palette.background,
                palette.foreground,
                palette.accent,
                palette.selected_foreground,
            ):
                self.assertIsNotNone(HEX_COLOR.fullmatch(value), value)


class RenderGrubThemeTxtTests(unittest.TestCase):
    def _assert_valid(self, text: str) -> None:
        self.assertNotIn(";", text)
        self.assertEqual(text.count("{"), text.count("}"))
        self.assertIn("+ boot_menu {", text)
        self.assertIn("@TIMEOUT_NOTIFICATION_LONG@", text)
        for colour in re.findall(r'"(#[0-9a-fA-F]{6})"', text):
            self.assertIsNotNone(HEX_COLOR.fullmatch(colour))

    def test_legacy_colour_only_theme(self) -> None:
        text = themes.render_grub_theme_txt("golden")
        self._assert_valid(text)
        self.assertIn('desktop-color: "#141007"', text)
        self.assertIn('terminal-font: "Fixed 16"', text)
        self.assertNotIn("background.png", text)
        self.assertNotIn("panel_*.png", text)

    def test_with_assets_references_bespoke_files(self) -> None:
        text = themes.render_grub_theme_txt("midnight-indigo", with_assets=True)
        self._assert_valid(text)
        self.assertIn('desktop-image: "background.png"', text)
        self.assertIn('file = "logo.png"', text)
        self.assertIn('item_pixmap_style = "panel_*.png"', text)
        self.assertIn('selected_item_pixmap_style = "select_*.png"', text)
        self.assertIn("Ephemeros Regular", text)
        self.assertIn(
            f'desktop-color: "{themes.THEME_PALETTES["midnight-indigo"].bg}"', text
        )

    def test_palette_id_overrides_theme_name(self) -> None:
        text = themes.render_grub_theme_txt("casual", palette_id="editorial-light")
        self._assert_valid(text)
        self.assertIn(
            f'desktop-color: "{themes.THEME_PALETTES["editorial-light"].bg}"', text
        )

    def test_unknown_theme_and_palette_codes(self) -> None:
        with self.assertRaises(themes.ThemeError) as ctx:
            themes.render_grub_theme_txt("nope")
        self.assertEqual(ctx.exception.code, "INVALID_THEME")
        with self.assertRaises(themes.ThemeError) as ctx:
            themes.render_grub_theme_txt("casual", palette_id="nope")
        self.assertEqual(ctx.exception.code, "INVALID_PALETTE")

    def test_theme_error_codes(self) -> None:
        default = themes.ThemeError("boom")
        self.assertEqual(default.code, "THEME_ERROR")
        for code in ("INVALID_THEME", "THEME_NOT_INSTALLED", "INVALID_THEME_MODE"):
            self.assertEqual(themes.ThemeError("boom", code=code).code, code)


class RenderSddmConfTests(unittest.TestCase):
    def _parser(self, text: str) -> configparser.ConfigParser:
        parser = configparser.ConfigParser(interpolation=None, strict=True)
        parser.optionxform = str
        parser.read_string(text)
        return parser

    def test_astronaut(self) -> None:
        text = themes.render_sddm_conf("astronaut")
        self.assertNotIn("GreeterEnvironment", text)
        parser = self._parser(text)
        self.assertEqual(parser["Theme"]["Current"], "sddm-astronaut-theme")
        self.assertEqual(parser["Theme"]["InputMethod"], "qtvirtualkeyboard")

    def test_qylock(self) -> None:
        text = themes.render_sddm_conf("qylock")
        self.assertNotIn("GreeterEnvironment", text)
        parser = self._parser(text)
        self.assertEqual(parser["Theme"]["Current"], "qylock")

    def test_silent_has_greeter_environment(self) -> None:
        text = themes.render_sddm_conf("silent")
        env = themes.SDDM_THEME_SPECS["silent"].greeter_env
        self.assertIn(f"GreeterEnvironment={env}", text)
        parser = self._parser(text)
        self.assertEqual(parser["General"]["GreeterEnvironment"], env)
        self.assertEqual(parser["Theme"]["Current"], "silent")

    def test_unknown_theme(self) -> None:
        with self.assertRaises(themes.ThemeError) as ctx:
            themes.render_sddm_conf("nope")
        self.assertEqual(ctx.exception.code, "INVALID_THEME")


class InstallSddmThemeTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.themes_dir = self.root / "themes"
        self.fonts_dir = self.root / "fonts"

    def test_offline_is_deterministic_minimal_theme(self) -> None:
        target = themes.install_sddm_theme(
            "astronaut", themes_dir=self.themes_dir, offline=True
        )
        self.assertEqual(target, self.themes_dir / "sddm-astronaut-theme")
        conf = (target / "theme.conf").read_text(encoding="utf-8")
        metadata = (target / "metadata.desktop").read_text(encoding="utf-8")
        qml = (target / "Main.qml").read_text(encoding="utf-8")
        self.assertIn("Name=sddm-astronaut-theme", conf)
        self.assertIn("Main=Main.qml", conf)
        self.assertEqual(metadata, conf)
        parser = configparser.ConfigParser(interpolation=None, strict=True)
        parser.optionxform = str
        parser.read_string(metadata)
        self.assertEqual(parser["SddmGreeterTheme"]["Name"], "sddm-astronaut-theme")
        self.assertIn("Rectangle", qml)

        first = (
            (target / "theme.conf").read_bytes(),
            (target / "metadata.desktop").read_bytes(),
            (target / "Main.qml").read_bytes(),
        )
        themes.install_sddm_theme("astronaut", themes_dir=self.themes_dir, offline=True)
        second = (
            (target / "theme.conf").read_bytes(),
            (target / "metadata.desktop").read_bytes(),
            (target / "Main.qml").read_bytes(),
        )
        self.assertEqual(first, second)

    def test_offline_unknown_theme(self) -> None:
        with self.assertRaises(themes.ThemeError) as ctx:
            themes.install_sddm_theme("ghost", themes_dir=self.themes_dir, offline=True)
        self.assertEqual(ctx.exception.code, "INVALID_THEME")

    def test_online_clones_then_pulls_and_copies_fonts(self) -> None:
        def materialise(argv: list[str]) -> None:
            if argv[:2] != ["git", "clone"]:
                return
            target = Path(argv[-1])
            (target / ".git").mkdir(parents=True)
            (target / "theme.conf").write_text("[SddmGreeterTheme]\n", encoding="utf-8")
            (target / "Fonts").mkdir()
            (target / "Fonts" / "Zen.ttc").write_bytes(b"fake-font")

        runner = FakeRunner(on_run=materialise)
        target = themes.install_sddm_theme(
            "silent",
            themes_dir=self.themes_dir,
            fonts_dir=self.fonts_dir,
            runner=runner,
            offline=False,
        )
        self.assertEqual(
            runner.calls[0],
            ("git", "clone", "--depth", "1", themes.SDDM_THEME_SPECS["silent"].repo, str(target)),
        )
        self.assertEqual((self.fonts_dir / "Zen.ttc").read_bytes(), b"fake-font")

        themes.install_sddm_theme(
            "silent",
            themes_dir=self.themes_dir,
            fonts_dir=self.fonts_dir,
            runner=runner,
            offline=False,
        )
        self.assertEqual(runner.calls[-1], ("git", "-C", str(target), "pull", "--ff-only"))
        self.assertNotIn("clone", " ".join(runner.calls[-1]))

    def test_online_without_fonts_dir_is_noop_for_fonts(self) -> None:
        runner = FakeRunner(
            on_run=lambda argv: (Path(argv[-1]) / ".git").mkdir(parents=True)
            if argv[:2] == ["git", "clone"]
            else None
        )
        target = themes.install_sddm_theme(
            "qylock",
            themes_dir=self.themes_dir,
            fonts_dir=self.fonts_dir,
            runner=runner,
        )
        self.assertTrue(target.is_dir())
        self.assertFalse(self.fonts_dir.exists())


class SwitchSddmThemeTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.themes_dir = self.root / "themes"
        self.conf_dir = self.root / "sddm.conf.d"
        self.persist_dir = self.root / "persist"

    def _switch(self, name: str, **kwargs):
        return themes.switch_sddm_theme(
            name,
            conf_dir=self.conf_dir,
            themes_dir=self.themes_dir,
            persist_dir=self.persist_dir,
            **kwargs,
        )

    def test_missing_theme_raises(self) -> None:
        with self.assertRaises(themes.ThemeError) as ctx:
            self._switch("astronaut")
        self.assertEqual(ctx.exception.code, "THEME_NOT_INSTALLED")
        self.assertFalse((self.conf_dir / themes.SDDM_CONF_FILENAME).exists())

    def test_unknown_theme_raises_invalid(self) -> None:
        with self.assertRaises(themes.ThemeError) as ctx:
            self._switch("nope", allow_uninstalled=True)
        self.assertEqual(ctx.exception.code, "INVALID_THEME")

    def test_allow_uninstalled_writes_conf_and_state(self) -> None:
        conf = self._switch("silent", allow_uninstalled=True)
        self.assertEqual(conf, self.conf_dir / "10-ephemeros.conf")
        self.assertEqual(conf.read_text(encoding="utf-8"), themes.render_sddm_conf("silent"))
        state = self.persist_dir / ".state" / "sddm_theme"
        self.assertEqual(state.read_text(encoding="utf-8").strip(), "silent")

    def test_installed_theme_switch(self) -> None:
        (self.themes_dir / "qylock").mkdir(parents=True)
        self._switch("qylock")
        parser = configparser.ConfigParser(interpolation=None, strict=True)
        parser.optionxform = str
        parser.read(self.conf_dir / "10-ephemeros.conf")
        self.assertEqual(parser["Theme"]["Current"], "qylock")
        status = themes.get_sddm_status(
            themes_dir=self.themes_dir, conf_dir=self.conf_dir
        )
        self.assertEqual(status.current, "qylock")
        self.assertTrue(status.themes[1].active)
        self.assertTrue(status.themes[1].installed)

    def test_list_and_status_report_foreign_dirs(self) -> None:
        (self.themes_dir / "sddm-astronaut-theme").mkdir(parents=True)
        (self.themes_dir / "custom-theme").mkdir()
        self._switch("astronaut")
        infos = themes.list_sddm_themes(
            themes_dir=self.themes_dir, conf_dir=self.conf_dir
        )
        self.assertEqual([i.dir_name for i in infos[:3]], ["sddm-astronaut-theme", "qylock", "silent"])
        self.assertTrue(infos[0].active and infos[0].installed)
        self.assertFalse(infos[2].installed)
        foreign = infos[-1]
        self.assertEqual(foreign.dir_name, "custom-theme")
        self.assertFalse(foreign.known)
        self.assertTrue(foreign.installed)


class SetGrubThemeModeTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.boot = self.root / "boot"
        self.persist = self.root / "persist"
        self.theme_dir = self.boot / "grub/themes/ephemeros"
        self.theme_txt = self.theme_dir / "theme.txt"
        self.cfg = self.boot / "grub/ephemeros-theme.cfg"

    def _set(self, mode: str, **kwargs):
        kwargs.setdefault("persist_dir", self.persist)
        kwargs.setdefault("boot_dir", self.boot)
        kwargs.setdefault("with_assets", False)
        return themes.set_grub_theme_mode(mode, **kwargs)

    def test_invalid_mode(self) -> None:
        with self.assertRaises(themes.ThemeError) as ctx:
            self._set("rainbow")
        self.assertEqual(ctx.exception.code, "INVALID_THEME_MODE")

    def test_invalid_preset(self) -> None:
        with self.assertRaises(themes.ThemeError) as ctx:
            self._set("preset-sync", preset="nonexistent")
        self.assertEqual(ctx.exception.code, "INVALID_THEME")

    def test_invalid_palette(self) -> None:
        with self.assertRaises(themes.ThemeError) as ctx:
            self._set("preset-sync", preset="work", palette="nonexistent")
        self.assertEqual(ctx.exception.code, "INVALID_PALETTE")

    def test_preset_sync_per_preset(self) -> None:
        for preset in ("casual", "work", "focus-niri"):
            with self.subTest(preset=preset):
                result = self._set("preset-sync", preset=preset)
                self.assertEqual(result.theme_name, preset)
                self.assertEqual(result.palette, preset)
                text = self.theme_txt.read_text(encoding="utf-8")
                self.assertIn(
                    f'desktop-color: "{themes.GRUB_PRESET_PALETTES[preset].background}"',
                    text,
                )
                self.assertIn(f"mode=preset-sync theme={preset}", self.cfg.read_text("utf-8"))
                mode_file = self.persist / ".state" / "grub_theme_mode"
                name_file = self.persist / ".state" / "grub_theme_name"
                palette_file = self.persist / ".state" / "grub_theme_palette"
                self.assertEqual(mode_file.read_text("utf-8").strip(), "preset-sync")
                self.assertEqual(name_file.read_text("utf-8").strip(), preset)
                self.assertEqual(palette_file.read_text("utf-8").strip(), preset)
                # tmp boot dir is not /boot, so /etc/default/grub stays untouched
                self.assertIsNone(result.grub_default)

    def test_preset_sync_casual_and_work_differ(self) -> None:
        self._set("preset-sync", preset="casual")
        casual = self.theme_txt.read_bytes()
        self._set("preset-sync", preset="work")
        self.assertNotEqual(casual, self.theme_txt.read_bytes())

    def test_preset_sync_defaults_and_theme_name_override(self) -> None:
        self.assertEqual(self._set("preset-sync").theme_name, "golden")
        self.assertEqual(self._set("preset-sync", theme_name="plain-hyprland").theme_name, "plain-hyprland")

    def test_unified_mode_keeps_unified_palette(self) -> None:
        result = self._set("unified", preset="work")
        self.assertEqual(result.theme_name, "unified")
        self.assertEqual(result.palette, "unified")
        self.assertIn(
            f'desktop-color: "{themes.GRUB_PRESET_PALETTES["unified"].background}"',
            self.theme_txt.read_text(encoding="utf-8"),
        )
        self.assertEqual(self.persist.joinpath(".state/grub_theme_mode").read_text("utf-8").strip(), "unified")
        self.assertEqual(self.persist.joinpath(".state/grub_theme_palette").read_text("utf-8").strip(), "unified")

    def test_unified_with_nordic_palette_matches_asset(self) -> None:
        result = self._set("unified", palette="nordic-frost", with_assets=True)
        self.assertEqual(result.palette, "nordic-frost")
        self.assertEqual(
            self.theme_txt.read_text(encoding="utf-8"),
            GRUB_ASSET.read_text(encoding="utf-8"),
        )

    def test_with_assets_renders_bespoke_files(self) -> None:
        result = themes.set_grub_theme_mode(
            "preset-sync",
            preset="work",
            palette="midnight-indigo",
            persist_dir=self.persist,
            boot_dir=self.boot,
            with_assets=True,
        )
        self.assertEqual(result.palette, "midnight-indigo")
        names = sorted(path.name for path in self.theme_dir.iterdir())
        self.assertEqual(
            names,
            sorted(
                [
                    "theme.txt",
                    "background.png",
                    "logo.png",
                    "ephemeros.pf2",
                    *[f"panel_{suffix}.png" for suffix in ("nw","n","ne","w","c","e","sw","s","se")],
                    *[f"select_{suffix}.png" for suffix in ("nw","n","ne","w","c","e","sw","s","se")],
                ]
            ),
        )
        for png in ("background.png", "logo.png", "panel_nw.png", "select_se.png"):
            self.assertEqual((self.theme_dir / png).read_bytes()[:8], b"\x89PNG\r\n\x1a\n", png)
        with (self.theme_dir / "ephemeros.pf2").open("rb") as handle:
            self.assertEqual(handle.read(12), b"FILE\x00\x00\x00\x04PFF2")
        text = self.theme_txt.read_text(encoding="utf-8")
        self.assertNotIn(";", text)
        self.assertIn('desktop-image: "background.png"', text)
        self.assertIn('item_pixmap_style = "panel_*.png"', text)
        self.assertIn(
            f'desktop-color: "{themes.THEME_PALETTES["midnight-indigo"].bg}"', text
        )
        self.assertEqual(len(result.assets), 21)
        self.assertEqual(result.written[:2], [self.theme_txt, self.cfg])
        self.assertTrue(all(path in result.written for path in result.assets))
        self.assertEqual(
            (self.persist / ".state" / "grub_theme_palette").read_text("utf-8").strip(),
            "midnight-indigo",
        )

    def test_grub_default_path_update(self) -> None:
        grub_default = self.root / "default-grub"
        grub_default.write_text(
            'GRUB_DEFAULT=0\n#GRUB_THEME="/old/commented.txt"\nGRUB_TIMEOUT=5\n',
            encoding="utf-8",
        )
        result = self._set(
            "preset-sync", preset="golden", grub_default_path=grub_default
        )
        text = grub_default.read_text(encoding="utf-8")
        self.assertEqual(result.grub_default, grub_default)
        self.assertIn(f'GRUB_THEME="{self.theme_txt}"', text)
        self.assertIn("GRUB_DEFAULT=0", text)
        self.assertIn("GRUB_TIMEOUT=5", text)
        self.assertIn('#GRUB_THEME="/old/commented.txt"', text)
        self.assertEqual(len(re.findall(r"(?m)^GRUB_THEME=", text)), 1)

        # a second call replaces the line in place instead of appending
        self._set("unified", grub_default_path=grub_default)
        text = grub_default.read_text(encoding="utf-8")
        self.assertEqual(len(re.findall(r"(?m)^GRUB_THEME=", text)), 1)
        self.assertIn(f'GRUB_THEME="{self.theme_txt}"', text)

    def test_missing_grub_default_is_created(self) -> None:
        target = self.root / "etc-default-grub"
        self._set("unified", grub_default_path=target)
        self.assertIn(f'GRUB_THEME="{self.theme_txt}"', target.read_text("utf-8"))

    def test_mkconfig_invoked_and_skipped(self) -> None:
        runner = FakeRunner()
        result = self._set("unified", runner=runner)
        self.assertEqual(
            runner.calls, [("grub-mkconfig", "-o", str(self.boot / "grub/grub.cfg"))]
        )
        self.assertIsNotNone(result.mkconfig)
        assert result.mkconfig is not None
        self.assertTrue(result.mkconfig.ok)

        quiet = FakeRunner()
        result = self._set("preset-sync", preset="casual", runner=quiet, run_mkconfig=False)
        self.assertEqual(quiet.calls, [])
        self.assertIsNone(result.mkconfig)
        self.assertIsNone(self._set("unified").mkconfig)

    def test_get_grub_theme_status(self) -> None:
        status = themes.get_grub_theme_status(persist_dir=self.persist, boot_dir=self.boot)
        self.assertEqual(status.mode, "preset-sync")
        self.assertEqual(status.theme_name, "golden")
        self.assertIsNone(status.palette)
        self.assertFalse(status.rendered)
        self.assertFalse(status.persisted)

        self._set("unified", palette="editorial-light")
        status = themes.get_grub_theme_status(persist_dir=self.persist, boot_dir=self.boot)
        self.assertEqual(status.mode, "unified")
        self.assertEqual(status.theme_name, "unified")
        self.assertEqual(status.palette, "editorial-light")
        self.assertTrue(status.rendered)
        self.assertTrue(status.persisted)
        self.assertEqual(status.theme_txt, self.theme_txt)
        self.assertEqual(status.cfg, self.cfg)

    def test_written_lists_every_touched_file(self) -> None:
        target = self.root / "default-grub"
        result = self._set("preset-sync", preset="work", grub_default_path=target)
        self.assertEqual(
            list(result.written),
            [
                self.theme_txt,
                self.cfg,
                self.persist / ".state" / "grub_theme_mode",
                self.persist / ".state" / "grub_theme_name",
                self.persist / ".state" / "grub_theme_palette",
                target,
            ],
        )
        for path in result.written:
            self.assertTrue(Path(path).exists(), path)


class ApplySystemPaletteTests(unittest.TestCase):
    BASE_YAML = (
        "version: 1\n"
        "username: arch\n"
        "bootloader: grub\n"
        "grub_theme_mode: preset-sync\n"
        "sddm_theme: astronaut\n"
        "auto_reset: false\n"
        "packages: {}\n"
        "default_preset: casual\n"
    )

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.persist = self.root / "persist"
        self.config = self.root / "blueprint"
        self.home = self.root / "home"
        self.boot = self.root / "boot"
        self.persist.joinpath(".state").mkdir(parents=True)
        self.config.mkdir()
        self.home.mkdir()
        self.boot.mkdir()
        self.write(self.config / "base.yaml", self.BASE_YAML)

    def write(self, path: Path, text: str) -> Path:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
        return path

    def _apply(self, palette_id: str, **kwargs):
        kwargs.setdefault("persist_dir", self.persist)
        kwargs.setdefault("config_dir", self.config)
        kwargs.setdefault("home_dir", self.home)
        kwargs.setdefault("run_dots", False)
        return themes.apply_system_palette(palette_id, **kwargs)

    def test_unknown_palette(self) -> None:
        with self.assertRaises(themes.ThemeError) as ctx:
            self._apply("not-a-palette")
        self.assertEqual(ctx.exception.code, "INVALID_PALETTE")

    def test_updates_base_yaml_and_state(self) -> None:
        from ephemeros.config import load_base_config

        data = self._apply("terracotta-warm")
        self.assertEqual(data["palette"], "terracotta-warm")
        self.assertEqual(data["title"], "Terracotta Warm")
        base_text = (self.config / "base.yaml").read_text(encoding="utf-8")
        self.assertIn("theme_palette: terracotta-warm", base_text)
        self.assertIn("sddm_theme: astronaut", base_text)
        self.assertIn("default_preset: casual", base_text)
        self.assertEqual(
            load_base_config(self.config / "base.yaml").theme_palette, "terracotta-warm"
        )
        self.assertEqual(
            (self.persist / ".state" / "theme_palette").read_text("utf-8").strip(),
            "terracotta-warm",
        )
        # a second apply replaces the line instead of appending one
        self._apply("midnight-indigo")
        updated = (self.config / "base.yaml").read_text(encoding="utf-8")
        self.assertEqual(updated.count("theme_palette:"), 1)
        self.assertIn("theme_palette: midnight-indigo", updated)

    def test_writes_home_dropins(self) -> None:
        data = self._apply("editorial-light")
        dropins = [Path(p) for p in data["dropins"]]
        for expected in (
            self.home / ".config/gtk-3.0/gtk.css",
            self.home / ".config/gtk-4.0/gtk.css",
            self.home / ".config/dconf/ephemeros-editorial-light.ini",
            self.home / ".config/kdeglobals",
            self.home / ".local/share/konsole/ephemeros-editorial-light.colorscheme",
            self.home / ".config/kitty/ephemeros-editorial-light.conf",
        ):
            with self.subTest(dropin=expected.name):
                self.assertIn(expected, dropins)
                self.assertTrue(expected.is_file(), expected)
        self.assertIn("#f6f3ec", (self.home / ".config/gtk-4.0/gtk.css").read_text("utf-8"))
        self.assertIn("prefer-light", (self.home / ".config/dconf/ephemeros-editorial-light.ini").read_text("utf-8"))
        self.assertIn("ephemeros-editorial-light", (self.home / ".config/kdeglobals").read_text("utf-8"))
        self.assertIn(
            "background #f6f3ec", (self.home / ".config/kitty/ephemeros-editorial-light.conf").read_text("utf-8")
        )

    def test_refreshes_grub_when_boot_dir_exists(self) -> None:
        runner = FakeRunner()
        data = self._apply("nordic-frost", boot_dir=self.boot, runner=runner)
        theme_txt = self.boot / "grub/themes/ephemeros/theme.txt"
        self.assertTrue(theme_txt.is_file())
        self.assertIn('desktop-image: "background.png"', theme_txt.read_text("utf-8"))
        self.assertTrue((theme_txt.parent / "ephemeros.pf2").is_file())
        self.assertEqual(data["grub"]["palette"], "nordic-frost")
        self.assertEqual(data["grub"]["mode"], "preset-sync")
        self.assertEqual((self.persist / ".state" / "grub_theme_palette").read_text("utf-8").strip(), "nordic-frost")
        self.assertEqual(runner.calls, [("grub-mkconfig", "-o", str(self.boot / "grub/grub.cfg"))])

    def test_run_grub_false_skips_boot(self) -> None:
        data = self._apply("nordic-frost", boot_dir=self.boot, run_grub=False)
        self.assertIsNone(data["grub"])
        self.assertFalse((self.boot / "grub/themes/ephemeros/theme.txt").exists())

    def test_missing_base_yaml_is_skipped(self) -> None:
        (self.config / "base.yaml").unlink()
        data = self._apply("midnight-indigo", boot_dir=None)
        self.assertIsNone(data["base_yaml"])
        self.assertIsNone(data["grub"])
        self.assertEqual(
            (self.persist / ".state" / "theme_palette").read_text("utf-8").strip(),
            "midnight-indigo",
        )

    def test_dotsctl_forwarded_when_installed(self) -> None:
        runner = FakeRunner()
        with mock.patch.object(
            themes.shutil, "which", lambda name: "/usr/local/bin/" + name
        ):
            data = self._apply("nordic-frost", boot_dir=None, runner=runner, run_dots=True)
        self.assertEqual(
            runner.calls,
            [("/usr/local/bin/ephemeros-dotsctl", "palette", "set", "nordic-frost")],
        )
        self.assertTrue(data["dotsctl"]["installed"])
        self.assertTrue(data["dotsctl"]["ok"])

    def test_dotsctl_absent_or_failing_never_crashes(self) -> None:
        with mock.patch.object(themes.shutil, "which", lambda name: None):
            data = self._apply("nordic-frost", boot_dir=None, run_dots=True)
        self.assertFalse(data["dotsctl"]["installed"])

        class BoomRunner:
            def run(self, argv, **kwargs):
                raise EphemerosError("boom", code="COMMAND_FAILED")

        with mock.patch.object(
            themes.shutil, "which", lambda name: "/usr/local/bin/" + name
        ):
            data = self._apply("nordic-frost", boot_dir=None, runner=BoomRunner(), run_dots=True)
        self.assertTrue(data["dotsctl"]["installed"])
        self.assertFalse(data["dotsctl"]["ok"])
        self.assertIn("boom", data["dotsctl"]["error"])


class SystemAssetTests(unittest.TestCase):
    def test_sddm_asset_matches_render_and_parses(self) -> None:
        text = SDDM_ASSET.read_text(encoding="utf-8")
        self.assertEqual(text, themes.render_sddm_conf("astronaut"))
        parser = configparser.ConfigParser(interpolation=None, strict=True)
        parser.optionxform = str
        parser.read_string(text)
        self.assertEqual(parser["Theme"]["Current"], "sddm-astronaut-theme")
        self.assertEqual(parser["Theme"]["InputMethod"], "qtvirtualkeyboard")

    def test_grub_theme_asset_is_valid_gfxmenu(self) -> None:
        text = GRUB_ASSET.read_text(encoding="utf-8")
        self.assertEqual(text, themes.render_grub_theme_txt("nordic-frost", with_assets=True))
        self.assertEqual(text.count("{"), text.count("}"))
        self.assertGreater(text.count("{"), 2)
        nordic = themes.THEME_PALETTES["nordic-frost"]
        self.assertIn(f'desktop-color: "{nordic.bg}"', text)
        self.assertIn(f'selected_item_color = "{nordic.selected_fg}"', text)
        for asset in ("background.png", "logo.png", "panel_*.png", "select_*.png"):
            self.assertIn(asset, text)
        self.assertIn("Ephemeros Regular", text)
        for line in text.splitlines():
            self.assertNotIn(";", line)
        for element in (
            "+ hbox {",
            "+ boot_menu {",
            "+ label {",
            "+ image {",
            "+ progress_bar {",
            "+ vbox {",
        ):
            self.assertIn(element, text)
        self.assertIn("@TIMEOUT_NOTIFICATION_LONG@", text)
        for colour in re.findall(r'"(#[0-9a-fA-F]{6})"', text):
            self.assertIsNotNone(HEX_COLOR.fullmatch(colour))

    def test_desktop_asset_fields(self) -> None:
        parser = configparser.ConfigParser(interpolation=None, strict=True)
        parser.optionxform = str
        parser.read_string(DESKTOP_ASSET.read_text(encoding="utf-8"))
        entry = parser["Desktop Entry"]
        self.assertEqual(entry["Type"], "Application")
        self.assertEqual(entry["Exec"], "/usr/local/bin/ephemeros-ui --tutorial-autostart")
        self.assertEqual(entry["Terminal"], "false")
        self.assertEqual(entry["X-GNOME-Autostart-enabled"], "true")
        self.assertTrue(entry["Name"])
        self.assertTrue(entry["Categories"].endswith(";"))

    @unittest.skipUnless(shutil.which("desktop-file-validate"), "desktop-file-validate missing")
    def test_desktop_asset_passes_desktop_file_validate(self) -> None:
        result = subprocess.run(
            ["desktop-file-validate", str(DESKTOP_ASSET)],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertNotIn("error:", result.stdout)


if __name__ == "__main__":
    unittest.main()

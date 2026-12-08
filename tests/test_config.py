"""Tests for command execution and YAML configuration schemas."""

from __future__ import annotations

import os
import stat
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from ephemeros.config import (
    BOOTLOADERS,
    DEFAULT_BLUEPRINT_DIR,
    DEFAULT_ETC_BLUEPRINT_DIR,
    DEFAULT_LOCAL_ACCOUNT_PATH,
    DEFAULT_THEME_PALETTE,
    FALLBACK_LOCAL_ACCOUNT_PATH,
    GRUB_THEME_MODES,
    PRESET_NAME_RE,
    THEME_PALETTE_IDS,
    TUTORIAL_DISABLED_STATE,
    AccountConfig,
    BaseConfig,
    ConfigValidationError,
    CredentialLeakError,
    PackageSet,
    PresetConfig,
    ProjectEntry,
    ProjectsConfig,
    ShellVariant,
    UpstreamInstaller,
    is_tutorial_disabled,
    load_account_config,
    load_base_config,
    load_preset_config,
    load_projects_config,
    resolve_account_path,
    resolve_blueprint_dir,
    resolve_dots_state_dir,
    resolve_invoking_user,
    save_account_config,
    save_base_config,
    save_preset_config,
    save_projects_config,
    set_tutorial_disabled,
    tutorial_state_path,
    validate_preset_name,
)
from ephemeros.runner import (
    CommandError,
    CommandRunner,
    CommandResult,
    DryRunRunner,
    EphemerosError,
    SubprocessRunner,
)


class SubprocessRunnerTests(unittest.TestCase):
    def test_runs_real_command(self) -> None:
        runner = SubprocessRunner()
        result = runner.run([sys.executable, "-c", "print('hello')"])
        self.assertIsInstance(result, CommandResult)
        self.assertEqual(result.returncode, 0)
        self.assertEqual(result.stdout, "hello\n")
        self.assertEqual(runner.history, [(sys.executable, "-c", "print('hello')")])

    def test_non_zero_exit_raises_when_checking(self) -> None:
        runner = SubprocessRunner()
        with self.assertRaises(CommandError) as ctx:
            runner.run([sys.executable, "-c", "import sys; sys.exit(3)"])
        self.assertEqual(ctx.exception.code, "COMMAND_FAILED")
        self.assertEqual(ctx.exception.result.returncode, 3)

    def test_non_zero_exit_returns_when_not_checking(self) -> None:
        runner = SubprocessRunner()
        result = runner.run([sys.executable, "-c", "import sys; sys.exit(4)"], check=False)
        self.assertEqual(result.returncode, 4)
        self.assertFalse(result.ok)

    def test_missing_binary(self) -> None:
        runner = SubprocessRunner()
        with self.assertRaises(CommandError) as ctx:
            runner.run(["ephemeros-definitely-not-a-real-binary"])
        self.assertEqual(ctx.exception.result.returncode, 127)

        lenient = runner.run(["ephemeros-definitely-not-a-real-binary"], check=False)
        self.assertEqual(lenient.returncode, 127)
        self.assertTrue(lenient.stderr)

    def test_dry_run_records_history_without_spawning(self) -> None:
        runner = DryRunRunner()
        self.assertIsInstance(runner, SubprocessRunner)
        self.assertTrue(runner.dry_run)

        result = runner.run(["mkfs.fat", "-F32", "/dev/nbd0p1"], cwd=Path("/"))
        self.assertEqual(result, CommandResult(("mkfs.fat", "-F32", "/dev/nbd0p1"), 0, "", ""))
        self.assertEqual(runner.history, [("mkfs.fat", "-F32", "/dev/nbd0p1")])

    def test_runner_protocol_is_satisfied(self) -> None:
        self.assertIsInstance(SubprocessRunner(), CommandRunner)
        self.assertIsInstance(DryRunRunner(), CommandRunner)

    def test_command_error_is_ephemeros_error(self) -> None:
        result = CommandResult(("false",), 1, "", "boom")
        error = CommandError(result)
        self.assertIsInstance(error, EphemerosError)
        self.assertIs(error.result, result)
        self.assertIn("boom", str(error))

    def test_error_code_override(self) -> None:
        error = EphemerosError("nope", code="CUSTOM")
        self.assertEqual(error.code, "CUSTOM")


class ConfigTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name).resolve()
        self.addCleanup(self._tmp.cleanup)


class BaseConfigTests(ConfigTestCase):
    def test_round_trip(self) -> None:
        cfg = BaseConfig(
            username="alice",
            hostname="ws-01",
            bootloader="limine",
            auto_reset=True,
            packages=PackageSet(pacman=["git", "vim"], aur=["yay"], flatpak=["org.gimp.GIMP"]),
            protected_packages=["linux"],
            permanent_paths=["/persist/home"],
            default_preset="plain-hyprland",
        )
        path = self.tmp / "base.yaml"
        save_base_config(path, cfg)
        self.assertEqual(load_base_config(path), cfg)
        self.assertEqual(BaseConfig.from_dict(cfg.to_dict()), cfg)

    def test_defaults_and_partial_document(self) -> None:
        path = self.tmp / "base.yaml"
        path.write_text("username: bob\n", encoding="utf-8")
        cfg = load_base_config(path)
        self.assertEqual(cfg.username, "bob")
        self.assertEqual(cfg.version, 1)
        self.assertEqual(cfg.bootloader, "systemd-boot")
        self.assertEqual(cfg.packages, PackageSet())

    def test_invalid_bootloader(self) -> None:
        with self.assertRaises(ConfigValidationError):
            BaseConfig.from_dict({"bootloader": "refind"})

    def test_grub_bootloader(self) -> None:
        self.assertIn("grub", BOOTLOADERS)
        cfg = BaseConfig.from_dict({"bootloader": "grub"})
        self.assertEqual(cfg.bootloader, "grub")
        self.assertEqual(BaseConfig.from_dict(cfg.to_dict()).bootloader, "grub")

    def test_grub_theme_mode(self) -> None:
        self.assertEqual(BaseConfig().grub_theme_mode, "preset-sync")
        for mode in GRUB_THEME_MODES:
            self.assertEqual(BaseConfig.from_dict({"grub_theme_mode": mode}).grub_theme_mode, mode)
        with self.assertRaises(ConfigValidationError):
            BaseConfig.from_dict({"grub_theme_mode": "breeze"})

    def test_sddm_theme(self) -> None:
        self.assertEqual(BaseConfig().sddm_theme, "astronaut")
        cfg = BaseConfig.from_dict({"sddm_theme": "sugar-candy"})
        self.assertEqual(cfg.sddm_theme, "sugar-candy")
        self.assertEqual(BaseConfig.from_dict(cfg.to_dict()), cfg)

    def test_bad_packages_shape(self) -> None:
        with self.assertRaises(ConfigValidationError):
            BaseConfig.from_dict({"packages": {"pacman": "git"}})

    def test_theme_palette_default_and_round_trip(self) -> None:
        self.assertEqual(BaseConfig().theme_palette, DEFAULT_THEME_PALETTE)
        self.assertIn(DEFAULT_THEME_PALETTE, THEME_PALETTE_IDS)
        cfg = BaseConfig(theme_palette="midnight-indigo")
        path = self.tmp / "base.yaml"
        save_base_config(path, cfg)
        self.assertEqual(load_base_config(path), cfg)
        self.assertEqual(BaseConfig.from_dict(cfg.to_dict()).theme_palette, "midnight-indigo")

    def test_legacy_base_yaml_without_palette_still_loads(self) -> None:
        path = self.tmp / "base.yaml"
        path.write_text("version: 1\nusername: bob\n", encoding="utf-8")
        cfg = load_base_config(path)
        self.assertEqual(cfg.theme_palette, DEFAULT_THEME_PALETTE)

    def test_unknown_theme_palette_rejected(self) -> None:
        with self.assertRaises(ConfigValidationError) as ctx:
            BaseConfig.from_dict({"theme_palette": "dracula"})
        self.assertIn("theme_palette", str(ctx.exception))
        with self.assertRaises(ConfigValidationError):
            BaseConfig.from_dict({"theme_palette": ""})


class PresetConfigTests(ConfigTestCase):
    def test_round_trip(self) -> None:
        cfg = PresetConfig(
            name="hyprland-dev",
            description="Hyprland plus a dev toolchain",
            packages=PackageSet(pacman=["hyprland"], aur=["visual-studio-code-bin"]),
            dot_packages=["hyprland", "kitty"],
            services=["pipewire", "NetworkManager"],
        )
        preset_dir = self.tmp / "presets" / cfg.name
        save_preset_config(preset_dir, cfg)
        self.assertTrue((preset_dir / "preset.yaml").is_file())
        self.assertEqual(load_preset_config(preset_dir), cfg)

    def test_load_rejects_unsafe_name(self) -> None:
        preset_dir = self.tmp / "presets" / "whatever"
        preset_dir.mkdir(parents=True)
        (preset_dir / "preset.yaml").write_text("name: ../evil\n", encoding="utf-8")
        with self.assertRaises(ConfigValidationError) as ctx:
            load_preset_config(preset_dir)
        self.assertEqual(ctx.exception.code, "INVALID_PRESET_NAME")

    def test_save_rejects_unsafe_name(self) -> None:
        cfg = PresetConfig(name="UPPER")
        with self.assertRaises(ConfigValidationError):
            save_preset_config(self.tmp / "presets" / "UPPER", cfg)

    def test_round_trip_with_variants_and_installers(self) -> None:
        cfg = PresetConfig(
            name="zsh-workstation",
            description="zsh sessions with upstream tooling",
            packages=PackageSet(pacman=["zsh"]),
            dot_packages=["zsh"],
            services=["NetworkManager"],
            default_session="zsh",
            sessions=["zsh", "fish"],
            shell_variants={
                "zsh": ShellVariant(
                    session="zsh",
                    dot_packages=["zsh", "p10k"],
                    upstream_installer="oh-my-zsh",
                    description="oh-my-zsh powered shell",
                ),
                "fish": ShellVariant(session="fish"),
            },
            upstream_installers=[
                UpstreamInstaller(
                    name="oh-my-zsh",
                    repo="ohmyzsh/ohmyzsh",
                    url="https://github.com/ohmyzsh/ohmyzsh",
                    command=["sh", "-c", "install.sh"],
                    shell_variant="zsh",
                    description="frameworks for zsh",
                ),
                UpstreamInstaller(name="starship"),
            ],
        )
        preset_dir = self.tmp / "presets" / cfg.name
        save_preset_config(preset_dir, cfg)
        self.assertEqual(load_preset_config(preset_dir), cfg)
        self.assertEqual(PresetConfig.from_dict(cfg.to_dict()), cfg)

    def test_legacy_preset_without_new_keys_loads(self) -> None:
        preset_dir = self.tmp / "presets" / "legacy"
        preset_dir.mkdir(parents=True)
        (preset_dir / "preset.yaml").write_text(
            "name: legacy\n"
            "description: pre-0.2 preset\n"
            "packages:\n"
            "  pacman:\n"
            "    - git\n"
            "dot_packages:\n"
            "  - hyprland\n"
            "services:\n"
            "  - NetworkManager\n",
            encoding="utf-8",
        )
        cfg = load_preset_config(preset_dir)
        self.assertEqual(cfg.name, "legacy")
        self.assertEqual(cfg.dot_packages, ["hyprland"])
        self.assertEqual(cfg.default_session, "")
        self.assertEqual(cfg.sessions, [])
        self.assertEqual(cfg.shell_variants, {})
        self.assertEqual(cfg.upstream_installers, [])


class ShellVariantTests(unittest.TestCase):
    def test_from_mapping(self) -> None:
        variant = ShellVariant.from_dict(
            {
                "session": "zsh",
                "dot_packages": ["zsh", "p10k"],
                "upstream_installer": "oh-my-zsh",
                "description": "zsh shell",
            }
        )
        self.assertEqual(
            variant,
            ShellVariant(
                session="zsh",
                dot_packages=["zsh", "p10k"],
                upstream_installer="oh-my-zsh",
                description="zsh shell",
            ),
        )
        self.assertEqual(ShellVariant.from_dict(variant.to_dict()), variant)

    def test_list_shorthand(self) -> None:
        variant = ShellVariant.from_dict(["zsh", "p10k"])
        self.assertEqual(variant, ShellVariant(dot_packages=["zsh", "p10k"]))
        self.assertEqual(variant.session, "")

    def test_rejects_invalid_type(self) -> None:
        for bad in ("zsh", 5, None):
            with self.subTest(bad=bad):
                with self.assertRaises(ConfigValidationError):
                    ShellVariant.from_dict(bad)

    def test_rejects_non_string_list_items(self) -> None:
        with self.assertRaises(ConfigValidationError):
            ShellVariant.from_dict(["zsh", 1])


class UpstreamInstallerTests(unittest.TestCase):
    def test_from_mapping(self) -> None:
        installer = UpstreamInstaller.from_dict(
            {
                "name": "oh-my-zsh",
                "repo": "ohmyzsh/ohmyzsh",
                "url": "https://github.com/ohmyzsh/ohmyzsh",
                "command": ["sh", "-c", "install.sh"],
                "shell_variant": "zsh",
                "description": "zsh framework",
            }
        )
        self.assertEqual(installer.name, "oh-my-zsh")
        self.assertEqual(installer.command, ["sh", "-c", "install.sh"])
        self.assertEqual(UpstreamInstaller.from_dict(installer.to_dict()), installer)

    def test_string_shorthand(self) -> None:
        installer = UpstreamInstaller.from_dict("starship")
        self.assertEqual(installer, UpstreamInstaller(name="starship"))

    def test_rejects_empty_name(self) -> None:
        for bad in ("", "   "):
            with self.subTest(bad=bad):
                with self.assertRaises(ConfigValidationError):
                    UpstreamInstaller.from_dict(bad)
        with self.assertRaises(ConfigValidationError):
            UpstreamInstaller.from_dict({"repo": "ohmyzsh/ohmyzsh"})

    def test_rejects_invalid_type(self) -> None:
        with self.assertRaises(ConfigValidationError):
            UpstreamInstaller.from_dict(5)


class TutorialStateTests(ConfigTestCase):
    def test_state_path(self) -> None:
        self.assertEqual(
            tutorial_state_path(self.tmp),
            self.tmp / ".state" / TUTORIAL_DISABLED_STATE,
        )

    def test_disabled_when_marker_is_one(self) -> None:
        path = set_tutorial_disabled(True, self.tmp)
        self.assertTrue(path.is_file())
        self.assertEqual(path.read_text(encoding="utf-8"), "1\n")
        self.assertTrue(is_tutorial_disabled(self.tmp))

    def test_not_disabled_without_marker(self) -> None:
        self.assertFalse(is_tutorial_disabled(self.tmp / "missing"))

    def test_not_disabled_for_other_content(self) -> None:
        path = tutorial_state_path(self.tmp)
        path.parent.mkdir(parents=True)
        path.write_text("0\n", encoding="utf-8")
        self.assertFalse(is_tutorial_disabled(self.tmp))

    def test_clear_removes_marker(self) -> None:
        self.assertTrue(set_tutorial_disabled(True, self.tmp).is_file())
        path = set_tutorial_disabled(False, self.tmp)
        self.assertFalse(path.exists())
        self.assertFalse(is_tutorial_disabled(self.tmp))
        self.assertFalse(set_tutorial_disabled(False, self.tmp).exists())

    def test_unreadable_marker_is_not_disabled(self) -> None:
        path = tutorial_state_path(self.tmp)
        path.parent.mkdir(parents=True)
        path.mkdir()
        self.assertFalse(is_tutorial_disabled(self.tmp))


class ValidatePresetNameTests(unittest.TestCase):
    def test_accepts_valid_names(self) -> None:
        for name in ("plain-hyprland", "dev", "a", "a1_b-2", "x" * 63):
            self.assertEqual(validate_preset_name(name), name)
            self.assertIsNotNone(PRESET_NAME_RE.match(name))

    def test_rejects_invalid_names(self) -> None:
        for name in ("../evil", "UPPER", "", "-leading", "with space", "x" * 64, "a/b"):
            with self.subTest(name=name):
                with self.assertRaises(ConfigValidationError) as ctx:
                    validate_preset_name(name)
                self.assertEqual(ctx.exception.code, "INVALID_PRESET_NAME")


class ProjectsConfigTests(ConfigTestCase):
    def test_round_trip(self) -> None:
        cfg = ProjectsConfig(
            permanent_paths=["/persist/projects"],
            projects=[
                ProjectEntry(
                    name="arch-ephemeros",
                    repo="git@github.com:alice/arch-ephemeros.git",
                    path="/persist/projects/arch-ephemeros",
                    branch="main",
                    permanent=True,
                )
            ],
        )
        path = self.tmp / "projects.yaml"
        save_projects_config(path, cfg)
        self.assertEqual(load_projects_config(path), cfg)

    def test_missing_required_field(self) -> None:
        with self.assertRaises(ConfigValidationError):
            ProjectEntry.from_dict({"name": "x", "repo": "y"})


class AccountConfigTests(ConfigTestCase):
    def make_account(self) -> AccountConfig:
        return AccountConfig(
            github_username="alice",
            git_name="Alice",
            git_email="alice@example.com",
            blueprint_repo="alice/blueprint",
            default_branch="main",
            linked_at="2026-01-01T00:00:00Z",
            auth_mode="ssh",
        )

    def test_round_trip(self) -> None:
        cfg = self.make_account()
        target = self.tmp / "state" / "account.yaml"
        written = save_account_config(cfg, target)
        self.assertEqual(written, target)
        self.assertEqual(load_account_config(target), cfg)

    def test_missing_file_returns_none(self) -> None:
        self.assertIsNone(load_account_config(self.tmp / "nope" / "account.yaml"))

    def test_missing_required_field(self) -> None:
        with self.assertRaises(ConfigValidationError):
            AccountConfig.from_dict({"github_username": "alice"})

    def test_invalid_auth_mode(self) -> None:
        with self.assertRaises(ConfigValidationError):
            AccountConfig.from_dict({**self.make_account().to_dict(), "auth_mode": "token"})

    def test_enforces_0600(self) -> None:
        target = self.tmp / "state" / "account.yaml"
        save_account_config(self.make_account(), target)
        mode = stat.S_IMODE(target.stat().st_mode)
        self.assertEqual(mode, 0o600)

    def test_atomic_write_text_preserves_existing_mode_or_defaults_0644(self) -> None:
        from ephemeros.config import atomic_write_text

        new_file = self.tmp / "base.yaml"
        atomic_write_text(new_file, "version: 1\n")
        self.assertEqual(stat.S_IMODE(new_file.stat().st_mode), 0o644)
        os.chmod(new_file, 0o664)
        atomic_write_text(new_file, "version: 2\n")
        self.assertEqual(stat.S_IMODE(new_file.stat().st_mode), 0o664)

    def test_refuses_path_inside_git_repo(self) -> None:
        repo = self.tmp / "repo"
        (repo / ".git").mkdir(parents=True)
        with self.assertRaises(CredentialLeakError) as ctx:
            save_account_config(self.make_account(), repo / "state" / "account.yaml")
        self.assertEqual(ctx.exception.code, "TRACKED_ACCOUNT_PATH")
        self.assertFalse((repo / "state" / "account.yaml").exists())

    def test_refuses_path_inside_blueprint(self) -> None:
        blueprint = self.tmp / "blueprint"
        (blueprint / "presets").mkdir(parents=True)
        (blueprint / "base.yaml").write_text("version: 1\n", encoding="utf-8")
        with self.assertRaises(CredentialLeakError) as ctx:
            save_account_config(self.make_account(), blueprint / "local" / "account.yaml")
        self.assertEqual(ctx.exception.code, "TRACKED_ACCOUNT_PATH")
        self.assertFalse((blueprint / "local" / "account.yaml").exists())


class ResolveAccountPathTests(ConfigTestCase):
    def test_uses_persist_state_when_writable(self) -> None:
        self.assertEqual(
            resolve_account_path(self.tmp),
            self.tmp / ".state" / "account.yaml",
        )

    def test_falls_back_when_persist_missing(self) -> None:
        missing = self.tmp / "does-not-exist"
        self.assertEqual(resolve_account_path(missing), FALLBACK_LOCAL_ACCOUNT_PATH.expanduser())

    def test_default_constants(self) -> None:
        self.assertEqual(DEFAULT_LOCAL_ACCOUNT_PATH, Path("/persist/.state/account.yaml"))
        self.assertEqual(DEFAULT_BLUEPRINT_DIR, Path("/persist/blueprint"))
        self.assertEqual(DEFAULT_ETC_BLUEPRINT_DIR, Path("/etc/ephemeros/blueprint"))


class ResolveBlueprintDirTests(ConfigTestCase):
    def test_explicit_path_wins(self) -> None:
        custom = self.tmp / "somewhere"
        self.assertEqual(
            resolve_blueprint_dir(custom, self.tmp / "persist"), custom
        )

    def test_persist_blueprint_when_base_yaml_exists(self) -> None:
        persist = self.tmp / "persist"
        blueprint = persist / "blueprint"
        blueprint.mkdir(parents=True)
        (blueprint / "base.yaml").write_text("version: 1\n", encoding="utf-8")
        self.assertEqual(resolve_blueprint_dir(None, persist), blueprint)

    def test_persist_blueprint_directory_alone_is_enough(self) -> None:
        persist = self.tmp / "persist"
        blueprint = persist / "blueprint"
        blueprint.mkdir(parents=True)
        self.assertEqual(resolve_blueprint_dir(None, persist), blueprint)

    def test_falls_back_to_etc_blueprint(self) -> None:
        etc = self.tmp / "etc-blueprint"
        etc.mkdir()
        (etc / "base.yaml").write_text("version: 1\n", encoding="utf-8")
        with mock.patch("ephemeros.config.DEFAULT_ETC_BLUEPRINT_DIR", etc):
            self.assertEqual(resolve_blueprint_dir(None, self.tmp / "gone"), etc)

    def test_defaults_to_persist_blueprint_when_nothing_exists(self) -> None:
        persist = self.tmp / "persist"
        with mock.patch("ephemeros.config.DEFAULT_ETC_BLUEPRINT_DIR", self.tmp / "no-etc"):
            self.assertEqual(resolve_blueprint_dir(None, persist), persist / "blueprint")


class ResolveInvokingUserTests(ConfigTestCase):
    def test_unprivileged_reports_current_user(self) -> None:
        with (
            mock.patch("os.geteuid", return_value=1000),
            mock.patch.dict(os.environ, {"USER": "alice"}, clear=False),
        ):
            home, username, owner_ids = resolve_invoking_user()
        self.assertEqual(home, Path.home())
        self.assertEqual(username, "alice")
        self.assertIsNone(owner_ids)

    def test_explicit_home_wins_for_unprivileged(self) -> None:
        target = self.tmp / "home" / "alice"
        with mock.patch("os.geteuid", return_value=1000):
            home, username, owner_ids = resolve_invoking_user(target)
        self.assertEqual(home, target)
        self.assertIsNone(owner_ids)

    def test_root_with_fake_explicit_home_has_no_owner_ids(self) -> None:
        fake = self.tmp / "home" / "ephemeros-unittest-user-9f3c"
        with mock.patch("os.geteuid", return_value=0):
            home, username, owner_ids = resolve_invoking_user(fake)
        self.assertEqual(home, fake)
        self.assertIsNone(owner_ids)

    def test_root_explicit_home_matches_pwd_entry_by_dir(self) -> None:
        target = self.tmp / "home" / "alice"
        pw = mock.Mock(pw_dir=str(target), pw_name="alice", pw_uid=1000, pw_gid=100)
        with (
            mock.patch("os.geteuid", return_value=0),
            mock.patch("pwd.getpwall", return_value=[pw]),
        ):
            home, username, owner_ids = resolve_invoking_user(target)
        self.assertEqual(home, target)
        self.assertEqual(username, "alice")
        self.assertEqual(owner_ids, (1000, 100))

    def test_root_uses_pkexec_uid_first(self) -> None:
        pw = mock.Mock(pw_dir="/home/alice", pw_name="alice", pw_uid=1000, pw_gid=1000)
        with (
            mock.patch("os.geteuid", return_value=0),
            mock.patch.dict(os.environ, {"PKEXEC_UID": "1000", "SUDO_UID": "1001"}, clear=True),
            mock.patch("pwd.getpwuid", return_value=pw) as getpwuid,
        ):
            home, username, owner_ids = resolve_invoking_user()
        getpwuid.assert_called_once_with(1000)
        self.assertEqual(home, Path("/home/alice"))
        self.assertEqual(username, "alice")
        self.assertEqual(owner_ids, (1000, 1000))

    def test_root_skips_uid_zero_and_falls_back_to_sudo_user(self) -> None:
        pw = mock.Mock(pw_dir="/home/bob", pw_name="bob", pw_uid=1001, pw_gid=100)
        with (
            mock.patch("os.geteuid", return_value=0),
            mock.patch.dict(
                os.environ, {"PKEXEC_UID": "0", "SUDO_UID": "0", "SUDO_USER": "bob"}, clear=True
            ),
            mock.patch("pwd.getpwnam", return_value=pw),
        ):
            home, username, owner_ids = resolve_invoking_user()
        self.assertEqual(home, Path("/home/bob"))
        self.assertEqual(username, "bob")
        self.assertEqual(owner_ids, (1001, 100))

    def test_root_base_username_requires_existing_dir(self) -> None:
        real_home = self.tmp / "home" / "carol"
        real_home.mkdir(parents=True)
        pw = mock.Mock(pw_dir=str(real_home), pw_name="carol", pw_uid=1002, pw_gid=100)
        with (
            mock.patch("os.geteuid", return_value=0),
            mock.patch.dict(os.environ, {}, clear=True),
            mock.patch("pwd.getpwnam", return_value=pw),
        ):
            home, username, owner_ids = resolve_invoking_user(base_username="carol")
        self.assertEqual(home, real_home)
        self.assertEqual(username, "carol")
        self.assertEqual(owner_ids, (1002, 100))

        ghost = mock.Mock(pw_dir=str(self.tmp / "missing"), pw_name="dave", pw_uid=1003, pw_gid=0)
        with (
            mock.patch("os.geteuid", return_value=0),
            mock.patch.dict(os.environ, {}, clear=True),
            mock.patch("pwd.getpwnam", return_value=ghost),
        ):
            home, username, owner_ids = resolve_invoking_user(base_username="dave")
        self.assertEqual(home, Path.home())
        self.assertIsNone(username)
        self.assertIsNone(owner_ids)


class ResolveDotsStateDirTests(ConfigTestCase):
    def test_persist_state_dots_when_writable(self) -> None:
        persist = self.tmp / "persist"
        (persist / "state").mkdir(parents=True)
        with mock.patch("os.geteuid", return_value=1000):
            path = resolve_dots_state_dir(self.tmp / "home", persist)
        self.assertEqual(path, persist / "state" / "dots")

    def test_xdg_state_home_fallback_for_users(self) -> None:
        persist = self.tmp / "missing-persist"
        xdg = self.tmp / "xdg-state"
        with mock.patch("os.geteuid", return_value=1000):
            path = resolve_dots_state_dir(
                self.tmp / "home", persist, env={"XDG_STATE_HOME": str(xdg)}
            )
        self.assertEqual(path, xdg / "ephemeros")

    def test_relative_xdg_state_home_is_ignored(self) -> None:
        home = self.tmp / "home"
        with mock.patch("os.geteuid", return_value=1000):
            path = resolve_dots_state_dir(
                home, self.tmp / "missing-persist", env={"XDG_STATE_HOME": "relative/path"}
            )
        self.assertEqual(path, home / ".local" / "state" / "ephemeros")

    def test_root_without_writable_persist_falls_back_to_home_tree(self) -> None:
        home = self.tmp / "home"
        with (
            mock.patch("os.geteuid", return_value=0),
            mock.patch.dict(os.environ, {"XDG_STATE_HOME": str(self.tmp / "xdg")}, clear=False),
        ):
            path = resolve_dots_state_dir(home, self.tmp / "missing-persist")
        self.assertEqual(path, home / ".local" / "state" / "ephemeros")


if __name__ == "__main__":
    unittest.main()

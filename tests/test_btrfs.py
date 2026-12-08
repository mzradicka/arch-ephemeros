"""Tests for the btrfs subvolume manager, reset scheduler and boot generators."""

from __future__ import annotations

import json
import os
import shutil
import stat
import tempfile
import unittest
from pathlib import Path
from typing import Mapping, Sequence

from ephemeros.btrfs import (
    DEFAULT_GRUB_D_DIR,
    LIMINE_BEGIN,
    LIMINE_END,
    MANAGED_HEADER,
    BtrfsError,
    BtrfsStatus,
    PersistBinding,
    SubvolumeInfo,
    add_permanent_path,
    create_snapshot,
    default_persist_bindings,
    delete_subvolume_recursive,
    ensure_persist_shared_permissions,
    generate_systemd_mount_units,
    get_status,
    list_subvolumes,
    load_permanent_paths,
    prepare_persist_dirs,
    promote_live_to_preset,
    remove_permanent_path,
    reset_live_on_top,
    resolve_baseline_subvols,
    rollback_golden,
    schedule_reset,
    set_auto_reset,
    sync_bootloader_entries,
    systemd_escape_path,
)
from ephemeros.runner import CommandError, CommandResult


LIST_SAMPLE = "\n".join(
    [
        "ID 256 gen 15 top level 5 path @",
        "ID 257 gen 9 top level 5 path @live-root",
        "ID 258 gen 9 top level 5 path @live-home",
        "ID 261 gen 5 top level 5 path @presets/work-root",
        "ID 262 gen 5 top level 5 path @presets/work-home",
    ]
)


class FakeRunner:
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


class EmuRunner:
    """Emulates ``btrfs subvolume`` snapshot/delete/list on a plain temp tree."""

    def __init__(self) -> None:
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
        parts = list(command)

        if parts[:3] == ["btrfs", "subvolume", "snapshot"]:
            args = parts[3:]
            if args and args[0] == "-r":
                args = args[1:]
            src, dst = Path(args[0]), Path(args[1])
            if not src.exists():
                return self._fail(command, check, f"no such subvolume {src}")
            if dst.exists():
                shutil.rmtree(dst, ignore_errors=True)
            shutil.copytree(src, dst)
            return CommandResult(command, 0, "", "")

        if parts[:3] == ["btrfs", "subvolume", "delete"]:
            shutil.rmtree(Path(parts[3]), ignore_errors=True)
            return CommandResult(command, 0, "", "")

        # btrfs subvolume list -> no nested children in the emu tree.
        return CommandResult(command, 0, "", "")

    def _fail(self, command: tuple[str, ...], check: bool, msg: str) -> CommandResult:
        result = CommandResult(command, 1, "", msg)
        if check:
            raise CommandError(result)
        return result


def _deletes(runner: object) -> list[str]:
    return [
        c[3]
        for c in runner.history  # type: ignore[attr-defined]
        if c[:3] == ("btrfs", "subvolume", "delete")
    ]


# --------------------------------------------------------------------------
# systemd_escape_path
# --------------------------------------------------------------------------


class SystemdEscapePathTests(unittest.TestCase):
    def test_required_invariant_networkmanager(self) -> None:
        self.assertEqual(
            systemd_escape_path("/etc/NetworkManager/system-connections", "mount"),
            "etc-NetworkManager-system\\x2dconnections.mount",
        )

    def test_required_invariant_ssh(self) -> None:
        self.assertEqual(
            systemd_escape_path("/home/arch/.ssh", "mount"),
            "home-arch-.ssh.mount",
        )

    def test_leading_dot_escaped(self) -> None:
        self.assertEqual(systemd_escape_path("/.ssh"), "\\x2essh")

    def test_root_and_empty(self) -> None:
        self.assertEqual(systemd_escape_path("/"), "-")
        self.assertEqual(systemd_escape_path(""), "-")
        self.assertEqual(systemd_escape_path("///"), "-")

    def test_dashes_escape_but_separators_stay(self) -> None:
        self.assertEqual(systemd_escape_path("/foo-bar/baz"), "foo\\x2dbar-baz")

    def test_colon_and_underscore_verbatim(self) -> None:
        self.assertEqual(systemd_escape_path("/dev/ttyS0:1_x"), "dev-ttyS0:1_x")

    def test_interior_dot_verbatim(self) -> None:
        self.assertEqual(systemd_escape_path("/var/lib/app.cache"), "var-lib-app.cache")

    def test_path_object_input(self) -> None:
        self.assertEqual(systemd_escape_path(Path("/a/b"), "mount"), "a-b.mount")

    def test_trailing_slash_stripped(self) -> None:
        self.assertEqual(systemd_escape_path("/a/b/"), "a-b")

    def test_nonascii_escaped_per_utf8_byte(self) -> None:
        self.assertEqual(systemd_escape_path("/café"), "caf\\xc3\\xa9")


# --------------------------------------------------------------------------
# list_subvolumes / create_snapshot
# --------------------------------------------------------------------------


class SubvolumeListingTests(unittest.TestCase):
    def test_parse(self) -> None:
        runner = FakeRunner({"btrfs subvolume list /mnt": (0, LIST_SAMPLE, "")})
        result = list_subvolumes(Path("/mnt"), runner)
        self.assertEqual([info.subvol_id for info in result], [256, 257, 258, 261, 262])
        self.assertEqual(
            [info.path for info in result],
            ["@", "@live-root", "@live-home", "@presets/work-root", "@presets/work-home"],
        )
        self.assertIn(SubvolumeInfo(257, "@live-root"), result)

    def test_blank_and_garbage_lines_skipped(self) -> None:
        stdout = "\n".join(["garbage", "", LIST_SAMPLE.splitlines()[0], "ID x gen y path z"])
        runner = FakeRunner({"btrfs subvolume list /mnt": (0, stdout, "")})
        result = list_subvolumes(Path("/mnt"), runner)
        self.assertEqual([i.path for i in result], ["@"])

    def test_snapshot_argv(self) -> None:
        runner = FakeRunner()
        create_snapshot(Path("/mnt/@g"), Path("/mnt/@l"), runner)
        self.assertEqual(
            runner.history[-1],
            ("btrfs", "subvolume", "snapshot", "/mnt/@g", "/mnt/@l"),
        )

    def test_snapshot_readonly_argv(self) -> None:
        runner = FakeRunner()
        create_snapshot(Path("/mnt/@g"), Path("/mnt/@l"), runner, readonly=True)
        self.assertEqual(
            runner.history[-1],
            ("btrfs", "subvolume", "snapshot", "-r", "/mnt/@g", "/mnt/@l"),
        )


# --------------------------------------------------------------------------
# delete_subvolume_recursive
# --------------------------------------------------------------------------


class DeleteRecursiveTests(unittest.TestCase):
    def test_deepest_first_order(self) -> None:
        listing = "\n".join(
            [
                "ID 257 gen 1 top level 5 path @live-root",
                "ID 300 gen 1 top level 5 path @live-root/one",
                "ID 301 gen 1 top level 5 path @live-root/one/two",
                "ID 302 gen 1 top level 5 path @live-root/one/two/three",
            ]
        )
        runner = FakeRunner({"btrfs subvolume list -o /mnt/@live-root": (0, listing, "")})
        delete_subvolume_recursive(Path("/mnt/@live-root"), runner)
        self.assertEqual(
            _deletes(runner),
            [
                "/mnt/@live-root/one/two/three",
                "/mnt/@live-root/one/two",
                "/mnt/@live-root/one",
                "/mnt/@live-root",
            ],
        )

    def test_falls_back_to_plain_list(self) -> None:
        listing = "ID 310 gen 1 top level 5 path nested"
        runner = FakeRunner(
            {
                "btrfs subvolume list -o /mnt/@x": (1, "", "bad flag"),
                "btrfs subvolume list /mnt/@x": (0, listing, ""),
            }
        )
        delete_subvolume_recursive(Path("/mnt/@x"), runner)
        self.assertEqual(_deletes(runner), ["/mnt/@x/nested", "/mnt/@x"])

    def test_no_children(self) -> None:
        runner = FakeRunner()
        delete_subvolume_recursive(Path("/mnt/@solo"), runner)
        self.assertEqual(_deletes(runner), ["/mnt/@solo"])


# --------------------------------------------------------------------------
# resolve_baseline_subvols / scheduling / status
# --------------------------------------------------------------------------


class BaselineResolutionTests(unittest.TestCase):
    def test_golden(self) -> None:
        self.assertEqual(
            resolve_baseline_subvols("golden"), ("@golden-root", "@golden-home")
        )

    def test_preset(self) -> None:
        self.assertEqual(
            resolve_baseline_subvols("preset:work"),
            ("@presets/work-root", "@presets/work-home"),
        )

    def test_invalid_names(self) -> None:
        for bad in ("preset:BAD", "preset:a/b", "preset:", "nonsense", ""):
            with self.subTest(bad=bad):
                with self.assertRaises(BtrfsError) as ctx:
                    resolve_baseline_subvols(bad)
                self.assertEqual(ctx.exception.code, "INVALID_RESET_TARGET")


class ResetSchedulingTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.persist = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_schedule_and_clear(self) -> None:
        path = schedule_reset("golden", self.persist)
        self.assertEqual(path, self.persist / ".state/reset_target")
        self.assertEqual(path.read_text(), "golden")
        schedule_reset("preset:work", self.persist)
        self.assertEqual(path.read_text(), "preset:work")
        cleared = schedule_reset("clear", self.persist)
        self.assertFalse(cleared.exists())

    def test_schedule_rejects_bad_target(self) -> None:
        with self.assertRaises(BtrfsError) as ctx:
            schedule_reset("bogus", self.persist)
        self.assertEqual(ctx.exception.code, "INVALID_RESET_TARGET")
        self.assertFalse((self.persist / ".state/reset_target").exists())

    def test_auto_reset(self) -> None:
        set_auto_reset(True, self.persist)
        self.assertEqual((self.persist / ".state/auto_reset").read_text(), "1\n")
        set_auto_reset(False, self.persist)
        self.assertEqual((self.persist / ".state/auto_reset").read_text(), "0\n")


class GetStatusTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.persist = Path(self._tmp.name) / "persist"
        (self.persist / ".state").mkdir(parents=True)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_defaults(self) -> None:
        runner = FakeRunner({"btrfs subvolume list /mnt": (0, LIST_SAMPLE, "")})
        status = get_status(Path("/mnt"), self.persist, runner)
        self.assertEqual(status.active_baseline, "golden")
        self.assertIsNone(status.reset_target)
        self.assertFalse(status.auto_reset)
        self.assertEqual(status.presets, ["work"])
        self.assertIn("@live-root", status.subvolumes)

    def test_state_files(self) -> None:
        (self.persist / ".state/active_baseline").write_text("preset:work\n")
        (self.persist / ".state/reset_target").write_text("golden")
        (self.persist / ".state/auto_reset").write_text("1\n")
        runner = FakeRunner({"btrfs subvolume list /mnt": (0, "", "")})
        status = get_status(Path("/mnt"), self.persist, runner)
        self.assertEqual(status, BtrfsStatus("preset:work", "golden", True, [], []))
        self.assertTrue(status.auto_reset)

    def test_degrades_gracefully_when_top_mount_inaccessible(self) -> None:
        (self.persist / "blueprint/presets/casual").mkdir(parents=True)
        (self.persist / "blueprint/presets/work").mkdir(parents=True)
        runner = FakeRunner(
            {"btrfs subvolume list /mnt": (1, "", "ERROR: cannot access '/mnt'")}
        )
        status = get_status(Path("/mnt"), self.persist, runner)
        self.assertEqual(status.subvolumes, [])
        self.assertEqual(status.presets, ["casual", "work"])


# --------------------------------------------------------------------------
# reset_live_on_top
# --------------------------------------------------------------------------


class ResetLiveTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.top = Path(self._tmp.name) / "mnt"
        self.top.mkdir()
        self.persist = Path(self._tmp.name) / "persist"
        (self.persist / ".state").mkdir(parents=True)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _make_subvol(self, name: str, marker: str) -> Path:
        sub = self.top / name
        sub.mkdir(parents=True, exist_ok=True)
        (sub / marker).write_text(marker)
        return sub

    def test_fail_safe_when_baseline_missing(self) -> None:
        live = self._make_subvol("@live-root", "junk")
        self._make_subvol("@live-home", "junkh")
        (self.persist / ".state/reset_target").write_text("golden")

        runner = EmuRunner()
        with self.assertRaises(BtrfsError) as ctx:
            reset_live_on_top(self.top, "golden", runner, persist_dir=self.persist)
        self.assertEqual(ctx.exception.code, "SUBVOLUME_NOT_FOUND")
        self.assertTrue((live / "junk").exists())
        self.assertTrue((self.persist / ".state/reset_target").exists())
        self.assertEqual(_deletes(runner), [], "nothing deleted when baseline missing")

    def test_fail_safe_when_home_baseline_missing(self) -> None:
        self._make_subvol("@golden-root", "g")
        live = self._make_subvol("@live-root", "junk")
        runner = EmuRunner()
        with self.assertRaises(BtrfsError) as ctx:
            reset_live_on_top(self.top, "golden", runner)
        self.assertEqual(ctx.exception.code, "SUBVOLUME_NOT_FOUND")
        self.assertTrue((live / "junk").exists())

    def test_success_rebuilds_live_and_clears_target(self) -> None:
        self._make_subvol("@golden-root", "golden-marker")
        self._make_subvol("@golden-home", "golden-home-marker")
        self._make_subvol("@live-root", "junk")
        self._make_subvol("@live-home", "junk")
        (self.persist / ".state/reset_target").write_text("golden")

        runner = EmuRunner()
        root, home = reset_live_on_top(self.top, "golden", runner, persist_dir=self.persist)

        self.assertEqual(root, self.top / "@live-root")
        self.assertEqual(home, self.top / "@live-home")
        self.assertFalse((root / "junk").exists())
        self.assertTrue((root / "golden-marker").exists())
        self.assertTrue((home / "golden-home-marker").exists())
        self.assertFalse((self.persist / ".state/reset_target").exists())
        self.assertEqual((self.persist / ".state/active_baseline").read_text(), "golden")

    def test_preset_target(self) -> None:
        self._make_subvol("@presets/work-root", "pw")
        self._make_subvol("@presets/work-home", "pw")
        runner = EmuRunner()
        root, _home = reset_live_on_top(self.top, "preset:work", runner)
        self.assertTrue((root / "pw").exists())


# --------------------------------------------------------------------------
# rollback_golden
# --------------------------------------------------------------------------


class RollbackGoldenTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.top = Path(self._tmp.name) / "mnt"
        self.top.mkdir()

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_swap_root_and_home(self) -> None:
        (self.top / "@golden-root").mkdir()
        (self.top / "@golden-root/current").write_text("current")
        (self.top / "@golden-root.prev").mkdir()
        (self.top / "@golden-root.prev/old").write_text("old")
        (self.top / "@golden-home").mkdir()
        (self.top / "@golden-home/hcur").write_text("hcur")
        (self.top / "@golden-home.prev").mkdir()
        (self.top / "@golden-home.prev/hold").write_text("hold")

        rollback_golden(self.top, FakeRunner())

        # root swapped
        self.assertTrue((self.top / "@golden-root/old").exists())
        self.assertFalse((self.top / "@golden-root/current").exists())
        self.assertTrue((self.top / "@golden-root.prev/current").exists())
        # home swapped too
        self.assertTrue((self.top / "@golden-home/hold").exists())
        self.assertTrue((self.top / "@golden-home.prev/hcur").exists())
        self.assertFalse((self.top / "@golden-root.tmp").exists())

    def test_root_only_swap_without_prev_home(self) -> None:
        (self.top / "@golden-root").mkdir()
        (self.top / "@golden-root/current").write_text("c")
        (self.top / "@golden-root.prev").mkdir()
        (self.top / "@golden-root.prev/old").write_text("o")
        (self.top / "@golden-home").mkdir()
        (self.top / "@golden-home/hcur").write_text("h")

        rollback_golden(self.top, FakeRunner())

        self.assertTrue((self.top / "@golden-root/old").exists())
        self.assertTrue((self.top / "@golden-home/hcur").exists())
        self.assertFalse((self.top / "@golden-home.prev").exists())

    def test_missing_prev_raises(self) -> None:
        (self.top / "@golden-root").mkdir()
        with self.assertRaises(BtrfsError) as ctx:
            rollback_golden(self.top, FakeRunner())
        self.assertEqual(ctx.exception.code, "SUBVOLUME_NOT_FOUND")


# --------------------------------------------------------------------------
# promote_live_to_preset
# --------------------------------------------------------------------------


class PromoteLiveTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.top = Path(self._tmp.name) / "mnt"
        self.top.mkdir()

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _live(self) -> None:
        (self.top / "@live-root").mkdir(parents=True, exist_ok=True)
        (self.top / "@live-root/new").write_text("new")
        (self.top / "@live-home").mkdir(parents=True, exist_ok=True)
        (self.top / "@live-home/h").write_text("h")

    def test_promote(self) -> None:
        self._live()
        root, home = promote_live_to_preset(self.top, "work", EmuRunner())
        self.assertEqual(root, self.top / "@presets/work-root")
        self.assertEqual(home, self.top / "@presets/work-home")
        self.assertTrue((root / "new").exists())
        self.assertTrue((home / "h").exists())
        self.assertFalse((self.top / "@presets/work-root.staging").exists())

    def test_repromote_overwrites(self) -> None:
        self._live()
        promote_live_to_preset(self.top, "work", EmuRunner())
        (self.top / "@live-root/new").write_text("v2")
        (self.top / "@live-root/added").write_text("a")
        root, _home = promote_live_to_preset(self.top, "work", EmuRunner())
        self.assertEqual((root / "new").read_text(), "v2")
        self.assertTrue((root / "added").exists())

    def test_invalid_name(self) -> None:
        self._live()
        with self.assertRaises(BtrfsError) as ctx:
            promote_live_to_preset(self.top, "BAD NAME", EmuRunner())
        self.assertEqual(ctx.exception.code, "INVALID_PRESET_NAME")

    def test_missing_live(self) -> None:
        with self.assertRaises(BtrfsError) as ctx:
            promote_live_to_preset(self.top, "work", EmuRunner())
        self.assertEqual(ctx.exception.code, "SUBVOLUME_NOT_FOUND")


# --------------------------------------------------------------------------
# permanent paths
# --------------------------------------------------------------------------


class PermanentPathTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.persist = Path(self._tmp.name) / "persist"
        (self.persist / ".state").mkdir(parents=True)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_add_and_load(self) -> None:
        binding = add_permanent_path(Path("/home/arch/.local/share/app"), self.persist, "arch")
        self.assertIsInstance(binding, PersistBinding)
        self.assertEqual(str(binding.target_path), "/home/arch/.local/share/app")
        loaded = load_permanent_paths(self.persist)
        self.assertEqual([str(b.target_path) for b in loaded], ["/home/arch/.local/share/app"])
        raw = json.loads((self.persist / ".state/permanent_paths.json").read_text())
        self.assertIsInstance(raw, list)

    def test_add_idempotent(self) -> None:
        add_permanent_path(Path("/home/arch/x"), self.persist, "arch")
        again = add_permanent_path(Path("/home/arch/x/"), self.persist, "arch")
        self.assertEqual(str(again.target_path), "/home/arch/x")
        self.assertEqual(len(load_permanent_paths(self.persist)), 1)

    def test_rejects_unsafe_roots(self) -> None:
        for bad in ("/", "/boot", "/etc", "/usr", "/var", "/persist", "/dev", "/proc", "/sys"):
            with self.subTest(bad=bad):
                with self.assertRaises(BtrfsError) as ctx:
                    add_permanent_path(Path(bad), self.persist, "arch")
                self.assertEqual(ctx.exception.code, "INVALID_PERSIST_PATH")
        self.assertEqual(load_permanent_paths(self.persist), [])

    def test_remove(self) -> None:
        add_permanent_path(Path("/home/arch/keep"), self.persist, "arch")
        add_permanent_path(Path("/home/arch/drop"), self.persist, "arch")
        self.assertTrue(remove_permanent_path(Path("/home/arch/drop"), self.persist))
        self.assertEqual(
            [str(b.target_path) for b in load_permanent_paths(self.persist)],
            ["/home/arch/keep"],
        )
        self.assertFalse(remove_permanent_path(Path("/home/arch/none"), self.persist))

    def test_load_empty(self) -> None:
        self.assertEqual(load_permanent_paths(self.persist / "missing"), [])


# --------------------------------------------------------------------------
# prepare_persist_dirs
# --------------------------------------------------------------------------


class PreparePersistTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.base = Path(self._tmp.name)
        self.persist = self.base / "persist"
        self.persist.mkdir()

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_seeding_from_existing_target(self) -> None:
        target = self.base / "etc-seed"
        target.mkdir()
        (target / "secret.conf").write_text("data")
        binding = PersistBinding(
            name="seedy", persist_rel="system/seedy", target_path=target, mode="0700"
        )
        created = prepare_persist_dirs(self.persist, [binding], runner=None)
        src = self.persist / "system/seedy"
        self.assertEqual(created, [src])
        self.assertTrue(src.is_dir())
        self.assertEqual((src / "secret.conf").read_text(), "data")
        self.assertEqual(stat.S_IMODE(src.stat().st_mode), 0o700)

    def test_creates_target_when_empty(self) -> None:
        target = self.base / "fresh-target"
        binding = PersistBinding(
            name="fresh", persist_rel="user/fresh", target_path=target, mode="0755"
        )
        created = prepare_persist_dirs(self.persist, [binding], runner=None)
        self.assertEqual(created, [self.persist / "user/fresh"])
        self.assertTrue(target.is_dir())
        self.assertEqual(stat.S_IMODE((self.persist / "user/fresh").stat().st_mode), 0o755)

    def test_root_chowns_home_intermediate_parents(self) -> None:
        from unittest import mock

        target = Path("/home/arch/.config/gh")
        binding = PersistBinding(
            name="gh-auth",
            persist_rel="system/gh",
            target_path=target,
            mode="0700",
            owner="arch:arch",
        )
        chowned: list[tuple[Path, int, int]] = []
        orig_mkdir = Path.mkdir
        orig_exists = Path.exists

        def fake_mkdir(path_self: Path, *args: object, **kwargs: object) -> None:
            if str(path_self).startswith("/home/arch"):
                return None
            return orig_mkdir(path_self, *args, **kwargs)  # type: ignore[arg-type]

        def fake_exists(path_self: Path) -> bool:
            if str(path_self).startswith("/home/arch"):
                return True
            return orig_exists(path_self)

        with (
            mock.patch("os.geteuid", return_value=0),
            mock.patch("ephemeros.btrfs._resolve_owner", return_value=(1000, 1000)),
            mock.patch("os.chown", side_effect=lambda p, u, g: chowned.append((Path(p), u, g))),
            mock.patch.object(Path, "mkdir", fake_mkdir),
            mock.patch.object(Path, "exists", fake_exists),
        ):
            prepare_persist_dirs(self.persist, [binding], runner=None)

        chown_paths = {p for p, _u, _g in chowned}
        self.assertIn(self.persist / "system/gh", chown_paths)
        self.assertIn(Path("/home/arch/.config/gh"), chown_paths)
        self.assertIn(Path("/home/arch/.config"), chown_paths)
        self.assertNotIn(Path("/home/arch"), chown_paths)

    def test_prepare_invokes_shared_permissions_as_root(self) -> None:
        from unittest import mock

        with (
            mock.patch("os.geteuid", return_value=0),
            mock.patch("ephemeros.btrfs.ensure_persist_shared_permissions") as ensure,
        ):
            prepare_persist_dirs(self.persist, [], runner=None)

        ensure.assert_called_once_with(self.persist)

    def test_prepare_skips_shared_permissions_for_users(self) -> None:
        from unittest import mock

        with (
            mock.patch("os.geteuid", return_value=1000),
            mock.patch("ephemeros.btrfs.ensure_persist_shared_permissions") as ensure,
        ):
            prepare_persist_dirs(self.persist, [], runner=None)

        ensure.assert_not_called()

    def test_prepare_swallows_permission_errors_from_helper(self) -> None:
        from unittest import mock

        with (
            mock.patch("os.geteuid", return_value=0),
            mock.patch(
                "ephemeros.btrfs.ensure_persist_shared_permissions",
                side_effect=PermissionError("read-only mock dir"),
            ),
        ):
            created = prepare_persist_dirs(self.persist, [], runner=None)

        self.assertEqual(created, [])


class EnsurePersistSharedPermissionsTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.persist = Path(self._tmp.name) / "persist"
        (self.persist / "state" / "dots").mkdir(parents=True)
        blueprint = self.persist / "blueprint" / "presets" / "work"
        blueprint.mkdir(parents=True)
        (blueprint / "preset.yaml").write_text("name: work\n", encoding="utf-8")
        self.script = blueprint / "sync.sh"
        self.script.write_text("#!/bin/sh\n", encoding="utf-8")
        os.chmod(self.script, 0o700)
        self.plain = self.persist / "state" / "dots" / "notes.txt"
        self.plain.write_text("hi\n", encoding="utf-8")
        self.account = self.persist / ".state" / "account.yaml"
        self.account.parent.mkdir(parents=True)
        self.account.write_text("secret: yes\n", encoding="utf-8")
        os.chmod(self.account, 0o600)

    def _call(self, gr_gid: int | None = 998):
        from unittest import mock

        chowned: list[tuple[str, int, int]] = []

        def fake_getgrnam(name: str) -> mock.Mock:
            if gr_gid is None:
                raise KeyError(name)
            return mock.Mock(gr_gid=gr_gid)

        with (
            mock.patch("ephemeros.btrfs.grp.getgrnam", side_effect=fake_getgrnam),
            mock.patch(
                "os.lchown", side_effect=lambda p, u, g: chowned.append((str(p), u, g))
            ),
        ):
            adjusted = ensure_persist_shared_permissions(self.persist)
        return adjusted, chowned

    def test_shared_directories_get_setgid_wheel(self) -> None:
        _adjusted, chowned = self._call()

        for directory in (
            self.persist / "state",
            self.persist / "state" / "dots",
            self.persist / "blueprint",
            self.persist / "blueprint" / "presets",
            self.persist / "blueprint" / "presets" / "work",
        ):
            self.assertEqual(
                stat.S_IMODE(directory.stat().st_mode), 0o2775, f"{directory} not 0o2775"
            )
            self.assertIn((str(directory), -1, 998), chowned)

    def test_files_get_group_rwX(self) -> None:
        self._call(gr_gid=998)

        script_mode = stat.S_IMODE(self.script.stat().st_mode)
        self.assertTrue(script_mode & stat.S_IRGRP)
        self.assertTrue(script_mode & stat.S_IWGRP)
        self.assertTrue(script_mode & stat.S_IXGRP)  # already owner-executable
        plain_mode = stat.S_IMODE(self.plain.stat().st_mode)
        self.assertTrue(plain_mode & stat.S_IRGRP)
        self.assertTrue(plain_mode & stat.S_IWGRP)
        self.assertFalse(plain_mode & stat.S_IXGRP)

    def test_account_yaml_stays_private(self) -> None:
        self._call(gr_gid=998)

        self.assertEqual(stat.S_IMODE(self.account.stat().st_mode), 0o600)

    def test_missing_wheel_group_is_ignored(self) -> None:
        adjusted, chowned = self._call(gr_gid=None)

        self.assertTrue(adjusted)
        self.assertEqual(chowned, [])  # no group known -> lchown never attempted
        self.assertEqual(
            stat.S_IMODE((self.persist / "state").stat().st_mode), 0o2775
        )


# --------------------------------------------------------------------------
# generate_systemd_mount_units
# --------------------------------------------------------------------------


class MountUnitTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.base = Path(self._tmp.name)
        self.persist = self.base / "persist"
        self.sysd = self.base / "systemd"
        self.sysd.mkdir()

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_writes_persist_and_bind_units(self) -> None:
        written = generate_systemd_mount_units("abcd-1234", "arch", self.persist, self.sysd)
        persist_unit = self.sysd / "persist.mount"
        self.assertIn(persist_unit, written)
        body = persist_unit.read_text()
        self.assertTrue(body.startswith(MANAGED_HEADER))
        self.assertIn("What=UUID=abcd-1234", body)
        self.assertIn("Type=btrfs", body)
        self.assertIn("Options=subvol=@persist,compress=zstd,noatime", body)

        nm = self.sysd / systemd_escape_path("/etc/NetworkManager/system-connections", "mount")
        self.assertIn(nm, written)
        nm_body = nm.read_text()
        self.assertIn("Options=bind", nm_body)
        self.assertIn("Where=/etc/NetworkManager/system-connections", nm_body)
        self.assertIn(f"What={self.persist}/system/NetworkManager/system-connections", nm_body)

    def test_extra_binding(self) -> None:
        extra = PersistBinding(
            name="cache", persist_rel="user/cache", target_path=Path("/home/arch/.cache")
        )
        written = generate_systemd_mount_units(
            "u", "arch", self.persist, self.sysd, extra_bindings=[extra]
        )
        self.assertIn(self.sysd / systemd_escape_path("/home/arch/.cache", "mount"), written)

    def test_stale_pruning_preserves_unmanaged(self) -> None:
        stale = self.sysd / "etc-old-stuff.mount"
        stale.write_text(f"{MANAGED_HEADER}\n[Unit]\nDescription=gone\n")
        handmade = self.sysd / "home-user-custom.mount"
        handmade.write_text("[Unit]\nDescription=user owned\n")
        keep = self.sysd / systemd_escape_path("/home/arch/.ssh", "mount")
        keep.write_text(f"{MANAGED_HEADER}\nOptions=bind\n")

        generate_systemd_mount_units("u", "arch", self.persist, self.sysd)

        self.assertFalse(stale.exists(), "managed stale unit should be pruned")
        self.assertTrue(handmade.exists(), "unmanaged unit must be preserved")
        self.assertTrue(keep.exists())


# --------------------------------------------------------------------------
# sync_bootloader_entries
# --------------------------------------------------------------------------


class BootloaderTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.boot = Path(self._tmp.name) / "boot"
        self.boot.mkdir(parents=True)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    # --- systemd-boot -----------------------------------------------------
    def test_systemd_boot_entries(self) -> None:
        entries = self.boot / "loader" / "entries"
        entries.mkdir(parents=True)
        (self.boot / "intel-ucode.img").write_text("ucode")

        written = sync_bootloader_entries(
            "systemd-boot", self.boot, "UUID-1", ["work", "play"], auto_reset=True
        )
        self.assertEqual(
            {p.name for p in written},
            {
                "ephemeros-live.conf",
                "ephemeros-reset-golden.conf",
                "ephemeros-preset-work.conf",
                "ephemeros-preset-play.conf",
            },
        )

        live = (entries / "ephemeros-live.conf").read_text()
        self.assertIn("initrd /intel-ucode.img", live)
        self.assertIn("initrd /initramfs-linux.img", live)
        self.assertIn("root=UUID=UUID-1", live)
        self.assertIn("rootflags=subvol=@live-root", live)
        self.assertNotIn("ephemeros.reset=", live)

        reset = (entries / "ephemeros-reset-golden.conf").read_text()
        self.assertIn("ephemeros.reset=golden", reset)
        self.assertIn("ephemeros.auto=1", reset)

        preset = (entries / "ephemeros-preset-work.conf").read_text()
        self.assertIn("ephemeros.reset=preset:work", preset)

    def test_systemd_boot_no_microcode(self) -> None:
        (self.boot / "loader" / "entries").mkdir(parents=True)
        sync_bootloader_entries("systemd-boot", self.boot, "U", [])
        live = (self.boot / "loader" / "entries/ephemeros-live.conf").read_text()
        self.assertNotIn("ucode", live)
        self.assertIn("initrd /initramfs-linux.img", live)

    def test_systemd_boot_stale_preset_cleanup(self) -> None:
        entries = self.boot / "loader" / "entries"
        entries.mkdir(parents=True)
        stale = entries / "ephemeros-preset-old.conf"
        stale.write_text("stale\n")
        keep = entries / "some-other.conf"
        keep.write_text("keep\n")

        sync_bootloader_entries("systemd-boot", self.boot, "U", ["work"])

        self.assertFalse(stale.exists(), "removed preset entry should be gone")
        self.assertTrue(keep.exists(), "non-ephemeros entry preserved")
        self.assertTrue((entries / "ephemeros-preset-work.conf").exists())

    def test_systemd_boot_rejects_bad_preset(self) -> None:
        (self.boot / "loader" / "entries").mkdir(parents=True)
        with self.assertRaises(BtrfsError) as ctx:
            sync_bootloader_entries("systemd-boot", self.boot, "U", ["Bad Name"])
        self.assertEqual(ctx.exception.code, "INVALID_RESET_TARGET")

    # --- limine -----------------------------------------------------------
    def test_limine_marker_preservation(self) -> None:
        conf = self.boot / "limine.conf"
        conf.write_text(
            "\n".join(
                [
                    "# user top comment",
                    "/boot_entry",
                    "    title Windows",
                    "    path boot():/EFI/Windows/bootx64.efi",
                    "/end_entry",
                    "",
                    LIMINE_BEGIN,
                    "/boot_entry",
                    "    title STALE",
                    "/end_entry",
                    LIMINE_END,
                    "# user bottom comment",
                ]
            )
        )
        (self.boot / "amd-ucode.img").write_text("ucode")

        written = sync_bootloader_entries("limine", self.boot, "LIM-UUID", ["work"])
        self.assertEqual(written, [conf])
        text = conf.read_text()
        # user entries outside the markers preserved, stale managed block gone
        self.assertIn("title Windows", text)
        self.assertIn("# user bottom comment", text)
        self.assertNotIn("title STALE", text)
        self.assertIn(LIMINE_BEGIN, text)
        self.assertIn(LIMINE_END, text)
        # Limine v9 keys
        self.assertIn("/boot_entry", text)
        self.assertIn("/end_entry", text)
        self.assertIn("protocol: linux", text)
        self.assertIn("kernel_path: boot():/vmlinuz-linux", text)
        self.assertIn("module_path: boot():/amd-ucode.img", text)
        self.assertIn("kernel_cmdline: root=UUID=LIM-UUID rootflags=subvol=@live-root rw", text)
        self.assertIn("ephemeros.reset=preset:work", text)
        # user entry stays above the managed block
        self.assertLess(text.index("title Windows"), text.index(LIMINE_BEGIN))

    def test_limine_creates_file_when_absent(self) -> None:
        conf = self.boot / "limine.conf"
        written = sync_bootloader_entries("limine", self.boot, "U", [])
        self.assertEqual(written, [conf])
        self.assertTrue(conf.exists())
        text = conf.read_text()
        self.assertIn(LIMINE_BEGIN, text)
        self.assertIn(LIMINE_END, text)

    # --- auto detection ---------------------------------------------------
    def test_auto_detects_limine_conf(self) -> None:
        (self.boot / "limine.conf").write_text("x\n")
        sync_bootloader_entries("auto", self.boot, "U", [])
        self.assertIn(LIMINE_BEGIN, (self.boot / "limine.conf").read_text())

    def test_auto_detects_limine_subdir(self) -> None:
        (self.boot / "limine").mkdir()
        conf = self.boot / "limine" / "limine.conf"
        conf.write_text(f"{LIMINE_BEGIN}\n{LIMINE_END}\n")
        sync_bootloader_entries("auto", self.boot, "U", [])
        self.assertIn("/boot_entry", conf.read_text())

    def test_auto_detects_efi_limine(self) -> None:
        (self.boot / "EFI" / "limine").mkdir(parents=True)
        sync_bootloader_entries("auto", self.boot, "U", [])
        self.assertIn(LIMINE_BEGIN, (self.boot / "limine.conf").read_text())

    def test_auto_detects_systemd_boot(self) -> None:
        (self.boot / "loader" / "entries").mkdir(parents=True)
        sync_bootloader_entries("auto", self.boot, "U", [])
        self.assertTrue((self.boot / "loader" / "entries/ephemeros-live.conf").exists())

    def test_auto_none_found(self) -> None:
        with self.assertRaises(BtrfsError) as ctx:
            sync_bootloader_entries("auto", self.boot, "U", [])
        self.assertEqual(ctx.exception.code, "BOOTLOADER_NOT_FOUND")

    # --- grub --------------------------------------------------------------
    def test_auto_detects_grub_dir(self) -> None:
        (self.boot / "grub").mkdir()
        written = sync_bootloader_entries("auto", self.boot, "U", [])
        self.assertEqual(written, [self.boot / "grub" / "ephemeros.cfg"])

    def test_auto_detects_grub_cfg(self) -> None:
        (self.boot / "grub").mkdir()
        (self.boot / "grub" / "grub.cfg").write_text("# existing\n")
        sync_bootloader_entries("auto", self.boot, "U", [])
        self.assertTrue((self.boot / "grub" / "ephemeros.cfg").exists())

    def test_auto_detects_efi_grub(self) -> None:
        (self.boot / "EFI" / "GRUB").mkdir(parents=True)
        sync_bootloader_entries("auto", self.boot, "U", [])
        self.assertTrue((self.boot / "grub" / "ephemeros.cfg").exists())

    def test_auto_detects_efi_arch(self) -> None:
        (self.boot / "EFI" / "arch").mkdir(parents=True)
        sync_bootloader_entries("auto", self.boot, "U", [])
        self.assertTrue((self.boot / "grub" / "ephemeros.cfg").exists())

    def test_auto_systemd_boot_precedes_grub(self) -> None:
        (self.boot / "loader").mkdir()
        (self.boot / "grub").mkdir()
        sync_bootloader_entries("auto", self.boot, "U", [])
        self.assertTrue((self.boot / "loader" / "entries/ephemeros-live.conf").exists())
        self.assertFalse((self.boot / "grub" / "ephemeros.cfg").exists())

    def test_grub_entries_content(self) -> None:
        (self.boot / "intel-ucode.img").write_text("ucode")
        (self.boot / "amd-ucode.img").write_text("ucode")

        written = sync_bootloader_entries(
            "grub", self.boot, "GRUB-UUID", ["work", "play"], auto_reset=True
        )
        cfg = self.boot / "grub" / "ephemeros.cfg"
        self.assertEqual(written, [cfg])
        text = cfg.read_text()

        self.assertTrue(text.startswith(MANAGED_HEADER))
        self.assertIn(
            'if [ -f "${prefix}/ephemeros-theme.cfg" ]; then '
            'source "${prefix}/ephemeros-theme.cfg"; fi',
            text,
        )
        self.assertIn(
            'menuentry "Arch Ephemeros (live, ephemeral)" '
            "--class arch --class ephemeros --class golden",
            text,
        )
        self.assertIn(
            'menuentry "Arch Ephemeros (reset to golden)" '
            "--class arch --class ephemeros --class golden",
            text,
        )
        self.assertIn(
            'menuentry "Arch Ephemeros (reset to preset work)" '
            "--class arch --class ephemeros --class preset-work",
            text,
        )
        self.assertIn(
            'menuentry "Arch Ephemeros (reset to preset play)" '
            "--class arch --class ephemeros --class preset-play",
            text,
        )
        self.assertIn("insmod btrfs", text)
        self.assertIn("search --no-floppy --file --set=root /vmlinuz-linux", text)
        self.assertIn(
            "linux /vmlinuz-linux root=UUID=GRUB-UUID rootflags=subvol=@live-root rw",
            text,
        )
        self.assertIn("initrd /intel-ucode.img", text)
        self.assertIn("initrd /amd-ucode.img", text)
        self.assertIn("initrd /initramfs-linux.img", text)
        self.assertIn("ephemeros.reset=golden", text)
        self.assertIn("ephemeros.auto=1", text)
        self.assertIn("ephemeros.reset=preset:work", text)
        self.assertIn("ephemeros.reset=preset:play", text)

        live_block = text.split('menuentry "Arch Ephemeros (reset to golden)"')[0]
        self.assertNotIn("ephemeros.reset=", live_block)
        self.assertNotIn("ephemeros.auto=", live_block)

    def test_grub_no_microcode(self) -> None:
        sync_bootloader_entries("grub", self.boot, "U", [])
        text = (self.boot / "grub" / "ephemeros.cfg").read_text()
        self.assertNotIn("ucode", text)
        self.assertIn("initrd /initramfs-linux.img", text)

    def test_grub_stale_preset_replaced(self) -> None:
        sync_bootloader_entries("grub", self.boot, "U", ["old"])
        sync_bootloader_entries("grub", self.boot, "U", ["work"])
        text = (self.boot / "grub" / "ephemeros.cfg").read_text()
        self.assertNotIn("preset:old", text)
        self.assertNotIn("reset to preset old", text)
        self.assertIn("preset:work", text)

    def test_grub_rejects_bad_preset(self) -> None:
        with self.assertRaises(BtrfsError) as ctx:
            sync_bootloader_entries("grub", self.boot, "U", ["Bad Name"])
        self.assertEqual(ctx.exception.code, "INVALID_RESET_TARGET")
        self.assertFalse((self.boot / "grub" / "ephemeros.cfg").exists())

    def test_grub_d_script_written_for_grub_etc_dir(self) -> None:
        etc = self.boot / "etc-grub.d"
        written = sync_bootloader_entries("grub", self.boot, "U", [], grub_etc_dir=etc)
        script = etc / "42_ephemeros"
        self.assertEqual(written, [self.boot / "grub" / "ephemeros.cfg", script])
        self.assertEqual(stat.S_IMODE(script.stat().st_mode), 0o755)
        body = script.read_text()
        self.assertTrue(body.startswith("#!/bin/sh"))
        self.assertIn(MANAGED_HEADER, body)
        self.assertIn('source "${prefix}/ephemeros.cfg"', body)

    def test_grub_rootless_skips_default_grub_d(self) -> None:
        from unittest import mock

        from ephemeros import btrfs as btrfs_module

        paths: list[Path] = []
        original = btrfs_module.atomic_write_text

        def spy(path: Path, content: str, **kwargs: object) -> None:
            paths.append(Path(path))
            original(path, content, **kwargs)

        with mock.patch.object(btrfs_module, "atomic_write_text", spy):
            written = sync_bootloader_entries("grub", self.boot, "U", ["work"])

        self.assertEqual(written, [self.boot / "grub" / "ephemeros.cfg"])
        self.assertEqual(paths, [self.boot / "grub" / "ephemeros.cfg"])
        self.assertFalse(any(str(p).startswith(str(DEFAULT_GRUB_D_DIR)) for p in paths))

    def test_grub_runs_mkconfig_when_runner_given(self) -> None:
        runner = FakeRunner()
        sync_bootloader_entries("grub", self.boot, "U", [], runner=runner)
        self.assertEqual(
            runner.history[-1],
            ("grub-mkconfig", "-o", str(self.boot / "grub" / "grub.cfg")),
        )

    def test_grub_skips_mkconfig_when_disabled(self) -> None:
        runner = FakeRunner()
        sync_bootloader_entries(
            "grub", self.boot, "U", [], runner=runner, run_mkconfig=False
        )
        self.assertEqual(runner.history, [])

    def test_grub_mkconfig_without_runner_is_noop(self) -> None:
        written = sync_bootloader_entries("grub", self.boot, "U", [], run_mkconfig=True)
        self.assertEqual(written, [self.boot / "grub" / "ephemeros.cfg"])

    def test_grub_mkconfig_failure_propagates(self) -> None:
        target = str(self.boot / "grub" / "grub.cfg")
        runner = FakeRunner({f"grub-mkconfig -o {target}": (1, "", "boom")})
        with self.assertRaises(CommandError):
            sync_bootloader_entries("grub", self.boot, "U", [], runner=runner)


# --------------------------------------------------------------------------
# default_persist_bindings
# --------------------------------------------------------------------------


class DefaultBindingsTests(unittest.TestCase):
    def test_shape(self) -> None:
        bindings = default_persist_bindings("arch")
        self.assertEqual([b.name for b in bindings], ["nm-connections", "ssh", "gh-auth", "projects"])
        by_name = {b.name: b for b in bindings}
        self.assertEqual(by_name["nm-connections"].mode, "0700")
        self.assertEqual(by_name["nm-connections"].owner, "root:root")
        self.assertEqual(
            str(by_name["nm-connections"].target_path),
            "/etc/NetworkManager/system-connections",
        )
        self.assertEqual(by_name["nm-connections"].persist_rel, "system/NetworkManager/system-connections")
        self.assertEqual(str(by_name["ssh"].target_path), "/home/arch/.ssh")
        self.assertEqual(by_name["ssh"].owner, "arch:arch")
        self.assertEqual(by_name["ssh"].persist_rel, "system/ssh")
        self.assertEqual(str(by_name["gh-auth"].target_path), "/home/arch/.config/gh")
        self.assertEqual(by_name["gh-auth"].persist_rel, "system/gh")
        self.assertEqual(by_name["projects"].mode, "0755")
        self.assertEqual(str(by_name["projects"].target_path), "/home/arch/Projects")
        self.assertEqual(by_name["projects"].persist_rel, "projects")


if __name__ == "__main__":  # pragma: no cover
    unittest.main()

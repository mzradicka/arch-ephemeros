"""Btrfs subvolume management, the boot-time reset scheduler and boot hooks.

This module is the low-level plumbing behind the "ephemeral root, persistent
state" model:

* ``@golden-root`` / ``@golden-home``  immutable reference snapshots
* ``@live-root``  / ``@live-home``    writable copies the running system boots
* ``@presets/<name>-{root,home}``     named baselines you can reset into
* ``@persist``                        the always-mounted persistence volume

Everything that shells out (``btrfs``, snapshots, subvolume deletes) goes
through :class:`~ephemeros.runner.CommandRunner` so ``--dry-run`` mode and tests
can substitute fakes. The pure-Python helpers (:func:`systemd_escape_path`, the
mount unit generator, the bootloader sync) touch only the filesystem. State
files are written through :func:`~ephemeros.config.atomic_write_text` so a crash
mid-write can never leave truncated state behind.
"""

from __future__ import annotations

import grp
import json
import os
import posixpath
import pwd
import re
import shutil
import stat
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import Literal, Sequence

from .config import (
    DEFAULT_PERSIST_MOUNT,
    ConfigValidationError,
    atomic_write_text,
    validate_preset_name,
)
from .runner import CommandError, CommandRunner, EphemerosError

__all__ = [
    "LIVE_ROOT_SUBVOL",
    "LIVE_HOME_SUBVOL",
    "GOLDEN_ROOT_SUBVOL",
    "GOLDEN_HOME_SUBVOL",
    "PERSIST_SUBVOL",
    "MANAGED_HEADER",
    "LIMINE_BEGIN",
    "LIMINE_END",
    "DEFAULT_GRUB_D_DIR",
    "UNSAFE_SYSTEM_ROOTS",
    "BtrfsError",
    "SubvolumeInfo",
    "PersistBinding",
    "BtrfsStatus",
    "systemd_escape_path",
    "list_subvolumes",
    "delete_subvolume_recursive",
    "create_snapshot",
    "resolve_baseline_subvols",
    "schedule_reset",
    "set_auto_reset",
    "get_status",
    "promote_live_to_preset",
    "reset_live_on_top",
    "rollback_golden",
    "default_persist_bindings",
    "load_permanent_paths",
    "add_permanent_path",
    "remove_permanent_path",
    "prepare_persist_dirs",
    "ensure_persist_shared_permissions",
    "generate_systemd_mount_units",
    "sync_bootloader_entries",
]

LIVE_ROOT_SUBVOL = "@live-root"
LIVE_HOME_SUBVOL = "@live-home"
GOLDEN_ROOT_SUBVOL = "@golden-root"
GOLDEN_HOME_SUBVOL = "@golden-home"
PERSIST_SUBVOL = "@persist"

MANAGED_HEADER = "# Managed by arch-ephemeros"
LIMINE_BEGIN = "# BEGIN EPHEMEROS MANAGED ENTRIES"
LIMINE_END = "# END EPHEMEROS MANAGED ENTRIES"
DEFAULT_GRUB_D_DIR = Path("/etc/grub.d")

UNSAFE_SYSTEM_ROOTS: frozenset[str] = frozenset(
    {"/", "/boot", "/etc", "/usr", "/var", "/persist", "/dev", "/proc", "/sys"}
)

_PRESET_SUBVOL_RE = re.compile(r"^@presets/(.+)-root$")
_SUBVOL_PATH_RE = re.compile(r"(?:^|\s)path\s+(.*)$")


# --------------------------------------------------------------------------
# errors
# --------------------------------------------------------------------------


class BtrfsError(EphemerosError):
    """Any failure in the btrfs / boot integration layer.

    ``code`` defaults to ``BTRFS_ERROR`` but callers pass stable identifiers such
    as ``INVALID_RESET_TARGET``, ``SUBVOLUME_NOT_FOUND``, ``INVALID_PERSIST_PATH``
    or ``BOOTLOADER_NOT_FOUND``.
    """

    code = "BTRFS_ERROR"


# --------------------------------------------------------------------------
# dataclasses
# --------------------------------------------------------------------------


@dataclass
class SubvolumeInfo:
    """A single row of ``btrfs subvolume list`` output."""

    subvol_id: int
    path: str


@dataclass
class PersistBinding:
    """A bind-mount from ``@persist/<persist_rel>`` onto *target_path*."""

    name: str
    persist_rel: str
    target_path: Path
    mode: str = "0755"
    owner: str | None = None
    description: str = ""


@dataclass
class BtrfsStatus:
    """Everything ``ephemeros status`` needs about the volume layout."""

    active_baseline: str
    reset_target: str | None
    auto_reset: bool
    subvolumes: list[str] = field(default_factory=list)
    presets: list[str] = field(default_factory=list)


# --------------------------------------------------------------------------
# systemd-escape --path (pure Python)
# --------------------------------------------------------------------------


def systemd_escape_path(path: str | Path, suffix: str = "") -> str:
    """Escape *path* the way ``systemd-escape --path`` names a ``.mount`` unit.

    Leading/trailing ``/`` are stripped; an empty result (including ``/``
    itself) becomes ``-``. Internal ``/`` are rendered as a literal ``-`` (the
    instance separator) while an original ``-`` is escaped as ``\\x2d``.
    ``A-Za-z0-9:_`` pass through, ``.`` passes through except at index ``0`` of
    the stripped string (``\\x2e``), and every other UTF-8 byte becomes a
    lowercase ``\\xHH`` sequence. A non-empty *suffix* is appended as
    ``.<suffix>``.

    >>> systemd_escape_path("/etc/NetworkManager/system-connections", "mount")
    'etc-NetworkManager-system\\x2dconnections.mount'
    >>> systemd_escape_path("/home/arch/.ssh", "mount")
    'home-arch-.ssh.mount'
    """

    stripped = str(path).strip("/")
    if stripped == "":
        escaped = "-"
    else:
        chunks: list[str] = []
        for index, byte in enumerate(stripped.encode("utf-8")):
            if (
                0x61 <= byte <= 0x7A  # a-z
                or 0x41 <= byte <= 0x5A  # A-Z
                or 0x30 <= byte <= 0x39  # 0-9
                or byte in (0x5F, 0x3A)  # _ :
            ):
                chunks.append(chr(byte))
            elif byte == 0x2F:  # '/' -> literal '-' (instance separator)
                chunks.append("-")
            elif byte == 0x2E and index != 0:  # '.' verbatim, unless leading
                chunks.append(".")
            else:  # '-' and every other byte -> \xHH
                chunks.append(f"\\x{byte:02x}")
        escaped = "".join(chunks)

    if suffix:
        return f"{escaped}.{suffix}"
    return escaped


# --------------------------------------------------------------------------
# subvolume inspection / mutation
# --------------------------------------------------------------------------


def _parse_subvolume_line(line: str) -> SubvolumeInfo | None:
    text = line.strip()
    if not text.startswith("ID"):
        return None
    tokens = text.split()
    if len(tokens) < 2:
        return None
    try:
        subvol_id = int(tokens[1])
    except ValueError:
        return None
    match = _SUBVOL_PATH_RE.search(text)
    if match is None:
        return None
    return SubvolumeInfo(subvol_id, match.group(1).strip())


def list_subvolumes(top_mount: Path, runner: CommandRunner) -> list[SubvolumeInfo]:
    """Parse ``btrfs subvolume list <top_mount>`` into :class:`SubvolumeInfo`."""

    result = runner.run(["btrfs", "subvolume", "list", str(top_mount)])
    subvolumes: list[SubvolumeInfo] = []
    for line in (result.stdout or "").splitlines():
        info = _parse_subvolume_line(line)
        if info is not None:
            subvolumes.append(info)
    return subvolumes


def _child_target(target: Path, path_field: str) -> Path:
    """Resolve a ``path`` column entry to an on-disk child of *target*.

    Handles both the ``-o`` form (paths relative to the fs top level, prefixed
    with the target's own subvolume name) and the plain form (paths already
    relative to the target).
    """

    parts = PurePosixPath(path_field).parts
    if parts and parts[0] == target.name:
        parts = parts[1:]
    if not parts:
        return target
    return target.joinpath(*parts)


def delete_subvolume_recursive(target_subvol: Path, runner: CommandRunner) -> None:
    """Delete *target_subvol* and every nested subvolume beneath it.

    btrfs refuses to remove a subvolume that still contains child subvolumes,
    so children are deleted deepest-first before the target itself.
    """

    target = Path(target_subvol)
    result = runner.run(["btrfs", "subvolume", "list", "-o", str(target)], check=False)
    if result.returncode != 0:
        result = runner.run(["btrfs", "subvolume", "list", str(target)], check=False)

    children: set[Path] = set()
    for line in (result.stdout or "").splitlines():
        info = _parse_subvolume_line(line)
        if info is None:
            continue
        child = _child_target(target, info.path)
        if child != target:
            children.add(child)

    ordered = sorted(
        children,
        key=lambda p: (len(PurePosixPath(str(p)).parts), len(str(p))),
        reverse=True,
    )
    for child in ordered:
        runner.run(["btrfs", "subvolume", "delete", str(child)], check=False)
    runner.run(["btrfs", "subvolume", "delete", str(target)], check=False)


def create_snapshot(
    src: Path,
    dst: Path,
    runner: CommandRunner,
    *,
    readonly: bool = False,
) -> None:
    """``btrfs subvolume snapshot`` *src* into *dst* (optionally read-only)."""

    argv = ["btrfs", "subvolume", "snapshot"]
    if readonly:
        argv.append("-r")
    argv.extend([str(src), str(dst)])
    runner.run(argv)


# --------------------------------------------------------------------------
# reset scheduling (boot-time handshake with the initramfs hook)
# --------------------------------------------------------------------------


def resolve_baseline_subvols(target: str) -> tuple[str, str]:
    """Map a reset *target* to its ``(root_subvol, home_subvol)`` names.

    ``golden`` -> the immutable reference pair; ``preset:<name>`` -> the named
    preset pair. Anything else raises :class:`BtrfsError`.
    """

    if target == "golden":
        return (GOLDEN_ROOT_SUBVOL, GOLDEN_HOME_SUBVOL)

    if target.startswith("preset:"):
        name = target[len("preset:") :]
        try:
            validate_preset_name(name)
        except ConfigValidationError as exc:
            raise BtrfsError(
                f"invalid reset target {target!r}: {exc}",
                code="INVALID_RESET_TARGET",
            ) from exc
        return (f"@presets/{name}-root", f"@presets/{name}-home")

    raise BtrfsError(
        f"unknown reset target {target!r} (expected 'golden' or 'preset:<name>')",
        code="INVALID_RESET_TARGET",
    )


def _state_dir(persist_dir: Path) -> Path:
    return Path(persist_dir) / ".state"


def schedule_reset(
    target: str,
    persist_dir: Path = DEFAULT_PERSIST_MOUNT,
) -> Path:
    """Persist the pending boot-time reset *target* (or clear it).

    ``clear`` removes the handshake file; otherwise *target* is validated via
    :func:`resolve_baseline_subvols` and written atomically so a crash can never
    leave a half-written target behind. Returns the handshake path.
    """

    reset_file = _state_dir(persist_dir) / "reset_target"
    if target == "clear":
        reset_file.unlink(missing_ok=True)
        return reset_file

    resolve_baseline_subvols(target)
    atomic_write_text(reset_file, target.strip())
    return reset_file


def set_auto_reset(
    enabled: bool,
    persist_dir: Path = DEFAULT_PERSIST_MOUNT,
) -> None:
    """Toggle the "reset on every boot" flag consumed by the initramfs hook."""

    atomic_write_text(
        _state_dir(persist_dir) / "auto_reset",
        "1\n" if enabled else "0\n",
    )


def _read_state(state_dir: Path, name: str) -> str | None:
    path = state_dir / name
    try:
        raw = path.read_text(encoding="utf-8")
    except (FileNotFoundError, NotADirectoryError, IsADirectoryError):
        return None
    except OSError as exc:  # pragma: no cover - defensive
        raise BtrfsError(f"cannot read state file {path}: {exc}") from exc
    value = raw.strip()
    return value if value else None


def get_status(
    top_mount: Path,
    persist_dir: Path,
    runner: CommandRunner,
) -> BtrfsStatus:
    """Assemble a :class:`BtrfsStatus` from the state files and subvolume list."""

    state = _state_dir(persist_dir)
    active_baseline = _read_state(state, "active_baseline") or "golden"
    reset_target = _read_state(state, "reset_target")
    auto_reset = _read_state(state, "auto_reset") == "1"

    subvolumes: list[str]
    try:
        subvolumes = [info.path for info in list_subvolumes(top_mount, runner)]
        presets = sorted(
            {
                match.group(1)
                for path in subvolumes
                for match in [_PRESET_SUBVOL_RE.match(path)]
                if match is not None
            }
        )
    except (BtrfsError, CommandError, OSError):
        # Unprivileged users (e.g. Control Center UI) cannot access unmounted
        # /mnt/ephemeros-top or invoke CAP_SYS_ADMIN `btrfs subvolume list`;
        # degrade cleanly to preset names in the persist blueprint directory.
        subvolumes = []
        presets_dir = persist_dir / "blueprint" / "presets"
        if presets_dir.is_dir():
            presets = sorted(
                p.name
                for p in presets_dir.iterdir()
                if p.is_dir() and not p.name.startswith(".")
            )
        else:
            presets = []
    return BtrfsStatus(
        active_baseline=active_baseline,
        reset_target=reset_target,
        auto_reset=auto_reset,
        subvolumes=subvolumes,
        presets=presets,
    )


# --------------------------------------------------------------------------
# snapshot lifecycle
# --------------------------------------------------------------------------


def _require_path_exists(path: Path, *, what: str) -> None:
    if not path.exists():
        raise BtrfsError(f"{what} not found: {path}", code="SUBVOLUME_NOT_FOUND")


def _swap_subvolumes(top: Path, primary: Path, backup: Path, runner: CommandRunner) -> None:
    staging = top / f"{primary.name}.tmp"
    if staging.exists():
        delete_subvolume_recursive(staging, runner)
    primary.rename(staging)
    backup.rename(primary)
    staging.rename(backup)


def promote_live_to_preset(
    top_mount: Path,
    preset_name: str,
    runner: CommandRunner,
) -> tuple[Path, Path]:
    """Freeze the current live system into ``@presets/<name>-{root,home}``.

    Live is first snapshotted into ``.staging`` copies, the old preset is
    removed, then the staging copies are promoted into place so a failure can
    never leave a half-written preset behind. Returns the two final paths.
    """

    top = Path(top_mount)
    try:
        name = validate_preset_name(preset_name)
    except ConfigValidationError as exc:
        raise BtrfsError(
            f"invalid preset name {preset_name!r}: {exc}",
            code="INVALID_PRESET_NAME",
        ) from exc

    live_root = top / LIVE_ROOT_SUBVOL
    live_home = top / LIVE_HOME_SUBVOL
    _require_path_exists(live_root, what="live root subvolume")
    _require_path_exists(live_home, what="live home subvolume")

    presets_dir = top / "@presets"
    presets_dir.mkdir(parents=True, exist_ok=True)

    root_final = presets_dir / f"{name}-root"
    home_final = presets_dir / f"{name}-home"
    root_staging = presets_dir / f"{name}-root.staging"
    home_staging = presets_dir / f"{name}-home.staging"

    for staging in (root_staging, home_staging):
        if staging.exists():
            delete_subvolume_recursive(staging, runner)

    create_snapshot(live_root, root_staging, runner)
    create_snapshot(live_home, home_staging, runner)

    for final in (root_final, home_final):
        if final.exists():
            delete_subvolume_recursive(final, runner)

    root_staging.rename(root_final)
    home_staging.rename(home_final)
    return (root_final, home_final)


def reset_live_on_top(
    top_mount: Path,
    target: str,
    runner: CommandRunner,
    persist_dir: Path | None = None,
) -> tuple[Path, Path]:
    """Rebuild ``@live-*`` from *target* and return the new live paths.

    Both source subvolumes are verified to exist **before** anything is deleted,
    so a bad target can never destroy the running system. When *persist_dir* is
    given, the new baseline is recorded and the pending reset handshake cleared
    only after the fresh snapshots exist.
    """

    top = Path(top_mount)
    src_root_name, src_home_name = resolve_baseline_subvols(target)
    src_root = top / src_root_name
    src_home = top / src_home_name

    if not src_root.exists():
        raise BtrfsError(
            f"baseline root subvolume not found: {src_root}",
            code="SUBVOLUME_NOT_FOUND",
        )
    if not src_home.exists():
        raise BtrfsError(
            f"baseline home subvolume not found: {src_home}",
            code="SUBVOLUME_NOT_FOUND",
        )

    live_root = top / LIVE_ROOT_SUBVOL
    live_home = top / LIVE_HOME_SUBVOL

    if live_root.exists():
        delete_subvolume_recursive(live_root, runner)
    if live_home.exists():
        delete_subvolume_recursive(live_home, runner)

    create_snapshot(src_root, live_root, runner)
    create_snapshot(src_home, live_home, runner)

    if persist_dir is not None:
        state = _state_dir(persist_dir)
        atomic_write_text(state / "active_baseline", target.strip())
        (state / "reset_target").unlink(missing_ok=True)

    return (live_root, live_home)


def rollback_golden(
    top_mount: Path,
    runner: CommandRunner,
) -> None:
    """Swap ``@golden-*`` with the ``@golden-*.prev`` backup from the last update.

    A ``.tmp`` staging name makes the root swap atomic; the home pair is only
    swapped when a ``@golden-home.prev`` exists.
    """

    top = Path(top_mount)
    golden_root = top / GOLDEN_ROOT_SUBVOL
    prev_root = top / f"{GOLDEN_ROOT_SUBVOL}.prev"
    _require_path_exists(prev_root, what="previous golden root subvolume")
    _require_path_exists(golden_root, what="current golden root subvolume")

    _swap_subvolumes(top, golden_root, prev_root, runner)

    golden_home = top / GOLDEN_HOME_SUBVOL
    prev_home = top / f"{GOLDEN_HOME_SUBVOL}.prev"
    if prev_home.exists() and golden_home.exists():
        _swap_subvolumes(top, golden_home, prev_home, runner)


# --------------------------------------------------------------------------
# persistent bindings
# --------------------------------------------------------------------------


def default_persist_bindings(username: str) -> list[PersistBinding]:
    """The always-on bindings every ephemeros install expects."""

    return [
        PersistBinding(
            name="nm-connections",
            persist_rel="system/NetworkManager/system-connections",
            target_path=Path("/etc/NetworkManager/system-connections"),
            mode="0700",
            owner="root:root",
            description="NetworkManager connection secrets",
        ),
        PersistBinding(
            name="ssh",
            persist_rel="system/ssh",
            target_path=Path(f"/home/{username}/.ssh"),
            mode="0700",
            owner=f"{username}:{username}",
            description="SSH keys and config",
        ),
        PersistBinding(
            name="gh-auth",
            persist_rel="system/gh",
            target_path=Path(f"/home/{username}/.config/gh"),
            mode="0700",
            owner=f"{username}:{username}",
            description="GitHub CLI credentials",
        ),
        PersistBinding(
            name="projects",
            persist_rel="projects",
            target_path=Path(f"/home/{username}/Projects"),
            mode="0755",
            owner=f"{username}:{username}",
            description="Long-lived project checkouts",
        ),
    ]


def _normalize_target(target_path: Path) -> str:
    raw = str(Path(target_path))
    if not raw:
        return "/"
    return posixpath.normpath(raw)


def _validate_permanent_target(target_path: Path) -> str:
    normalized = _normalize_target(target_path)
    if normalized in UNSAFE_SYSTEM_ROOTS:
        raise BtrfsError(
            f"refusing to persist over system root {normalized!r}",
            code="INVALID_PERSIST_PATH",
        )
    return normalized


def _binding_to_dict(binding: PersistBinding) -> dict[str, object]:
    return {
        "name": binding.name,
        "persist_rel": binding.persist_rel,
        "target_path": str(binding.target_path),
        "mode": binding.mode,
        "owner": binding.owner,
        "description": binding.description,
    }


def _binding_from_dict(data: dict[str, object]) -> PersistBinding:
    return PersistBinding(
        name=str(data.get("name", "")),
        persist_rel=str(data.get("persist_rel", "")),
        target_path=Path(str(data.get("target_path", ""))),
        mode=str(data.get("mode", "0755")),
        owner=(str(data["owner"]) if data.get("owner") is not None else None),
        description=str(data.get("description", "")),
    )


def _permanent_paths_file(persist_dir: Path) -> Path:
    return _state_dir(persist_dir) / "permanent_paths.json"


def _custom_slug(target: Path) -> tuple[str, str]:
    normalized = _normalize_target(target).lstrip("/")
    if not normalized:
        slug = "root"
    else:
        slug = re.sub(r"[^A-Za-z0-9._-]+", "-", normalized).strip("-") or "root"
    name = slug if slug.startswith("custom-") else f"custom-{slug}"
    rel = f"user/{normalized}" if normalized else "user/root"
    return (name, rel)


def load_permanent_paths(persist_dir: Path) -> list[PersistBinding]:
    """Read user-added permanent bindings from ``.state/permanent_paths.json``."""

    path = _permanent_paths_file(persist_dir)
    try:
        raw = path.read_text(encoding="utf-8")
    except (FileNotFoundError, NotADirectoryError, IsADirectoryError):
        return []
    except OSError as exc:  # pragma: no cover - defensive
        raise BtrfsError(f"cannot read {path}: {exc}") from exc

    try:
        payload = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise BtrfsError(f"malformed permanent_paths.json: {exc}") from exc

    if not isinstance(payload, list):
        raise BtrfsError("permanent_paths.json must contain a list")
    return [_binding_from_dict(item) for item in payload if isinstance(item, dict)]


def add_permanent_path(
    target_path: Path,
    persist_dir: Path,
    username: str,
) -> PersistBinding:
    """Register *target_path* as a persistent bind and return its binding.

    Unsafe system roots are rejected with ``INVALID_PERSIST_PATH``; adding an
    already-registered (normalised) path is idempotent.
    """

    normalized = _validate_permanent_target(Path(target_path))
    existing = load_permanent_paths(persist_dir)
    for binding in existing:
        if _normalize_target(binding.target_path) == normalized:
            return binding

    name, rel = _custom_slug(Path(normalized))
    binding = PersistBinding(
        name=name,
        persist_rel=rel,
        target_path=Path(normalized),
        mode="0755",
        owner=f"{username}:{username}",
        description="user-added persistent path",
    )
    existing.append(binding)
    atomic_write_text(
        _permanent_paths_file(persist_dir),
        json.dumps([_binding_to_dict(b) for b in existing], indent=2) + "\n",
    )
    return binding


def remove_permanent_path(target_path: Path, persist_dir: Path) -> bool:
    """Drop *target_path* from the persistent registry; ``True`` if it was removed."""

    target = _normalize_target(Path(target_path))
    existing = load_permanent_paths(persist_dir)
    remaining = [b for b in existing if _normalize_target(b.target_path) != target]
    if len(remaining) == len(existing):
        return False
    atomic_write_text(
        _permanent_paths_file(persist_dir),
        json.dumps([_binding_to_dict(b) for b in remaining], indent=2) + "\n",
    )
    return True


def _dir_has_entries(path: Path) -> bool:
    return path.is_dir() and any(path.iterdir())


def _resolve_owner(owner: str) -> tuple[int, int]:
    user, _, group = owner.partition(":")
    group = group or user
    try:
        uid = pwd.getpwnam(user).pw_uid
    except KeyError:
        uid = int(user) if user.isdigit() else -1
    try:
        gid = grp.getgrnam(group).gr_gid
    except KeyError:
        gid = int(group) if group.isdigit() else -1
    return (uid, gid)


def _grant_group_rwX(path: Path) -> None:
    """Add ``g+rwX`` to a *file* (execute only when already executable)."""

    mode = stat.S_IMODE(path.lstat().st_mode)
    new_mode = mode | stat.S_IRGRP | stat.S_IWGRP
    if mode & (stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH):
        new_mode |= stat.S_IXGRP
    if new_mode != mode:
        os.chmod(path, new_mode)


def ensure_persist_shared_permissions(persist_dir: Path, username: str = "") -> list[Path]:
    """Make the blueprint/state trees group-writable by ``wheel`` (setgid 0o2775).

    ``<persist>/state``, ``<persist>/state/dots`` and, when present,
    ``<persist>/blueprint`` become group ``wheel`` with setgid ``0o2775`` so the
    Control Center (a member of ``wheel``) can swap dotfile symlinks it does not
    own; every entry beneath ``blueprint`` and ``state/dots`` gets the same group
    and ``g+rwX``. ``.state/account.yaml`` (``0o600``) lives outside these trees
    and is never touched. Returns the paths that were adjusted; each filesystem
    mutation is best-effort so the helper is safe to call on mocked / read-only
    test directories.
    """

    root = Path(persist_dir)
    adjusted: list[Path] = []
    try:
        gid = grp.getgrnam("wheel").gr_gid
    except KeyError:
        gid = -1
    uid = -1
    if username:
        try:
            uid = pwd.getpwnam(username).pw_uid
        except KeyError:
            uid = -1

    def own(path: Path) -> None:
        try:
            info = os.lstat(path)
        except OSError:
            return
        if stat.S_ISLNK(info.st_mode):  # never follow symlinks out of the tree
            return
        is_dir = stat.S_ISDIR(info.st_mode)
        try:
            if uid != -1 or gid != -1:
                os.lchown(path, uid, gid)
        except (PermissionError, OSError):
            pass
        try:
            if is_dir:
                os.chmod(path, 0o2775)
            else:
                _grant_group_rwX(path)
        except (PermissionError, OSError):
            pass
        adjusted.append(path)

    state_dir = root / "state"
    dots_dir = state_dir / "dots"
    try:
        dots_dir.mkdir(parents=True, exist_ok=True)
    except (PermissionError, OSError):
        pass

    own(state_dir)
    own(dots_dir)

    blueprint_dir = root / "blueprint"
    try:
        blueprint_present = blueprint_dir.is_dir()
    except (PermissionError, OSError):
        blueprint_present = False
    if blueprint_present:
        own(blueprint_dir)

    for tree_root in ((blueprint_dir,) if blueprint_present else ()) + (dots_dir,):
        try:
            walker = os.walk(str(tree_root))
        except (PermissionError, OSError):
            continue
        for dirpath, dirnames, filenames in walker:
            base = Path(dirpath)
            for name in dirnames:
                own(base / name)
            for name in filenames:
                own(base / name)

    return adjusted


def prepare_persist_dirs(
    persist_dir: Path,
    bindings: Sequence[PersistBinding],
    runner: CommandRunner | None = None,
) -> list[Path]:
    """Create the persist + target directories, seed and permission them.

    If a persist subdirectory is empty but its live target already holds files,
    those files are copied into ``@persist`` so the first reset does not lose
    them. ``mode`` is applied to the persist directory; ownership is adjusted
    only when running as root. *runner* is accepted for API symmetry.
    """

    del runner  # directory work only; no btrfs commands needed here
    root = Path(persist_dir)
    created: list[Path] = []
    for binding in bindings:
        src = root / binding.persist_rel
        dst = Path(binding.target_path)
        src.mkdir(parents=True, exist_ok=True)

        if not _dir_has_entries(src) and _dir_has_entries(dst):
            shutil.copytree(str(dst), str(src), dirs_exist_ok=True)
        else:
            dst.mkdir(parents=True, exist_ok=True)

        mode = int(binding.mode, 8) if binding.mode else 0o755
        os.chmod(src, mode)

        if os.geteuid() == 0 and binding.owner:
            uid, gid = _resolve_owner(binding.owner)
            if uid != -1 or gid != -1:
                os.chown(src, uid, gid)
                if dst.exists():
                    os.chown(dst, uid, gid)
                # Ensure intermediate dirs under /home/<user> (e.g. ~/.config)
                # created as root by mkdir(parents=True) remain user-writable.
                user = binding.owner.partition(":")[0]
                home_root = Path("/home") / user
                if user and user != "root" and dst.is_relative_to(home_root):
                    cur = dst.parent
                    while cur != home_root and cur != cur.parent:
                        if cur.exists():
                            os.chown(cur, uid, gid)
                        cur = cur.parent

        created.append(src)
    if os.geteuid() == 0:
        try:
            ensure_persist_shared_permissions(root)
        except (PermissionError, OSError):  # pragma: no cover - mocked test dirs
            pass
    return created


# --------------------------------------------------------------------------
# systemd mount units
# --------------------------------------------------------------------------


def _persist_mount_unit(root_uuid: str, persist_dir: Path) -> str:
    return "\n".join(
        [
            MANAGED_HEADER,
            "[Unit]",
            "Description=Arch Ephemeros persistent subvolume (/persist)",
            "Before=local-fs.target",
            "",
            "[Mount]",
            f"What=UUID={root_uuid}",
            f"Where={persist_dir}",
            "Type=btrfs",
            "Options=subvol=@persist,compress=zstd,noatime",
            "",
            "[Install]",
            "WantedBy=local-fs.target",
            "",
        ]
    )


def _bind_mount_unit(binding: PersistBinding, persist_dir: Path) -> str:
    what = Path(persist_dir) / binding.persist_rel
    label = binding.description or binding.name
    return "\n".join(
        [
            MANAGED_HEADER,
            "[Unit]",
            f"Description=Arch Ephemeros persistent bind ({label})",
            f"RequiresMountsFor={persist_dir}",
            "After=persist.mount ephemeros-persist-prepare.service",
            "Wants=ephemeros-persist-prepare.service",
            "Before=local-fs.target",
            "",
            "[Mount]",
            f"What={what}",
            f"Where={binding.target_path}",
            "Options=bind",
            "",
            "[Install]",
            "WantedBy=multi-user.target",
            "",
        ]
    )


def generate_systemd_mount_units(
    root_uuid: str,
    username: str,
    persist_dir: Path,
    systemd_dir: Path,
    extra_bindings: Sequence[PersistBinding] = (),
) -> list[Path]:
    """Write ``persist.mount`` plus one escaped bind ``.mount`` per binding.

    Stale units that carry the ``# Managed by arch-ephemeros`` header but are no
    longer part of the binding set are pruned; hand-written units are left
    untouched.
    """

    persist = Path(persist_dir)
    sysd = Path(systemd_dir)
    sysd.mkdir(parents=True, exist_ok=True)

    bindings = list(default_persist_bindings(username)) + list(extra_bindings)
    written: list[Path] = []
    managed_names: set[str] = set()

    persist_unit = sysd / "persist.mount"
    atomic_write_text(persist_unit, _persist_mount_unit(root_uuid, persist))
    written.append(persist_unit)
    managed_names.add(persist_unit.name)

    for binding in bindings:
        unit = sysd / systemd_escape_path(str(binding.target_path), "mount")
        atomic_write_text(unit, _bind_mount_unit(binding, persist))
        written.append(unit)
        managed_names.add(unit.name)

    for unit in sysd.glob("*.mount"):
        if unit.name in managed_names:
            continue
        try:
            body = unit.read_text(encoding="utf-8")
        except OSError:  # pragma: no cover - defensive
            continue
        if MANAGED_HEADER in body:
            unit.unlink(missing_ok=True)

    return written


# --------------------------------------------------------------------------
# bootloader entries
# --------------------------------------------------------------------------

Bootloader = Literal["auto", "systemd-boot", "limine", "grub"]


def _detect_bootloader(boot_dir: Path) -> str:
    boot = Path(boot_dir)
    if (
        (boot / "limine.conf").exists()
        or (boot / "limine" / "limine.conf").exists()
        or (boot / "EFI" / "limine").exists()
    ):
        return "limine"
    if (boot / "loader").exists():
        return "systemd-boot"
    if (
        (boot / "grub" / "grub.cfg").exists()
        or (boot / "grub").is_dir()
        or (boot / "EFI" / "GRUB").exists()
        or (boot / "EFI" / "arch").exists()
    ):
        return "grub"
    raise BtrfsError(
        f"no supported bootloader detected under {boot}",
        code="BOOTLOADER_NOT_FOUND",
    )


def _detect_microcode(boot_dir: Path) -> list[str]:
    boot = Path(boot_dir)
    return [name for name in ("intel-ucode.img", "amd-ucode.img") if (boot / name).exists()]


def _live_options(root_uuid: str, reset: str | None, auto_reset: bool) -> str:
    parts = [
        f"root=UUID={root_uuid}",
        "rootflags=subvol=@live-root",
        "rw",
    ]
    if reset is not None:
        parts.append(f"ephemeros.reset={reset}")
    if auto_reset:
        parts.append("ephemeros.auto=1")
    return " ".join(parts)


def _systemd_boot_entry(
    *,
    title: str,
    root_uuid: str,
    microcode: Sequence[str],
    reset: str | None,
    auto_reset: bool,
) -> str:
    lines = [MANAGED_HEADER, f"title {title}", "linux /vmlinuz-linux"]
    for name in microcode:
        lines.append(f"initrd /{name}")
    lines.append("initrd /initramfs-linux.img")
    lines.append(f"options {_live_options(root_uuid, reset, auto_reset)}")
    return "\n".join(lines) + "\n"


def _validate_preset_names(names: Sequence[str]) -> list[str]:
    validated: list[str] = []
    for name in names:
        try:
            validated.append(validate_preset_name(name))
        except ConfigValidationError as exc:
            raise BtrfsError(
                f"invalid preset name {name!r}: {exc}",
                code="INVALID_RESET_TARGET",
            ) from exc
    return validated


def _sync_systemd_boot(
    boot_dir: Path,
    root_uuid: str,
    presets: Sequence[str],
    auto_reset: bool,
) -> list[Path]:
    boot = Path(boot_dir)
    entries_dir = boot / "loader" / "entries"
    entries_dir.mkdir(parents=True, exist_ok=True)
    microcode = _detect_microcode(boot)

    written: list[Path] = []

    live = entries_dir / "ephemeros-live.conf"
    atomic_write_text(
        live,
        _systemd_boot_entry(
            title="Arch Ephemeros (live, ephemeral)",
            root_uuid=root_uuid,
            microcode=microcode,
            reset=None,
            auto_reset=False,
        ),
    )
    written.append(live)

    reset_entry = entries_dir / "ephemeros-reset-golden.conf"
    atomic_write_text(
        reset_entry,
        _systemd_boot_entry(
            title="Arch Ephemeros (reset to golden)",
            root_uuid=root_uuid,
            microcode=microcode,
            reset="golden",
            auto_reset=auto_reset,
        ),
    )
    written.append(reset_entry)

    wanted: set[str] = {live.name, reset_entry.name}
    for name in _validate_preset_names(presets):
        unit = entries_dir / f"ephemeros-preset-{name}.conf"
        atomic_write_text(
            unit,
            _systemd_boot_entry(
                title=f"Arch Ephemeros (reset to preset {name})",
                root_uuid=root_uuid,
                microcode=microcode,
                reset=f"preset:{name}",
                auto_reset=auto_reset,
            ),
        )
        written.append(unit)
        wanted.add(unit.name)

    for stale in entries_dir.glob("ephemeros-preset-*.conf"):
        if stale.name not in wanted:
            stale.unlink(missing_ok=True)

    return written


def _limine_entry(
    *,
    title: str,
    root_uuid: str,
    microcode: Sequence[str],
    reset: str | None,
    auto_reset: bool,
) -> str:
    lines = [
        "/boot_entry",
        f"    title: {title}",
        "    protocol: linux",
        "    kernel_path: boot():/vmlinuz-linux",
    ]
    for name in microcode:
        lines.append(f"    module_path: boot():/{name}")
    lines.append("    module_path: boot():/initramfs-linux.img")
    lines.append(f"    kernel_cmdline: {_live_options(root_uuid, reset, auto_reset)}")
    lines.append("/end_entry")
    return "\n".join(lines)


def _limine_managed_block(
    root_uuid: str,
    presets: Sequence[str],
    auto_reset: bool,
    microcode: Sequence[str],
) -> str:
    entries = [
        _limine_entry(
            title="Arch Ephemeros (live, ephemeral)",
            root_uuid=root_uuid,
            microcode=microcode,
            reset=None,
            auto_reset=False,
        ),
        _limine_entry(
            title="Arch Ephemeros (reset to golden)",
            root_uuid=root_uuid,
            microcode=microcode,
            reset="golden",
            auto_reset=auto_reset,
        ),
    ]
    for name in presets:
        entries.append(
            _limine_entry(
                title=f"Arch Ephemeros (reset to preset {name})",
                root_uuid=root_uuid,
                microcode=microcode,
                reset=f"preset:{name}",
                auto_reset=auto_reset,
            )
        )
    body = "\n\n".join(entries)
    return f"{LIMINE_BEGIN}\n{body}\n{LIMINE_END}\n"


def _sync_limine(
    boot_dir: Path,
    root_uuid: str,
    presets: Sequence[str],
    auto_reset: bool,
) -> list[Path]:
    boot = Path(boot_dir)
    names = _validate_preset_names(presets)

    candidates = (boot / "limine.conf", boot / "limine" / "limine.conf")
    conf = next((c for c in candidates if c.exists()), boot / "limine.conf")

    microcode = _detect_microcode(boot)
    managed = _limine_managed_block(root_uuid, names, auto_reset, microcode)

    existing = conf.read_text(encoding="utf-8") if conf.exists() else ""

    if LIMINE_BEGIN in existing and LIMINE_END in existing:
        before, rest = existing.split(LIMINE_BEGIN, 1)
        _old, after = rest.split(LIMINE_END, 1)
        new_text = f"{before}{managed}{after.lstrip(chr(10))}"
        if not new_text.endswith("\n"):
            new_text += "\n"
    else:
        prefix = existing if not existing or existing.endswith("\n") else existing + "\n"
        joiner = "\n" if prefix.strip() else ""
        new_text = f"{prefix}{joiner}{managed}"

    atomic_write_text(conf, new_text)
    return [conf]


_GRUB_THEME_INCLUDE = (
    'if [ -f "${prefix}/ephemeros-theme.cfg" ]; then '
    'source "${prefix}/ephemeros-theme.cfg"; fi'
)

_GRUB_D_SCRIPT = "\n".join(
    [
        "#!/bin/sh",
        MANAGED_HEADER,
        "echo 'source \"${prefix}/ephemeros.cfg\"'",
        "",
    ]
)


def _grub_menu_entry(
    *,
    title: str,
    classes: Sequence[str],
    root_uuid: str,
    microcode: Sequence[str],
    reset: str | None,
    auto_reset: bool,
) -> str:
    class_args = " ".join(f"--class {name}" for name in classes)
    lines = [f'menuentry "{title}" {class_args} {{']
    lines.append("    insmod btrfs")
    lines.append("    search --no-floppy --file --set=root /vmlinuz-linux")
    lines.append(f"    linux /vmlinuz-linux {_live_options(root_uuid, reset, auto_reset)}")
    for name in microcode:
        lines.append(f"    initrd /{name}")
    lines.append("    initrd /initramfs-linux.img")
    lines.append("}")
    return "\n".join(lines)


def _sync_grub(
    boot_dir: Path,
    root_uuid: str,
    presets: Sequence[str],
    auto_reset: bool,
    *,
    runner: CommandRunner | None,
    grub_etc_dir: Path | None,
    run_mkconfig: bool,
) -> list[Path]:
    boot = Path(boot_dir)
    names = _validate_preset_names(presets)
    microcode = _detect_microcode(boot)

    entries = [
        _grub_menu_entry(
            title="Arch Ephemeros (live, ephemeral)",
            classes=("arch", "ephemeros", "golden"),
            root_uuid=root_uuid,
            microcode=microcode,
            reset=None,
            auto_reset=False,
        ),
        _grub_menu_entry(
            title="Arch Ephemeros (reset to golden)",
            classes=("arch", "ephemeros", "golden"),
            root_uuid=root_uuid,
            microcode=microcode,
            reset="golden",
            auto_reset=auto_reset,
        ),
    ]
    for name in names:
        entries.append(
            _grub_menu_entry(
                title=f"Arch Ephemeros (reset to preset {name})",
                classes=("arch", "ephemeros", f"preset-{name}"),
                root_uuid=root_uuid,
                microcode=microcode,
                reset=f"preset:{name}",
                auto_reset=auto_reset,
            )
        )

    cfg = boot / "grub" / "ephemeros.cfg"
    text = "\n".join([MANAGED_HEADER, _GRUB_THEME_INCLUDE, "", "\n\n".join(entries), ""])
    atomic_write_text(cfg, text)
    written: list[Path] = [cfg]

    if grub_etc_dir is not None or boot == Path("/boot"):
        etc_dir = Path(grub_etc_dir) if grub_etc_dir is not None else DEFAULT_GRUB_D_DIR
        script = etc_dir / "42_ephemeros"
        atomic_write_text(script, _GRUB_D_SCRIPT, mode=0o755)
        written.append(script)

    if runner is not None and run_mkconfig:
        runner.run(["grub-mkconfig", "-o", str(boot / "grub" / "grub.cfg")], check=True)

    return written


def sync_bootloader_entries(
    bootloader: Bootloader,
    boot_dir: Path,
    root_uuid: str,
    presets: Sequence[str],
    *,
    auto_reset: bool = False,
    runner: CommandRunner | None = None,
    grub_etc_dir: Path | None = None,
    run_mkconfig: bool = True,
) -> list[Path]:
    """Generate or refresh the boot menu entries for the ephemeros layouts.

    ``auto`` probes *boot_dir* for an existing limine, systemd-boot or grub
    install. systemd-boot entries are regenerated wholesale (with microcode
    detection and stale preset cleanup); limine entries are written into a
    managed block so any user-defined boot entries outside the markers are
    preserved. grub gets a standalone ``grub/ephemeros.cfg`` sourced via a
    ``42_ephemeros`` grub.d snippet, optionally followed by ``grub-mkconfig``
    through *runner*.
    """

    boot = Path(boot_dir)
    kind = _detect_bootloader(boot) if bootloader == "auto" else bootloader

    if kind == "systemd-boot":
        return _sync_systemd_boot(boot, root_uuid, list(presets), auto_reset)
    if kind == "limine":
        return _sync_limine(boot, root_uuid, list(presets), auto_reset)
    if kind == "grub":
        return _sync_grub(
            boot,
            root_uuid,
            list(presets),
            auto_reset,
            runner=runner,
            grub_etc_dir=grub_etc_dir,
            run_mkconfig=run_mkconfig,
        )
    raise BtrfsError(
        f"unsupported bootloader {bootloader!r}",
        code="BOOTLOADER_NOT_FOUND",
    )

"""Pure-Python Stow-compatible dotfile engine with live Hyprland reload.

Directory layout inside a preset follows GNU Stow conventions::

    presets/<name>/preset.yaml                  -> PresetConfig
    presets/<name>/dots/<package>/<home tree>   -> dot packages

Every direct child of ``dots/`` is a dot-package (``hypr``, ``waybar``,
``kitty``, ``git``, ...) and the paths *inside* a package are relative to
``$HOME``.  Applying a preset therefore links
``~/.config/hypr/hyprland.conf`` to
``presets/<name>/dots/hypr/.config/hypr/hyprland.conf``.  When a preset has no
``dots/`` directory, the preset directory itself is used as the package root.

Every mutation is journalled in ``<state_dir>/active-dots.json`` so switching
presets or resetting undoes exactly what ephemeros did: files that stood in the
way are moved into a backup store instead of being deleted, and ephemeros never
removes anything it did not create itself.

All desktop reload commands go through :class:`~ephemeros.runner.CommandRunner`
so ``--dry-run`` and unit tests can substitute a no-op implementation.
"""

from __future__ import annotations

import json
import os
import shutil
import tempfile
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import Any, Literal, Mapping, Sequence

from .config import atomic_write_text, load_preset_config
from .runner import CommandRunner, EphemerosError, SubprocessRunner

__all__ = [
    "ACTIVE_DOTS_FILENAME",
    "BACKUP_DIRNAME",
    "CONFLICT_POLICIES",
    "DESKTOP_DAEMONS",
    "DOTS_DIRNAME",
    "HYPRLAND_SIGNATURE_ENV",
    "KDE_FULL_SESSION_ENV",
    "NIRI_DAEMONS",
    "NIRI_SOCKET_ENV",
    "XDG_CURRENT_DESKTOP_ENV",
    "DotfileApplyResult",
    "DotfileConflict",
    "DotfileConflictError",
    "DotfileDiff",
    "apply_dots",
    "diff_dots",
    "plan_stow_links",
    "reload_desktop",
    "reset_dots",
]

ConflictPolicy = Literal["backup", "fail", "overwrite"]
ConflictReason = Literal["regular_file", "foreign_symlink", "directory", "path_traversal"]

CONFLICT_POLICIES: tuple[str, ...] = ("backup", "fail", "overwrite")
DOTS_DIRNAME = "dots"
PRESET_FILENAME = "preset.yaml"
ACTIVE_DOTS_FILENAME = "active-dots.json"
BACKUP_DIRNAME = "backups"
STATE_VERSION = 1
HYPRLAND_SIGNATURE_ENV = "HYPRLAND_INSTANCE_SIGNATURE"
DESKTOP_DAEMONS: tuple[str, ...] = ("waybar", "hyprpaper", "swaybg")
NIRI_SOCKET_ENV = "NIRI_SOCKET"
XDG_CURRENT_DESKTOP_ENV = "XDG_CURRENT_DESKTOP"
KDE_FULL_SESSION_ENV = "KDE_FULL_SESSION"
NIRI_DAEMONS: tuple[str, ...] = ("waybar", "swaybg", "swaync", "mako")
# Never treated as dot-packages when the preset directory doubles as the root.
EXCLUDED_PACKAGE_NAMES = frozenset({".git", ".github", ".state", "__pycache__"})


# --------------------------------------------------------------------------
# errors
# --------------------------------------------------------------------------


class DotfileConflictError(EphemerosError):
    """A destination is occupied, ambiguous, or would escape the home tree."""

    code = "DOTFILE_CONFLICT"

    def __init__(
        self,
        message: str = "",
        *,
        code: str | None = None,
        conflicts: Sequence["DotfileConflict"] | None = None,
    ) -> None:
        super().__init__(message, code=code)
        self.conflicts: list[DotfileConflict] = list(conflicts or ())


# --------------------------------------------------------------------------
# dataclasses
# --------------------------------------------------------------------------


@dataclass(frozen=True)
class DotfileConflict:
    """One destination ephemeros refuses to touch without instruction."""

    target: Path
    reason: ConflictReason


@dataclass
class DotfileApplyResult:
    """What an ``apply``/``reset`` actually changed.

    ``backed_up`` holds ``(destination, backup_path)`` pairs: what was moved
    out of the way during :func:`apply_dots`, or what was restored from the
    backup store during :func:`reset_dots`.
    """

    preset: str
    linked: list[Path] = field(default_factory=list)
    removed: list[Path] = field(default_factory=list)
    backed_up: list[tuple[Path, Path]] = field(default_factory=list)
    reloaded_components: list[str] = field(default_factory=list)
    variant: str = ""


@dataclass
class DotfileDiff:
    """Drift between the recorded state and reality."""

    active_preset: str | None
    active_links: dict[str, str] = field(default_factory=dict)
    broken_links: list[str] = field(default_factory=list)
    modified_targets: list[str] = field(default_factory=list)
    active_variant: str | None = None


# --------------------------------------------------------------------------
# path helpers
# --------------------------------------------------------------------------


def _abs(path: Path | str) -> Path:
    """Absolute, lexically normalised path (symlinks are left alone)."""

    return Path(os.path.abspath(str(path)))


def _lexists(path: Path) -> bool:
    return os.path.lexists(str(path))


def _resolve(path: Path, base: Path) -> Path:
    return path if path.is_absolute() else base / path


def _same_target(link: Path, src: Path) -> bool:
    """True when *link* is a symlink resolving to the same file as *src*."""

    if not link.is_symlink():
        return False
    try:
        return os.path.realpath(str(link)) == os.path.realpath(str(src))
    except OSError:  # pragma: no cover - defensive
        return False


def _contained(root: Path, name: str, *, what: str) -> Path:
    """Join *name* onto *root* refusing anything that escapes it."""

    joined = os.path.normpath(os.path.join(str(root), name))
    if joined == str(root) or not joined.startswith(str(root) + os.sep):
        raise DotfileConflictError(
            f"{what} {name!r} escapes {root}",
            code="PATH_TRAVERSAL",
            conflicts=[DotfileConflict(Path(joined), "path_traversal")],
        )
    return Path(joined)


def _destination(home: Path, rel: PurePosixPath, package: str) -> Path:
    """Map a package-relative path onto *home*, refusing escapes."""

    target = _contained(home, rel.as_posix(), what=f"dot-package {package!r} entry")
    if target == home / ".config":
        raise DotfileConflictError(
            f"dot-package {package!r} would replace {home / '.config'}",
            code="PATH_TRAVERSAL",
            conflicts=[DotfileConflict(target, "path_traversal")],
        )
    return target


def _relative_to_home(path: Path, home: Path) -> PurePosixPath:
    rel = os.path.relpath(str(path), str(home))
    if rel == os.curdir or rel.startswith(".."):
        return PurePosixPath(Path(path).name)
    return PurePosixPath(Path(rel).as_posix())


def _prune_empty_dirs(start: Path, home: Path) -> None:
    """Remove empty directories up to, but never including, home/.config."""

    protected = {home, home / ".config"}
    current = start
    home_str = str(home)
    while str(current) != home_str and current not in protected:
        if not str(current).startswith(home_str + os.sep):
            return
        if current.is_symlink() or not current.is_dir():
            return
        try:
            if any(current.iterdir()):
                return
            current.rmdir()
        except OSError:
            return
        current = current.parent


def _remove_any(path: Path) -> None:
    if path.is_symlink() or path.is_file():
        path.unlink()
    elif path.is_dir():
        shutil.rmtree(str(path))


def _move(src: Path, dst: Path) -> None:
    """Rename, falling back to a symlink-preserving copy across filesystems."""

    dst.parent.mkdir(parents=True, exist_ok=True)
    try:
        os.rename(str(src), str(dst))
        return
    except OSError:
        pass

    if src.is_symlink():
        os.symlink(os.readlink(str(src)), str(dst))
        src.unlink()
    elif src.is_dir():
        shutil.copytree(str(src), str(dst), symlinks=True)
        shutil.rmtree(str(src))
    else:
        shutil.copy2(str(src), str(dst), follow_symlinks=False)
        src.unlink()


def _unique(path: Path) -> Path:
    candidate = path
    index = 1
    while _lexists(candidate):
        candidate = path.with_name(f"{path.name}.{index}")
        index += 1
    return candidate


def _link_atomic(src: Path, dst: Path) -> None:
    """(Re)point *dst* at *src* via a sibling temp symlink + ``os.replace``."""

    dst.parent.mkdir(parents=True, exist_ok=True)
    fd, temp_name = tempfile.mkstemp(dir=dst.parent, prefix=f".{dst.name}.", suffix=".tmp-link")
    os.close(fd)
    temp = Path(temp_name)
    try:
        temp.unlink()
        os.symlink(str(src), str(temp))
        os.replace(str(temp), str(dst))
    except BaseException:
        temp.unlink(missing_ok=True)
        raise


# --------------------------------------------------------------------------
# planning
# --------------------------------------------------------------------------


def _dots_root(preset_dir: Path) -> Path:
    candidate = preset_dir / DOTS_DIRNAME
    return candidate if candidate.is_dir() else preset_dir


def _select_packages(root: Path, packages: Sequence[str] | None) -> list[tuple[str, Path]]:
    if packages is not None:
        selected: list[tuple[str, Path]] = []
        seen: set[str] = set()
        for raw in packages:
            name = str(raw).strip()
            if not name or name in seen:
                continue
            seen.add(name)
            candidate = _contained(root, name, what="dot package")
            if not candidate.is_dir():
                raise EphemerosError(
                    f"dot package not found: {name!r} (expected {candidate})",
                    code="DOT_PACKAGE_NOT_FOUND",
                )
            selected.append((name, candidate))
        return selected

    if not root.is_dir():
        return []
    return sorted(
        (
            (child.name, child)
            for child in root.iterdir()
            if child.name not in EXCLUDED_PACKAGE_NAMES and child.name != PRESET_FILENAME
            if child.is_dir()
        ),
        key=lambda item: item[0],
    )


def _package_entries(package_dir: Path) -> list[PurePosixPath]:
    """Every linkable path inside *package_dir*, relative to it.

    Directory symlinks are linked as a whole (like Stow does) instead of being
    walked into.
    """

    entries: list[PurePosixPath] = []
    for dirpath, dirnames, filenames in os.walk(str(package_dir), followlinks=False):
        current = Path(dirpath)
        for name in list(dirnames):
            child = current / name
            if child.is_symlink():
                dirnames.remove(name)
                entries.append(PurePosixPath(child.relative_to(package_dir).as_posix()))
        for name in filenames:
            child = current / name
            entries.append(PurePosixPath(child.relative_to(package_dir).as_posix()))
    return sorted(entries, key=lambda rel: rel.as_posix())


def _duplicate_reason(first: Path, second: Path) -> ConflictReason:
    return "directory" if first.is_dir() or second.is_dir() else "regular_file"


def plan_stow_links(
    preset_dir: Path,
    home_dir: Path,
    packages: Sequence[str] | None = None,
) -> dict[Path, Path]:
    """Map ``$HOME`` destinations to their source files inside a preset.

    *packages* restricts the plan to named dot-packages; a name that is
    requested but absent raises ``DOT_PACKAGE_NOT_FOUND``.  Two packages
    claiming the same destination raises :class:`DotfileConflictError`.
    """

    preset = _abs(preset_dir)
    if not preset.is_dir():
        raise EphemerosError(f"preset directory not found: {preset}", code="PRESET_NOT_FOUND")
    home = _abs(home_dir)
    root = _dots_root(preset)

    plan: dict[Path, Path] = {}
    owner: dict[Path, str] = {}
    for name, package_dir in _select_packages(root, packages):
        for rel in _package_entries(package_dir):
            dst = _destination(home, rel, name)
            src = package_dir / Path(*rel.parts)
            if dst in plan:
                raise DotfileConflictError(
                    f"dot packages {owner[dst]!r} and {name!r} both manage {dst}",
                    conflicts=[DotfileConflict(dst, _duplicate_reason(plan[dst], src))],
                )
            plan[dst] = _abs(src)
            owner[dst] = name
    return dict(sorted(plan.items(), key=lambda item: str(item[0])))


# --------------------------------------------------------------------------
# state
# --------------------------------------------------------------------------


@dataclass
class _DotsState:
    active_preset: str | None = None
    links: dict[str, str] = field(default_factory=dict)
    backups: dict[str, str] = field(default_factory=dict)
    active_variant: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "version": STATE_VERSION,
            "active_preset": self.active_preset,
            "active_variant": self.active_variant,
            "links": dict(sorted(self.links.items())),
            "backups": dict(sorted(self.backups.items())),
        }


def _state_path(state_dir: Path) -> Path:
    return Path(state_dir) / ACTIVE_DOTS_FILENAME


def _load_state(state_dir: Path) -> _DotsState:
    path = _state_path(state_dir)
    try:
        raw = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return _DotsState()
    except OSError as exc:
        raise EphemerosError(f"cannot read dotfile state {path}: {exc}") from exc

    try:
        data = json.loads(raw)
    except ValueError as exc:
        raise EphemerosError(
            f"invalid dotfile state in {path}: {exc}", code="DOTFILE_STATE_INVALID"
        ) from exc
    if not isinstance(data, Mapping):
        raise EphemerosError(
            f"dotfile state in {path} must be a JSON object", code="DOTFILE_STATE_INVALID"
        )

    links = data.get("links") or {}
    backups = data.get("backups") or {}
    if not isinstance(links, Mapping) or not isinstance(backups, Mapping):
        raise EphemerosError(
            f"'links' and 'backups' in {path} must be JSON objects",
            code="DOTFILE_STATE_INVALID",
        )
    preset = data.get("active_preset")
    variant = data.get("active_variant")
    return _DotsState(
        active_preset=preset if isinstance(preset, str) and preset else None,
        links={str(dst): str(src) for dst, src in links.items()},
        backups={str(dst): str(bak) for dst, bak in backups.items()},
        active_variant=variant if isinstance(variant, str) else "",
    )


def _save_state(state_dir: Path, state: _DotsState) -> None:
    atomic_write_text(
        _state_path(state_dir),
        json.dumps(state.to_dict(), indent=2, sort_keys=True) + "\n",
    )


# --------------------------------------------------------------------------
# apply / reset / diff
# --------------------------------------------------------------------------


def _classify(dst: Path, src: Path, managed: Mapping[str, str]) -> ConflictReason | None:
    """Why *dst* is a conflict, or ``None`` when ephemeros may replace it."""

    if not _lexists(dst):
        return None
    if dst.is_symlink():
        if _same_target(dst, src) or str(dst) in managed:
            return None
        return "foreign_symlink"
    if dst.is_dir():
        return "directory"
    return "regular_file"


def _scan_conflicts(
    plan: Mapping[Path, Path], managed: Mapping[str, str]
) -> list[DotfileConflict]:
    conflicts: list[DotfileConflict] = []
    for dst in sorted(plan, key=str):
        reason = _classify(dst, plan[dst], managed)
        if reason is not None:
            conflicts.append(DotfileConflict(dst, reason))
    return conflicts


def _remove_stale_links(
    state: _DotsState, plan: Mapping[Path, Path], home: Path
) -> list[Path]:
    planned = {str(dst) for dst in plan}
    removed: list[Path] = []
    for dst_str in sorted(state.links):
        if dst_str in planned:
            continue
        dst = Path(dst_str)
        if not dst.is_symlink():
            # the user replaced it with a real file/dir -- leave it alone
            continue
        dst.unlink()
        removed.append(dst)
        _prune_empty_dirs(dst.parent, home)
    return removed


def _backup(dst: Path, backup_root: Path, state: _DotsState, home: Path) -> tuple[Path, Path]:
    target = _unique(backup_root / _relative_to_home(dst, home))
    stored = state.backups.get(str(dst))
    if stored is None or not _lexists(Path(stored)):
        # first move wins: the journal keeps a path to the pristine original
        state.backups[str(dst)] = str(target)
    _move(dst, target)
    return dst, target


def _resolve_variant_packages(
    preset: Path, variant: str | None, packages: Sequence[str] | None
) -> Sequence[str] | None:
    """Decide which dot-packages to link (variant > explicit packages > preset)."""

    if variant is not None:
        cfg = load_preset_config(preset)
        if variant not in cfg.shell_variants:
            raise EphemerosError(
                f"shell variant {variant!r} not found in preset {preset.name}",
                code="SHELL_VARIANT_NOT_FOUND",
            )
        if packages is not None:
            return packages
        return cfg.shell_variants[variant].dot_packages
    if packages is not None:
        return packages
    if (preset / PRESET_FILENAME).is_file():
        cfg = load_preset_config(preset)
        return cfg.dot_packages or None
    return None


def apply_dots(
    preset_dir: Path,
    home_dir: Path,
    state_dir: Path,
    *,
    packages: Sequence[str] | None = None,
    variant: str | None = None,
    conflict_policy: ConflictPolicy = "backup",
    reload_hyprland: bool = True,
    runner: CommandRunner | None = None,
) -> DotfileApplyResult:
    """Stow a preset's dot-packages into *home_dir*.

    Package resolution precedence: a named *variant*'s ``dot_packages`` from
    ``preset.yaml`` (unless *packages* is also given), then an explicit
    *packages* list, then the preset-level ``dot_packages``, then every
    sub-directory below ``dots/``.

    ``conflict_policy`` decides what happens to pre-existing targets:
    ``"fail"`` aborts before touching anything, ``"backup"`` (default) moves
    them into ``<state_dir>/backups/<preset>/`` so :func:`reset_dots` can put
    them back, ``"overwrite"`` deletes them.
    """

    if conflict_policy not in CONFLICT_POLICIES:
        raise EphemerosError(
            f"invalid conflict_policy {conflict_policy!r}, expected one of {CONFLICT_POLICIES}",
            code="INVALID_CONFLICT_POLICY",
        )

    preset = _abs(preset_dir)
    home = _abs(home_dir)
    state_dir = _abs(state_dir)
    preset_name = preset.name

    resolved_packages = _resolve_variant_packages(preset, variant, packages)
    plan = plan_stow_links(preset, home, resolved_packages)
    state = _load_state(state_dir)

    if conflict_policy == "fail":
        conflicts = _scan_conflicts(plan, state.links)
        if conflicts:
            listed = ", ".join(f"{c.reason}: {c.target}" for c in conflicts)
            raise DotfileConflictError(
                f"{len(conflicts)} dotfile conflict(s), nothing was applied: {listed}",
                conflicts=conflicts,
            )

    removed = _remove_stale_links(state, plan, home)

    backup_root = state_dir / BACKUP_DIRNAME / preset_name
    backup_root.mkdir(parents=True, exist_ok=True)

    linked: list[Path] = []
    backed_up: list[tuple[Path, Path]] = []
    links: dict[str, str] = {}

    for dst in sorted(plan, key=str):
        src = plan[dst]
        links[str(dst)] = str(src)
        reason = _classify(dst, src, state.links)
        if reason is None and dst.is_symlink() and _same_target(dst, src):
            linked.append(dst)
            continue
        if reason is not None:
            if conflict_policy == "fail":
                raise DotfileConflictError(
                    f"dotfile conflict: {reason}: {dst}",
                    conflicts=[DotfileConflict(dst, reason)],
                )
            if conflict_policy == "backup":
                backed_up.append(_backup(dst, backup_root, state, home))
            else:
                _remove_any(dst)
        _link_atomic(src, dst)
        linked.append(dst)

    _save_state(
        state_dir,
        _DotsState(
            active_preset=preset_name,
            links=links,
            backups=state.backups,
            active_variant=variant or "",
        ),
    )

    reloaded: list[str] = []
    if reload_hyprland:
        reloaded = reload_desktop(runner or SubprocessRunner())

    return DotfileApplyResult(
        preset=preset_name,
        linked=linked,
        removed=removed,
        backed_up=backed_up,
        reloaded_components=reloaded,
        variant=variant or "",
    )


def reset_dots(
    home_dir: Path,
    state_dir: Path,
    *,
    restore_backups: bool = True,
    reload_hyprland: bool = True,
    runner: CommandRunner | None = None,
) -> DotfileApplyResult:
    """Undo everything recorded in ``active-dots.json``.

    Managed symlinks are removed (empty leaf directories pruned, never
    ``$HOME`` or ``~/.config``) and, when *restore_backups* is set, the files
    that were moved aside are put back.
    """

    home = _abs(home_dir)
    state_dir = _abs(state_dir)
    state = _load_state(state_dir)

    if restore_backups:
        blocked: list[DotfileConflict] = []
        for dst_str, backup_str in sorted(state.backups.items()):
            dst = Path(dst_str)
            if _lexists(Path(backup_str)) and _lexists(dst) and not dst.is_symlink():
                blocked.append(DotfileConflict(dst, "regular_file"))
        if blocked:
            names = ", ".join(str(c.target) for c in blocked)
            raise DotfileConflictError(
                f"cannot restore backups, destination(s) occupied: {names}",
                conflicts=blocked,
            )

    removed: list[Path] = []
    for dst_str in sorted(state.links):
        dst = Path(dst_str)
        if not dst.is_symlink():
            continue
        dst.unlink()
        removed.append(dst)
        _prune_empty_dirs(dst.parent, home)

    restored: list[tuple[Path, Path]] = []
    if restore_backups:
        for dst_str, backup_str in sorted(state.backups.items()):
            backup = Path(backup_str)
            dst = Path(dst_str)
            if not _lexists(backup):
                continue
            if _lexists(dst):
                _remove_any(dst)
            _move(backup, dst)
            restored.append((dst, backup))

    _save_state(state_dir, _DotsState())

    reloaded: list[str] = []
    if reload_hyprland:
        reloaded = reload_desktop(runner or SubprocessRunner())

    return DotfileApplyResult(
        preset="",
        linked=[],
        removed=removed,
        backed_up=restored,
        reloaded_components=reloaded,
    )


def diff_dots(home_dir: Path, state_dir: Path) -> DotfileDiff:
    """Report managed links that are broken or no longer point at their source."""

    home = _abs(home_dir)
    state = _load_state(state_dir)

    broken: list[str] = []
    modified: list[str] = []
    for dst_str, src_str in sorted(state.links.items()):
        dst = _resolve(Path(dst_str), home)
        src = _resolve(Path(src_str), home)
        if not _lexists(dst):
            modified.append(dst_str)
        elif not dst.is_symlink():
            modified.append(dst_str)
        elif not _same_target(dst, src):
            modified.append(dst_str)
        elif not os.path.exists(os.path.realpath(str(dst))):
            broken.append(dst_str)

    return DotfileDiff(
        active_preset=state.active_preset,
        active_links=dict(sorted(state.links.items())),
        broken_links=broken,
        modified_targets=modified,
        active_variant=state.active_variant or None,
    )


# --------------------------------------------------------------------------
# live desktop reload
# --------------------------------------------------------------------------


def _restart_daemon(runner: CommandRunner, daemon: str, command_env: dict[str, str] | None) -> bool:
    """Restart *daemon* via ``pkill`` + detached ``nohup`` when it is running."""

    probe = runner.run(["pgrep", "-x", daemon], check=False, env=command_env)
    if probe.returncode != 0:
        return False
    runner.run(["pkill", "-x", daemon], check=False, env=command_env)
    runner.run(
        ["sh", "-c", f"nohup {daemon} >/dev/null 2>&1 &"],
        check=False,
        env=command_env,
    )
    return True


def reload_desktop(
    runner: CommandRunner, env: Mapping[str, str] | None = None
) -> list[str]:
    """Reload the running desktop and restart the tray/wallpaper daemons.

    Hyprland (``HYPRLAND_INSTANCE_SIGNATURE``), Niri (``NIRI_SOCKET``) and
    KDE/GNOME (``XDG_CURRENT_DESKTOP`` / ``KDE_FULL_SESSION``) are each probed
    independently.  Outside any known session this is a clean no-op so
    headless runs and installs never fail.
    """

    environ: Mapping[str, str] = os.environ if env is None else env
    command_env = None if env is None else dict(env)
    reloaded: list[str] = []

    if environ.get(HYPRLAND_SIGNATURE_ENV):
        runner.run(["hyprctl", "reload"], check=False, env=command_env)
        reloaded.append("hyprland")
        for daemon in DESKTOP_DAEMONS:
            if _restart_daemon(runner, daemon, command_env):
                reloaded.append(daemon)

    if environ.get(NIRI_SOCKET_ENV):
        runner.run(
            ["niri", "msg", "action", "load-config-file"], check=False, env=command_env
        )
        reloaded.append("niri")
        for daemon in NIRI_DAEMONS:
            if _restart_daemon(runner, daemon, command_env):
                reloaded.append(daemon)

    desktop = (environ.get(XDG_CURRENT_DESKTOP_ENV) or "").lower()
    if "kde" in desktop or environ.get(KDE_FULL_SESSION_ENV):
        runner.run(
            ["qdbus6", "org.kde.KWin", "/KWin", "reconfigure"], check=False, env=command_env
        )
        reloaded.append("kde")
    elif "gnome" in desktop:
        reloaded.append("gnome")

    return reloaded

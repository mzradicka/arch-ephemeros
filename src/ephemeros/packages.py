"""Package inventory, diffing, live cleanup and the offline golden updater.

Everything that shells out (``pacman``, ``flatpak``, ``btrfs``,
``systemd-nspawn``) goes through :class:`~ephemeros.runner.CommandRunner` so
tests and ``--dry-run`` can substitute fakes.
"""

from __future__ import annotations

import fcntl
import json
import re
import shutil
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable, Literal, Mapping, Sequence

from .config import (
    DEFAULT_PERSIST_MOUNT,
    BaseConfig,
    PresetConfig,
    atomic_write_text,
    load_base_config,
    load_preset_config,
    save_base_config,
    save_preset_config,
)
from .runner import CommandError, CommandRunner, EphemerosError

__all__ = [
    "CORE_PROTECTED_PACKAGES",
    "GOLDEN_SUBVOLUME",
    "STAGING_SUBVOLUME",
    "PREVIOUS_SUBVOLUME",
    "BOOT_ARTIFACTS",
    "PACKAGE_KINDS",
    "PackageError",
    "UpdateLockedError",
    "UpdateFailedError",
    "PackageDiff",
    "UpdateResult",
    "get_installed_pacman",
    "get_installed_flatpak",
    "diff_packages",
    "clean_live_packages",
    "promote_packages",
    "update_golden_offline",
]

CORE_PROTECTED_PACKAGES: frozenset[str] = frozenset(
    {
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
    }
)

GOLDEN_SUBVOLUME = "@golden-root"
STAGING_SUBVOLUME = "@golden-root.staging"
PREVIOUS_SUBVOLUME = "@golden-root.prev"
BOOT_ARTIFACTS: tuple[str, ...] = ("vmlinuz-linux", "initramfs-linux.img")
PACKAGE_KINDS: tuple[str, ...] = ("pacman", "aur", "flatpak")

_UPGRADED_RE = re.compile(r"^\s*upgrading\s+\S+", re.IGNORECASE | re.MULTILINE)


# --------------------------------------------------------------------------
# errors
# --------------------------------------------------------------------------


class PackageError(EphemerosError):
    """Any failure in the package layer."""

    code = "PACKAGE_ERROR"


class UpdateLockedError(PackageError):
    """Another updater already holds the exclusive lock."""

    code = "UPDATER_LOCKED"


class UpdateFailedError(PackageError):
    """The offline golden-root update failed and was rolled back."""

    code = "OFFLINE_UPDATE_FAILED"


# --------------------------------------------------------------------------
# dataclasses
# --------------------------------------------------------------------------


@dataclass
class PackageDiff:
    """Divergence between the live system and the declared config."""

    extra_pacman: list[str] = field(default_factory=list)
    missing_pacman: list[str] = field(default_factory=list)
    extra_aur: list[str] = field(default_factory=list)
    missing_aur: list[str] = field(default_factory=list)
    extra_flatpak: list[str] = field(default_factory=list)
    missing_flatpak: list[str] = field(default_factory=list)


@dataclass
class UpdateResult:
    """Outcome of a successful-or-failed offline update run."""

    success: bool
    updated_count: int
    staging_subvol: str
    backup_subvol: str
    message: str


# --------------------------------------------------------------------------
# inventory / diff
# --------------------------------------------------------------------------


def _names(stdout: str) -> set[str]:
    return {line.strip() for line in (stdout or "").splitlines() if line.strip()}


def get_installed_pacman(runner: CommandRunner) -> tuple[set[str], set[str]]:
    """Return ``(native_explicit, aur_explicit)`` installed on the live system."""

    native_all = _names(runner.run(["pacman", "-Qqe"], check=True).stdout)
    foreign_res = runner.run(["pacman", "-Qqm"], check=False)
    if foreign_res.returncode == 0:
        foreign = _names(foreign_res.stdout)
    elif (
        foreign_res.returncode == 1
        and not (foreign_res.stderr or "").strip()
        and not (foreign_res.stdout or "").strip()
    ):
        # pacman -Qqm exits 1 with no output when no foreign packages are
        # installed; that is an empty set, not an error.
        foreign = set()
    else:
        raise CommandError(foreign_res)
    return native_all - foreign, foreign


def get_installed_flatpak(runner: CommandRunner) -> set[str]:
    """Return installed flatpak app IDs, or an empty set when unavailable."""

    result = runner.run(["flatpak", "list", "--app", "--columns=application"], check=False)
    if result.returncode != 0:  # covers rc=127 (binary missing) and plain failures
        return set()
    return _names(result.stdout)


def _expected_names(kind: str, base_cfg: BaseConfig, preset_cfg: PresetConfig | None) -> set[str]:
    names = set(getattr(base_cfg.packages, kind))
    if preset_cfg is not None:
        names |= set(getattr(preset_cfg.packages, kind))
    return names


def diff_packages(
    base_cfg: BaseConfig,
    preset_cfg: PresetConfig | None,
    runner: CommandRunner,
) -> PackageDiff:
    """Compare installed packages against ``base + preset`` expectations."""

    native, aur = get_installed_pacman(runner)
    flatpaks = get_installed_flatpak(runner)

    def split(installed: set[str], kind: str) -> tuple[list[str], list[str]]:
        expected = _expected_names(kind, base_cfg, preset_cfg)
        return sorted(installed - expected), sorted(expected - installed)

    extra_pacman, missing_pacman = split(native, "pacman")
    extra_aur, missing_aur = split(aur, "aur")
    extra_flatpak, missing_flatpak = split(flatpaks, "flatpak")
    return PackageDiff(
        extra_pacman=extra_pacman,
        missing_pacman=missing_pacman,
        extra_aur=extra_aur,
        missing_aur=missing_aur,
        extra_flatpak=extra_flatpak,
        missing_flatpak=missing_flatpak,
    )


# --------------------------------------------------------------------------
# live cleanup
# --------------------------------------------------------------------------


def clean_live_packages(
    diff: PackageDiff,
    protected: Iterable[str],
    runner: CommandRunner,
    *,
    include_aur: bool = True,
    include_flatpak: bool = True,
    dry_run: bool = False,
) -> list[str]:
    """Remove extras from the live system while honouring protection lists.

    ``CORE_PROTECTED_PACKAGES`` plus *protected* (e.g. ``base.protected_packages``)
    are never removed, even when the diff claims them as extras. Returns the
    package names (pacman/AUR first, flatpak app IDs last) that were, or in
    ``dry_run`` would be, removed; nothing is executed when ``dry_run=True``.
    """

    guard = set(CORE_PROTECTED_PACKAGES) | {str(name) for name in protected}
    candidates: list[str] = list(diff.extra_pacman)
    if include_aur:
        candidates.extend(diff.extra_aur)

    to_remove: list[str] = []
    seen: set[str] = set()
    for name in candidates:
        if name in guard or name in seen:
            continue
        seen.add(name)
        to_remove.append(name)

    extra_flatpak = list(diff.extra_flatpak) if include_flatpak else []

    if not dry_run:
        if to_remove:
            runner.run(["pacman", "-Rns", "--noconfirm", *to_remove])
        if extra_flatpak:
            runner.run(["flatpak", "uninstall", "-y", *extra_flatpak])
    return to_remove + extra_flatpak


# --------------------------------------------------------------------------
# promotion into configs
# --------------------------------------------------------------------------


def _merge_packages(existing: Iterable[str], incoming: Iterable[str]) -> list[str]:
    merged = {str(name) for name in existing if str(name)}
    merged |= {str(name) for name in incoming if str(name)}
    return sorted(merged)


def _is_preset_target(target: Path) -> bool:
    if target.name == "preset.yaml":
        return True
    if not (target.parent / "preset.yaml").exists():
        return False
    try:
        load_preset_config(target.parent)
    except EphemerosError:
        return False
    return True


def promote_packages(
    packages: Sequence[str],
    kind: Literal["pacman", "aur", "flatpak"],
    target_yaml: Path,
) -> list[str]:
    """Merge live extras back into ``base.yaml`` or a ``preset.yaml``.

    Returns the new deduplicated, sorted list stored for *kind*.
    """

    if kind not in PACKAGE_KINDS:
        raise PackageError(
            f"unknown package kind {kind!r}, expected one of {PACKAGE_KINDS}",
            code="PACKAGE_ERROR",
        )
    target = Path(target_yaml)

    if _is_preset_target(target):
        directory = target.parent
        cfg = load_preset_config(directory)
        merged = _merge_packages(getattr(cfg.packages, kind), packages)
        setattr(cfg.packages, kind, merged)
        save_preset_config(directory, cfg)
        return merged

    cfg = load_base_config(target)
    merged = _merge_packages(getattr(cfg.packages, kind), packages)
    setattr(cfg.packages, kind, merged)
    save_base_config(target, cfg)
    return merged


# --------------------------------------------------------------------------
# offline golden-root updater
# --------------------------------------------------------------------------


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _write_updater_status(persist_dir: Path, payload: Mapping[str, Any]) -> Path:
    target = persist_dir / ".state" / "updater_status.json"
    atomic_write_text(target, json.dumps(dict(payload), indent=2, sort_keys=True) + "\n")
    return target


def _record_failure_status(
    persist_dir: Path, message: str, updated_count: int
) -> None:  # pragma: no cover - best effort telemetry
    try:
        _write_updater_status(
            persist_dir,
            {
                "success": False,
                "updated_count": updated_count,
                "staging_subvol": STAGING_SUBVOLUME,
                "backup_subvol": PREVIOUS_SUBVOLUME,
                "message": message,
                "timestamp": _utc_now(),
            },
        )
    except OSError:
        pass


def _update_golden_offline(
    top_mount: Path,
    boot_dir: Path,
    runner: CommandRunner,
    *,
    persist_dir: Path,
) -> UpdateResult:
    golden = top_mount / GOLDEN_SUBVOLUME
    staging = top_mount / STAGING_SUBVOLUME
    previous = top_mount / PREVIOUS_SUBVOLUME

    staging_created = False
    rotated = False
    updated_count = 0
    backups: dict[str, Path] = {}
    copied_names: list[str] = []
    try:
        if staging.exists():
            runner.run(["btrfs", "subvolume", "delete", str(staging)], check=False)
        runner.run(["btrfs", "subvolume", "snapshot", str(golden), str(staging)])
        staging_created = True

        upgrade_run = runner.run(
            [
                "systemd-nspawn",
                "-D",
                str(staging),
                "--resolv-conf=copy-host",
                "--bind-ro=/etc/pacman.d/mirrorlist",
                "pacman",
                "-Syu",
                "--noconfirm",
            ]
        )
        updated_count = len(_UPGRADED_RE.findall(upgrade_run.stdout or ""))
        runner.run(["systemd-nspawn", "-D", str(staging), "mkinitcpio", "-P"])

        for name in BOOT_ARTIFACTS:
            live = boot_dir / name
            if live.exists():
                backup = boot_dir / f"{name}.bak"
                shutil.copy2(live, backup)
                backups[name] = backup

        stage_boot = staging / "boot"
        for name in BOOT_ARTIFACTS:
            refreshed = stage_boot / name
            if refreshed.exists() and refreshed.stat().st_size > 0:
                shutil.copy2(refreshed, boot_dir / name)
                copied_names.append(name)

        live_init = boot_dir / "initramfs-linux.img"
        staged_init = stage_boot / "initramfs-linux.img"
        verified = (live_init.exists() and live_init.stat().st_size > 0) or (
            staged_init.exists() and staged_init.stat().st_size > 0
        )
        if not verified:
            raise PackageError(
                f"{live_init} missing or empty after offline update",
                code="OFFLINE_UPDATE_FAILED",
            )

        if previous.exists():
            runner.run(["btrfs", "subvolume", "delete", str(previous)], check=False)
        golden.rename(previous)
        staging.rename(golden)
        rotated = True

        message = f"updated {updated_count} package(s); rotated {GOLDEN_SUBVOLUME}"
        _write_updater_status(
            persist_dir,
            {
                "success": True,
                "updated_count": updated_count,
                "staging_subvol": STAGING_SUBVOLUME,
                "backup_subvol": PREVIOUS_SUBVOLUME,
                "message": message,
                "timestamp": _utc_now(),
            },
        )
        return UpdateResult(
            success=True,
            updated_count=updated_count,
            staging_subvol=STAGING_SUBVOLUME,
            backup_subvol=PREVIOUS_SUBVOLUME,
            message=message,
        )
    except Exception as exc:
        if staging_created and not rotated:
            runner.run(["btrfs", "subvolume", "delete", str(staging)], check=False)
        if copied_names and not rotated:
            for name in copied_names:
                backup = backups.get(name)
                if backup is not None and backup.exists():
                    shutil.move(str(backup), str(boot_dir / name))
                else:
                    (boot_dir / name).unlink(missing_ok=True)
        _record_failure_status(persist_dir, str(exc), updated_count)
        raise UpdateFailedError(
            f"offline golden-root update failed: {exc}",
            code="OFFLINE_UPDATE_FAILED",
        ) from exc


def update_golden_offline(
    top_mount: Path,
    boot_dir: Path,
    runner: CommandRunner,
    *,
    lock_file: Path = Path("/run/ephemeros-updater.lock"),
    persist_dir: Path = DEFAULT_PERSIST_MOUNT,
) -> UpdateResult:
    """Snapshot ``@golden-root``, update it inside ``systemd-nspawn`` and rotate.

    Holds a non-blocking ``flock`` on *lock_file* for the whole run
    (raises :class:`UpdateLockedError` when contended). On any failure after
    the staging snapshot was created, staging is deleted, boot artifacts are
    restored and :class:`UpdateFailedError` is raised with ``@golden-root``
    left untouched. Status is journalled to
    ``<persist_dir>/.state/updater_status.json``.
    """

    lock = Path(lock_file)
    lock.parent.mkdir(parents=True, exist_ok=True)
    handle = lock.open("a+", encoding="utf-8")
    try:
        try:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise UpdateLockedError(
                f"another updater holds the lock on {lock}",
                code="UPDATER_LOCKED",
            ) from exc
        return _update_golden_offline(
            Path(top_mount), Path(boot_dir), runner, persist_dir=Path(persist_dir)
        )
    finally:
        handle.close()

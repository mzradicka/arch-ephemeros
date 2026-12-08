"""Shared Wayland/X11 session manager used by the CLI and the GUI.

Sessions are discovered from the system ``*.desktop`` entries
(``/usr/share/wayland-sessions`` and ``/usr/share/xsessions``) and merged with
the sessions every blueprint preset declares in its ``preset.yaml``
(``default_session`` / ``sessions``).  The last chosen session is journaled in
``<persist_dir>/.state/active_session`` and mirrored into SDDM's
``state.conf`` ``[Last] Session=`` key so the display manager pre-selects it.

Switching a session can additionally re-stow the dot-packages of the preset
variant that belongs to that session, reusing
:meth:`ephemeros.dotfiles.apply_dots` and the desktop reload logic there.
"""

from __future__ import annotations

import configparser
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal

from . import dotfiles
from .config import PRESET_NAME_RE, PresetConfig, atomic_write_text, load_preset_config
from .dotfiles import apply_dots, reload_desktop
from .runner import CommandRunner, EphemerosError, SubprocessRunner

__all__ = [
    "ACTIVE_SESSION_FILENAME",
    "DEFAULT_SDDM_CONF_DIR",
    "DEFAULT_SDDM_STATE_PATH",
    "DEFAULT_WAYLAND_SESSIONS_DIR",
    "DEFAULT_X11_SESSIONS_DIR",
    "SessionError",
    "SessionInfo",
    "SessionSwitchResult",
    "active_session_path",
    "list_sessions",
    "switch_session",
]

DEFAULT_WAYLAND_SESSIONS_DIR = Path("/usr/share/wayland-sessions")
DEFAULT_X11_SESSIONS_DIR = Path("/usr/share/xsessions")
DEFAULT_SDDM_STATE_PATH = Path("/var/lib/sddm/state.conf")
DEFAULT_SDDM_CONF_DIR = Path("/etc/sddm.conf.d")

PRESETS_DIRNAME = "presets"
STATE_DIRNAME = ".state"
ACTIVE_SESSION_FILENAME = "active_session"

# Newer blueprints fold these standalone preset names into a host preset as a
# shell variant of the same name (e.g. ``focus-niri`` lives in ``work``).
INTEGRATED_VARIANT_PRESETS: dict[str, str] = {"focus-niri": "work"}

SessionType = Literal["wayland", "x11"]


# --------------------------------------------------------------------------
# errors
# --------------------------------------------------------------------------


class SessionError(EphemerosError):
    """A session is unknown, malformed, or cannot be switched to."""

    code = "SESSION_ERROR"

    def __init__(self, message: str = "", *, code: str | None = None) -> None:
        super().__init__(message, code=code or self.code)


# --------------------------------------------------------------------------
# dataclasses
# --------------------------------------------------------------------------


@dataclass
class SessionInfo:
    """One session as advertised by an installed ``.desktop`` entry, a
    preset, or both."""

    id: str
    name: str
    session_type: SessionType = "wayland"
    desktop_file: Path | None = None
    exec_cmd: str = ""
    desktop_names: list[str] = field(default_factory=list)
    installed: bool = False
    presets: list[str] = field(default_factory=list)
    active: bool = False


@dataclass
class SessionSwitchResult:
    """What :func:`switch_session` actually changed."""

    session: str
    preset: str | None = None
    variant: str | None = None
    installed: bool = False
    dots_linked: list[Path] = field(default_factory=list)
    reloaded_components: list[str] = field(default_factory=list)
    sddm_updated: bool = False
    state_file: Path = Path()


# --------------------------------------------------------------------------
# discovery helpers
# --------------------------------------------------------------------------


def active_session_path(persist_dir: Path) -> Path:
    """Path of the journal recording the last selected session id."""

    return Path(persist_dir) / STATE_DIRNAME / ACTIVE_SESSION_FILENAME


def _read_active_session(persist_dir: Path) -> str | None:
    try:
        value = active_session_path(persist_dir).read_text(encoding="utf-8").strip()
    except (OSError, UnicodeDecodeError):
        return None
    return value or None


def _humanise(session_id: str) -> str:
    return session_id.replace("-", " ").title()


def _parse_desktop_file(path: Path) -> dict[str, str]:
    """Key/value pairs of the ``[Desktop Entry]`` group, empty on trouble."""

    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return {}
    parser = configparser.ConfigParser(interpolation=None)
    parser.optionxform = str  # type: ignore[method-assign]
    try:
        parser.read_string(text, str(path))
    except configparser.Error:
        return {}
    if not parser.has_section("Desktop Entry"):
        return {}
    return dict(parser["Desktop Entry"])


def _scan_session_dir(
    directory: Path, session_type: SessionType, into: dict[str, SessionInfo]
) -> None:
    root = Path(directory)
    if not root.is_dir():
        return
    for desktop in sorted(root.glob("*.desktop")):
        if desktop.stem in into:
            continue
        values = _parse_desktop_file(desktop)
        name = values.get("Name") or _humanise(desktop.stem)
        desktop_names = [part for part in (values.get("DesktopNames") or "").split(";") if part]
        into[desktop.stem] = SessionInfo(
            id=desktop.stem,
            name=name,
            session_type=session_type,
            desktop_file=desktop,
            exec_cmd=values.get("Exec") or values.get("TryExec") or "",
            desktop_names=desktop_names or [name],
            installed=True,
        )


def _iter_preset_dirs(config_dir: Path) -> list[tuple[str, Path]]:
    """``(name, directory)`` for every preset with a ``preset.yaml``, sorted."""

    root = Path(config_dir) / PRESETS_DIRNAME
    if not root.is_dir():
        return []
    found = sorted(
        (directory.name, directory)
        for directory in root.iterdir()
        if (directory / dotfiles.PRESET_FILENAME).is_file()
    )
    return found


def _load_quietly(preset_dir: Path) -> PresetConfig | None:
    try:
        return load_preset_config(preset_dir)
    except EphemerosError:
        return None


def _declared_sessions(cfg) -> list[str]:
    declared: list[str] = []
    if cfg.default_session:
        declared.append(cfg.default_session)
    for session_id in cfg.sessions:
        if session_id not in declared:
            declared.append(session_id)
    return declared


# --------------------------------------------------------------------------
# listing
# --------------------------------------------------------------------------


def list_sessions(
    config_dir: Path,
    persist_dir: Path,
    *,
    wayland_dir: Path = DEFAULT_WAYLAND_SESSIONS_DIR,
    x11_dir: Path = DEFAULT_X11_SESSIONS_DIR,
) -> list[SessionInfo]:
    """Installed ``.desktop`` sessions merged with preset-declared sessions."""

    found: dict[str, SessionInfo] = {}
    _scan_session_dir(wayland_dir, "wayland", found)
    _scan_session_dir(x11_dir, "x11", found)

    for name, preset_dir in _iter_preset_dirs(config_dir):
        cfg = _load_quietly(preset_dir)
        if cfg is None:
            continue
        for session_id in _declared_sessions(cfg):
            info = found.get(session_id)
            if info is None:
                found[session_id] = SessionInfo(
                    id=session_id,
                    name=_humanise(session_id),
                    session_type="wayland",
                    desktop_file=None,
                    exec_cmd="",
                    desktop_names=[_humanise(session_id)],
                    installed=False,
                    presets=[name],
                )
            elif name not in info.presets:
                info.presets.append(name)

    active = _read_active_session(persist_dir)
    for info in found.values():
        info.active = info.id == active
    return [found[session_id] for session_id in sorted(found)]


# --------------------------------------------------------------------------
# switching
# --------------------------------------------------------------------------


def _update_sddm_state(session_id: str, info: SessionInfo, path: Path) -> bool:
    """Point SDDM's ``[Last] Session=`` at *session_id* when permitted."""

    stem = Path(info.desktop_file).stem if info.desktop_file is not None else session_id
    text = f"[Last]\nSession={stem}.desktop\n"
    target = Path(path)

    under_var = str(target) == str(DEFAULT_SDDM_STATE_PATH) or str(target).startswith(
        "/var" + os.sep
    )
    try:
        writable = (target.parent.is_dir() and os.access(str(target.parent), os.W_OK)) or (
            target.exists() and os.access(str(target), os.W_OK)
        )
    except OSError:  # pragma: no cover - defensive
        writable = False
    if under_var and not writable:
        return False
    try:
        atomic_write_text(target, text)
    except OSError:
        return False
    return True


def _preset_supports_session(preset_dir: Path, session_id: str) -> bool:
    cfg = _load_quietly(preset_dir)
    if cfg is None:
        return False
    if session_id in _declared_sessions(cfg):
        return True
    return any(variant.session == session_id for variant in cfg.shell_variants.values())


def _variant_known(preset_dir: Path, name: str) -> bool:
    cfg = _load_quietly(preset_dir)
    return cfg is not None and name in cfg.shell_variants


def _resolve_session_preset(
    config_dir: Path, session_id: str, preset: str | None, state_dir: Path
) -> tuple[Path | None, str | None]:
    """Explicit preset, else the active dot preset, else first declaring it.

    Returns ``(preset_dir, forced_variant)``.  Newer blueprints integrate
    ``focus-niri`` as a shell variant of the ``work`` preset; when the legacy
    standalone directory is gone the request maps cleanly onto
    ``("work", variant or "focus-niri")``.
    """

    root = Path(config_dir) / PRESETS_DIRNAME
    if preset is not None:
        candidate = root / preset
        if not (candidate / dotfiles.PRESET_FILENAME).is_file():
            host_name = INTEGRATED_VARIANT_PRESETS.get(preset)
            if host_name is not None:
                host = root / host_name
                if (host / dotfiles.PRESET_FILENAME).is_file() and _variant_known(host, preset):
                    return host, preset
            raise SessionError(f"preset {preset!r} not found", code="PRESET_NOT_FOUND")
        return candidate, None

    active = dotfiles._load_state(Path(state_dir)).active_preset
    if active:
        candidate = root / active
        if (candidate / dotfiles.PRESET_FILENAME).is_file() and _preset_supports_session(
            candidate, session_id
        ):
            return candidate, None

    for _, candidate in _iter_preset_dirs(config_dir):
        if _preset_supports_session(candidate, session_id):
            return candidate, None
    return None, None


def _resolve_variant_for_session(preset_dir: Path, session_id: str) -> str | None:
    """First (sorted) shell variant of *preset_dir* bound to *session_id*."""

    cfg = _load_quietly(preset_dir)
    if cfg is None:
        return None
    for key in sorted(cfg.shell_variants):
        if cfg.shell_variants[key].session == session_id:
            return key
    return None


def switch_session(
    session_id: str,
    *,
    config_dir: Path,
    persist_dir: Path,
    home_dir: Path,
    state_dir: Path,
    preset: str | None = None,
    variant: str | None = None,
    apply_dotfiles: bool = True,
    reload: bool = True,
    sddm_state_path: Path = DEFAULT_SDDM_STATE_PATH,
    sddm_conf_dir: Path = DEFAULT_SDDM_CONF_DIR,
    wayland_dir: Path = DEFAULT_WAYLAND_SESSIONS_DIR,
    x11_dir: Path = DEFAULT_X11_SESSIONS_DIR,
    runner: CommandRunner | None = None,
    owner_ids: tuple[int, int] | None = None,
) -> SessionSwitchResult:
    """Make *session_id* the active session and re-stow its dotfiles.

    The selection is journaled in ``<persist_dir>/.state/active_session`` and
    mirrored into SDDM's ``state.conf`` when that path is writable (or lives
    outside ``/var``, e.g. in tests).  The dot-packages applied are those of
    the resolved preset's shell variant bound to this session.  *owner_ids*
    (from a ``pkexec`` invocation) keeps created dotfiles owned by the invoking
    desktop user instead of root.
    """

    if not isinstance(session_id, str) or not PRESET_NAME_RE.match(session_id):
        raise SessionError(f"invalid session id: {session_id!r}", code="SESSION_NOT_FOUND")

    sessions = list_sessions(
        Path(config_dir), Path(persist_dir), wayland_dir=Path(wayland_dir), x11_dir=Path(x11_dir)
    )
    info = next((item for item in sessions if item.id == session_id), None)
    if info is None:
        raise SessionError(
            f"session {session_id!r} is not installed and not declared by any preset",
            code="SESSION_NOT_FOUND",
        )

    state_file = active_session_path(Path(persist_dir))
    atomic_write_text(state_file, f"{session_id}\n")
    sddm_updated = _update_sddm_state(session_id, info, Path(sddm_state_path))

    dots_linked: list[Path] = []
    reloaded: list[str] = []
    applied_preset: str | None = None
    applied_variant: str | None = variant
    if apply_dotfiles:
        preset_dir, forced_variant = _resolve_session_preset(
            Path(config_dir), session_id, preset, Path(state_dir)
        )
        if preset_dir is not None:
            applied_preset = preset_dir.name
            if applied_variant is None:
                applied_variant = forced_variant
            if applied_variant is None:
                applied_variant = _resolve_variant_for_session(preset_dir, session_id)
            result = apply_dots(
                preset_dir,
                Path(home_dir),
                Path(state_dir),
                variant=applied_variant,
                reload_hyprland=reload,
                runner=runner or SubprocessRunner(),
                owner_ids=owner_ids,
            )
            dots_linked = result.linked
            reloaded = result.reloaded_components
    elif reload:
        reloaded = reload_desktop(runner or SubprocessRunner())

    return SessionSwitchResult(
        session=session_id,
        preset=applied_preset,
        variant=applied_variant if applied_preset is not None else None,
        installed=info.installed,
        dots_linked=dots_linked,
        reloaded_components=reloaded,
        sddm_updated=sddm_updated,
        state_file=state_file,
    )

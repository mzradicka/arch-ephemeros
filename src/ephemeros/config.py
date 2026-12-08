"""YAML configuration schemas for ephemeros.

Layout (default, inside the persistence mount)::

    /persist/base.yaml            -> BaseConfig
    /persist/presets/<name>/preset.yaml -> PresetConfig
    /persist/projects.yaml        -> ProjectsConfig
    /persist/.state/account.yaml  -> AccountConfig (0600, never in git)

Every writer goes through :func:`atomic_write_text` so a crash mid-write can
never leave a truncated config behind.
"""

from __future__ import annotations

import os
import pwd
import re
import stat
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal, Mapping

import yaml

from .runner import EphemerosError

__all__ = [
    "PRESET_NAME_RE",
    "DEFAULT_PERSIST_MOUNT",
    "DEFAULT_BLUEPRINT_DIR",
    "DEFAULT_ETC_BLUEPRINT_DIR",
    "DEFAULT_LOCAL_ACCOUNT_PATH",
    "FALLBACK_LOCAL_ACCOUNT_PATH",
    "BOOTLOADERS",
    "GRUB_THEME_MODES",
    "THEME_PALETTE_IDS",
    "DEFAULT_THEME_PALETTE",
    "TUTORIAL_DISABLED_STATE",
    "ConfigValidationError",
    "CredentialLeakError",
    "PackageSet",
    "ShellVariant",
    "UpstreamInstaller",
    "BaseConfig",
    "PresetConfig",
    "ProjectEntry",
    "ProjectsConfig",
    "AccountConfig",
    "atomic_write_text",
    "validate_preset_name",
    "tutorial_state_path",
    "is_tutorial_disabled",
    "set_tutorial_disabled",
    "load_base_config",
    "save_base_config",
    "load_preset_config",
    "save_preset_config",
    "load_projects_config",
    "save_projects_config",
    "resolve_account_path",
    "resolve_blueprint_dir",
    "resolve_invoking_user",
    "resolve_dots_state_dir",
    "load_account_config",
    "save_account_config",
]

PRESET_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,62}$")

DEFAULT_PERSIST_MOUNT = Path("/persist")
DEFAULT_BLUEPRINT_DIR = Path("/persist/blueprint")
DEFAULT_ETC_BLUEPRINT_DIR = Path("/etc/ephemeros/blueprint")
DEFAULT_LOCAL_ACCOUNT_PATH = Path("/persist/.state/account.yaml")
FALLBACK_LOCAL_ACCOUNT_PATH = Path("~/.config/ephemeros/local/account.yaml")

BOOTLOADERS = ("systemd-boot", "limine", "grub")
GRUB_THEME_MODES = ("preset-sync", "unified")
THEME_PALETTE_IDS: tuple[str, ...] = (
    "editorial-light",
    "nordic-frost",
    "terracotta-warm",
    "midnight-indigo",
)
DEFAULT_THEME_PALETTE = "nordic-frost"
TUTORIAL_DISABLED_STATE = "tutorial_disabled"
AUTH_MODES = ("gh-cli", "ssh")


# --------------------------------------------------------------------------
# errors
# --------------------------------------------------------------------------


class ConfigValidationError(EphemerosError):
    """A config file is missing, malformed or semantically invalid."""

    code = "CONFIG_VALIDATION_ERROR"

    def __init__(self, message: str = "", *, code: str | None = None) -> None:
        super().__init__(message, code=code or self.code)


class CredentialLeakError(EphemerosError):
    """Refusing to write credentials somewhere they could be committed."""

    code = "TRACKED_ACCOUNT_PATH"


# --------------------------------------------------------------------------
# helpers
# --------------------------------------------------------------------------


def _require_mapping(data: Mapping[str, Any] | Any, *, what: str) -> Mapping[str, Any]:
    if not isinstance(data, Mapping):
        raise ConfigValidationError(f"{what} must be a YAML mapping")
    return data


def _string_list(value: Any, *, what: str) -> list[str]:
    if value is None:
        return []
    if isinstance(value, (str, bytes)) or not isinstance(value, (list, tuple)):
        raise ConfigValidationError(f"{what} must be a list of strings")
    items: list[str] = []
    for item in value:
        if not isinstance(item, str):
            raise ConfigValidationError(f"{what} must contain only strings, got {item!r}")
        items.append(item)
    return items


def _string(data: Mapping[str, Any], key: str, default: str = "") -> str:
    value = data.get(key, default)
    if value is None:
        return default
    if not isinstance(value, str):
        raise ConfigValidationError(f"'{key}' must be a string, got {value!r}")
    return value


def _required_string(data: Mapping[str, Any], key: str, *, what: str) -> str:
    value = _string(data, key, "")
    if not value:
        raise ConfigValidationError(f"{what} is missing required field '{key}'")
    return value


def _boolean(data: Mapping[str, Any], key: str, default: bool = False) -> bool:
    value = data.get(key, default)
    if not isinstance(value, bool):
        raise ConfigValidationError(f"'{key}' must be a boolean, got {value!r}")
    return value


def _version(data: Mapping[str, Any]) -> int:
    value = data.get("version", 1)
    if not isinstance(value, int) or isinstance(value, bool):
        raise ConfigValidationError(f"'version' must be an integer, got {value!r}")
    return value


def validate_preset_name(name: str) -> str:
    """Return *name* if it is a safe directory/file-safe preset slug."""

    if not isinstance(name, str) or not PRESET_NAME_RE.match(name):
        raise ConfigValidationError(
            f"invalid preset name: {name!r} (expected {PRESET_NAME_RE.pattern})",
            code="INVALID_PRESET_NAME",
        )
    return name


def atomic_write_text(path: Path, content: str, *, mode: int | None = None) -> None:
    """Write *content* to *path* via a sibling tempfile + :func:`os.replace`."""

    target = Path(path)
    parent = target.parent
    parent.mkdir(parents=True, exist_ok=True)

    resolved_mode = mode
    if resolved_mode is None:
        if target.exists():
            resolved_mode = stat.S_IMODE(target.stat().st_mode)
        else:
            resolved_mode = 0o644

    fd, temp_name = tempfile.mkstemp(dir=parent, prefix=f".{target.name}.", suffix=".tmp")
    temp_path = Path(temp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as handle:
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(temp_path, resolved_mode)
        os.replace(temp_path, target)
    except BaseException:
        temp_path.unlink(missing_ok=True)
        raise


def tutorial_state_path(persist_dir: Path = DEFAULT_PERSIST_MOUNT) -> Path:
    """Path of the marker that records whether the tutorial is disabled."""

    return Path(persist_dir) / ".state" / TUTORIAL_DISABLED_STATE


def is_tutorial_disabled(persist_dir: Path = DEFAULT_PERSIST_MOUNT) -> bool:
    """Return True only when the state file exists and contains ``1``."""

    try:
        return tutorial_state_path(persist_dir).read_text(encoding="utf-8").strip() == "1"
    except (OSError, UnicodeDecodeError):
        return False


def set_tutorial_disabled(disabled: bool, persist_dir: Path = DEFAULT_PERSIST_MOUNT) -> Path:
    """Atomically persist (or clear) the tutorial-disabled marker."""

    path = tutorial_state_path(persist_dir)
    if disabled:
        atomic_write_text(path, "1\n")
    else:
        try:
            path.unlink()
        except FileNotFoundError:
            pass
    return path


def _read_yaml(path: Path) -> Mapping[str, Any]:
    target = Path(path)
    try:
        raw = target.read_text(encoding="utf-8")
    except FileNotFoundError:
        raise ConfigValidationError(f"config file not found: {target}") from None
    except OSError as exc:
        raise ConfigValidationError(f"cannot read config file {target}: {exc}") from exc

    try:
        data = yaml.safe_load(raw)
    except yaml.YAMLError as exc:
        raise ConfigValidationError(f"invalid YAML in {target}: {exc}") from exc

    if data is None:
        return {}
    return _require_mapping(data, what=str(target))


def _write_yaml(path: Path, data: Mapping[str, Any], *, mode: int | None = None) -> None:
    text = yaml.safe_dump(dict(data), sort_keys=False, default_flow_style=False)
    atomic_write_text(path, text, mode=mode)


# --------------------------------------------------------------------------
# package sets
# --------------------------------------------------------------------------


@dataclass
class PackageSet:
    """Package names grouped by their package manager."""

    pacman: list[str] = field(default_factory=list)
    aur: list[str] = field(default_factory=list)
    flatpak: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "pacman": list(self.pacman),
            "aur": list(self.aur),
            "flatpak": list(self.flatpak),
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "PackageSet":
        source = _require_mapping(data or {}, what="packages")
        return cls(
            pacman=_string_list(source.get("pacman"), what="packages.pacman"),
            aur=_string_list(source.get("aur"), what="packages.aur"),
            flatpak=_string_list(source.get("flatpak"), what="packages.flatpak"),
        )


# --------------------------------------------------------------------------
# shell variants / upstream installers
# --------------------------------------------------------------------------


@dataclass
class ShellVariant:
    """One shell flavour available to a session (e.g. zsh, fish)."""

    session: str = ""
    dot_packages: list[str] = field(default_factory=list)
    upstream_installer: str = ""
    description: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "session": self.session,
            "dot_packages": list(self.dot_packages),
            "upstream_installer": self.upstream_installer,
            "description": self.description,
        }

    @classmethod
    def from_dict(cls, data: Any) -> "ShellVariant":
        if isinstance(data, (list, tuple)):
            return cls(dot_packages=_string_list(data, what="shell variant dot_packages"))
        if isinstance(data, Mapping):
            return cls(
                session=_string(data, "session", ""),
                dot_packages=_string_list(
                    data.get("dot_packages"), what="shell variant dot_packages"
                ),
                upstream_installer=_string(data, "upstream_installer", ""),
                description=_string(data, "description", ""),
            )
        raise ConfigValidationError(
            "shell variant must be a mapping or a list of strings, "
            f"got {type(data).__name__}"
        )


@dataclass
class UpstreamInstaller:
    """An installer fetched from upstream (e.g. oh-my-zsh, starship)."""

    name: str
    repo: str = ""
    url: str = ""
    command: list[str] = field(default_factory=list)
    shell_variant: str = ""
    description: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "repo": self.repo,
            "url": self.url,
            "command": list(self.command),
            "shell_variant": self.shell_variant,
            "description": self.description,
        }

    @classmethod
    def from_dict(cls, data: Any) -> "UpstreamInstaller":
        if isinstance(data, str):
            if not data.strip():
                raise ConfigValidationError("upstream installer name must not be empty")
            return cls(name=data)
        if isinstance(data, Mapping):
            return cls(
                name=_required_string(data, "name", what="upstream installer"),
                repo=_string(data, "repo", ""),
                url=_string(data, "url", ""),
                command=_string_list(data.get("command"), what="upstream installer command"),
                shell_variant=_string(data, "shell_variant", ""),
                description=_string(data, "description", ""),
            )
        raise ConfigValidationError(
            "upstream installer must be a mapping or a non-empty string, "
            f"got {type(data).__name__}"
        )


# --------------------------------------------------------------------------
# base.yaml
# --------------------------------------------------------------------------


@dataclass
class BaseConfig:
    """Machine-wide defaults stored in ``base.yaml``."""

    version: int = 1
    username: str = "arch"
    hostname: str = "ephemeros"
    bootloader: Literal["systemd-boot", "limine", "grub"] = "systemd-boot"
    grub_theme_mode: Literal["preset-sync", "unified"] = "preset-sync"
    sddm_theme: str = "astronaut"
    theme_palette: str = DEFAULT_THEME_PALETTE
    auto_reset: bool = False
    packages: PackageSet = field(default_factory=PackageSet)
    protected_packages: list[str] = field(default_factory=list)
    permanent_paths: list[str] = field(default_factory=list)
    default_preset: str = "plain-hyprland"

    def to_dict(self) -> dict[str, Any]:
        return {
            "version": self.version,
            "username": self.username,
            "hostname": self.hostname,
            "bootloader": self.bootloader,
            "grub_theme_mode": self.grub_theme_mode,
            "sddm_theme": self.sddm_theme,
            "theme_palette": self.theme_palette,
            "auto_reset": self.auto_reset,
            "packages": self.packages.to_dict(),
            "protected_packages": list(self.protected_packages),
            "permanent_paths": list(self.permanent_paths),
            "default_preset": self.default_preset,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "BaseConfig":
        source = _require_mapping(data, what="base config")
        bootloader = _string(source, "bootloader", "systemd-boot")
        if bootloader not in BOOTLOADERS:
            raise ConfigValidationError(
                f"invalid bootloader {bootloader!r}, expected one of {BOOTLOADERS}"
            )
        grub_theme_mode = _string(source, "grub_theme_mode", "preset-sync")
        if grub_theme_mode not in GRUB_THEME_MODES:
            raise ConfigValidationError(
                f"invalid grub_theme_mode {grub_theme_mode!r}, "
                f"expected one of {GRUB_THEME_MODES}"
            )
        theme_palette = _string(source, "theme_palette", DEFAULT_THEME_PALETTE)
        if theme_palette not in THEME_PALETTE_IDS:
            raise ConfigValidationError(
                f"invalid theme_palette {theme_palette!r}, expected one of {THEME_PALETTE_IDS}"
            )
        packages_raw = source.get("packages") or {}
        return cls(
            version=_version(source),
            username=_string(source, "username", "arch") or "arch",
            hostname=_string(source, "hostname", "ephemeros") or "ephemeros",
            bootloader=bootloader,  # type: ignore[arg-type]
            grub_theme_mode=grub_theme_mode,  # type: ignore[arg-type]
            sddm_theme=_string(source, "sddm_theme", "astronaut") or "astronaut",
            theme_palette=theme_palette,
            auto_reset=_boolean(source, "auto_reset", False),
            packages=PackageSet.from_dict(packages_raw),
            protected_packages=_string_list(
                source.get("protected_packages"), what="protected_packages"
            ),
            permanent_paths=_string_list(source.get("permanent_paths"), what="permanent_paths"),
            default_preset=_string(source, "default_preset", "plain-hyprland")
            or "plain-hyprland",
        )


# --------------------------------------------------------------------------
# presets/<name>/preset.yaml
# --------------------------------------------------------------------------


@dataclass
class PresetConfig:
    """A named bundle of packages, dotfiles and services."""

    name: str
    description: str = ""
    packages: PackageSet = field(default_factory=PackageSet)
    dot_packages: list[str] = field(default_factory=list)
    services: list[str] = field(default_factory=list)
    default_session: str = ""
    sessions: list[str] = field(default_factory=list)
    shell_variants: dict[str, ShellVariant] = field(default_factory=dict)
    upstream_installers: list[UpstreamInstaller] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "description": self.description,
            "packages": self.packages.to_dict(),
            "dot_packages": list(self.dot_packages),
            "services": list(self.services),
            "default_session": self.default_session,
            "sessions": list(self.sessions),
            "shell_variants": {
                key: variant.to_dict() for key, variant in self.shell_variants.items()
            },
            "upstream_installers": [
                installer.to_dict() for installer in self.upstream_installers
            ],
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "PresetConfig":
        source = _require_mapping(data, what="preset config")

        variants_raw = _require_mapping(
            source.get("shell_variants") or {}, what="shell_variants"
        )
        shell_variants: dict[str, ShellVariant] = {}
        for key, value in variants_raw.items():
            if not isinstance(key, str):
                raise ConfigValidationError("shell_variants keys must be strings")
            shell_variants[key] = ShellVariant.from_dict(value)

        installers_raw = source.get("upstream_installers") or []
        if isinstance(installers_raw, (str, bytes)) or not isinstance(
            installers_raw, (list, tuple)
        ):
            raise ConfigValidationError("'upstream_installers' must be a list")

        return cls(
            name=_required_string(source, "name", what="preset config"),
            description=_string(source, "description", ""),
            packages=PackageSet.from_dict(source.get("packages") or {}),
            dot_packages=_string_list(source.get("dot_packages"), what="dot_packages"),
            services=_string_list(source.get("services"), what="services"),
            default_session=_string(source, "default_session", ""),
            sessions=_string_list(source.get("sessions"), what="sessions"),
            shell_variants=shell_variants,
            upstream_installers=[
                UpstreamInstaller.from_dict(item) for item in installers_raw
            ],
        )


# --------------------------------------------------------------------------
# projects.yaml
# --------------------------------------------------------------------------


@dataclass
class ProjectEntry:
    """A git checkout that survives resets inside the persistence mount."""

    name: str
    repo: str
    path: str
    branch: str = "main"
    permanent: bool = True

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "repo": self.repo,
            "path": self.path,
            "branch": self.branch,
            "permanent": self.permanent,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "ProjectEntry":
        source = _require_mapping(data, what="project entry")
        return cls(
            name=_required_string(source, "name", what="project entry"),
            repo=_required_string(source, "repo", what="project entry"),
            path=_required_string(source, "path", what="project entry"),
            branch=_string(source, "branch", "main") or "main",
            permanent=_boolean(source, "permanent", True),
        )


@dataclass
class ProjectsConfig:
    """Registry of persistent checkouts."""

    version: int = 1
    permanent_paths: list[str] = field(default_factory=list)
    projects: list[ProjectEntry] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "version": self.version,
            "permanent_paths": list(self.permanent_paths),
            "projects": [project.to_dict() for project in self.projects],
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "ProjectsConfig":
        source = _require_mapping(data, what="projects config")
        raw_projects = source.get("projects") or []
        if isinstance(raw_projects, (str, bytes)) or not isinstance(raw_projects, (list, tuple)):
            raise ConfigValidationError("'projects' must be a list of mappings")
        return cls(
            version=_version(source),
            permanent_paths=_string_list(source.get("permanent_paths"), what="permanent_paths"),
            projects=[ProjectEntry.from_dict(item) for item in raw_projects],
        )


# --------------------------------------------------------------------------
# account.yaml
# --------------------------------------------------------------------------


@dataclass
class AccountConfig:
    """GitHub / git identity used to rebuild the blueprint."""

    github_username: str
    git_name: str
    git_email: str
    blueprint_repo: str
    default_branch: str = "main"
    linked_at: str = ""
    auth_mode: Literal["gh-cli", "ssh"] = "gh-cli"

    def to_dict(self) -> dict[str, Any]:
        return {
            "github_username": self.github_username,
            "git_name": self.git_name,
            "git_email": self.git_email,
            "blueprint_repo": self.blueprint_repo,
            "default_branch": self.default_branch,
            "linked_at": self.linked_at,
            "auth_mode": self.auth_mode,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "AccountConfig":
        source = _require_mapping(data, what="account config")
        auth_mode = _string(source, "auth_mode", "gh-cli")
        if auth_mode not in AUTH_MODES:
            raise ConfigValidationError(
                f"invalid auth_mode {auth_mode!r}, expected one of {AUTH_MODES}"
            )
        return cls(
            github_username=_required_string(source, "github_username", what="account config"),
            git_name=_required_string(source, "git_name", what="account config"),
            git_email=_required_string(source, "git_email", what="account config"),
            blueprint_repo=_required_string(source, "blueprint_repo", what="account config"),
            default_branch=_string(source, "default_branch", "main") or "main",
            linked_at=_string(source, "linked_at", ""),
            auth_mode=auth_mode,  # type: ignore[arg-type]
        )


# --------------------------------------------------------------------------
# load / save
# --------------------------------------------------------------------------


def load_base_config(path: Path) -> BaseConfig:
    return BaseConfig.from_dict(_read_yaml(path))


def save_base_config(path: Path, cfg: BaseConfig) -> None:
    _write_yaml(path, cfg.to_dict())


def load_preset_config(preset_dir: Path) -> PresetConfig:
    directory = Path(preset_dir)
    data = _read_yaml(directory / "preset.yaml")
    cfg = PresetConfig.from_dict({**data, "name": data.get("name", directory.name)})
    validate_preset_name(cfg.name)
    return cfg


def save_preset_config(preset_dir: Path, cfg: PresetConfig) -> None:
    validate_preset_name(cfg.name)
    _write_yaml(Path(preset_dir) / "preset.yaml", cfg.to_dict())


def load_projects_config(path: Path) -> ProjectsConfig:
    return ProjectsConfig.from_dict(_read_yaml(path))


def save_projects_config(path: Path, cfg: ProjectsConfig) -> None:
    _write_yaml(path, cfg.to_dict())


def resolve_account_path(persist_dir: Path = DEFAULT_PERSIST_MOUNT) -> Path:
    """Prefer the persistence mount, fall back to the local XDG-ish path."""

    persist = Path(persist_dir)
    state_dir = persist / ".state"
    try:
        usable = persist.exists() and (
            os.access(state_dir, os.W_OK) if state_dir.exists() else os.access(persist, os.W_OK)
        )
    except OSError:  # pragma: no cover - defensive
        usable = False

    if usable:
        return state_dir / "account.yaml"
    return FALLBACK_LOCAL_ACCOUNT_PATH.expanduser()


def resolve_blueprint_dir(
    explicit: Path | None = None, persist_dir: Path = DEFAULT_PERSIST_MOUNT
) -> Path:
    """Locate the blueprint directory holding ``base.yaml`` / ``presets/``.

    An explicit flag always wins; otherwise prefer ``<persist>/blueprint``,
    fall back to the packaged ``/etc/ephemeros/blueprint`` and finally to the
    persist location so first-run writers still have a sensible target.
    """

    if explicit is not None:
        return Path(explicit)
    persist = Path(persist_dir)
    candidate = persist / "blueprint"
    if (candidate / "base.yaml").is_file() or candidate.is_dir():
        return candidate
    if (DEFAULT_ETC_BLUEPRINT_DIR / "base.yaml").is_file() or DEFAULT_ETC_BLUEPRINT_DIR.is_dir():
        return DEFAULT_ETC_BLUEPRINT_DIR
    return candidate


def _owner_for_home(home: Path) -> tuple[str | None, tuple[int, int] | None]:
    """Best-effort non-owner-account ``pwd`` match for *home* (root calls only)."""

    target = str(home)
    try:
        for pw in pwd.getpwall():
            if pw.pw_uid != 0 and pw.pw_dir == target:
                return pw.pw_name, (pw.pw_uid, pw.pw_gid)
    except (KeyError, OSError, UnicodeError):
        pass
    try:
        pw = pwd.getpwnam(Path(target).name)
    except (KeyError, OSError, ValueError, UnicodeError):
        return None, None
    if pw.pw_uid != 0 and pw.pw_dir == target:
        return pw.pw_name, (pw.pw_uid, pw.pw_gid)
    return None, None


def resolve_invoking_user(
    explicit_home: Path | None = None,
    *,
    base_username: str | None = None,
) -> tuple[Path, str | None, tuple[int, int] | None]:
    """Resolve ``(home_dir, username, owner_ids)`` for the invoking user.

    Under ``pkexec`` / ``sudo`` the effective user is root, but dotfiles must
    be linked into (and stay owned by) the desktop user's home; unprivileged
    invocations simply report the current user.
    """

    if explicit_home is not None:
        home = Path(explicit_home).expanduser()
        if os.geteuid() != 0:
            return home, os.environ.get("USER"), None
        username, owner_ids = _owner_for_home(home)
        return home, username or os.environ.get("USER"), owner_ids

    if os.geteuid() != 0:
        return Path.home(), os.environ.get("USER"), None

    for key in ("PKEXEC_UID", "SUDO_UID"):
        raw = (os.environ.get(key) or "").strip()
        if not raw.isdigit():
            continue
        uid = int(raw)
        if uid == 0:
            continue
        try:
            pw = pwd.getpwuid(uid)
        except KeyError:
            continue
        if pw.pw_uid == 0:
            continue
        return Path(pw.pw_dir), pw.pw_name, (pw.pw_uid, pw.pw_gid)

    sudo_user = (os.environ.get("SUDO_USER") or "").strip()
    if sudo_user and sudo_user != "root":
        try:
            pw = pwd.getpwnam(sudo_user)
        except KeyError:
            pw = None
        if pw is not None and pw.pw_uid != 0:
            return Path(pw.pw_dir), pw.pw_name, (pw.pw_uid, pw.pw_gid)

    if base_username and base_username != "root":
        try:
            pw = pwd.getpwnam(base_username)
        except KeyError:
            pw = None
        if pw is not None and pw.pw_uid != 0 and Path(pw.pw_dir).is_dir():
            return Path(pw.pw_dir), pw.pw_name, (pw.pw_uid, pw.pw_gid)

    return Path.home(), os.environ.get("USER"), None


def resolve_dots_state_dir(
    home_dir: Path,
    persist_dir: Path = DEFAULT_PERSIST_MOUNT,
    *,
    env: Mapping[str, str] | None = None,
) -> Path:
    """Where ``active-dots.json`` lives: persist first, then XDG state."""

    env_map = dict(os.environ if env is None else env)
    persist = Path(persist_dir)
    persist_dots = persist / "state" / "dots"
    probe = persist_dots if persist_dots.exists() else persist / "state"
    try:
        writable = os.access(str(probe), os.W_OK | os.X_OK) or (
            os.geteuid() == 0 and (persist / "state").is_dir()
        )
    except OSError:  # pragma: no cover - defensive
        writable = False
    if writable:
        return persist_dots

    if os.geteuid() != 0:
        xdg_state = env_map.get("XDG_STATE_HOME") or ""
        if xdg_state and Path(xdg_state).is_absolute():
            return Path(xdg_state) / "ephemeros"
    return Path(home_dir) / ".local" / "state" / "ephemeros"


def load_account_config(path: Path | None = None) -> AccountConfig | None:
    target = Path(path).expanduser() if path is not None else resolve_account_path()
    if not target.exists():
        return None
    return AccountConfig.from_dict(_read_yaml(target))


def save_account_config(cfg: AccountConfig, path: Path | None = None) -> Path:
    """Persist account credentials as 0600, refusing tracked locations."""

    target = Path(path).expanduser() if path is not None else resolve_account_path()
    resolved = target.resolve()

    for ancestor in resolved.parents:
        try:
            is_blueprint = (ancestor / "base.yaml").exists() and (ancestor / "presets").is_dir()
        except OSError:  # pragma: no cover - defensive
            is_blueprint = False
        if is_blueprint:
            raise CredentialLeakError(
                f"refusing to write account config inside blueprint directory {ancestor}",
                code="TRACKED_ACCOUNT_PATH",
            )
        try:
            in_git = (ancestor / ".git").exists()
        except OSError:  # pragma: no cover - defensive
            in_git = False
        if in_git:
            raise CredentialLeakError(
                f"refusing to write account config inside git repository at {ancestor}",
                code="TRACKED_ACCOUNT_PATH",
            )

    text = yaml.safe_dump(cfg.to_dict(), sort_keys=False, default_flow_style=False)
    atomic_write_text(resolved, text, mode=0o600)
    return resolved

"""``ephemeros-ctl``: the single entrypoint for every ephemeros operation.

The CLI is a thin, transport-only layer: argument parsing, path/UUID resolution
and the :class:`~ephemeros.runner.CommandRunner` selection. All real work lives in
:mod:`ephemeros.btrfs`, :mod:`ephemeros.dotfiles`, :mod:`ephemeros.packages` and
:mod:`ephemeros.github_sync`.

Machine consumers (the Qt GUI, systemd units, test harnesses) rely on the strict
``--json`` envelope contract:

* success -> ``{"ok": true, "command": "<cmd>", "data": {...}}``, exit ``0``
* failure -> ``{"ok": false, "command": "<cmd>", "error": "<msg>", "code": "<CODE>"}``,
  exit ``1`` (``2`` for invalid CLI arguments)

With ``--json`` exactly one single-line JSON object is written to stdout and
nothing else; diagnostics without ``--json`` go to stdout/stderr as plain text.
Global flags are accepted both before **and** after the subcommand: they live on
a parent parser whose defaults are :data:`argparse.SUPPRESS`, so a subparser can
never clobber a value the top-level parser already captured.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from dataclasses import asdict, dataclass, field, is_dataclass
from pathlib import Path, PurePath
from typing import Any, Callable, Mapping, NoReturn, Sequence

from . import __version__
from .btrfs import (
    add_permanent_path,
    default_persist_bindings,
    generate_systemd_mount_units,
    get_status,
    load_permanent_paths,
    prepare_persist_dirs,
    remove_permanent_path,
    reset_live_on_top,
    rollback_golden,
    schedule_reset,
    set_auto_reset,
    sync_bootloader_entries,
)
from .config import (
    BaseConfig,
    ConfigValidationError,
    DEFAULT_BLUEPRINT_DIR,
    DEFAULT_PERSIST_MOUNT,
    GRUB_THEME_MODES,
    ProjectsConfig,
    is_tutorial_disabled,
    load_account_config,
    load_base_config,
    load_preset_config,
    load_projects_config,
    resolve_account_path,
    resolve_blueprint_dir,
    resolve_dots_state_dir,
    resolve_invoking_user,
    set_tutorial_disabled,
    tutorial_state_path,
    validate_preset_name,
)
from .dotfiles import apply_dots, diff_dots, reload_desktop, reset_dots
from .palettes import DEFAULT_PALETTE, list_palettes
from .sessions import list_sessions, switch_session
from .themes import (
    apply_system_palette,
    get_grub_theme_status,
    get_sddm_status,
    install_sddm_theme,
    list_sddm_themes,
    set_grub_theme_mode,
    switch_sddm_theme,
)
from .github_sync import (
    clone_repo,
    get_repo_status,
    link_account,
    list_repos,
    pull_blueprint,
    push_blueprint,
    unlink_account,
)
from .packages import (
    clean_live_packages,
    diff_packages,
    promote_packages,
    update_golden_offline,
)
from .runner import (
    CommandResult,
    CommandRunner,
    DryRunRunner,
    EphemerosError,
    SubprocessRunner,
)

__all__ = [
    "CLI_PROG",
    "DEFAULT_BOOT_DIR",
    "DEFAULT_STATE_DIR",
    "DEFAULT_SYSTEMD_DIR",
    "DEFAULT_TOP_MOUNT",
    "RESET_TARGETS",
    "CliArgumentError",
    "Context",
    "build_parser",
    "build_runner",
    "jsonable",
    "main",
]

CLI_PROG = "ephemeros-ctl"

DEFAULT_TOP_MOUNT = Path("/mnt/ephemeros-top")
DEFAULT_BOOT_DIR = Path("/boot")
DEFAULT_SYSTEMD_DIR = Path("/etc/systemd/system")

BOOTLOADER_TYPES = ("auto", "systemd-boot", "limine", "grub")
SDDM_THEME_CHOICES = ("astronaut", "qylock", "silent")
PACKAGE_KIND_CHOICES = ("pacman", "aur", "flatpak")
RESET_TARGETS = ("golden", "plain", "preset:<name>", "keep")

_AUTO_RESET_FILE = "auto_reset"
_DEFAULT_TARGET_FILE = "default_reset_target"
_PENDING_TARGET_FILE = "reset_target"
_ROOT_UUID_FILE = "root_uuid"
_KEEP_TARGETS = frozenset({"keep", "none", "current"})
_MISSING_CODE = "MISSING_ARGUMENT"
_UNEXPECTED_CODE = "UNEXPECTED_ERROR"


class CliArgumentError(EphemerosError):
    """Bad command line: unknown subcommand, missing flag, unparsable value.

    ``prog`` carries the offending parser's program name so the envelope can
    report which command path failed (``"persist add"``).
    """

    code = "INVALID_ARGUMENTS"

    def __init__(self, message: str = "", *, prog: str = "", code: str | None = None) -> None:
        super().__init__(message, code=code)
        self.prog = prog

    @property
    def command(self) -> str:
        prefix = f"{CLI_PROG} "
        prog = self.prog
        return prog[len(prefix) :] if prog.startswith(prefix) else ("" if prog == CLI_PROG else prog)


# --------------------------------------------------------------------------
# serialization
# --------------------------------------------------------------------------


def jsonable(value: Any) -> Any:
    """Convert module return values into JSON-safe primitives.

    Dataclasses go through :func:`dataclasses.asdict`, every path becomes a
    string, sets become sorted lists and anything unknown falls back to
    :func:`str` so the ``--json`` envelope can never fail to render.
    """

    if is_dataclass(value) and not isinstance(value, type):
        return jsonable(asdict(value))
    if isinstance(value, (bool, int, float, str)) or value is None:
        return value
    if isinstance(value, (PurePath, os.PathLike)):
        return str(value)
    if isinstance(value, Mapping):
        return {str(key): jsonable(item) for key, item in value.items()}
    if isinstance(value, (set, frozenset)):
        rendered = [jsonable(item) for item in value]
        return sorted(rendered, key=repr)
    if isinstance(value, (list, tuple)):
        return [jsonable(item) for item in value]
    return str(value)


def _result_dict(result: CommandResult) -> dict[str, Any]:
    return {
        "argv": list(result.argv),
        "command": " ".join(result.argv),
        "returncode": result.returncode,
        "ok": result.ok,
        "stdout": (result.stdout or "").strip(),
        "stderr": (result.stderr or "").strip(),
    }


# --------------------------------------------------------------------------
# execution context
# --------------------------------------------------------------------------


def build_runner(dry_run: bool) -> CommandRunner:
    """Return the runner every command executes through."""

    if dry_run:
        return DryRunRunner()
    return SubprocessRunner(dry_run=False)


def _default_home() -> Path:
    try:
        return Path.home()
    except OSError:  # pragma: no cover - defensive (HOME unset)
        return Path("~").expanduser()


def default_state_dir() -> Path:
    return _default_home() / ".local" / "state" / "ephemeros"


DEFAULT_STATE_DIR = default_state_dir()


@dataclass
class Context:
    """Everything a subcommand needs: directories plus the command runner."""

    runner: CommandRunner
    dry_run: bool = False
    json_out: bool = False
    config_dir: Path = DEFAULT_BLUEPRINT_DIR
    persist_dir: Path = DEFAULT_PERSIST_MOUNT
    top_mount: Path = DEFAULT_TOP_MOUNT
    boot_dir: Path = DEFAULT_BOOT_DIR
    home_dir: Path = field(default_factory=_default_home)
    state_dir: Path = field(default_factory=default_state_dir)
    owner_ids: tuple[int, int] | None = None

    @classmethod
    def from_namespace(cls, ns: argparse.Namespace) -> "Context":
        dry_run = bool(getattr(ns, "dry_run", False))
        persist_dir = Path(getattr(ns, "persist_dir", DEFAULT_PERSIST_MOUNT))
        config_dir = resolve_blueprint_dir(getattr(ns, "config_dir", None), persist_dir)

        base_username: str | None = None
        try:
            if (config_dir / "base.yaml").is_file():
                base_username = load_base_config(config_dir / "base.yaml").username or None
        except (ConfigValidationError, OSError):
            base_username = None

        home_dir, _, owner_ids = resolve_invoking_user(
            getattr(ns, "home_dir", None), base_username=base_username
        )

        explicit_state = getattr(ns, "state_dir", None)
        state_dir = (
            Path(explicit_state)
            if explicit_state is not None
            else resolve_dots_state_dir(home_dir, persist_dir)
        )

        return cls(
            runner=build_runner(dry_run),
            dry_run=dry_run,
            json_out=bool(getattr(ns, "json", False)),
            config_dir=Path(config_dir),
            persist_dir=persist_dir,
            top_mount=Path(getattr(ns, "top_mount", DEFAULT_TOP_MOUNT)),
            boot_dir=Path(getattr(ns, "boot_dir", DEFAULT_BOOT_DIR)),
            home_dir=Path(home_dir),
            state_dir=Path(state_dir),
            owner_ids=owner_ids,
        )

    # -- well-known paths --------------------------------------------------

    @property
    def base_path(self) -> Path:
        return self.config_dir / "base.yaml"

    @property
    def presets_dir(self) -> Path:
        return self.config_dir / "presets"

    @property
    def projects_path(self) -> Path:
        return self.config_dir / "projects.yaml"

    @property
    def persist_state_dir(self) -> Path:
        return self.persist_dir / ".state"

    @property
    def account_path(self) -> Path:
        return resolve_account_path(self.persist_dir)

    @property
    def projects_dir(self) -> Path:
        return self.persist_dir / "projects"

    @property
    def scratch_dir(self) -> Path:
        return self.persist_dir / "scratch"

    # -- config helpers ----------------------------------------------------

    def read_state(self, name: str) -> str | None:
        path = self.persist_state_dir / name
        try:
            raw = path.read_text(encoding="utf-8")
        except (FileNotFoundError, NotADirectoryError, IsADirectoryError, PermissionError):
            return None
        value = raw.strip()
        return value or None

    def base(self) -> BaseConfig:
        """Load ``base.yaml``, raising ``CONFIG_VALIDATION_ERROR`` when absent."""

        return load_base_config(self.base_path)

    def base_or_default(self) -> BaseConfig:
        try:
            return self.base()
        except ConfigValidationError:
            return BaseConfig()

    def username(self) -> str:
        if self.base_path.exists():
            name = self.base_or_default().username
            if name:
                return name
        return os.environ.get("USER") or self.home_dir.name or "arch"

    def preset_dir(self, name: str) -> Path:
        slug = validate_preset_name(str(name))
        return self.presets_dir / slug

    def resolve_preset(
        self, name: str | None, variant: str | None = None
    ) -> tuple[str | None, str | None]:
        """Map an integrated variant onto its host preset directory.

        Newer blueprints fold ``focus-niri`` into ``presets/work`` as a shell
        variant; when the legacy standalone directory is gone the request
        still resolves to ``("work", variant or "focus-niri")``.
        """

        if name == "focus-niri":
            legacy = self.preset_dir(name)
            if not (legacy / "preset.yaml").exists():
                work = self.preset_dir("work")
                if (work / "preset.yaml").exists():
                    return "work", variant or "focus-niri"
        return name, variant

    def preset_config(self, name: str | None):
        if not name:
            return None
        directory = self.preset_dir(name)
        if not (directory / "preset.yaml").exists():
            raise ConfigValidationError(
                f"preset not found: {directory}", code="PRESET_NOT_FOUND"
            )
        return load_preset_config(directory)

    def blueprint_presets(self) -> list[str]:
        root = self.presets_dir
        if not root.is_dir():
            return []
        return sorted(
            child.name for child in root.iterdir() if (child / "preset.yaml").exists()
        )

    def custom_bindings(self) -> list:
        return load_permanent_paths(self.persist_dir)

    def all_bindings(self) -> list:
        return default_persist_bindings(self.username()) + self.custom_bindings()


# --------------------------------------------------------------------------
# shared resolvers
# --------------------------------------------------------------------------


def _normalize_reset_target(raw: str) -> str | None:
    """Map a user target to ``btrfs``'s vocabulary (``None`` means "keep")."""

    text = str(raw).strip().strip("/")
    if not text:
        raise EphemerosError("reset target must not be empty", code="INVALID_RESET_TARGET")
    if text.lower() in _KEEP_TARGETS:
        return None
    if text == "golden":
        return "golden"
    if text.startswith("preset:"):
        name = text[len("preset:") :].strip()
        validate_preset_name(name)
        return f"preset:{name}"
    validate_preset_name(text)
    return f"preset:{text}"


def _resolve_root_uuid(ctx: Context, explicit: str | None) -> str:
    for candidate in (
        (explicit or "").strip(),
        os.environ.get("EPHEMEROS_ROOT_UUID", "").strip(),
        (ctx.read_state(_ROOT_UUID_FILE) or "").strip(),
    ):
        if candidate:
            return candidate
    raise EphemerosError(
        f"root UUID is required: pass --root-uuid, set EPHEMEROS_ROOT_UUID, "
        f"or write {ctx.persist_state_dir / _ROOT_UUID_FILE}",
        code="MISSING_ROOT_UUID",
    )


def _auto_reset_enabled(ctx: Context) -> bool:
    return ctx.read_state(_AUTO_RESET_FILE) == "1"


def _account_summary(ctx: Context) -> dict[str, Any]:
    """Identity only - tokens are never read, let alone printed."""

    cfg = load_account_config(ctx.account_path)
    if cfg is None:
        return {"linked": False, "github_username": None, "blueprint_repo": None}
    return {
        "linked": True,
        "github_username": cfg.github_username,
        "blueprint_repo": cfg.blueprint_repo,
    }


def _active_palette(ctx: Context, base: BaseConfig | None = None) -> str:
    """Persisted ``theme_palette`` state, then ``base.yaml``, then the default."""

    return (
        ctx.read_state("theme_palette")
        or (base or ctx.base_or_default()).theme_palette
        or DEFAULT_PALETTE
    )


def _promote_target(ctx: Context, raw: str) -> Path:
    text = str(raw).strip()
    if text in ("base", "base.yaml"):
        return ctx.base_path
    if text.startswith("preset:"):
        return ctx.preset_dir(text[len("preset:") :]) / "preset.yaml"
    directory = ctx.preset_dir(text)
    if not (directory / "preset.yaml").exists():
        raise EphemerosError(
            f"unknown promote target {raw!r} (expected 'base' or 'preset:<name>')",
            code="INVALID_PROMOTE_TARGET",
        )
    return directory / "preset.yaml"


# --------------------------------------------------------------------------
# subcommand handlers
# --------------------------------------------------------------------------


def cmd_status(ctx: Context, args: argparse.Namespace) -> dict[str, Any]:
    status = get_status(ctx.top_mount, ctx.persist_dir, ctx.runner)
    dots = diff_dots(ctx.home_dir, ctx.state_dir)
    base = ctx.base_or_default()
    grub = get_grub_theme_status(persist_dir=ctx.persist_dir, boot_dir=ctx.boot_dir)
    sddm_theme = ctx.read_state("sddm_theme") or base.sddm_theme or "astronaut"
    return {
        "btrfs": status,
        "dots": {
            "active_preset": dots.active_preset,
            "active_variant": dots.active_variant,
            "managed_links": len(dots.active_links),
            "broken_links": dots.broken_links,
            "modified_targets": dots.modified_targets,
        },
        "account": _account_summary(ctx),
        "tutorial": {"disabled": is_tutorial_disabled(ctx.persist_dir)},
        "session": {"active": ctx.read_state("active_session")},
        "themes": {
            "palette": _active_palette(ctx, base),
            "grub": grub,
            "grub_mode": ctx.read_state("grub_theme_mode") or grub.mode or "preset-sync",
            "sddm": {"current": sddm_theme},
            "sddm_theme": sddm_theme,
        },
        "base": {
            "theme_palette": base.theme_palette,
            "default_preset": base.default_preset,
            "bootloader": base.bootloader,
            "grub_theme_mode": base.grub_theme_mode,
            "sddm_theme": base.sddm_theme,
        },
        "blueprint_path": ctx.config_dir,
        "persist_dir": ctx.persist_dir,
        "top_mount": ctx.top_mount,
        "dry_run": ctx.dry_run,
    }


def cmd_diff(ctx: Context, args: argparse.Namespace) -> dict[str, Any]:
    base = ctx.base()
    preset = ctx.preset_config(args.preset)
    return {
        "preset": args.preset,
        "packages": diff_packages(base, preset, ctx.runner),
        "dots": diff_dots(ctx.home_dir, ctx.state_dir),
        "permanent_paths": [binding.target_path for binding in ctx.custom_bindings()],
        "declared_permanent_paths": base.permanent_paths,
    }


def cmd_reset(ctx: Context, args: argparse.Namespace) -> dict[str, Any]:
    target = _normalize_reset_target(args.target)

    if target is None:
        reset_file = schedule_reset("clear", ctx.persist_dir)
        return {
            "target": "keep",
            "mode": "keep",
            "reset_file": reset_file,
            "cleared": not reset_file.exists(),
        }

    reboot_argv = ["systemctl", "kexec" if args.kexec else "reboot"]

    if args.now and (ctx.dry_run or ctx.top_mount.exists()):
        live_root, live_home = reset_live_on_top(
            ctx.top_mount, target, ctx.runner, ctx.persist_dir
        )
        mode = "live"
    elif args.now:
        schedule_reset(target, ctx.persist_dir)
        mode = "reboot"
    else:
        schedule_reset(target, ctx.persist_dir)
        mode = "on-reboot"

    data: dict[str, Any] = {
        "target": target,
        "mode": mode,
        "active_baseline": target if mode == "live" else ctx.read_state("active_baseline"),
    }
    if mode == "live":
        data["live_root"] = live_root
        data["live_home"] = live_home
    else:
        data["reset_file"] = ctx.persist_state_dir / _PENDING_TARGET_FILE
    if mode in ("live", "reboot"):
        data["reboot"] = _result_dict(ctx.runner.run(reboot_argv, check=False))
    return data


def cmd_schedule_reset(ctx: Context, args: argparse.Namespace) -> dict[str, Any]:
    data: dict[str, Any] = {
        "auto_reset": None,
        "scheduled": None,
        "cleared": False,
        "reset_file": None,
    }

    if args.auto is not None:
        enabled = args.auto == "on"
        set_auto_reset(enabled, ctx.persist_dir)
        data["auto_reset"] = enabled

    if args.clear:
        data["reset_file"] = schedule_reset("clear", ctx.persist_dir)
        data["cleared"] = True
    elif args.target is not None:
        target = _normalize_reset_target(args.target)
        if target is None:
            data["reset_file"] = schedule_reset("clear", ctx.persist_dir)
            data["cleared"] = True
        else:
            data["scheduled"] = target
            data["reset_file"] = schedule_reset(target, ctx.persist_dir)
    elif args.if_auto:
        if _auto_reset_enabled(ctx):
            raw = ctx.read_state(_DEFAULT_TARGET_FILE) or "golden"
            target = _normalize_reset_target(raw)
            if target is None:
                data["cleared"] = True
                data["reset_file"] = schedule_reset("clear", ctx.persist_dir)
            else:
                data["scheduled"] = target
                data["reset_file"] = schedule_reset(target, ctx.persist_dir)
        else:
            data["skipped"] = "auto_reset disabled"
    else:
        data["pending"] = ctx.read_state(_PENDING_TARGET_FILE)

    data["auto_reset"] = _auto_reset_enabled(ctx) if data["auto_reset"] is None else data["auto_reset"]
    return data


def cmd_rollback_golden(ctx: Context, args: argparse.Namespace) -> dict[str, Any]:
    rollback_golden(ctx.top_mount, ctx.runner)
    return {"top_mount": ctx.top_mount, "rolled_back": True}


def cmd_bootloader_sync(ctx: Context, args: argparse.Namespace) -> dict[str, Any]:
    root_uuid = _resolve_root_uuid(ctx, args.root_uuid)
    presets = ctx.blueprint_presets()
    auto_reset = _auto_reset_enabled(ctx)
    grub_etc_dir = Path(args.grub_etc_dir) if getattr(args, "grub_etc_dir", None) else None
    written = sync_bootloader_entries(
        args.type,
        ctx.boot_dir,
        root_uuid,
        presets,
        auto_reset=auto_reset,
        runner=ctx.runner,
        grub_etc_dir=grub_etc_dir,
        run_mkconfig=not getattr(args, "no_mkconfig", False),
    )
    return {
        "bootloader": args.type,
        "boot_dir": ctx.boot_dir,
        "root_uuid": root_uuid,
        "presets": presets,
        "auto_reset": auto_reset,
        "entries": written,
    }


def cmd_bootloader_theme(ctx: Context, args: argparse.Namespace) -> dict[str, Any]:
    grub_default = Path(args.grub_default) if getattr(args, "grub_default", None) else None
    result = set_grub_theme_mode(
        args.mode,
        preset=args.preset,
        theme_name=args.theme,
        palette=getattr(args, "palette", None),
        persist_dir=ctx.persist_dir,
        boot_dir=ctx.boot_dir,
        grub_default_path=grub_default,
        runner=ctx.runner,
        run_mkconfig=not args.no_mkconfig,
    )
    return asdict(result)


def cmd_theme_list(ctx: Context, args: argparse.Namespace) -> dict[str, Any]:
    return {"palettes": list_palettes(), "active": _active_palette(ctx)}


def cmd_theme_status(ctx: Context, args: argparse.Namespace) -> dict[str, Any]:
    return {
        "palette": _active_palette(ctx),
        "grub": get_grub_theme_status(persist_dir=ctx.persist_dir, boot_dir=ctx.boot_dir),
    }


def cmd_theme_apply(ctx: Context, args: argparse.Namespace) -> dict[str, Any]:
    return apply_system_palette(
        args.palette,
        persist_dir=ctx.persist_dir,
        config_dir=ctx.config_dir,
        home_dir=ctx.home_dir,
        boot_dir=ctx.boot_dir,
        runner=ctx.runner,
        run_grub=not args.no_grub,
        run_dots=not args.no_dots,
    )


def _theme_dir_kwargs(args: argparse.Namespace) -> dict[str, Path]:
    kwargs: dict[str, Path] = {}
    for name in ("themes_dir", "conf_dir", "fonts_dir"):
        value = getattr(args, name, None)
        if value is not None:
            kwargs[name] = Path(value)
    return kwargs


def cmd_sddm_list(ctx: Context, args: argparse.Namespace) -> dict[str, Any]:
    return {"themes": list_sddm_themes(**_theme_dir_kwargs(args))}


def cmd_sddm_status(ctx: Context, args: argparse.Namespace) -> dict[str, Any]:
    return asdict(get_sddm_status(**_theme_dir_kwargs(args)))


def cmd_sddm_install(ctx: Context, args: argparse.Namespace) -> dict[str, Any]:
    path = install_sddm_theme(
        args.theme,
        runner=ctx.runner,
        offline=args.offline,
        **_theme_dir_kwargs(args),
    )
    return {"theme": args.theme, "path": path, "offline": bool(args.offline)}


def cmd_sddm_switch(ctx: Context, args: argparse.Namespace) -> dict[str, Any]:
    path = switch_sddm_theme(
        args.theme,
        persist_dir=ctx.persist_dir,
        allow_uninstalled=args.allow_uninstalled,
        **_theme_dir_kwargs(args),
    )
    return {
        "theme": args.theme,
        "conf_path": path,
        "state_path": ctx.persist_state_dir / "sddm_theme",
    }


def _session_dir_kwargs(args: argparse.Namespace) -> dict[str, Path]:
    kwargs: dict[str, Path] = {}
    for name in ("wayland_dir", "x11_dir", "sddm_conf_dir"):
        value = getattr(args, name, None)
        if value is not None:
            kwargs[name] = Path(value)
    return kwargs


def cmd_session_list(ctx: Context, args: argparse.Namespace) -> dict[str, Any]:
    sessions = list_sessions(
        ctx.config_dir, ctx.persist_dir, **_session_dir_kwargs(args)
    )
    return {"sessions": sessions}


def cmd_session_switch(ctx: Context, args: argparse.Namespace) -> dict[str, Any]:
    kwargs = _session_dir_kwargs(args)
    if getattr(args, "sddm_state", None) is not None:
        kwargs["sddm_state_path"] = Path(args.sddm_state)
    preset_name, preset_variant = ctx.resolve_preset(args.preset, args.variant)
    result = switch_session(
        args.session_id,
        config_dir=ctx.config_dir,
        persist_dir=ctx.persist_dir,
        home_dir=ctx.home_dir,
        state_dir=ctx.state_dir,
        preset=preset_name,
        variant=preset_variant,
        apply_dotfiles=not args.no_dots,
        reload=not args.no_reload,
        runner=ctx.runner,
        owner_ids=ctx.owner_ids,
        **kwargs,
    )
    return asdict(result)


def cmd_tutorial_status(ctx: Context, args: argparse.Namespace) -> dict[str, Any]:
    return {
        "disabled": is_tutorial_disabled(ctx.persist_dir),
        "state_path": str(tutorial_state_path(ctx.persist_dir)),
    }


def _set_tutorial(ctx: Context, disabled: bool) -> dict[str, Any]:
    path = set_tutorial_disabled(disabled, ctx.persist_dir)
    return {"disabled": is_tutorial_disabled(ctx.persist_dir), "state_path": str(path)}


def cmd_tutorial_enable(ctx: Context, args: argparse.Namespace) -> dict[str, Any]:
    return _set_tutorial(ctx, False)


def cmd_tutorial_disable(ctx: Context, args: argparse.Namespace) -> dict[str, Any]:
    return _set_tutorial(ctx, True)


def cmd_persist_list(ctx: Context, args: argparse.Namespace) -> dict[str, Any]:
    return {
        "username": ctx.username(),
        "persist_dir": ctx.persist_dir,
        "bindings": ctx.all_bindings(),
        "custom_paths": [binding.target_path for binding in ctx.custom_bindings()],
    }


def cmd_persist_add(ctx: Context, args: argparse.Namespace) -> dict[str, Any]:
    binding = add_permanent_path(Path(args.path), ctx.persist_dir, ctx.username())
    return {
        "binding": binding,
        "custom_paths": [b.target_path for b in ctx.custom_bindings()],
    }


def cmd_persist_remove(ctx: Context, args: argparse.Namespace) -> dict[str, Any]:
    removed = remove_permanent_path(Path(args.path), ctx.persist_dir)
    return {
        "path": args.path,
        "removed": removed,
        "custom_paths": [b.target_path for b in ctx.custom_bindings()],
    }


def cmd_persist_prepare(ctx: Context, args: argparse.Namespace) -> dict[str, Any]:
    bindings = list(ctx.all_bindings())
    if args.name:
        wanted = set(args.name)
        bindings = [b for b in bindings if b.name in wanted]
        if not bindings:
            raise EphemerosError(
                f"no persist binding named {sorted(wanted)}", code="BINDING_NOT_FOUND"
            )
    created = prepare_persist_dirs(ctx.persist_dir, bindings, ctx.runner)
    return {"persist_dir": ctx.persist_dir, "bindings": bindings, "created": created}


def cmd_persist_sync(ctx: Context, args: argparse.Namespace) -> dict[str, Any]:
    root_uuid = _resolve_root_uuid(ctx, args.root_uuid)
    username = ctx.username()
    units = generate_systemd_mount_units(
        root_uuid,
        username,
        ctx.persist_dir,
        Path(args.systemd_dir),
        extra_bindings=ctx.custom_bindings(),
    )
    return {
        "root_uuid": root_uuid,
        "username": username,
        "systemd_dir": Path(args.systemd_dir),
        "units": units,
    }


def cmd_dots_apply(ctx: Context, args: argparse.Namespace) -> dict[str, Any]:
    preset_name, preset_variant = ctx.resolve_preset(args.preset, args.variant)
    directory = ctx.preset_dir(preset_name)
    if not directory.is_dir():
        raise ConfigValidationError(f"preset not found: {directory}", code="PRESET_NOT_FOUND")
    result = apply_dots(
        directory,
        ctx.home_dir,
        ctx.state_dir,
        packages=list(args.pkg) or None,
        variant=preset_variant,
        conflict_policy=args.conflict_policy,
        reload_hyprland=not args.no_reload,
        runner=ctx.runner,
        owner_ids=ctx.owner_ids,
    )
    data = asdict(result)
    data["preset_dir"] = directory
    return data


def cmd_dots_reset(ctx: Context, args: argparse.Namespace) -> dict[str, Any]:
    result = reset_dots(
        ctx.home_dir,
        ctx.state_dir,
        restore_backups=not args.no_restore,
        reload_hyprland=not args.no_reload,
        runner=ctx.runner,
        owner_ids=ctx.owner_ids,
    )
    return asdict(result)


def cmd_dots_diff(ctx: Context, args: argparse.Namespace) -> dict[str, Any]:
    return asdict(diff_dots(ctx.home_dir, ctx.state_dir))


def cmd_dots_reload(ctx: Context, args: argparse.Namespace) -> dict[str, Any]:
    return {"reloaded": reload_desktop(ctx.runner)}


def cmd_pkg_diff(ctx: Context, args: argparse.Namespace) -> dict[str, Any]:
    base = ctx.base()
    preset = ctx.preset_config(args.preset)
    return {"preset": args.preset, "packages": diff_packages(base, preset, ctx.runner)}


def cmd_pkg_clean(ctx: Context, args: argparse.Namespace) -> dict[str, Any]:
    base = ctx.base()
    preset = ctx.preset_config(args.preset)
    diff = diff_packages(base, preset, ctx.runner)
    dry = bool(ctx.dry_run or getattr(args, "dry_run", False))
    removed = clean_live_packages(
        diff,
        base.protected_packages,
        ctx.runner,
        include_aur=not args.no_aur,
        include_flatpak=not args.no_flatpak,
        dry_run=dry,
    )
    return {"removed": removed, "dry_run": dry, "diff": diff}


def cmd_pkg_promote(ctx: Context, args: argparse.Namespace) -> dict[str, Any]:
    target = _promote_target(ctx, args.target)
    if not target.exists():
        raise ConfigValidationError(f"config file not found: {target}")
    merged = promote_packages(list(args.packages), args.kind, target)
    return {"kind": args.kind, "target": target, "packages": merged}


def cmd_update_golden(ctx: Context, args: argparse.Namespace) -> dict[str, Any]:
    if args.rollback:
        rollback_golden(ctx.top_mount, ctx.runner)
        return {"action": "rollback", "top_mount": ctx.top_mount, "rolled_back": True}
    result = update_golden_offline(
        ctx.top_mount,
        ctx.boot_dir,
        ctx.runner,
        lock_file=Path(args.lock_file),
        persist_dir=ctx.persist_dir,
    )
    return {"action": "update", "result": result}


def cmd_blueprint_status(ctx: Context, args: argparse.Namespace) -> dict[str, Any]:
    directory = ctx.config_dir
    projects = (
        load_projects_config(ctx.projects_path) if ctx.projects_path.exists() else ProjectsConfig()
    )
    data: dict[str, Any] = {
        "blueprint_path": directory,
        "is_git": (directory / ".git").exists(),
        "has_base_config": ctx.base_path.exists(),
        "default_preset": ctx.base_or_default().default_preset,
        "presets": ctx.blueprint_presets(),
        "projects": projects.projects,
        "account": _account_summary(ctx),
    }
    if data["is_git"]:
        data["git"] = get_repo_status(directory, ctx.runner)
    return data


def cmd_blueprint_pull(ctx: Context, args: argparse.Namespace) -> dict[str, Any]:
    result = pull_blueprint(ctx.config_dir, args.repo, ctx.runner)
    return {
        "blueprint_path": ctx.config_dir,
        "repo_url": args.repo,
        "result": _result_dict(result),
    }


def cmd_blueprint_push(ctx: Context, args: argparse.Namespace) -> dict[str, Any]:
    message = args.message or "blueprint: update"
    result = push_blueprint(ctx.config_dir, message, ctx.runner)
    return {"blueprint_path": ctx.config_dir, "message": message, "result": _result_dict(result)}


def cmd_github_repos(ctx: Context, args: argparse.Namespace) -> dict[str, Any]:
    repos = list_repos(
        Path(args.projects_dir),
        Path(args.scratch_dir),
        ctx.runner,
        include_counts=args.counts,
        limit=args.limit,
    )
    return {
        "repos": repos,
        "projects_dir": Path(args.projects_dir),
        "scratch_dir": Path(args.scratch_dir),
        "counts": bool(args.counts),
        "limit": args.limit,
    }


def cmd_github_status(ctx: Context, args: argparse.Namespace) -> dict[str, Any]:
    path = Path(args.path)
    return {"path": path, "repo": get_repo_status(path, ctx.runner)}


def cmd_github_clone(ctx: Context, args: argparse.Namespace) -> dict[str, Any]:
    permanent = not args.scratch
    path = clone_repo(
        args.repo,
        permanent=permanent,
        projects_dir=Path(args.projects_dir),
        scratch_dir=Path(args.scratch_dir),
        runner=ctx.runner,
    )
    return {"repo": args.repo, "permanent": permanent, "path": path}


def cmd_link_account(ctx: Context, args: argparse.Namespace) -> dict[str, Any]:
    path = ctx.account_path
    if args.show:
        return {"path": path, "account": _account_summary(ctx)}
    if args.unlink:
        return {"path": path, "unlinked": unlink_account(ctx.persist_dir)}

    required = {
        "--username": args.username,
        "--name": args.name,
        "--email": args.email,
        "--repo": args.repo,
    }
    missing = [flag for flag, value in required.items() if not value]
    if missing:
        raise EphemerosError(
            f"link-account requires {', '.join(missing)} (or use --show/--unlink)",
            code=_MISSING_CODE,
        )

    cfg = link_account(
        str(args.username),
        str(args.name),
        str(args.email),
        str(args.repo),
        ctx.runner,
        persist_dir=ctx.persist_dir,
        verify_gh=not args.no_verify,
    )
    return {
        "linked": True,
        "path": path,
        "account": {
            "github_username": cfg.github_username,
            "blueprint_repo": cfg.blueprint_repo,
        },
        "auth_mode": cfg.auth_mode,
    }


# --------------------------------------------------------------------------
# parser
# --------------------------------------------------------------------------


class _Parser(argparse.ArgumentParser):
    """Parser that reports argument errors as :class:`CliArgumentError`."""

    def error(self, message: str) -> NoReturn:  # type: ignore[override]
        self.print_usage(sys.stderr)
        print(f"{self.prog}: error: {message}", file=sys.stderr)
        raise CliArgumentError(message, prog=self.prog)


def _global_flags() -> argparse.ArgumentParser:
    flags = _Parser(add_help=False)
    add = flags.add_argument
    add(
        "--json",
        action="store_true",
        default=argparse.SUPPRESS,
        help="emit exactly one JSON envelope on stdout",
    )
    add(
        "--dry-run",
        action="store_true",
        default=argparse.SUPPRESS,
        help="record commands instead of executing them",
    )
    add(
        "--config-dir",
        type=Path,
        default=argparse.SUPPRESS,
        help=f"blueprint directory (default: {DEFAULT_BLUEPRINT_DIR})",
    )
    add(
        "--persist-dir",
        type=Path,
        default=argparse.SUPPRESS,
        help=f"persistence mount (default: {DEFAULT_PERSIST_MOUNT})",
    )
    add(
        "--top-mount",
        type=Path,
        default=argparse.SUPPRESS,
        help=f"btrfs top subvolume mount point (default: {DEFAULT_TOP_MOUNT})",
    )
    add(
        "--boot-dir",
        type=Path,
        default=argparse.SUPPRESS,
        help=f"boot directory / ESP (default: {DEFAULT_BOOT_DIR})",
    )
    add(
        "--home-dir",
        "--home",
        dest="home_dir",
        type=Path,
        default=argparse.SUPPRESS,
        help="home directory dotfiles are linked into (default: invoking user's $HOME)",
    )
    add(
        "--state-dir",
        type=Path,
        default=argparse.SUPPRESS,
        help="dotfile state directory (default: ~/.local/state/ephemeros)",
    )
    return flags


def _leaf(
    sub: Any,
    name: str,
    parents: Sequence[argparse.ArgumentParser],
    command: str,
    handler: Callable[[Context, argparse.Namespace], dict[str, Any]],
    **kwargs: Any,
) -> argparse.ArgumentParser:
    parser = sub.add_parser(name, parents=parents, **kwargs)
    parser.set_defaults(command=command, handler=handler)
    return parser


def build_parser() -> argparse.ArgumentParser:
    """Assemble the whole ``ephemeros-ctl`` parser tree."""

    globals_ = _global_flags()
    parents = [globals_]

    parser = _Parser(
        prog=CLI_PROG,
        description="Ephemeral Arch workstations, persistent state.",
        parents=parents,
    )
    parser.add_argument(
        "--version",
        action="version",
        version=f"%(prog)s {__version__}",
    )
    top = parser.add_subparsers(dest="_group", metavar="COMMAND", required=True)

    _leaf(top, "status", parents, "status", cmd_status, help="volume, dotfile and account state")
    diff = _leaf(top, "diff", parents, "diff", cmd_diff, help="package/dotfile/persist drift")
    diff.add_argument("--preset", help="preset name to diff against")

    reset = _leaf(
        top,
        "reset",
        parents,
        "reset",
        cmd_reset,
        help=f"reset the live system ({', '.join(RESET_TARGETS)})",
    )
    reset.add_argument("target", help="golden | plain | preset:<name> | keep")
    when = reset.add_mutually_exclusive_group()
    when.add_argument("--now", action="store_true", help="reset immediately and reboot")
    when.add_argument("--on-reboot", action="store_true", help="schedule the reset (default)")
    reset.add_argument("--kexec", action="store_true", help="use systemctl kexec with --now")

    scheduled = _leaf(
        top,
        "schedule-reset",
        parents,
        "schedule-reset",
        cmd_schedule_reset,
        help="write or clear the boot-time reset handshake",
    )
    scheduled.add_argument("target", nargs="?", help="golden | plain | preset:<name> | keep")
    scheduled.add_argument("--clear", action="store_true", help="remove any scheduled reset")
    scheduled.add_argument("--auto", choices=("on", "off"), help="reset on every boot")
    scheduled.add_argument(
        "--if-auto",
        action="store_true",
        help="schedule the default target only when auto-reset is on",
    )

    _leaf(
        top,
        "rollback-golden",
        parents,
        "rollback-golden",
        cmd_rollback_golden,
        help="restore the previous golden root/home pair",
    )

    boot = _leaf(top, "bootloader", parents, "bootloader", cmd_bootloader_sync, help="boot entries")
    boot_sub = boot.add_subparsers(dest="_action", metavar="ACTION", required=True)
    boot_sync = _leaf(
        boot_sub, "sync", parents, "bootloader sync", cmd_bootloader_sync, help="regenerate entries"
    )
    boot_sync.add_argument("--type", choices=BOOTLOADER_TYPES, default="auto")
    boot_sync.add_argument("--root-uuid", help="root filesystem UUID")
    boot_sync.add_argument(
        "--grub-etc-dir",
        type=Path,
        default=None,
        help="directory for the grub.d 42_ephemeros snippet (default: /etc/grub.d for /boot)",
    )
    boot_sync.add_argument(
        "--no-mkconfig", action="store_true", help="skip running grub-mkconfig"
    )
    boot_theme = _leaf(
        boot_sub,
        "theme",
        parents,
        "bootloader theme",
        cmd_bootloader_theme,
        help="render and persist the GRUB gfxmenu theme",
    )
    boot_theme.add_argument("--mode", choices=GRUB_THEME_MODES, required=True)
    boot_theme.add_argument("--preset", help="preset palette to sync in preset-sync mode")
    boot_theme.add_argument("--theme", help="explicit palette name (wins over --preset)")
    boot_theme.add_argument(
        "--palette",
        help="explicit colour palette id (nordic-frost, editorial-light, ...)",
    )
    boot_theme.add_argument(
        "--grub-default", type=Path, default=None, help="sysconfig file to update GRUB_THEME in"
    )
    boot_theme.add_argument(
        "--no-mkconfig", action="store_true", help="skip running grub-mkconfig"
    )

    theme = _leaf(
        top,
        "theme",
        parents,
        "theme list",
        cmd_theme_list,
        help="the four Ephemeros colour palettes",
    )
    theme_sub = theme.add_subparsers(dest="_action", metavar="ACTION", required=True)
    _leaf(theme_sub, "list", parents, "theme list", cmd_theme_list, help="list palettes")
    _leaf(
        theme_sub,
        "status",
        parents,
        "theme status",
        cmd_theme_status,
        help="active palette and GRUB theme state",
    )
    theme_apply = _leaf(
        theme_sub,
        "apply",
        parents,
        "theme apply",
        cmd_theme_apply,
        help="re-theme GRUB, GTK/KDE and dots with one palette",
    )
    theme_apply.add_argument("palette", help="palette id from `theme list`")
    theme_apply.add_argument("--no-grub", action="store_true", help="skip the GRUB asset refresh")
    theme_apply.add_argument("--no-dots", action="store_true", help="skip ephemeros-dotsctl")

    persist = _leaf(top, "persist", parents, "persist", cmd_persist_list, help="persistent state")
    persist_sub = persist.add_subparsers(dest="_action", metavar="ACTION", required=True)
    _leaf(persist_sub, "list", parents, "persist list", cmd_persist_list, help="show bindings")
    add_path = _leaf(
        persist_sub, "add", parents, "persist add", cmd_persist_add, help="persist a path"
    )
    add_path.add_argument("path", help="absolute path to bind into @persist")
    remove_path = _leaf(
        persist_sub, "remove", parents, "persist remove", cmd_persist_remove, help="un-persist path"
    )
    remove_path.add_argument("path", help="previously registered path")
    prepare = _leaf(
        persist_sub,
        "prepare",
        parents,
        "persist prepare",
        cmd_persist_prepare,
        help="create and seed persist directories",
    )
    prepare.add_argument("--name", action="append", default=[], metavar="BINDING")
    sync = _leaf(
        persist_sub,
        "sync",
        parents,
        "persist sync",
        cmd_persist_sync,
        help="write systemd mount units for the bindings",
    )
    sync.add_argument("--root-uuid", help="root filesystem UUID")
    sync.add_argument(
        "--systemd-dir", default=DEFAULT_SYSTEMD_DIR, help="directory to write .mount units into"
    )

    dots = _leaf(top, "dots", parents, "dots", cmd_dots_diff, help="dotfile presets")
    dots_sub = dots.add_subparsers(dest="_action", metavar="ACTION", required=True)
    apply = _leaf(dots_sub, "apply", parents, "dots apply", cmd_dots_apply, help="stow a preset")
    apply.add_argument("--preset", required=True)
    apply.add_argument("--pkg", action="append", default=[], metavar="PACKAGE")
    apply.add_argument(
        "--variant", help="shell variant from preset.yaml (selects its dot_packages)"
    )
    apply.add_argument(
        "--conflict-policy", choices=("backup", "fail", "overwrite"), default="backup"
    )
    apply.add_argument("--no-reload", action="store_true", help="skip the desktop reload")
    dots_reset = _leaf(
        dots_sub, "reset", parents, "dots reset", cmd_dots_reset, help="undo managed links"
    )
    dots_reset.add_argument("--no-restore", action="store_true", help="keep backups moved aside")
    dots_reset.add_argument("--no-reload", action="store_true")
    _leaf(dots_sub, "diff", parents, "dots diff", cmd_dots_diff, help="report dotfile drift")
    _leaf(
        dots_sub, "reload", parents, "dots reload", cmd_dots_reload, help="reload the running desktop"
    )

    sddm = _leaf(top, "sddm", parents, "sddm", cmd_sddm_list, help="SDDM greeter themes")
    sddm_sub = sddm.add_subparsers(dest="_action", metavar="ACTION", required=True)
    sddm_list = _leaf(
        sddm_sub, "list", parents, "sddm list", cmd_sddm_list, help="known/installed themes"
    )
    sddm_list.add_argument("--themes-dir", type=Path, default=None)
    sddm_list.add_argument("--conf-dir", type=Path, default=None)
    sddm_status = _leaf(
        sddm_sub, "status", parents, "sddm status", cmd_sddm_status, help="current greeter theme"
    )
    sddm_status.add_argument("--themes-dir", type=Path, default=None)
    sddm_status.add_argument("--conf-dir", type=Path, default=None)
    sddm_install = _leaf(
        sddm_sub,
        "install",
        parents,
        "sddm install",
        cmd_sddm_install,
        help="clone (or placeholder) a theme",
    )
    sddm_install.add_argument("theme", choices=SDDM_THEME_CHOICES)
    sddm_install.add_argument("--themes-dir", type=Path, default=None)
    sddm_install.add_argument("--fonts-dir", type=Path, default=None)
    sddm_install.add_argument(
        "--offline", action="store_true", help="write a placeholder instead of cloning"
    )
    sddm_switch = _leaf(
        sddm_sub, "switch", parents, "sddm switch", cmd_sddm_switch, help="activate a theme"
    )
    sddm_switch.add_argument("theme", choices=SDDM_THEME_CHOICES)
    sddm_switch.add_argument("--themes-dir", type=Path, default=None)
    sddm_switch.add_argument("--conf-dir", type=Path, default=None)
    sddm_switch.add_argument(
        "--allow-uninstalled", action="store_true", help="skip the installed-directory check"
    )

    session = _leaf(top, "session", parents, "session", cmd_session_list, help="desktop sessions")
    session_sub = session.add_subparsers(dest="_action", metavar="ACTION", required=True)
    session_list = _leaf(
        session_sub, "list", parents, "session list", cmd_session_list, help="discover sessions"
    )
    session_list.add_argument("--wayland-dir", type=Path, default=None)
    session_list.add_argument("--x11-dir", type=Path, default=None)
    session_switch = _leaf(
        session_sub,
        "switch",
        parents,
        "session switch",
        cmd_session_switch,
        help="activate a session and re-stow its dots",
    )
    session_switch.add_argument("session_id", help="session id (the .desktop stem or preset name)")
    session_switch.add_argument("--preset", help="preset whose dots to apply")
    session_switch.add_argument("--variant", help="shell variant of that preset")
    session_switch.add_argument(
        "--no-dots", action="store_true", help="journal the session without re-stowing"
    )
    session_switch.add_argument("--no-reload", action="store_true", help="skip the desktop reload")
    session_switch.add_argument(
        "--sddm-state", type=Path, default=None, help="SDDM state.conf to mirror the choice into"
    )
    session_switch.add_argument("--sddm-conf-dir", type=Path, default=None)
    session_switch.add_argument("--wayland-dir", type=Path, default=None)
    session_switch.add_argument("--x11-dir", type=Path, default=None)

    tutorial = _leaf(
        top, "tutorial", parents, "tutorial", cmd_tutorial_status, help="first-boot tutorial"
    )
    tutorial_sub = tutorial.add_subparsers(dest="_action", metavar="ACTION", required=True)
    _leaf(
        tutorial_sub,
        "status",
        parents,
        "tutorial status",
        cmd_tutorial_status,
        help="report whether the tutorial is disabled",
    )
    _leaf(
        tutorial_sub,
        "enable",
        parents,
        "tutorial enable",
        cmd_tutorial_enable,
        help="show the tutorial again",
    )
    _leaf(
        tutorial_sub,
        "disable",
        parents,
        "tutorial disable",
        cmd_tutorial_disable,
        help="suppress the tutorial",
    )

    pkg = _leaf(top, "pkg", parents, "pkg", cmd_pkg_diff, help="package state")
    pkg_sub = pkg.add_subparsers(dest="_action", metavar="ACTION", required=True)
    pkg_diff = _leaf(pkg_sub, "diff", parents, "pkg diff", cmd_pkg_diff, help="declared vs installed")
    pkg_diff.add_argument("--preset")
    pkg_clean = _leaf(
        pkg_sub, "clean", parents, "pkg clean", cmd_pkg_clean, help="remove live extras"
    )
    pkg_clean.add_argument("--preset")
    pkg_clean.add_argument("--no-aur", action="store_true")
    pkg_clean.add_argument("--no-flatpak", action="store_true")
    promote = _leaf(
        pkg_sub,
        "promote",
        parents,
        "pkg promote",
        cmd_pkg_promote,
        help="record live packages in the blueprint",
    )
    promote.add_argument("packages", nargs="+", metavar="PKG")
    promote.add_argument("--kind", choices=PACKAGE_KIND_CHOICES, required=True)
    promote.add_argument("--target", required=True, help="base | preset:<name>")

    update = _leaf(
        top,
        "update-golden",
        parents,
        "update-golden",
        cmd_update_golden,
        help="offline pacman update of @golden-root",
    )
    update.add_argument("--rollback", action="store_true", help="rotate back the previous golden")
    update.add_argument(
        "--lock-file", default="/run/ephemeros-updater.lock", help="updater flock path"
    )

    blueprint = _leaf(top, "blueprint", parents, "blueprint", cmd_blueprint_status, help="blueprint repo")
    blueprint_sub = blueprint.add_subparsers(dest="_action", metavar="ACTION", required=True)
    _leaf(
        blueprint_sub, "status", parents, "blueprint status", cmd_blueprint_status, help="repo summary"
    )
    pull = _leaf(blueprint_sub, "pull", parents, "blueprint pull", cmd_blueprint_pull, help="clone/update")
    pull.add_argument("--repo", help="git URL to clone when the blueprint is missing")
    push = _leaf(blueprint_sub, "push", parents, "blueprint push", cmd_blueprint_push, help="commit+push")
    push.add_argument("-m", "--message", help="commit message")

    github = _leaf(top, "github", parents, "github", cmd_github_repos, help="GitHub projects")
    github_sub = github.add_subparsers(dest="_action", metavar="ACTION", required=True)
    repos = _leaf(
        github_sub, "repos", parents, "github repos", cmd_github_repos, help="list remote repos"
    )
    repos.add_argument("--counts", action="store_true", help="also query open PR/issue counts")
    repos.add_argument("--limit", type=int, default=50)
    _add_location_flags(repos)
    gh_status = _leaf(
        github_sub, "status", parents, "github status", cmd_github_status, help="branch/dirty state"
    )
    gh_status.add_argument("path", help="local checkout")
    clone = _leaf(
        github_sub, "clone", parents, "github clone", cmd_github_clone, help="clone a repo"
    )
    clone.add_argument("repo", help="owner/repo")
    where = clone.add_mutually_exclusive_group(required=True)
    where.add_argument("--permanent", action="store_true", help="clone into the persist projects tree")
    where.add_argument("--scratch", action="store_true", help="clone into the scratch tree")
    _add_location_flags(clone)

    link = _leaf(
        top,
        "link-account",
        parents,
        "link-account",
        cmd_link_account,
        help="bind a GitHub identity to this machine",
    )
    link.add_argument("--username", help="GitHub login")
    link.add_argument("--name", help="git user.name")
    link.add_argument("--email", help="git user.email")
    link.add_argument("--repo", help="blueprint repository (owner/repo or URL)")
    link.add_argument("--show", action="store_true", help="print the linked identity")
    link.add_argument("--unlink", action="store_true", help="remove the stored account file")
    link.add_argument("--no-verify", action="store_true", help="skip 'gh auth status'")

    return parser


def _add_location_flags(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--projects-dir",
        type=Path,
        default=None,
        help="persistent project checkouts (default: <persist-dir>/projects)",
    )
    parser.add_argument(
        "--scratch-dir",
        type=Path,
        default=None,
        help="ephemeral checkouts (default: <persist-dir>/scratch)",
    )


def _resolve_locations(ctx: Context, args: argparse.Namespace) -> None:
    if getattr(args, "projects_dir", None) is None:
        args.projects_dir = ctx.projects_dir
    if getattr(args, "scratch_dir", None) is None:
        args.scratch_dir = ctx.scratch_dir


# --------------------------------------------------------------------------
# output
# --------------------------------------------------------------------------


def _write_line(stream: Any, payload: Mapping[str, Any]) -> None:
    stream.write(json.dumps(jsonable(dict(payload)), ensure_ascii=False) + "\n")


def _format_value(value: Any) -> str:
    if isinstance(value, (list, tuple)):
        if not value:
            return "  (none)"
        return "\n".join(
            f"  - {jsonable(item) if not isinstance(item, (dict, list, tuple)) else json.dumps(jsonable(item), ensure_ascii=False)}"
            for item in value
        )
    if isinstance(value, dict):
        return "  " + json.dumps(jsonable(value), ensure_ascii=False)
    return str(jsonable(value))


def _print_human(command: str, data: Mapping[str, Any]) -> None:
    print(f"[{command or CLI_PROG}]")
    for key, value in data.items():
        rendered = _format_value(value)
        if "\n" in rendered:
            print(f"{key}:")
            print(rendered)
        else:
            print(f"{key}: {rendered}")


def _succeeded(command: str, data: Mapping[str, Any], ctx: Context) -> int:
    if ctx.json_out:
        _write_line(sys.stdout, {"ok": True, "command": command, "data": data})
    else:
        _print_human(command, data)
    return 0


def _failed(
    command: str,
    error: BaseException,
    json_out: bool,
    *,
    code: str | None = None,
    exit_code: int = 1,
) -> int:
    resolved = code or getattr(error, "code", _UNEXPECTED_CODE)
    message = str(error) or error.__class__.__name__
    if json_out:
        _write_line(
            sys.stdout,
            {"ok": False, "command": command, "error": message, "code": resolved},
        )
    else:
        print(f"error[{resolved}]: {message}", file=sys.stderr)
    return exit_code


def _wants_json(argv: Sequence[str]) -> bool:
    return any(token == "--json" or token.startswith("--json=") for token in argv)


# --------------------------------------------------------------------------
# entrypoint
# --------------------------------------------------------------------------


def main(argv: Sequence[str] | None = None) -> int:
    raw = list(sys.argv[1:] if argv is None else [str(part) for part in argv])
    parser = build_parser()

    try:
        ns = parser.parse_args(raw)
    except CliArgumentError as exc:
        return _failed(exc.command, exc, _wants_json(raw), code=exc.code, exit_code=2)
    except SystemExit:
        raise

    ctx = Context.from_namespace(ns)
    command = str(getattr(ns, "command", getattr(ns, "_group", "")) or "")
    handler: Callable[[Context, argparse.Namespace], dict[str, Any]] = ns.handler
    _resolve_locations(ctx, ns)

    try:
        data = handler(ctx, ns)
    except EphemerosError as exc:
        return _failed(command, exc, ctx.json_out, code=exc.code)
    except PermissionError as exc:
        return _failed(
            command,
            EphemerosError(
                f"permission denied running {CLI_PROG} {command}: {exc}",
                code="PERMISSION_DENIED",
            ),
            ctx.json_out,
            code="PERMISSION_DENIED",
        )
    except Exception as exc:  # noqa: BLE001 - the envelope must stay valid JSON
        return _failed(command, exc, ctx.json_out, code=_UNEXPECTED_CODE)

    return _succeeded(command, data if isinstance(data, Mapping) else {"value": data}, ctx)


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())

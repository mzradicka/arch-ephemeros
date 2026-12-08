# Task T38-core: Fix Control Center CLI Commands, Permissions & Dotfile Swapping (Closes #38)

Working directory: `/home/linear/Documents/AntigravityWorkspace/arch-ephemeros`

## Scope & Owned Files
Edit ONLY these files:
- `src/ephemeros/packages.py`
- `src/ephemeros/config.py`
- `src/ephemeros/dotfiles.py`
- `src/ephemeros/sessions.py`
- `src/ephemeros/btrfs.py`
- `src/ephemeros/cli.py`
- `tests/test_packages.py`
- `tests/test_config.py`
- `tests/test_dotfiles.py`
- `tests/test_sessions.py`
- `tests/test_btrfs.py`

Read only the lines/functions you need in those files before editing. Keep existing tests and public signatures compatible!

## Exact Requirements
1. **`src/ephemeros/packages.py`:**
   In `get_installed_pacman(runner)`:
   - Run `pacman -Qqe` with `check=True`.
   - Run `pacman -Qqm` with `check=False`:
     - If `returncode == 0`: parse stdout with `_names`.
     - If `returncode == 1` and `not (res.stderr or "").strip()` and `not (res.stdout or "").strip()`: treat `foreign = set()` cleanly (this fixes `ephemeros-ctl diff` crashing when zero AUR/foreign packages are installed!).
     - Otherwise raise `CommandError(res)` (preserve exact error class used in `runner.py` / `packages.py`—check how `runner.py` raises on non-zero!).

2. **`src/ephemeros/config.py`:**
   - Add constants:
     - `DEFAULT_ETC_BLUEPRINT_DIR = Path("/etc/ephemeros/blueprint")`
     - `THEME_PALETTE_IDS: tuple[str, ...] = ("editorial-light", "nordic-frost", "terracotta-warm", "midnight-indigo")`
     - `DEFAULT_THEME_PALETTE = "nordic-frost"`
   - Add `theme_palette: str = DEFAULT_THEME_PALETTE` field to `BaseConfig` (parsed cleanly from `base.yaml` when present, serialized in `save_base_config`, defaulting to `DEFAULT_THEME_PALETTE` when absent so old `base.yaml` files keep loading without error). Validate if present? If unknown palette string in `base.yaml` raise `ConfigValidationError`.
   - Add helpers:
     - `resolve_blueprint_dir(explicit: Path | None = None, persist_dir: Path = DEFAULT_PERSIST_MOUNT) -> Path`:
       - If `explicit is not None`: return `Path(explicit)`.
       - Else if `(Path(persist_dir) / "blueprint" / "base.yaml").is_file()` or `(Path(persist_dir) / "blueprint").is_dir()`: return `Path(persist_dir) / "blueprint"`.
       - Else if `(DEFAULT_ETC_BLUEPRINT_DIR / "base.yaml").is_file()` or `DEFAULT_ETC_BLUEPRINT_DIR.is_dir()`: return `DEFAULT_ETC_BLUEPRINT_DIR`.
       - Else return `Path(persist_dir) / "blueprint"`.
     - `resolve_invoking_user(explicit_home: Path | None = None, *, base_username: str | None = None) -> tuple[Path, str | None, tuple[int, int] | None]`:
       - Resolves `(home_dir, username, owner_ids)`.
       - When `explicit_home` is given: expand user (`Path(explicit_home).expanduser()`), and if `os.geteuid() == 0` look up matching non-root `pwd` entry by `pw_dir` or `/home/<name>` (swallowing `KeyError`/errors so fake `/tmp/...` test paths simply get `owner_ids=None`).
       - When `explicit_home` is `None`:
         - If `os.geteuid() == 0`: check env `PKEXEC_UID`, then `SUDO_UID`, then `SUDO_USER` (skipping uid 0 / `"root"`) via `pwd`; if still unresolved and `base_username`: check `pwd.getpwnam(base_username)` only if `Path(pw.pw_dir).is_dir()`.
         - Else return `(Path.home(), os.environ.get("USER"), None)`.
     - `resolve_dots_state_dir(home_dir: Path, persist_dir: Path = DEFAULT_PERSIST_MOUNT, *, env: Mapping[str, str] | None = None) -> Path`:
       - Inspect `persist_dots = Path(persist_dir) / "state" / "dots"`: use it only if writable by current effective user (`probe = persist_dots if persist_dots.exists() else Path(persist_dir) / "state"`; `os.access(probe, os.W_OK | os.X_OK)` or `(os.geteuid() == 0 and (Path(persist_dir) / "state").is_dir())`).
       - Else fallback to `Path(env_map["XDG_STATE_HOME"]) / "ephemeros"` if `os.geteuid() != 0` and `XDG_STATE_HOME` is an absolute path, else `Path(home_dir) / ".local" / "state" / "ephemeros"`.

3. **`src/ephemeros/btrfs.py`:**
   - Add `ensure_persist_shared_permissions(persist_dir: Path, username: str = "") -> list[Path]`:
     - Ensures `<persist_dir>/state`, `<persist_dir>/state/dots`, and `<persist_dir>/blueprint` (if present) are group `wheel` (via `grp.getgrnam("wheel").gr_gid`, ignore if missing in tests) with directory mode `0o2775` and `g+rwX` on files inside `blueprint` and `state/dots`, while NEVER changing permissions on `<persist_dir>/.state/account.yaml` (must stay `0o600`!).
     - Call `ensure_persist_shared_permissions` inside `prepare_persist_dirs` when `os.geteuid() == 0` (swallowing `PermissionError` in non-root/mocked test dirs cleanly or checking writability).

4. **`src/ephemeros/dotfiles.py`:**
   - Accept optional `owner_ids: tuple[int, int] | None = None` on `apply_dots` and `reset_dots`.
   - When `owner_ids` is set and `os.geteuid() == 0`, apply `os.lchown` to created parent dirs under `home_dir` / `state_dir`, created symlinks, backup dirs/files, and `active-dots.json`.
   - When planning/applying symlinks, if an ancestor directory under `home_dir` (e.g. `~/.config/hypr`) is itself a symlink, treat it cleanly as a conflict (`"foreign_symlink"` if unmanaged, or replace if managed in `state.links`) obeying `conflict_policy` (`"backup"`, `"overwrite"`, `"fail"`).
   - In `_resolve_variant_packages`: if `variant is None` and `packages is None` and `cfg.dot_packages` is empty while `cfg.shell_variants` is non-empty, pick the variant matching `cfg.default_session` (if any) or the first sorted variant key instead of failing/applying nothing.
   - In `reload_desktop`: when `command_env is None` and `os.geteuid() == 0` and `PKEXEC_UID` is set and `HYPRLAND_INSTANCE_SIGNATURE` / `NIRI_SOCKET` are absent from `os.environ`, probe `/run/user/<pkexec_uid>/` (`hypr/*` for newest socket dir -> `HYPRLAND_INSTANCE_SIGNATURE`, `niri.wayland-*.sock` -> `NIRI_SOCKET`, `XDG_RUNTIME_DIR=/run/user/<pkexec_uid>`) so reloading from `pkexec` / Control Center works.

5. **`src/ephemeros/sessions.py`:**
   - Accept optional `owner_ids: tuple[int, int] | None = None` on `switch_session` and forward to `apply_dots`.
   - Ensure switching between presets/variants resolves preset + variant cleanly even when `preset == "focus-niri"` and `presets/focus-niri` is integrated under `presets/work` (`variant="focus-niri"`).

6. **`src/ephemeros/cli.py`:**
   - Accept `--home` alias for `--home-dir` (`dest="home_dir"`) in `_global_flags()`.
   - When `home_dir` is omitted, resolve via `resolve_invoking_user(base_username=...)` so `pkexec ephemeros-ctl session switch ...` writes dotfiles into `/home/<user>` rather than `/root`! Pass `owner_ids` to `apply_dots`, `reset_dots`, and `switch_session`.
   - Resolve `config_dir` via `resolve_blueprint_dir(...)` and dotfile `state_dir` via `resolve_dots_state_dir(...)`.
   - Also check `Context` preset resolution: if `preset == "focus-niri"` and `presets/focus-niri` doesn't exist while `presets/work/preset.yaml` exists, map cleanly to `("work", variant or "focus-niri")`.
   - Catch `PermissionError` in CLI command dispatch and map to `EphemerosError(..., code="PERMISSION_DENIED")` with clear message.
   - Note: leave `theme` subcommands for `T40-wire` (except `cli.py` permission/home/state/focus-niri fixes needed here). Remember to check `tests/test_cli.py` stays green or wait — `T40-wire` owns `tests/test_cli.py`, so test all new `cli` behaviors via `tests/test_dotfiles.py`, `tests/test_sessions.py`, `tests/test_config.py`, `tests/test_packages.py`, `tests/test_btrfs.py`, OR run existing `tests.test_cli` as an extra sanity check to ensure nothing regressed!

## Verification & Commit
Run exact gate:
```bash
cd /home/linear/Documents/AntigravityWorkspace/arch-ephemeros
python3 -m compileall -q src/ephemeros tests
QT_QPA_PLATFORM=offscreen PYTHONPATH=src python3 -m unittest \
  tests.test_packages tests.test_config tests.test_dotfiles tests.test_sessions tests.test_btrfs tests.test_cli -v
```
When all tests pass, stage ONLY your owned files and commit:
`fix(core): fix pacman -Qqm, pkexec user/home resolution, and dotfile permissions (Closes #38)`

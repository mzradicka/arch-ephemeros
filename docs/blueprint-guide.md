# Blueprint guide

A **blueprint** is the git repository that describes an arch-ephemeros machine:
packages, presets, dotfile packages, persistent paths and persistent checkouts.
The running host is disposable; the blueprint is the thing you keep, review and
diff. It lives at `/persist/blueprint/` (override with `--config-dir`).

The bundled [`blueprint-template/`](../blueprint-template/README.md) is a
secret-free starting point with two working presets.

---

## 1. File layout

```text
<persist>/blueprint/
├── base.yaml                  # BaseConfig — machine defaults
├── projects.yaml              # ProjectsConfig — persistent checkouts
├── presets/
│   ├── plain-hyprland/
│   │   ├── preset.yaml        # PresetConfig
│   │   └── dots/
│   │       ├── hypr/.config/hypr/hyprland.conf
│   │       ├── waybar/.config/waybar/{config.jsonc,style.css}
│   │       └── kitty/.config/kitty/kitty.conf
│   └── dev-work/
│       ├── preset.yaml
│       └── dots/{hypr,waybar,kitty,git}/...
├── local/                     # machine-specific overrides (git-ignored)
└── secrets/                   # never committed (git-ignored)
```

Each directory under `dots/` is a Stow-style dot package whose contents mirror
`$HOME`: `dots/kitty/.config/kitty/kitty.conf` installs to
`~/.config/kitty/kitty.conf` and is selected by `dot_packages: [kitty]`.

---

## 2. `base.yaml`

Parsed into `BaseConfig` (`src/ephemeros/config.py`). Unknown keys are ignored,
missing keys take the documented default.

| Key | Type | Default | Used by |
| --- | --- | --- | --- |
| `version` | int | `1` | schema guard |
| `username` | str | `arch` | `bootstrap.sh --user`, persist bindings, dotfile home |
| `hostname` | str | `ephemeros` | `bootstrap.sh --hostname` |
| `bootloader` | `systemd-boot` \| `limine` | `systemd-boot` | `bootloader sync`, `bootstrap.sh --bootloader` |
| `auto_reset` | bool | `false` | seeds `@persist/.state/auto_reset` with `--auto-reset` |
| `default_preset` | preset name | `plain-hyprland` | must name a directory under `presets/` |
| `packages.pacman` | list[str] | `[]` | pacstrap set + `pkg diff` / `pkg clean` |
| `packages.aur` | list[str] | `[]` | diffed against pacman's foreign set (`pacman -Qqm`) |
| `packages.flatpak` | list[str] | `[]` | diffed against `flatpak list --app` |
| `protected_packages` | list[str] | `[]` | never removed by `pkg clean` (the template lists them) |
| `permanent_paths` | list[str] | `[]` | extra bind targets, merged into the registry |

The bundled template declares a genuinely minimal system: `base`, `linux`,
`linux-firmware`, `btrfs-progs`, `mkinitcpio`, `systemd`, `networkmanager`,
`sudo`, `polkit`, `git`, `github-cli`, `python`, `python-yaml`,
`python-pyside6`, `hyprland`, `kitty`, the two XDG portals, and the PipeWire
stack — plain Arch repositories, no vendor packages.

`bootstrap.sh` adds its own `REQUIRED_PACKAGES` to the parsed list
(`base linux linux-firmware mkinitcpio systemd btrfs-progs networkmanager sudo
polkit git github-cli python python-yaml hyprland`, plus `limine` when
`--bootloader limine`), so a broken or empty blueprint can still produce a
bootable host — with a fallback set if nothing parses at all.

---

## 3. `presets/<name>/preset.yaml`

Parsed into `PresetConfig`:

| Key | Type | Required | Notes |
| --- | --- | --- | --- |
| `name` | str | yes | must equal the directory name |
| `description` | str | no | shown by `blueprint status` / the UI |
| `packages.pacman\|aur\|flatpak` | list[str] | no | `pkg diff --preset <name>` compares against this |
| `dot_packages` | list[str] | no | must match directory names under `dots/` |
| `services` | list[str] | no | units a session enables, e.g. `docker.service` |

**Naming rule** (enforced by `validate_preset_name`, and mirrored in the
BusyBox hook): `^[a-z0-9][a-z0-9_-]{0,62}$`. Anything else fails with
`INVALID_PRESET_NAME` — no dots, slashes, spaces or uppercase, because preset
names become subvolume names (`@presets/<name>-root`), systemd/bootloader entry
names and `ephemeros.reset=preset:<name>` values.

### How a preset becomes a snapshot

```bash
# 1. declare it
vim /persist/blueprint/presets/design-laptop/preset.yaml
# 2. persist the package choice into the baseline/preset
sudo ephemeros-ctl pkg promote dolphin --kind pacman --target preset:design-laptop
# 3. materialise the snapshot pair + boot entries
sudo ephemeros-ctl reset preset:design-laptop --now
sudo ephemeros-ctl bootloader sync
# 4. apply its dotfiles to the running session
sudo ephemeros-ctl dots apply --preset design-laptop
```

---

## 4. `projects.yaml`

Parsed into `ProjectsConfig`:

| Key | Type | Default |
| --- | --- | --- |
| `version` | int | `1` |
| `permanent_paths` | list[str] | `[]` |
| `projects[]` | list of entries | `[]` |

Each `ProjectEntry`:

| Key | Type | Required | Default |
| --- | --- | --- | --- |
| `name` | str | yes | — |
| `repo` | git URL / `owner/repo` | yes | — |
| `path` | absolute path under `/persist` | yes | — |
| `branch` | str | no | `main` |
| `permanent` | bool | no | `true` |

```yaml
version: 1
permanent_paths:
  - /persist/projects
  - /persist/data
projects:
  - name: work-site
    repo: https://github.com/you/site.git
    path: /persist/projects/work-site
    branch: main
    permanent: true
```

`ephemeros-ctl github clone <owner/repo> --permanent` puts checkouts in
`<persist>/projects`, `--scratch` in `<persist>/scratch` (wiped by design);
`--projects-dir` / `--scratch-dir` override the locations.

---

## 5. Dotfile packages

- Files are symlinked, never copied: the blueprint stays the source of truth.
- The link journal is `~/.local/state/ephemeros/active-dots.json` (override with
  `--state-dir`); it is what makes `dots apply` switchable and `dots reset`
  undoable.
- Conflicts honour `--conflict-policy`:
  - `backup` (default) — move the existing file into the backup store,
  - `fail` — abort with a report,
  - `overwrite` — replace it.
- `dots reload` (or the automatic reload after `apply`) runs `hyprctl reload` and
  restarts running `waybar` / `hyprpaper` / `swaybg` processes. Outside Hyprland
  it is a no-op.
- `.git`, `.github`, `.state`, `__pycache__` are never treated as dot packages.

---

## 6. Using a blueprint from GitHub

```bash
# bootstrap straight from a repo
sudo scripts/bootstrap.sh --disk /dev/vda --blueprint https://github.com/you/blueprint.git
# attach / refresh an installed host
sudo ephemeros-ctl blueprint pull --repo https://github.com/you/blueprint.git
ephemeros-ctl blueprint status
sudo ephemeros-ctl blueprint push -m "preset: add waybar popup"
```

`bootstrap.sh` accepts a path or a URL for `--blueprint`; a URL is shallow-cloned
into the target before pacstrap, and the tree is copied into
`<target>/persist/blueprint/`.

Before the first push, link the machine identity:

```bash
sudo ephemeros-ctl link-account --username you --name "Your Name" \
  --email you@example.com --repo you/blueprint
ephemeros-ctl link-account --show
ephemeros-ctl link-account --unlink
```

This writes `/persist/.state/account.yaml` (`0600`) containing only identity
fields — `github_username`, `git_name`, `git_email`, `blueprint_repo`,
`default_branch`, `linked_at`, `auth_mode` (`gh-cli` or `ssh`). **No token is
stored by ephemeros**: authentication stays in `gh`'s own config/keyring, and
`link-account` verifies it with `gh auth status` unless `--no-verify` is given.

---

## 7. Secrets rules

| Location | Committed? |
| --- | --- |
| `/persist/blueprint/**` (YAML + dots) | yes — must stay identity-free |
| `/persist/.state/account.yaml` | never (git-ignored, `0600`, outside the repo) |
| `/persist/.state/local-config.yaml` | never (git-ignored) |
| `local/`, `secrets/` inside the blueprint | never (template `.gitignore`) |
| `.env`, `.env.*`, `*.key`, `*.pem`, `hosts.yml`, `*secret*`, `*token*`, `id_rsa*`, `id_ed25519*` | never |

`blueprint push` runs the scanner twice — before staging and again afterwards —
and aborts with `SECRET_DETECTED` naming the offending file and pattern. Treat
that as a backstop, not a licence. Before publishing a fork, check:

```bash
git status --ignored          # nothing credential-shaped staged
git grep -nE 'ghp_|github_pat_|AKIA|BEGIN .*PRIVATE KEY'   # no matches
```

Git identity and GitHub auth are set at runtime from the account link, never from
tracked YAML — the bundled `dots/git/.gitconfig` only sets behaviour flags.

---

## 8. Validation and errors

| Error code | Cause |
| --- | --- |
| `CONFIG_VALIDATION_ERROR` | YAML is not a mapping, a required string is missing, a list has the wrong type, `version`/`auth_mode`/`bootloader` is invalid |
| `INVALID_PRESET_NAME` | preset slug outside `^[a-z0-9][a-z0-9_-]{0,62}$` |
| `PRESET_NOT_FOUND` | named preset has no directory in the blueprint |
| `INVALID_RESET_TARGET` | reset target not one of `golden`/`plain`/`preset:<name>`/`keep` |
| `INVALID_PERSIST_PATH` | bind target normalises onto a system root |
| `INVALID_PROMOTE_TARGET` | `pkg promote --target` is not `base` or `preset:<name>` |
| `MISSING_BLUEPRINT_REPO` | push/pull requested but no repo configured or linked |
| `TRACKED_ACCOUNT_PATH` | `save_account_config` refuses to write where git can see it |
| `SECRET_DETECTED` | credential-shaped file or content in the blueprint |

`PYTHONPATH=src python3 -m unittest tests.test_config tests.test_blueprint_template -v`
is the schema guard; `tests/test_blueprint_template.py` loads the bundled
template and fails if a preset ever drifts from these rules.

---

## 9. Authoring tips

- Keep `base.yaml` minimal and let presets carry the variety; the diff output is
  most useful when the base is small.
- One concern per dot package (`hypr`, `waybar`, `kitty`, `git`, `foot`, ...) so
  `dots apply --pkg` can mix them.
- Prefer `git`-friendly plain files over generated ones; store secrets outside
  the blueprint and reference them from dotfiles by path.
- Commit presets like code — `blueprint push` messages show up in your machine's
  history, which is handy after "which preset was this box running in March?".

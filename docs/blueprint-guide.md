# Blueprint guide

A **blueprint** is the git repository that describes an arch-ephemeros machine:
packages, presets, dotfile packages, persistent paths and persistent checkouts.
The running host is disposable; the blueprint is the thing you keep, review and
diff. It lives at `/persist/blueprint/` (override with `--config-dir`).

The bundled [`blueprint-template/`](../blueprint-template/README.md) is a
secret-free starting point with three presets — `casual` (default), `work`
(including the focus tiling sessions) and `plain-hyprland` — all themed by the
active Ephemeros colour palette (`theme_palette`, default `nordic-frost`).

---

## 1. File layout

```text
<persist>/blueprint/
├── base.yaml                  # BaseConfig — machine defaults (incl. theme_palette)
├── projects.yaml              # ProjectsConfig — persistent checkouts
├── presets/
│   ├── casual/                # Hyprland + Niri; variants ephemeros-dots(-niri)/lucid/caelestia/niri
│   │   ├── preset.yaml        # PresetConfig
│   │   └── dots/
│   │       ├── hypr/  hypr-ephemeros/  hypr-caelestia/   # upstream vs ephemeros-dots
│   │       ├── niri/  niri-ephemeros/            # upstream shell vs ephemeros-dots Niri
│   │       ├── waybar/  waybar-ephemeros/  waybar-niri/
│   │       └── fuzzel/  fuzzel-ephemeros/  swaync/  swaync-ephemeros/
│   │           kitty/  kitty-ephemeros/  wlogout-ephemeros/
│   ├── work/                  # Plasma + GNOME + focus Niri/Hyprland, Ephemeros-palette themed
│   │   ├── preset.yaml
│   │   └── dots/{plasma,kvantum,konsole,gnome,gtk,hypr,niri,waybar,waybar-niri,fuzzel,mako,tmux,nvim,kitty,git}/
│   └── plain-hyprland/        # curated minimal Hyprland + Waybar + Fuzzel + Kitty reference
│       ├── preset.yaml
│       └── dots/{hypr,waybar,kitty}/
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
| `bootloader` | `grub` \| `systemd-boot` \| `limine` | `systemd-boot` | `bootloader sync`, `bootstrap.sh --bootloader` (bundled template: `grub`) |
| `grub_theme_mode` | `preset-sync` \| `unified` | `preset-sync` | `bootloader theme`, `bootstrap.sh` GRUB seeding |
| `theme_palette` | `editorial-light` \| `nordic-frost` \| `terracotta-warm` \| `midnight-indigo` | `nordic-frost` | `theme apply`: GRUB artwork, GTK/KDE/Kitty drops, SDDM accent and the `ephemeros-dots` palette; overridable at runtime via `@persist/.state/theme_palette` |
| `sddm_theme` | str | `astronaut` | `sddm switch` default greeter theme (`astronaut`, `qylock` or `silent`) |
| `auto_reset` | bool | `false` | seeds `@persist/.state/auto_reset` with `--auto-reset` |
| `default_preset` | preset name | `plain-hyprland` | must name a directory under `presets/` (bundled template: `casual`) |
| `packages.pacman` | list[str] | `[]` | pacstrap set + `pkg diff` / `pkg clean` |
| `packages.aur` | list[str] | `[]` | diffed against pacman's foreign set (`pacman -Qqm`) |
| `packages.flatpak` | list[str] | `[]` | diffed against `flatpak list --app` |
| `protected_packages` | list[str] | `[]` | never removed by `pkg clean` (the template lists them) |
| `permanent_paths` | list[str] | `[]` | extra bind targets, merged into the registry |

The bundled template declares a genuinely lean system: `base`, `linux`,
`linux-firmware`, `btrfs-progs`, `mkinitcpio`, `systemd`, `networkmanager`,
`sudo`, `polkit`, `git`, `github-cli`, `python`, `python-yaml`, `pyside6`,
`grub`, `efibootmgr`, `sddm`, the Qt6 theme dependencies (`qt6-svg`,
`qt6-virtualkeyboard`, `qt6-declarative`, `qt6-5compat`, `qt6-multimedia*`),
the PipeWire stack and `base-devel`, with `paru` as the single declared AUR
package — plain Arch repositories, no vendor packages. Compositors and desktops
(Hyprland, Niri, `plasma-meta`, GNOME) come from the presets, not the base.

`bootstrap.sh` adds its own `REQUIRED_PACKAGES` to the parsed list
(`base linux btrfs-progs dosfstools networkmanager git python python-yaml
python-pip polkit efibootmgr`), plus `grub`/`efibootmgr` for the GRUB path or
`limine` for the Limine path, so a broken or empty blueprint can still produce
a bootable host — with a fallback set (`FALLBACK_PACKAGES`) if nothing parses
at all.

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
| `default_session` | str | no | preferred session (`hyprland`, `niri`, `plasma`, `gnome`, …) |
| `sessions` | list[str] | no | every session this preset supports |
| `shell_variants` | map | no | named flavour per session — see below |
| `upstream_installers` | list | no | upstream dot/shell repos a variant can pull from — see below |

**Naming rule** (enforced by `validate_preset_name`, and mirrored in the
BusyBox hook): `^[a-z0-9][a-z0-9_-]{0,62}$`. Anything else fails with
`INVALID_PRESET_NAME` — no dots, slashes, spaces or uppercase, because preset
names become subvolume names (`@presets/<name>-root`), systemd/bootloader entry
names and `ephemeros.reset=preset:<name>` values.

### Shell variants and upstream installers

A preset can expose several complete desktops through `shell_variants`. Each
variant names the `session` it belongs to, the `dot_packages` it stows, an
optional `upstream_installer` reference and a `description`:

```yaml
# presets/casual/preset.yaml (excerpt)
default_session: hyprland
sessions: [hyprland, niri]
shell_variants:
  ephemeros-dots:
    session: hyprland
    dot_packages: [ephemeros-dots, hypr-ephemeros, waybar-ephemeros,
                   fuzzel-ephemeros, swaync-ephemeros, kitty-ephemeros,
                   wlogout-ephemeros]
  ephemeros-dots-niri:
    session: niri
    dot_packages: [ephemeros-dots, niri-ephemeros, waybar-ephemeros,
                   fuzzel-ephemeros, swaync-ephemeros, kitty-ephemeros,
                   wlogout-ephemeros]
  lucid:
    session: hyprland
    upstream_installer: lucid
    dot_packages: [hypr, waybar, fuzzel, swaync, kitty]
  caelestia:
    session: hyprland
    upstream_installer: caelestia
    dot_packages: [hypr-caelestia, kitty]
  niri:
    session: niri
    dot_packages: [niri, waybar-niri, fuzzel, swaync, kitty]
upstream_installers:
  - name: lucid
    url: https://github.com/Sn3akyy1/lucid.git
    shell_variant: lucid
  - name: caelestia
    url: https://github.com/caelestia-dots/shell.git
    shell_variant: caelestia
```

The default `ephemeros-dots*` variants carry the `-ephemeros` dot packages,
which the companion [`mzradicka/ephemeros-dots`](https://github.com/mzradicka/ephemeros-dots)
repo renders from the active palette (`awww` from official Arch handles
wallpapers, `wlogout` comes from the AUR). The `work` preset follows the same
pattern with `plasma`, `gnome`, `focus-niri` (Niri) and `focus-hyprland`
(Hyprland) variants, all re-tinted by the Ephemeros palettes rather than a
fixed third-party scheme.

`dots apply --preset casual --variant lucid` links exactly that variant's
`dot_packages` (an explicit `--pkg` list still wins) and records
`active_variant` in the journal; unknown variant names fail with
`SHELL_VARIANT_NOT_FOUND`. `session switch` resolves the variant bound to the
target session and re-stows it automatically. `upstream_installers` entries
(`name`, `repo`, `url`, `command`, `shell_variant`) register the upstream
sources (Lucid, Caelestia) a variant's shell comes from, so the blueprint stays
the declarative record without vendoring those trees.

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
- A variant-aware apply (`dots apply --preset casual --variant niri`) links the
  shell variant's own `dot_packages` and journalls `active_variant`;
  `session switch <session>` picks the matching variant for you.
- The link journal is `~/.local/state/ephemeros/active-dots.json` (override with
  `--state-dir`); it is what makes `dots apply` switchable and `dots reset`
  undoable.
- Conflicts honour `--conflict-policy`:
  - `backup` (default) — move the existing file into the backup store,
  - `fail` — abort with a report,
  - `overwrite` — replace it.
- `dots reload` (or the automatic reload after `apply`) probes the running
  desktop: `hyprctl reload` + `waybar`/`hyprpaper`/`swaybg` restarts under
  Hyprland, `niri msg action load-config-file` + `waybar`/`swaybg`/`swaync`/
  `mako` restarts under Niri, KWin reconfigure (`qdbus6`) under KDE, and a
  GNOME marker. Outside every known session it is a no-op.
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
  --email "<your-git-email>" --repo you/blueprint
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
| `CONFIG_VALIDATION_ERROR` | YAML is not a mapping, a required string is missing, a list has the wrong type, `version`/`auth_mode`/`bootloader`/`grub_theme_mode`/`theme_palette` is invalid |
| `INVALID_PRESET_NAME` | preset slug outside `^[a-z0-9][a-z0-9_-]{0,62}$` |
| `PRESET_NOT_FOUND` | named preset has no directory in the blueprint |
| `SHELL_VARIANT_NOT_FOUND` | `dots apply --variant` names a variant absent from `shell_variants` |
| `SESSION_NOT_FOUND` | `session switch` id is neither installed nor declared by any preset |
| `INVALID_THEME` | unknown SDDM theme name or GRUB palette |
| `THEME_NOT_INSTALLED` | `sddm switch` without the theme under `/usr/share/sddm/themes` (pass `--allow-uninstalled`) |
| `INVALID_THEME_MODE` | `bootloader theme --mode` outside `preset-sync`/`unified` |
| `INVALID_RESET_TARGET` | reset target not one of `golden`/`plain`/`preset:<name>`/`keep` |
| `INVALID_PERSIST_PATH` | bind target normalises onto a system root |
| `BINDING_NOT_FOUND` | `persist prepare --name` matches no registered binding |
| `MISSING_ROOT_UUID` | no `--root-uuid`, `EPHEMEROS_ROOT_UUID` or `/persist/.state/root_uuid` |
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
- Offer several desktops from one preset with `shell_variants` (each variant
  binds a session to its own `dot_packages`) instead of duplicating whole
  presets; the bundled `casual` (ephemeros-dots/ephemeros-dots-niri/lucid/
  caelestia/niri) and `work` (plasma/gnome/focus-niri/focus-hyprland) are the
  reference pattern.
- Prefer `git`-friendly plain files over generated ones; store secrets outside
  the blueprint and reference them from dotfiles by path.
- Commit presets like code — `blueprint push` messages show up in your machine's
  history, which is handy after "which preset was this box running in March?".

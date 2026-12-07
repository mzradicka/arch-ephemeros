# ephemeros blueprint template

A secret-free starter blueprint for [arch-ephemeros](../README.md). Everything
in this directory is safe to publish: it describes a machine, not a person.

## Layout

```text
blueprint-template/
├── base.yaml                  # machine defaults (BaseConfig)
├── projects.yaml              # persistent git checkouts (ProjectsConfig)
└── presets/
    ├── casual/                # Hyprland + Niri, three shell flavours
    ├── work/                  # Plasma or GNOME, Catppuccin Mocha Dark
    ├── focus-niri/            # single clean scrolling-tiling Niri session
    └── plain-hyprland/        # stock Hyprland, Waybar, kitty
```

Each preset is a `preset.yaml` (a `PresetConfig`) plus an optional `dots/`
tree. Every directory under `dots/` is a Stow-style dot package whose contents
mirror `$HOME`. For example `dots/kitty/.config/kitty/kitty.conf` installs to
`~/.config/kitty/kitty.conf` and is selected by `dot_packages: [kitty]`.

A preset can also expose **shell variants**. Each variant names a session and
the dot packages it needs, so one preset can offer several complete desktops.
For example `casual` ships `lucid`, `caelestia` and `niri` variants.

## Presets

### `casual` — default

Two Wayland sessions (`hyprland`, `niri`) with a frosted dark-glass Material 3
look: surface `#11131a`, blue `#89b4fa`, lavender `#cba6f7`, rounded borders.

| Variant    | Session  | Dot packages                                   |
|------------|----------|------------------------------------------------|
| `lucid`    | Hyprland | hypr, waybar, fuzzel, swaync, kitty            |
| `caelestia`| Hyprland | hypr-caelestia, kitty                          |
| `niri`     | Niri     | niri, waybar-niri, fuzzel, swaync, kitty       |

`lucid` and `caelestia` are delivered by upstream installers registered under
`upstream_installers`. `Super+Return` opens kitty, `Super+P` opens
`ephemeros-ui`, `Super+D` opens the launcher.

### `work` — workstation

Sessions `plasma` and `gnome`, themed with **Catppuccin Mocha Dark** (base
`#1e1e2e`, text `#cdd6f4`, blue `#89b4fa`, mauve `#cba6f7`).

| Variant  | Session | Dot packages                |
|----------|---------|-----------------------------|
| `plasma` | Plasma  | plasma, kvantum, konsole, git |
| `gnome`  | GNOME   | gnome, gtk, kitty, git        |

Ships a KDE color scheme, Kvantum theme, Konsole profile/scheme, dconf and GTK
3/4 overrides, a Catppuccin kitty theme and an identity-free git config.

### `focus-niri` — deep work

One scrolling-tiling Niri session with a quiet bar and no visual noise:
`niri`, `waybar`, `fuzzel`, `mako`, `kitty`, `tmux`, `nvim`, `git`. Includes a
dependency-free Neovim baseline and a compact tmux setup.

### `plain-hyprland` — minimal

Stock Hyprland with Waybar and kitty only. Useful as a reference preset and a
starting point if you want to build your own.

## base.yaml

`base.yaml` defines the lean system layer shared by every preset: bootloader
and GRUB/SDDM theme selection, the core pacman set, `paru` from the AUR, the
protected-package list, and the persistence paths. `default_preset` must name a
directory under `presets/`.

## Fork it into your own blueprint repo

1. Copy this directory into a new repository, e.g.
   `git clone https://github.com/<you>/<blueprint> && cp -r blueprint-template/* <blueprint>/`.
2. Edit `base.yaml`: keep `username`/`hostname` generic or set them to your
   machine defaults.
3. Add or edit presets. A preset is a `preset.yaml` plus optional `dots/`.
   `dot_packages` and every shell-variant `dot_packages` entry must match a
   directory name under `dots/`.
4. Register persistent checkouts in `projects.yaml`. Keep personal repository
   URLs out of a published template.
5. Commit and push. Then point ephemeros at the repo from the UI or CLI; the
   local checkout lives under `/persist/blueprint/`.

## Never commit credentials

This template is intentionally identity-free. Keep it that way:

- Git identity (`user.name`, `user.email`) and GitHub auth live at runtime in
  `/persist/.state/`, written by `gh auth login` / the account linker — never
  in tracked YAML. The bundled `git/.gitconfig` only sets behavior flags.
- Put machine-specific overrides in `local/` (ignored by git).
- Put anything sensitive in `secrets/` (ignored by git), or better, outside the
  repository entirely.
- `.env`, `.env.*`, `*.key`, `*.pem`, and `hosts.yml` are ignored by default.
  Do not remove those rules.
- Before publishing, confirm `git status --ignored` shows no credentials staged
  and that `git grep` finds no access-token prefixes or PEM key headers.

The sync layer refuses to push a blueprint containing credentials; treat that
guard as a backstop, not a substitute for keeping secrets out of the tree.

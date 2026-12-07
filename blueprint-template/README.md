# ephemeros blueprint template

A secret-free starter blueprint for [arch-ephemeros](../README.md). Everything
in this directory is safe to publish: it describes an Arch + Hyprland system,
not a person.

## Layout

```text
blueprint-template/
├── base.yaml                  # machine defaults (BaseConfig)
├── projects.yaml              # persistent git checkouts (ProjectsConfig)
└── presets/
    ├── plain-hyprland/        # stock Hyprland, Waybar, kitty
    │   ├── preset.yaml        # PresetConfig
    │   └── dots/<pkg>/<home tree>
    └── dev-work/              # Hyprland + dev tooling + generic git config
        ├── preset.yaml
        └── dots/<pkg>/<home tree>
```

Each directory under `dots/` is a Stow-style dot package whose contents mirror
`$HOME`. For example `dots/kitty/.config/kitty/kitty.conf` installs to
`~/.config/kitty/kitty.conf` and is selected by `dot_packages: [kitty]`.

## Fork it into your own blueprint repo

1. Copy this directory into a new repository, e.g.
   `git clone https://github.com/<you>/<blueprint> && cp -r blueprint-template/* <blueprint>/`.
2. Edit `base.yaml`: keep `username`/`hostname` generic or set them to your
   machine defaults. `default_preset` must name a directory under `presets/`.
3. Add or edit presets. A preset is a `preset.yaml` plus optional `dots/`.
   `dot_packages` must match the directory names under `dots/`.
4. Register persistent checkouts in `projects.yaml`. Keep personal repository
   URLs out of the template if you plan to publish it.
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

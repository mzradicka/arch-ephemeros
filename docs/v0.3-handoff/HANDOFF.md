# v0.3.0 handoff (paused after Layer 1)

Issues: #38 core fixes, #39 GUI redesign, #40 ephemeros-dots, #41 themes/GRUB/work, #42 installer ISO, #43 release/docs.

## Status
| Task | State |
|---|---|
| T38-core (#38) | DONE on `main` (`f1efff4`, 331 tests OK). Not pushed to main yet; included in this branch. |
| T39-repo (#40) | PARTIAL. Worker killed mid-run. Present: LICENSE, pyproject.toml, `palettes.py`, `schema.py`, `stow.py`, `reload.py`, `__init__.py`. Missing: renderers, cli, settings_gui, dots/, install.sh, tests. Repo: mzradicka/ephemeros-dots, branch `wip/layer-1`. |
| T40-assets (#41) | PARTIAL. Worker killed. `palettes.py`, `grub_assets.py`, `scripts/render_grub_assets.py` exist; `render_grub_assets.py` crashes with `IndexError` in `grub_assets._upscale` (bytearray index out of range, row/stride bug). Not done: regenerated `system/grub/themes/`, `work/` and `plain-hyprland/` preset overhaul. |
| Layer 2 (T40-wire, T41-gui, T42-installer), Layer 3 (T43-release) | NOT STARTED |

## Resume
1. `git checkout wip/v0.3-layer1`; `mkdir -p plans && cp docs/v0.3-handoff/{active-spec,task-*}.md plans/`
2. Re-run unfinished workers (they read existing files and continue):
   `oc-worker heavy plans/task-39.md` (in ephemeros-dots context; task file lives here),
   `oc-worker backup plans/task-40-assets.md` (first fix `_upscale` IndexError).
3. Run Layer 1 gates from `active-spec.md` section 3, then Layer 2 in parallel, then Layer 3.
4. Known deviations: T38 added unrequested wiki edits (already pushed to alexandria-wiki `3d6d1e0`).

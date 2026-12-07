# Contributing to arch-ephemeros

Thanks for thinking about this project. It manages other people's machines, so
the bar for "obviously safe" is higher than for most tooling.

## 1. Ground rules

- **Plain Arch only.** No vendor kernels, no CachyOS-style package swaps, no
  third-party repos in `iso/packages.x86_64` or `blueprint-template/base.yaml`.
- **Destructive code is explicit.** Anything that partitions, deletes a subvolume
  or rewrites boot entries must honour `--dry-run`, refuse ambiguous input, and
  be reviewable in one screen.
- **No secrets, ever.** Credentials stay in `/persist/.state/` or in `gh`'s own
  storage. The sync layer's secret gate and the CI scan are backstops, not a
  licence to commit anything sensitive.
- **Every capability is CLI-first.** The GUI (`ephemeros-ui`) only shells out to
  `ephemeros-ctl --json`; new features land in the CLI, then get a GUI button.

## 2. Getting set up

```bash
git clone https://github.com/mzradicka/arch-ephemeros.git
cd arch-ephemeros
python3 -m venv --system-site-packages .venv
.venv/bin/pip install "PyYAML>=6.0" "PySide6>=6.6"   # or: pip install -e '.[gui]'
```

Python ≥ 3.11. Nothing needs root; the tests never touch a real volume, network
or systemd (they inject a fake `CommandRunner`).

## 3. Issue-per-task workflow

1. **Open an issue first.** One issue = one task, scoped small enough to fit a
   single reviewable PR. Bug reports and feature requests use the issue forms in
   `.github/ISSUE_TEMPLATE/`.
2. Comment "taking this" and wait for the assignment; avoid duplicated work.
3. Branch from `main`: `feat/<issue-number>-<slug>`, `fix/<issue-number>-<slug>`,
   `docs/<slug>`, `chore/<slug>`.
4. Implement with tests in `tests/` (see §5), open a PR using the template, and
   reference the issue (`Closes #123`).
5. CI (`.github/workflows/ci.yml`) must be green on Python 3.12 and 3.13 before
   review. A PR that changes boot/reset/ISO behaviour also needs the VM harness
   results (§6) in the PR description.
6. Maintainers squash-merge; the branch is deleted.

## 4. Commit messages

[Conventional Commits](https://www.conventionalcommits.org/):

```text
<type>(<scope>): <imperative summary, ≤ 72 chars>

<body: what and why, not how; wrap at ~76 chars>

Closes #<issue>
```

- Types: `feat`, `fix`, `docs`, `refactor`, `test`, `chore`, `perf`.
- Scopes used in this repo: `core`, `cli`, `gui`, `btrfs`, `dotfiles`, `packages`,
  `github-sync`, `system`, `blueprint`, `installer`, `iso`, `vm`, `docs`, `ci`.
- One logical change per commit. Never mix a reformat with a behaviour change.
- Breaking changes: append `!` to the type/scope (`feat(cli)!: ...`) and list the
  migration in the body and in `CHANGELOG.md`.

Examples from the history:

```text
feat(btrfs): add Btrfs subvolume manager, reset scheduler, and bootloader/systemd generators (Closes #2)
fix(installer): refuse --disk values that are not block devices
docs(readme): document the VM quick-start path
```

## 5. Running the checks locally

These are exactly the CI steps; run them before pushing:

```bash
python3 -m compileall -q src tests scripts/vm_serial_driver.py

bash -n install.sh scripts/bootstrap.sh scripts/build-iso.sh scripts/vm-test.sh \
  system/mkinitcpio/install/ephemeros system/mkinitcpio/hooks/ephemeros \
  iso/profiledef.sh iso/airootfs/usr/local/bin/ephemeros-live-setup

QT_QPA_PLATFORM=offscreen PYTHONPATH=src python3 -m unittest discover -s tests -v

bash scripts/build-iso.sh --check
```

A single module: `PYTHONPATH=src python3 -m unittest tests.test_cli -v`.
Coverage of the interesting slice: `PYTHONPATH=src python3 -m unittest tests.test_btrfs tests.test_dotfiles -v`.

Style expectations:

- Python: full type hints, `from __future__ import annotations`, dataclasses for
  value objects, 4-space indent, ~100 column limit, Google-style docstrings on
  public functions, no new runtime dependency without discussion.
- All system-command traffic goes through `ephemeros.runner.CommandRunner` so
  `--dry-run` and tests stay possible (the only exception is `gui.py`'s
  `CliBridge`, which exists to invoke `ephemeros-ctl --json`).
- Errors surface as typed exceptions with a stable `code` string; the CLI maps
  them to the `{"ok": false, "error": {...}}` envelope.
- Shell: `#!/usr/bin/env bash`, `set -euo pipefail`, `usage()`/`say()`/`fail()`
  helpers, flag parsing that accepts both `--flag value` and `--flag=value`,
  and `--dry-run` that plans without side effects.

## 6. VM tests

The full boot → install → mutate → reset flow needs KVM and an ISO:

```bash
scripts/vm-test.sh --preflight                 # fast, safe, host toolchain + driver self-check
scripts/vm-test.sh --mode iso --download-iso   # boot Arch ISO, smoke-test the live environment
scripts/vm-test.sh --mode e2e --iso build/arch-ephemeros-0.1.0-x86_64.iso
```

`e2e` uses `scripts/vm_serial_driver.py` (QEMU + OVMF + serial console, no SSH)
and asserts the reset actually discarded a marker file. Paste the tail of the
output into the PR. Details in [docs/vm-testing.md](docs/vm-testing.md).

## 7. Documentation duties

Change behaviour → update the docs in the same PR:

- `README.md` for user-facing commands and flags
- `docs/architecture.md`, `docs/bootloader.md`, `docs/blueprint-guide.md`,
  `docs/vm-testing.md` for the deep dives
- `--help` text in `install.sh`, `scripts/*.sh` and the argparse trees
- `CHANGELOG.md` under `Unreleased` (Keep a Changelog format)
- `blueprint-template/` if the schema or the example presets change

## 8. Releasing

1. Bump `version` in `pyproject.toml` (and `VERSION` in `scripts/build-iso.sh` /
   `iso/profiledef.sh` where relevant), move `Unreleased` into a dated
   `[x.y.z]` section in `CHANGELOG.md`.
2. Commit `chore(release): prepare x.y.z`, tag `vx.y.z`, push the tag.
3. `.github/workflows/release.yml` runs the checks, builds the sdist/wheel,
   `install.sh`, checksums, tries an ISO in an Arch container, and publishes the
   GitHub release.

## 9. Review and merges

- Two approvals for anything touching partitioning, the mkinitcpio hook, or the
  push path; one for docs/tests.
- Reviewers check the destructive-code and credential-safety bullets in the PR
  template before approving.
- CI must be re-run (not skipped) before merging.

By contributing you confirm your changes are licensed under the MIT license in
[LICENSE](LICENSE).

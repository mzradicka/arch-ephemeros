## Summary

<!-- What does this PR change, and why? One or two paragraphs max. -->

Closes #

## Type of change

- [ ] `feat:` new capability
- [ ] `fix:` bug fix
- [ ] `docs:` documentation only
- [ ] `refactor:` no behaviour change
- [ ] `test:` tests only
- [ ] `chore:` tooling, CI, packaging
- [ ] Breaking change (CLI verbs/flags, blueprint schema, on-disk layout)

## Area touched

- [ ] `src/ephemeros/` (CLI, GUI, Btrfs, dotfiles, packages, GitHub sync)
- [ ] `install.sh` / `scripts/bootstrap.sh`
- [ ] `iso/` profile or `scripts/build-iso.sh`
- [ ] `scripts/vm-test.sh` / `scripts/vm_serial_driver.py`
- [ ] `system/` (mkinitcpio hook, systemd units, polkit, desktop entry)
- [ ] `blueprint-template/`
- [ ] `.github/` workflows and templates

## Verification

- [ ] `python3 -m compileall -q src tests scripts/vm_serial_driver.py` passes
- [ ] `bash -n install.sh scripts/bootstrap.sh scripts/build-iso.sh scripts/vm-test.sh system/mkinitcpio/install/ephemeros system/mkinitcpio/hooks/ephemeros iso/profiledef.sh iso/airootfs/usr/local/bin/ephemeros-live-setup` passes
- [ ] `QT_QPA_PLATFORM=offscreen PYTHONPATH=src python3 -m unittest discover -s tests -v` passes
- [ ] `bash scripts/build-iso.sh --check` passes
- [ ] VM harness checked when boot/reset behaviour changed: `scripts/vm-test.sh --preflight` and, if applicable, `scripts/vm-test.sh --mode e2e --download-iso`
- [ ] New/changed behaviour is covered by tests in `tests/`

## Safety checklist

- [ ] No credentials, tokens, or private keys in the diff (no `.env`, `*.key`, `*.pem`, `account.yaml`)
- [ ] Nothing in this PR pushes user state to GitHub; blueprint sync stays secret-gated
- [ ] Destructive paths (partitioning, subvolume delete) stay behind an explicit flag and honour `--dry-run`
- [ ] Documentation matches the implementation (`README.md`, `docs/`, `--help` text, `CHANGELOG.md`)

## Notes for reviewers

<!-- Follow-up work, known gaps, decisions that need a second opinion. -->

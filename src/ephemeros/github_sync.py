"""GitHub blueprint sync, project viewer backend and local account link.

All ``git`` / ``gh`` invocations go through :class:`~ephemeros.runner.CommandRunner`
so ``--dry-run`` and unit tests can substitute a no-op implementation.  The one
exception is :func:`assert_no_secrets_in_repo`, which shells out to ``git
ls-files`` / ``git diff --cached`` best-effort (``check=False``) because it is a
pure safety gate that must work with or without a runner.

The account link stores :class:`~ephemeros.config.AccountConfig` strictly
outside any git repository (0600, via
:func:`~ephemeros.config.save_account_config`); no tokens are ever persisted.
"""

from __future__ import annotations

import fnmatch
import json
import os
import re
import subprocess
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Literal, Sequence

from .config import (
    DEFAULT_PERSIST_MOUNT,
    AccountConfig,
    CredentialLeakError,
    resolve_account_path,
    save_account_config,
)
from .runner import CommandResult, CommandRunner, EphemerosError

__all__ = [
    "SECRET_FILENAME_PATTERNS",
    "SECRET_CONTENT_PATTERNS",
    "GitHubSyncError",
    "RepoExistsError",
    "RepoSummary",
    "GitRepoStatus",
    "assert_no_secrets_in_repo",
    "pull_blueprint",
    "push_blueprint",
    "get_repo_status",
    "list_repos",
    "clone_repo",
    "link_account",
    "unlink_account",
]

LOCAL_REPO_FIELDS = "name,nameWithOwner,description,isPrivate,defaultBranchRef,url"
REPO_NWO_RE = re.compile(r"^[A-Za-z0-9._-]+/[A-Za-z0-9._-]+$")

SECRET_FILENAME_PATTERNS: tuple[str, ...] = (
    "account.yaml",
    ".env",
    ".env.*",
    "hosts.yml",
    "*secret*",
    "*token*",
    "*.key",
    "*.pem",
    "id_rsa*",
    "id_ed25519*",
)

SECRET_CONTENT_PATTERNS: tuple[re.Pattern[bytes], ...] = (
    re.compile(rb"ghp_[A-Za-z0-9]{20,}"),
    re.compile(rb"gho_[A-Za-z0-9]{20,}"),
    re.compile(rb"github_pat_[A-Za-z0-9_]{20,}"),
    re.compile(rb"-----BEGIN .* PRIVATE KEY-----"),
)


# --------------------------------------------------------------------------
# errors
# --------------------------------------------------------------------------


class GitHubSyncError(EphemerosError):
    """Anything that goes wrong talking to GitHub / git."""

    code = "GITHUB_SYNC_ERROR"


class RepoExistsError(GitHubSyncError):
    """A clone target already exists and is not empty."""

    code = "REPO_ALREADY_CLONED"


# --------------------------------------------------------------------------
# dataclasses
# --------------------------------------------------------------------------


@dataclass
class RepoSummary:
    """One row of the project viewer: remote metadata + local checkout state."""

    name: str
    name_with_owner: str
    description: str
    is_private: bool
    default_branch: str
    url: str
    open_prs: int | None = None
    open_issues: int | None = None
    local_location: Literal["persist", "scratch", "none"] = "none"
    local_path: str | None = None
    git_branch: str | None = None
    dirty_count: int = 0


@dataclass
class GitRepoStatus:
    """Branch, divergence and working-tree dirtiness of a local checkout."""

    path: Path
    branch: str
    dirty_count: int
    ahead: int
    behind: int


# --------------------------------------------------------------------------
# secret scanner
# --------------------------------------------------------------------------


def _git_listing(repo_dir: Path, args: Sequence[str]) -> list[str]:
    """Best-effort ``git`` stdout lines; empty on any failure."""

    try:
        completed = subprocess.run(
            ["git", "-C", str(repo_dir), *args],
            capture_output=True,
            text=True,
            check=False,
        )
    except OSError:
        return []
    if completed.returncode != 0:
        return []
    return [line for line in completed.stdout.splitlines() if line.strip()]


def _filename_violation(rel: str) -> str | None:
    name = os.path.basename(rel)
    for pattern in SECRET_FILENAME_PATTERNS:
        if fnmatch.fnmatchcase(name, pattern):
            return pattern
    return None


def _content_violation(path: Path) -> str | None:
    try:
        data = path.read_bytes()
    except OSError:  # unreadable / vanished: nothing to leak that we can see
        return None
    for pattern in SECRET_CONTENT_PATTERNS:
        if pattern.search(data):
            return pattern.pattern.decode("ascii")
    return None


def _reject(rel: str, *, where: str, matched: str) -> None:
    raise CredentialLeakError(
        f"refusing to push secrets: {where} of {rel!r} matches {matched!r}",
        code="SECRET_DETECTED",
    )


def assert_no_secrets_in_repo(repo_dir: Path) -> None:
    """Raise :class:`~ephemeros.config.CredentialLeakError`` (``SECRET_DETECTED``)
    when a credential-shaped file name or content exists in *repo_dir*.

    Tracked (``git ls-files``) and staged (``git diff --cached --name-only``)
    paths are inspected in addition to a plain walk of the worktree
    (excluding ``.git/``), so files that were deleted from the worktree but
    remain staged still fail the name check.
    """

    root = Path(repo_dir)
    if not root.is_dir():
        raise GitHubSyncError(f"repository directory not found: {root}", code="REPO_NOT_FOUND")

    scanned: set[str] = set()

    if (root / ".git").exists():
        listed = _git_listing(root, ["ls-files"]) + _git_listing(
            root, ["diff", "--cached", "--name-only"]
        )
        for rel in listed:
            matched = _filename_violation(rel)
            if matched is not None:
                _reject(rel, where="tracked/staged filename", matched=matched)
            path = root / rel
            key = str(path)
            if key in scanned or not path.is_file():
                continue
            scanned.add(key)
            matched = _content_violation(path)
            if matched is not None:
                _reject(rel, where="contents", matched=matched)

    for dirpath, dirnames, filenames in os.walk(str(root)):
        if ".git" in dirnames:
            dirnames.remove(".git")
        for filename in filenames:
            path = Path(dirpath) / filename
            rel = path.relative_to(root).as_posix()
            matched = _filename_violation(rel)
            if matched is not None:
                _reject(rel, where="filename", matched=matched)
            key = str(path)
            if key in scanned:
                continue
            scanned.add(key)
            matched = _content_violation(path)
            if matched is not None:
                _reject(rel, where="contents", matched=matched)


# --------------------------------------------------------------------------
# blueprint pull / push
# --------------------------------------------------------------------------


def pull_blueprint(
    blueprint_dir: Path, repo_url: str | None, runner: CommandRunner
) -> CommandResult:
    """Fast-forward the blueprint clone, or clone *repo_url* into it."""

    directory = Path(blueprint_dir)
    if (directory / ".git").exists():
        return runner.run(["git", "-C", str(directory), "pull", "--ff-only"])
    if repo_url:
        directory.parent.mkdir(parents=True, exist_ok=True)
        return runner.run(["git", "clone", str(repo_url), str(directory)])
    raise GitHubSyncError(
        f"{directory} is not a git clone and no blueprint repo_url was provided",
        code="MISSING_BLUEPRINT_REPO",
    )


def push_blueprint(blueprint_dir: Path, message: str, runner: CommandRunner) -> CommandResult:
    """Commit and push the blueprint, refusing to leak credentials.

    The secret scan runs *before* anything is staged, and again after
    ``git add -A`` so files untracked at first (but now staged) are caught too.
    """

    directory = Path(blueprint_dir)
    assert_no_secrets_in_repo(directory)

    status = runner.run(["git", "-C", str(directory), "status", "--porcelain"])
    if status.stdout.strip():
        runner.run(["git", "-C", str(directory), "add", "-A"])
        assert_no_secrets_in_repo(directory)
        runner.run(["git", "-C", str(directory), "commit", "-m", message])
    return runner.run(["git", "-C", str(directory), "push"])


# --------------------------------------------------------------------------
# local repo state / project viewer
# --------------------------------------------------------------------------


def _parse_signed(token: str, marker: str) -> int:
    if token.startswith(marker):
        token = token[len(marker) :]
    try:
        return int(token)
    except ValueError:
        return 0


def get_repo_status(repo_path: Path, runner: CommandRunner) -> GitRepoStatus:
    """Parse ``git status --porcelain=v2 --branch`` for one checkout."""

    path = Path(repo_path)
    result = runner.run(["git", "-C", str(path), "status", "--porcelain=v2", "--branch"])

    branch = ""
    ahead = 0
    behind = 0
    dirty_count = 0
    for line in result.stdout.splitlines():
        if not line.startswith("#"):
            dirty_count += 1
            continue
        parts = line.split()
        if len(parts) >= 3 and parts[1] == "branch.head":
            branch = parts[2]
        elif len(parts) >= 4 and parts[1] == "branch.ab":
            ahead = _parse_signed(parts[2], "+")
            behind = _parse_signed(parts[3], "-")

    return GitRepoStatus(
        path=path, branch=branch, dirty_count=dirty_count, ahead=ahead, behind=behind
    )


def _open_count(runner: CommandRunner, kind: str, name_with_owner: str) -> int | None:
    """Number of open PRs/issues; ``None`` when the query fails."""

    result = runner.run(
        ["gh", kind, "list", "--repo", name_with_owner, "--state", "open", "--json", "number"],
        check=False,
    )
    if not result.ok:
        return None
    try:
        payload = json.loads(result.stdout or "[]")
    except ValueError:
        return None
    if not isinstance(payload, list):
        return None
    return len(payload)


def list_repos(
    projects_dir: Path,
    scratch_dir: Path,
    runner: CommandRunner,
    *,
    include_counts: bool = False,
    limit: int = 50,
) -> list[RepoSummary]:
    """List remote repos via ``gh`` and enrich each with its local checkout state.

    ``include_counts`` additionally queries open PR/issue numbers (best-effort:
    a failed query leaves the field at ``None``).
    """

    result = runner.run(
        ["gh", "repo", "list", "--limit", str(limit), "--json", LOCAL_REPO_FIELDS]
    )
    try:
        payload = json.loads(result.stdout or "[]")
    except ValueError as exc:
        raise GitHubSyncError(
            f"cannot parse 'gh repo list' output: {exc}", code="GH_OUTPUT_INVALID"
        ) from exc
    if not isinstance(payload, list):
        raise GitHubSyncError("'gh repo list' output must be a JSON array", code="GH_OUTPUT_INVALID")

    projects_root = Path(projects_dir)
    scratch_root = Path(scratch_dir)
    summaries: list[RepoSummary] = []

    for entry in payload:
        if not isinstance(entry, dict):
            continue
        name = str(entry.get("name") or "")
        ref = entry.get("defaultBranchRef")
        summary = RepoSummary(
            name=name,
            name_with_owner=str(entry.get("nameWithOwner") or name),
            description=str(entry.get("description") or ""),
            is_private=bool(entry.get("isPrivate")),
            default_branch=str(ref.get("name") or "") if isinstance(ref, dict) else "",
            url=str(entry.get("url") or ""),
        )

        if name:
            for location, root in (("persist", projects_root), ("scratch", scratch_root)):
                candidate = root / name
                if not (candidate / ".git").exists():
                    continue
                state = get_repo_status(candidate, runner)
                summary.local_location = location  # type: ignore[assignment]
                summary.local_path = str(candidate)
                summary.git_branch = state.branch
                summary.dirty_count = state.dirty_count
                break

        if include_counts and summary.name_with_owner:
            summary.open_prs = _open_count(runner, "pr", summary.name_with_owner)
            summary.open_issues = _open_count(runner, "issue", summary.name_with_owner)

        summaries.append(summary)

    return summaries


# --------------------------------------------------------------------------
# clone
# --------------------------------------------------------------------------


def clone_repo(
    name_with_owner: str,
    *,
    permanent: bool,
    projects_dir: Path,
    scratch_dir: Path,
    runner: CommandRunner,
) -> Path:
    """Clone ``owner/repo`` into the persist or scratch tree.

    Raises :class:`RepoExistsError` when the destination already holds files;
    an empty pre-created directory is fine.
    """

    nwo = str(name_with_owner).strip().strip("/")
    parts = nwo.split("/")
    if (
        not REPO_NWO_RE.fullmatch(nwo)
        or len(parts) != 2
        or any(part in (".", "..") for part in parts)
    ):
        raise GitHubSyncError(
            f"invalid repository name {name_with_owner!r}, expected 'owner/repo'",
            code="INVALID_REPO_NAME",
        )

    repo_name = parts[1]
    dst = (Path(projects_dir) if permanent else Path(scratch_dir)) / repo_name
    if dst.exists() and any(dst.iterdir()):
        raise RepoExistsError(f"repository already cloned at {dst}", code="REPO_ALREADY_CLONED")

    dst.parent.mkdir(parents=True, exist_ok=True)
    runner.run(["gh", "repo", "clone", nwo, str(dst)])
    return dst


# --------------------------------------------------------------------------
# local account link
# --------------------------------------------------------------------------


def link_account(
    username: str,
    git_name: str,
    git_email: str,
    blueprint_repo: str,
    runner: CommandRunner,
    *,
    persist_dir: Path = DEFAULT_PERSIST_MOUNT,
    verify_gh: bool = True,
) -> AccountConfig:
    """Bind a GitHub identity to this machine (no credentials are stored).

    The account file is written strictly outside any git repository with mode
    0600 via :func:`~ephemeros.config.save_account_config`; only ``git config
    --global`` identity settings touch the system.
    """

    if verify_gh:
        runner.run(["gh", "auth", "status"])

    cfg = AccountConfig(
        github_username=username,
        git_name=git_name,
        git_email=git_email,
        blueprint_repo=blueprint_repo,
        linked_at=datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        auth_mode="gh-cli",
    )
    save_account_config(cfg, resolve_account_path(persist_dir))

    runner.run(["git", "config", "--global", "user.name", git_name])
    runner.run(["git", "config", "--global", "user.email", git_email])
    return cfg


def unlink_account(persist_dir: Path = DEFAULT_PERSIST_MOUNT) -> bool:
    """Delete the linked account file; ``True`` when one was removed."""

    target = resolve_account_path(persist_dir)
    try:
        target.unlink()
    except FileNotFoundError:
        return False
    return True

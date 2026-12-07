"""Tests for the GitHub blueprint sync, project viewer and account link."""

from __future__ import annotations

import stat
import tempfile
import unittest
from pathlib import Path
from typing import Mapping, Sequence

from ephemeros.config import CredentialLeakError, load_account_config
from ephemeros.github_sync import (
    GitRepoStatus,
    GitHubSyncError,
    RepoExistsError,
    RepoSummary,
    assert_no_secrets_in_repo,
    clone_repo,
    get_repo_status,
    link_account,
    list_repos,
    pull_blueprint,
    push_blueprint,
    unlink_account,
)
from ephemeros.runner import CommandError, CommandResult, EphemerosError


class ScriptedRunner:
    """Returns canned results keyed by the joined argv; records history."""

    def __init__(self, scripts: Mapping[str, tuple[int, str, str]] | None = None) -> None:
        self.scripts = dict(scripts or {})
        self.history: list[tuple[str, ...]] = []

    def run(
        self,
        argv: Sequence[str],
        *,
        cwd: Path | None = None,
        env: Mapping[str, str] | None = None,
        check: bool = True,
        input_text: str | None = None,
    ) -> CommandResult:
        command = tuple(str(part) for part in argv)
        self.history.append(command)
        code, stdout, stderr = self.scripts.get(" ".join(command), (0, "", ""))
        result = CommandResult(command, code, stdout, stderr)
        if check and code != 0:
            raise CommandError(result)
        return result


class SyncTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name).resolve()
        self.addCleanup(self._tmp.cleanup)

    def repo(self, name: str, **files: str) -> Path:
        root = self.tmp / name
        root.mkdir(parents=True, exist_ok=True)
        for rel, content in files.items():
            target = root / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(content, encoding="utf-8")
        return root


# --------------------------------------------------------------------------
# errors
# --------------------------------------------------------------------------


class ErrorTests(unittest.TestCase):
    def test_hierarchy_and_codes(self) -> None:
        base = GitHubSyncError("boom")
        self.assertIsInstance(base, EphemerosError)
        self.assertEqual(base.code, "GITHUB_SYNC_ERROR")

        exists = RepoExistsError("there")
        self.assertIsInstance(exists, GitHubSyncError)
        self.assertEqual(exists.code, "REPO_ALREADY_CLONED")

    def test_code_override(self) -> None:
        self.assertEqual(GitHubSyncError("x", code="CUSTOM").code, "CUSTOM")


# --------------------------------------------------------------------------
# secret scanner
# --------------------------------------------------------------------------


class AssertNoSecretsTests(SyncTestCase):
    def test_clean_repo_passes(self) -> None:
        root = self.repo("blueprint", **{"base.yaml": "version: 1\n", "README.md": "hi\n"})
        self.assertIsNone(assert_no_secrets_in_repo(root))

    def test_banned_filenames_are_caught(self) -> None:
        for index, rel in enumerate(
            [
                "account.yaml",
                ".env",
                ".env.local",
                "hosts.yml",
                "deploy/secret.txt",
                "github_token.txt",
                "tls/example.key",
                "tls/example.pem",
                ".ssh/id_rsa",
                ".ssh/id_ed25519.pub",
            ]
        ):
            with self.subTest(rel=rel):
                root = self.tmp / f"repo-{index}"
                target = root / rel
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text("nothing special inside\n", encoding="utf-8")
                with self.assertRaises(CredentialLeakError) as ctx:
                    assert_no_secrets_in_repo(root)
                self.assertEqual(ctx.exception.code, "SECRET_DETECTED")
                self.assertIn(rel, str(ctx.exception))

    def test_secret_contents_are_caught(self) -> None:
        cases = {
            "ghp": "token = ghp_" + "A" * 36 + "\n",
            "gho": "auth: gho_" + "b" * 36 + "\n",
            "github_pat": "PAT=github_pat_" + "1_" + "Z" * 30 + "\n",
            "private_key": "-----BEGIN OPENSSH PRIVATE KEY-----\nblob\n",
        }
        for label, content in cases.items():
            with self.subTest(label=label):
                root = self.repo(f"content-{label}", **{"notes.md": content})
                with self.assertRaises(CredentialLeakError) as ctx:
                    assert_no_secrets_in_repo(root)
                self.assertEqual(ctx.exception.code, "SECRET_DETECTED")

    def test_missing_directory_raises_sync_error(self) -> None:
        with self.assertRaises(GitHubSyncError) as ctx:
            assert_no_secrets_in_repo(self.tmp / "nope")
        self.assertEqual(ctx.exception.code, "REPO_NOT_FOUND")


# --------------------------------------------------------------------------
# pull / push
# --------------------------------------------------------------------------


class PullBlueprintTests(SyncTestCase):
    def test_pulls_existing_clone(self) -> None:
        blueprint = self.repo("blueprint")
        (blueprint / ".git").mkdir()
        runner = ScriptedRunner()
        result = pull_blueprint(blueprint, None, runner)
        self.assertTrue(result.ok)
        self.assertEqual(
            runner.history, [("git", "-C", str(blueprint), "pull", "--ff-only")]
        )

    def test_clones_when_url_given(self) -> None:
        blueprint = self.tmp / "persist" / "blueprint"
        runner = ScriptedRunner()
        pull_blueprint(blueprint, "git@github.com:alice/blueprint.git", runner)
        self.assertEqual(
            runner.history,
            [("git", "clone", "git@github.com:alice/blueprint.git", str(blueprint))],
        )
        self.assertTrue(blueprint.parent.is_dir())

    def test_requires_url_without_git(self) -> None:
        blueprint = self.tmp / "fresh" / "blueprint"
        with self.assertRaises(GitHubSyncError) as ctx:
            pull_blueprint(blueprint, None, ScriptedRunner())
        self.assertEqual(ctx.exception.code, "MISSING_BLUEPRINT_REPO")


class PushBlueprintTests(SyncTestCase):
    def test_dirty_repo_is_committed_and_pushed(self) -> None:
        blueprint = self.repo("blueprint", **{"base.yaml": "version: 1\n"})
        runner = ScriptedRunner(
            {f"git -C {blueprint} status --porcelain": (0, "?? base.yaml\n", "")}
        )
        push_blueprint(blueprint, "promote: base", runner)
        self.assertEqual(
            runner.history,
            [
                ("git", "-C", str(blueprint), "status", "--porcelain"),
                ("git", "-C", str(blueprint), "add", "-A"),
                ("git", "-C", str(blueprint), "commit", "-m", "promote: base"),
                ("git", "-C", str(blueprint), "push"),
            ],
        )

    def test_clean_repo_only_pushes(self) -> None:
        blueprint = self.repo("blueprint", **{"base.yaml": "version: 1\n"})
        (blueprint / ".git").mkdir()
        runner = ScriptedRunner()
        push_blueprint(blueprint, "noop", runner)
        self.assertEqual(
            runner.history,
            [
                ("git", "-C", str(blueprint), "status", "--porcelain"),
                ("git", "-C", str(blueprint), "push"),
            ],
        )

    def test_secret_aborts_before_any_mutation(self) -> None:
        blueprint = self.repo("blueprint", **{"base.yaml": "version: 1\n"})
        (blueprint / ".env").write_text("GITHUB_TOKEN=plaintext\n", encoding="utf-8")
        runner = ScriptedRunner(
            {f"git -C {blueprint} status --porcelain": (0, "?? .env\n", "")}
        )
        with self.assertRaises(CredentialLeakError) as ctx:
            push_blueprint(blueprint, "oops", runner)
        self.assertEqual(ctx.exception.code, "SECRET_DETECTED")
        self.assertEqual(runner.history, [])  # no status/add/commit/push at all

    def test_secret_in_content_aborts_before_any_mutation(self) -> None:
        blueprint = self.repo("blueprint", **{"notes.md": "ghp_" + "x" * 36 + "\n"})
        runner = ScriptedRunner()
        with self.assertRaises(CredentialLeakError):
            push_blueprint(blueprint, "oops", runner)
        self.assertEqual(runner.history, [])


# --------------------------------------------------------------------------
# local status
# --------------------------------------------------------------------------


class GetRepoStatusTests(SyncTestCase):
    def test_parses_branch_divergence_and_dirty_count(self) -> None:
        repo = self.repo("checkout")
        output = (
            "# branch.oid 662e3f9\n"
            "# branch.head main\n"
            "# branch.upstream origin/main\n"
            "# branch.ab +2 -1\n"
            "1 N... uv.nN 100644 100644 aaa bbb\0README.md\n"
            "? scratch.txt\n"
        )
        runner = ScriptedRunner({f"git -C {repo} status --porcelain=v2 --branch": (0, output, "")})
        status = get_repo_status(repo, runner)
        self.assertIsInstance(status, GitRepoStatus)
        self.assertEqual(status.path, repo)
        self.assertEqual(status.branch, "main")
        self.assertEqual(status.ahead, 2)
        self.assertEqual(status.behind, 1)
        self.assertEqual(status.dirty_count, 2)

    def test_detached_clean_without_upstream(self) -> None:
        repo = self.repo("detached")
        output = "# branch.oid 662e3f9\n# branch.head (detached)\n"
        runner = ScriptedRunner({f"git -C {repo} status --porcelain=v2 --branch": (0, output, "")})
        status = get_repo_status(repo, runner)
        self.assertEqual(status.branch, "(detached)")
        self.assertEqual(status.ahead, 0)
        self.assertEqual(status.behind, 0)
        self.assertEqual(status.dirty_count, 0)


# --------------------------------------------------------------------------
# project viewer
# --------------------------------------------------------------------------


class ListReposTests(SyncTestCase):
    GH_LIST = (
        "gh repo list --limit 50 --json "
        "name,nameWithOwner,description,isPrivate,defaultBranchRef,url"
    )
    REPOS_JSON = (
        "["
        '{"name": "dotfiles", "nameWithOwner": "alice/dotfiles",'
        ' "description": "my dots", "isPrivate": false,'
        ' "defaultBranchRef": {"name": "main"},'
        ' "url": "https://github.com/alice/dotfiles"},'
        '{"name": "scratch-repo", "nameWithOwner": "alice/scratch-repo",'
        ' "description": null, "isPrivate": true, "defaultBranchRef": null,'
        ' "url": "https://github.com/alice/scratch-repo"},'
        '{"name": "remote-only", "nameWithOwner": "alice/remote-only",'
        ' "description": "not cloned", "isPrivate": false,'
        ' "defaultBranchRef": {"name": "trunk"},'
        ' "url": "https://github.com/alice/remote-only"}'
        "]"
    )

    def _runner(self) -> ScriptedRunner:
        return ScriptedRunner({self.GH_LIST: (0, self.REPOS_JSON, "")})

    def test_enriches_with_local_persist_and_scratch(self) -> None:
        projects = self.tmp / "projects"
        scratch = self.tmp / "scratch"
        persist_repo = projects / "dotfiles"
        scratch_repo = scratch / "scratch-repo"
        persist_repo.mkdir(parents=True)
        (persist_repo / ".git").mkdir()
        scratch_repo.mkdir(parents=True)
        (scratch_repo / ".git").mkdir()

        runner = self._runner()
        runner.scripts[f"git -C {persist_repo} status --porcelain=v2 --branch"] = (
            0,
            "# branch.head main\n# branch.ab +3 -0\n1 N... xx 100644 100644 a b\0f\n",
            "",
        )
        runner.scripts[f"git -C {scratch_repo} status --porcelain=v2 --branch"] = (
            0,
            "# branch.head wip\n# branch.ab +0 -4\n? a\n? b\n",
            "",
        )

        summaries = list_repos(projects, scratch, runner, limit=50)
        self.assertEqual(len(summaries), 3)
        self.assertIsInstance(summaries[0], RepoSummary)
        self.assertEqual(
            runner.history[0],
            (
                "gh", "repo", "list", "--limit", "50", "--json",
                "name,nameWithOwner,description,isPrivate,defaultBranchRef,url",
            ),
        )

        dotfiles, scratchy, remote = summaries
        self.assertEqual(dotfiles.local_location, "persist")
        self.assertEqual(dotfiles.local_path, str(persist_repo))
        self.assertEqual(dotfiles.git_branch, "main")
        self.assertEqual(dotfiles.dirty_count, 1)
        self.assertEqual(dotfiles.open_prs, None)  # counts are opt-in
        self.assertEqual(scratchy.local_location, "scratch")
        self.assertEqual(scratchy.git_branch, "wip")
        self.assertEqual(scratchy.dirty_count, 2)
        self.assertTrue(scratchy.is_private)
        self.assertEqual(scratchy.default_branch, "")
        self.assertEqual(remote.local_location, "none")
        self.assertIsNone(remote.local_path)
        self.assertIsNone(remote.git_branch)
        self.assertEqual(remote.dirty_count, 0)

    def test_include_counts_fills_pr_and_issue_numbers(self) -> None:
        projects = self.tmp / "projects"
        scratch = self.tmp / "scratch"
        runner = self._runner()
        runner.scripts["gh pr list --repo alice/dotfiles --state open --json number"] = (
            0,
            '[{"number": 4}, {"number": 9}]',
            "",
        )
        runner.scripts["gh issue list --repo alice/dotfiles --state open --json number"] = (
            0,
            '[{"number": 1}]',
            "",
        )
        # a failing lookup must degrade to None thanks to check=False
        runner.scripts["gh pr list --repo alice/scratch-repo --state open --json number"] = (
            1,
            "",
            "gh: could not resolve repository",
        )

        summaries = list_repos(projects, scratch, runner, include_counts=True, limit=50)
        dotfiles, scratchy, remote = summaries
        self.assertEqual(dotfiles.open_prs, 2)
        self.assertEqual(dotfiles.open_issues, 1)
        self.assertIsNone(scratchy.open_prs)
        self.assertEqual(scratchy.open_issues, 0)
        self.assertEqual(remote.open_prs, 0)
        self.assertEqual(remote.open_issues, 0)

    def test_invalid_json_raises_sync_error(self) -> None:
        runner = ScriptedRunner({ListReposTests.GH_LIST: (0, "not json", "")})
        with self.assertRaises(GitHubSyncError) as ctx:
            list_repos(self.tmp / "p", self.tmp / "s", runner, limit=50)
        self.assertEqual(ctx.exception.code, "GH_OUTPUT_INVALID")


# --------------------------------------------------------------------------
# clone
# --------------------------------------------------------------------------


class CloneRepoTests(SyncTestCase):
    def test_permanent_goes_to_projects_dir(self) -> None:
        projects = self.tmp / "projects"
        scratch = self.tmp / "scratch"
        runner = ScriptedRunner()
        dst = clone_repo("alice/dotfiles", permanent=True, projects_dir=projects, scratch_dir=scratch, runner=runner)
        self.assertEqual(dst, projects / "dotfiles")
        self.assertEqual(runner.history, [("gh", "repo", "clone", "alice/dotfiles", str(dst))])
        self.assertTrue(projects.is_dir())

    def test_ephemeral_goes_to_scratch_dir(self) -> None:
        projects = self.tmp / "projects"
        scratch = self.tmp / "scratch"
        runner = ScriptedRunner()
        dst = clone_repo(
            "alice/experiment", permanent=False, projects_dir=projects, scratch_dir=scratch, runner=runner
        )
        self.assertEqual(dst, scratch / "experiment")
        self.assertEqual(
            runner.history, [("gh", "repo", "clone", "alice/experiment", str(dst))]
        )

    def test_non_empty_destination_raises(self) -> None:
        projects = self.tmp / "projects"
        existing = projects / "dotfiles"
        existing.mkdir(parents=True)
        (existing / "README.md").write_text("hi\n", encoding="utf-8")
        runner = ScriptedRunner()
        with self.assertRaises(RepoExistsError) as ctx:
            clone_repo(
                "alice/dotfiles",
                permanent=True,
                projects_dir=projects,
                scratch_dir=self.tmp / "scratch",
                runner=runner,
            )
        self.assertEqual(ctx.exception.code, "REPO_ALREADY_CLONED")
        self.assertEqual(runner.history, [])

    def test_empty_destination_is_allowed(self) -> None:
        projects = self.tmp / "projects"
        (projects / "dotfiles").mkdir(parents=True)
        dst = clone_repo(
            "alice/dotfiles",
            permanent=True,
            projects_dir=projects,
            scratch_dir=self.tmp / "scratch",
            runner=ScriptedRunner(),
        )
        self.assertEqual(dst, projects / "dotfiles")

    def test_rejects_traversal_and_malformed_names(self) -> None:
        for bad in ("alice", "../evil", "alice/../bob", "..", "alice/repo/extra", "a b/c", ""):
            with self.subTest(bad=bad):
                with self.assertRaises(GitHubSyncError) as ctx:
                    clone_repo(
                        bad,
                        permanent=True,
                        projects_dir=self.tmp / "projects",
                        scratch_dir=self.tmp / "scratch",
                        runner=ScriptedRunner(),
                    )
                self.assertEqual(ctx.exception.code, "INVALID_REPO_NAME")


# --------------------------------------------------------------------------
# account link
# --------------------------------------------------------------------------


class LinkAccountTests(SyncTestCase):
    def test_saves_outside_git_with_0600_and_sets_identity(self) -> None:
        persist = self.tmp / "persist"
        persist.mkdir()
        runner = ScriptedRunner()
        cfg = link_account("alice", "Alice", "alice@example.com", "alice/blueprint", runner, persist_dir=persist)

        target = persist / ".state" / "account.yaml"
        self.assertTrue(target.is_file())
        self.assertEqual(stat.S_IMODE(target.stat().st_mode), 0o600)

        raw = target.read_text(encoding="utf-8")
        self.assertNotIn("ghp_", raw)
        self.assertNotIn("token", raw.lower())
        self.assertEqual(load_account_config(target), cfg)
        self.assertEqual(cfg.auth_mode, "gh-cli")
        self.assertTrue(cfg.linked_at)

        self.assertEqual(
            runner.history,
            [
                ("gh", "auth", "status"),
                ("git", "config", "--global", "user.name", "Alice"),
                ("git", "config", "--global", "user.email", "alice@example.com"),
            ],
        )

    def test_verify_gh_disabled_skips_auth_probe(self) -> None:
        persist = self.tmp / "persist"
        persist.mkdir()
        runner = ScriptedRunner()
        link_account(
            "alice", "Alice", "alice@example.com", "alice/blueprint", runner,
            persist_dir=persist, verify_gh=False,
        )
        self.assertNotIn(("gh", "auth", "status"), runner.history)
        self.assertEqual(len(runner.history), 2)

    def test_failed_gh_auth_writes_nothing(self) -> None:
        persist = self.tmp / "persist"
        persist.mkdir()
        runner = ScriptedRunner({"gh auth status": (1, "", "not logged in")})
        with self.assertRaises(CommandError):
            link_account("alice", "Alice", "a@b.c", "alice/blueprint", runner, persist_dir=persist)
        self.assertFalse((persist / ".state" / "account.yaml").exists())
        self.assertEqual(runner.history, [("gh", "auth", "status")])

    def test_refuses_persist_dir_inside_git_repo(self) -> None:
        repo = self.tmp / "repo"
        (repo / ".git").mkdir(parents=True)
        runner = ScriptedRunner()
        with self.assertRaises(CredentialLeakError) as ctx:
            link_account("alice", "Alice", "a@b.c", "alice/blueprint", runner, persist_dir=repo)
        self.assertEqual(ctx.exception.code, "TRACKED_ACCOUNT_PATH")
        self.assertFalse((repo / ".state" / "account.yaml").exists())


class UnlinkAccountTests(SyncTestCase):
    def test_removes_linked_account(self) -> None:
        persist = self.tmp / "persist"
        persist.mkdir()
        link_account(
            "alice", "Alice", "alice@example.com", "alice/blueprint", ScriptedRunner(),
            persist_dir=persist,
        )
        target = persist / ".state" / "account.yaml"
        self.assertTrue(target.is_file())
        self.assertTrue(unlink_account(persist))
        self.assertFalse(target.exists())
        self.assertFalse(unlink_account(persist))


if __name__ == "__main__":
    unittest.main()

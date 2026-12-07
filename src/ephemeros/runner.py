"""Command execution primitives.

Everything that shells out in ephemeros goes through :class:`CommandRunner`
so that ``--dry-run`` mode and tests can substitute a no-op implementation.
"""

from __future__ import annotations

import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Mapping, Protocol, Sequence, runtime_checkable

__all__ = [
    "CommandError",
    "CommandResult",
    "CommandRunner",
    "DryRunRunner",
    "EphemerosError",
    "SubprocessRunner",
]


@dataclass(frozen=True)
class CommandResult:
    """Outcome of a single command invocation."""

    argv: tuple[str, ...]
    returncode: int
    stdout: str
    stderr: str

    @property
    def ok(self) -> bool:
        return self.returncode == 0

    def __str__(self) -> str:
        return " ".join(self.argv)


class EphemerosError(Exception):
    """Base class for all ephemeros errors.

    ``code`` is a stable machine-readable identifier callers may branch on.
    """

    code: str = "EPHEMEROS_ERROR"

    def __init__(self, message: str = "", *, code: str | None = None) -> None:
        super().__init__(message)
        self.message = message
        if code is not None:
            self.code = code


class CommandError(EphemerosError):
    """Raised when a command exits non-zero (or cannot be spawned)."""

    code = "COMMAND_FAILED"

    def __init__(self, result: CommandResult, message: str | None = None) -> None:
        self.result = result
        if message is None:
            rendered = " ".join(result.argv)
            message = f"command failed with exit code {result.returncode}: {rendered}"
            detail = result.stderr.strip()
            if detail:
                message = f"{message}\n{detail}"
        super().__init__(message, code=self.code)


@runtime_checkable
class CommandRunner(Protocol):
    """Protocol implemented by every command executor."""

    def run(
        self,
        argv: Sequence[str],
        *,
        cwd: Path | None = None,
        env: Mapping[str, str] | None = None,
        check: bool = True,
        input_text: str | None = None,
    ) -> CommandResult:  # pragma: no cover - protocol definition
        ...


class SubprocessRunner:
    """Run commands with :mod:`subprocess`, optionally in dry-run mode."""

    def __init__(self, *, dry_run: bool = False) -> None:
        self.dry_run = dry_run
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

        if self.dry_run:
            return CommandResult(command, 0, "", "")

        try:
            completed = subprocess.run(
                list(command),
                cwd=cwd,
                env=dict(env) if env is not None else None,
                capture_output=True,
                text=True,
                input=input_text,
                check=False,
            )
        except FileNotFoundError as exc:
            result = CommandResult(command, 127, "", str(exc))
            if check:
                raise CommandError(result) from exc
            return result

        result = CommandResult(
            command,
            completed.returncode,
            completed.stdout or "",
            completed.stderr or "",
        )
        if check and result.returncode != 0:
            raise CommandError(result)
        return result


class DryRunRunner(SubprocessRunner):
    """Convenience runner that never executes anything."""

    def __init__(self) -> None:
        super().__init__(dry_run=True)

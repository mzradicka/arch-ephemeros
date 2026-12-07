"""Arch Ephemeros - ephemeral Arch Linux workstations with persistent state."""

from __future__ import annotations

from .runner import (
    CommandError,
    CommandResult,
    CommandRunner,
    DryRunRunner,
    EphemerosError,
    SubprocessRunner,
)

__version__ = "0.2.0"
__title__ = "arch-ephemeros"
__license__ = "MIT"
__author__ = "arch-ephemeros contributors"

__all__ = [
    "__author__",
    "__license__",
    "__title__",
    "__version__",
    "CommandError",
    "CommandResult",
    "CommandRunner",
    "DryRunRunner",
    "EphemerosError",
    "SubprocessRunner",
]

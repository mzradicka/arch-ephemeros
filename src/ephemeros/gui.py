"""``ephemeros-ui``: the PySide6 desktop control center for ephemeros.

The GUI is deliberately thin: every operation is delegated to
:mod:`ephemeros.cli` through :class:`CliBridge`, which shells out to
``ephemeros-ctl --json <subcommand>`` and parses the strict envelope
contract (``{"ok": ..., "data"|"error"}``). Subcommands that mutate
system state (:data:`PRIVILEGED_SUBCOMMANDS`, plus the two-token
:data:`_PRIVILEGED_PAIRS` such as ``sddm switch``, ``session switch``,
``pkg promote`` or ``theme apply``) are transparently prefixed with
``pkexec`` for unprivileged users; the matching polkit rule lives in
``system/polkit``. Read-only verbs (``status``, ``diff``, ``dots apply``,
``dots reset``, ``pkg diff``, ``theme list``/``theme status``,
``github status``, ``repo list``) never escalate.

The window is organized as a left navigation rail with five spacious
sections (:attr:`MainWindow.SECTIONS`), a dismissible error banner, a
collapsible activity log drawer and a status bar. :func:`build_qss`
renders a modern Qt6 stylesheet from one of the four blueprint colour
palettes (:mod:`ephemeros.palettes`); the palette reported by
``ephemeros-ctl status`` (``themes.palette`` / ``base.theme_palette``)
is applied automatically on refresh and immediately when
``theme apply`` succeeds.

:class:`TutorialDialog` adds the four-page interactive welcome tour
(ephemeral vs permanent, sessions/dots/themes, shortcuts, save &
reset) with a persistent opt-out stored under ``@persist``
(``ephemeros-ctl tutorial enable|disable``).

CLI calls run on a :class:`QThreadPool` so the window never freezes;
:meth:`MainWindow.__init__` also accepts ``synchronous=True`` (used by
the test-suite) to execute every call inline and deterministically, and
``dots_launcher`` to inject the ``ephemeros-dots-settings`` spawn in
unit tests.
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
from datetime import datetime
from pathlib import Path
from string import Template
from typing import Any, Callable, Sequence

from PySide6.QtCore import QObject, QProcess, QRunnable, Qt, QThreadPool, Signal
from PySide6.QtWidgets import (
    QApplication,
    QCheckBox,
    QComboBox,
    QDialog,
    QFormLayout,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QMainWindow,
    QMenu,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QStackedWidget,
    QStyle,
    QStatusBar,
    QSystemTrayIcon,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from .cli import CLI_PROG, PACKAGE_KIND_CHOICES
from .config import (
    DEFAULT_BLUEPRINT_DIR,
    DEFAULT_PERSIST_MOUNT,
    GRUB_THEME_MODES,
    load_base_config,
    load_preset_config,
)
from .palettes import THEME_PALETTES, get_palette
from .runner import EphemerosError
from .sessions import list_sessions

__all__ = [
    "APP_NAME",
    "PRIVILEGED_SUBCOMMANDS",
    "CliBridge",
    "MainWindow",
    "TutorialDialog",
    "build_qss",
    "main",
]

APP_NAME = "Arch Ephemeros Control Center"

#: Name of the standalone dots editor the Sessions section can launch.
DOTS_SETTINGS_PROGRAM = "ephemeros-dots-settings"

#: ``ephemeros-ctl`` subcommands that mutate system state and therefore
#: need root (the GUI adds the ``pkexec`` prefix unless already uid 0).
#: ``pkg clean`` is privileged as well; ``pkg diff`` is not.
PRIVILEGED_SUBCOMMANDS = frozenset(
    {
        "reset",
        "schedule-reset",
        "rollback-golden",
        "bootloader",
        "persist",
        "update-golden",
    }
)

#: Two-token ``ephemeros-ctl`` invocations that also mutate system state.
#: Read-only pairs such as ``theme list`` / ``theme status`` stay here
#: deliberately *unlisted* so the GUI never escalates for a lookup.
_PRIVILEGED_PAIRS = frozenset(
    {
        ("pkg", "clean"),
        ("pkg", "promote"),
        ("sddm", "install"),
        ("sddm", "switch"),
        ("session", "switch"),
        ("theme", "apply"),
        ("tutorial", "enable"),
        ("tutorial", "disable"),
    }
)

#: SDDM greeter themes offered when the blueprint status carries none.
_SDDM_THEME_FALLBACK = ("astronaut", "qylock", "silent")

#: Desktop sessions offered when neither the system nor the blueprint declares any.
_FALLBACK_SESSIONS = ("hyprland", "niri", "plasma", "gnome")


# --------------------------------------------------------------------------
# CLI bridge
# --------------------------------------------------------------------------


class CliBridge:
    """Run ``ephemeros-ctl`` and unwrap its single-line ``--json`` envelope.

    *executor* is injectable (``argv -> (returncode, stdout, stderr)``) so
    tests and dry runs never touch the real system, root or the network.
    """

    def __init__(
        self,
        *,
        ctl_bin: str = CLI_PROG,
        config_dir: Path | None = None,
        persist_dir: Path | None = None,
        top_mount: Path | None = None,
        boot_dir: Path | None = None,
        executor: Callable[[list[str]], tuple[int, str, str]] | None = None,
    ) -> None:
        self.ctl_bin = str(ctl_bin)
        self.config_dir = Path(config_dir) if config_dir is not None else None
        self.persist_dir = Path(persist_dir) if persist_dir is not None else None
        self.top_mount = Path(top_mount) if top_mount is not None else None
        self.boot_dir = Path(boot_dir) if boot_dir is not None else None
        self.executor = executor

    def needs_root(self, subargs: Sequence[str]) -> bool:
        args = [str(part) for part in subargs]
        if not args:
            return False
        return args[0] in PRIVILEGED_SUBCOMMANDS or tuple(args[:2]) in _PRIVILEGED_PAIRS

    def build_argv(
        self, subargs: Sequence[str], *, requires_root: bool | None = None
    ) -> list[str]:
        """Assemble ``[pkexec] ctl [--global-flags] --json <subargs>``."""

        args = [str(part) for part in subargs]
        if not args:
            raise EphemerosError("no subcommand given", code="MISSING_ARGUMENT")
        needs_root = (
            self.needs_root(args) if requires_root is None else bool(requires_root)
        )
        argv: list[str] = []
        if needs_root and os.geteuid() != 0:
            argv.append("pkexec")
        argv.append(self.ctl_bin)
        for flag, value in (
            ("--config-dir", self.config_dir),
            ("--persist-dir", self.persist_dir),
            ("--top-mount", self.top_mount),
            ("--boot-dir", self.boot_dir),
        ):
            if value is not None:
                argv.extend([flag, str(value)])
        argv.append("--json")
        argv.extend(args)
        return argv

    def invoke(
        self, subargs: Sequence[str], *, requires_root: bool | None = None
    ) -> dict[str, Any]:
        """Execute the subcommand and return the envelope's ``data`` mapping."""

        argv = self.build_argv(subargs, requires_root=requires_root)
        if self.executor is not None:
            code, stdout, stderr = self.executor(argv)
        else:
            code, stdout, stderr = _run_subprocess(argv)
        return _parse_envelope(argv, int(code), str(stdout or ""), str(stderr or ""))


def _run_subprocess(argv: list[str]) -> tuple[int, str, str]:
    try:
        completed = subprocess.run(argv, capture_output=True, text=True, check=False)
    except OSError as exc:
        raise EphemerosError(
            f"cannot execute {argv[0] if argv else CLI_PROG}: {exc}",
            code="EXECUTION_FAILED",
        ) from exc
    return completed.returncode, completed.stdout or "", completed.stderr or ""


def _parse_envelope(
    argv: Sequence[str], code: int, stdout: str, stderr: str
) -> dict[str, Any]:
    for line in reversed(stdout.splitlines()):
        text = line.strip()
        if not text.startswith("{"):
            continue
        try:
            envelope = json.loads(text)
        except ValueError:
            continue
        if not isinstance(envelope, dict):
            continue
        if envelope.get("ok") is True:
            data = envelope.get("data")
            return data if isinstance(data, dict) else {"value": data}
        raise EphemerosError(
            str(envelope.get("error") or f"{' '.join(argv)} failed"),
            code=str(envelope.get("code") or "COMMAND_FAILED"),
        )
    detail = stderr.strip() or f"no JSON envelope from {' '.join(argv)} (exit {code})"
    raise EphemerosError(detail, code="INVALID_JSON" if code == 0 else "COMMAND_FAILED")


# --------------------------------------------------------------------------
# background task plumbing
# --------------------------------------------------------------------------


class _TaskSignals(QObject):
    """Per-task result channel (emitted from the worker thread)."""

    succeeded = Signal(object)
    failed = Signal(str, str)


class _CliTask(QRunnable):
    """Runs one :meth:`CliBridge.invoke` call off the GUI thread."""

    def __init__(self, bridge: CliBridge, subargs: list[str], signals: _TaskSignals):
        super().__init__()
        self._bridge = bridge
        self._subargs = subargs
        self.signals = signals

    def run(self) -> None:  # pragma: no cover - executed on the pool thread
        try:
            data = self._bridge.invoke(self._subargs)
        except EphemerosError as exc:
            self.signals.failed.emit(str(exc) or exc.__class__.__name__, str(exc.code))
        except Exception as exc:  # noqa: BLE001 - a worker must die loudly, not silently
            self.signals.failed.emit(str(exc) or exc.__class__.__name__, "UI_ERROR")
        else:
            self.signals.succeeded.emit(data)


# --------------------------------------------------------------------------
# adaptive multi-theme QSS engine
# --------------------------------------------------------------------------

#: Palette used whenever a status payload (or user) names an unknown id.
DEFAULT_UI_PALETTE = "nordic-frost"

_MONO_STACK = '"JetBrainsMono Nerd Font", "JetBrains Mono", "Fira Code", monospace'
_UI_STACK = '"Inter", "SF Pro Text", "Segoe UI", "Noto Sans", sans-serif'

_QSS_TEMPLATE = Template(
    """
/* ephemeros-qss:$palette_id ($title) */
QMainWindow, QDialog {
    background-color: $bg;
}
QWidget {
    color: $fg;
    font-family: $ui_stack;
    font-size: 14px;
    background-color: transparent;
}
QLabel {
    color: $fg;
    background-color: transparent;
}
QLabel[hint="true"] {
    color: $muted;
    font-size: 13px;
}
QLabel[cardTitle="true"] {
    color: $accent;
    font-size: 15px;
    font-weight: 700;
    letter-spacing: 0.4px;
}
QLabel[tutorialHeading="true"] {
    color: $accent;
    font-size: 21px;
    font-weight: 800;
}
QLabel[tutorialBody="true"] {
    color: $fg;
    font-size: 14px;
}
QLabel#app_title {
    font-size: 19px;
    font-weight: 800;
    color: $fg;
}
QLabel#app_subtitle {
    color: $muted;
    font-size: 12px;
}
QFrame#header_bar {
    background-color: $surface;
    border-bottom: 1px solid $border;
}
QFrame#card {
    background-color: $surface;
    border: 1px solid $border;
    border-radius: 14px;
}
QGroupBox {
    background-color: $surface;
    border: 1px solid $border;
    border-radius: 14px;
    margin-top: 14px;
    padding: 14px 12px 12px 12px;
    font-weight: 600;
}
QGroupBox::title {
    subcontrol-origin: margin;
    subcontrol-position: top left;
    left: 14px;
    top: 2px;
    color: $accent;
    font-weight: 700;
}
QFrame#error_banner {
    background-color: $banner_bg;
    border: 1px solid $danger;
    border-radius: 12px;
}
QLabel#error_banner_label {
    color: $banner_fg;
    font-weight: 600;
}
QPushButton#error_banner_dismiss_button {
    background-color: transparent;
    border: none;
    color: $banner_fg;
    font-weight: 700;
    padding: 4px 10px;
}
QPushButton#error_banner_dismiss_button:hover {
    background-color: $hover_surface;
    border-radius: 8px;
}
QLabel#pill_baseline, QLabel#pill_preset, QLabel#pill_palette, QLabel#pill_session {
    background-color: $pill_bg;
    color: $fg;
    border: 1px solid $border;
    border-radius: 11px;
    padding: 4px 12px;
    font-size: 12px;
    font-weight: 700;
}
QLabel#reset_pending_label, QLabel#baseline_value_label {
    color: $fg;
    font-weight: 600;
}
QListWidget#nav_rail {
    background-color: $surface;
    border: none;
    border-right: 1px solid $border;
    outline: 0;
}
QListWidget#nav_rail::item {
    padding: 15px 18px;
    border-left: 4px solid transparent;
    color: $muted;
    font-weight: 600;
}
QListWidget#nav_rail::item:hover {
    background-color: $hover_surface;
    color: $fg;
}
QListWidget#nav_rail::item:selected {
    background-color: $accent;
    color: $selected_fg;
    border-left: 4px solid $secondary;
}
QPushButton {
    background-color: $surface_alt;
    color: $fg;
    border: 1px solid $border;
    border-radius: 10px;
    padding: 8px 16px;
    font-weight: 600;
}
QPushButton:hover {
    background-color: $hover_button;
    border-color: $accent;
}
QPushButton:pressed {
    background-color: $accent;
    color: $selected_fg;
}
QPushButton:disabled {
    color: $muted;
    background-color: $surface;
    border-color: $border;
}
QPushButton[primary="true"] {
    background-color: $accent;
    color: $selected_fg;
    border: none;
}
QPushButton[primary="true"]:hover {
    background-color: $accent_hover;
}
QPushButton[primary="true"]:pressed {
    background-color: $secondary;
}
QPushButton[danger="true"] {
    background-color: $surface;
    color: $danger;
    border: 1px solid $danger;
}
QPushButton[danger="true"]:hover {
    background-color: $danger;
    color: $selected_fg;
}
QLineEdit, QComboBox {
    background-color: $input_bg;
    color: $fg;
    border: 1px solid $border;
    border-radius: 10px;
    padding: 7px 10px;
    selection-background-color: $accent;
    selection-color: $selected_fg;
}
QLineEdit:focus, QComboBox:focus {
    border: 1px solid $accent;
}
QLineEdit:disabled, QComboBox:disabled {
    color: $muted;
}
QComboBox::drop-down {
    border: none;
    width: 26px;
}
QComboBox QAbstractItemView {
    background-color: $surface;
    color: $fg;
    border: 1px solid $border;
    border-radius: 8px;
    selection-background-color: $accent;
    selection-color: $selected_fg;
    outline: 0;
}
QCheckBox {
    spacing: 8px;
    font-weight: 600;
    color: $fg;
}
QCheckBox::indicator {
    width: 18px;
    height: 18px;
    border-radius: 5px;
    border: 1px solid $border;
    background-color: $input_bg;
}
QCheckBox::indicator:checked {
    background-color: $accent;
    border: 1px solid $accent;
}
QListWidget, QTableWidget {
    background-color: $input_bg;
    alternate-background-color: $surface;
    color: $fg;
    border: 1px solid $border;
    border-radius: 10px;
    padding: 4px;
    outline: 0;
}
QListWidget::item {
    padding: 6px 8px;
    border-radius: 6px;
}
QListWidget::item:selected {
    background-color: $accent;
    color: $selected_fg;
}
QTableWidget::item {
    padding: 5px 8px;
    border: none;
}
QTableWidget::item:selected {
    background-color: $accent;
    color: $selected_fg;
}
QHeaderView::section {
    background-color: $surface_alt;
    color: $muted;
    border: none;
    padding: 6px 8px;
    font-weight: 700;
}
QTableCornerButton::section {
    background-color: $surface_alt;
    border: none;
}
QPlainTextEdit#log_drawer, QPlainTextEdit#dots_diff_view {
    font-family: $mono_stack;
    font-size: 13px;
    background-color: $editor_bg;
    color: $fg;
    border: 1px solid $border;
    border-radius: 10px;
    padding: 8px;
}
QPushButton#log_drawer_toggle {
    background-color: $surface;
    border: none;
    border-top: 1px solid $border;
    border-radius: 0;
    padding: 7px;
    color: $muted;
    font-weight: 700;
}
QPushButton#log_drawer_toggle:hover {
    background-color: $hover_surface;
    color: $fg;
}
QFrame[tutorialCard="true"] {
    background-color: $surface;
    border: 1px solid $border;
    border-radius: 16px;
}
QStatusBar {
    background-color: $surface;
    color: $muted;
    border-top: 1px solid $border;
}
QStatusBar::item {
    border: none;
}
QMenu {
    background-color: $surface;
    border: 1px solid $border;
    border-radius: 10px;
    padding: 6px;
}
QMenu::item {
    padding: 7px 28px 7px 18px;
    border-radius: 6px;
    color: $fg;
}
QMenu::item:selected {
    background-color: $accent;
    color: $selected_fg;
}
QMenu::separator {
    height: 1px;
    background-color: $border;
    margin: 6px 10px;
}
QToolTip {
    background-color: $surface_alt;
    color: $fg;
    border: 1px solid $border;
    padding: 6px;
}
QMessageBox {
    background-color: $bg;
}
QScrollBar:vertical {
    background: transparent;
    width: 10px;
    margin: 2px;
}
QScrollBar::handle:vertical {
    background: $border;
    border-radius: 5px;
    min-height: 24px;
}
QScrollBar::handle:vertical:hover {
    background: $accent;
}
QScrollBar:horizontal {
    background: transparent;
    height: 10px;
    margin: 2px;
}
QScrollBar::handle:horizontal {
    background: $border;
    border-radius: 5px;
    min-width: 24px;
}
QScrollBar::add-line, QScrollBar::sub-line {
    width: 0;
    height: 0;
}
QScrollBar::add-page, QScrollBar::sub-page {
    background: transparent;
}
"""
)


def build_qss(palette_id: str) -> str:
    """Qt6 stylesheet for one of the four blueprint palettes.

    Unknown or empty ids degrade cleanly to the house default
    ``nordic-frost``. ``editorial-light`` renders dark ink on ivory;
    the three dark palettes get luminous frosted surface contrast.
    """

    pid = palette_id if palette_id in THEME_PALETTES else DEFAULT_UI_PALETTE
    pal = get_palette(pid)
    if pal.is_light:
        hover_surface = pal.shift("surface", -0.06)
        hover_button = pal.shift("surface_alt", -0.05)
        input_bg = pal.mix("surface", "#ffffff", 0.55)
        editor_bg = pal.mix("bg", "#ffffff", 0.7)
        pill_bg = pal.mix("surface", "accent", 0.1)
        banner_fg = pal.danger
    else:
        hover_surface = pal.shift("surface", 0.1)
        hover_button = pal.shift("surface_alt", 0.12)
        input_bg = pal.shift("bg", 0.1)
        editor_bg = pal.shift("bg", 0.05)
        pill_bg = pal.mix("surface", "accent", 0.16)
        banner_fg = pal.shift("danger", 0.25)
    return _QSS_TEMPLATE.substitute(
        palette_id=pid,
        title=pal.title,
        ui_stack=_UI_STACK,
        mono_stack=_MONO_STACK,
        bg=pal.bg,
        surface=pal.surface,
        surface_alt=pal.surface_alt,
        border=pal.border,
        fg=pal.fg,
        muted=pal.muted,
        accent=pal.accent,
        accent_hover=pal.shift("accent", 0.18),
        secondary=pal.secondary,
        selected_fg=pal.selected_fg,
        danger=pal.danger,
        banner_bg=pal.mix("bg", "danger", 0.18),
        banner_fg=banner_fg,
        hover_surface=hover_surface,
        hover_button=hover_button,
        input_bg=input_bg,
        editor_bg=editor_bg,
        pill_bg=pill_bg,
    )


# --------------------------------------------------------------------------
# welcome / tutorial dialog
# --------------------------------------------------------------------------

#: ``(heading, rich-text body)`` per onboarding page (card 0..3).
_TUTORIAL_PAGES: tuple[tuple[str, str], ...] = (
    (
        "Ephemeral vs Permanent",
        "Every boot runs on a <b>disposable</b> snapshot pair. "
        "<b>@live-root</b> and <b>@live-home</b> are re-swapped from the "
        "pristine <b>@golden-root</b> / <b>@golden-home</b> baseline on "
        "every reboot, so stray packages, <tt>/etc</tt> edits and "
        "untracked files simply vanish &mdash; the machine heals itself."
        "<br><br>"
        "Anything that must survive lives under <b>@persist</b>: the "
        "blueprint repo, your dotfiles, GitHub projects and the reset "
        "handshake state. Promote a temporary package with "
        "<b>Packages &amp; Persist &rarr; Promote Package</b> "
        "(<tt>ephemeros-ctl pkg promote</tt>) or declare a permanent "
        "folder with <tt>persist add &lt;path&gt;</tt> &mdash; both land "
        "in the blueprint and survive every reset.",
    ),
    (
        "Sessions, ephemeros-dots &amp; Themes",
        "Presets bundle packages, dotfiles and services: <b>casual</b> "
        "(Hyprland + Niri), <b>work</b> (Plasma &amp; GNOME) and "
        "<b>focus-niri</b>. On the <b>Sessions &amp; Dots</b> page you "
        "hot-swap the running Hyprland/Niri dots with "
        "<tt>dots apply</tt> &mdash; no reboot &mdash; or press "
        "<b>Open ephemeros-dots Settings</b> to tweak the live dotfiles "
        "graphically (the same app the <tt>Super+Comma</tt> shortcut opens)."
        "<br><br>"
        "The <b>Themes &amp; Boot</b> page switches all four colour "
        "palettes (<i>nordic-frost</i>, <i>editorial-light</i>, "
        "<i>terracotta-warm</i>, <i>midnight-indigo</i>) via "
        "<tt>theme apply</tt>, picks the GRUB boot theme mode "
        "(<i>preset-sync</i> follows the active preset's palette, "
        "<i>unified</i> freezes one) and activates an anime SDDM greeter "
        "theme (<i>astronaut</i>, <i>qylock</i> or <i>silent</i> &mdash; "
        "missing themes are installed first).",
    ),
    (
        "Essential Shortcuts",
        "Every shipped session binds the same muscle memory:"
        "<br><br>"
        "&bull;&nbsp; <tt>Super+Return</tt> &mdash; terminal (kitty)<br>"
        "&bull;&nbsp; <tt>Super+D</tt> &mdash; app launcher<br>"
        "&bull;&nbsp; <tt>Super+B</tt> &mdash; web browser<br>"
        "&bull;&nbsp; <tt>Super+E</tt> &mdash; file manager<br>"
        "&bull;&nbsp; <tt>Super+Comma</tt> &mdash; ephemeros-dots Settings<br>"
        "&bull;&nbsp; <tt>Super+Shift+C</tt> &mdash; this Control Center<br>"
        "&bull;&nbsp; <tt>Super+Q</tt> &mdash; close window / workspace<br>"
        "&bull;&nbsp; <tt>Super+Escape</tt> &mdash; logout"
        "<br><br>"
        "Logout is safe by design: with <i>Auto-reset on Boot</i> enabled "
        "you always land on a freshly unwrapped golden snapshot.",
    ),
    (
        "Save Changes &amp; Reset",
        "Nothing you install is permanent until you declare it. Use this "
        "Control Center or the CLI directly &mdash; both speak the same "
        "<tt>ephemeros-ctl</tt> contract:"
        "<br><br>"
        "<tt>pkg promote &lt;name&gt; --kind pacman --target base</tt> "
        "&middot; <tt>persist add /data/vms</tt> &middot; "
        "<tt>schedule-reset --auto on</tt> (the <i>Auto-reset on Boot</i> "
        "toggle) &middot; <tt>reset golden --now</tt>"
        "<br><br>"
        "Tick <b>Don't show this tutorial at startup</b> and Finish to "
        "store the opt-out under @persist (<tt>tutorial disable</tt>); "
        "untick it again to re-arm the tour (<tt>tutorial enable</tt>). "
        "You can always reopen this tour from the Updates &amp; Sync page "
        "or with <tt>ephemeros-ui --tutorial</tt>.",
    ),
)


def _make_button(
    parent: QWidget,
    text: str,
    name: str,
    slot: Callable[[], None],
    *,
    kind: str = "",
) -> QPushButton:
    button = QPushButton(text, parent)
    button.setObjectName(name)
    if kind:
        button.setProperty(kind, True)
    button.clicked.connect(slot)
    setattr(parent, name, button)
    return button


class TutorialDialog(QDialog):
    """Four-page interactive welcome tour with a persistent opt-out.

    Finishing with *Don't show at startup* checked dispatches
    ``tutorial disable``; un-checking it again (when the tour was previously
    disabled) dispatches ``tutorial enable``. Both verbs are privileged, so
    the bridge prepends ``pkexec`` for unprivileged users. The dialog is
    styled with :func:`build_qss` so it matches the Control Center.
    """

    def __init__(
        self,
        bridge: CliBridge | None = None,
        *,
        initial_disabled: bool = False,
        synchronous: bool = False,
        palette_id: str = "",
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.bridge = bridge if bridge is not None else CliBridge()
        self._initial_disabled = bool(initial_disabled)
        self._synchronous = bool(synchronous)
        self._pool = QThreadPool(self)
        self._pending_tasks: set[_TaskSignals] = set()
        self.setObjectName("tutorial_dialog")
        self.setWindowTitle(f"{APP_NAME} — Welcome Tutorial")
        self.resize(860, 600)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(24, 24, 24, 20)
        layout.setSpacing(14)

        self.tutorial_pages = QStackedWidget(self)
        self.tutorial_pages.setObjectName("tutorial_pages")
        for index, (title, body) in enumerate(_TUTORIAL_PAGES):
            page = QWidget()
            page_layout = QVBoxLayout(page)
            page_layout.setContentsMargins(0, 0, 0, 0)
            card = QFrame(page)
            card.setObjectName(f"tutorial_card_{index}")
            card.setProperty("tutorialCard", True)
            card_layout = QVBoxLayout(card)
            card_layout.setContentsMargins(26, 22, 26, 22)
            card_layout.setSpacing(12)
            heading = QLabel(title, card)
            heading.setObjectName("tutorial_page_title")
            heading.setProperty("tutorialHeading", True)
            body_label = QLabel(body, card)
            body_label.setObjectName("tutorial_page_body")
            body_label.setProperty("tutorialBody", True)
            body_label.setWordWrap(True)
            body_label.setTextInteractionFlags(
                Qt.TextInteractionFlag.TextSelectableByMouse
            )
            card_layout.addWidget(heading)
            card_layout.addWidget(body_label)
            card_layout.addStretch(1)
            page_layout.addWidget(card, 1)
            self.tutorial_pages.addWidget(page)
        layout.addWidget(self.tutorial_pages, 1)

        footer = QHBoxLayout()
        self.tutorial_page_indicator = QLabel("", self)
        self.tutorial_page_indicator.setObjectName("tutorial_page_indicator")
        self.tutorial_page_indicator.setProperty("hint", True)
        footer.addWidget(self.tutorial_page_indicator)
        footer.addStretch(1)
        footer.addWidget(
            _make_button(self, "← Back", "tutorial_back_button", self._go_back)
        )
        footer.addWidget(
            _make_button(
                self, "Next →", "tutorial_next_button", self._go_next, kind="primary"
            )
        )
        footer.addWidget(
            _make_button(
                self, "Finish", "tutorial_finish_button", self._on_finish,
                kind="primary",
            )
        )
        layout.addLayout(footer)

        self.tutorial_status_label = QLabel("", self)
        self.tutorial_status_label.setObjectName("tutorial_status_label")
        self.tutorial_status_label.setWordWrap(True)
        layout.addWidget(self.tutorial_status_label)

        self.dont_show_again_check = QCheckBox(
            "Don't show this tutorial at startup", self
        )
        self.dont_show_again_check.setObjectName("dont_show_again_check")
        self.dont_show_again_check.setToolTip(
            "Persists to @persist via `ephemeros-ctl tutorial disable`; "
            "`tutorial enable` or `ephemeros-ui --tutorial` brings it back."
        )
        self.dont_show_again_check.setChecked(self._initial_disabled)
        layout.addWidget(self.dont_show_again_check)

        self.setStyleSheet(build_qss(palette_id or DEFAULT_UI_PALETTE))
        self._update_nav()

    # -- navigation -----------------------------------------------------------

    def _update_nav(self) -> None:
        index = self.tutorial_pages.currentIndex()
        last = self.tutorial_pages.count() - 1
        self.tutorial_back_button.setEnabled(index > 0)
        self.tutorial_next_button.setEnabled(index < last)
        dots = "  ".join(
            "●" if position == index else "○" for position in range(last + 1)
        )
        self.tutorial_page_indicator.setText(dots)

    def _go_back(self) -> None:
        self.tutorial_pages.setCurrentIndex(
            max(0, self.tutorial_pages.currentIndex() - 1)
        )
        self._update_nav()

    def _go_next(self) -> None:
        index = self.tutorial_pages.currentIndex()
        if index + 1 < self.tutorial_pages.count():
            self.tutorial_pages.setCurrentIndex(index + 1)
        self._update_nav()

    # -- finish ---------------------------------------------------------------

    def _on_finish(self) -> None:
        if self.dont_show_again_check.isChecked():
            self._dispatch(["tutorial", "disable"])
        elif self._initial_disabled:
            self._dispatch(["tutorial", "enable"])
        self.accept()

    def _dispatch(self, subargs: Sequence[str]) -> None:
        pretty = " ".join(str(part) for part in subargs)
        if self._synchronous:
            try:
                self.bridge.invoke(subargs)
            except EphemerosError as exc:
                self._show_error(str(exc) or exc.__class__.__name__, exc.code, pretty)
            return
        signals = _TaskSignals()
        signals.command_text = pretty
        task = _CliTask(self.bridge, [str(part) for part in subargs], signals)
        signals.succeeded.connect(self._on_task_done)
        signals.failed.connect(self._on_task_failed)
        self._pending_tasks.add(signals)
        self._pool.start(task)

    def _on_task_done(self, _data: Any) -> None:  # pragma: no cover - pool thread emit
        self._pending_tasks.discard(self.sender())

    def _on_task_failed(
        self, message: str, code: str
    ) -> None:  # pragma: no cover - pool thread emit
        sender = self.sender()
        self._pending_tasks.discard(sender)
        pretty = getattr(sender, "command_text", "") if sender is not None else ""
        self._show_error(message, code, pretty)

    def _show_error(self, message: str, code: str, pretty: str) -> None:
        suffix = f" ({CLI_PROG} {pretty})" if pretty else ""
        self.tutorial_status_label.setText(f"error[{code}]: {message}{suffix}")

    def closeEvent(self, event) -> None:  # noqa: N802 - Qt naming
        self._pool.clear()
        self._pool.waitForDone(3000)
        super().closeEvent(event)


# --------------------------------------------------------------------------
# main window
# --------------------------------------------------------------------------


class MainWindow(QMainWindow):
    """Five-section control center backed by :class:`CliBridge`.

    Layout: header bar, dismissible error banner, left navigation rail
    (:attr:`SECTIONS`), right stacked sections and a collapsible activity
    log drawer. The whole window is themed through :func:`build_qss`.
    """

    #: ``(nav label, page objectName)`` for the five rail rows, in order.
    SECTIONS: tuple[tuple[str, str], ...] = (
        ("◉  Overview", "section_overview"),
        ("⇄  Sessions & Dots", "section_sessions"),
        ("◈  Themes & Boot", "section_themes"),
        ("⊞  Packages & Persist", "section_packages"),
        ("↻  Updates & Sync", "section_updates"),
    )

    def __init__(
        self,
        bridge: CliBridge | None = None,
        *,
        synchronous: bool = False,
        dots_launcher: Callable[[], None] | None = None,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.bridge = bridge if bridge is not None else CliBridge()
        self._synchronous = bool(synchronous)
        self._dots_launcher = dots_launcher
        self._pool = QThreadPool(self)
        self._tray: QSystemTrayIcon | None = None
        self._quitting = False
        self._pending_tasks: set[_TaskSignals] = set()
        self._tutorial_disabled = False
        self._tutorial_dialog: TutorialDialog | None = None
        self._sddm_installed: dict[str, bool] = {}
        self._palette_id = DEFAULT_UI_PALETTE
        self._palette_override = ""
        self.setObjectName("main_window")
        self.setWindowTitle(APP_NAME)
        self.resize(1180, 780)
        self._build_ui()
        self._apply_qss(DEFAULT_UI_PALETTE)
        self._build_tray()
        self.refresh_all()

    # -- widget factories --------------------------------------------------

    def _button(
        self, text: str, name: str, slot: Callable[[], None], *, kind: str = ""
    ) -> QPushButton:
        return _make_button(self, text, name, slot, kind=kind)

    def _edit(self, name: str, placeholder: str) -> QLineEdit:
        edit = QLineEdit(self)
        edit.setObjectName(name)
        edit.setPlaceholderText(placeholder)
        setattr(self, name, edit)
        return edit

    @staticmethod
    def _card(title: str, parent: QWidget) -> tuple[QFrame, QVBoxLayout]:
        frame = QFrame(parent)
        frame.setObjectName("card")
        layout = QVBoxLayout(frame)
        layout.setContentsMargins(20, 16, 20, 18)
        layout.setSpacing(10)
        if title:
            heading = QLabel(title, frame)
            heading.setProperty("cardTitle", True)
            layout.addWidget(heading)
        return frame, layout

    @staticmethod
    def _hint(text: str, parent: QWidget) -> QLabel:
        label = QLabel(text, parent)
        label.setProperty("hint", True)
        label.setWordWrap(True)
        return label

    def _section_page(self, object_name: str) -> tuple[QWidget, QVBoxLayout]:
        page = QWidget()
        page.setObjectName(object_name)
        layout = QVBoxLayout(page)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(16)
        return page, layout

    # -- UI construction ---------------------------------------------------

    def _build_ui(self) -> None:
        central = QWidget(self)
        central.setObjectName("central_widget")
        root = QVBoxLayout(central)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)

        header = QFrame(central)
        header.setObjectName("header_bar")
        header_layout = QHBoxLayout(header)
        header_layout.setContentsMargins(24, 14, 24, 14)
        title = QLabel(APP_NAME, header)
        title.setObjectName("app_title")
        subtitle = QLabel(
            f"thin front-end for {CLI_PROG} — everything is scriptable", header
        )
        subtitle.setObjectName("app_subtitle")
        header_layout.addWidget(title)
        header_layout.addWidget(subtitle)
        header_layout.addStretch(1)
        header_layout.addWidget(
            self._button("Tutorial", "open_tutorial_button", self.show_tutorial)
        )
        root.addWidget(header)

        self.error_banner = QFrame(central)
        self.error_banner.setObjectName("error_banner")
        banner_layout = QHBoxLayout(self.error_banner)
        banner_layout.setContentsMargins(18, 8, 12, 8)
        self.error_banner_label = QLabel("", self.error_banner)
        self.error_banner_label.setObjectName("error_banner_label")
        self.error_banner_label.setWordWrap(True)
        banner_layout.addWidget(QLabel("⚠", self.error_banner))
        banner_layout.addWidget(self.error_banner_label, 1)
        banner_layout.addWidget(
            self._button(
                "Dismiss", "error_banner_dismiss_button", self._dismiss_error_banner
            )
        )
        self.error_banner.setVisible(False)
        root.addWidget(self.error_banner)

        body = QWidget(central)
        body_layout = QHBoxLayout(body)
        body_layout.setContentsMargins(0, 0, 0, 0)
        body_layout.setSpacing(0)

        self.nav_rail = QListWidget(body)
        self.nav_rail.setObjectName("nav_rail")
        self.nav_rail.setFixedWidth(250)
        self.nav_rail.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        for label, _page in self.SECTIONS:
            self.nav_rail.addItem(label)
        body_layout.addWidget(self.nav_rail)

        self.section_stack = QStackedWidget(body)
        self.section_stack.setObjectName("section_stack")
        self.section_stack.addWidget(self._build_overview_section())
        self.section_stack.addWidget(self._build_sessions_section())
        self.section_stack.addWidget(self._build_themes_section())
        self.section_stack.addWidget(self._build_packages_section())
        self.section_stack.addWidget(self._build_updates_section())
        body_layout.addWidget(self.section_stack, 1)

        root.addWidget(body, 1)

        self.log_drawer_toggle = QPushButton("▤  Show Activity Log ▾", central)
        self.log_drawer_toggle.setObjectName("log_drawer_toggle")
        self.log_drawer_toggle.setCheckable(True)
        self.log_drawer_toggle.toggled.connect(self._on_log_drawer_toggled)
        root.addWidget(self.log_drawer_toggle)

        self.log_drawer = QPlainTextEdit(central)
        self.log_drawer.setObjectName("log_drawer")
        self.log_drawer.setReadOnly(True)
        self.log_drawer.setMaximumHeight(180)
        self.log_drawer.setVisible(False)
        root.addWidget(self.log_drawer)

        self.nav_rail.currentRowChanged.connect(self.section_stack.setCurrentIndex)
        self.nav_rail.setCurrentRow(0)

        self.status_bar = QStatusBar(central)
        self.status_bar.setObjectName("status_bar")
        self.setStatusBar(self.status_bar)
        self.setCentralWidget(central)

    # -- section: Overview ---------------------------------------------------

    def _build_overview_section(self) -> QWidget:
        page, layout = self._section_page("section_overview")

        hero, hero_layout = self._card("System Status", page)
        pills = QHBoxLayout()
        pills.setSpacing(10)
        self.pill_baseline = QLabel("baseline: —", hero)
        self.pill_baseline.setObjectName("pill_baseline")
        self.pill_preset = QLabel("preset: —", hero)
        self.pill_preset.setObjectName("pill_preset")
        self.pill_palette = QLabel("palette: —", hero)
        self.pill_palette.setObjectName("pill_palette")
        self.pill_session = QLabel("session: —", hero)
        self.pill_session.setObjectName("pill_session")
        for pill in (self.pill_baseline, self.pill_preset, self.pill_palette, self.pill_session):
            pills.addWidget(pill)
        pills.addStretch(1)
        hero_layout.addLayout(pills)

        details = QHBoxLayout()
        details.addWidget(QLabel("Active baseline:", hero))
        self.baseline_value_label = QLabel("unknown", hero)
        self.baseline_value_label.setObjectName("baseline_value_label")
        details.addWidget(self.baseline_value_label)
        details.addSpacing(24)
        details.addWidget(QLabel("Scheduled reset:", hero))
        self.reset_pending_label = QLabel("(none)", hero)
        self.reset_pending_label.setObjectName("reset_pending_label")
        details.addWidget(self.reset_pending_label)
        details.addStretch(1)
        hero_layout.addLayout(details)
        layout.addWidget(hero)

        columns = QHBoxLayout()
        columns.setSpacing(16)
        temp_card, temp_layout = self._card("Temporary Packages", page)
        self.temp_packages_list = QListWidget(temp_card)
        self.temp_packages_list.setObjectName("temp_packages_list")
        self.temp_packages_list.setMaximumHeight(190)
        temp_layout.addWidget(self.temp_packages_list)
        temp_layout.addWidget(
            self._hint(
                "Installed but undeclared — wiped by the next reset unless "
                "promoted on the Packages & Persist page.",
                temp_card,
            )
        )
        columns.addWidget(temp_card, 1)

        dots_card, dots_layout = self._card("Dotfile Drift", page)
        self.dots_diff_view = QPlainTextEdit(dots_card)
        self.dots_diff_view.setObjectName("dots_diff_view")
        self.dots_diff_view.setReadOnly(True)
        self.dots_diff_view.setMaximumHeight(190)
        dots_layout.addWidget(self.dots_diff_view)
        dots_layout.addWidget(
            self._hint("Live preset, broken links and modified targets.", dots_card)
        )
        columns.addWidget(dots_card, 1)
        layout.addLayout(columns)

        actions, actions_layout = self._card("Quick Actions", page)
        row = QHBoxLayout()
        row.setSpacing(12)
        row.addWidget(
            self._button(
                "Refresh", "refresh_all_button", self.refresh_all, kind="primary"
            )
        )
        row.addWidget(
            self._button(
                "Live Reset Dots", "live_reset_dots_button", self._on_live_reset_dots
            )
        )
        row.addWidget(
            self._button(
                "Schedule Reset Now",
                "schedule_reset_now_button",
                self._on_schedule_reset_now,
            )
        )
        row.addStretch(1)
        row.addWidget(
            self._button(
                "Full Reset / Reboot", "full_reset_button", self._on_full_reset,
                kind="danger",
            )
        )
        actions_layout.addLayout(row)
        self.auto_reset_check = QCheckBox("Auto-reset on Boot", actions)
        self.auto_reset_check.setObjectName("auto_reset_check")
        self.auto_reset_check.setToolTip(
            "Every logout reboots into a fresh snapshot (schedule-reset --auto on/off)"
        )
        self.auto_reset_check.toggled.connect(self._on_auto_reset_toggled)
        actions_layout.addWidget(self.auto_reset_check)
        layout.addWidget(actions)

        layout.addStretch(1)
        return page

    # -- section: Sessions & Dots ---------------------------------------------

    def _build_sessions_section(self) -> QWidget:
        page, layout = self._section_page("section_sessions")

        session_card, session_layout = self._card("Desktop Session", page)
        row = QHBoxLayout()
        row.setSpacing(12)
        row.addWidget(QLabel("Session:", session_card))
        self.session_combo = QComboBox(session_card)
        self.session_combo.setObjectName("session_combo")
        self.session_combo.setToolTip(
            "Login session (session switch writes the SDDM/persist state and "
            "re-stows dots; an incompatible preset is auto-resolved)"
        )
        self._set_combo_data(self.session_combo, self._session_choices())
        row.addWidget(self.session_combo, 1)
        row.addWidget(
            self._button(
                "Switch Session", "switch_session_button", self._on_switch_session,
                kind="primary",
            )
        )
        session_layout.addLayout(row)
        session_layout.addWidget(
            self._hint(
                "Switching writes the login-manager default and re-stows the "
                "matching dots for the next session.",
                session_card,
            )
        )
        layout.addWidget(session_card)

        swap_card, swap_layout = self._card("Preset & Variant Hot-Swap", page)
        row = QHBoxLayout()
        row.setSpacing(12)
        row.addWidget(QLabel("Preset:", swap_card))
        self.preset_combo = QComboBox(swap_card)
        self.preset_combo.setObjectName("preset_combo")
        self.preset_combo.currentIndexChanged.connect(self._on_preset_changed)
        row.addWidget(self.preset_combo, 1)
        row.addWidget(QLabel("Variant:", swap_card))
        self.variant_combo = QComboBox(swap_card)
        self.variant_combo.setObjectName("variant_combo")
        self.variant_combo.setToolTip(
            "Shell variant declared in preset.yaml; leave on (preset default) "
            "to use the preset's own dot_packages"
        )
        self._populate_variants("")
        row.addWidget(self.variant_combo)
        swap_layout.addLayout(row)
        row = QHBoxLayout()
        row.setSpacing(12)
        row.addWidget(
            self._button("Hot Swap Dots", "hot_swap_button", self._on_hot_swap,
                         kind="primary")
        )
        row.addWidget(
            self._button(
                "Live Reset Dots",
                "dots_live_reset_button",
                self._on_live_reset_dots,
            )
        )
        row.addStretch(1)
        swap_layout.addLayout(row)
        layout.addWidget(swap_card)

        dots_card, dots_layout = self._card("ephemeros-dots", page)
        dots_layout.addWidget(
            self._hint(
                "Tune the live Hyprland / Niri configuration graphically: "
                "bars, wallpaper, keybinds and palette fragments are re-stowed "
                "on save. Shortcut: Super+Comma.",
                dots_card,
            )
        )
        row = QHBoxLayout()
        row.addWidget(
            self._button(
                "Open ephemeros-dots Settings",
                "launch_dots_settings_button",
                self._on_launch_dots_settings,
                kind="primary",
            )
        )
        row.addStretch(1)
        dots_layout.addLayout(row)
        layout.addWidget(dots_card)

        layout.addStretch(1)
        return page

    # -- section: Themes & Boot -------------------------------------------------

    def _build_themes_section(self) -> QWidget:
        page, layout = self._section_page("section_themes")

        palette_card, palette_layout = self._card("Colour Palette", page)
        row = QHBoxLayout()
        row.setSpacing(12)
        row.addWidget(QLabel("Palette:", palette_card))
        self.palette_combo = QComboBox(palette_card)
        self.palette_combo.setObjectName("palette_combo")
        self.palette_combo.setToolTip(
            "The four blueprint palettes; apply re-themes this window "
            "immediately and persists via theme apply"
        )
        self._set_combo_data(
            self.palette_combo,
            [(pal.title, pal.palette_id) for pal in THEME_PALETTES.values()],
            current=DEFAULT_UI_PALETTE,
        )
        row.addWidget(self.palette_combo, 1)
        row.addWidget(
            self._button(
                "Apply Palette", "apply_palette_button", self._on_apply_palette,
                kind="primary",
            )
        )
        palette_layout.addLayout(row)
        palette_layout.addWidget(
            self._hint(
                "editorial-light = ink on ivory · nordic-frost / terracotta-warm "
                "/ midnight-indigo = frosted dark. Unknown palettes fall back "
                "to nordic-frost.",
                palette_card,
            )
        )
        layout.addWidget(palette_card)

        grub_card, grub_layout = self._card("GRUB Boot Theme", page)
        row = QHBoxLayout()
        row.setSpacing(12)
        row.addWidget(QLabel("GRUB mode:", grub_card))
        self.grub_mode_combo = QComboBox(grub_card)
        self.grub_mode_combo.setObjectName("grub_mode_combo")
        self.grub_mode_combo.setToolTip(
            "preset-sync: boot theme follows the active preset's palette; "
            "unified: one frozen palette for every entry"
        )
        self._set_combo_data(
            self.grub_mode_combo,
            [(mode, mode) for mode in GRUB_THEME_MODES],
            current=GRUB_THEME_MODES[0],
        )
        row.addWidget(self.grub_mode_combo, 1)
        row.addWidget(
            self._button(
                "Apply GRUB Mode", "apply_grub_theme_button", self._on_apply_grub_mode
            )
        )
        grub_layout.addLayout(row)
        grub_layout.addWidget(
            self._hint(
                "In unified mode the selected palette is pinned via --palette.",
                grub_card,
            )
        )
        layout.addWidget(grub_card)

        sddm_card, sddm_layout = self._card("SDDM Anime Greeter", page)
        row = QHBoxLayout()
        row.setSpacing(12)
        row.addWidget(QLabel("SDDM theme:", sddm_card))
        self.sddm_theme_combo = QComboBox(sddm_card)
        self.sddm_theme_combo.setObjectName("sddm_theme_combo")
        self.sddm_theme_combo.setToolTip(
            "Anime greeter themes; a missing theme is installed before activation"
        )
        self._set_combo_data(
            self.sddm_theme_combo,
            [(name, name) for name in _SDDM_THEME_FALLBACK],
            current="astronaut",
        )
        row.addWidget(self.sddm_theme_combo, 1)
        row.addWidget(
            self._button(
                "Apply SDDM Theme", "apply_sddm_button", self._on_apply_sddm
            )
        )
        sddm_layout.addLayout(row)
        layout.addWidget(sddm_card)

        layout.addStretch(1)
        return page

    # -- section: Packages & Persist -----------------------------------------------

    def _build_packages_section(self) -> QWidget:
        page, layout = self._section_page("section_packages")

        perm_card, perm_layout = self._card(
            "Permanent Packages (base.yaml)", page
        )
        self.permanent_packages_list = QListWidget(perm_card)
        self.permanent_packages_list.setObjectName("permanent_packages_list")
        self.permanent_packages_list.setMaximumHeight(210)
        perm_layout.addWidget(self.permanent_packages_list)
        layout.addWidget(perm_card)

        promote_card, promote_layout = self._card("Promote & Clean", page)
        row = QHBoxLayout()
        row.setSpacing(12)
        self.package_name_edit = self._edit("package_name_edit", "package name")
        self.package_name_edit.returnPressed.connect(self._on_add_package)
        row.addWidget(self.package_name_edit, 1)
        self.package_kind_combo = QComboBox(promote_card)
        self.package_kind_combo.setObjectName("package_kind_combo")
        self.package_kind_combo.addItems(list(PACKAGE_KIND_CHOICES))
        row.addWidget(self.package_kind_combo)
        row.addWidget(
            self._button(
                "Promote Package", "add_package_button", self._on_add_package,
                kind="primary",
            )
        )
        row.addWidget(
            self._button(
                "Live Clean Temp Packages",
                "live_clean_button",
                self._on_live_clean,
            )
        )
        promote_layout.addLayout(row)
        promote_layout.addWidget(
            self._hint(
                "Promote writes pkg promote into the blueprint (privileged); "
                "Clean removes every installed-but-undeclared package.",
                promote_card,
            )
        )
        layout.addWidget(promote_card)

        path_card, path_layout = self._card(
            "Permanent Paths (survive resets via @persist)", page
        )
        row = QHBoxLayout()
        row.setSpacing(12)
        self.permanent_path_edit = self._edit(
            "permanent_path_edit", "/absolute/path/to/persist"
        )
        self.permanent_path_edit.returnPressed.connect(self._on_add_path)
        row.addWidget(self.permanent_path_edit, 1)
        row.addWidget(
            self._button(
                "Add Permanent Path", "add_path_button", self._on_add_path
            )
        )
        path_layout.addLayout(row)
        layout.addWidget(path_card)

        layout.addStretch(1)
        return page

    # -- section: Updates & Sync ----------------------------------------------------

    def _build_updates_section(self) -> QWidget:
        page, layout = self._section_page("section_updates")

        golden_card, golden_layout = self._card("Golden Snapshot & Blueprint", page)
        row = QHBoxLayout()
        row.setSpacing(12)
        row.addWidget(
            self._button(
                "Update Golden", "update_golden_button", self._on_update_golden,
                kind="primary",
            )
        )
        row.addWidget(
            self._button(
                "Roll Back Golden",
                "rollback_golden_button",
                self._on_rollback_golden,
                kind="danger",
            )
        )
        row.addWidget(
            self._button(
                "Pull Blueprint", "pull_blueprint_button", self._on_pull_blueprint
            )
        )
        row.addWidget(
            self._button(
                "Save & Push Blueprint",
                "push_blueprint_button",
                self._on_push_blueprint,
            )
        )
        row.addStretch(1)
        golden_layout.addLayout(row)
        layout.addWidget(golden_card)

        repos_card, repos_layout = self._card("GitHub Repositories", page)
        row = QHBoxLayout()
        row.addWidget(
            self._button(
                "Refresh Repos", "refresh_repos_button", self._on_refresh_repos
            ),
            0,
        )
        row.addStretch(1)
        repos_layout.addLayout(row)
        self.repos_table = QTableWidget(0, 5, repos_card)
        self.repos_table.setObjectName("repos_table")
        self.repos_table.setHorizontalHeaderLabels(
            ["Repo", "Branch", "Dirty", "PRs", "Issues"]
        )
        self.repos_table.horizontalHeader().setStretchLastSection(True)
        self.repos_table.verticalHeader().setVisible(False)
        repos_layout.addWidget(self.repos_table)
        row = QHBoxLayout()
        row.setSpacing(12)
        self.clone_repo_edit = self._edit(
            "clone_repo_edit", "owner/repo (or pick a row)"
        )
        row.addWidget(self.clone_repo_edit, 1)
        row.addWidget(
            self._button(
                "Clone Permanent (@persist/projects)",
                "clone_permanent_button",
                lambda: self._on_clone(permanent=True),
            )
        )
        row.addWidget(
            self._button(
                "Clone Temporary (~/scratch)",
                "clone_temporary_button",
                lambda: self._on_clone(permanent=False),
            )
        )
        repos_layout.addLayout(row)
        layout.addWidget(repos_card, 1)

        account_card, account_layout = self._card("GitHub Identity (local only)", page)
        form = QFormLayout(account_card)
        self.gh_username_edit = self._edit("gh_username_edit", "octocat")
        form.addRow("GitHub username:", self.gh_username_edit)
        self.git_name_edit = self._edit("git_name_edit", "Octo Cat")
        form.addRow("Git name:", self.git_name_edit)
        self.git_email_edit = self._edit("git_email_edit", "octocat@example.com")
        form.addRow("Git email:", self.git_email_edit)
        self.blueprint_repo_edit = self._edit(
            "blueprint_repo_edit", "octocat/blueprint"
        )
        form.addRow("Blueprint repo:", self.blueprint_repo_edit)
        account_layout.addLayout(form)
        row = QHBoxLayout()
        row.setSpacing(12)
        row.addWidget(
            self._button(
                "Link Account Locally",
                "link_account_button",
                self._on_link_account,
                kind="primary",
            )
        )
        row.addWidget(
            self._button("Unlink", "unlink_account_button", self._on_unlink_account)
        )
        row.addStretch(1)
        row.addWidget(
            self._button(
                "Open Tutorial", "show_tutorial_button", self.show_tutorial
            )
        )
        account_layout.addLayout(row)
        self.account_warning_label = QLabel(
            "Credentials never leave this machine: only the identity above is stored "
            "locally in @persist/.state/account.yaml (chmod 0600, outside the blueprint "
            "git repo). Tokens stay in the gh/ssh credential helpers.",
            account_card,
        )
        self.account_warning_label.setObjectName("account_warning_label")
        self.account_warning_label.setWordWrap(True)
        account_layout.addWidget(self.account_warning_label)
        layout.addWidget(account_card)

        return page

    # -- theming -----------------------------------------------------------------

    def _apply_qss(self, palette_id: str) -> str:
        """Theme the window (and any open tutorial) with ``palette_id``."""

        pid = palette_id if palette_id in THEME_PALETTES else DEFAULT_UI_PALETTE
        self._palette_id = pid
        self._palette_override = pid
        qss = build_qss(pid)
        self.setStyleSheet(qss)
        self.pill_palette.setText(f"palette: {THEME_PALETTES[pid].title}")
        index = self.palette_combo.findData(pid)
        if index >= 0:
            self.palette_combo.blockSignals(True)
            self.palette_combo.setCurrentIndex(index)
            self.palette_combo.blockSignals(False)
        if self._tutorial_dialog is not None:
            self._tutorial_dialog.setStyleSheet(qss)
        return qss

    # -- system tray ---------------------------------------------------------

    def _build_tray(self) -> None:
        if not QSystemTrayIcon.isSystemTrayAvailable():
            return
        tray = QSystemTrayIcon(self)
        tray.setObjectName("tray_icon")
        tray.setIcon(self.style().standardIcon(QStyle.StandardPixmap.SP_ComputerIcon))
        tray.setToolTip(APP_NAME)
        menu = self._tray_menu()
        tray.setContextMenu(menu)
        tray.activated.connect(self._on_tray_activated)
        tray.show()
        self._tray = tray

    def _tray_menu(self) -> QMenu:
        menu = QMenu(self)
        menu.setObjectName("tray_menu")
        menu.addAction("Show / Hide", self._toggle_from_tray)
        menu.addAction("Show Tutorial", self.show_tutorial)
        menu.addSeparator()
        menu.addAction("Live Reset Dots", self._on_live_reset_dots)
        menu.addAction("Full Reset / Reboot", self._on_full_reset)
        menu.addSeparator()
        menu.addAction("Quit", self.quit)
        return menu

    def show_tutorial(self) -> TutorialDialog:
        """Open the welcome tour from the header, the Updates page or the tray."""
        dialog = TutorialDialog(
            self.bridge,
            initial_disabled=self._tutorial_disabled,
            synchronous=self._synchronous,
            palette_id=self._palette_id,
            parent=self,
        )
        self._tutorial_dialog = dialog
        dialog.show()
        return dialog

    @property
    def tray_icon(self) -> QSystemTrayIcon | None:
        return self._tray

    def _on_tray_activated(self, reason: QSystemTrayIcon.ActivationReason) -> None:
        if reason in (
            QSystemTrayIcon.ActivationReason.Trigger,
            QSystemTrayIcon.ActivationReason.DoubleClick,
        ):
            self._toggle_from_tray()

    def _toggle_from_tray(self) -> None:
        if self.isVisible() and not self.isMinimized():
            self.hide()
        else:
            self.showNormal()
            self.raise_()
            self.activateWindow()

    def quit(self) -> None:
        self._quitting = True
        self.close()

    def closeEvent(self, event) -> None:  # noqa: N802 - Qt naming
        if self._tray is not None and not self._quitting:
            self.hide()
            event.ignore()
            return
        self._shutdown_pool()
        if self._tray is not None:
            self._tray.hide()
        super().closeEvent(event)

    def _shutdown_pool(self) -> None:
        self._pool.clear()
        if not self._pool.waitForDone(3000):  # pragma: no cover - defensive
            self._pool.waitForDone(30_000)

    # -- log drawer / error banner --------------------------------------------

    def _on_log_drawer_toggled(self, checked: bool) -> None:
        self.log_drawer.setVisible(checked)
        self.log_drawer_toggle.setText(
            "▤  Hide Activity Log ▴" if checked else "▤  Show Activity Log ▾"
        )

    def _log(self, text: str) -> None:
        stamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        self.log_drawer.appendPlainText(f"[{stamp}] {text}")

    def _dismiss_error_banner(self) -> None:
        self.error_banner.setVisible(False)

    # -- dispatch ------------------------------------------------------------

    def _dispatch(
        self,
        subargs: Sequence[str],
        on_success: Callable[[dict[str, Any]], Any] | None = None,
        *,
        requires_root: bool | None = None,
    ) -> Any:
        pretty = " ".join(str(part) for part in subargs)
        if self._synchronous:
            try:
                data = self.bridge.invoke(subargs, requires_root=requires_root)
            except EphemerosError as exc:
                self._report_error(str(exc) or exc.__class__.__name__, exc.code, pretty)
                return None
            return self._deliver(on_success, data, pretty)
        signals = _TaskSignals()
        signals.callback = on_success
        signals.command_text = pretty
        task = _CliTask(self.bridge, [str(part) for part in subargs], signals)
        signals.succeeded.connect(self._on_task_done)
        signals.failed.connect(self._on_task_failed)
        # Keep the per-task emitter alive until its queued result lands.
        self._pending_tasks.add(signals)
        self._pool.start(task)
        self._set_status(f"running: {CLI_PROG} {pretty}")
        self._log(f"running: {CLI_PROG} {pretty}")
        return None

    def _on_task_done(self, data: Any) -> None:  # pragma: no cover - pool thread emit
        sender = self.sender()
        self._pending_tasks.discard(sender)
        callback = getattr(sender, "callback", None) if sender is not None else None
        pretty = getattr(sender, "command_text", "") if sender is not None else ""
        self._deliver(callback, data, pretty)

    def _on_task_failed(
        self, message: str, code: str
    ) -> None:  # pragma: no cover - pool thread emit
        sender = self.sender()
        self._pending_tasks.discard(sender)
        pretty = getattr(sender, "command_text", "") if sender is not None else ""
        self._report_error(message, code, pretty)

    def _deliver(
        self,
        callback: Callable[[dict[str, Any]], Any] | None,
        data: dict[str, Any],
        pretty: str,
    ) -> Any:
        note = None
        if callback is not None:
            try:
                note = callback(data if isinstance(data, dict) else {"value": data})
            except EphemerosError as exc:
                self._report_error(str(exc) or exc.__class__.__name__, exc.code, pretty)
                return None
            except Exception as exc:  # noqa: BLE001 - a callback must not freeze the UI
                self._report_error(
                    str(exc) or exc.__class__.__name__, "UI_ERROR", pretty
                )
                return None
        text = str(note) if note else f"done: {CLI_PROG} {pretty}"
        self._set_status(text)
        self._log(text)
        self._dismiss_error_banner()
        return data

    def _report_error(self, message: str, code: str, pretty: str = "") -> None:
        suffix = f" ({CLI_PROG} {pretty})" if pretty else ""
        text = f"error[{code}]: {message}{suffix}"
        self._set_status(text)
        self.error_banner_label.setText(f"{message}{suffix}")
        self.error_banner.setVisible(True)
        self._log(text)

    def _set_status(self, text: str) -> None:
        self.status_bar.showMessage(text, 8000)

    def _confirm(self, question: str) -> bool:
        if self._synchronous:
            return True
        return (
            QMessageBox.question(self, APP_NAME, question)
            == QMessageBox.StandardButton.Yes
        )

    # -- refresh / populate ----------------------------------------------------

    def refresh_all(self) -> None:
        self._dispatch(["status"], on_success=self._populate_status)
        self.refresh_diff()

    def refresh_diff(self) -> None:
        self._dispatch(["diff"], on_success=self._populate_diff)
        self._reload_permanent_packages()

    def _populate_status(self, data: dict[str, Any]) -> None:
        btrfs = data.get("btrfs") or {}
        baseline = str(btrfs.get("active_baseline") or "unknown")
        self.baseline_value_label.setText(baseline)
        self.pill_baseline.setText(f"baseline: {baseline}")
        pending = btrfs.get("reset_target")
        self.reset_pending_label.setText(f"({pending})" if pending else "(none)")
        self._set_checked(self.auto_reset_check, bool(btrfs.get("auto_reset")))

        presets = [str(p) for p in btrfs.get("presets") or []]
        dots = data.get("dots") or {}
        active = str(dots.get("active_preset") or "")
        self._set_combo(self.preset_combo, presets, active)
        self.pill_preset.setText(f"preset: {active or 'none'}")
        available = [str(v) for v in dots.get("available_variants") or []]
        self._populate_variants(
            active,
            variants=sorted(set(available) | set(self._preset_variants(active))),
            keep=str(dots.get("active_variant") or ""),
        )

        links = dots.get("managed_links")
        if links is None:
            links = len(dots.get("active_links") or {})
        lines = [
            f"active preset: {active or 'none'}  (managed links: {links})",
            "broken links: " + _comma_join(dots.get("broken_links")),
            "modified targets: " + _comma_join(dots.get("modified_targets")),
        ]
        self.dots_diff_view.setPlainText("\n".join(lines))

        account = data.get("account") or {}
        if account.get("linked"):
            self.gh_username_edit.setText(str(account.get("github_username") or ""))
            self.blueprint_repo_edit.setText(str(account.get("blueprint_repo") or ""))

        # T19/T41 payload keys (tutorial/session/themes/palette) may be absent
        # in older status envelopes or test fixtures: degrade gracefully.
        self._tutorial_disabled = bool((data.get("tutorial") or {}).get("disabled"))

        active_session = str((data.get("session") or {}).get("active") or "")
        self.pill_session.setText(f"session: {active_session or '—'}")
        if active_session:
            index = self.session_combo.findData(active_session)
            if index < 0:
                self.session_combo.addItem(active_session, active_session)
                index = self.session_combo.count() - 1
            self.session_combo.setCurrentIndex(index)

        themes = data.get("themes") or {}
        grub_mode = str(themes.get("grub_mode") or "preset-sync")
        index = self.grub_mode_combo.findData(grub_mode)
        if index >= 0:
            self.grub_mode_combo.setCurrentIndex(index)

        palette = str(themes.get("palette") or "").strip() or self._palette_override
        self._apply_qss(palette or self._base_theme_palette())

        sddm_theme = str(themes.get("sddm_theme") or "astronaut")
        entries = (data.get("sddm") or {}).get("themes")
        if isinstance(entries, list) and entries:
            self._sddm_installed = {}
            pairs: list[tuple[str, str]] = []
            for entry in entries:
                entry = entry if isinstance(entry, dict) else {}
                name = str(entry.get("name") or "").strip()
                if not name:
                    continue
                self._sddm_installed[name] = bool(entry.get("installed"))
                pairs.append((name, name))
            if pairs:
                self._set_combo_data(self.sddm_theme_combo, pairs)
        index = self.sddm_theme_combo.findData(sddm_theme)
        if index >= 0:
            self.sddm_theme_combo.setCurrentIndex(index)
        else:
            self.sddm_theme_combo.addItem(sddm_theme, sddm_theme)
            self.sddm_theme_combo.setCurrentIndex(
                self.sddm_theme_combo.count() - 1
            )
            self._sddm_installed.setdefault(sddm_theme, True)

    def _populate_diff(self, data: dict[str, Any]) -> None:
        packages = data.get("packages") or {}
        self.temp_packages_list.clear()
        for kind, key in (
            ("pacman", "extra_pacman"),
            ("aur", "extra_aur"),
            ("flatpak", "extra_flatpak"),
        ):
            for name in sorted(str(item) for item in packages.get(key) or []):
                self.temp_packages_list.addItem(f"{name} ({kind})")

    def _reload_permanent_packages(self) -> None:
        self.permanent_packages_list.clear()
        base_path = (self.bridge.config_dir or DEFAULT_BLUEPRINT_DIR) / "base.yaml"
        try:
            cfg = load_base_config(base_path)
        except (EphemerosError, OSError):
            return
        for kind, names in (
            ("pacman", cfg.packages.pacman),
            ("aur", cfg.packages.aur),
            ("flatpak", cfg.packages.flatpak),
        ):
            for name in sorted(names):
                self.permanent_packages_list.addItem(f"{name} ({kind})")

    def _populate_repos(self, data: dict[str, Any]) -> None:
        repos = data.get("repos") or []
        self.repos_table.setRowCount(len(repos))
        for row, repo in enumerate(repos):
            repo = repo if isinstance(repo, dict) else {}
            branch = repo.get("git_branch") or repo.get("default_branch") or "-"
            cells = (
                str(repo.get("name_with_owner") or repo.get("name") or "-"),
                str(branch),
                str(int(repo.get("dirty_count") or 0)),
                _dash(repo.get("open_prs")),
                _dash(repo.get("open_issues")),
            )
            for column, text in enumerate(cells):
                item = QTableWidgetItem(text)
                item.setFlags(Qt.ItemFlag.ItemIsEnabled | Qt.ItemFlag.ItemIsSelectable)
                self.repos_table.setItem(row, column, item)

    @staticmethod
    def _set_checked(check: QCheckBox, value: bool) -> None:
        check.blockSignals(True)
        check.setChecked(value)
        check.blockSignals(False)

    @staticmethod
    def _set_combo(combo: QComboBox, items: list[str], current: str = "") -> None:
        combo.blockSignals(True)
        combo.clear()
        combo.addItems(items)
        if current and current in items:
            combo.setCurrentText(current)
        combo.blockSignals(False)

    @staticmethod
    def _set_combo_data(
        combo: QComboBox, pairs: Sequence[tuple[str, str]], current: str = ""
    ) -> None:
        combo.blockSignals(True)
        combo.clear()
        for text, data in pairs:
            combo.addItem(text, data)
        if current:
            index = combo.findData(current)
            if index >= 0:
                combo.setCurrentIndex(index)
        combo.blockSignals(False)

    # -- local blueprint lookups (never shell out to the CLI) ------------------

    def _preset_variants(self, preset: str) -> list[str]:
        preset = preset.strip()
        if not preset:
            return []
        directory = (self.bridge.config_dir or DEFAULT_BLUEPRINT_DIR) / "presets" / preset
        try:
            cfg = load_preset_config(directory)
        except (EphemerosError, OSError, ValueError):
            return []
        return sorted(str(key) for key in cfg.shell_variants)

    def _base_theme_palette(self) -> str:
        """``base.theme_palette`` from the local blueprint; never a CLI call."""

        base_path = (self.bridge.config_dir or DEFAULT_BLUEPRINT_DIR) / "base.yaml"
        try:
            cfg = load_base_config(base_path)
        except (EphemerosError, OSError, ValueError):
            return DEFAULT_UI_PALETTE
        return str(getattr(cfg, "theme_palette", "") or DEFAULT_UI_PALETTE)

    def _declared_sessions(self, preset: str) -> set[str] | None:
        """Sessions a preset declares (sessions, variants, default).

        ``None`` means the preset cannot be read locally or declares no
        restriction, so it must be treated as compatible with anything.
        """

        preset = preset.strip()
        if not preset:
            return None
        directory = (self.bridge.config_dir or DEFAULT_BLUEPRINT_DIR) / "presets" / preset
        try:
            cfg = load_preset_config(directory)
        except (EphemerosError, OSError, ValueError):
            return None
        declared = {str(s).strip() for s in cfg.sessions if str(s).strip()}
        for variant in cfg.shell_variants.values():
            if variant.session:
                declared.add(variant.session)
        if cfg.default_session:
            declared.add(cfg.default_session)
        return declared or None

    def _preset_supports_session(self, preset: str, session: str) -> bool:
        declared = self._declared_sessions(preset)
        return declared is None or session in declared

    def _resolve_compatible_preset(self, session: str) -> str:
        """First combo preset that declares *session*; '' when none does."""

        for index in range(self.preset_combo.count()):
            candidate = self.preset_combo.itemText(index).strip()
            if candidate and self._preset_supports_session(candidate, session):
                return candidate
        return ""

    def _session_choices(self) -> list[tuple[str, str]]:
        config_dir = Path(self.bridge.config_dir or DEFAULT_BLUEPRINT_DIR)
        persist_dir = Path(self.bridge.persist_dir or DEFAULT_PERSIST_MOUNT)
        try:
            sessions = list_sessions(config_dir, persist_dir)
        except (EphemerosError, OSError, ValueError):
            sessions = []
        choices = [
            (f"{info.id} ({info.session_type})", info.id) for info in sessions
        ]
        return choices or [(name, name) for name in _FALLBACK_SESSIONS]

    def _populate_variants(
        self,
        preset: str,
        *,
        variants: Sequence[str] | None = None,
        keep: str = "",
    ) -> None:
        if variants is None:
            variants = self._preset_variants(preset)
        names = [str(v) for v in variants if str(v).strip()]
        pairs = [("(preset default)", "")] + [(name, name) for name in names]
        current = keep if keep in names else ""
        self._set_combo_data(self.variant_combo, pairs, current=current)

    # -- Overview actions ------------------------------------------------------

    def _on_live_reset_dots(self) -> None:
        self._dispatch(["dots", "reset"], on_success=self._after_dots_change)

    def _after_dots_change(self, data: dict[str, Any]) -> str:
        self.refresh_all()
        return "dots reset: {} removed, {} relinked".format(
            len(data.get("removed") or []), len(data.get("linked") or [])
        )

    def _on_schedule_reset_now(self) -> None:
        self._dispatch(
            ["schedule-reset", "golden"], on_success=self._after_schedule_now
        )

    def _after_schedule_now(self, data: dict[str, Any]) -> str:
        self.refresh_all()
        return "golden reset scheduled for the next boot"

    def _on_full_reset(self) -> None:
        if not self._confirm(
            "Reset the live system to the golden baseline and reboot now?"
        ):
            self._set_status("full reset cancelled")
            return
        self._dispatch(["reset", "golden", "--now"])

    def _on_auto_reset_toggled(self, checked: bool) -> None:
        self._dispatch(
            ["schedule-reset", "--auto", "on" if checked else "off"],
            on_success=self._after_schedule_reset,
        )

    def _after_schedule_reset(self, data: dict[str, Any]) -> str:
        if "auto_reset" in data:
            self._set_checked(self.auto_reset_check, bool(data["auto_reset"]))
            return f"auto-reset {'enabled' if data['auto_reset'] else 'disabled'}"
        return "reset schedule updated"

    # -- Sessions actions -------------------------------------------------------

    def _on_launch_dots_settings(self) -> None:
        try:
            if self._dots_launcher is not None:
                self._dots_launcher()
                self._set_status(f"launched {DOTS_SETTINGS_PROGRAM}")
                return
            program = shutil.which(DOTS_SETTINGS_PROGRAM)
            if not program:
                self._report_error(
                    f"{DOTS_SETTINGS_PROGRAM} not found in PATH", "EXECUTION_FAILED"
                )
                return
            if not QProcess.startDetached(program):
                self._report_error(
                    f"could not start {DOTS_SETTINGS_PROGRAM}", "EXECUTION_FAILED"
                )
                return
            self._set_status(f"launched {DOTS_SETTINGS_PROGRAM}")
        except Exception as exc:  # noqa: BLE001 - a launcher failure is never fatal
            self._report_error(
                f"{DOTS_SETTINGS_PROGRAM} launch failed: {exc or exc.__class__.__name__}",
                "UI_ERROR",
            )

    # -- Themes actions ----------------------------------------------------------

    def _on_apply_palette(self) -> None:
        palette = str(
            self.palette_combo.currentData() or self.palette_combo.currentText()
        ).strip()
        if not palette:
            self._report_error("no palette selected", "MISSING_ARGUMENT")
            return
        self._dispatch(
            ["theme", "apply", palette],
            on_success=lambda data, chosen=palette: self._after_palette_apply(chosen),
        )

    def _after_palette_apply(self, palette: str) -> str:
        self._apply_qss(palette)  # re-theme immediately, not just after refresh
        self.refresh_all()
        return f"palette applied: {palette}"

    # -- Packages actions ----------------------------------------------------------

    def _on_live_clean(self) -> None:
        self._dispatch(["pkg", "clean"], on_success=self._after_pkg_clean)

    def _after_pkg_clean(self, data: dict[str, Any]) -> str:
        self.refresh_diff()
        return f"cleaned {len(data.get('removed') or [])} temp package(s)"

    def _on_add_package(self) -> None:
        name = self.package_name_edit.text().strip()
        if not name:
            self._report_error("enter a package name first", "MISSING_ARGUMENT")
            return
        self._dispatch(
            [
                "pkg",
                "promote",
                name,
                "--kind",
                self.package_kind_combo.currentText(),
                "--target",
                "base",
            ],
            on_success=self._after_promote,
        )

    def _after_promote(self, data: dict[str, Any]) -> str:
        self.package_name_edit.clear()
        self._reload_permanent_packages()
        target = data.get("target")
        return f"promoted to {target}" if target else "promoted"

    def _on_add_path(self) -> None:
        path = self.permanent_path_edit.text().strip()
        if not path.startswith("/"):
            self._report_error(
                "permanent path must be absolute", "INVALID_PERSIST_PATH"
            )
            return
        self._dispatch(["persist", "add", path], on_success=self._after_persist_add)

    def _after_persist_add(self, data: dict[str, Any]) -> str:
        self.permanent_path_edit.clear()
        binding = data.get("binding") or {}
        return f"persisting {binding.get('target_path', '')}".rstrip()

    def _on_preset_changed(self, index: int) -> None:
        if index >= 0:
            self._populate_variants(self.preset_combo.currentText().strip())

    def _on_hot_swap(self) -> None:
        preset = self.preset_combo.currentText().strip()
        if not preset:
            self._report_error("no preset selected", "MISSING_ARGUMENT")
            return
        subargs = ["dots", "apply", "--preset", preset]
        variant = str(self.variant_combo.currentData() or "").strip()
        if variant:
            subargs.extend(["--variant", variant])
        self._dispatch(subargs, on_success=self._after_dots_change)

    def _on_switch_session(self) -> None:
        session = str(
            self.session_combo.currentData() or self.session_combo.currentText()
        ).strip()
        if not session:
            self._report_error("no session selected", "MISSING_ARGUMENT")
            return
        preset = self.preset_combo.currentText().strip()
        if preset and not self._preset_supports_session(preset, session):
            # UX bug fix: never force an incompatible `--preset` on the
            # session switch; auto-resolve a compatible preset instead.
            resolved = self._resolve_compatible_preset(session)
            if resolved:
                self.preset_combo.setCurrentText(resolved)
                preset = resolved
                self._set_status(
                    f"preset does not declare {session}; switched to {resolved}"
                )
            else:
                preset = ""
                self._set_status(
                    f"no preset declares {session}; switching without --preset"
                )
        subargs = ["session", "switch", session]
        if preset:
            subargs.extend(["--preset", preset])
            variant = str(self.variant_combo.currentData() or "").strip()
            if variant:
                subargs.extend(["--variant", variant])
        self._dispatch(subargs, on_success=self._after_session_switch)

    def _after_session_switch(self, data: dict[str, Any]) -> str:
        self.refresh_all()
        session = data.get("session")
        return f"session switched to {session}" if session else "session switched"

    def _on_apply_sddm(self) -> None:
        theme = str(
            self.sddm_theme_combo.currentData() or self.sddm_theme_combo.currentText()
        ).strip()
        if not theme:
            self._report_error("no SDDM theme selected", "MISSING_ARGUMENT")
            return
        if self._sddm_installed.get(theme, True):
            self._dispatch(["sddm", "switch", theme], on_success=self._after_sddm)
            return
        self._dispatch(
            ["sddm", "install", theme],
            on_success=lambda data, theme=theme: self._after_sddm_install(theme),
        )

    def _after_sddm_install(self, theme: str) -> str:
        self._dispatch(["sddm", "switch", theme], on_success=self._after_sddm)
        return f"installed SDDM theme {theme}"

    def _after_sddm(self, data: dict[str, Any]) -> str:
        self.refresh_all()
        theme = data.get("theme")
        return f"SDDM theme: {theme}" if theme else "SDDM theme updated"

    def _on_apply_grub_mode(self) -> None:
        mode = str(
            self.grub_mode_combo.currentData() or self.grub_mode_combo.currentText()
        ).strip()
        if not mode:
            self._report_error("no GRUB theme mode selected", "MISSING_ARGUMENT")
            return
        subargs = ["bootloader", "theme", "--mode", mode]
        if mode == "unified":
            palette = str(
                self.palette_combo.currentData() or self.palette_combo.currentText()
            ).strip()
            if palette:
                subargs.extend(["--palette", palette])
        self._dispatch(subargs, on_success=self._after_grub_mode)

    def _after_grub_mode(self, data: dict[str, Any]) -> str:
        self.refresh_all()
        mode = data.get("mode")
        return f"GRUB theme mode: {mode}" if mode else "GRUB theme updated"

    # -- Updates actions -----------------------------------------------------------

    def _on_update_golden(self) -> None:
        self._dispatch(["update-golden"], on_success=self._after_update_golden)

    def _after_update_golden(self, data: dict[str, Any]) -> str:
        self.refresh_all()
        return "golden snapshot updated"

    def _on_rollback_golden(self) -> None:
        if not self._confirm("Roll the golden snapshot back to its previous pair?"):
            self._set_status("rollback cancelled")
            return
        self._dispatch(["rollback-golden"], on_success=self._after_update_golden)

    def _on_pull_blueprint(self) -> None:
        self._dispatch(
            ["blueprint", "pull"],
            on_success=lambda data: "blueprint pulled",
        )

    def _on_push_blueprint(self) -> None:
        self._dispatch(
            ["blueprint", "push", "-m", "gui: update blueprint"],
            on_success=lambda data: "blueprint pushed",
        )

    # -- GitHub actions -------------------------------------------------------------

    def _on_refresh_repos(self) -> None:
        self._dispatch(["github", "repos", "--counts"], on_success=self._populate_repos)

    def _current_repo_target(self) -> str | None:
        text = self.clone_repo_edit.text().strip()
        if text:
            return text
        row = self.repos_table.currentRow()
        if row >= 0:
            item = self.repos_table.item(row, 0)
            if item is not None and item.text():
                return item.text()
        return None

    def _on_clone(self, *, permanent: bool) -> None:
        repo = self._current_repo_target()
        if repo is None:
            self._report_error("no repository selected", "MISSING_ARGUMENT")
            return
        self._dispatch(
            ["github", "clone", repo, "--permanent" if permanent else "--scratch"],
            on_success=self._after_clone,
        )

    def _after_clone(self, data: dict[str, Any]) -> str:
        self._on_refresh_repos()
        path = data.get("path")
        return f"cloned to {path}" if path else "cloned"

    # -- Account actions ---------------------------------------------------------------

    def _on_link_account(self) -> None:
        values = {
            "--username": self.gh_username_edit.text().strip(),
            "--name": self.git_name_edit.text().strip(),
            "--email": self.git_email_edit.text().strip(),
            "--repo": self.blueprint_repo_edit.text().strip(),
        }
        missing = [flag for flag, value in values.items() if not value]
        if missing:
            self._report_error(f"requires {', '.join(missing)}", "MISSING_ARGUMENT")
            return
        subargs = ["link-account"]
        for flag, value in values.items():
            subargs.extend([flag, value])
        self._dispatch(subargs, on_success=self._after_link)

    def _after_link(self, data: dict[str, Any]) -> str:
        account = data.get("account") or {}
        user = account.get("github_username")
        return f"account linked as {user}" if user else "account linked locally"

    def _on_unlink_account(self) -> None:
        self._dispatch(["link-account", "--unlink"], on_success=self._after_unlink)

    def _after_unlink(self, data: dict[str, Any]) -> str:
        for edit in (
            self.gh_username_edit,
            self.git_name_edit,
            self.git_email_edit,
            self.blueprint_repo_edit,
        ):
            edit.clear()
        return "account unlinked" if data.get("unlinked") else "nothing to unlink"


def _comma_join(items: Any) -> str:
    values = [str(item) for item in items or []]
    return ", ".join(values) if values else "none"


def _dash(value: Any) -> str:
    return "-" if value is None else str(value)


# --------------------------------------------------------------------------
# entrypoint
# --------------------------------------------------------------------------


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="ephemeros-ui", description=APP_NAME)
    parser.add_argument(
        "--minimized",
        action="store_true",
        help="start hidden in the tray (or minimized when no tray is available)",
    )
    parser.add_argument(
        "--tray", action="store_true", help="start straight into the tray icon"
    )
    parser.add_argument(
        "--tutorial",
        action="store_true",
        help="open the interactive welcome tutorial",
    )
    parser.add_argument(
        "--tutorial-autostart",
        action="store_true",
        help="open the welcome tutorial unless disabled in @persist",
    )
    parser.add_argument("--config-dir", type=Path, default=None, help="blueprint directory")
    parser.add_argument("--persist-dir", type=Path, default=None, help="persistence mount")
    return parser


def _query_tutorial_disabled(bridge: CliBridge) -> bool:
    """``tutorial status`` lookup; unknown/broken state counts as enabled.

    A failing query must never swallow the first-boot onboarding, so errors
    degrade to ``False`` (tutorial enabled).
    """

    try:
        data = bridge.invoke(["tutorial", "status"])
    except EphemerosError:
        return False
    return bool(data.get("disabled")) if isinstance(data, dict) else False


def main(
    argv: Sequence[str] | None = None,
    *,
    tutorial_handler: Callable[[TutorialDialog], Any] | None = None,
) -> int:
    args = build_arg_parser().parse_args(
        [str(part) for part in (sys.argv[1:] if argv is None else argv)]
    )

    bridge = CliBridge(config_dir=args.config_dir, persist_dir=args.persist_dir)

    want_tutorial = bool(args.tutorial or args.tutorial_autostart)
    tutorial_disabled = False
    if want_tutorial:
        tutorial_disabled = _query_tutorial_disabled(bridge)
        if args.tutorial_autostart and tutorial_disabled:
            return 0  # opted out in @persist: no UI, no event loop

    app = QApplication.instance() or QApplication(sys.argv)
    app.setApplicationName("ephemeros-ui")
    app.setApplicationDisplayName(APP_NAME)
    app.setDesktopFileName("ephemeros-ui")

    window = MainWindow(bridge)
    if args.tray:
        window.hide()
    elif args.minimized:
        if window.tray_icon is None:
            window.showMinimized()
    else:
        window.show()
    if want_tutorial:
        dialog = TutorialDialog(
            bridge, initial_disabled=bool(tutorial_disabled), parent=window
        )
        if tutorial_handler is not None:
            tutorial_handler(dialog)
        elif args.tutorial:
            dialog.exec()
        else:
            dialog.show()
    return int(app.exec())


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())

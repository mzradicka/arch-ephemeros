"""``ephemeros-ui``: the PySide6 desktop control center for ephemeros.

The GUI is deliberately thin: every operation is delegated to
:mod:`ephemeros.cli` through :class:`CliBridge`, which shells out to
``ephemeros-ctl --json <subcommand>`` and parses the strict envelope
contract (``{"ok": ..., "data"|"error"}``). Subcommands that mutate
system state (:data:`PRIVILEGED_SUBCOMMANDS`, plus ``pkg clean``) are
transparently prefixed with ``pkexec`` for unprivileged users; the
matching polkit rule lives in ``system/polkit``.

CLI calls run on a :class:`QThreadPool` so the window never freezes;
:meth:`MainWindow.__init__` also accepts ``synchronous=True`` (used by
the test-suite) to execute every call inline and deterministically.
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any, Callable, Sequence

from PySide6.QtCore import QObject, QRunnable, Qt, QThreadPool, Signal
from PySide6.QtWidgets import (
    QApplication,
    QCheckBox,
    QComboBox,
    QFormLayout,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QMainWindow,
    QMenu,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QStyle,
    QStatusBar,
    QSystemTrayIcon,
    QTableWidget,
    QTableWidgetItem,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

from .cli import CLI_PROG, PACKAGE_KIND_CHOICES
from .config import DEFAULT_BLUEPRINT_DIR, load_base_config
from .runner import EphemerosError

__all__ = [
    "APP_NAME",
    "PRIVILEGED_SUBCOMMANDS",
    "CliBridge",
    "MainWindow",
    "main",
]

APP_NAME = "Arch Ephemeros Control Center"

#: ``ephemeros-ctl`` subcommands that mutate system state and therefore
#: need root (the GUI adds the ``pkexec`` prefix unless already uid 0).
#: ``pkg clean`` is privileged as well; ``pkg diff``/``pkg promote`` are not.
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

_PKG_CLEAN = ("pkg", "clean")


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
        return args[0] in PRIVILEGED_SUBCOMMANDS or tuple(args[:2]) == _PKG_CLEAN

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
# main window
# --------------------------------------------------------------------------


class MainWindow(QMainWindow):
    """Four-tab control center backed by :class:`CliBridge`."""

    def __init__(
        self,
        bridge: CliBridge | None = None,
        *,
        synchronous: bool = False,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.bridge = bridge if bridge is not None else CliBridge()
        self._synchronous = bool(synchronous)
        self._pool = QThreadPool(self)
        self._tray: QSystemTrayIcon | None = None
        self._quitting = False
        self._pending_tasks: set[_TaskSignals] = set()
        self.setObjectName("main_window")
        self.setWindowTitle(APP_NAME)
        self.resize(1000, 720)
        self._build_ui()
        self._build_tray()
        self.refresh_all()

    # -- widget factories --------------------------------------------------

    def _button(self, text: str, name: str, slot: Callable[[], None]) -> QPushButton:
        button = QPushButton(text, self)
        button.setObjectName(name)
        button.clicked.connect(slot)
        setattr(self, name, button)
        return button

    def _edit(self, name: str, placeholder: str) -> QLineEdit:
        edit = QLineEdit(self)
        edit.setObjectName(name)
        edit.setPlaceholderText(placeholder)
        setattr(self, name, edit)
        return edit

    # -- UI construction ---------------------------------------------------

    def _build_ui(self) -> None:
        central = QWidget(self)
        central.setObjectName("central_widget")
        root = QVBoxLayout(central)

        header = QHBoxLayout()
        header.addWidget(QLabel(f"<b>{APP_NAME}</b>", central))
        header.addStretch(1)
        header.addWidget(
            self._button("Refresh All", "refresh_all_button", self.refresh_all)
        )
        root.addLayout(header)

        self.tab_widget = QTabWidget(central)
        self.tab_widget.setObjectName("tab_widget")
        self.tab_widget.addTab(self._build_diff_tab(), "Live Diff & Reset")
        self.tab_widget.addTab(self._build_presets_tab(), "Base & Presets")
        self.tab_widget.addTab(self._build_github_tab(), "GitHub Project Viewer")
        self.tab_widget.addTab(self._build_account_tab(), "Local Account Link")
        root.addWidget(self.tab_widget)

        self.status_bar = QStatusBar(central)
        self.status_bar.setObjectName("status_bar")
        self.setStatusBar(self.status_bar)
        self.setCentralWidget(central)

    def _build_diff_tab(self) -> QWidget:
        tab = QWidget()
        tab.setObjectName("tab_diff")
        layout = QVBoxLayout(tab)

        baseline_box = QGroupBox("Active baseline", tab)
        row = QHBoxLayout(baseline_box)
        row.addWidget(QLabel("Baseline:", baseline_box))
        self.baseline_value_label = QLabel("unknown", baseline_box)
        self.baseline_value_label.setObjectName("baseline_value_label")
        row.addWidget(self.baseline_value_label)
        row.addWidget(QLabel("Scheduled reset:", baseline_box))
        self.reset_pending_label = QLabel("(none)", baseline_box)
        self.reset_pending_label.setObjectName("reset_pending_label")
        row.addWidget(self.reset_pending_label)
        row.addStretch(1)
        layout.addWidget(baseline_box)

        temp_box = QGroupBox("Temporary packages (installed, undeclared)", tab)
        self.temp_packages_list = QListWidget(temp_box)
        self.temp_packages_list.setObjectName("temp_packages_list")
        self.temp_packages_list.setMaximumHeight(140)
        box_layout = QVBoxLayout(temp_box)
        box_layout.addWidget(self.temp_packages_list)
        layout.addWidget(temp_box)

        dots_box = QGroupBox("Dotfile drift (temp dots)", tab)
        self.dots_diff_view = QPlainTextEdit(dots_box)
        self.dots_diff_view.setObjectName("dots_diff_view")
        self.dots_diff_view.setReadOnly(True)
        self.dots_diff_view.setMaximumHeight(120)
        box_layout = QVBoxLayout(dots_box)
        box_layout.addWidget(self.dots_diff_view)
        layout.addWidget(dots_box)

        actions_box = QGroupBox("Live actions", tab)
        box_layout = QVBoxLayout(actions_box)
        row = QHBoxLayout()
        row.addWidget(
            self._button(
                "Live Reset Dots", "live_reset_dots_button", self._on_live_reset_dots
            )
        )
        row.addWidget(
            self._button(
                "Live Clean Temp Packages",
                "live_clean_button",
                self._on_live_clean,
            )
        )
        self.full_reset_button = self._button(
            "Full Reset / Reboot", "full_reset_button", self._on_full_reset
        )
        self.full_reset_button.setStyleSheet("color: #b00020; font-weight: bold;")
        row.addWidget(self.full_reset_button)
        row.addStretch(1)
        box_layout.addLayout(row)
        self.auto_reset_check = QCheckBox("Auto-Reset on Reboot", actions_box)
        self.auto_reset_check.setObjectName("auto_reset_check")
        self.auto_reset_check.setToolTip(
            "Every logout reboots into a fresh snapshot (schedule-reset --auto on/off)"
        )
        self.auto_reset_check.toggled.connect(self._on_auto_reset_toggled)
        box_layout.addWidget(self.auto_reset_check)
        layout.addWidget(actions_box)

        layout.addStretch(1)
        return tab

    def _build_presets_tab(self) -> QWidget:
        tab = QWidget()
        tab.setObjectName("tab_presets")
        layout = QVBoxLayout(tab)

        permanent_box = QGroupBox("Permanent packages (base.yaml)", tab)
        self.permanent_packages_list = QListWidget(permanent_box)
        self.permanent_packages_list.setObjectName("permanent_packages_list")
        self.permanent_packages_list.setMaximumHeight(160)
        box_layout = QVBoxLayout(permanent_box)
        box_layout.addWidget(self.permanent_packages_list)
        layout.addWidget(permanent_box)

        pkg_box = QGroupBox("Add permanent package", tab)
        row = QHBoxLayout(pkg_box)
        self.package_name_edit = self._edit("package_name_edit", "package name")
        self.package_name_edit.returnPressed.connect(self._on_add_package)
        row.addWidget(self.package_name_edit)
        self.package_kind_combo = QComboBox(pkg_box)
        self.package_kind_combo.setObjectName("package_kind_combo")
        self.package_kind_combo.addItems(list(PACKAGE_KIND_CHOICES))
        row.addWidget(self.package_kind_combo)
        row.addWidget(
            self._button("Add Permanent Package", "add_package_button", self._on_add_package)
        )
        layout.addWidget(pkg_box)

        path_box = QGroupBox("Add permanent path (survives resets via @persist)", tab)
        row = QHBoxLayout(path_box)
        self.permanent_path_edit = self._edit(
            "permanent_path_edit", "/absolute/path/to/persist"
        )
        self.permanent_path_edit.returnPressed.connect(self._on_add_path)
        row.addWidget(self.permanent_path_edit)
        row.addWidget(
            self._button("Add Permanent Path", "add_path_button", self._on_add_path)
        )
        layout.addWidget(path_box)

        preset_box = QGroupBox("Preset switcher", tab)
        row = QHBoxLayout(preset_box)
        row.addWidget(QLabel("Preset:", preset_box))
        self.preset_combo = QComboBox(preset_box)
        self.preset_combo.setObjectName("preset_combo")
        row.addWidget(self.preset_combo, 1)
        row.addWidget(
            self._button(
                "Hot-Swap Live (No Reboot)", "hot_swap_button", self._on_hot_swap
            )
        )
        layout.addWidget(preset_box)

        row = QHBoxLayout()
        row.addWidget(
            self._button(
                "Save & Push Blueprint", "push_blueprint_button", self._on_push_blueprint
            )
        )
        row.addStretch(1)
        layout.addLayout(row)
        layout.addStretch(1)
        return tab

    def _build_github_tab(self) -> QWidget:
        tab = QWidget()
        tab.setObjectName("tab_github")
        layout = QVBoxLayout(tab)

        row = QHBoxLayout()
        row.addWidget(
            self._button("Refresh", "refresh_repos_button", self._on_refresh_repos), 0
        )
        row.addStretch(1)
        layout.addLayout(row)

        self.repos_table = QTableWidget(0, 5, tab)
        self.repos_table.setObjectName("repos_table")
        self.repos_table.setHorizontalHeaderLabels(["Repo", "Branch", "Dirty", "PRs", "Issues"])
        self.repos_table.horizontalHeader().setStretchLastSection(True)
        self.repos_table.verticalHeader().setVisible(False)
        layout.addWidget(self.repos_table)

        row = QHBoxLayout()
        self.clone_repo_edit = self._edit("clone_repo_edit", "owner/repo (or pick a row)")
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
        layout.addLayout(row)
        return tab

    def _build_account_tab(self) -> QWidget:
        tab = QWidget()
        tab.setObjectName("tab_account")
        layout = QVBoxLayout(tab)

        form_box = QGroupBox("GitHub identity", tab)
        form = QFormLayout(form_box)
        self.gh_username_edit = self._edit("gh_username_edit", "octocat")
        form.addRow("GitHub username:", self.gh_username_edit)
        self.git_name_edit = self._edit("git_name_edit", "Octo Cat")
        form.addRow("Git name:", self.git_name_edit)
        self.git_email_edit = self._edit("git_email_edit", "octocat@example.com")
        form.addRow("Git email:", self.git_email_edit)
        self.blueprint_repo_edit = self._edit("blueprint_repo_edit", "octocat/blueprint")
        form.addRow("Blueprint repo:", self.blueprint_repo_edit)
        layout.addWidget(form_box)

        row = QHBoxLayout()
        row.addWidget(
            self._button("Link Account Locally", "link_account_button", self._on_link_account)
        )
        row.addWidget(
            self._button("Unlink", "unlink_account_button", self._on_unlink_account)
        )
        row.addStretch(1)
        layout.addLayout(row)

        self.account_warning_label = QLabel(
            "Credentials never leave this machine: only the identity above is stored "
            "locally in @persist/.state/account.yaml (chmod 0600, outside the blueprint "
            "git repo). Tokens stay in the gh/ssh credential helpers.",
            tab,
        )
        self.account_warning_label.setObjectName("account_warning_label")
        self.account_warning_label.setWordWrap(True)
        self.account_warning_label.setStyleSheet("color: #8a6d00;")
        layout.addWidget(self.account_warning_label)
        layout.addStretch(1)
        return tab

    # -- system tray ---------------------------------------------------------

    def _build_tray(self) -> None:
        if not QSystemTrayIcon.isSystemTrayAvailable():
            return
        tray = QSystemTrayIcon(self)
        tray.setObjectName("tray_icon")
        tray.setIcon(self.style().standardIcon(QStyle.StandardPixmap.SP_ComputerIcon))
        tray.setToolTip(APP_NAME)
        menu = QMenu(self)
        menu.addAction("Show / Hide", self._toggle_from_tray)
        menu.addSeparator()
        menu.addAction("Live Reset Dots", self._on_live_reset_dots)
        menu.addAction("Full Reset / Reboot", self._on_full_reset)
        menu.addSeparator()
        menu.addAction("Quit", self.quit)
        tray.setContextMenu(menu)
        tray.activated.connect(self._on_tray_activated)
        tray.show()
        self._tray = tray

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
        self._set_status(str(note) if note else f"done: {CLI_PROG} {pretty}")
        return data

    def _report_error(self, message: str, code: str, pretty: str = "") -> None:
        suffix = f" ({CLI_PROG} {pretty})" if pretty else ""
        self._set_status(f"error[{code}]: {message}{suffix}")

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
        self._reload_permanent_packages()

    def refresh_diff(self) -> None:
        self._dispatch(["diff"], on_success=self._populate_diff)

    def _populate_status(self, data: dict[str, Any]) -> None:
        btrfs = data.get("btrfs") or {}
        self.baseline_value_label.setText(str(btrfs.get("active_baseline") or "unknown"))
        pending = btrfs.get("reset_target")
        self.reset_pending_label.setText(f"({pending})" if pending else "(none)")
        self._set_checked(self.auto_reset_check, bool(btrfs.get("auto_reset")))

        presets = [str(p) for p in btrfs.get("presets") or []]
        dots = data.get("dots") or {}
        active = str(dots.get("active_preset") or "")
        self._set_combo(self.preset_combo, presets, active)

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
        self._reload_permanent_packages()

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

    # -- tab_diff actions ------------------------------------------------------

    def _on_live_reset_dots(self) -> None:
        self._dispatch(["dots", "reset"], on_success=self._after_dots_change)

    def _after_dots_change(self, data: dict[str, Any]) -> str:
        self.refresh_all()
        return "dots reset: {} removed, {} relinked".format(
            len(data.get("removed") or []), len(data.get("linked") or [])
        )

    def _on_live_clean(self) -> None:
        self._dispatch(["pkg", "clean"], on_success=self._after_pkg_clean)

    def _after_pkg_clean(self, data: dict[str, Any]) -> str:
        self.refresh_diff()
        return f"cleaned {len(data.get('removed') or [])} temp package(s)"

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

    # -- tab_presets actions -----------------------------------------------------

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

    def _on_hot_swap(self) -> None:
        preset = self.preset_combo.currentText().strip()
        if not preset:
            self._report_error("no preset selected", "MISSING_ARGUMENT")
            return
        self._dispatch(["dots", "apply", "--preset", preset], on_success=self._after_dots_change)

    def _on_push_blueprint(self) -> None:
        self._dispatch(
            ["blueprint", "push", "-m", "gui: update blueprint"],
            on_success=lambda data: "blueprint pushed",
        )

    # -- tab_github actions -------------------------------------------------------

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

    # -- tab_account actions --------------------------------------------------------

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
    parser.add_argument("--config-dir", type=Path, default=None, help="blueprint directory")
    parser.add_argument("--persist-dir", type=Path, default=None, help="persistence mount")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = build_arg_parser().parse_args(
        [str(part) for part in (sys.argv[1:] if argv is None else argv)]
    )

    app = QApplication.instance() or QApplication(sys.argv)
    app.setApplicationName("ephemeros-ui")
    app.setApplicationDisplayName(APP_NAME)
    app.setDesktopFileName("ephemeros-ui")

    bridge = CliBridge(config_dir=args.config_dir, persist_dir=args.persist_dir)
    window = MainWindow(bridge)
    if args.tray:
        window.hide()
    elif args.minimized:
        if window.tray_icon is None:
            window.showMinimized()
    else:
        window.show()
    return int(app.exec())


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())

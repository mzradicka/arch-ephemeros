"""``ephemeros-installer``: the Calamares-grade PySide6 live-ISO installer.

The graphical front-end of the v0.3.0 live ISO. It never touches the disk
itself: every choice is folded into a :class:`InstallerConfig` and rendered
into a plain ``bash scripts/bootstrap.sh ... --unattended`` invocation
(:func:`build_bootstrap_argv`) streamed through a :class:`QProcess` with a
live log view and stage progress bar.

The heavy lifting is intentionally split so the module stays unit-testable
without root, disks or Qt::

* :func:`parse_lsblk_json` -- filter the ``lsblk -J`` probe down to real
  installable target disks (raises ``EphemerosError`` with
  ``code="DISK_PROBE_FAILED"`` on garbage input).
* :func:`password_strength` -- deterministic 0..100 password meter.
* :func:`stage_for_line` -- map bootstrap log lines onto the six wizard
  stages (Partitioning, Pacstrap, Btrfs Snapshots, Themes & Preset,
  Bootloader, Done).
* :func:`build_bootstrap_argv` -- the exact CLI handed to ``bash``.

:class:`InstallerWindow` walks seven wizard pages (Welcome, Region &
Keyboard, Storage & Btrfs Layout, User Account, Desktop & Look, Summary,
Install & Reboot) and is styled with :func:`ephemeros.gui.build_qss` so it
matches the Control Center across all four palettes. The user password is
never logged or written to disk: every line shown or stored is passed
through :meth:`InstallerWindow._redact` first.
"""

from __future__ import annotations

import json
import re
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Sequence

from PySide6.QtCore import QProcess, Qt
from PySide6.QtWidgets import (
    QApplication,
    QCheckBox,
    QComboBox,
    QFormLayout,
    QFrame,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QListWidget,
    QMainWindow,
    QPlainTextEdit,
    QProgressBar,
    QPushButton,
    QStackedWidget,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from .config import BOOTLOADERS, GRUB_THEME_MODES, THEME_PALETTE_IDS
from .gui import build_qss
from .palettes import THEME_PALETTES
from .runner import EphemerosError

__all__ = [
    "DEFAULT_BOOTSTRAP_SCRIPT",
    "DISK_CHOICES",
    "InstallerConfig",
    "InstallerWindow",
    "STAGES",
    "DiskInfo",
    "build_bootstrap_argv",
    "build_qss",
    "main",
    "parse_lsblk_json",
    "password_strength",
    "stage_for_line",
]

APP_NAME = "Arch Ephemeros Installer"

#: Repo copy bundled on the live ISO; overridable for VM/dev runs.
DEFAULT_BOOTSTRAP_SCRIPT = Path("/opt/arch-ephemeros/scripts/bootstrap.sh")

#: UI language -> default locale shown on the Welcome page.
LANGUAGE_LOCALES: dict[str, str] = {
    "English": "en_US.UTF-8",
    "Čeština": "cs_CZ.UTF-8",
    "Deutsch": "de_DE.UTF-8",
}
LOCALE_CHOICES: tuple[str, ...] = tuple(LANGUAGE_LOCALES.values())

#: Console keymaps offered on the Region page (vconsole names).
KEYMAP_CHOICES: tuple[str, ...] = ("us", "cz-qwertz", "de", "uk")

#: Timezones offered on the Region page (zoneinfo paths).
TIMEZONE_CHOICES: tuple[str, ...] = (
    "UTC",
    "Europe/Prague",
    "Europe/Berlin",
    "Europe/London",
    "America/New_York",
    "America/Los_Angeles",
    "Asia/Tokyo",
)

PRESET_CHOICES: tuple[str, ...] = ("casual", "work", "plain-hyprland")
VARIANT_CHOICES: tuple[str, ...] = (
    "ephemeros-dots",
    "lucid",
    "caelestia",
    "niri",
    "plasma",
    "gnome",
    "focus-niri",
    "focus-hyprland",
)
SDDM_THEME_CHOICES: tuple[str, ...] = ("astronaut", "qylock", "silent")

#: Progress stages of the Install page, mapped by :func:`stage_for_line`.
STAGES: tuple[str, ...] = (
    "Partitioning",
    "Pacstrap",
    "Btrfs Snapshots",
    "Themes & Preset",
    "Bootloader",
    "Done",
)

#: Subvolume layout the Storage page previews (informational).
DISK_CHOICES: tuple[tuple[str, str], ...] = (
    ("@golden-root", "pristine base OS (read-only master snapshot)"),
    ("@golden-home", "pristine base home"),
    ("@live-root", "throwaway system, re-snapshotted every boot"),
    ("@live-home", "throwaway home, re-snapshotted every boot"),
    ("@presets", "per-preset CoW baselines (casual, work, focus-niri, ...)"),
    ("@persist", "the only durable data: blueprint, state, projects"),
    ("ESP (FAT32, 512MiB)", "/boot: GRUB / systemd-boot / limine entries"),
)

_USERNAME_RE = re.compile(r"^[a-z_][a-z0-9_-]*$")
_HOSTNAME_RE = re.compile(r"^[A-Za-z0-9]([A-Za-z0-9-]*[A-Za-z0-9])?$")
_LOCALE_RE = re.compile(r"^[A-Za-z]{2,4}_[A-Za-z]{2}(\.[A-Za-z0-9-]+)?$")

#: Mount markers that identify the live ISO's own storage; never install
#: onto the device the session was booted from.
_LIVE_MOUNT_MARKERS: tuple[str, ...] = (
    "/run/archiso",
    "/mnt/archiso",
    "/run/ephemeros",
    "airootfs",
)
_EXCLUDED_NAME_PREFIXES: tuple[str, ...] = ("loop", "zram", "rom", "fd")

_TRUEISH: tuple[str, ...] = ("1", "true", "yes")


# --------------------------------------------------------------------------
# disk probe
# --------------------------------------------------------------------------


def _is_truthy(value: Any) -> bool:
    return str(value).strip().lower() in _TRUEISH


def _mountpoints(entry: dict[str, Any]) -> tuple[str, ...]:
    """Mountpoints of one lsblk record, covering both key spellings."""

    raw = entry.get("mountpoints")
    if raw is None:
        single = entry.get("mountpoint")
        raw = [] if single in (None, "") else [single]
    if isinstance(raw, str):
        raw = [raw]
    return tuple(str(m) for m in raw or [] if m not in (None, ""))


def format_size_human(nbytes: int) -> str:
    """``137438953472`` -> ``"128.0 GiB"`` (binary units, one decimal)."""

    size = float(nbytes)
    for unit in ("B", "KiB", "MiB", "GiB", "TiB", "PiB"):
        if abs(size) < 1024.0 or unit == "PiB":
            return f"{size:.0f} {unit}" if unit == "B" else f"{size:.1f} {unit}"
        size /= 1024.0
    return f"{size:.1f} PiB"  # pragma: no cover - loop above always returns


@dataclass(frozen=True)
class DiskInfo:
    """One installable physical disk discovered via ``lsblk -J``."""

    path: str
    name: str
    size_bytes: int
    model: str = ""
    fs_type: str = ""
    mountpoints: tuple[str, ...] = ()

    @property
    def size_human(self) -> str:
        return format_size_human(self.size_bytes)

    def describe(self) -> str:
        bits = [self.path, self.size_human]
        if self.model:
            bits.append(self.model)
        if self.mountpoints:
            bits.append("mounted: " + ", ".join(self.mountpoints))
        return " · ".join(bits)


def parse_lsblk_json(raw: str) -> list[DiskInfo]:
    """Filter an ``lsblk -J`` dump down to installable target disks.

    Keeps only ``type == "disk"`` entries and drops loop/zram/rom devices,
    removable or read-only media and anything mounted as part of the live
    session (the running ISO itself). Malformed or unexpected JSON raises
    :class:`EphemerosError` with ``code="DISK_PROBE_FAILED"``.
    """

    try:
        doc = json.loads(raw) if raw and raw.strip() else None
    except (json.JSONDecodeError, TypeError, ValueError) as exc:
        raise EphemerosError(f"lsblk probe returned malformed JSON: {exc}", code="DISK_PROBE_FAILED") from exc
    if not isinstance(doc, dict) or not isinstance(doc.get("blockdevices"), list):
        raise EphemerosError(
            "lsblk probe returned no 'blockdevices' array", code="DISK_PROBE_FAILED"
        )
    disks: list[DiskInfo] = []
    for entry in doc["blockdevices"]:
        if not isinstance(entry, dict):
            raise EphemerosError(
                "lsblk probe carries a non-object block device record",
                code="DISK_PROBE_FAILED",
            )
        if str(entry.get("type", "")).strip() != "disk":
            continue
        name = str(entry.get("name", "")).strip()
        if not name or name.startswith(_EXCLUDED_NAME_PREFIXES):
            continue
        if _is_truthy(entry.get("rm")) or _is_truthy(entry.get("rom")) or _is_truthy(entry.get("ro")):
            continue
        mounts = _mountpoints(entry)
        if any(marker in m for m in mounts for marker in _LIVE_MOUNT_MARKERS):
            continue
        try:
            size = int(entry.get("size") or 0)
        except (TypeError, ValueError) as exc:
            raise EphemerosError(
                f"lsblk probe carries an unparsable size for {name!r}",
                code="DISK_PROBE_FAILED",
            ) from exc
        disks.append(
            DiskInfo(
                path=str(entry.get("path") or f"/dev/{name}"),
                name=name,
                size_bytes=size,
                model=str(entry.get("model") or "").strip(),
                fs_type=str(entry.get("fstype") or "").strip(),
                mountpoints=mounts,
            )
        )
    return disks


def probe_disks(*, timeout: float = 10.0) -> list[DiskInfo]:
    """Run ``lsblk -J`` and return the installable disks.

    Raises :class:`EphemerosError` (``DISK_PROBE_FAILED``) when lsblk is
    unavailable or fails; callers in the GUI degrade to an empty table.
    """

    try:
        proc = subprocess.run(
            ["lsblk", "-J", "-b", "-o", "NAME,PATH,SIZE,TYPE,MODEL,FSTYPE,RO,RM,ROM,MOUNTPOINTS"],
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise EphemerosError(f"disk probe failed: {exc}", code="DISK_PROBE_FAILED") from exc
    if proc.returncode != 0:
        raise EphemerosError(
            f"disk probe failed: lsblk exited {proc.returncode}: {proc.stderr.strip()}",
            code="DISK_PROBE_FAILED",
        )
    return parse_lsblk_json(proc.stdout)


# --------------------------------------------------------------------------
# password strength
# --------------------------------------------------------------------------

_COMMON_PASSWORDS: frozenset[str] = frozenset(
    {
        "password",
        "passw0rd",
        "qwerty",
        "123456",
        "12345678",
        "arch",
        "archlinux",
        "ephemeros",
        "admin",
        "letmein",
    }
)


def password_strength(password: str) -> tuple[str, int]:
    """Return ``(label, score_0_to_100)`` for *password*.

    Deterministic and offline: length, character-class variety and a small
    repetition/common-password penalty. Never call it with the raw value
    outside the meter -- the score text is safe to log, the input is not.
    """

    if not password:
        return ("empty", 0)
    lowered = password.lower()
    if lowered in _COMMON_PASSWORDS or re.fullmatch(r"(.)\1+", password):
        return ("weak", min(15, len(password) * 3))
    score = min(len(password), 12) * 4
    for test in (
        any(c.islower() for c in password),
        any(c.isupper() for c in password),
        any(c.isdigit() for c in password),
        any(not c.isalnum() for c in password),
    ):
        if test:
            score += 10
    if len(password) >= 16:
        score += 12
    if len(set(password)) <= 3:
        score = min(score, 30)
    score = max(1, min(100, score))
    if score >= 85:
        label = "strong"
    elif score >= 65:
        label = "good"
    elif score >= 40:
        label = "fair"
    else:
        label = "weak"
    return (label, score)


# --------------------------------------------------------------------------
# bootstrap argv + stage mapping
# --------------------------------------------------------------------------


@dataclass
class InstallerConfig:
    """Everything the seven wizard pages collect, in one plain record."""

    language: str = "en"
    locale: str = "en_US.UTF-8"
    keymap: str = "us"
    timezone: str = "UTC"
    disk: str = ""
    username: str = "arch"
    hostname: str = "ephemeros"
    password: str = ""
    preset: str = "casual"
    variant: str = "ephemeros-dots"
    palette: str = "nordic-frost"
    bootloader: str = "grub"
    grub_mode: str = "preset-sync"
    sddm_theme: str = "astronaut"
    auto_reset: bool = False


def build_bootstrap_argv(
    cfg: InstallerConfig,
    *,
    bootstrap_path: Path | str = DEFAULT_BOOTSTRAP_SCRIPT,
    dry_run: bool = False,
) -> list[str]:
    """Render the full ``bash bootstrap.sh ... --unattended`` invocation.

    ``--password`` is appended only when non-empty (otherwise bootstrap.sh
    keeps its documented "no stored credentials" contract). The password
    value must never reach a log; :func:`stage_for_line` and the window's
    redaction cover the streamed output side.
    """

    argv: list[str] = [
        "bash",
        str(bootstrap_path),
        "--disk",
        cfg.disk,
        "--user",
        cfg.username,
        "--hostname",
        cfg.hostname,
        "--bootloader",
        cfg.bootloader,
        "--preset",
        cfg.preset,
        "--locale",
        cfg.locale,
        "--keymap",
        cfg.keymap,
        "--timezone",
        cfg.timezone,
        "--palette",
        cfg.palette,
        "--sddm-theme",
        cfg.sddm_theme,
        "--grub-mode",
        cfg.grub_mode,
    ]
    if cfg.auto_reset:
        argv.append("--auto-reset")
    if cfg.password:
        argv += ["--password", cfg.password]
    if dry_run:
        argv.append("--dry-run")
    argv.append("--unattended")
    return argv


#: ``(stage_index, line markers)`` in install order; the first match wins.
_STAGE_MARKERS: tuple[tuple[int, tuple[str, ...]], ...] = (
    (0, ("partitioning", "mklabel", "mkpart", "mkfs.")),
    (1, ("pacstrap",)),
    (2, ("subvolume", "snapshot", "fstab")),
    (3, ("sddm", "themes & preset", "provisioning preset", "dots apply", "gfxmenu")),
    (4, ("bootloader", "grub-install", "bootctl", "limine ", "installing grub",
         "installing systemd-boot", "installing limine")),
    (5, ("bootstrap: complete", "dry-run complete")),
)


def stage_for_line(line: str) -> int | None:
    """Index into :data:`STAGES` for one bootstrap log line, if any."""

    text = line.lower()
    for index, markers in _STAGE_MARKERS:
        if any(marker in text for marker in markers):
            return index
    return None


# --------------------------------------------------------------------------
# the wizard window
# --------------------------------------------------------------------------


class InstallerWindow(QMainWindow):
    """Seven-page Calamares-style installer wizard."""

    PAGE_TITLES: tuple[str, ...] = (
        "Welcome",
        "Region & Keyboard",
        "Storage & Btrfs Layout",
        "User Account",
        "Desktop & Look",
        "Summary",
        "Install & Reboot",
    )

    def __init__(
        self,
        *,
        bootstrap_path: Path | str = DEFAULT_BOOTSTRAP_SCRIPT,
        disks: Sequence[DiskInfo] | None = None,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.bootstrap_path = Path(bootstrap_path)
        self._disks: list[DiskInfo] = list(disks) if disks is not None else []
        self._disks_probed = disks is not None
        self._installing = False
        self._password = ""
        self._process: QProcess | None = None
        self._stage = -1

        self.setWindowTitle(APP_NAME)
        self.setObjectName("installer_root")
        self.resize(1100, 720)

        self._build_ui()
        if self._disks:
            self.refresh_disks(self._disks)
        self._apply_palette(THEME_PALETTE_IDS[1])  # nordic-frost
        self.sync_widgets_to_config()
        self._sync_nav()

    def sync_widgets_to_config(self) -> None:
        """Mirror the InstallerConfig defaults into the wizard controls."""

        cfg = InstallerConfig()
        self.bootloader_combo.setCurrentText(cfg.bootloader)
        self.grub_mode_combo.setCurrentText(cfg.grub_mode)
        self.sddm_combo.setCurrentText(cfg.sddm_theme)
        self.preset_combo.setCurrentText(cfg.preset)
        self.variant_combo.setCurrentText(cfg.variant)
        self.keymap_combo.setCurrentText(cfg.keymap)
        self.timezone_combo.setCurrentText(cfg.timezone)

    # ---------------------------------------------------------------- ui --
    def _build_ui(self) -> None:
        central = QWidget(objectName="installer_central")
        root = QHBoxLayout(central)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)
        root.addWidget(self._build_sidebar())
        root.addLayout(self._build_content(), 1)
        self.setCentralWidget(central)

    def _build_sidebar(self) -> QWidget:
        rail = QWidget(objectName="installer_sidebar")
        rail.setFixedWidth(230)
        box = QVBoxLayout(rail)
        box.setContentsMargins(16, 20, 16, 20)
        title = QLabel("Arch Ephemeros", objectName="installer_brand")
        title.setStyleSheet("font-size: 17px; font-weight: 800;")
        subtitle = QLabel("Live Installer (v0.3.0)", objectName="installer_subtitle")
        subtitle.setStyleSheet("font-size: 12px;")
        box.addWidget(title)
        box.addWidget(subtitle)
        box.addSpacing(14)
        self.steps = QListWidget(objectName="installer_steps")
        self.steps.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        for index, name in enumerate(self.PAGE_TITLES, start=1):
            self.steps.addItem(f" {index}.  {name}")
        self.steps.setCurrentRow(0)
        self.steps.currentRowChanged.connect(self._on_step_clicked)
        box.addWidget(self.steps, 1)
        box.addSpacing(8)
        self.disk_status_pill = QLabel("disk: not selected", objectName="installer_pill")
        self.locale_status_pill = QLabel(f"locale: {LOCALE_CHOICES[0]}", objectName="installer_pill")
        self.palette_status_pill = QLabel("palette: nordic-frost", objectName="installer_pill")
        for pill in (self.disk_status_pill, self.locale_status_pill, self.palette_status_pill):
            pill.setWordWrap(True)
            box.addWidget(pill)
        return rail

    def _build_content(self) -> QVBoxLayout:
        column = QVBoxLayout()
        column.setContentsMargins(22, 22, 22, 16)
        column.setSpacing(12)
        self.page_title = QLabel(self.PAGE_TITLES[0], objectName="installer_page_title")
        self.page_title.setStyleSheet("font-size: 22px; font-weight: 800;")
        self.page_subtitle = QLabel(objectName="installer_page_subtitle")
        self.page_subtitle.setWordWrap(True)
        column.addWidget(self.page_title)
        column.addWidget(self.page_subtitle)

        self.pages = QStackedWidget(objectName="installer_pages")
        self.pages.addWidget(self._build_welcome_page())
        self.pages.addWidget(self._build_region_page())
        self.pages.addWidget(self._build_storage_page())
        self.pages.addWidget(self._build_account_page())
        self.pages.addWidget(self._build_look_page())
        self.pages.addWidget(self._build_summary_page())
        self.pages.addWidget(self._build_install_page())
        column.addWidget(self.pages, 1)

        self.status_label = QLabel("", objectName="installer_status")
        self.status_label.setWordWrap(True)
        column.addWidget(self.status_label)

        nav = QHBoxLayout()
        self.cancel_button = QPushButton("Cancel", objectName="cancel_button")
        self.back_button = QPushButton("◀  Back", objectName="back_button")
        self.next_button = QPushButton("Next  ▶", objectName="next_button")
        self.next_button.setProperty("primary", True)
        self.cancel_button.clicked.connect(self.close)
        self.back_button.clicked.connect(self._go_back)
        self.next_button.clicked.connect(self._go_next)
        nav.addWidget(self.cancel_button)
        nav.addStretch(1)
        nav.addWidget(self.back_button)
        nav.addWidget(self.next_button)
        column.addLayout(nav)
        return column

    # page 0 ---------------------------------------------------------------
    def _build_welcome_page(self) -> QWidget:
        page = QWidget(objectName="page_welcome")
        form = QFormLayout(page)
        form.setSpacing(14)
        form.setFieldGrowthPolicy(QFormLayout.FieldGrowthPolicy.AllNonFixedFieldsGrow)
        self.language_combo = QComboBox(objectName="language_combo")
        self.language_combo.addItems(list(LANGUAGE_LOCALES))
        self.locale_combo = QComboBox(objectName="locale_combo")
        self.locale_combo.addItems(list(LOCALE_CHOICES))
        self.language_combo.currentIndexChanged.connect(
            lambda: self.locale_combo.setCurrentText(
                LANGUAGE_LOCALES[self.language_combo.currentText()]
            )
        )
        self.locale_combo.currentTextChanged.connect(
            lambda text: self.locale_status_pill.setText(f"locale: {text}")
        )
        intro = QPlainTextEdit(
            "Welcome to Arch Ephemeros. This wizard installs an ephemeral "
            "Arch workstation: every boot runs a fresh snapshot of the golden "
            "base, everything you keep lives in @persist. The target disk's "
            "partition table WILL BE DESTROYED -- everything else in this "
            "session stays ephemeral.\n\n"
            "Choose your language; the installer drives the same "
            "bootstrap.sh that the CLI (ephemeros-live-setup) uses.",
            objectName="welcome_intro",
        )
        intro.setReadOnly(True)
        intro.setFixedHeight(150)
        self.live_check_label = QLabel("live session check: pending", objectName="live_check_label")
        form.addRow("Language", self.language_combo)
        form.addRow("Locale", self.locale_combo)
        form.addRow(intro)
        form.addRow(self.live_check_label)
        return page

    # page 1 ---------------------------------------------------------------
    def _build_region_page(self) -> QWidget:
        page = QWidget(objectName="page_region")
        form = QFormLayout(page)
        form.setSpacing(14)
        form.setFieldGrowthPolicy(QFormLayout.FieldGrowthPolicy.AllNonFixedFieldsGrow)
        self.keymap_combo = QComboBox(objectName="keymap_combo")
        self.keymap_combo.addItems(list(KEYMAP_CHOICES))
        self.keyboard_test = QLineEdit(objectName="keyboard_test_edit")
        self.keyboard_test.setPlaceholderText("Type here to test the keyboard layout…")
        self.timezone_combo = QComboBox(objectName="timezone_combo")
        self.timezone_combo.addItems(list(TIMEZONE_CHOICES))
        self.timezone_combo.setEditable(True)
        hint = QLabel(
            "The keymap applies to the virtual console and SDDM; the timezone "
            "is linked inside the installed system (/etc/localtime).",
            objectName="region_hint",
        )
        hint.setWordWrap(True)
        form.addRow("Keyboard layout", self.keymap_combo)
        form.addRow("Live keyboard test", self.keyboard_test)
        form.addRow("Timezone", self.timezone_combo)
        form.addRow(hint)
        return page

    # page 2 ---------------------------------------------------------------
    def _build_storage_page(self) -> QWidget:
        page = QWidget(objectName="page_storage")
        box = QVBoxLayout(page)
        box.setSpacing(12)

        head = QHBoxLayout()
        head.addWidget(QLabel("Target disk (from lsblk –J):"))
        head.addStretch(1)
        self.rescan_button = QPushButton("⟳ Rescan disks", objectName="rescan_button")
        self.rescan_button.clicked.connect(self._on_rescan)
        head.addWidget(self.rescan_button)
        box.addLayout(head)

        self.disk_table = QTableWidget(0, 3, objectName="disk_table")
        self.disk_table.setHorizontalHeaderLabels(["Device", "Size", "Model / mounts"])
        self.disk_table.setSelectionBehavior(QTableWidget.SelectionBehavior.SelectRows)
        self.disk_table.setSelectionMode(QTableWidget.SelectionMode.SingleSelection)
        self.disk_table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        self.disk_table.verticalHeader().setVisible(False)
        self.disk_table.horizontalHeader().setSectionResizeMode(2, QHeaderView.ResizeMode.Stretch)
        self.disk_table.itemSelectionChanged.connect(self._on_disk_selected)
        box.addWidget(self.disk_table, 1)

        self.disk_hint = QLabel("no installable disk found yet", objectName="disk_hint")
        self.disk_hint.setWordWrap(True)
        box.addWidget(self.disk_hint)

        preview_title = QLabel("Btrfs layout (written after partitioning):")
        box.addWidget(preview_title)
        self.layout_preview = QPlainTextEdit(objectName="layout_preview")
        self.layout_preview.setReadOnly(True)
        self.layout_preview.setFixedHeight(160)
        lines = [f"  {name:<20} {desc}" for name, desc in DISK_CHOICES]
        self.layout_preview.setPlainText("\n".join(lines))
        box.addWidget(self.layout_preview)
        return page

    def refresh_disks(self, disks: Sequence[DiskInfo]) -> None:
        """Populate the disk table from parsed :func:`parse_lsblk_json` output."""

        self._disks = list(disks)
        self.disk_table.setRowCount(len(self._disks))
        for row, disk in enumerate(self._disks):
            for col, text in enumerate((disk.path, disk.size_human, disk.describe())):
                item = QTableWidgetItem(text)
                item.setData(Qt.ItemDataRole.UserRole, disk.path)
                self.disk_table.setItem(row, col, item)
        if self._disks:
            self.disk_table.selectRow(0)
            self.disk_hint.setText(
                f"{len(self._disks)} installable disk(s). The Btrfs layout below "
                "is created automatically; existing partitions are overwritten."
            )
        else:
            self.disk_hint.setText(
                "No installable disk found -- loop/ISO/removable devices are "
                "excluded. Press Rescan after attaching a disk."
            )
        self._on_disk_selected()

    def _on_disk_selected(self) -> None:
        row = self.disk_table.currentRow()
        if 0 <= row < len(self._disks):
            self.disk_status_pill.setText(f"disk: {self._disks[row].path}")
        else:
            self.disk_status_pill.setText("disk: not selected")

    def selected_disk(self) -> str:
        row = self.disk_table.currentRow()
        if 0 <= row < len(self._disks):
            return self._disks[row].path
        return ""

    def _on_rescan(self) -> None:
        try:
            self.refresh_disks(probe_disks())
            self._disks_probed = True
            self.status_label.setText("disks rescanned.")
        except EphemerosError as exc:
            self._disks_probed = True
            self.status_label.setText(f"disk probe failed: {exc.message}")

    # page 3 ---------------------------------------------------------------
    def _build_account_page(self) -> QWidget:
        page = QWidget(objectName="page_account")
        form = QFormLayout(page)
        form.setSpacing(14)
        form.setFieldGrowthPolicy(QFormLayout.FieldGrowthPolicy.AllNonFixedFieldsGrow)
        self.username_edit = QLineEdit("arch", objectName="username_edit")
        self.hostname_edit = QLineEdit("ephemeros", objectName="hostname_edit")
        self.password_edit = QLineEdit(objectName="password_edit")
        self.password_edit.setEchoMode(QLineEdit.EchoMode.Password)
        self.password_confirm_edit = QLineEdit(objectName="password_confirm_edit")
        self.password_confirm_edit.setEchoMode(QLineEdit.EchoMode.Password)
        self.strength_bar = QProgressBar(objectName="strength_bar")
        self.strength_bar.setRange(0, 100)
        self.strength_bar.setValue(0)
        self.strength_bar.setFixedHeight(10)
        self.strength_label = QLabel("password: empty", objectName="strength_label")
        strength_row = QHBoxLayout()
        strength_row.addWidget(self.strength_bar, 1)
        strength_row.addWidget(self.strength_label)
        for edit in (self.password_edit, self.password_confirm_edit):
            edit.textChanged.connect(self._update_strength)
        form.addRow("Username", self.username_edit)
        form.addRow("Hostname", self.hostname_edit)
        form.addRow("Password", self.password_edit)
        form.addRow("Confirm password", self.password_confirm_edit)
        form.addRow(strength_row)
        return page

    def _update_strength(self) -> None:
        # Keep the window field; self._password drives redaction of the log.
        self._password = self.password_edit.text()
        label, score = password_strength(self._password)
        self.strength_bar.setValue(score)
        self.strength_label.setText(f"password: {label} ({score}/100)")

    # page 4 ---------------------------------------------------------------
    def _build_look_page(self) -> QWidget:
        page = QWidget(objectName="page_look")
        box = QVBoxLayout(page)
        box.setSpacing(12)
        form = QFormLayout()
        form.setSpacing(12)
        form.setFieldGrowthPolicy(QFormLayout.FieldGrowthPolicy.AllNonFixedFieldsGrow)
        self.preset_combo = QComboBox(objectName="preset_combo")
        self.preset_combo.addItems(list(PRESET_CHOICES))
        self.variant_combo = QComboBox(objectName="variant_combo")
        self.variant_combo.addItems(list(VARIANT_CHOICES))
        self.bootloader_combo = QComboBox(objectName="bootloader_combo")
        self.bootloader_combo.addItems([b for b in BOOTLOADERS if b != "auto"])
        self.grub_mode_combo = QComboBox(objectName="grub_mode_combo")
        self.grub_mode_combo.addItems(list(GRUB_THEME_MODES))
        self.sddm_combo = QComboBox(objectName="sddm_theme_combo")
        self.sddm_combo.addItems(list(SDDM_THEME_CHOICES))
        self.auto_reset_check = QCheckBox(
            "Auto-reset on boot (schedule-reset every launch until disabled)",
            objectName="auto_reset_check",
        )
        form.addRow("Desktop preset", self.preset_combo)
        form.addRow("Shell variant", self.variant_combo)
        form.addRow("Bootloader", self.bootloader_combo)
        form.addRow("GRUB theme mode", self.grub_mode_combo)
        form.addRow("SDDM greeter theme", self.sddm_combo)
        form.addRow("", self.auto_reset_check)
        box.addLayout(form)

        box.addWidget(QLabel("Colour palette (the whole installer previews live):"))
        swatches = QHBoxLayout()
        self.palette_buttons: dict[str, QPushButton] = {}
        for palette in THEME_PALETTES.values():
            button = QPushButton(palette.title, objectName=f"palette_{palette.palette_id}")
            button.setCheckable(True)
            button.setStyleSheet(
                f"background-color: {palette.surface}; color: {palette.fg};"
                f"border: 2px solid {palette.border};"
                f"border-left: 14px solid {palette.accent}; padding: 10px;"
            )
            button.clicked.connect(
                lambda _checked=False, pid=palette.palette_id: self._apply_palette(pid)
            )
            self.palette_buttons[palette.palette_id] = button
            swatches.addWidget(button)
        box.addLayout(swatches)
        box.addStretch(1)
        return page

    def _apply_palette(self, palette_id: str) -> None:
        self._palette_id = palette_id
        self.setStyleSheet(build_qss(palette_id))
        self.palette_status_pill.setText(f"palette: {palette_id}")
        for pid, button in self.palette_buttons.items():
            button.setChecked(pid == palette_id)

    # page 5 ---------------------------------------------------------------
    def _build_summary_page(self) -> QWidget:
        page = QWidget(objectName="page_summary")
        box = QVBoxLayout(page)
        self.danger_banner = QLabel(
            "⚠ DESTRUCTIVE WRITE: the partition table and all data on the "
            "selected disk below will be permanently destroyed.",
            objectName="summary_danger_banner",
        )
        self.danger_banner.setWordWrap(True)
        self.danger_banner.setStyleSheet(
            "color: #c2362b; border: 2px solid #c2362b; border-radius: 10px;"
            "padding: 10px; font-weight: 800;"
        )
        self.confirm_write_check = QCheckBox(
            "I understand the target disk will be completely overwritten",
            objectName="confirm_write_check",
        )
        self.confirm_write_check.toggled.connect(lambda _on: self._sync_nav())
        self.summary_view = QPlainTextEdit(objectName="summary_view")
        self.summary_view.setReadOnly(True)
        box.addWidget(self.danger_banner)
        box.addWidget(self.summary_view, 1)
        box.addWidget(self.confirm_write_check)
        return page

    # page 6 ---------------------------------------------------------------
    def _build_install_page(self) -> QWidget:
        page = QWidget(objectName="page_install")
        box = QVBoxLayout(page)
        box.setSpacing(10)
        row = QHBoxLayout()
        self.install_button = QPushButton("▶  Start installation", objectName="install_button")
        self.install_button.setProperty("primary", True)
        self.install_button.clicked.connect(self.start_install)
        self.retry_button = QPushButton("↻  Retry", objectName="retry_button")
        self.retry_button.setVisible(False)
        self.retry_button.clicked.connect(self.start_install)
        self.reboot_button = QPushButton("⟳  Reboot Now", objectName="reboot_button")
        self.reboot_button.setVisible(False)
        self.reboot_button.clicked.connect(self.reboot_now)
        row.addWidget(self.install_button)
        row.addWidget(self.retry_button)
        row.addStretch(1)
        row.addWidget(self.reboot_button)
        box.addLayout(row)

        self.stage_label = QLabel("stage: idle", objectName="stage_label")
        self.progress_bar = QProgressBar(objectName="install_progress")
        self.progress_bar.setRange(0, len(STAGES))
        self.progress_bar.setValue(0)
        self.progress_bar.setFormat("%v / " + str(len(STAGES)))
        box.addWidget(self.stage_label)
        box.addWidget(self.progress_bar)

        self.log_view = QPlainTextEdit(objectName="log_drawer")
        self.log_view.setReadOnly(True)
        self.log_view.setMaximumBlockCount(5000)
        box.addWidget(self.log_view, 1)
        return page

    # ----------------------------------------------------- navigation ----
    def _current_index(self) -> int:
        return self.pages.currentIndex()

    def current_config(self) -> InstallerConfig:
        """Snapshot every wizard control into an :class:`InstallerConfig`."""

        return InstallerConfig(
            language="cs" if "češt" in self.language_combo.currentText().lower()
            else "de" if self.language_combo.currentText().startswith("Deu")
            else "en",
            locale=self.locale_combo.currentText(),
            keymap=self.keymap_combo.currentText(),
            timezone=self.timezone_combo.currentText(),
            disk=self.selected_disk(),
            username=self.username_edit.text().strip(),
            hostname=self.hostname_edit.text().strip(),
            password=self.password_edit.text(),
            preset=self.preset_combo.currentText(),
            variant=self.variant_combo.currentText(),
            palette=getattr(self, "_palette_id", THEME_PALETTE_IDS[1]),
            bootloader=self.bootloader_combo.currentText(),
            grub_mode=self.grub_mode_combo.currentText(),
            sddm_theme=self.sddm_combo.currentText(),
            auto_reset=self.auto_reset_check.isChecked(),
        )

    def validate_page(self, index: int) -> tuple[bool, str]:
        """``(ok, message)`` for the page at *index*."""

        cfg = self.current_config()
        if index == 1:
            if cfg.keymap not in KEYMAP_CHOICES:
                return (False, f"unknown keymap: {cfg.keymap}")
            if cfg.timezone not in TIMEZONE_CHOICES:
                return (False, f"timezone must be a zoneinfo path: {cfg.timezone}")
            return (True, "")
        if index == 2:
            if not cfg.disk.startswith("/dev/"):
                return (False, "select an installable target disk first (Rescan if needed)")
            return (True, "")
        if index == 3:
            if not _USERNAME_RE.match(cfg.username):
                return (False, "username must match ^[a-z_][a-z0-9_-]*$")
            if not _HOSTNAME_RE.match(cfg.hostname):
                return (False, "hostname must be alphanumeric (hyphens allowed inside)")
            if len(cfg.password) < 8:
                return (False, "password needs at least 8 characters")
            if cfg.password != self.password_confirm_edit.text():
                return (False, "password and confirmation do not match")
            return (True, "")
        if index == 4:
            if cfg.palette not in THEME_PALETTES:
                return (False, f"unknown palette: {cfg.palette}")
            if cfg.bootloader not in BOOTLOADERS:
                return (False, f"unknown bootloader: {cfg.bootloader}")
            return (True, "")
        if index == 5:
            if not self.confirm_write_check.isChecked():
                return (False, "confirm the destructive disk write to continue")
            return (True, "")
        return (True, "")

    def _go_next(self) -> None:
        index = self._current_index()
        ok, message = self.validate_page(index)
        if not ok:
            self.status_label.setText(message)
            return
        if index + 1 == len(self.PAGE_TITLES) - 1:
            self._render_summary()
        if index + 1 >= len(self.PAGE_TITLES):
            return
        if index + 1 == 2 and not self._disks_probed:
            self._on_rescan()
        self.pages.setCurrentIndex(index + 1)
        self.status_label.setText("")
        self._sync_nav()

    def _go_back(self) -> None:
        if self._installing:
            return
        index = self._current_index()
        if index > 0:
            self.pages.setCurrentIndex(index - 1)
            self.status_label.setText("")
            self._sync_nav()

    def _on_step_clicked(self, row: int) -> None:
        if self._installing:
            return
        if 0 <= row < len(self.PAGE_TITLES) and row <= self._current_index():
            self.pages.setCurrentIndex(row)
            self._sync_nav()

    def _sync_nav(self) -> None:
        index = self._current_index()
        self.steps.blockSignals(True)
        self.steps.setCurrentRow(index)
        self.steps.blockSignals(False)
        self.page_title.setText(self.PAGE_TITLES[index])
        self.back_button.setEnabled(index > 0 and not self._installing)
        self.next_button.setVisible(index < len(self.PAGE_TITLES) - 1)
        self.next_button.setEnabled(not self._installing and index < len(self.PAGE_TITLES) - 1)
        if index == len(self.PAGE_TITLES) - 2:
            self.next_button.setText("Install  ▶")
        if index == len(self.PAGE_TITLES) - 1:
            self.cancel_button.setText("Quit live session")
        else:
            self.cancel_button.setText("Cancel")

    def _render_summary(self) -> None:
        cfg = self.current_config()
        self.summary_view.setPlainText(self.summary_text(cfg))

    def summary_text(self, cfg: InstallerConfig) -> str:
        """The plain-text review block shown on the Summary page."""

        return "\n".join(
            (
                f"Locale / language:   {cfg.locale} ({cfg.language})",
                f"Keyboard / timezone: {cfg.keymap} / {cfg.timezone}",
                f"Target disk:         {cfg.disk}   <-- ENTIRE DISK IS REWRITTEN",
                f"User / hostname:     {cfg.username} / {cfg.hostname}",
                f"Password:            {'<set, never logged>' if cfg.password else '<interactive>'}",
                f"Preset / variant:    {cfg.preset} / {cfg.variant}",
                f"Palette:             {cfg.palette}",
                f"Bootloader:          {cfg.bootloader} (GRUB theme mode: {cfg.grub_mode})",
                f"SDDM theme:          {cfg.sddm_theme}",
                f"Auto-reset on boot:  {'enabled' if cfg.auto_reset else 'disabled'}",
                "",
                "Run now, or review in a terminal first:",
                "  " + self._redact(" ".join(self.install_argv(cfg))),
            )
        )

    # --------------------------------------------------------- install ---
    def install_argv(self, cfg: InstallerConfig | None = None) -> list[str]:
        cfg = cfg or self.current_config()
        return build_bootstrap_argv(cfg, bootstrap_path=self.bootstrap_path)

    def _redact(self, text: str) -> str:
        """Strip the user password from any line headed for the log view."""

        if self._password and self._password in text:
            return text.replace(self._password, "********")
        return text

    def _log(self, line: str) -> None:
        self.log_view.appendPlainText(self._redact(line))

    def start_install(self) -> None:
        cfg = self.current_config()
        ok, message = self.validate_page(5)
        if not ok:
            self.status_label.setText(message)
            return
        if not cfg.disk.startswith("/dev/"):
            self.status_label.setText("no target disk selected")
            return
        self._password = cfg.password
        argv = self.install_argv(cfg)
        self._installing = True
        self._stage = -1
        self.retry_button.setVisible(False)
        self.reboot_button.setVisible(False)
        self.progress_bar.setValue(0)
        self.stage_label.setText("stage: starting…")
        self._log(f"$ {' '.join(argv[1:5])} … --unattended (password redacted)")
        self._sync_nav()

        process = QProcess(self)
        process.setProgram(argv[0])
        process.setArguments(argv[1:])
        process.setProcessChannelMode(QProcess.ProcessChannelMode.MergedChannels)
        process.readyReadStandardOutput.connect(self._on_process_output)
        process.finished.connect(self._on_process_finished)
        self._process = process
        process.start()

    def _on_process_output(self) -> None:
        process = self._process
        if process is None:
            return
        while process.canReadLine():
            line = bytes(process.readLine()).decode("utf-8", "replace")
            self._log(line)
            stage = stage_for_line(line)
            if stage is not None and stage > self._stage:
                self._stage = stage
                self.progress_bar.setValue(stage + 1)
                self.stage_label.setText(f"stage: {STAGES[stage]}")

    def _on_process_finished(self, exit_code: int, _status: QProcess.ExitStatus) -> None:
        self._installing = False
        if exit_code == 0:
            self.progress_bar.setValue(len(STAGES))
            self.stage_label.setText(f"stage: {STAGES[-1]}")
            self._log("installer: installation completed successfully.")
            self.reboot_button.setVisible(True)
            self.retry_button.setVisible(False)
        else:
            self._log(f"installer: bootstrap failed with exit code {exit_code}.")
            self.retry_button.setVisible(True)
        self._sync_nav()

    def reboot_now(self) -> None:
        """Hand the live session back to systemd for a clean reboot."""

        self._log("installer: rebooting the live session…")
        if getattr(self, "_reboot_in_tests", False):  # pragma: no cover
            return
        subprocess.Popen(["systemctl", "reboot"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    def closeEvent(self, event) -> None:  # noqa: N802 - Qt naming
        process = self._process
        if process is not None and process.state() != QProcess.ProcessState.NotRunning:
            process.kill()
        super().closeEvent(event)

    # ----------------------------------------------------------- live ---
    def check_live_environment(self) -> dict[str, bool]:
        """Light read-only probe used to badge the Welcome page."""

        repo = self.bootstrap_path.parent.parent
        return {
            "bootstrap": self.bootstrap_path.is_file() or repo.name == "arch-ephemeros",
            "lsblk": bool(shutil_which("lsblk")),
            "archinstall_scripts": bool(shutil_which("pacstrap")) or self.bootstrap_path.is_file(),
        }

    def update_live_check(self) -> None:
        state = self.check_live_environment()
        marks = " · ".join(f"{name}: {'ok' if ok else 'missing'}" for name, ok in state.items())
        self.live_check_label.setText(f"live session check -- {marks}")


def shutil_which(name: str) -> str | None:
    """Small indirection so tests can stub PATH lookups."""

    import shutil

    return shutil.which(name)


def main(argv: Sequence[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if "--help" in args or "-h" in args:
        print(
            "Usage: ephemeros-installer [--dry-run]\n"
            "\n"
            "Graphical (PySide6) installer wizard for the Arch Ephemeros live\n"
            "ISO. Builds a bash /opt/arch-ephemeros/scripts/bootstrap.sh ... \n"
            "--unattended invocation and streams its log. --dry-run prints the\n"
            "planned bootstrap command for the default config and exits 0."
        )
        return 0
    if "--dry-run" in args:
        print(" ".join(build_bootstrap_argv(InstallerConfig(), dry_run=True)))
        return 0
    app = QApplication.instance() or QApplication(list(sys.argv[:1]))
    app.setApplicationName("ephemeros-installer")
    app.setApplicationDisplayName(APP_NAME)
    window = InstallerWindow()
    window.update_live_check()
    window.show()
    return int(app.exec())


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())

"""Tests for ``ephemeros.installer_gui`` -- the PySide6 live-ISO installer.

The pure helpers (lsblk parsing, password metering, bootstrap argv rendering,
stage mapping) are exercised without Qt event loops; the wizard is only built
against an offscreen QApplication so no root, disk or subprocess is touched.
"""

from __future__ import annotations

import json
import os
import unittest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtWidgets import QApplication

from ephemeros import installer_gui
from ephemeros.installer_gui import (
    DISK_CHOICES,
    DiskInfo,
    InstallerConfig,
    InstallerWindow,
    STAGES,
    build_bootstrap_argv,
    parse_lsblk_json,
    password_strength,
    stage_for_line,
)
from ephemeros.runner import EphemerosError

LSBLK_SAMPLE = {
    "blockdevices": [
        {"name": "loop0", "path": "/dev/loop0", "type": "loop", "size": "425961472",
         "rm": "0", "ro": "1"},
        {"name": "zram0", "path": "/dev/zram0", "type": "disk", "size": "0",
         "rm": "0", "ro": "0"},
        {"name": "sr0", "path": "/dev/sr0", "type": "rom", "size": "872415232",
         "rm": "1", "rom": "1"},
        {"name": "sda", "path": "/dev/sda", "type": "disk", "size": "137438953472",
         "model": "Virtio Disk", "rm": "0", "rom": "0", "ro": "0",
         "mountpoints": []},
        {"name": "sdb", "path": "/dev/sdb", "type": "disk", "size": "16000000000",
         "model": "USB STICK", "rm": "1", "rom": "0", "ro": "0",
         "mountpoints": ["/mnt/usb"]},
        {"name": "sdc", "path": "/dev/sdc", "type": "disk", "size": "80000000000",
         "rm": "0", "rom": "0", "ro": "1", "mountpoints": []},
        {"name": "sdd", "path": "/dev/sdd", "type": "disk", "size": "64000000000",
         "rm": "0", "rom": "0", "ro": "0",
         "mountpoints": ["/run/archiso/airootfs"]},
        {"name": "vda", "path": "/dev/vda", "type": "disk", "size": "17179869184",
         "model": "QEMU HARDDISK", "rm": "0", "rom": "0", "ro": "0",
         "mountpoint": None},
    ]
}


class DiskParsingTests(unittest.TestCase):
    def test_filters_only_installable_disks(self) -> None:
        disks = parse_lsblk_json(json.dumps(LSBLK_SAMPLE))
        names = [d.name for d in disks]
        self.assertIn("sda", names)
        self.assertIn("vda", names)
        # loop/zram/rom device types, removable media, read-only devices and
        # the live ISO's own mount are all excluded.
        self.assertNotIn("zram0", names)
        self.assertNotIn("sr0", names)
        self.assertNotIn("sdb", names)
        self.assertNotIn("sdc", names)
        self.assertNotIn("sdd", names)
        self.assertNotIn("loop0", names)

    def test_size_human_and_metadata(self) -> None:
        disks = {d.name: d for d in parse_lsblk_json(json.dumps(LSBLK_SAMPLE))}
        self.assertEqual(disks["sda"].size_human, "128.0 GiB")
        self.assertEqual(disks["vda"].size_human, "16.0 GiB")
        self.assertEqual(disks["sda"].model, "Virtio Disk")
        self.assertEqual(disks["sda"].path, "/dev/sda")
        self.assertEqual(disks["sda"].mountpoints, ())

    def test_mountpoint_legacy_string_form(self) -> None:
        raw = json.dumps({"blockdevices": [
            {"name": "sda", "type": "disk", "size": 500000000000,
             "rm": "0", "ro": "0", "mountpoint": "/mnt/archiso"},
            {"name": "sdb", "type": "disk", "size": 500000000000,
             "rm": "0", "ro": "0", "mountpoint": ""},
        ]})
        disks = parse_lsblk_json(raw)
        self.assertEqual([d.name for d in disks], ["sdb"])

    def test_malformed_json_raises_disk_probe_failed(self) -> None:
        for bad in ("", "   not json {{{", json.dumps([1, 2, 3]),
                    json.dumps({"nope": []}),
                    json.dumps({"blockdevices": ["garbage"]}),
                    json.dumps({"blockdevices": [{"name": "sda", "type": "disk",
                                                  "size": "lots"}]})):
            with self.subTest(bad=bad[:24]):
                with self.assertRaises(EphemerosError) as ctx:
                    parse_lsblk_json(bad)
                self.assertEqual(ctx.exception.code, "DISK_PROBE_FAILED")

    def test_diskinfo_describe(self) -> None:
        disk = DiskInfo(path="/dev/vda", name="vda", size_bytes=2 * 1024**3,
                        model="QEMU", mountpoints=("/x",))
        self.assertIn("2.0 GiB", disk.describe())
        self.assertIn("/dev/vda", disk.describe())


class PasswordStrengthTests(unittest.TestCase):
    def test_empty_password(self) -> None:
        self.assertEqual(password_strength(""), ("empty", 0))

    def test_common_and_repeated_are_weak(self) -> None:
        for pw in ("password", "12345678", "aaaaaaaaaaaa"):
            label, score = password_strength(pw)
            self.assertEqual(label, "weak", pw)
            self.assertLess(score, 40)

    def test_score_grows_with_length_and_variety(self) -> None:
        weak = password_strength("abcdef")[1]
        fair = password_strength("abcdefg1")[1]
        strong = password_strength("Tr0ub4dor&3-x7k")[1]
        self.assertLess(weak, fair)
        self.assertLess(fair, strong)
        self.assertGreaterEqual(strong, 85)

    def test_score_bounds_and_labels(self) -> None:
        label, score = password_strength("Xk9#mQ2$vL7@pR4w")
        self.assertLessEqual(score, 100)
        self.assertIn(label, {"good", "strong"})
        for pw in ("a", "Ab1!", "Ab1cdefghij", "Ab1cdefghij&longpass"):
            got_label, got_score = password_strength(pw)
            self.assertGreaterEqual(got_score, 0)
            self.assertIn(got_label, {"weak", "fair", "good", "strong"})


class BootstrapArgvTests(unittest.TestCase):
    def test_default_argv_covers_all_v030_flags(self) -> None:
        argv = build_bootstrap_argv(InstallerConfig(disk="/dev/vda"))
        joined = " ".join(argv)
        self.assertEqual(argv[:2], ["bash", str(installer_gui.DEFAULT_BOOTSTRAP_SCRIPT)])
        for expected in (
            "--disk /dev/vda",
            "--user arch",
            "--hostname ephemeros",
            "--bootloader grub",
            "--preset casual",
            "--locale en_US.UTF-8",
            "--keymap us",
            "--timezone UTC",
            "--palette nordic-frost",
            "--sddm-theme astronaut",
            "--grub-mode preset-sync",
            "--unattended",
        ):
            self.assertIn(expected, joined)
        self.assertNotIn("--password", argv)
        self.assertNotIn("--auto-reset", argv)
        self.assertNotIn("--dry-run", argv)

    def test_password_only_when_nonempty(self) -> None:
        with_pw = build_bootstrap_argv(InstallerConfig(disk="/dev/vda", password="s3cr3t!!"))
        self.assertIn("--password", with_pw)
        self.assertIn("s3cr3t!!", with_pw)
        without = build_bootstrap_argv(InstallerConfig(disk="/dev/vda", password=""))
        self.assertNotIn("--password", without)

    def test_dry_run_auto_reset_and_custom_path(self) -> None:
        argv = build_bootstrap_argv(
            InstallerConfig(disk="/dev/vda", auto_reset=True),
            bootstrap_path="/srv/bootstrap.sh",
            dry_run=True,
        )
        self.assertIn("--dry-run", argv)
        self.assertIn("--auto-reset", argv)
        self.assertEqual(argv[1], "/srv/bootstrap.sh")
        self.assertEqual(argv[-1], "--unattended")

    def test_config_field_defaults(self) -> None:
        cfg = InstallerConfig()
        for field in ("language", "locale", "keymap", "timezone", "disk", "username",
                      "hostname", "password", "preset", "variant", "palette",
                      "bootloader", "grub_mode", "sddm_theme", "auto_reset"):
            self.assertTrue(hasattr(cfg, field), f"InstallerConfig.{field} missing")


class StageMappingTests(unittest.TestCase):
    def test_stage_order_for_representative_lines(self) -> None:
        samples = {
            "bootstrap: partitioning /dev/vda: 512MiB FAT32 ESP + Btrfs root": 0,
            "bootstrap: pacstrap into /mnt": 1,
            "bootstrap: creating btrfs subvolumes @golden-root": 2,
            "bootstrap: snapshotting @golden-root -> @live-root": 2,
            "bootstrap: installing SDDM anime/styled themes": 3,
            "bootstrap: rendering the GRUB gfxmenu theme": 3,
            "bootstrap: installing GRUB to the ESP": 4,
            "bootstrap: bootloader sync done": 4,
            "bootstrap: complete. Review, then: umount -R /mnt && reboot": 5,
        }
        mapped = [stage_for_line(line) for line in samples]
        self.assertEqual(mapped, sorted(mapped))
        self.assertEqual(mapped, list(samples.values()))
        self.assertEqual(mapped[-1], len(STAGES) - 1)

    def test_noise_and_layout_markers(self) -> None:
        self.assertIsNone(stage_for_line("downloading extra.db"))
        self.assertIsNone(stage_for_line(""))
        self.assertEqual(stage_for_line("limine install --uefi"), 4)
        self.assertEqual(stage_for_line("btrfs subvolume snapshot /mnt/.ephemeros-top"), 2)

    def test_disk_layout_preview_rows(self) -> None:
        names = [name for name, _ in DISK_CHOICES]
        for expected in ("@golden-root", "@live-root", "@persist"):
            self.assertIn(expected, names)


class WindowTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.app = QApplication.instance() or QApplication([])
        cls.disks = [
            DiskInfo(path="/dev/vda", name="vda", size_bytes=128 * 1024**3,
                     model="QEMU"),
            DiskInfo(path="/dev/sda", name="sda", size_bytes=64 * 1024**3),
        ]

    def make_window(self) -> InstallerWindow:
        return InstallerWindow(disks=self.disks)

    def test_seven_pages_and_sidebar(self) -> None:
        window = self.make_window()
        self.assertEqual(window.pages.count(), 7)
        self.assertEqual(window.steps.count(), 7)
        self.assertEqual(
            [w.objectName() for w in (window.pages.widget(i) for i in range(7))],
            ["page_welcome", "page_region", "page_storage", "page_account",
             "page_look", "page_summary", "page_install"],
        )
        self.assertEqual(window._current_index(), 0)
        self.assertTrue(window.styleSheet())

    def test_disk_table_populated_and_selected(self) -> None:
        window = self.make_window()
        self.assertEqual(window.disk_table.rowCount(), 2)
        self.assertEqual(window.selected_disk(), "/dev/vda")
        window.disk_table.selectRow(1)
        self.assertEqual(window.selected_disk(), "/dev/sda")
        self.assertIn("disk: /dev/sda", window.disk_status_pill.text())

    def test_language_combo_drives_locale(self) -> None:
        window = self.make_window()
        window.language_combo.setCurrentText("Čeština")
        self.assertEqual(window.locale_combo.currentText(), "cs_CZ.UTF-8")
        cfg = window.current_config()
        self.assertEqual((cfg.language, cfg.locale), ("cs", "cs_CZ.UTF-8"))

    def test_navigation_and_validation(self) -> None:
        window = self.make_window()
        window._go_next()  # welcome
        window._go_next()  # region
        self.assertEqual(window._current_index(), 2)
        window._go_next()  # storage (disk preselected)
        self.assertEqual(window._current_index(), 3)
        # invalid username blocks advancing
        window.username_edit.setText("BAD USER!")
        window.password_edit.setText("Str0ng!Passw0rd")
        window.password_confirm_edit.setText("Str0ng!Passw0rd")
        window._go_next()
        self.assertEqual(window._current_index(), 3)
        self.assertIn("username", window.status_label.text())
        # password mismatch blocks
        window.username_edit.setText("eph")
        window.password_confirm_edit.setText("different")
        window._go_next()
        self.assertEqual(window._current_index(), 3)
        self.assertIn("match", window.status_label.text())
        # valid account passes, summary needs the destructive confirmation
        window.password_confirm_edit.setText("Str0ng!Passw0rd")
        window._go_next()
        self.assertEqual(window._current_index(), 4)
        window._go_next()
        self.assertEqual(window._current_index(), 5)
        self.assertIn("DESTRUCTIVE", window.danger_banner.text())
        window._go_next()
        self.assertEqual(window._current_index(), 5)  # confirmation missing
        self.assertIn("confirm", window.status_label.text().lower())
        window.confirm_write_check.setChecked(True)
        window._go_next()
        self.assertEqual(window._current_index(), 6)
        window._go_back()
        self.assertEqual(window._current_index(), 5)

    def test_password_meter_updates_strength_bar(self) -> None:
        window = self.make_window()
        self.assertEqual(window.strength_bar.value(), 0)
        window.password_edit.setText("weak")
        self.assertLess(window.strength_bar.value(), 40)
        window.password_edit.setText("Tr0ub4dor&3-x7k")
        self.assertGreaterEqual(window.strength_bar.value(), 85)
        self.assertIn("strong", window.strength_label.text())

    def test_palette_switch_restyles_window(self) -> None:
        window = self.make_window()
        window._apply_palette("editorial-light")
        from ephemeros.palettes import get_palette

        ink = get_palette("editorial-light").bg
        self.assertIn(ink, window.styleSheet())
        self.assertEqual(window.palette_status_pill.text(), "palette: editorial-light")
        window.palette_buttons["midnight-indigo"].click()
        self.assertIn(get_palette("midnight-indigo").bg, window.styleSheet())

    def test_summary_and_argv_never_leak_password(self) -> None:
        secret = "S3cr3t-L1ve-Pw!"
        window = self.make_window()
        window.password_edit.setText(secret)
        window.password_confirm_edit.setText(secret)
        cfg = window.current_config()
        self.assertEqual(cfg.password, secret)
        summary = window.summary_text(cfg)
        self.assertNotIn(secret, summary)
        self.assertIn("<set, never logged>", summary)
        self.assertNotIn(secret, window._redact(" ".join(window.install_argv(cfg))))
        self.assertIn("********", window._redact(f"chpasswd: {secret}"))
        argv = window.install_argv(cfg)
        self.assertEqual(argv, build_bootstrap_argv(cfg, bootstrap_path=window.bootstrap_path))
        self.assertIn("--password", argv)
        self.assertIn(secret, argv)  # argv is in-memory only, never a log line

    def test_look_page_controls_expose_v030_choices(self) -> None:
        window = self.make_window()
        presets = [window.preset_combo.itemText(i) for i in range(window.preset_combo.count())]
        variants = [window.variant_combo.itemText(i) for i in range(window.variant_combo.count())]
        keymaps = [window.keymap_combo.itemText(i) for i in range(window.keymap_combo.count())]
        self.assertEqual(presets, ["casual", "work", "plain-hyprland"])
        for expected in ("ephemeros-dots", "lucid", "caelestia", "niri", "plasma",
                         "gnome", "focus-niri", "focus-hyprland"):
            self.assertIn(expected, variants)
        for expected in ("us", "cz-qwertz", "de", "uk"):
            self.assertIn(expected, keymaps)
        self.assertEqual(len(window.palette_buttons), 4)
        window.auto_reset_check.setChecked(True)
        cfg = window.current_config()
        self.assertTrue(cfg.auto_reset)
        self.assertEqual(cfg.bootloader, "grub")
        self.assertEqual(cfg.grub_mode, "preset-sync")
        self.assertEqual(cfg.sddm_theme, "astronaut")

    def test_failed_install_maps_to_retry_button(self) -> None:
        window = self.make_window()
        window._installing = True
        window._on_process_finished(1, "CrashExit")
        self.assertFalse(window._installing)
        self.assertFalse(window.retry_button.isHidden())
        self.assertTrue(window.reboot_button.isHidden())
        window._on_process_finished(0, "NormalExit")
        self.assertFalse(window.reboot_button.isHidden())
        self.assertTrue(window.retry_button.isHidden())
        self.assertEqual(window.progress_bar.value(), len(STAGES))

    def test_main_dry_run_prints_argv(self) -> None:
        self.assertEqual(installer_gui.main(["--dry-run"]), 0)
        self.assertEqual(installer_gui.main(["--help"]), 0)


if __name__ == "__main__":
    unittest.main()

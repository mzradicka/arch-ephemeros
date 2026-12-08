#!/usr/bin/env bash
## ArchISO profile metadata for arch-ephemeros (consumed by mkarchiso).

iso_name="arch-ephemeros"
iso_label="EPHEMEROS_020"
iso_publisher="arch-ephemeros"
iso_application="Arch Ephemeros Live & Installer ISO"
iso_version="0.2.0"
install_dir="arch"
buildmodes=('iso')
bootmodes=('bios.syslinux.mbr' 'bios.syslinux.eltorito'
           'uefi-ia32.systemd-boot.esp' 'uefi-x64.systemd-boot.esp'
           'uefi-ia32.systemd-boot.eltorito' 'uefi-x64.systemd-boot.eltorito')
arch="x86_64"
pacman_conf="pacman.conf"
airootfs_image_type="squashfs"
airootfs_image_tool_options=('-comp' 'zstd')
file_permissions=(
  ["/etc/shadow"]="0:0:400"
  ["/root"]="0:0:750"
  ["/usr/local/bin/ephemeros-live-setup"]="0:0:755"
)

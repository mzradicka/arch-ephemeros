#!/usr/bin/env bash
## ArchISO profile metadata for arch-ephemeros (consumed by mkarchiso).

iso_name="arch-ephemeros"
iso_label="EPHEMEROS_030"
iso_publisher="arch-ephemeros"
iso_application="Arch Ephemeros Live & Installer ISO"
iso_version="0.3.0"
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
  ["/root/.bash_profile"]="0:0:755"
  ["/etc/labwc/autostart"]="0:0:755"
  ["/usr/local/bin/ephemeros-live-setup"]="0:0:755"
  ["/usr/local/bin/ephemeros-live-gui"]="0:0:755"
  ["/usr/local/bin/ephemeros-ctl"]="0:0:755"
  ["/usr/local/bin/ephemeros-ui"]="0:0:755"
  ["/usr/local/bin/ephemeros-installer"]="0:0:755"
  ["/usr/local/bin/ephemeros-dotsctl"]="0:0:755"
  ["/usr/local/bin/ephemeros-dots-settings"]="0:0:755"
)

#!/bin/bash
# ONE-TIME, run as root:  sudo bash /srv/prepper/agent/ssd-setup-root.sh
# Wipes ONLY the Nusyn NSP30-1T USB SSD, makes GPT + one ext4 "prepperdata", mounts at /srv/prepper-data.
set -euo pipefail
DEV=/dev/sda
[ "$(cat /sys/block/sda/device/model 2>/dev/null | xargs)" = "NSP30-1T" ] || { echo "ABORT: sda model is not NSP30-1T"; exit 1; }
SZ=$(blockdev --getsize64 $DEV); [ "$SZ" -gt 1000000000000 ] && [ "$SZ" -lt 1100000000000 ] || { echo "ABORT: size $SZ"; exit 1; }
[ "$(findmnt -n -o SOURCE / | sed 's/p2$//')" != "$DEV" ] || { echo "ABORT: sda is root"; exit 1; }
! findmnt -rn -S "${DEV}1" && ! findmnt -rn -S "${DEV}2" || { echo "ABORT: sda mounted"; exit 1; }
sgdisk --zap-all $DEV
sgdisk -n 1:0:0 -t 1:8300 -c 1:prepperdata $DEV
partprobe $DEV; sleep 2
mkfs.ext4 -F -L prepperdata -m 0 ${DEV}1
UUID=$(blkid -s UUID -o value ${DEV}1)
cp -a /etc/fstab /etc/fstab.bak-2026-12-02-ssd
mkdir -p /srv/prepper-data
echo "UUID=$UUID /srv/prepper-data ext4 defaults,nofail,noatime 0 2" >> /etc/fstab
systemctl daemon-reload
mount /srv/prepper-data
chown BOX_USER:BOX_USER /srv/prepper-data
df -h /srv/prepper-data; lsblk -o NAME,MODEL,SIZE,FSTYPE,LABEL,UUID,MOUNTPOINT $DEV

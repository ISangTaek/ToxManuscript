#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")/.."
umask 077
tmp=$(mktemp data/backups/.capacity.XXXXXXXX)
for mount in /srv /mnt/backup; do
  if mountpoint -q "$mount"; then
    LC_ALL=C df -B1 --output=target,used,avail "$mount" | tail -n 1
  fi
done > "$tmp"
chgrp 10001 "$tmp"
chmod 640 "$tmp"
mv -f -- "$tmp" data/backups/.capacity

#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")/.."
umask 077
tmp=$(mktemp data/backups/.inventory.XXXXXXXX)
{
  for dir in "$PWD/data/backups" /mnt/backup/weidu-editorial-backup; do
    echo "$dir"
    if [[ "$dir" == /mnt/backup/* ]] && ! mountpoint -q /mnt/backup; then
      echo unavailable
    elif [[ -d "$dir" ]]; then
      find "$dir" -maxdepth 1 -type f \( -name '*.tar' -o -name '*.tar.gpg' -o -name '*.dump' \) -printf '%T@ %s %f\n' | sort -rn
    else
      echo unavailable
    fi
  done
} > "$tmp"
chgrp 10001 "$tmp"
chmod 640 "$tmp"
mv -f -- "$tmp" data/backups/.inventory

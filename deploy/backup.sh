#!/usr/bin/env bash
set -euo pipefail
umask 077
root="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$root"
compose=(docker compose --env-file .env -f deploy/compose.yaml)
install -d -o root -g 10001 -m 0750 data/backups
stamp="$(date +%Y%m%d-%H%M%S)"
stage="$(mktemp -d "data/backups/.stage-$stamp.XXXXXXXX")"
trap 'rm -f -- "$stage/weidu.dump" "$stage/files.tar.gz"; rmdir -- "$stage"; bash deploy/backup-status.sh' EXIT
"${compose[@]}" exec -T db pg_dump -U weidu -d weidu -Fc > "$stage/weidu.dump"
tar -czf "$stage/files.tar.gz" .env data/attachments gateway/caddy/pki
tar -cf "data/backups/.weidu-$stamp.tar.tmp" -C "$stage" weidu.dump files.tar.gz
mv -- "data/backups/.weidu-$stamp.tar.tmp" "data/backups/weidu-$stamp.tar"
find data/backups -maxdepth 1 -type f -name 'weidu-*.tar' -mtime +14 -delete
printf 'Backup stored: %s\n' "data/backups/weidu-$stamp.tar"


# Optional second disk. Fail visibly if configured but unavailable.
key=/etc/weidu-editorial/backup.key
if [[ -s "$key" ]]; then
  mountpoint -q /mnt/backup
  vault=/mnt/backup/weidu-editorial-backup
  install -d -o root -g root -m 0700 "$vault"
  copy="$vault/weidu-$stamp.tar.gpg"
  gpg --batch --pinentry-mode loopback --passphrase-file "$key" --symmetric --cipher-algo AES256 --compress-algo none --output "$copy.tmp" "data/backups/weidu-$stamp.tar"
  gpg --batch --pinentry-mode loopback --passphrase-file "$key" --decrypt "$copy.tmp" | cmp - "data/backups/weidu-$stamp.tar"
  mv -- "$copy.tmp" "$copy"
  find "$vault" -maxdepth 1 -type f -name 'weidu-*.tar.gpg' -mtime +30 -delete
  echo "Encrypted second copy verified"
fi

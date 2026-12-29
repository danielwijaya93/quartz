#!/usr/bin/env bash
set -euo pipefail

if [[ "${EUID:-$(id -u)}" -eq 0 ]]; then
  echo "ERROR: Run this script as your normal user (without sudo)." >&2
  exit 1
fi

USER_SYSTEMD_DIR="${HOME}/.config/systemd/user"
BACKUP_DIR="${USER_SYSTEMD_DIR}/quartz-phase4a-backup"

echo "=== Phase 4A Rollback: Restore Python quartz-channel-* services ==="

if [[ ! -d "${BACKUP_DIR}" ]]; then
  echo "ERROR: Backup directory ${BACKUP_DIR} not found." >&2
  exit 1
fi

shopt -s nullglob
BACKUPS=("${BACKUP_DIR}"/quartz-channel*.service)
shopt -u nullglob

for b in "${BACKUPS[@]}"; do
  base="$(basename "$b")"
  cp -a "$b" "${USER_SYSTEMD_DIR}/${base}"
  echo "  restored ${base}"
done

systemctl --user daemon-reload
for b in "${BACKUPS[@]}"; do
  base="$(basename "$b")"
  systemctl --user restart "${base}"
  echo "  ${base}: $(systemctl --user is-active "${base}" || true)"
done
echo "Rollback complete."

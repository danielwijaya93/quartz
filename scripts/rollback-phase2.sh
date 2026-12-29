#!/usr/bin/env bash
set -euo pipefail

if [[ "${EUID:-$(id -u)}" -eq 0 ]]; then
  echo "ERROR: Run this script as your normal user (without sudo); it invokes sudo internally." >&2
  exit 1
fi

BACKUP_DIR="/etc/systemd/system/quartz-phase2-backup"

echo "=== Phase 2 Rollback: Restore Python quartz-proxy-* & quartz-sudo-* ==="

if [[ ! -d "${BACKUP_DIR}" ]]; then
  echo "ERROR: Backup directory ${BACKUP_DIR} not found." >&2
  exit 1
fi

for unit in quartz-proxy-agy.service quartz-proxy-quartz.service quartz-sudo-broker.service quartz-sudo-web.service; do
  if [[ -f "${BACKUP_DIR}/${unit}" ]]; then
    sudo cp -a "${BACKUP_DIR}/${unit}" "/etc/systemd/system/${unit}"
    echo "  restored ${unit}"
  fi
done

sudo systemctl daemon-reload
sudo systemctl restart quartz-proxy-agy.service quartz-proxy-quartz.service quartz-sudo-broker.service quartz-sudo-web.service

for unit in quartz-proxy-agy.service quartz-proxy-quartz.service quartz-sudo-broker.service quartz-sudo-web.service; do
  echo "  ${unit}: $(systemctl is-active "$unit" || true)"
done
echo "Rollback complete."

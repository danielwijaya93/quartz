#!/usr/bin/env bash
set -euo pipefail

if [[ "${EUID:-$(id -u)}" -eq 0 ]]; then
  echo "ERROR: Run this script as your normal user (without sudo); it invokes sudo internally." >&2
  exit 1
fi

QUARTZ_DIR="${HOME}/quartz"
QUARTZ_GO_BIN="${QUARTZ_DIR}/dist/quartz-go"
USER_SYSTEMD_DIR="${HOME}/.config/systemd/user"
BACKUP_DIR="${USER_SYSTEMD_DIR}/quartz-phase4a-backup"

echo "=== Phase 4A Cutover: Go quartz-channel-* (email & ACP direct) ==="

if [[ ! -f "${QUARTZ_GO_BIN}" ]]; then
  echo "ERROR: Missing ${QUARTZ_GO_BIN}" >&2
  exit 1
fi

echo "[1/5] Installing updated /usr/local/bin/quartz-go (Phase 4A superset, sudo required)..."
sudo install -m 0755 "${QUARTZ_GO_BIN}" /usr/local/bin/quartz-go
/usr/local/bin/quartz-go --version

echo "[2/5] Discovering user systemd units (${USER_SYSTEMD_DIR}/quartz-channel*.service)..."
shopt -s nullglob
UNITS=("${USER_SYSTEMD_DIR}"/quartz-channel*.service)
shopt -u nullglob

if [[ ${#UNITS[@]} -eq 0 ]]; then
  echo "WARNING: No quartz-channel*.service user units found in ${USER_SYSTEMD_DIR}."
  exit 0
fi

mkdir -p "${BACKUP_DIR}"
for u in "${UNITS[@]}"; do
  base="$(basename "$u")"
  if [[ ! -f "${BACKUP_DIR}/${base}" ]]; then
    cp -a "$u" "${BACKUP_DIR}/${base}"
    echo "      backed up ${base}"
  fi
done

echo "[3/5] Updating ExecStart -> /usr/local/bin/quartz-go channel ..."
for u in "${UNITS[@]}"; do
  sed -i 's|^ExecStart=.*quartz channel |ExecStart=/usr/local/bin/quartz-go channel |' "$u"
  echo "      updated $(basename "$u")"
done

echo "[4/5] Reloading user systemd & restarting channel services..."
systemctl --user daemon-reload
for u in "${UNITS[@]}"; do
  base="$(basename "$u")"
  systemctl --user restart "${base}"
done

sleep 1.5

echo "[5/5] Verifying service health & total Go fleet RSS..."
for u in "${UNITS[@]}"; do
  base="$(basename "$u")"
  echo "  ${base}: $(systemctl --user is-active "${base}" || true)"
done
echo "--- Total Go Fleet Live RSS (dw-portal + quartz-mail + quartz-go) ---"
ps -eo pid,rss,pmem,user,args | grep -E 'dw-portal|/usr/local/bin/quartz-mail|/usr/local/bin/quartz-go' | grep -v grep | awk '{sum+=$2; print} END {printf "TOTAL RSS: %.1f MB\n", sum/1024}'
echo ""
echo "Rollback anytime with: bash ${QUARTZ_DIR}/scripts/rollback-phase4a.sh"

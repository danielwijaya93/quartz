#!/usr/bin/env bash
set -euo pipefail

if [[ "${EUID:-$(id -u)}" -eq 0 ]]; then
  echo "ERROR: Run this script as your normal user (without sudo); it invokes sudo internally." >&2
  exit 1
fi

QUARTZ_DIR="${HOME}/quartz"
QUARTZ_GO_BIN="${QUARTZ_DIR}/dist/quartz-go"
BACKUP_DIR="/etc/systemd/system/quartz-phase2-backup"

echo "=== Phase 2 Cutover: Go quartz-proxy-* & quartz-sudo-* ==="

if [[ ! -f "${QUARTZ_GO_BIN}" ]]; then
  echo "ERROR: Missing ${QUARTZ_GO_BIN}. Build it first with: cd ~/quartz && go build -o dist/quartz-go ./cmd/quartz" >&2
  exit 1
fi

echo "[1/5] Installing /usr/local/bin/quartz-go (leaving Python ~/.local/bin/quartz untouched)..."
sudo install -m 0755 "${QUARTZ_GO_BIN}" /usr/local/bin/quartz-go
/usr/local/bin/quartz-go --version

echo "[2/5] Backing up original Python systemd unit files to ${BACKUP_DIR}..."
sudo mkdir -p "${BACKUP_DIR}"
for unit in quartz-proxy-agy.service quartz-proxy-quartz.service quartz-sudo-broker.service quartz-sudo-web.service; do
  if [[ -f "/etc/systemd/system/${unit}" ]] && [[ ! -f "${BACKUP_DIR}/${unit}" ]]; then
    sudo cp -a "/etc/systemd/system/${unit}" "${BACKUP_DIR}/${unit}"
    echo "      backed up ${unit}"
  fi
done

echo "[3/5] Updating ExecStart in the 4 systemd units to /usr/local/bin/quartz-go..."
sudo sed -i 's|^ExecStart=.*quartz channel mailbox-proxy|ExecStart=/usr/local/bin/quartz-go channel mailbox-proxy|' \
  /etc/systemd/system/quartz-proxy-agy.service \
  /etc/systemd/system/quartz-proxy-quartz.service

sudo sed -i 's|^ExecStart=.*quartz\.sudo\.broker|ExecStart=/usr/local/bin/quartz-go sudo broker|' \
  /etc/systemd/system/quartz-sudo-broker.service

sudo sed -i 's|^ExecStart=.*quartz\.sudo\.web|ExecStart=/usr/local/bin/quartz-go sudo web|' \
  /etc/systemd/system/quartz-sudo-web.service

echo "[4/5] Reloading systemd and restarting the 4 services..."
sudo systemctl daemon-reload
sudo systemctl restart quartz-proxy-agy.service quartz-proxy-quartz.service quartz-sudo-broker.service quartz-sudo-web.service

sleep 1

echo "[5/5] Verifying service health & live RSS..."
for unit in quartz-proxy-agy.service quartz-proxy-quartz.service quartz-sudo-broker.service quartz-sudo-web.service; do
  state=$(systemctl is-active "$unit" || true)
  echo "  ${unit}: ${state}"
done
echo "--- Live RSS (quartz-go) ---"
ps -eo pid,rss,pmem,user,args | grep '/usr/local/bin/quartz-go' | grep -v grep || true
echo ""
echo "Rollback anytime with: bash ${QUARTZ_DIR}/scripts/rollback-phase2.sh"

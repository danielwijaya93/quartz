#!/usr/bin/env bash
set -euo pipefail

if [[ "${EUID:-$(id -u)}" -eq 0 ]]; then
  echo "ERROR: Run this script as your normal user (without sudo); it invokes sudo internally." >&2
  exit 1
fi

QUARTZ_DIR="${HOME}/quartz"
QUARTZ_GO_BIN="${QUARTZ_DIR}/dist/quartz-go"

echo "=== Phase 4B Cutover: Promote Go quartz v2.0.0 to /usr/local/bin/quartz ==="

if [[ ! -f "${QUARTZ_GO_BIN}" ]]; then
  echo "ERROR: Missing ${QUARTZ_GO_BIN}" >&2
  exit 1
fi

echo "[1/3] Installing /usr/local/bin/quartz and updating /usr/local/bin/quartz-go (sudo required)..."
sudo install -m 0755 "${QUARTZ_GO_BIN}" /usr/local/bin/quartz
sudo install -m 0755 "${QUARTZ_GO_BIN}" /usr/local/bin/quartz-go
/usr/local/bin/quartz --version

echo "[2/3] Backing up legacy Python ~/.local/bin/quartz -> ~/.local/bin/quartz.bak-python (if present)..."
if [[ -e "${HOME}/.local/bin/quartz" ]] && [[ ! -e "${HOME}/.local/bin/quartz.bak-python" ]]; then
  mv "${HOME}/.local/bin/quartz" "${HOME}/.local/bin/quartz.bak-python"
  echo "      moved ~/.local/bin/quartz -> ~/.local/bin/quartz.bak-python"
fi

echo "[3/3] Verifying PATH resolution & doctor checks..."
which quartz
quartz --version
quartz sudo doctor || true
echo ""
echo "Rollback anytime with: bash ${QUARTZ_DIR}/scripts/rollback-phase4b.sh"

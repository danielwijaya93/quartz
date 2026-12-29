#!/usr/bin/env bash
set -euo pipefail

if [[ "${EUID:-$(id -u)}" -eq 0 ]]; then
  echo "ERROR: Run this script as your normal user (without sudo); it invokes sudo internally." >&2
  exit 1
fi

echo "=== Phase 4B Rollback: Restore Python ~/.local/bin/quartz ==="

if [[ -e "${HOME}/.local/bin/quartz.bak-python" ]]; then
  mv "${HOME}/.local/bin/quartz.bak-python" "${HOME}/.local/bin/quartz"
  echo "  restored ~/.local/bin/quartz"
fi

if [[ -f /usr/local/bin/quartz ]]; then
  sudo rm -f /usr/local/bin/quartz
  echo "  removed /usr/local/bin/quartz"
fi

which quartz
echo "Rollback complete."

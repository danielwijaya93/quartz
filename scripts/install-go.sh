#!/bin/sh
# Install or upgrade the standalone Quartz Go companion daemon binary (quartz-go)
# from GitHub Releases. Leaves the Python `quartz` CLI untouched.
# Supports Linux (amd64/arm64), macOS (arm64), and Termux on Android (arm64).
# Verifies SHA-256 against SHA256SUMS.txt before installing.
#
# Usage:
#   curl -fsSL https://raw.githubusercontent.com/danielwijaya93/quartz/main/scripts/install-go.sh | sudo sh
#   # Or on Termux (installs to $PREFIX/bin/quartz-go):
#   curl -fsSL https://raw.githubusercontent.com/danielwijaya93/quartz/main/scripts/install-go.sh | sh
#   # Pin a specific release tag:
#   curl -fsSL https://raw.githubusercontent.com/danielwijaya93/quartz/main/scripts/install-go.sh | VERSION=v2.0.0 sudo -E sh
set -eu

REPO="${REPO:-danielwijaya93/quartz}"
VERSION="${VERSION:-latest}"

IS_TERMUX=0
if [ -n "${TERMUX_VERSION:-}" ]; then
  IS_TERMUX=1
elif [ -d "/data/data/com.termux/files/usr/bin" ]; then
  IS_TERMUX=1
  PREFIX="${PREFIX:-/data/data/com.termux/files/usr}"
else
  case "${PREFIX:-}" in
    *com.termux*)
      if [ -d "${PREFIX}/bin" ]; then
        IS_TERMUX=1
      fi
      ;;
  esac
fi

OS="$(uname -s | tr '[:upper:]' '[:lower:]')"
ARCH="$(uname -m)"

if [ "$IS_TERMUX" -eq 1 ]; then
  case "${ARCH}" in
    aarch64|arm64) ARTIFACT="quartz-go-android-arm64" ;;
    *)
      echo "ERROR: unsupported Termux architecture ${ARCH}" >&2
      exit 1
      ;;
  esac
else
  case "${OS}/${ARCH}" in
    linux/x86_64|linux/amd64)    ARTIFACT="quartz-go-linux-amd64" ;;
    linux/aarch64|linux/arm64)   ARTIFACT="quartz-go-linux-arm64" ;;
    darwin/arm64|darwin/aarch64) ARTIFACT="quartz-go-darwin-arm64" ;;
    android/aarch64|android/arm64) ARTIFACT="quartz-go-android-arm64" ;;
    *)
      echo "ERROR: unsupported platform ${OS}/${ARCH}" >&2
      exit 1
      ;;
  esac
fi

if [ "$IS_TERMUX" -eq 1 ]; then
  INSTALL_DIR="${INSTALL_DIR:-${PREFIX}/bin}"
elif [ "$(id -u)" -eq 0 ]; then
  INSTALL_DIR="${INSTALL_DIR:-/usr/local/bin}"
else
  INSTALL_DIR="${INSTALL_DIR:-$HOME/.local/bin}"
fi

if [ "$VERSION" = "latest" ]; then
  BASE_URL="https://github.com/${REPO}/releases/latest/download"
else
  BASE_URL="https://github.com/${REPO}/releases/download/${VERSION}"
fi

TMP_DIR="$(mktemp -d)"
trap 'rm -rf "$TMP_DIR"' EXIT

echo "==> Downloading ${ARTIFACT} (${VERSION})..."
curl --proto '=https' --tlsv1.2 -fsSL "${BASE_URL}/${ARTIFACT}" -o "${TMP_DIR}/${ARTIFACT}"
curl --proto '=https' --tlsv1.2 -fsSL "${BASE_URL}/SHA256SUMS.txt" -o "${TMP_DIR}/SHA256SUMS.txt"

EXPECTED="$(grep " ${ARTIFACT}\$" "${TMP_DIR}/SHA256SUMS.txt" | head -n 1 | awk '{print $1}' || true)"
if [ -z "$EXPECTED" ]; then
  echo "ERROR: ${ARTIFACT} not found in SHA256SUMS.txt" >&2
  exit 1
fi

if command -v sha256sum >/dev/null 2>&1; then
  ACTUAL="$(sha256sum "${TMP_DIR}/${ARTIFACT}" | awk '{print $1}')"
elif command -v shasum >/dev/null 2>&1; then
  ACTUAL="$(shasum -a 256 "${TMP_DIR}/${ARTIFACT}" | awk '{print $1}')"
else
  echo "ERROR: neither sha256sum nor shasum found" >&2
  exit 1
fi

if [ "$ACTUAL" != "$EXPECTED" ]; then
  echo "ERROR: SHA-256 mismatch for ${ARTIFACT} (expected ${EXPECTED}, got ${ACTUAL})" >&2
  exit 1
fi
echo "==> Checksum verified (${ACTUAL})"

mkdir -p "${INSTALL_DIR}"
STAGE_PATH="${INSTALL_DIR}/.quartz-go.new.$$"
install -m 0755 "${TMP_DIR}/${ARTIFACT}" "${STAGE_PATH}"
if ! mv -f "${STAGE_PATH}" "${INSTALL_DIR}/quartz-go"; then
  rm -f "${STAGE_PATH}"
  exit 1
fi
echo "==> Installed $("${INSTALL_DIR}/quartz-go" --version 2>/dev/null || echo quartz-go) to ${INSTALL_DIR}/quartz-go"

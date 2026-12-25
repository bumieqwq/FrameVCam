#!/usr/bin/env bash
# Generate Flathub-compatible offline Flatpak source manifests (`cargo-sources.json` & `python3-deps.json`).
#
# Prerequisites:
#   pip install flatpak-pip-generator aiohttp tomlkit
#   Download flatpak-cargo-generator.py from https://github.com/flatpak/flatpak-builder-tools
#
# Usage:
#   ./packaging/flatpak/generate_offline_sources.sh
set -euo pipefail

REPO_ROOT="$(cd "$(dirname "$0")/../.." && pwd)"
OUT_DIR="${REPO_ROOT}/packaging/flatpak"

echo "=== [1/2] Generating cargo-sources.json from Cargo.lock ==="
if command -v flatpak-cargo-generator.py >/dev/null 2>&1; then
  flatpak-cargo-generator.py "${REPO_ROOT}/Cargo.lock" -o "${OUT_DIR}/cargo-sources.json"
elif [ -n "${FLATPAK_CARGO_GEN:-}" ] && [ -f "${FLATPAK_CARGO_GEN}" ]; then
  python3 "${FLATPAK_CARGO_GEN}" "${REPO_ROOT}/Cargo.lock" -o "${OUT_DIR}/cargo-sources.json"
else
  echo "NOTE: flatpak-cargo-generator.py not found in PATH (set FLATPAK_CARGO_GEN=/path/to/flatpak-cargo-generator.py)." >&2
  exit 1
fi

echo "=== [2/2] Generating python3-deps.json (excluding PySide6 provided by io.qt.PySide.BaseApp) ==="
if command -v flatpak-pip-generator >/dev/null 2>&1; then
  flatpak-pip-generator \
    --runtime="org.kde.Sdk//6.8" \
    --output="${OUT_DIR}/python3-deps" \
    numpy Pillow av qrcode pyvirtualcam "maturin>=1.7,<2.0"
else
  echo "NOTE: flatpak-pip-generator not found in PATH." >&2
  exit 1
fi

echo "=== Offline Flatpak sources generated under ${OUT_DIR} ==="

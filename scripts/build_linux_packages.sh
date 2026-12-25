#!/usr/bin/env bash
# Unified Linux x86_64 release packaging pipeline for FrameVCam (M2).
# Produces:
#   1. vcam-desktop-linux-x64-<TAG>.AppImage  (AppImage/type2-runtime, FUSE3-compatible, no libfuse2 needed)
#   2. vcam-desktop-linux-amd64-<TAG>.deb     (Ubuntu 22.04+ / Debian 12+ via nFPM)
#   3. vcam-desktop-linux-x86_64-<TAG>.rpm    (Fedora 41+ / RHEL via nFPM)
#   4. vcam-desktop-linux-x64-<TAG>.tar.gz    (Portable self-contained binary tarball)
#   5. framevcam-<TAG>-src.tar.gz             (Clean GPL-3.0 source tarball with Makefile & PKGBUILD)
#
# Environment knobs:
#   VCAM_TAG            Release tag (default: v<Cargo.toml version>)
#   VCAM_MAX_GLIBC      Gate L3 max GLIBC version (default: 2.35)
#   VCAM_SKIP_TESTS     Set to 1 only when unit tests already ran in the same step
#   VCAM_SKIP_APPIMAGE  Set to 1 to skip AppImage creation
#   VCAM_SKIP_NFPM      Set to 1 to skip .deb/.rpm creation
#   VCAM_OUT_DIR        Output directory (default: release-dist)
set -euo pipefail

REPO_ROOT="$(cd "$(dirname "$0")/.." && pwd)"
cd "$REPO_ROOT"

VERSION_NUM="$(python3 -c 'import pathlib, re; t=pathlib.Path("Cargo.toml").read_text(encoding="utf-8"); m=re.search(r"^version\s*=\s*\"([^\"]+)\"", t, re.M); print(m.group(1))')"
TAG="${VCAM_TAG:-v${VERSION_NUM}}"
SHORT_VER="${TAG#v}"
MAX_GLIBC="${VCAM_MAX_GLIBC:-2.35}"
OUT_DIR="${VCAM_OUT_DIR:-${REPO_ROOT}/release-dist}"
PYTHON_BIN="${VCAM_PYTHON:-$(command -v python3)}"

mkdir -p "$OUT_DIR"

echo "=== [1/6] Gate L1: Rust unit tests & libvcam_obs.so ==="
if [ "${VCAM_SKIP_TESTS:-0}" != "1" ]; then
  cargo test -p vcam-proto -p vcam-media-native -p vcam-obs-plugin -p vcam-vcam-pipewire
fi
cargo build --release -p vcam-obs-plugin

echo "=== [2/6] Build Rust PyO3 vcam_core & Gate L2 Desktop unit tests ==="
rm -rf target/wheels
maturin build --release --interpreter "$PYTHON_BIN" -m crates/vcam-core-py/Cargo.toml --out target/wheels
"$PYTHON_BIN" -m pip install --force-reinstall --no-deps target/wheels/vcam_core-*.whl
if [ "${VCAM_SKIP_TESTS:-0}" != "1" ]; then
  (cd desktop && QT_QPA_PLATFORM=offscreen pytest -v)
fi

echo "=== [3/6] Fetch & SHA256-verify minimal Linux ADB ==="
if [ -n "${VCAM_ADB_ZIP:-}" ] && [ -f "${VCAM_ADB_ZIP}" ]; then
  "$PYTHON_BIN" scripts/fetch_adb.py --platform linux --local-zip "${VCAM_ADB_ZIP}"
else
  "$PYTHON_BIN" scripts/fetch_adb.py --platform linux
fi

echo "=== [4/6] PyInstaller slim self-contained Linux bundle ==="
XCB_CURSOR_LIB="$(ldconfig -p 2>/dev/null | awk '/libxcb-cursor\.so\.0/{print $NF; exit}' || true)"
if [ -z "$XCB_CURSOR_LIB" ] && [ -f /usr/lib/x86_64-linux-gnu/libxcb-cursor.so.0 ]; then
  XCB_CURSOR_LIB="/usr/lib/x86_64-linux-gnu/libxcb-cursor.so.0"
fi
EXTRA_BIN_ARGS=()
if [ -n "$XCB_CURSOR_LIB" ] && [ -f "$XCB_CURSOR_LIB" ]; then
  EXTRA_BIN_ARGS+=(--add-binary "${XCB_CURSOR_LIB}:.")
fi

# Locate PySide6 Qt plugins directory so both XCB (X11) and Wayland plugins are bundled reliably
QT_PLUGINS_DIR="$("$PYTHON_BIN" -c 'import PySide6, pathlib; p=pathlib.Path(PySide6.__file__).resolve().parent/"Qt"/"plugins"; print(p if p.is_dir() else "")')"
for sub in platforms wayland-shell-integration wayland-decoration-client wayland-graphics-integration-client iconengines imageformats tls; do
  if [ -n "$QT_PLUGINS_DIR" ] && [ -d "${QT_PLUGINS_DIR}/${sub}" ]; then
    EXTRA_BIN_ARGS+=(--add-data "${QT_PLUGINS_DIR}/${sub}:PySide6/Qt/plugins/${sub}")
  fi
done

(
  cd desktop
  "$PYTHON_BIN" -m PyInstaller --noconfirm --clean --onedir --windowed \
    --name VCamDesktop \
    --paths src \
    --add-data "src/vcam_desktop/assets/icons:vcam_desktop/assets/icons" \
    --add-binary "src/vcam_desktop/vendor/adb/adb:vcam_desktop/vendor/adb" \
    --add-data "src/vcam_desktop/vendor/adb/NOTICE.txt:vcam_desktop/vendor/adb" \
    --add-binary "../target/release/libvcam_obs.so:vcam_desktop/vendor/obs_plugin" \
    --hidden-import vcam_core \
    --hidden-import PySide6.QtNetwork \
    --hidden-import PySide6.QtSvg \
    --collect-binaries vcam_core \
    --collect-submodules av \
    --collect-binaries av \
    --collect-submodules pyvirtualcam \
    --collect-binaries pyvirtualcam \
    --exclude-module PySide6.QtWebEngineCore \
    --exclude-module PySide6.QtWebEngineWidgets \
    --exclude-module PySide6.QtWebEngineQuick \
    --exclude-module PySide6.QtPdf \
    --exclude-module PySide6.QtPdfWidgets \
    --exclude-module PySide6.Qt3DCore \
    --exclude-module PySide6.Qt3DRender \
    --exclude-module PySide6.Qt3DInput \
    --exclude-module PySide6.Qt3DExtras \
    --exclude-module PySide6.QtQml \
    --exclude-module PySide6.QtQuick \
    --exclude-module PySide6.QtQuickWidgets \
    --exclude-module PySide6.QtMultimedia \
    --exclude-module PySide6.QtMultimediaWidgets \
    --exclude-module PySide6.QtCharts \
    --exclude-module PySide6.QtDataVisualization \
    --exclude-module PySide6.QtGraphs \
    "${EXTRA_BIN_ARGS[@]}" \
    pyinstaller_entry.py
)

BUNDLE_DIR="${REPO_ROOT}/desktop/dist/VCamDesktop"
cp "${REPO_ROOT}/LICENSE" "${BUNDLE_DIR}/LICENSE"
cp "${REPO_ROOT}/THIRD_PARTY_NOTICES.md" "${BUNDLE_DIR}/THIRD_PARTY_NOTICES.md"
mkdir -p "${BUNDLE_DIR}/plugins" \
  "${BUNDLE_DIR}/share/applications" \
  "${BUNDLE_DIR}/share/metainfo" \
  "${BUNDLE_DIR}/share/icons/hicolor/scalable/apps" \
  "${BUNDLE_DIR}/share/icons/hicolor/256x256/apps" \
  "${BUNDLE_DIR}/share/udev"
cp "${REPO_ROOT}/target/release/libvcam_obs.so" "${BUNDLE_DIR}/plugins/libvcam_obs.so"
cp "${REPO_ROOT}/packaging/linux/io.github.bumieqwq.FrameVCam.desktop" "${BUNDLE_DIR}/share/applications/"
cp "${REPO_ROOT}/packaging/linux/io.github.bumieqwq.FrameVCam.metainfo.xml" "${BUNDLE_DIR}/share/metainfo/"
cp "${REPO_ROOT}/packaging/linux/icons/io.github.bumieqwq.FrameVCam.svg" "${BUNDLE_DIR}/share/icons/hicolor/scalable/apps/"
cp "${REPO_ROOT}/packaging/linux/icons/io.github.bumieqwq.FrameVCam.png" "${BUNDLE_DIR}/share/icons/hicolor/256x256/apps/"
cp "${REPO_ROOT}/packaging/linux/51-framevcam-android.rules" "${BUNDLE_DIR}/share/udev/"

echo "=== [5/6] Gate L3: ELF GLIBC <= ${MAX_GLIBC} audit & frozen smoke test ==="
"$PYTHON_BIN" scripts/verify_linux_bundle.py "$BUNDLE_DIR" --max-glibc "$MAX_GLIBC"
QT_QPA_PLATFORM=offscreen "${BUNDLE_DIR}/VCamDesktop" --smoke-test

echo "=== [6/6] Assemble Linux release packages into ${OUT_DIR} ==="
# 6a. Clean GPL-3.0 source tarball
"$PYTHON_BIN" scripts/build_source_tarball.py \
  --version "$TAG" \
  --out "${OUT_DIR}/framevcam-${TAG}-src.tar.gz"

# 6b. Portable prebuilt binary tarball
tar -C "${REPO_ROOT}/desktop/dist" -czf "${OUT_DIR}/vcam-desktop-linux-x64-${TAG}.tar.gz" VCamDesktop

# 6c. Ubuntu (.deb) & Fedora (.rpm) via nFPM
if [ "${VCAM_SKIP_NFPM:-0}" != "1" ] && command -v nfpm >/dev/null 2>&1; then
  VCAM_VERSION="$SHORT_VER" nfpm package \
    --config "${REPO_ROOT}/packaging/linux/nfpm.yaml" \
    --packager deb \
    --target "${OUT_DIR}/vcam-desktop-linux-amd64-${TAG}.deb"
  VCAM_VERSION="$SHORT_VER" nfpm package \
    --config "${REPO_ROOT}/packaging/linux/nfpm.yaml" \
    --packager rpm \
    --target "${OUT_DIR}/vcam-desktop-linux-x86_64-${TAG}.rpm"
fi

# 6d. AppImage using modern type2-runtime (FUSE3 / zero libfuse2 dependency)
if [ "${VCAM_SKIP_APPIMAGE:-0}" != "1" ] && command -v appimagetool >/dev/null 2>&1; then
  APPDIR="${REPO_ROOT}/desktop/dist/FrameVCam.AppDir"
  rm -rf "$APPDIR"
  mkdir -p "${APPDIR}/usr/lib/framevcam" \
    "${APPDIR}/usr/share/applications" \
    "${APPDIR}/usr/share/metainfo" \
    "${APPDIR}/usr/share/icons/hicolor/scalable/apps" \
    "${APPDIR}/usr/share/icons/hicolor/256x256/apps"
  cp -a "${BUNDLE_DIR}/." "${APPDIR}/usr/lib/framevcam/"
  install -m 0755 "${REPO_ROOT}/packaging/linux/AppRun" "${APPDIR}/AppRun"
  cp "${REPO_ROOT}/packaging/linux/io.github.bumieqwq.FrameVCam.desktop" "${APPDIR}/io.github.bumieqwq.FrameVCam.desktop"
  cp "${REPO_ROOT}/packaging/linux/io.github.bumieqwq.FrameVCam.desktop" "${APPDIR}/usr/share/applications/"
  cp "${REPO_ROOT}/packaging/linux/io.github.bumieqwq.FrameVCam.metainfo.xml" "${APPDIR}/usr/share/metainfo/"
  cp "${REPO_ROOT}/packaging/linux/icons/io.github.bumieqwq.FrameVCam.png" "${APPDIR}/io.github.bumieqwq.FrameVCam.png"
  cp "${REPO_ROOT}/packaging/linux/icons/io.github.bumieqwq.FrameVCam.png" "${APPDIR}/.DirIcon"
  cp "${REPO_ROOT}/packaging/linux/icons/io.github.bumieqwq.FrameVCam.svg" "${APPDIR}/usr/share/icons/hicolor/scalable/apps/"
  cp "${REPO_ROOT}/packaging/linux/icons/io.github.bumieqwq.FrameVCam.png" "${APPDIR}/usr/share/icons/hicolor/256x256/apps/"

  RUNTIME_ARGS=()
  if [ -n "${APPIMAGE_RUNTIME_FILE:-}" ] && [ -f "${APPIMAGE_RUNTIME_FILE}" ]; then
    RUNTIME_ARGS+=(--runtime-file "${APPIMAGE_RUNTIME_FILE}")
  fi
  ARCH=x86_64 APPIMAGE_EXTRACT_AND_RUN=1 appimagetool "${RUNTIME_ARGS[@]}" \
    "$APPDIR" "${OUT_DIR}/vcam-desktop-linux-x64-${TAG}.AppImage"
  chmod +x "${OUT_DIR}/vcam-desktop-linux-x64-${TAG}.AppImage"
fi

ls -lh "${OUT_DIR}"

#!/usr/bin/env bash
set -euo pipefail

VERSION="${1:-1.15.0}"
ARCH_LABEL="${2:-}"

if [ -z "${ARCH_LABEL}" ]; then
  UNAME_ARCH="$(uname -m)"
  if [ "${UNAME_ARCH}" = "arm64" ]; then
    ARCH_LABEL="arm64"
  else
    ARCH_LABEL="amd64"
  fi
fi

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
DIST_DIR="${REPO_ROOT}/dist"
BUILD_DIR="${REPO_ROOT}/build_macos_${ARCH_LABEL}"
APP_NAME="CSI CloudSync"
BUNDLE_ID="com.cyberspaceinfocom.csi-cloudsync"
APP_BUNDLE="${BUILD_DIR}/${APP_NAME}.app"
ICON_PNG="${REPO_ROOT}/assets/csi-cloudsync.png"
ICNS_PATH="${BUILD_DIR}/csi-cloudsync.icns"

rm -rf "${BUILD_DIR}"
mkdir -p "${DIST_DIR}" "${BUILD_DIR}" "${REPO_ROOT}/bin"

echo "=== [1/5] Downloading rclone for macOS (${ARCH_LABEL}) ==="
RCLONE_URL="https://downloads.rclone.org/rclone-current-osx-${ARCH_LABEL}.zip"
curl -fsSL "${RCLONE_URL}" -o "${BUILD_DIR}/rclone.zip"
unzip -oq "${BUILD_DIR}/rclone.zip" -d "${BUILD_DIR}/rclone_ext"
RCLONE_FOUND="$(find "${BUILD_DIR}/rclone_ext" -type f -name rclone | head -n 1)"
if [ -z "${RCLONE_FOUND}" ]; then
  echo "Error: rclone binary not found in ${RCLONE_URL}" >&2
  exit 1
fi
cp -f "${RCLONE_FOUND}" "${REPO_ROOT}/bin/rclone"
chmod 755 "${REPO_ROOT}/bin/rclone"

echo "=== [2/5] Generating macOS .icns app icon ==="
ICONSET_DIR="${BUILD_DIR}/csi-cloudsync.iconset"
mkdir -p "${ICONSET_DIR}"
for sz in 16 32 128 256 512; do
  sips -z "${sz}" "${sz}" "${ICON_PNG}" --out "${ICONSET_DIR}/icon_${sz}x${sz}.png" >/dev/null
  sz2=$((sz * 2))
  sips -z "${sz2}" "${sz2}" "${ICON_PNG}" --out "${ICONSET_DIR}/icon_${sz}x${sz}@2x.png" >/dev/null
done
iconutil -c icns "${ICONSET_DIR}" -o "${ICNS_PATH}"

echo "=== [3/5] Building standalone CSI CloudSync.app with PyInstaller ==="
python3 -m pip install --upgrade pip pyinstaller
python3 -m pip install -r "${REPO_ROOT}/requirements.txt"

pyinstaller \
  --noconfirm \
  --clean \
  --onedir \
  --windowed \
  --name "${APP_NAME}" \
  --osx-bundle-identifier "${BUNDLE_ID}" \
  --icon "${ICNS_PATH}" \
  --distpath "${BUILD_DIR}" \
  --workpath "${BUILD_DIR}/pyi_work" \
  --specpath "${BUILD_DIR}/pyi_spec" \
  --add-data "${REPO_ROOT}/templates:templates" \
  --add-binary "${REPO_ROOT}/bin/rclone:bin" \
  --hidden-import "uvicorn.logging" \
  --hidden-import "uvicorn.loops" \
  --hidden-import "uvicorn.loops.auto" \
  --hidden-import "uvicorn.protocols" \
  --hidden-import "uvicorn.protocols.http" \
  --hidden-import "uvicorn.protocols.http.auto" \
  --hidden-import "uvicorn.protocols.websockets" \
  --hidden-import "uvicorn.protocols.websockets.auto" \
  --hidden-import "uvicorn.lifespan" \
  --hidden-import "uvicorn.lifespan.on" \
  "${REPO_ROOT}/launcher.py"

# Stamp version metadata and licenses into the .app bundle
PLIST="${APP_BUNDLE}/Contents/Info.plist"
/usr/libexec/PlistBuddy -c "Set :CFBundleShortVersionString ${VERSION}" "${PLIST}" 2>/dev/null \
  || /usr/libexec/PlistBuddy -c "Add :CFBundleShortVersionString string ${VERSION}" "${PLIST}"
/usr/libexec/PlistBuddy -c "Set :CFBundleVersion ${VERSION}" "${PLIST}" 2>/dev/null \
  || /usr/libexec/PlistBuddy -c "Add :CFBundleVersion string ${VERSION}" "${PLIST}"

cp "${REPO_ROOT}/LICENSE" "${APP_BUNDLE}/Contents/Resources/LICENSE.txt"
cp "${REPO_ROOT}/NOTICE" "${APP_BUNDLE}/Contents/Resources/NOTICE.txt"
cp "${REPO_ROOT}/THIRD-PARTY-LICENSES.txt" "${APP_BUNDLE}/Contents/Resources/THIRD-PARTY-LICENSES.txt"

# Ad-hoc code sign so Apple Silicon macOS executes the bundle cleanly
codesign --force --deep --sign - "${APP_BUNDLE}"

echo "=== [4/5] Building macOS .dmg Disk Image ==="
DMG_STAGE="${BUILD_DIR}/dmg_stage"
mkdir -p "${DMG_STAGE}"
cp -R "${APP_BUNDLE}" "${DMG_STAGE}/"
ln -s /Applications "${DMG_STAGE}/Applications"
cp "${REPO_ROOT}/LICENSE" "${DMG_STAGE}/LICENSE.txt"
cp "${REPO_ROOT}/NOTICE" "${DMG_STAGE}/NOTICE.txt"

OUT_DMG="${DIST_DIR}/csi-cloudsync_${VERSION}_macos_${ARCH_LABEL}.dmg"
rm -f "${OUT_DMG}"
hdiutil create \
  -volname "CSI CloudSync ${VERSION}" \
  -srcfolder "${DMG_STAGE}" \
  -ov \
  -format UDZO \
  "${OUT_DMG}"

echo "=== [5/5] Building macOS .pkg Installer ==="
PKG_SCRIPTS="${BUILD_DIR}/pkg_scripts"
mkdir -p "${PKG_SCRIPTS}"
cat > "${PKG_SCRIPTS}/postinstall" << 'EOF'
#!/usr/bin/env bash
mkdir -p /usr/local/bin 2>/dev/null || true
ln -sf "/Applications/CSI CloudSync.app/Contents/MacOS/CSI CloudSync" /usr/local/bin/csi-cloudsync 2>/dev/null || true
exit 0
EOF
chmod 755 "${PKG_SCRIPTS}/postinstall"

PKG_ROOT="${BUILD_DIR}/pkg_root"
mkdir -p "${PKG_ROOT}"
cp -R "${APP_BUNDLE}" "${PKG_ROOT}/"

COMPONENT_PLIST="${BUILD_DIR}/components.plist"
pkgbuild --analyze --root "${PKG_ROOT}" "${COMPONENT_PLIST}"
/usr/libexec/PlistBuddy -c "Set :0:BundleIsRelocatable false" "${COMPONENT_PLIST}"

COMPONENT_PKG="${BUILD_DIR}/csi-cloudsync-component.pkg"
OUT_PKG="${DIST_DIR}/csi-cloudsync_${VERSION}_macos_${ARCH_LABEL}.pkg"

pkgbuild \
  --root "${PKG_ROOT}" \
  --component-plist "${COMPONENT_PLIST}" \
  --install-location "/Applications" \
  --scripts "${PKG_SCRIPTS}" \
  --identifier "${BUNDLE_ID}" \
  --version "${VERSION}" \
  "${COMPONENT_PKG}"

productbuild \
  --package "${COMPONENT_PKG}" \
  --identifier "${BUNDLE_ID}.installer" \
  --version "${VERSION}" \
  "${OUT_PKG}"

echo ""
echo "=== macOS (${ARCH_LABEL}) Installers Ready ==="
ls -lh "${OUT_DMG}" "${OUT_PKG}"

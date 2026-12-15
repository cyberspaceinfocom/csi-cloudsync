#!/usr/bin/env bash
set -euo pipefail

APP_NAME="csi-cloudsync"
VERSION="${1:-1.13.0}"
ARCH="amd64"
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
BUILD_ROOT="${SCRIPT_DIR}/build_deb/${APP_NAME}_${VERSION}_${ARCH}"
DIST_DIR="${SCRIPT_DIR}/dist"
OUT_DEB="${DIST_DIR}/${APP_NAME}_${VERSION}_${ARCH}.deb"

rm -rf "${BUILD_ROOT}"
mkdir -p \
  "${BUILD_ROOT}/DEBIAN" \
  "${BUILD_ROOT}/opt/${APP_NAME}/templates" \
  "${BUILD_ROOT}/opt/${APP_NAME}/bin" \
  "${BUILD_ROOT}/lib/systemd/system" \
  "${BUILD_ROOT}/usr/bin" \
  "${BUILD_ROOT}/usr/share/applications" \
  "${BUILD_ROOT}/usr/share/icons/hicolor/256x256/apps" \
  "${BUILD_ROOT}/usr/share/doc/${APP_NAME}" \
  "${DIST_DIR}"

echo "[1/5] Copying application files..."
cp "${SCRIPT_DIR}/app.py" "${BUILD_ROOT}/opt/${APP_NAME}/app.py"
cp "${SCRIPT_DIR}/requirements.txt" "${BUILD_ROOT}/opt/${APP_NAME}/requirements.txt"
cp "${SCRIPT_DIR}/templates/index.html" "${BUILD_ROOT}/opt/${APP_NAME}/templates/index.html"
cp "${SCRIPT_DIR}/LICENSE" "${BUILD_ROOT}/usr/share/doc/${APP_NAME}/copyright"
cp "${SCRIPT_DIR}/NOTICE" "${BUILD_ROOT}/usr/share/doc/${APP_NAME}/NOTICE"
cp "${SCRIPT_DIR}/NOTICE" "${BUILD_ROOT}/opt/${APP_NAME}/NOTICE"
cp "${SCRIPT_DIR}/THIRD-PARTY-LICENSES.txt" "${BUILD_ROOT}/usr/share/doc/${APP_NAME}/THIRD-PARTY-LICENSES.txt"
cp "${SCRIPT_DIR}/THIRD-PARTY-LICENSES.txt" "${BUILD_ROOT}/opt/${APP_NAME}/THIRD-PARTY-LICENSES.txt"
if [ -f "${SCRIPT_DIR}/assets/csi-cloudsync.png" ]; then
  cp "${SCRIPT_DIR}/assets/csi-cloudsync.png" "${BUILD_ROOT}/usr/share/icons/hicolor/256x256/apps/${APP_NAME}.png"
fi

echo "[2/5] Bundling rclone binary..."
if [ -x "${SCRIPT_DIR}/rclone" ]; then
  cp "${SCRIPT_DIR}/rclone" "${BUILD_ROOT}/opt/${APP_NAME}/bin/rclone"
elif [ -x "${HOME}/.local/bin/rclone" ]; then
  cp "${HOME}/.local/bin/rclone" "${BUILD_ROOT}/opt/${APP_NAME}/bin/rclone"
elif command -v rclone >/dev/null 2>&1; then
  cp "$(command -v rclone)" "${BUILD_ROOT}/opt/${APP_NAME}/bin/rclone"
else
  curl -fsSL https://downloads.rclone.org/rclone-current-linux-amd64.zip -o /tmp/rclone_deb.zip
  unzip -oq /tmp/rclone_deb.zip -d /tmp/rclone_deb_ext
  cp /tmp/rclone_deb_ext/rclone-*-linux-amd64/rclone "${BUILD_ROOT}/opt/${APP_NAME}/bin/rclone"
  rm -rf /tmp/rclone_deb.zip /tmp/rclone_deb_ext
fi
chmod 755 "${BUILD_ROOT}/opt/${APP_NAME}/bin/rclone"

echo "[3/5] Writing launcher, systemd service, and desktop entry..."
cat > "${BUILD_ROOT}/opt/${APP_NAME}/run.sh" << 'EOF'
#!/usr/bin/env bash
set -euo pipefail
[ -f /etc/csi-cloudsync/cloudsync.env ] && set -a && source /etc/csi-cloudsync/cloudsync.env && set +a
export CLOUDSYNC_DATA_DIR="${CLOUDSYNC_DATA_DIR:-/var/lib/csi-cloudsync}"
export RCLONE_BIN="/opt/csi-cloudsync/bin/rclone"
export RCLONE_CONFIG="${RCLONE_CONFIG:-/var/lib/csi-cloudsync/rclone.conf}"
PORT="${CLOUDSYNC_PORT:-8091}"
HOST="${CLOUDSYNC_HOST:-0.0.0.0}"
mkdir -p "${CLOUDSYNC_DATA_DIR}"
exec /opt/csi-cloudsync/venv/bin/uvicorn app:app --app-dir /opt/csi-cloudsync --host "${HOST}" --port "${PORT}"
EOF
chmod 755 "${BUILD_ROOT}/opt/${APP_NAME}/run.sh"

cat > "${BUILD_ROOT}/usr/bin/csi-cloudsync" << 'EOF'
#!/usr/bin/env bash
set -euo pipefail

# Headless CLI batch runner when invoked with flags or a .csisync / .json file
if [ "$#" -gt 0 ]; then
  if [ -r /etc/csi-cloudsync/cloudsync.env ]; then
    set -a
    # shellcheck disable=SC1091
    source /etc/csi-cloudsync/cloudsync.env
    set +a
  fi
  export RCLONE_BIN="${RCLONE_BIN:-/opt/csi-cloudsync/bin/rclone}"
  if [ -w /var/lib/csi-cloudsync ]; then
    export CLOUDSYNC_DATA_DIR="${CLOUDSYNC_DATA_DIR:-/var/lib/csi-cloudsync}"
    export RCLONE_CONFIG="${RCLONE_CONFIG:-/var/lib/csi-cloudsync/rclone.conf}"
  fi
  exec /opt/csi-cloudsync/venv/bin/python3 /opt/csi-cloudsync/app.py "$@"
fi

PORT=8091
if [ -r /etc/csi-cloudsync/cloudsync.env ]; then
  PORT=$(awk -F= '/^CLOUDSYNC_PORT=/{print $2; exit}' /etc/csi-cloudsync/cloudsync.env || echo 8091)
fi
URL="http://127.0.0.1:${PORT:-8091}"
echo "Opening CSI CloudSync at ${URL} ..."
if command -v xdg-open >/dev/null 2>&1 && [ -n "${DISPLAY:-${WAYLAND_DISPLAY:-}}" ]; then
  xdg-open "${URL}" >/dev/null 2>&1 &
else
  echo "Open in browser: ${URL}"
fi
EOF
chmod 755 "${BUILD_ROOT}/usr/bin/csi-cloudsync"

cat > "${BUILD_ROOT}/usr/share/applications/csi-cloudsync.desktop" << 'EOF'
[Desktop Entry]
Name=CSI CloudSync
Comment=Dual-Pane Visual Cloud & Network Backup Web UI (rclone)
Exec=/usr/bin/csi-cloudsync
Icon=csi-cloudsync
Terminal=false
Type=Application
Categories=Utility;System;Network;
EOF

cat > "${BUILD_ROOT}/lib/systemd/system/csi-cloudsync.service" << 'EOF'
[Unit]
Description=CSI CloudSync — Universal Backup & Sync Web UI (rclone)
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
ExecStart=/opt/csi-cloudsync/run.sh
Restart=on-failure
RestartSec=5
Environment=PYTHONUNBUFFERED=1

[Install]
WantedBy=multi-user.target
EOF

echo "[4/5] Writing DEBIAN metadata & maintainer scripts..."
INSTALLED_KB=$(du -sk "${BUILD_ROOT}/opt" | awk '{print $1}')
cat > "${BUILD_ROOT}/DEBIAN/control" << EOF
Package: ${APP_NAME}
Version: ${VERSION}
Section: utils
Priority: optional
Architecture: ${ARCH}
Installed-Size: ${INSTALLED_KB}
Maintainer: Cyber Space Infocom <cyberspaceinfocom@gmail.com>
Homepage: https://www.cyberspaceinfocom.com
Depends: python3, python3-venv, curl, fuse3
Description: CSI CloudSync — Dual-Pane Visual Universal Backup & Sync Web UI
 Visual dual-pane web backup and synchronization app powered by rclone.
 Supports Local folders, Microsoft OneDrive, Google Drive, Dropbox,
 Nextcloud/WebDAV, SFTP/SSH, SMB/Windows Shares, FTP, and S3 across
 same PC, LAN, VPN, remote networks, and cloud storage.
EOF

cat > "${BUILD_ROOT}/DEBIAN/postinst" << 'EOF'
#!/usr/bin/env bash
set -euo pipefail

mkdir -p /etc/csi-cloudsync /var/lib/csi-cloudsync

if [ ! -d /opt/csi-cloudsync/venv ]; then
  echo "[csi-cloudsync] Creating Python virtual environment..."
  python3 -m venv /opt/csi-cloudsync/venv
fi
echo "[csi-cloudsync] Installing Python dependencies..."
/opt/csi-cloudsync/venv/bin/pip install --quiet --disable-pip-version-check -r /opt/csi-cloudsync/requirements.txt

if [ ! -f /etc/csi-cloudsync/cloudsync.env ]; then
  SEC=$(python3 -c "import secrets; print(secrets.token_hex(24))")
  cat > /etc/csi-cloudsync/cloudsync.env << ENVEOF
# Leave CLOUDSYNC_PASSWORD blank for direct local desktop access (no login screen).
# If exposing on LAN/Internet (CLOUDSYNC_HOST=0.0.0.0), set a strong CLOUDSYNC_PASSWORD.
CLOUDSYNC_USER=admin
CLOUDSYNC_PASSWORD=
CLOUDSYNC_SECRET=${SEC}
CLOUDSYNC_HOST=127.0.0.1
CLOUDSYNC_PORT=8091
ENVEOF
  chmod 600 /etc/csi-cloudsync/cloudsync.env
  echo "============================================================"
  echo " CSI CloudSync installed! (No app login required locally)"
  echo " Open in browser: http://127.0.0.1:8091"
  echo " Config file    : /etc/csi-cloudsync/cloudsync.env"
  echo "============================================================"
fi

if command -v systemctl >/dev/null 2>&1 && [ -d /run/systemd/system ]; then
  systemctl daemon-reload
  systemctl enable --now csi-cloudsync.service || true
fi
EOF
chmod 755 "${BUILD_ROOT}/DEBIAN/postinst"

cat > "${BUILD_ROOT}/DEBIAN/prerm" << 'EOF'
#!/usr/bin/env bash
set -euo pipefail
if command -v systemctl >/dev/null 2>&1 && [ -d /run/systemd/system ]; then
  systemctl disable --now csi-cloudsync.service 2>/dev/null || true
fi
EOF
chmod 755 "${BUILD_ROOT}/DEBIAN/prerm"

cat > "${BUILD_ROOT}/DEBIAN/postrm" << 'EOF'
#!/usr/bin/env bash
set -euo pipefail
if command -v systemctl >/dev/null 2>&1 && [ -d /run/systemd/system ]; then
  systemctl daemon-reload || true
fi
case "${1:-}" in
  remove|purge)
    rm -rf /opt/csi-cloudsync/venv /opt/csi-cloudsync/__pycache__
    rmdir /opt/csi-cloudsync 2>/dev/null || true
    ;;
esac
if [ "${1:-}" = "purge" ]; then
  rm -rf /etc/csi-cloudsync
fi
EOF
chmod 755 "${BUILD_ROOT}/DEBIAN/postrm"

echo "[5/5] Building Debian package..."
find "${BUILD_ROOT}" -type d -exec chmod 755 {} +
find "${BUILD_ROOT}" -type f ! -perm /111 -exec chmod 644 {} +
chmod 755 "${BUILD_ROOT}/opt/${APP_NAME}/bin/rclone" "${BUILD_ROOT}/opt/${APP_NAME}/run.sh" "${BUILD_ROOT}/usr/bin/csi-cloudsync"
chmod 755 "${BUILD_ROOT}/DEBIAN" "${BUILD_ROOT}/DEBIAN/postinst" "${BUILD_ROOT}/DEBIAN/prerm" "${BUILD_ROOT}/DEBIAN/postrm"
chmod 644 "${BUILD_ROOT}/DEBIAN/control"
dpkg-deb --root-owner-group --build "${BUILD_ROOT}" "${OUT_DEB}"
rm -rf "${SCRIPT_DIR}/build_deb"
ls -lh "${OUT_DEB}"
dpkg-deb --info "${OUT_DEB}"

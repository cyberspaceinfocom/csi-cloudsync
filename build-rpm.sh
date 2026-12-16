#!/usr/bin/env bash
set -euo pipefail

APP_NAME="csi-cloudsync"
VERSION="${1:-1.16.0}"
RELEASE="${2:-1}"
ARCH="x86_64"
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
RPM_TOPDIR="${SCRIPT_DIR}/build_rpm"
STAGE_DIR="${RPM_TOPDIR}/STAGE"
DIST_DIR="${SCRIPT_DIR}/dist"
OUT_RPM="${DIST_DIR}/${APP_NAME}-${VERSION}-${RELEASE}.${ARCH}.rpm"

if ! command -v rpmbuild >/dev/null 2>&1; then
  echo "Error: rpmbuild not found. Install it first:" >&2
  echo "  Ubuntu/Debian: sudo apt-get install -y rpm" >&2
  echo "  Fedora/RHEL  : sudo dnf install -y rpm-build" >&2
  exit 1
fi

rm -rf "${RPM_TOPDIR}"
mkdir -p \
  "${RPM_TOPDIR}/BUILD" \
  "${RPM_TOPDIR}/RPMS" \
  "${RPM_TOPDIR}/SOURCES" \
  "${RPM_TOPDIR}/SPECS" \
  "${RPM_TOPDIR}/SRPMS" \
  "${STAGE_DIR}/opt/${APP_NAME}/templates" \
  "${STAGE_DIR}/opt/${APP_NAME}/bin" \
  "${STAGE_DIR}/usr/lib/systemd/system" \
  "${STAGE_DIR}/usr/bin" \
  "${STAGE_DIR}/usr/share/applications" \
  "${STAGE_DIR}/usr/share/icons/hicolor/256x256/apps" \
  "${STAGE_DIR}/usr/share/doc/${APP_NAME}" \
  "${DIST_DIR}"

echo "[1/5] Copying application files..."
cp "${SCRIPT_DIR}/app.py" "${STAGE_DIR}/opt/${APP_NAME}/app.py"
cp "${SCRIPT_DIR}/requirements.txt" "${STAGE_DIR}/opt/${APP_NAME}/requirements.txt"
cp "${SCRIPT_DIR}/templates/index.html" "${STAGE_DIR}/opt/${APP_NAME}/templates/index.html"
cp "${SCRIPT_DIR}/LICENSE" "${STAGE_DIR}/usr/share/doc/${APP_NAME}/LICENSE"
cp "${SCRIPT_DIR}/NOTICE" "${STAGE_DIR}/usr/share/doc/${APP_NAME}/NOTICE"
cp "${SCRIPT_DIR}/NOTICE" "${STAGE_DIR}/opt/${APP_NAME}/NOTICE"
cp "${SCRIPT_DIR}/THIRD-PARTY-LICENSES.txt" "${STAGE_DIR}/usr/share/doc/${APP_NAME}/THIRD-PARTY-LICENSES.txt"
cp "${SCRIPT_DIR}/THIRD-PARTY-LICENSES.txt" "${STAGE_DIR}/opt/${APP_NAME}/THIRD-PARTY-LICENSES.txt"
if [ -f "${SCRIPT_DIR}/assets/csi-cloudsync.png" ]; then
  cp "${SCRIPT_DIR}/assets/csi-cloudsync.png" "${STAGE_DIR}/usr/share/icons/hicolor/256x256/apps/${APP_NAME}.png"
fi

echo "[2/5] Bundling rclone binary..."
if [ -x "${SCRIPT_DIR}/rclone" ]; then
  cp "${SCRIPT_DIR}/rclone" "${STAGE_DIR}/opt/${APP_NAME}/bin/rclone"
elif [ -x "${HOME}/.local/bin/rclone" ]; then
  cp "${HOME}/.local/bin/rclone" "${STAGE_DIR}/opt/${APP_NAME}/bin/rclone"
elif command -v rclone >/dev/null 2>&1; then
  cp "$(command -v rclone)" "${STAGE_DIR}/opt/${APP_NAME}/bin/rclone"
else
  curl -fsSL https://downloads.rclone.org/rclone-current-linux-amd64.zip -o /tmp/rclone_rpm.zip
  unzip -oq /tmp/rclone_rpm.zip -d /tmp/rclone_rpm_ext
  cp /tmp/rclone_rpm_ext/rclone-*-linux-amd64/rclone "${STAGE_DIR}/opt/${APP_NAME}/bin/rclone"
  rm -rf /tmp/rclone_rpm.zip /tmp/rclone_rpm_ext
fi
chmod 755 "${STAGE_DIR}/opt/${APP_NAME}/bin/rclone"

echo "[3/5] Writing launcher, systemd service, and desktop entry..."
cat > "${STAGE_DIR}/opt/${APP_NAME}/run.sh" << 'EOF'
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
chmod 755 "${STAGE_DIR}/opt/${APP_NAME}/run.sh"

cat > "${STAGE_DIR}/usr/bin/csi-cloudsync" << 'EOF'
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
chmod 755 "${STAGE_DIR}/usr/bin/csi-cloudsync"

cat > "${STAGE_DIR}/usr/share/applications/csi-cloudsync.desktop" << 'EOF'
[Desktop Entry]
Name=CSI CloudSync
Comment=Dual-Pane Visual Cloud & Network Backup Web UI (rclone)
Exec=/usr/bin/csi-cloudsync
Icon=csi-cloudsync
Terminal=false
Type=Application
Categories=Utility;System;Network;
EOF

cat > "${STAGE_DIR}/usr/lib/systemd/system/csi-cloudsync.service" << 'EOF'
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

echo "[4/5] Writing RPM spec file..."
SPEC_FILE="${RPM_TOPDIR}/SPECS/${APP_NAME}.spec"
cat > "${SPEC_FILE}" << EOF
%global debug_package %{nil}
%define _build_id_links none

Name:           ${APP_NAME}
Version:        ${VERSION}
Release:        ${RELEASE}
Summary:        CSI CloudSync — Dual-Pane Visual Universal Backup & Sync Web UI
License:        MIT
URL:            https://github.com/cyberspaceinfocom/csi-cloudsync
AutoReqProv:    no
Requires:       python3, curl

%description
Visual dual-pane web backup and synchronization app powered by rclone.
Supports Local folders, Microsoft OneDrive, Google Drive, Dropbox,
Nextcloud/WebDAV, SFTP/SSH, SMB/Windows Shares, FTP, and S3 across
same PC, LAN, VPN, remote networks, and cloud storage.

%install
rm -rf %{buildroot}
mkdir -p %{buildroot}
cp -a "${STAGE_DIR}/." %{buildroot}/

%files
%defattr(-,root,root,-)
/opt/${APP_NAME}/app.py
/opt/${APP_NAME}/requirements.txt
/opt/${APP_NAME}/run.sh
/opt/${APP_NAME}/NOTICE
/opt/${APP_NAME}/THIRD-PARTY-LICENSES.txt
/opt/${APP_NAME}/templates/index.html
/opt/${APP_NAME}/bin/rclone
/usr/bin/${APP_NAME}
/usr/lib/systemd/system/${APP_NAME}.service
/usr/share/applications/${APP_NAME}.desktop
/usr/share/icons/hicolor/256x256/apps/${APP_NAME}.png
/usr/share/doc/${APP_NAME}/LICENSE
/usr/share/doc/${APP_NAME}/NOTICE
/usr/share/doc/${APP_NAME}/THIRD-PARTY-LICENSES.txt

%post
mkdir -p /etc/csi-cloudsync /var/lib/csi-cloudsync

if [ ! -d /opt/csi-cloudsync/venv ]; then
  echo "[csi-cloudsync] Creating Python virtual environment..."
  python3 -m venv /opt/csi-cloudsync/venv
fi
echo "[csi-cloudsync] Installing Python dependencies..."
/opt/csi-cloudsync/venv/bin/pip install --quiet --disable-pip-version-check -r /opt/csi-cloudsync/requirements.txt

if [ ! -f /etc/csi-cloudsync/cloudsync.env ]; then
  SEC=\$(python3 -c "import secrets; print(secrets.token_hex(24))")
  cat > /etc/csi-cloudsync/cloudsync.env << ENVEOF
# Leave CLOUDSYNC_PASSWORD blank for direct local desktop access (no login screen).
# If exposing on LAN/Internet (CLOUDSYNC_HOST=0.0.0.0), set a strong CLOUDSYNC_PASSWORD.
CLOUDSYNC_USER=admin
CLOUDSYNC_PASSWORD=
CLOUDSYNC_SECRET=\${SEC}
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

%preun
if [ "\$1" -eq 0 ]; then
  if command -v systemctl >/dev/null 2>&1 && [ -d /run/systemd/system ]; then
    systemctl disable --now csi-cloudsync.service 2>/dev/null || true
  fi
fi

%postun
if command -v systemctl >/dev/null 2>&1 && [ -d /run/systemd/system ]; then
  systemctl daemon-reload || true
fi
if [ "\$1" -eq 0 ]; then
  rm -rf /opt/csi-cloudsync/venv /opt/csi-cloudsync/__pycache__
  rmdir /opt/csi-cloudsync 2>/dev/null || true
fi
EOF

echo "[5/5] Building RPM package..."
find "${STAGE_DIR}" -type d -exec chmod 755 {} +
find "${STAGE_DIR}" -type f ! -perm /111 -exec chmod 644 {} +
chmod 755 "${STAGE_DIR}/opt/${APP_NAME}/bin/rclone" "${STAGE_DIR}/opt/${APP_NAME}/run.sh" "${STAGE_DIR}/usr/bin/csi-cloudsync"
rpmbuild --define "_topdir ${RPM_TOPDIR}" --target "${ARCH}" -bb "${SPEC_FILE}"
BUILT_RPM="$(find "${RPM_TOPDIR}/RPMS" -name '*.rpm' | head -n 1)"
cp -f "${BUILT_RPM}" "${OUT_RPM}"
rm -rf "${RPM_TOPDIR}"

ls -lh "${OUT_RPM}"
rpm -qip "${OUT_RPM}" || true

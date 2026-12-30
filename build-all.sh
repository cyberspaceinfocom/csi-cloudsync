#!/usr/bin/env bash
set -euo pipefail

VERSION="${1:-1.16.1}"
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
DIST_DIR="${SCRIPT_DIR}/dist"
WORK_DIR="${SCRIPT_DIR}/build_multi"
mkdir -p "${DIST_DIR}" "${WORK_DIR}"
rm -rf "${WORK_DIR:?}"/*

echo "=== [1/5] Building Linux .deb (amd64) ==="
bash "${SCRIPT_DIR}/build-deb.sh" "${VERSION}"

echo "=== [2/5] Building Linux .rpm (x86_64) ==="
if command -v rpmbuild >/dev/null 2>&1; then
  bash "${SCRIPT_DIR}/build-rpm.sh" "${VERSION}"
else
  echo "[skip] rpmbuild not installed locally (install with: sudo apt install rpm)"
fi

echo "=== [3/5] Building Windows 64-bit portable ZIP (with bundled rclone.exe) ==="
WIN_DIR="${WORK_DIR}/CSI-CloudSync-Windows-${VERSION}"
mkdir -p "${WIN_DIR}/templates" "${WIN_DIR}/bin"
cp "${SCRIPT_DIR}/app.py" "${WIN_DIR}/app.py"
cp "${SCRIPT_DIR}/requirements.txt" "${WIN_DIR}/requirements.txt"
cp "${SCRIPT_DIR}/templates/index.html" "${WIN_DIR}/templates/index.html"
cp "${SCRIPT_DIR}/LICENSE" "${WIN_DIR}/LICENSE.txt"
cp "${SCRIPT_DIR}/NOTICE" "${WIN_DIR}/NOTICE.txt"
cp "${SCRIPT_DIR}/THIRD-PARTY-LICENSES.txt" "${WIN_DIR}/THIRD-PARTY-LICENSES.txt"

curl -fsSL https://downloads.rclone.org/rclone-current-windows-amd64.zip -o "${WORK_DIR}/rclone-win.zip"
unzip -oq "${WORK_DIR}/rclone-win.zip" -d "${WORK_DIR}/rclone-win"
cp "${WORK_DIR}"/rclone-win/rclone-*-windows-amd64/rclone.exe "${WIN_DIR}/bin/rclone.exe"

cat > "${WIN_DIR}/Start-CSI-CloudSync.bat" << 'WINEOF'
@echo off
setlocal
cd /d "%~dp0"
title CSI CloudSync

where python >nul 2>&1
if errorlevel 1 (
    echo Python 3 is not installed yet.
    where winget >nul 2>&1
    if not errorlevel 1 (
        echo Installing Python 3.12 automatically via winget...
        winget install -e --id Python.Python.3.12 --accept-package-agreements --accept-source-agreements
        echo Please close this window and double-click Start-CSI-CloudSync.bat again.
        pause
        exit /b 0
    ) else (
        echo Please install Python 3.10+ from https://www.python.org/downloads/ (check "Add Python to PATH").
        pause
        exit /b 1
    )
)

if not exist ".venv\Scripts\uvicorn.exe" (
    echo [First Run] Setting up CSI CloudSync environment...
    python -m venv .venv
    ".venv\Scripts\python.exe" -m pip install --quiet --upgrade pip
    ".venv\Scripts\pip.exe" install --quiet -r requirements.txt
)

set "CLOUDSYNC_HOST=127.0.0.1"
set "CLOUDSYNC_PORT=8091"
if exist "cloudsync.env" (
    for /f "usebackq tokens=1,* delims==" %%A in ("cloudsync.env") do (
        if not "%%A"=="" if not "%%A:~0,1%%"=="#" set "%%A=%%B"
    )
)

echo Starting CSI CloudSync at http://127.0.0.1:%CLOUDSYNC_PORT% ...
start "" "http://127.0.0.1:%CLOUDSYNC_PORT%"
".venv\Scripts\uvicorn.exe" app:app --host %CLOUDSYNC_HOST% --port %CLOUDSYNC_PORT%
WINEOF

cat > "${WIN_DIR}/Install-AutoStart.bat" << 'WINEOF'
@echo off
setlocal
set "APPDIR=%~dp0"
set "PYTHONW=%APPDIR%.venv\Scripts\pythonw.exe"

if not exist "%PYTHONW%" (
    echo Please run Start-CSI-CloudSync.bat once first to initialize the environment.
    pause
    exit /b 1
)

REM Use native Windows Scheduled Task instead of a hidden .vbs file
REM (avoids Avast/Defender VBS:Malware-gen false positives).
schtasks /create /tn "CSI-CloudSync-AutoStart" /tr "\"%PYTHONW%\" -m uvicorn app:app --app-dir \"%APPDIR:~0,-1%\" --host 127.0.0.1 --port 8091" /sc ONLOGON /rl LIMITED /f >nul 2>&1
if errorlevel 1 (
    echo [WARN] Could not register Scheduled Task. Try running as Administrator.
) else (
    echo [OK] CSI CloudSync will now start silently in the background on Windows login!
    echo Open http://127.0.0.1:8091 anytime.
)
pause
WINEOF

cat > "${WIN_DIR}/Uninstall-AutoStart.bat" << 'WINEOF'
@echo off
schtasks /delete /tn "CSI-CloudSync-AutoStart" /f >nul 2>&1
del /f /q "%APPDATA%\Microsoft\Windows\Start Menu\Programs\Startup\CSI-CloudSync.vbs" 2>nul
echo [OK] Auto-start removed.
pause
WINEOF

cat > "${WIN_DIR}/Run-Task.bat" << 'WINEOF'
@echo off
setlocal
cd /d "%~dp0"
if "%~1"=="" (
    echo Usage:
    echo   Run-Task.bat MyBackup.csisync
    echo   Run-Task.bat --run-job prof_xxxxxxxx
    echo   Run-Task.bat --list-jobs
    echo Tip: You can also drag-and-drop any .csisync file onto Run-Task.bat!
    pause
    exit /b 0
)
if not exist ".venv\Scripts\python.exe" (
    echo Please run Start-CSI-CloudSync.bat once first to initialize the environment.
    pause
    exit /b 1
)
".venv\Scripts\python.exe" app.py %*
exit /b %ERRORLEVEL%
WINEOF

cat > "${WIN_DIR}/README-WINDOWS.txt" << 'WINEOF'
CSI CloudSync for Windows (64-bit)
==================================
1. Extract this ZIP anywhere (e.g. C:\CSI-CloudSync\).
2. Double-click "Start-CSI-CloudSync.bat".
   - First run sets up Python dependencies automatically (takes ~15s).
   - Your browser opens http://127.0.0.1:8091 directly (no app login required!).
3. Click "+ Connect Account / Cloud / PC" to connect OneDrive, Google Drive,
   Dropbox, SFTP/SSH, SMB, Nextcloud/WebDAV, FTP, or S3.
4. Portable .csisync Tasks & CLI Batch Runner:
   - Export any saved job as a single .csisync file or 1-click .bat launcher.
   - Drag-and-drop any .csisync file onto "Run-Task.bat", or run via Windows Task Scheduler:
     Run-Task.bat --run-file "C:\path\to\MyBackup.csisync"
     Run-Task.bat --run-job "MyBackup"
5. (Optional) Run "Install-AutoStart.bat" to auto-start silently on Windows login.
WINEOF

(cd "${WORK_DIR}" && zip -qr "${DIST_DIR}/csi-cloudsync_${VERSION}_windows_amd64.zip" "CSI-CloudSync-Windows-${VERSION}")

build_macos() {
  local ARCH="$1"
  local RCLONE_URL="https://downloads.rclone.org/rclone-current-osx-${ARCH}.zip"
  local STAGE="${WORK_DIR}/CSI-CloudSync-macOS-${ARCH}-${VERSION}"
  local APP_BUNDLE="${STAGE}/CSI CloudSync.app"
  mkdir -p "${APP_BUNDLE}/Contents/MacOS" "${APP_BUNDLE}/Contents/Resources/templates" "${APP_BUNDLE}/Contents/Resources/bin"

  cp "${SCRIPT_DIR}/app.py" "${APP_BUNDLE}/Contents/Resources/app.py"
  cp "${SCRIPT_DIR}/requirements.txt" "${APP_BUNDLE}/Contents/Resources/requirements.txt"
  cp "${SCRIPT_DIR}/templates/index.html" "${APP_BUNDLE}/Contents/Resources/templates/index.html"
  cp "${SCRIPT_DIR}/LICENSE" "${STAGE}/LICENSE.txt"
  cp "${SCRIPT_DIR}/NOTICE" "${STAGE}/NOTICE.txt"
  cp "${SCRIPT_DIR}/THIRD-PARTY-LICENSES.txt" "${STAGE}/THIRD-PARTY-LICENSES.txt"

  curl -fsSL "${RCLONE_URL}" -o "${WORK_DIR}/rclone-osx-${ARCH}.zip"
  unzip -oq "${WORK_DIR}/rclone-osx-${ARCH}.zip" -d "${WORK_DIR}/rclone-osx-${ARCH}"
  cp "${WORK_DIR}"/rclone-osx-"${ARCH}"/rclone-*-osx-"${ARCH}"/rclone "${APP_BUNDLE}/Contents/Resources/bin/rclone"
  chmod 755 "${APP_BUNDLE}/Contents/Resources/bin/rclone"

  cat > "${APP_BUNDLE}/Contents/Info.plist" << PLISTEOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>CFBundleName</key><string>CSI CloudSync</string>
  <key>CFBundleDisplayName</key><string>CSI CloudSync</string>
  <key>CFBundleIdentifier</key><string>com.cyberspaceinfocom.csi-cloudsync</string>
  <key>CFBundleVersion</key><string>${VERSION}</string>
  <key>CFBundleShortVersionString</key><string>${VERSION}</string>
  <key>CFBundleExecutable</key><string>CSI-CloudSync</string>
  <key>CFBundlePackageType</key><string>APPL</string>
  <key>LSMinimumSystemVersion</key><string>12.0</string>
</dict>
</plist>
PLISTEOF

  cat > "${APP_BUNDLE}/Contents/MacOS/CSI-CloudSync" << 'MACEOF'
#!/usr/bin/env bash
set -euo pipefail
RES_DIR="$(cd "$(dirname "$0")/../Resources" && pwd)"
DATA_DIR="${HOME}/Library/Application Support/CSI-CloudSync"
VENV_DIR="${DATA_DIR}/venv"
mkdir -p "${DATA_DIR}"

if ! command -v python3 >/dev/null 2>&1; then
  osascript -e 'display dialog "Python 3 is required. Install Python 3 from python.org or run: xcode-select --install" buttons {"OK"} default button 1'
  exit 1
fi

if [ ! -x "${VENV_DIR}/bin/uvicorn" ]; then
  python3 -m venv "${VENV_DIR}"
  "${VENV_DIR}/bin/pip" install --quiet --upgrade pip
  "${VENV_DIR}/bin/pip" install --quiet -r "${RES_DIR}/requirements.txt"
fi

# Headless CLI batch runner when invoked with flags or a .csisync file
if [ "$#" -gt 0 ]; then
  export RCLONE_BIN="${RES_DIR}/bin/rclone"
  export CLOUDSYNC_DATA_DIR="${DATA_DIR}"
  exec "${VENV_DIR}/bin/python3" "${RES_DIR}/app.py" "$@"
fi

PORT="${CLOUDSYNC_PORT:-8091}"
if ! curl -fsS "http://127.0.0.1:${PORT}/health" >/dev/null 2>&1; then
  export RCLONE_BIN="${RES_DIR}/bin/rclone"
  export CLOUDSYNC_DATA_DIR="${DATA_DIR}"
  nohup "${VENV_DIR}/bin/uvicorn" app:app --app-dir "${RES_DIR}" --host 127.0.0.1 --port "${PORT}" > "${DATA_DIR}/cloudsync.log" 2>&1 &
  for _ in 1 2 3 4 5 6 7 8 9 10; do
    curl -fsS "http://127.0.0.1:${PORT}/health" >/dev/null 2>&1 && break
    sleep 0.5
  done
fi
open "http://127.0.0.1:${PORT}"
MACEOF
  chmod 755 "${APP_BUNDLE}/Contents/MacOS/CSI-CloudSync"

  cat > "${STAGE}/Install-AutoStart.command" << 'MACEOF'
#!/usr/bin/env bash
set -euo pipefail
APP_BIN="$(cd "$(dirname "$0")" && pwd)/CSI CloudSync.app/Contents/MacOS/CSI-CloudSync"
RES_DIR="$(cd "$(dirname "$0")" && pwd)/CSI CloudSync.app/Contents/Resources"
DATA_DIR="${HOME}/Library/Application Support/CSI-CloudSync"
PLIST="${HOME}/Library/LaunchAgents/com.cyberspaceinfocom.csi-cloudsync.plist"
mkdir -p "${HOME}/Library/LaunchAgents" "${DATA_DIR}"
if [ ! -x "${DATA_DIR}/venv/bin/uvicorn" ]; then
  python3 -m venv "${DATA_DIR}/venv"
  "${DATA_DIR}/venv/bin/pip" install --quiet -r "${RES_DIR}/requirements.txt"
fi
cat > "${PLIST}" << EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
  <key>Label</key><string>com.cyberspaceinfocom.csi-cloudsync</string>
  <key>ProgramArguments</key><array>
    <string>${DATA_DIR}/venv/bin/uvicorn</string>
    <string>app:app</string>
    <string>--app-dir</string><string>${RES_DIR}</string>
    <string>--host</string><string>127.0.0.1</string>
    <string>--port</string><string>8091</string>
  </array>
  <key>EnvironmentVariables</key><dict>
    <key>RCLONE_BIN</key><string>${RES_DIR}/bin/rclone</string>
  </dict>
  <key>RunAtLoad</key><true/>
  <key>KeepAlive</key><true/>
</dict></plist>
EOF
launchctl unload "${PLIST}" 2>/dev/null || true
launchctl load "${PLIST}"
echo "[OK] CSI CloudSync LaunchAgent installed! Open http://127.0.0.1:8091"
MACEOF
  chmod 755 "${STAGE}/Install-AutoStart.command"

  cat > "${STAGE}/README-MACOS.txt" << 'MACEOF'
CSI CloudSync for macOS
=======================
1. Drag "CSI CloudSync.app" to /Applications (or run directly from this folder).
2. Right-click -> Open (first launch for unsigned app) to start CSI CloudSync.
   - First run creates a private Python venv automatically (~15s).
   - Opens http://127.0.0.1:8091 in your default browser (no app login needed!).
3. (Optional) Run "Install-AutoStart.command" to auto-start on macOS login.
MACEOF

  (cd "${WORK_DIR}" && zip -qr "${DIST_DIR}/csi-cloudsync_${VERSION}_macos_${ARCH}.zip" "CSI-CloudSync-macOS-${ARCH}-${VERSION}")
}

echo "=== [4/5] Building macOS Apple Silicon (arm64) .app bundle ==="
build_macos "arm64"

echo "=== [5/5] Building macOS Intel (amd64) .app bundle ==="
build_macos "amd64"

rm -rf "${WORK_DIR}"
echo "=== ALL PACKAGES BUILT ==="
ls -lh "${DIST_DIR}"/csi-cloudsync*"${VERSION}"*

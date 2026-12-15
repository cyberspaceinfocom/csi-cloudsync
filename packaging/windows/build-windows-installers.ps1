param(
    [string]$Version = "1.14.0"
)

$ErrorActionPreference = "Stop"

$RepoRoot = (Resolve-Path (Join-Path $PSScriptRoot "..\..")).Path
Set-Location $RepoRoot

$DistDir = Join-Path $RepoRoot "dist"
$BuildDir = Join-Path $RepoRoot "build_win"
$BundleDir = Join-Path $BuildDir "CSI-CloudSync"
$IconPath = Join-Path $RepoRoot "assets\csi-cloudsync.ico"

New-Item -ItemType Directory -Force -Path $DistDir, $BuildDir, (Join-Path $RepoRoot "bin") | Out-Null

Write-Host "=== [1/4] Fetching rclone.exe for Windows x64 ==="
if (-not (Test-Path (Join-Path $RepoRoot "bin\rclone.exe"))) {
    $RcloneZip = Join-Path $BuildDir "rclone.zip"
    $RcloneExt = Join-Path $BuildDir "rclone_ext"
    Invoke-WebRequest -Uri "https://downloads.rclone.org/rclone-current-windows-amd64.zip" -OutFile $RcloneZip
    Expand-Archive -Path $RcloneZip -DestinationPath $RcloneExt -Force
    $FoundRclone = Get-ChildItem -Path $RcloneExt -Filter "rclone.exe" -Recurse | Select-Object -First 1
    if (-not $FoundRclone) {
        throw "rclone.exe not found in downloaded archive"
    }
    Copy-Item $FoundRclone.FullName (Join-Path $RepoRoot "bin\rclone.exe") -Force
}

Write-Host "=== [2/4] Building standalone Windows app with PyInstaller (--onedir) ==="
python -m pip install --upgrade pip pyinstaller
python -m pip install -r requirements.txt

if (Test-Path $BundleDir) {
    Remove-Item -Recurse -Force $BundleDir
}

$TemplatesPath = Join-Path $RepoRoot "templates"
$RclonePath = Join-Path $RepoRoot "bin\rclone.exe"
$LauncherPath = Join-Path $RepoRoot "launcher.py"

pyinstaller `
    --noconfirm `
    --clean `
    --onedir `
    --windowed `
    --name "CSI-CloudSync" `
    --icon "$IconPath" `
    --distpath "$BuildDir" `
    --workpath (Join-Path $BuildDir "pyi_work") `
    --specpath (Join-Path $BuildDir "pyi_spec") `
    --add-data "${TemplatesPath};templates" `
    --add-binary "${RclonePath};bin" `
    --hidden-import "uvicorn.logging" `
    --hidden-import "uvicorn.loops" `
    --hidden-import "uvicorn.loops.auto" `
    --hidden-import "uvicorn.protocols" `
    --hidden-import "uvicorn.protocols.http" `
    --hidden-import "uvicorn.protocols.http.auto" `
    --hidden-import "uvicorn.protocols.websockets" `
    --hidden-import "uvicorn.protocols.websockets.auto" `
    --hidden-import "uvicorn.lifespan" `
    --hidden-import "uvicorn.lifespan.on" `
    "$LauncherPath"

if ($LASTEXITCODE -ne 0) {
    throw "PyInstaller build failed with exit code $LASTEXITCODE"
}

Copy-Item (Join-Path $RepoRoot "LICENSE") (Join-Path $BundleDir "LICENSE.txt") -Force
Copy-Item (Join-Path $RepoRoot "NOTICE") (Join-Path $BundleDir "NOTICE.txt") -Force
Copy-Item (Join-Path $RepoRoot "THIRD-PARTY-LICENSES.txt") (Join-Path $BundleDir "THIRD-PARTY-LICENSES.txt") -Force

Write-Host "=== [3/4] Building Windows NSIS Setup Installer (.exe) ==="
$Makensis = Get-Command makensis -ErrorAction SilentlyContinue
if (-not $Makensis) {
    $DefaultNsis = "C:\Program Files (x86)\NSIS\makensis.exe"
    if (Test-Path $DefaultNsis) {
        $MakensisPath = $DefaultNsis
    } else {
        throw "makensis.exe not found. Install NSIS (e.g. choco install nsis)."
    }
} else {
    $MakensisPath = $Makensis.Source
}

$ExeOut = Join-Path $DistDir "csi-cloudsync_${Version}_windows_x64_setup.exe"
& $MakensisPath `
    "/DAPP_VERSION=$Version" `
    "/DSOURCE_DIR=$BundleDir" `
    "/DICON_PATH=$IconPath" `
    "/DLICENSE_PATH=$(Join-Path $RepoRoot 'LICENSE')" `
    "/DOUT_FILE=$ExeOut" `
    (Join-Path $RepoRoot "packaging\windows\csi-cloudsync.nsi")

if ($LASTEXITCODE -ne 0) {
    throw "NSIS build failed with exit code $LASTEXITCODE"
}

Write-Host "=== [4/4] Building Windows MSI Installer (.msi) via WiX v5 ==="
$WixCmd = Get-Command wix -ErrorAction SilentlyContinue
if (-not $WixCmd) {
    throw "wix CLI not found. Install via: dotnet tool install --global wix --version 5.0.2"
}

$MsiOut = Join-Path $DistDir "csi-cloudsync_${Version}_windows_x64.msi"
& $WixCmd.Source build `
    -arch x64 `
    -d "AppVersion=$Version" `
    -d "AppSourceDir=$BundleDir" `
    -d "IconPath=$IconPath" `
    -o "$MsiOut" `
    (Join-Path $RepoRoot "packaging\windows\csi-cloudsync.wxs")

if ($LASTEXITCODE -ne 0) {
    throw "WiX MSI build failed with exit code $LASTEXITCODE"
}

Write-Host ""
Write-Host "=== Windows Installers Ready ==="
Get-ChildItem $DistDir | Format-Table Name, Length

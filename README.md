# CSI CloudSync

**FreeFileSync-style Visual Universal Backup & Sync Web App powered by `rclone`.**

Built by **Cyber Space Infocom** (`www.cyberspaceinfocom.com`) for **Windows, macOS (Apple Silicon & Intel), Linux (`.deb`), and Docker** — sync across **same PC, same LAN, remote networks, VPNs, and any cloud storage** with zero CLI commands.

## Features
- **Zero-Friction Local Experience (Just like FreeFileSync):** Opens directly with **no app login required** on your computer (`http://127.0.0.1:8091`) — sign in only when connecting your own cloud accounts. Optional password lock is supported via `CLOUDSYNC_PASSWORD` if exposing over a shared network.
- **Dual-Pane FreeFileSync-Style UI:** Source `⇄` Destination, Visual Folder Browser, auto-detected drives/folders (`C:\`, `D:\`, `/Volumes`, `/mnt`, `Home`), New Folder.
- **1-Click Cloud OAuth Login:** **Microsoft OneDrive** (Personal / Business / SharePoint), **Google Drive**, **Dropbox**.
- **Remote PC / VPN / NAS / Cloud Connectors:** **SFTP / SSH**, **SMB / Windows Share**, **Nextcloud / WebDAV**, **FTP / FTPS**, **Amazon S3 / Backblaze B2 / Cloudflare R2**.
- **3 Sync Modes:** Safe Backup (`Copy`), Exact `Mirror` (`Sync`), and `Two-Way Sync` (`Bisync`).
- **Compare (Dry-Run Preview)** + **Live Progress Bar** (MB/s, ETA, file count, live logs, Cancel button) + **Saved Scheduled Jobs** & **Run History**.

---

## Downloads & Install (All Platforms)

Download the installer for your OS from **[GitHub Releases](https://github.com/cyberspaceinfocom/csi-cloudsync/releases/latest)**:

### 1. Windows 10 / 11 (64-bit)
- **Portable Bundle (`csi-cloudsync_1.2.0_windows_amd64.zip`):** Extract and double-click **`Start-CSI-CloudSync.bat`** (bundles `rclone.exe`, auto-configures venv, opens `http://127.0.0.1:8091`). Run `Install-AutoStart.bat` for silent startup on login.
- **Zero-Python Standalone EXE (`CSI-CloudSync-Windows-Standalone.exe`):** Automatically built by GitHub Actions on every release tag — just double-click and run!

### 2. macOS (Apple Silicon M1–M4 & Intel)
- Download **`csi-cloudsync_1.2.0_macos_arm64.zip`** (Apple Silicon) or **`csi-cloudsync_1.2.0_macos_amd64.zip`** (Intel).
- Extract and open **`CSI CloudSync.app`** (right-click → Open on first run). Run `Install-AutoStart.command` to auto-start on login.

### 3. Linux — Ubuntu / Debian / Linux Mint (`.deb`)
```bash
wget https://github.com/cyberspaceinfocom/csi-cloudsync/releases/download/v1.2.0/csi-cloudsync_1.2.0_amd64.deb
sudo apt install ./csi-cloudsync_1.2.0_amd64.deb
```

### 4. Docker Compose
```bash
cp .env.example .env
docker compose up -d --build
```

---

## Build All Platform Packages From Source
```bash
bash build-all.sh 1.2.0
```

## License
MIT — Cyber Space Infocom (`cyberspaceinfocom@gmail.com`)

# CSI CloudSync

[![Latest Release](https://img.shields.io/github/v/release/cyberspaceinfocom/csi-cloudsync?style=flat-square&logo=github)](https://github.com/cyberspaceinfocom/csi-cloudsync/releases/latest)
[![Total Downloads](https://img.shields.io/github/downloads/cyberspaceinfocom/csi-cloudsync/total?style=flat-square&color=2ea44f)](https://github.com/cyberspaceinfocom/csi-cloudsync/releases)
[![GitHub Stars](https://img.shields.io/github/stars/cyberspaceinfocom/csi-cloudsync?style=flat-square)](https://github.com/cyberspaceinfocom/csi-cloudsync/stargazers)
[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg?style=flat-square)](LICENSE)
[![Platforms](https://img.shields.io/badge/Platforms-Windows%20%7C%20macOS%20%7C%20Linux%20%7C%20Docker-0ea5e9?style=flat-square)](https://github.com/cyberspaceinfocom/csi-cloudsync/releases/latest)

**Dual-Pane Visual Universal Backup & Sync Web App powered by `rclone`.**

Built by **Cyber Space Infocom** (`www.cyberspaceinfocom.com`) for **Windows (`.exe`, `.msi`, `.zip`), Linux (`.deb`, `.rpm`), macOS (`.dmg`, `.pkg`, `.zip` for Apple Silicon & Intel), and Docker** — sync across **same PC, same LAN, remote networks, VPNs, and any cloud storage** with zero CLI commands.

## Interface Preview
![CSI CloudSync Dual-Pane Workspace](assets/csi-cloudsync-ui.png)

## Open-Source Feature Comparison
![CSI CloudSync v1.6.0 vs Open-Source Backup Tools](assets/csi-cloudsync-comparison-v1.6.0.png)

## Features
- **Zero-Friction Local Experience:** Opens directly with **no app login required** on your computer (`http://127.0.0.1:8091`) — sign in only when connecting your own cloud accounts. Optional password lock is supported via `CLOUDSYNC_PASSWORD` if exposing over a shared network.
- **Dual-Pane Visual UI:** Source `⇄` Destination, Visual Folder Browser, auto-detected drives/folders (`C:\`, `D:\`, `/Volumes`, `/mnt`, `Home`), New Folder.
- **Native System, Disk & Partition Backup & 1-Click Visual Restore (Hasleo / Rescuezilla Style):** Visual 3-step drive & partition selector with proportional partition map bars — 1-click **System Backup** (auto-selects **EFI `/boot/efi` + Root OS `/` + GPT/MBR Partition Table**), **Full Disk Backup**, or **Custom Partition Backup** with **AES-256-GCM streaming password encryption**, **fast Incremental backups** (native `btrfs send -p` & GNU `tar --listed-incremental`), **automated schedules** (Every 6h / 12h / Daily / Weekly / Monthly with chain-aware retention), **1-Click Visual Bare-Metal Restore Wizard & Non-Destructive Backup Verify** (automatically restores GPT, EFI, original UUIDs, FULL→Incremental chain, Btrfs `@`/`@home`, Swap, and GRUB UEFI bootloader with live OS-drive safety locks), and 1-click Cloud upload.
- **Multi-PC Network OS Image Server (Optional UrBackup API Integration):** Manage live Windows/Linux OS image backups across multiple LAN PCs, add clients, trigger Full/Incremental OS images, and 1-click sync OS images to OneDrive/Google Drive/S3 — via clean HTTP API without bundling any AGPLv3 code (CSI CloudSync remains 100% MIT).
- **Encrypted, Deduplicated & Compressed Point-in-Time Snapshots (Native MIT Engine):** Content-addressed 1 MiB SHA-256 / HMAC chunk deduplication + Zlib compression + optional **AES-256-GCM (PBKDF2-HMAC-SHA256)** password encryption, 1-click Point-in-Time Restore with chunk verification, full Repo Verify, **GFS Calendar Retention Policy (`Keep Last / Daily / Weekly / Monthly` + chunk GC)**, and optional automatic Cloud Repo Mirroring.
- **Backup Integrity Verify (`rclone check` / `cryptcheck`), Cloud Drive Mount (`rclone mount`), & Cloud Duplicate Cleaner (`rclone dedupe`):** Verify source vs destination hashes without transferring data, mount OneDrive/Google Drive/S3/SFTP/Encrypted Vaults as local folders, and clean duplicate cloud filenames.
- **Multi-Folder Batch Queue, Saved Batch Profiles & Live Per-Folder Progress Dashboard:** Queue multiple folder pairs (`Batch #1`, `Batch #2`, ...), save them as reusable scheduled batch jobs, and monitor every folder live with its main folder name, discovered subfolder list, phase (`Scanning` / `Transferring` / `Completed`), scanned file count, per-file `%`, per-folder `%`, overall `%`, MB/s speed, ETA, live logs, and Cancel button.
- **Advanced Filters, Retention Policy, Parallel Transfers (1–16) & Pre/Post Backup Hooks:** Include/exclude patterns, min/max file size, max file age, bandwidth timetables (`08:00,2M 22:00,off`), automatic `_versions` retention pruning after N days, and optional pre/post backup hook commands.
- **Backup Analytics Dashboard:** Track total backup runs, success rate `%`, total data backed up, active scheduled/real-time jobs, and active cloud mounts.
- **End-to-End Encrypted Cloud Vaults (`rclone crypt`):** Create zero-knowledge AES/NaCl encrypted vaults inside OneDrive, Google Drive, S3, or any remote — filenames, folder names, and file contents are encrypted locally before upload.
- **Versioning / Safe Recycle Bin & Checksum Verify:** Optional `_versions/YYYY-MM-DD_HHMMSS` archival of overwritten/deleted files (`--backup-dir`) + hash integrity verification (`--checksum`).
- **Real-Time Watch Mode + Pause/Resume + Portable `.csisync` Task Files & 1-Click Batch Scripts:** Auto-sync local folders on file change (`realtime`), pause/resume individual scheduled jobs, export/import individual portable `.csisync` task files or bulk `.json` job lists, download 1-click OS batch scripts (`.sh` / `.bat` / `.command`), or run tasks headlessly via CLI (`csi-cloudsync --run-file MyBackup.csisync` / `--run-job <name>`).
- **1-Click Single-File Restore & Live Storage Quota:** Toggle "Show Files" in the folder browser to download/restore any individual file from local or cloud storage; inspect live Used/Free storage quota (`rclone about` + local disk space).
- **Backup Alerts & Notifications:** Automatic success/failure notifications via Telegram Bot, Webhook (Slack/Discord/Teams/n8n), or SMTP Email with built-in Test Alert.
- **70+ Cloud Storage & Remote Connectors:** **19 OAuth 1-Click Browser Login clouds** (Microsoft OneDrive, Google Drive, Google Photos, Google Cloud Storage, Dropbox, Box, pCloud, Zoho WorkDrive, Yandex Disk, Jottacloud, kDrive, Internxt, Mail.ru, HiDrive, Huawei Drive, PikPak, ShareFile, Put.io), **22 Direct Key/NAS Presets** (SFTP/SSH with PEM key, SMB/Synology/TrueNAS, Nextcloud, ownCloud, WebDAV, FTP, Amazon S3, Cloudflare R2, Backblaze B2, Wasabi, DigitalOcean Spaces, MinIO, Azure Blob/Files, MEGA, Proton Drive, iCloud Drive, Storj, Koofr, Seafile, HTTP), **Encrypted Vaults (`rclone crypt`)**, PLUS a **Searchable All 70+ Providers** universal wizard!
- **4 Classic Sync Modes:** Safe `Copy`, `Update` (newer files only via `--update`), Exact `Mirror` (`Sync` with delete-safety prompt), and `Two-Way Sync` (`Bisync`) + **3-Column Visual Compare Preview** (`Left → Action → Right`).

---

## Downloads & Install (All Platforms)

Download the installer for your OS from **[GitHub Releases](https://github.com/cyberspaceinfocom/csi-cloudsync/releases/latest)**:

### 1. Windows 10 / 11 (64-bit)
- **Recommended — Setup Installer (`.exe`):** Download **`csi-cloudsync_1.16.1_windows_x64_setup.exe`** and double-click to install (no Python required, bundles `rclone.exe`, adds Start Menu & Desktop shortcuts, `.csisync` file association, and clean uninstall in **Settings → Apps**).
- **Enterprise / GPO Installer (`.msi`):** Download **`csi-cloudsync_1.16.1_windows_x64.msi`** (supports silent install: `msiexec /i csi-cloudsync_1.16.1_windows_x64.msi /qn` and clean uninstall: `msiexec /x csi-cloudsync_1.16.1_windows_x64.msi /qn`).
- **Portable (`.zip`):** Download **`csi-cloudsync_1.16.1_windows_amd64.zip`**, extract anywhere, and double-click **`Start-CSI-CloudSync.bat`**.

### 2. Linux — Ubuntu / Debian / Linux Mint (`.deb`)
```bash
wget https://github.com/cyberspaceinfocom/csi-cloudsync/releases/download/v1.16.1/csi-cloudsync_1.16.1_amd64.deb
sudo apt install ./csi-cloudsync_1.16.1_amd64.deb

# Clean uninstall:
sudo apt remove csi-cloudsync      # keeps config/data
sudo apt purge csi-cloudsync       # also removes /etc/csi-cloudsync
```

### 3. Linux — Fedora / RHEL / Rocky / Alma / openSUSE (`.rpm`)
```bash
wget https://github.com/cyberspaceinfocom/csi-cloudsync/releases/download/v1.16.1/csi-cloudsync-1.16.1-1.x86_64.rpm
sudo dnf install ./csi-cloudsync-1.16.1-1.x86_64.rpm
# (on openSUSE: sudo zypper install ./csi-cloudsync-1.16.1-1.x86_64.rpm)

# Clean uninstall:
sudo dnf remove csi-cloudsync
```

### 4. macOS (Apple Silicon M1–M4 & Intel)
- **Recommended — Disk Image (`.dmg`):** Download **`csi-cloudsync_1.16.1_macos_arm64.dmg`** (Apple Silicon) or **`csi-cloudsync_1.16.1_macos_amd64.dmg`** (Intel) — zero Python required, just drag **`CSI CloudSync.app`** to **Applications** (uninstall by dragging to Trash).
- **Installer Wizard (`.pkg`):** Download **`csi-cloudsync_1.16.1_macos_arm64.pkg`** or **`csi-cloudsync_1.16.1_macos_amd64.pkg`** — installs **`CSI CloudSync.app`** into `/Applications` and links `/usr/local/bin/csi-cloudsync` for CLI batch runs.
- **Portable (`.zip`):** `csi-cloudsync_1.16.1_macos_arm64.zip` / `csi-cloudsync_1.16.1_macos_amd64.zip`.

### 5. Docker Compose
```bash
cp .env.example .env
docker compose up -d --build
```

---

## Build All Platform Packages From Source
```bash
# Linux (.deb, .rpm) + Windows portable .zip + macOS .zip:
bash build-all.sh 1.16.1

# macOS native installers (.dmg + .pkg) — run on macOS:
bash packaging/macos/build-macos-installers.sh 1.16.1

# Windows native installers (.exe NSIS + .msi WiX) — run in PowerShell on Windows:
.\packaging\windows\build-windows-installers.ps1 -Version 1.16.1
```

## Open-Source License, Legal & Privacy
- **Project License:** 100% Free & Open-Source under the **MIT License** ([LICENSE](LICENSE)) — free for personal, educational, non-profit, and commercial use, modification, and redistribution.
- **Third-Party Licenses:** Full MIT & BSD-3-Clause notices for `rclone`, FastAPI, Starlette, Pydantic, Uvicorn, HTTPX, and AnyIO are included in [THIRD-PARTY-LICENSES.txt](THIRD-PARTY-LICENSES.txt) and bundled inside every installer package.
- **Attribution & Trademarks:** See [NOTICE](NOTICE). All cloud/OS product names (Microsoft OneDrive, Google Drive, Dropbox, Nextcloud, Amazon S3, Windows, macOS, Linux) belong to their respective trademark owners; CSI CloudSync is an independent project with no affiliation or endorsement.
- **Privacy (Zero Telemetry):** See [PRIVACY.md](PRIVACY.md) — 100% local execution, zero tracking, credentials stay strictly on your own device.
- **Security & Contributions:** See [SECURITY.md](SECURITY.md) and [CONTRIBUTING.md](CONTRIBUTING.md).

# CSI CloudSync

**FreeFileSync-style Visual Universal Backup & Sync Web App powered by `rclone`.**

Built by **Cyber Space Infocom** (`www.cyberspaceinfocom.com`) to work across **same PC, same LAN, remote networks, VPNs, and any cloud storage** — without ever touching `rclone` CLI commands.

## Features
- **Dual-Pane FreeFileSync-Style Web UI** (Source ↔ Destination, Swap, Visual Folder Browser, New Folder)
- **1-Click Cloud OAuth Login** directly from browser: **Microsoft OneDrive** (Personal / Business / SharePoint), **Google Drive**, **Dropbox**
- **Universal Remote & Network Connectors:** **SFTP / SSH**, **SMB / Windows Share**, **Nextcloud / WebDAV**, **FTP / FTPS**, **Amazon S3 / Backblaze B2 / Cloudflare R2**
- **3 Sync Modes:**
  - **Safe Backup (Copy)** — adds & updates without deleting destination files
  - **Exact Mirror (Sync)** — 1:1 mirror of source to destination
  - **Two-Way Sync (Bisync)** — bidirectional synchronization
- **Compare (Dry-Run Preview)** before syncing + **Live Progress Bar** (MB/s, ETA, file count, live logs, Cancel button)
- **Saved Sync Jobs & Built-in Auto Scheduler** (Hourly, Every 6 Hours, Daily 02:00 AM, Weekly) + SQLite Run History
- **Built-in Login Authentication** (HTTP-only HMAC session cookies + `X-API-Key` support)

---

## Install Option 1: Debian / Ubuntu / Linux Mint (`.deb` Package)

Download the latest `.deb` from **GitHub Releases** and install:

```bash
sudo apt install ./csi-cloudsync_1.0.0_amd64.deb
```

On install, `csi-cloudsync` automatically:
1. Installs the app + bundled `rclone` binary into `/opt/csi-cloudsync`
2. Creates a secure random login password in `/etc/csi-cloudsync/cloudsync.env` (`chmod 600`)
3. Enables and starts the `csi-cloudsync.service` systemd daemon on port `8091`
4. Adds a desktop Application Menu entry (**CSI CloudSync**) and CLI launcher (`csi-cloudsync`)

Open in your browser: **`http://127.0.0.1:8091`** (or `http://<server-ip>:8091`).

---

## Install Option 2: Docker Compose

```bash
cp .env.example .env
# Edit .env with your desired username & strong password
chmod 600 .env
docker compose up -d --build
```

---

## Build the `.deb` Package From Source

```bash
bash build-deb.sh
# Output: dist/csi-cloudsync_1.0.0_amd64.deb
```

## License
MIT — Cyber Space Infocom (`cyberspaceinfocom@gmail.com`)

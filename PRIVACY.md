# Privacy & Data Handling Policy

CSI CloudSync is **100% local, self-hosted, open-source software**.

1. **Zero Telemetry or Tracking:** CSI CloudSync does **not** collect, transmit, or share any analytics, usage metrics, crash reports, file names, or personal information with Cyber Space Infocom or any third party.
2. **Your Credentials Stay on Your Device:** Cloud OAuth tokens (Microsoft OneDrive, Google Drive, Dropbox) and remote server credentials (SFTP, SMB, WebDAV, FTP, S3) are stored locally in your own `rclone.conf` file on your device and are used solely to communicate directly between your machine and your chosen storage provider.
3. **Direct Transfers:** All file transfers occur directly between your selected source and destination using `rclone` — never routed through any Cyber Space Infocom server.
4. **Local Job History:** Saved sync profiles and run logs are stored locally in an SQLite database on your machine (`cloudsync.db`) which you can inspect or delete at any time.

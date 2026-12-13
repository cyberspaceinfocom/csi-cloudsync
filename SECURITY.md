# Security Policy

## Security Model
- **Local-First by Default:** CSI CloudSync binds to `127.0.0.1:8091` by default on desktop/`.deb`/Windows/macOS installs, so it is accessible only from your local machine unless you explicitly configure `CLOUDSYNC_HOST=0.0.0.0`.
- **Optional Authentication for Network/Server Use:** If you expose CSI CloudSync on a LAN, VPN, or public reverse proxy, set a strong `CLOUDSYNC_PASSWORD` in `/etc/csi-cloudsync/cloudsync.env` (Linux) or `cloudsync.env` (Windows/Docker).
- **Safe Subprocess Execution:** All `rclone` commands are executed with argument arrays (`shell=False`) and validated remote names and local directory boundaries.
- **No Secret Telemetry:** OAuth tokens and remote credentials remain strictly inside your local `rclone.conf` file on your own machine.

## Supported Versions
| Version | Supported |
|---|---|
| `1.2.x` | Yes |
| `< 1.2.0` | No (please upgrade to latest release) |

## Reporting a Vulnerability
If you discover a security vulnerability, please report it responsibly instead of opening a public issue:
- **Email:** `cyberspaceinfocom@gmail.com` or `info@cyberspaceinfocom.com`
- Please include reproduction steps and affected version. We aim to acknowledge reports within 48 hours.

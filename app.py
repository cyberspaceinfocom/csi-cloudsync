"""
CSI CloudSync — Dual-Pane Visual Universal Backup & Sync Engine powered by rclone.
Supports Local Folders, OneDrive, Google Drive, Dropbox, Nextcloud/WebDAV, SFTP, FTP, SMB, and S3.
"""

from __future__ import annotations

import asyncio
import configparser
import hashlib
import hmac
import json
import os
import re
import secrets
import shutil
import smtplib
import socket
import sqlite3
import string
import subprocess
import sys
import time
import urllib.parse
import uuid
import zlib
from contextlib import asynccontextmanager, contextmanager
from datetime import datetime, timedelta, timezone
from email.message import EmailMessage
from pathlib import Path
from typing import Any, Iterator

import httpx
from fastapi import Depends, FastAPI, HTTPException, Request, Response
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, StreamingResponse
from pydantic import BaseModel, Field

APP_TITLE = "CSI CloudSync"
APP_VERSION = "1.16.1"
IS_WINDOWS = os.name == "nt"
IS_MACOS = sys.platform == "darwin"
APP_DIR = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parent))
EXE_DIR = Path(sys.executable).resolve().parent if getattr(sys, "frozen", False) else APP_DIR


def _default_data_dir() -> Path:
    if IS_WINDOWS:
        base = Path(os.getenv("LOCALAPPDATA") or str(Path.home()))
        return base / "CSI-CloudSync"
    if IS_MACOS:
        return Path.home() / "Library" / "Application Support" / "CSI-CloudSync"
    return Path.home() / ".local" / "share" / "csi-cloudsync"


def _find_rclone_bin() -> str:
    exe = "rclone.exe" if IS_WINDOWS else "rclone"
    for cand in (
        os.getenv("RCLONE_BIN"),
        str(APP_DIR / "bin" / exe),
        str(EXE_DIR / "bin" / exe),
        str(Path("/opt/csi-cloudsync/bin") / exe),
        str(Path("/usr/local/bin") / exe),
        shutil.which("rclone"),
    ):
        if cand and Path(cand).exists():
            return str(cand)
    return exe


DATA_DIR = Path(os.getenv("CLOUDSYNC_DATA_DIR", str(_default_data_dir())))
DB_PATH = DATA_DIR / "cloudsync.db"
RCLONE_BIN = _find_rclone_bin()
RCLONE_CONF = Path(os.getenv("RCLONE_CONFIG", str(Path.home() / ".config/rclone/rclone.conf")))
TEMPLATES_DIR = APP_DIR / "templates"

AUTH_USER = os.getenv("CLOUDSYNC_USER", "admin").strip()
AUTH_PASSWORD = os.getenv("CLOUDSYNC_PASSWORD", "").strip()
SESSION_SECRET = os.getenv("CLOUDSYNC_SECRET", "") or hashlib.sha256(
    f"csi-cloudsync:{AUTH_USER}:{AUTH_PASSWORD}".encode()
).hexdigest()
SESSION_COOKIE = "csi_cloudsync_session"


def _windows_drives() -> list[Path]:
    drives: list[Path] = []
    for letter in string.ascii_uppercase:
        p = Path(f"{letter}:\\")
        if p.exists():
            drives.append(p)
    return drives


def _build_allowed_roots() -> list[Path]:
    custom = os.getenv("CLOUDSYNC_LOCAL_ROOTS", "").strip()
    if custom:
        sep = ";" if IS_WINDOWS else ":"
        return [Path(p.strip()) for p in custom.split(sep) if p.strip()]
    if IS_WINDOWS:
        candidates = [Path.home()] + _windows_drives()
    elif IS_MACOS:
        candidates = [Path.home(), Path("/Users"), Path("/Volumes")]
    else:
        candidates = [Path("/mnt"), Path("/media"), Path("/srv"), Path("/home"), Path.home()]
        if Path("/host/home").exists():
            candidates.insert(0, Path("/host/home"))
    seen: set[str] = set()
    roots: list[Path] = []
    for c in candidates:
        s = str(c)
        if s not in seen and c.exists():
            seen.add(s)
            roots.append(c)
    return roots or [Path.home()]


ALLOWED_LOCAL_ROOTS = _build_allowed_roots()

BLOCKED_PATH_PARTS = {".ssh", ".gnupg", ".docker", ".aws", ".kube"}


def _discover_local_presets() -> list[dict[str, str]]:
    presets: list[dict[str, str]] = []
    seen: set[str] = set()

    def add(label: str, path: Path) -> None:
        s = str(path)
        if s not in seen and path.exists() and path.is_dir():
            seen.add(s)
            presets.append({"label": label, "path": s})

    home_base = Path("/host/home") if Path("/host/home").exists() else Path.home()
    if not IS_WINDOWS and home_base == Path("/root") and Path("/home").exists():
        user_homes = sorted([d for d in Path("/home").iterdir() if d.is_dir() and not d.name.startswith(".")])
        if user_homes:
            home_base = user_homes[0]

    for sub in ("Documents", "Downloads", "Desktop", "Pictures", "OneDrive", "Backups", "backups"):
        add(sub, home_base / sub)
    add(f"Home ({home_base.name})", home_base)

    if IS_WINDOWS:
        for drv in _windows_drives():
            add(f"Drive {drv}", drv)
    elif IS_MACOS:
        vol = Path("/Volumes")
        if vol.exists():
            try:
                for child in sorted(vol.iterdir()):
                    if child.is_dir() and not child.name.startswith("."):
                        add(f"Volume: {child.name}", child)
            except PermissionError:
                pass
    else:
        for mount_parent in (Path("/mnt"), Path("/media")):
            if mount_parent.exists():
                try:
                    for child in sorted(mount_parent.iterdir()):
                        if child.is_dir() and not child.name.startswith("."):
                            add(f"Drive: {child.name}", child)
                except PermissionError:
                    pass
                add(f"Mounts ({mount_parent})", mount_parent)
        if Path("/srv").exists():
            add("Server (/srv)", Path("/srv"))
    return presets[:12]

VALID_REMOTE_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{1,39}$")

# Active jobs, OAuth sessions & cloud mounts in memory
ACTIVE_JOBS: dict[str, dict[str, Any]] = {}
OAUTH_SESSIONS: dict[str, dict[str, Any]] = {}
ACTIVE_MOUNTS: dict[str, dict[str, Any]] = {}


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _local_now_str() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


@contextmanager
def _db() -> Iterator[sqlite3.Connection]:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(DB_PATH), timeout=20)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA busy_timeout=5000")
    try:
        with conn:
            yield conn
    finally:
        conn.close()


def init_db() -> None:
    with _db() as conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS sync_profiles (
                id TEXT PRIMARY KEY,
                name TEXT NOT NULL,
                source_remote TEXT NOT NULL,
                source_path TEXT NOT NULL,
                dest_remote TEXT NOT NULL,
                dest_path TEXT NOT NULL,
                mode TEXT NOT NULL DEFAULT 'copy',
                excludes TEXT NOT NULL DEFAULT '',
                bwlimit TEXT NOT NULL DEFAULT '',
                schedule TEXT NOT NULL DEFAULT 'manual',
                enabled INTEGER NOT NULL DEFAULT 1,
                last_run_at TEXT,
                last_status TEXT,
                created_at TEXT NOT NULL
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS run_history (
                id TEXT PRIMARY KEY,
                profile_id TEXT,
                profile_name TEXT NOT NULL,
                source_spec TEXT NOT NULL,
                dest_spec TEXT NOT NULL,
                mode TEXT NOT NULL,
                status TEXT NOT NULL,
                started_at TEXT NOT NULL,
                finished_at TEXT,
                bytes_transferred INTEGER DEFAULT 0,
                files_transferred INTEGER DEFAULT 0,
                summary TEXT DEFAULT '',
                log_tail TEXT DEFAULT ''
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS app_settings (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS system_backup_schedules (
                id TEXT PRIMARY KEY,
                name TEXT NOT NULL,
                enabled INTEGER NOT NULL DEFAULT 1,
                mode TEXT NOT NULL DEFAULT 'system',
                disk_path TEXT NOT NULL,
                partitions_json TEXT NOT NULL DEFAULT '[]',
                dest_dir TEXT NOT NULL,
                engine TEXT NOT NULL DEFAULT 'smart',
                compression TEXT NOT NULL DEFAULT 'zstd',
                backup_type TEXT NOT NULL DEFAULT 'incremental',
                encrypt_secret TEXT NOT NULL DEFAULT '',
                schedule TEXT NOT NULL DEFAULT 'daily',
                run_time TEXT NOT NULL DEFAULT '02:00',
                run_dow INTEGER NOT NULL DEFAULT 6,
                run_dom INTEGER NOT NULL DEFAULT 1,
                keep_last INTEGER NOT NULL DEFAULT 5,
                include_swap INTEGER NOT NULL DEFAULT 0,
                verify_checksum INTEGER NOT NULL DEFAULT 1,
                last_run_at TEXT,
                last_status TEXT,
                last_backup_name TEXT,
                next_run_at TEXT,
                created_at TEXT NOT NULL
            )
            """
        )
        # Safe additive migrations for v1.4.0 & v1.5.0 profile options
        cols = {c[1] for c in conn.execute("PRAGMA table_info(sync_profiles)").fetchall()}
        migrations = [
            ("keep_versions", "INTEGER NOT NULL DEFAULT 0"),
            ("checksum", "INTEGER NOT NULL DEFAULT 0"),
            ("includes", "TEXT NOT NULL DEFAULT ''"),
            ("min_size", "TEXT NOT NULL DEFAULT ''"),
            ("max_size", "TEXT NOT NULL DEFAULT ''"),
            ("max_age", "TEXT NOT NULL DEFAULT ''"),
            ("transfers", "INTEGER NOT NULL DEFAULT 4"),
            ("retention_days", "INTEGER NOT NULL DEFAULT 0"),
            ("batch_items_json", "TEXT NOT NULL DEFAULT ''"),
            ("pre_cmd", "TEXT NOT NULL DEFAULT ''"),
            ("post_cmd", "TEXT NOT NULL DEFAULT ''"),
        ]
        for col_name, col_def in migrations:
            if col_name not in cols:
                conn.execute(f"ALTER TABLE sync_profiles ADD COLUMN {col_name} {col_def}")


def _get_setting(key: str, default: str = "") -> str:
    with _db() as conn:
        row = conn.execute("SELECT value FROM app_settings WHERE key = ?", (key,)).fetchone()
    return str(row["value"]) if row else default


def _set_setting(key: str, value: str) -> None:
    with _db() as conn:
        conn.execute(
            "INSERT INTO app_settings (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (key, value),
        )


# ---------- Auth helpers ----------

def _make_session_token(username: str) -> str:
    ts = str(int(time.time()))
    payload = f"{username}:{ts}"
    sig = hmac.new(SESSION_SECRET.encode(), payload.encode(), hashlib.sha256).hexdigest()
    return f"{payload}:{sig}"


def _verify_session_token(token: str) -> bool:
    if not token or token.count(":") != 2:
        return False
    username, ts, sig = token.split(":", 2)
    if username != AUTH_USER:
        return False
    try:
        if abs(time.time() - int(ts)) > 86400 * 14:
            return False
    except ValueError:
        return False
    expected = hmac.new(
        SESSION_SECRET.encode(), f"{username}:{ts}".encode(), hashlib.sha256
    ).hexdigest()
    return hmac.compare_digest(sig, expected)


def require_auth(request: Request) -> None:
    if not AUTH_PASSWORD:
        return
    cookie_tok = request.cookies.get(SESSION_COOKIE, "")
    if _verify_session_token(cookie_tok):
        return
    api_key = (request.headers.get("x-api-key") or "").strip()
    if api_key and hmac.compare_digest(api_key, AUTH_PASSWORD):
        return
    raise HTTPException(status_code=401, detail="Login required")


# ---------- Path & rclone helpers ----------

def _rclone_env() -> dict[str, str]:
    env = os.environ.copy()
    RCLONE_CONF.parent.mkdir(parents=True, exist_ok=True)
    env["RCLONE_CONFIG"] = str(RCLONE_CONF)
    return env


def _is_allowed_local(path_str: str) -> Path:
    raw = (path_str or "").strip()
    p = Path(raw)
    if not p.is_absolute():
        raise HTTPException(status_code=400, detail="Local path must be an absolute path")
    resolved = p.resolve()
    if any(part in BLOCKED_PATH_PARTS for part in resolved.parts):
        raise HTTPException(status_code=403, detail=f"Protected directory blocked: {raw}")
    if IS_WINDOWS:
        lower = str(resolved).lower()
        if lower.startswith(("c:\\windows\\system32", "c:\\windows\\syswow64")):
            raise HTTPException(status_code=403, detail=f"System directory blocked: {raw}")
        return resolved
    for root in ALLOWED_LOCAL_ROOTS:
        try:
            r_root = root.resolve()
            if resolved == r_root or r_root in resolved.parents:
                return resolved
        except Exception:
            continue
    raise HTTPException(
        status_code=403,
        detail=f"Local path outside allowed roots: {raw}",
    )


def _list_rclone_remotes() -> list[dict[str, Any]]:
    RCLONE_CONF.parent.mkdir(parents=True, exist_ok=True)
    if not RCLONE_CONF.exists():
        return []
    cp = configparser.ConfigParser(interpolation=None)
    try:
        cp.read(str(RCLONE_CONF), encoding="utf-8")
    except Exception:
        return []
    out: list[dict[str, Any]] = []
    for section in cp.sections():
        rtype = cp.get(section, "type", fallback="unknown")
        info = ""
        if rtype in ("sftp", "ftp", "smb"):
            host = cp.get(section, "host", fallback="")
            user = cp.get(section, "user", fallback="")
            info = f"{user}@{host}" if user and host else host
        elif rtype == "webdav":
            info = cp.get(section, "url", fallback="")
        elif rtype == "s3":
            info = cp.get(section, "endpoint", fallback=cp.get(section, "provider", fallback="S3"))
        elif rtype == "onedrive":
            info = cp.get(section, "drive_type", fallback="OneDrive")
        elif rtype == "drive":
            info = "Google Drive"
        elif rtype == "dropbox":
            info = "Dropbox"
        elif rtype == "crypt":
            info = f"Encrypted → {cp.get(section, 'remote', fallback='')}"
        elif rtype in ("mega", "protondrive", "koofr", "seafile", "iclouddrive"):
            info = cp.get(section, "user", fallback=cp.get(section, "username", fallback=cp.get(section, "apple_id", fallback=rtype)))
        elif rtype in ("b2", "azureblob", "azurefiles"):
            info = cp.get(section, "account", fallback=rtype)
        elif rtype == "http":
            info = cp.get(section, "url", fallback="HTTP")
        elif rtype in ("box", "pcloud", "yandex", "zoho", "jottacloud", "kdrive", "internxt", "mailru", "hidrive", "huaweidrive", "pikpak", "sharefile", "putio", "google photos", "google cloud storage", "storj"):
            info = rtype.replace("_", " ").title()
        else:
            info = cp.get(section, "url", fallback=cp.get(section, "host", fallback=cp.get(section, "user", fallback=rtype)))
        out.append({"name": section, "type": rtype, "info": info})
    return out


def _build_spec(remote: str, path: str) -> str:
    rem = (remote or "local").strip()
    p = (path or "").strip()
    if rem == "local":
        resolved = _is_allowed_local(p)
        return str(resolved)
    remotes = {r["name"] for r in _list_rclone_remotes()}
    if rem not in remotes:
        raise HTTPException(status_code=404, detail=f"Account '{rem}' not found")
    clean_p = p.lstrip("/")
    return f"{rem}:{clean_p}"


async def _run_rclone_cmd(args: list[str], timeout: float = 30.0) -> tuple[int, str, str]:
    proc = await asyncio.create_subprocess_exec(
        RCLONE_BIN,
        *args,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        env=_rclone_env(),
    )
    try:
        out_b, err_b = await asyncio.wait_for(proc.communicate(), timeout=timeout)
    except asyncio.TimeoutError:
        proc.kill()
        await proc.wait()
        return 124, "", "Command timed out"
    return proc.returncode or 0, out_b.decode("utf-8", "replace"), err_b.decode("utf-8", "replace")


def _extract_oauth_token_json(text: str) -> str | None:
    # rclone authorize outputs JSON between ---> and <---End paste
    m = re.search(r"--->\s*(\{.*?\})\s*<---End paste", text, re.S)
    if m:
        candidate = m.group(1).strip()
        try:
            json.loads(candidate)
            return candidate
        except Exception:
            pass
    # Fallback: find any JSON object containing access_token
    for m2 in re.finditer(r"\{[^{}]*\"access_token\"[^{}]*\}", text, re.S):
        try:
            json.loads(m2.group(0))
            return m2.group(0)
        except Exception:
            continue
    return None


async def _finalize_oauth_remote(name: str, provider: str, token_json: str) -> dict[str, Any]:
    if provider == "onedrive":
        # Create base remote first, then auto-discover primary drive_id & drive_type
        rc, _, err = await _run_rclone_cmd(
            ["config", "create", name, "onedrive", f"token={token_json}", "--non-interactive"],
            timeout=20,
        )
        if rc != 0:
            raise RuntimeError(f"rclone config create failed: {err[:300]}")
        rc2, out2, err2 = await _run_rclone_cmd(
            ["backend", "drives", f"{name}:"], timeout=25
        )
        if rc2 == 0 and out2.strip():
            try:
                drives = json.loads(out2)
                if isinstance(drives, list) and drives:
                    d0 = drives[0]
                    drive_id = str(d0.get("id", "")).strip()
                    drive_type = str(d0.get("driveType", "personal")).strip()
                    if drive_id:
                        await _run_rclone_cmd(
                            [
                                "config",
                                "update",
                                name,
                                f"drive_id={drive_id}",
                                f"drive_type={drive_type}",
                                "--non-interactive",
                            ],
                            timeout=20,
                        )
            except Exception:
                pass
        return {"name": name, "type": "onedrive", "status": "connected"}

    rc, _, err = await _run_rclone_cmd(
        ["config", "create", name, provider, f"token={token_json}", "--non-interactive"],
        timeout=20,
    )
    if rc != 0:
        raise RuntimeError(f"rclone config create failed: {err[:300]}")
    return {"name": name, "type": provider, "status": "connected"}


async def _watch_oauth_session(sid: str) -> None:
    sess = OAUTH_SESSIONS.get(sid)
    if not sess:
        return
    proc: asyncio.subprocess.Process = sess["proc"]
    buf: list[str] = []
    assert proc.stdout is not None
    try:
        while True:
            line_b = await asyncio.wait_for(proc.stdout.readline(), timeout=300)
            if not line_b:
                break
            line = line_b.decode("utf-8", "replace")
            buf.append(line)
            sess["raw_output"] = "".join(buf)[-6000:]
            m = re.search(r"(http://127\.0\.0\.1:53682/auth\?state=\S+)", line)
            if m:
                sess["auth_url"] = m.group(1)
                sess["status"] = "waiting_login"
            tok = _extract_oauth_token_json(sess["raw_output"])
            if tok:
                sess["status"] = "saving"
                await _finalize_oauth_remote(sess["name"], sess["provider"], tok)
                sess["status"] = "completed"
                break
        await proc.wait()
        if sess["status"] not in ("completed", "cancelled"):
            tok = _extract_oauth_token_json(sess.get("raw_output", ""))
            if tok:
                await _finalize_oauth_remote(sess["name"], sess["provider"], tok)
                sess["status"] = "completed"
            else:
                sess["status"] = "failed"
                err_lines = [
                    l.strip() for l in sess.get("raw_output", "").splitlines()
                    if l.strip() and any(k in l.lower() for k in ("error", "failed", "address already in use", "denied"))
                ]
                sess["error"] = err_lines[-1][:240] if err_lines else "OAuth did not complete. Please try again."
    except asyncio.TimeoutError:
        try:
            proc.kill()
        except Exception:
            pass
        sess["status"] = "timeout"
        sess["error"] = "Login timed out after 5 minutes."
    except Exception as exc:
        sess["status"] = "failed"
        sess["error"] = str(exc)


# ---------- Sync runner ----------

def _parse_pattern_flags(patterns: str, flag: str) -> list[str]:
    args: list[str] = []
    for item in re.split(r"[,\n;]+", patterns or ""):
        clean = item.strip()
        if clean:
            args.extend([flag, clean])
    return args


def _build_sync_args(
    source_spec: str,
    dest_spec: str,
    mode: str,
    excludes: str = "",
    bwlimit: str = "",
    dry_run: bool = False,
    bisync_resync: bool = False,
    keep_versions: bool = False,
    checksum: bool = False,
    includes: str = "",
    min_size: str = "",
    max_size: str = "",
    max_age: str = "",
    transfers: int = 4,
) -> list[str]:
    if mode == "mirror":
        cmd = ["sync", source_spec, dest_spec]
    elif mode == "update":
        cmd = ["copy", source_spec, dest_spec, "--update"]
    elif mode == "twoway":
        cmd = ["bisync", source_spec, dest_spec, "--create-empty-src-dirs", "--recover"]
        if bisync_resync:
            cmd.append("--resync")
    else:
        cmd = ["copy", source_spec, dest_spec]

    t_cnt = max(1, min(16, int(transfers or 4)))
    cmd.extend(["--transfers", str(t_cnt), "--checkers", str(max(8, t_cnt * 2)), "--stats", "1s", "--use-json-log", "-v"])
    if dry_run:
        cmd.append("--dry-run")
    if checksum:
        cmd.append("--checksum")
    if keep_versions and mode in ("copy", "update", "mirror") and not dry_run:
        stamp = datetime.now().strftime("%Y-%m-%d_%H%M%S")
        clean_dst = dest_spec.rstrip("/\\")
        bdir = f"{clean_dst}_versions/{stamp}" if not clean_dst.endswith(":") else f"{clean_dst}_versions/{stamp}"
        cmd.extend(["--backup-dir", bdir])
    inc_list = [p.strip() for p in re.split(r"[,\n;]+", includes or "") if p.strip()]
    exc_list = [p.strip() for p in re.split(r"[,\n;]+", excludes or "") if p.strip()]
    if inc_list and exc_list:
        for pat in exc_list:
            cmd.extend(["--filter", f"- {pat}"])
        for pat in inc_list:
            cmd.extend(["--filter", f"+ {pat}"])
        cmd.extend(["--filter", "- *"])
    elif inc_list:
        for pat in inc_list:
            cmd.extend(["--include", pat])
    elif exc_list:
        for pat in exc_list:
            cmd.extend(["--exclude", pat])
    if min_size and re.match(r"^\d+(\.\d+)?[bBkKmMgGtT]?$", min_size.strip()):
        cmd.extend(["--min-size", min_size.strip()])
    if max_size and re.match(r"^\d+(\.\d+)?[bBkKmMgGtT]?$", max_size.strip()):
        cmd.extend(["--max-size", max_size.strip()])
    if max_age and re.match(r"^\d+[smhdwySMHDWY]$", max_age.strip()):
        cmd.extend(["--max-age", max_age.strip().lower()])
    # Supports both simple speed (e.g. "10M") and rclone bandwidth timetables (e.g. "08:00,2M 22:00,off")
    if bwlimit and re.match(r"^[0-9a-zA-Z.,:\s/-]+$", bwlimit.strip()):
        cmd.extend(["--bwlimit", bwlimit.strip()])
    return cmd


async def _prune_old_versions(dest_remote: str, dest_path: str, retention_days: int, log_lines: list[str]) -> int:
    """Auto-remove <dest>_versions/YYYY-MM-DD_HHMMSS folders older than retention_days."""
    if retention_days <= 0:
        return 0
    cutoff = datetime.now() - timedelta(days=retention_days)
    pruned = 0
    try:
        if dest_remote == "local":
            base = str(_is_allowed_local(dest_path)).rstrip("/\\")
            vroot = Path(f"{base}_versions")
            if not vroot.exists():
                return 0
            for child in sorted(vroot.iterdir()):
                if not child.is_dir():
                    continue
                if not re.match(r"^\d{4}-\d{2}-\d{2}_\d{6}$", child.name):
                    continue
                dt = datetime.strptime(child.name, "%Y-%m-%d_%H%M%S")
                if dt < cutoff:
                    shutil.rmtree(child, ignore_errors=True)
                    pruned += 1
        else:
            clean_p = dest_path.strip().strip("/")
            vspec = f"{dest_remote}:{clean_p}_versions" if clean_p else f"{dest_remote}:_versions"
            rc, out, _ = await _run_rclone_cmd(["lsf", vspec, "--dirs-only"], timeout=30)
            if rc != 0:
                return 0
            for line in out.splitlines():
                name = line.strip().rstrip("/")
                if re.match(r"^\d{4}-\d{2}-\d{2}_\d{6}$", name):
                    dt = datetime.strptime(name, "%Y-%m-%d_%H%M%S")
                    if dt < cutoff:
                        rc2, _, _ = await _run_rclone_cmd(["purge", f"{vspec}/{name}"], timeout=60)
                        if rc2 == 0:
                            pruned += 1
        if pruned:
            log_lines.append(f"[RETENTION] Pruned {pruned} old version folder(s) older than {retention_days} days")
    except Exception as exc:
        log_lines.append(f"[RETENTION] Warning: {exc}")
    return pruned


async def _run_hook_cmd(cmd_str: str, label: str, log_lines: list[str]) -> int:
    """Run optional Pre-Backup or Post-Backup command hook (Borgmatic/Duplicati style)."""
    clean = (cmd_str or "").strip()
    if not clean:
        return 0
    if os.getenv("CLOUDSYNC_DISABLE_HOOKS", "0") == "1":
        log_lines.append(f"[{label}] Skipped (CLOUDSYNC_DISABLE_HOOKS=1)")
        return 0
    log_lines.append(f"[{label}] Running hook: {clean}")
    proc = None
    try:
        proc = await asyncio.create_subprocess_shell(
            clean,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
        )
        out_b, _ = await asyncio.wait_for(proc.communicate(), timeout=300)
        out_txt = out_b.decode("utf-8", "replace").strip()
        if out_txt:
            for ln in out_txt.splitlines()[-8:]:
                log_lines.append(f"[{label}] {ln[:220]}")
        rc = proc.returncode or 0
        log_lines.append(f"[{label}] Finished with exit code {rc}")
        return rc
    except asyncio.TimeoutError:
        if proc is not None and proc.returncode is None:
            try:
                proc.kill()
                await proc.wait()
            except Exception:
                pass
        log_lines.append(f"[{label}] Hook timed out after 300s and was terminated")
        return 124
    except Exception as exc:
        if proc is not None and proc.returncode is None:
            try:
                proc.kill()
                await proc.wait()
            except Exception:
                pass
        log_lines.append(f"[{label}] Hook error: {exc}")
        return 1


def _quick_scan_folder_info(source_remote: str, source_path: str) -> tuple[str, list[str], int]:
    """Return (main_folder_name, top_subfolders, quick_file_count) for batch UI display."""
    clean = (source_path or "").strip().rstrip("/\\")
    main_name = os.path.basename(clean) or clean or (source_remote if source_remote != "local" else "/")
    if source_remote != "local":
        return main_name, [], 0
    try:
        p = Path(source_path)
        if not p.exists() or not p.is_dir():
            return main_name, [], 0
        subs: list[str] = []
        fcount = 0
        for item in sorted(p.iterdir(), key=lambda x: x.name.lower()):
            if item.name.startswith("."):
                continue
            if item.is_dir():
                subs.append(item.name)
            else:
                fcount += 1
            if len(subs) >= 25 and fcount >= 500:
                break
        # Quick bounded walk for total file estimate (max 5000 files so it's instant)
        total_est = 0
        for _, dirnames, filenames in os.walk(p):
            dirnames[:] = [d for d in dirnames if not d.startswith(".")]
            total_est += len(filenames)
            if total_est >= 10000:
                break
        return main_name, subs[:20], total_est
    except Exception:
        return main_name, [], 0


async def _send_backup_alert(title: str, status: str, details: str, force: bool = False) -> dict[str, Any]:
    """Send optional Telegram / Webhook / SMTP Email notifications."""
    if not force:
        enabled = _get_setting("alert_enabled", "0") == "1"
        if not enabled:
            return {"sent": False, "reason": "disabled"}
        only_err = _get_setting("alert_only_errors", "0") == "1"
        if only_err and status == "success":
            return {"sent": False, "reason": "only_errors_enabled"}

    results: dict[str, Any] = {}
    icon = "✅" if status == "success" else ("⚠️" if status == "cancelled" else "❌")
    text = f"{icon} CSI CloudSync — {title}\nStatus: {status.upper()}\nHost: {socket.gethostname()}\n{details}"

    tg_tok = _get_setting("alert_telegram_token", "").strip()
    tg_chat = _get_setting("alert_telegram_chat", "").strip()
    if tg_tok and tg_chat:
        try:
            async with httpx.AsyncClient(timeout=10.0) as client:
                r = await client.post(
                    f"https://api.telegram.org/bot{tg_tok}/sendMessage",
                    json={"chat_id": tg_chat, "text": text},
                )
                results["telegram"] = r.status_code
        except Exception as exc:
            results["telegram_error"] = str(exc)

    webhook = _get_setting("alert_webhook_url", "").strip()
    if webhook and webhook.startswith(("http://", "https://")):
        try:
            async with httpx.AsyncClient(timeout=10.0) as client:
                r = await client.post(
                    webhook,
                    json={"text": text, "content": text, "title": title, "status": status, "details": details},
                )
                results["webhook"] = r.status_code
        except Exception as exc:
            results["webhook_error"] = str(exc)

    smtp_host = _get_setting("alert_smtp_host", "").strip()
    smtp_to = _get_setting("alert_smtp_to", "").strip()
    if smtp_host and smtp_to:
        try:
            smtp_port = int(_get_setting("alert_smtp_port", "587") or "587")
            smtp_user = _get_setting("alert_smtp_user", "").strip()
            smtp_pass = _get_setting("alert_smtp_pass", "")
            msg = EmailMessage()
            msg["Subject"] = f"[CSI CloudSync] {status.upper()}: {title}"
            msg["From"] = smtp_user or f"cloudsync@{socket.gethostname()}"
            msg["To"] = smtp_to
            msg.set_content(text)
            with smtplib.SMTP(smtp_host, smtp_port, timeout=15) as s:
                s.ehlo()
                if s.has_extn("STARTTLS"):
                    s.starttls()
                    s.ehlo()
                if smtp_user and smtp_pass:
                    s.login(smtp_user, smtp_pass)
                s.send_message(msg)
            results["email"] = "sent"
        except Exception as exc:
            results["email_error"] = str(exc)
    return {"sent": bool(results), "results": results}


async def _run_single_rclone_into_batch(
    job: dict[str, Any],
    batch: dict[str, Any],
    log_lines: list[str],
    excludes: str,
    bwlimit: str,
    keep_versions: bool,
    checksum: bool,
    includes: str = "",
    min_size: str = "",
    max_size: str = "",
    max_age: str = "",
    transfers: int = 4,
) -> int:
    source_spec = batch["source_spec"]
    dest_spec = batch["dest_spec"]
    mode = batch["mode"]
    bisync_resync = False
    marker = None
    if mode == "twoway":
        marker = DATA_DIR / f"bisync_{hashlib.sha1(f'{source_spec}|{dest_spec}'.encode()).hexdigest()[:12]}.ok"
        if not marker.exists():
            bisync_resync = True

    batch["phase"] = "scanning"
    batch["status"] = "running"
    batch_start_mono = time.monotonic()
    args = _build_sync_args(
        source_spec,
        dest_spec,
        mode,
        excludes,
        bwlimit,
        dry_run=False,
        bisync_resync=bisync_resync,
        keep_versions=keep_versions,
        checksum=checksum,
        includes=includes,
        min_size=min_size,
        max_size=max_size,
        max_age=max_age,
        transfers=transfers,
    )
    proc = await asyncio.create_subprocess_exec(
        RCLONE_BIN,
        *args,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        env=_rclone_env(),
    )
    job["proc"] = proc

    def _recalc_overall() -> None:
        bs = job["batches"]
        if not bs:
            return
        overall_pct = round(sum(float(x.get("percent", 0.0)) for x in bs) / len(bs), 1)
        job["percent"] = overall_pct
        job["bytes_done"] = sum(int(x.get("bytes_done", 0)) for x in bs)
        job["bytes_total"] = sum(int(x.get("bytes_total", 0)) for x in bs)
        job["files_done"] = sum(int(x.get("files_done", 0)) for x in bs)
        job["files_total"] = sum(int(x.get("files_total", 0)) for x in bs)
        job["scanned_files"] = sum(int(x.get("scanned_files", 0)) for x in bs)
        elapsed = max(0.05, time.monotonic() - float(job.get("_start_mono") or batch_start_mono))
        avg_spd = round(job["bytes_done"] / elapsed, 1) if job["bytes_done"] > 0 else 0.0
        job["elapsed_sec"] = round(elapsed, 2)
        job["avg_speed_bps"] = avg_spd
        live_spd = float(batch.get("speed_bps", 0.0) or 0.0)
        job["speed_bps"] = live_spd if live_spd > 0 else avg_spd
        job["eta_sec"] = batch.get("eta_sec")
        job["errors"] = sum(int(x.get("errors", 0)) for x in bs)

    async def _read_stream(stream: asyncio.StreamReader) -> None:
        while True:
            line_b = await stream.readline()
            if not line_b:
                break
            line = line_b.decode("utf-8", "replace").strip()
            if not line:
                continue
            try:
                ev = json.loads(line)
                stats = ev.get("stats")
                if isinstance(stats, dict):
                    total = int(stats.get("totalBytes") or 0)
                    done = int(stats.get("bytes") or 0)
                    checks = int(stats.get("checks") or 0)
                    total_checks = int(stats.get("totalChecks") or 0)
                    transfers = int(stats.get("transfers") or 0)
                    total_transfers = int(stats.get("totalTransfers") or 0)
                    if total > 0:
                        pct = round((done / total) * 100, 1)
                    elif total_transfers > 0:
                        pct = round((transfers / total_transfers) * 100, 1)
                    elif total_checks > 0:
                        pct = round((checks / total_checks) * 100, 1)
                    else:
                        pct = 0.0
                    batch["bytes_done"] = done
                    batch["bytes_total"] = total
                    batch["files_done"] = transfers
                    batch["files_total"] = total_transfers
                    batch["scanned_files"] = max(checks, batch.get("pre_scan_files", 0) if checks > 0 else checks)
                    batch["total_checks"] = total_checks
                    batch["speed_bps"] = float(stats.get("speed") or 0.0)
                    batch["eta_sec"] = stats.get("eta")
                    batch["percent"] = pct
                    batch["errors"] = int(stats.get("errors") or 0)
                    transferring = stats.get("transferring") or []
                    active_list = []
                    if isinstance(transferring, list):
                        for t in transferring[:6]:
                            nm = str(t.get("name", ""))
                            sz = int(t.get("size") or 0)
                            bd = int(t.get("bytes") or 0)
                            fpct = int(t.get("percentage") or (round((bd / sz) * 100) if sz > 0 else 0))
                            active_list.append({"name": nm, "percent": fpct, "bytes": bd, "size": sz})
                    batch["active_files"] = active_list
                    if active_list or transfers > 0:
                        batch["phase"] = "transferring"
                        job["current_file"] = active_list[0]["name"] if active_list else batch["main_folder"]
                    else:
                        batch["phase"] = "scanning"
                    _recalc_overall()
                else:
                    msg = ev.get("msg", "")
                    obj = ev.get("object", "")
                    lvl = ev.get("level", "info").upper()
                    if obj and ("Copied" in msg or "Deleted" in msg or "Moved" in msg):
                        rf = batch.setdefault("recent_files", [])
                        rf.append({"name": obj, "status": msg[:40]})
                        batch["recent_files"] = rf[-25:]
                        # Track discovered subfolder names from cloud/remote paths
                        if "/" in obj:
                            top_sub = obj.split("/", 1)[0]
                            if top_sub and top_sub not in batch["subfolders"] and len(batch["subfolders"]) < 25:
                                batch["subfolders"].append(top_sub)
                    pretty = f"[B{batch['index']}:{lvl}] {obj + ': ' if obj else ''}{msg}".strip()
                    if pretty:
                        log_lines.append(pretty)
                        job["logs"] = log_lines[-120:]
            except Exception:
                log_lines.append(line[:240])
                job["logs"] = log_lines[-120:]

    assert proc.stdout is not None and proc.stderr is not None
    await asyncio.gather(_read_stream(proc.stdout), _read_stream(proc.stderr))
    rc = await proc.wait()
    batch["active_files"] = []
    batch_elapsed = max(0.05, time.monotonic() - batch_start_mono)
    batch["elapsed_sec"] = round(batch_elapsed, 2)
    if batch.get("bytes_done", 0) > 0:
        b_avg = round(float(batch["bytes_done"]) / batch_elapsed, 1)
        batch["avg_speed_bps"] = b_avg
        batch["speed_bps"] = b_avg
    if job.get("cancelled"):
        batch["phase"] = "cancelled"
        batch["status"] = "cancelled"
        batch["summary"] = "Cancelled"
    elif rc == 0:
        batch["phase"] = "completed"
        batch["status"] = "success"
        batch["percent"] = 100.0
        batch["summary"] = f"Copied {batch['files_done']} files ({batch['bytes_done']/(1024*1024):.2f} MiB) • Scanned {batch['scanned_files']}"
        if marker is not None:
            marker.write_text(_utc_now(), encoding="utf-8")
    else:
        batch["phase"] = "error"
        batch["status"] = "error"
        batch["summary"] = f"Failed (exit {rc})"
    _recalc_overall()
    return rc


async def _execute_batch_job(
    job_id: str,
    profile_id: str | None,
    profile_name: str,
    items: list[dict[str, Any]],
    excludes: str,
    bwlimit: str,
    keep_versions: bool = False,
    checksum: bool = False,
    includes: str = "",
    min_size: str = "",
    max_size: str = "",
    max_age: str = "",
    transfers: int = 4,
    retention_days: int = 0,
    pre_cmd: str = "",
    post_cmd: str = "",
) -> None:
    started_at = _utc_now()
    start_mono = time.monotonic()
    job = ACTIVE_JOBS[job_id]
    job["_start_mono"] = start_mono
    src_summary = items[0]["source_spec"] if len(items) == 1 else f"{len(items)} folders"
    dst_summary = items[0]["dest_spec"] if len(items) == 1 else items[0]["dest_spec"] + " (+)"
    mode_summary = items[0]["mode"] if items else "copy"

    with _db() as conn:
        conn.execute(
            """
            INSERT INTO run_history (id, profile_id, profile_name, source_spec, dest_spec, mode, status, started_at)
            VALUES (?, ?, ?, ?, ?, ?, 'running', ?)
            """,
            (job_id, profile_id, profile_name, src_summary, dst_summary, mode_summary, started_at),
        )

    log_lines: list[str] = []
    any_error = False
    if pre_cmd.strip():
        pre_rc = await _run_hook_cmd(pre_cmd, "PRE-HOOK", log_lines)
        job["logs"] = log_lines[-120:]
        if pre_rc != 0:
            any_error = True

    for idx, batch in enumerate(job["batches"]):
        if job.get("cancelled"):
            batch["phase"] = "cancelled"
            batch["status"] = "cancelled"
            continue
        job["current_batch_index"] = idx + 1
        rc = await _run_single_rclone_into_batch(
            job,
            batch,
            log_lines,
            excludes,
            bwlimit,
            keep_versions,
            checksum,
            includes=includes,
            min_size=min_size,
            max_size=max_size,
            max_age=max_age,
            transfers=transfers,
        )
        if rc == 0 and keep_versions and retention_days > 0 and not job.get("cancelled"):
            await _prune_old_versions(batch["dest_remote"], batch["dest_path"], retention_days, log_lines)
            job["logs"] = log_lines[-120:]
        if rc != 0 and not job.get("cancelled"):
            any_error = True

    if post_cmd.strip() and not job.get("cancelled"):
        await _run_hook_cmd(post_cmd, "POST-HOOK", log_lines)
        job["logs"] = log_lines[-120:]

    elapsed_sec = round(max(0.05, time.monotonic() - start_mono), 2)
    avg_speed_bps = round(float(job.get("bytes_done", 0)) / elapsed_sec, 1) if job.get("bytes_done", 0) > 0 else 0.0
    job["elapsed_sec"] = elapsed_sec
    job["avg_speed_bps"] = avg_speed_bps
    job["speed_bps"] = avg_speed_bps
    job["eta_sec"] = None

    if job.get("cancelled"):
        final_status = "cancelled"
        summary = "Cancelled by user"
    elif not any_error:
        final_status = "success"
        job["percent"] = 100.0
        spd_mbs = avg_speed_bps / (1024 * 1024)
        spd_part = f" in {elapsed_sec:.1f}s ({spd_mbs:.1f} MB/s)" if avg_speed_bps > 0 else f" in {elapsed_sec:.1f}s"
        summary = (
            f"Completed {len(job['batches'])} batch(es): "
            f"{job['files_done']} files ({job['bytes_done'] / (1024*1024):.2f} MiB), "
            f"{job['scanned_files']} scanned{spd_part}"
        )
    else:
        final_status = "error"
        last_err = next((l for l in reversed(log_lines) if "ERROR" in l or "Failed" in l), "One or more batches failed")
        summary = last_err[:240]

    finished_at = _utc_now()
    job["status"] = final_status
    job["finished_at"] = finished_at
    job["summary"] = summary
    job.pop("proc", None)

    with _db() as conn:
        conn.execute(
            """
            UPDATE run_history
            SET status = ?, finished_at = ?, bytes_transferred = ?, files_transferred = ?, summary = ?, log_tail = ?
            WHERE id = ?
            """,
            (
                final_status,
                finished_at,
                int(job.get("bytes_done", 0)),
                int(job.get("files_done", 0)),
                summary,
                "\n".join(log_lines[-80:]),
                job_id,
            ),
        )
        if profile_id:
            conn.execute(
                "UPDATE sync_profiles SET last_run_at = ?, last_status = ? WHERE id = ?",
                (finished_at, final_status, profile_id),
            )
    try:
        await _send_backup_alert(profile_name, final_status, f"{src_summary} -> {dst_summary}\n{summary}")
    except Exception:
        pass


def _prune_active_jobs(max_finished: int = 40) -> None:
    finished = [
        (jid, j.get("finished_at") or j.get("started_at") or "")
        for jid, j in ACTIVE_JOBS.items()
        if j.get("status") != "running"
    ]
    if len(finished) <= max_finished:
        return
    finished.sort(key=lambda x: x[1], reverse=True)
    for jid, _ in finished[max_finished:]:
        ACTIVE_JOBS.pop(jid, None)


def _start_batch_sync_task(
    profile_id: str | None,
    profile_name: str,
    raw_items: list[dict[str, Any]],
    excludes: str = "",
    bwlimit: str = "",
    keep_versions: bool = False,
    checksum: bool = False,
    includes: str = "",
    min_size: str = "",
    max_size: str = "",
    max_age: str = "",
    transfers: int = 4,
    retention_days: int = 0,
    pre_cmd: str = "",
    post_cmd: str = "",
) -> dict[str, Any]:
    job_id = f"sync_{uuid.uuid4().hex[:10]}"
    batches: list[dict[str, Any]] = []
    for i, it in enumerate(raw_items, 1):
        main_folder, subs, pre_files = _quick_scan_folder_info(it["source_remote"], it["source_path"])
        batches.append({
            "index": i,
            "main_folder": main_folder,
            "source_remote": it["source_remote"],
            "source_path": it["source_path"],
            "dest_remote": it["dest_remote"],
            "dest_path": it["dest_path"],
            "source_spec": it["source_spec"],
            "dest_spec": it["dest_spec"],
            "mode": it["mode"],
            "subfolders": subs,
            "pre_scan_files": pre_files,
            "scanned_files": pre_files,
            "total_checks": pre_files,
            "files_done": 0,
            "files_total": 0,
            "bytes_done": 0,
            "bytes_total": 0,
            "percent": 0.0,
            "speed_bps": 0.0,
            "avg_speed_bps": 0.0,
            "elapsed_sec": 0.0,
            "eta_sec": None,
            "errors": 0,
            "phase": "queued",
            "status": "queued",
            "active_files": [],
            "recent_files": [],
            "summary": "Waiting in queue...",
        })

    _prune_active_jobs()
    ACTIVE_JOBS[job_id] = {
        "job_id": job_id,
        "profile_id": profile_id,
        "profile_name": profile_name,
        "source_spec": batches[0]["source_spec"] if len(batches) == 1 else f"{len(batches)} folders",
        "dest_spec": batches[0]["dest_spec"] if len(batches) == 1 else batches[0]["dest_spec"] + " (+)",
        "mode": batches[0]["mode"] if batches else "copy",
        "status": "running",
        "started_at": _utc_now(),
        "finished_at": None,
        "percent": 0.0,
        "bytes_done": 0,
        "bytes_total": 0,
        "files_done": 0,
        "files_total": 0,
        "scanned_files": sum(b["pre_scan_files"] for b in batches),
        "speed_bps": 0.0,
        "avg_speed_bps": 0.0,
        "elapsed_sec": 0.0,
        "eta_sec": None,
        "errors": 0,
        "current_file": "",
        "current_batch_index": 1,
        "total_batches": len(batches),
        "batches": batches,
        "summary": "Starting...",
        "logs": [],
        "cancelled": False,
    }
    asyncio.create_task(
        _execute_batch_job(
            job_id,
            profile_id,
            profile_name,
            batches,
            excludes,
            bwlimit,
            keep_versions,
            checksum,
            includes=includes,
            min_size=min_size,
            max_size=max_size,
            max_age=max_age,
            transfers=transfers,
            retention_days=retention_days,
            pre_cmd=pre_cmd,
            post_cmd=post_cmd,
        )
    )
    return {k: v for k, v in ACTIVE_JOBS[job_id].items() if k != "proc"}


def _start_sync_task(
    profile_id: str | None,
    profile_name: str,
    source_spec: str,
    dest_spec: str,
    mode: str,
    excludes: str,
    bwlimit: str,
    source_remote: str = "local",
    source_path: str = "",
    dest_remote: str = "local",
    dest_path: str = "",
    keep_versions: bool = False,
    checksum: bool = False,
    includes: str = "",
    min_size: str = "",
    max_size: str = "",
    max_age: str = "",
    transfers: int = 4,
    retention_days: int = 0,
    pre_cmd: str = "",
    post_cmd: str = "",
) -> dict[str, Any]:
    return _start_batch_sync_task(
        profile_id=profile_id,
        profile_name=profile_name,
        raw_items=[{
            "source_remote": source_remote,
            "source_path": source_path or source_spec,
            "dest_remote": dest_remote,
            "dest_path": dest_path or dest_spec,
            "source_spec": source_spec,
            "dest_spec": dest_spec,
            "mode": mode,
        }],
        excludes=excludes,
        bwlimit=bwlimit,
        keep_versions=keep_versions,
        checksum=checksum,
        includes=includes,
        min_size=min_size,
        max_size=max_size,
        max_age=max_age,
        transfers=transfers,
        retention_days=retention_days,
        pre_cmd=pre_cmd,
        post_cmd=post_cmd,
    )


# ---------- Background Scheduler ----------

def _schedule_due(schedule: str, last_run_iso: str | None) -> bool:
    if schedule == "manual" or not schedule:
        return False
    now = datetime.now()
    last_dt: datetime | None = None
    if last_run_iso:
        try:
            last_dt = datetime.fromisoformat(last_run_iso).astimezone().replace(tzinfo=None)
        except Exception:
            last_dt = None

    if schedule == "hourly":
        return last_dt is None or (now - last_dt) >= timedelta(hours=1)
    if schedule == "every_6h":
        return last_dt is None or (now - last_dt) >= timedelta(hours=6)
    if schedule == "daily_02:00":
        if now.hour != 2:
            return False
        return last_dt is None or last_dt.date() < now.date()
    if schedule == "weekly_sun_03:00":
        if now.weekday() != 6 or now.hour != 3:
            return False
        return last_dt is None or (now - last_dt) >= timedelta(days=6)
    return False


_WATCH_SIGNATURES: dict[str, tuple[int, float]] = {}


def _local_folder_signature(path_str: str) -> tuple[int, float] | None:
    try:
        p = Path(path_str)
        if not p.exists() or not p.is_dir():
            return None
        count = 0
        max_mt = p.stat().st_mtime
        for root, dirs, files in os.walk(p):
            dirs[:] = [d for d in dirs if not d.startswith(".")]
            for fn in files:
                count += 1
                try:
                    mt = os.path.getmtime(os.path.join(root, fn))
                    if mt > max_mt:
                        max_mt = mt
                except OSError:
                    pass
                if count >= 5000:
                    return (count, max_mt)
        return (count, max_mt)
    except Exception:
        return None


async def _scheduler_loop() -> None:
    while True:
        try:
            running_profiles = {
                j.get("profile_id")
                for j in ACTIVE_JOBS.values()
                if j.get("status") == "running" and j.get("profile_id")
            }
            with _db() as conn:
                rows = conn.execute(
                    "SELECT * FROM sync_profiles WHERE enabled = 1 AND schedule != 'manual'"
                ).fetchall()
            for r in rows:
                pid = r["id"]
                if pid in running_profiles:
                    continue
                should_run = False
                if r["schedule"] == "realtime":
                    if r["source_remote"] == "local":
                        sig = _local_folder_signature(r["source_path"])
                        if sig is not None:
                            prev = _WATCH_SIGNATURES.get(pid)
                            _WATCH_SIGNATURES[pid] = sig
                            if prev is not None and prev != sig:
                                should_run = True
                elif _schedule_due(r["schedule"], r["last_run_at"]):
                    should_run = True

                if should_run:
                    try:
                        _start_profile_row(dict(r))
                    except Exception:
                        pass
        except Exception:
            pass
        await asyncio.sleep(15)


def _start_profile_row(r: dict[str, Any]) -> dict[str, Any]:
    raw_batch = []
    if r.get("batch_items_json"):
        try:
            parsed = json.loads(r["batch_items_json"])
            if isinstance(parsed, list) and parsed:
                for it in parsed:
                    raw_batch.append({
                        "source_remote": it["source_remote"],
                        "source_path": it["source_path"],
                        "dest_remote": it["dest_remote"],
                        "dest_path": it["dest_path"],
                        "source_spec": _build_spec(it["source_remote"], it["source_path"]),
                        "dest_spec": _build_spec(it["dest_remote"], it["dest_path"]),
                        "mode": it.get("mode", r["mode"]),
                    })
        except Exception:
            raw_batch = []
    if not raw_batch:
        raw_batch = [{
            "source_remote": r["source_remote"],
            "source_path": r["source_path"],
            "dest_remote": r["dest_remote"],
            "dest_path": r["dest_path"],
            "source_spec": _build_spec(r["source_remote"], r["source_path"]),
            "dest_spec": _build_spec(r["dest_remote"], r["dest_path"]),
            "mode": r["mode"],
        }]
    return _start_batch_sync_task(
        profile_id=r["id"],
        profile_name=r["name"],
        raw_items=raw_batch,
        excludes=r.get("excludes", ""),
        bwlimit=r.get("bwlimit", ""),
        keep_versions=bool(r.get("keep_versions", 0)),
        checksum=bool(r.get("checksum", 0)),
        includes=r.get("includes", ""),
        min_size=r.get("min_size", ""),
        max_size=r.get("max_size", ""),
        max_age=r.get("max_age", ""),
        transfers=int(r.get("transfers", 4) or 4),
        retention_days=int(r.get("retention_days", 0) or 0),
        pre_cmd=r.get("pre_cmd", ""),
        post_cmd=r.get("post_cmd", ""),
    )


@asynccontextmanager
async def lifespan(_app: FastAPI):
    init_db()
    task = asyncio.create_task(_scheduler_loop())
    sys_task = asyncio.create_task(_sys_backup_scheduler_loop())
    try:
        yield
    finally:
        task.cancel()
        sys_task.cancel()
        for m in list(ACTIVE_MOUNTS.values()):
            proc = m.get("proc")
            if proc and proc.returncode is None:
                try:
                    proc.terminate()
                except Exception:
                    pass
            if not IS_WINDOWS and m.get("mount_point"):
                for umnt in ("fusermount3", "fusermount", "umount"):
                    if shutil.which(umnt):
                        cmd = [umnt, "-u", m["mount_point"]] if "fusermount" in umnt else [umnt, m["mount_point"]]
                        try:
                            subprocess.run(cmd, timeout=5, capture_output=True)
                            break
                        except Exception:
                            pass


app = FastAPI(title=APP_TITLE, version="1.0", lifespan=lifespan)


# ---------- Pydantic Models ----------

class LoginRequest(BaseModel):
    username: str
    password: str


OAUTH_PROVIDERS = {
    "onedrive", "drive", "google photos", "google cloud storage", "dropbox",
    "box", "pcloud", "yandex", "zoho", "jottacloud", "kdrive", "internxt",
    "mailru", "hidrive", "huaweidrive", "pikpak", "sharefile", "putio", "premiumizeme",
}

_PROVIDERS_CACHE: list[dict[str, Any]] | None = None


class OAuthStartRequest(BaseModel):
    name: str = Field(..., min_length=2, max_length=40)
    provider: str = Field(..., min_length=2, max_length=40)


class OAuthManualTokenRequest(BaseModel):
    name: str = Field(..., min_length=2, max_length=40)
    provider: str = Field(..., min_length=2, max_length=40)
    token_json: str = Field(..., min_length=10)


class RemoteCreateRequest(BaseModel):
    name: str = Field(..., min_length=2, max_length=40)
    type: str = Field(..., pattern="^(sftp|ftp|smb|webdav|s3|b2|mega|protondrive|azureblob|azurefiles|iclouddrive|storj|koofr|seafile|http)$")
    host: str = ""
    port: str = ""
    user: str = ""
    password: str = ""
    otp_2fa: str = ""
    key_pem: str = ""
    url: str = ""
    vendor: str = "nextcloud"
    domain: str = ""
    share_name: str = ""
    access_grant: str = ""
    s3_provider: str = "AWS"
    access_key_id: str = ""
    secret_access_key: str = ""
    region: str = ""
    endpoint: str = ""


class GenericRemoteCreateRequest(BaseModel):
    name: str = Field(..., min_length=2, max_length=40)
    provider: str = Field(..., min_length=2, max_length=40)
    options: dict[str, str] = Field(default_factory=dict)


class CryptCreateRequest(BaseModel):
    name: str = Field(..., min_length=2, max_length=40)
    base_remote: str = Field(..., min_length=2, max_length=40)
    base_folder: str = "EncryptedVault"
    password: str = Field(..., min_length=6)
    password2: str = ""


class AlertConfigRequest(BaseModel):
    enabled: bool = False
    only_errors: bool = False
    telegram_token: str = ""
    telegram_chat: str = ""
    webhook_url: str = ""
    smtp_host: str = ""
    smtp_port: str = "587"
    smtp_user: str = ""
    smtp_pass: str = ""
    smtp_to: str = ""


class BrowseRequest(BaseModel):
    remote: str = "local"
    path: str = "/"
    include_files: bool = False


class MkdirRequest(BaseModel):
    remote: str = "local"
    path: str


class SyncPairRequest(BaseModel):
    source_remote: str
    source_path: str
    dest_remote: str
    dest_path: str
    mode: str = Field(default="copy", pattern="^(copy|update|mirror|twoway)$")
    excludes: str = ""
    includes: str = ""
    min_size: str = ""
    max_size: str = ""
    max_age: str = ""
    transfers: int = Field(default=4, ge=1, le=16)
    bwlimit: str = ""
    keep_versions: bool = False
    retention_days: int = Field(default=0, ge=0, le=3650)
    checksum: bool = False
    pre_cmd: str = ""
    post_cmd: str = ""
    profile_id: str | None = None
    profile_name: str = "Quick Sync"


class BatchPairItem(BaseModel):
    source_remote: str
    source_path: str
    dest_remote: str
    dest_path: str
    mode: str = Field(default="copy", pattern="^(copy|update|mirror|twoway)$")


class BatchRunRequest(BaseModel):
    batch_name: str = "Multi-Folder Batch Backup"
    profile_id: str | None = None
    items: list[BatchPairItem] = Field(..., min_length=1, max_length=100)
    excludes: str = ""
    includes: str = ""
    min_size: str = ""
    max_size: str = ""
    max_age: str = ""
    transfers: int = Field(default=4, ge=1, le=16)
    bwlimit: str = ""
    keep_versions: bool = False
    retention_days: int = Field(default=0, ge=0, le=3650)
    checksum: bool = False
    pre_cmd: str = ""
    post_cmd: str = ""


class ProfileCreateRequest(BaseModel):
    id: str | None = None
    name: str = Field(..., min_length=2, max_length=80)
    source_remote: str
    source_path: str
    dest_remote: str
    dest_path: str
    mode: str = Field(default="copy", pattern="^(copy|update|mirror|twoway)$")
    excludes: str = ""
    includes: str = ""
    min_size: str = ""
    max_size: str = ""
    max_age: str = ""
    transfers: int = Field(default=4, ge=1, le=16)
    bwlimit: str = ""
    keep_versions: bool = False
    retention_days: int = Field(default=0, ge=0, le=3650)
    checksum: bool = False
    pre_cmd: str = ""
    post_cmd: str = ""
    batch_items: list[BatchPairItem] = Field(default_factory=list)
    schedule: str = Field(default="manual", pattern="^(manual|realtime|hourly|every_6h|daily_02:00|weekly_sun_03:00)$")
    enabled: bool = True


# ---------- Routes ----------

@app.get("/health")
async def health() -> dict[str, Any]:
    return {"status": "ok", "service": APP_TITLE, "time": _local_now_str()}


@app.get("/", response_class=HTMLResponse)
async def index_page() -> HTMLResponse:
    html_file = TEMPLATES_DIR / "index.html"
    return HTMLResponse(html_file.read_text(encoding="utf-8"))


@app.get("/api/auth/me")
async def auth_me(request: Request) -> dict[str, Any]:
    if not AUTH_PASSWORD:
        return {"authenticated": True, "auth_enabled": False, "username": None}
    ok = _verify_session_token(request.cookies.get(SESSION_COOKIE, ""))
    return {"authenticated": ok, "auth_enabled": True, "username": AUTH_USER if ok else None}


@app.post("/api/auth/login")
async def auth_login(req: LoginRequest, response: Response) -> dict[str, Any]:
    if not AUTH_PASSWORD:
        return {"status": "ok", "username": AUTH_USER}
    if req.username.strip() != AUTH_USER or not hmac.compare_digest(req.password, AUTH_PASSWORD):
        raise HTTPException(status_code=401, detail="Invalid username or password")
    tok = _make_session_token(AUTH_USER)
    response.set_cookie(
        key=SESSION_COOKIE,
        value=tok,
        httponly=True,
        samesite="lax",
        max_age=86400 * 14,
    )
    return {"status": "ok", "username": AUTH_USER}


@app.post("/api/auth/logout")
async def auth_logout(response: Response) -> dict[str, Any]:
    response.delete_cookie(SESSION_COOKIE)
    return {"status": "ok"}


@app.get("/api/bootstrap", dependencies=[Depends(require_auth)])
async def bootstrap() -> dict[str, Any]:
    rc, ver_out, _ = await _run_rclone_cmd(["version"], timeout=5)
    rclone_ver = ver_out.splitlines()[0] if rc == 0 and ver_out else "rclone"
    presets = _discover_local_presets()
    return {
        "status": "ok",
        "version": APP_VERSION,
        "platform": "windows" if IS_WINDOWS else ("macos" if IS_MACOS else "linux"),
        "hostname": socket.gethostname(),
        "auth_enabled": bool(AUTH_PASSWORD),
        "rclone_version": rclone_ver,
        "remotes": _list_rclone_remotes(),
        "local_presets": presets,
        "default_local_path": presets[0]["path"] if presets else ("C:\\" if IS_WINDOWS else "/"),
        "allowed_local_roots": [str(p) for p in ALLOWED_LOCAL_ROOTS if p.exists()],
    }


# ---------- Remotes & OAuth ----------

@app.get("/api/providers", dependencies=[Depends(require_auth)])
async def get_rclone_providers() -> dict[str, Any]:
    """Return all 70+ cloud storage providers supported by the bundled rclone binary."""
    global _PROVIDERS_CACHE
    if _PROVIDERS_CACHE is None:
        rc, out, err = await _run_rclone_cmd(["config", "providers"], timeout=20)
        if rc != 0:
            raise HTTPException(status_code=500, detail=f"Failed to query rclone providers: {err[:200]}")
        raw = json.loads(out or "[]")
        catalog: list[dict[str, Any]] = []
        for p in raw:
            pname = str(p.get("Name", "")).strip()
            if not pname or pname == "local":
                continue
            opts = []
            is_oauth = pname in OAUTH_PROVIDERS
            for o in p.get("Options", []):
                oname = str(o.get("Name", "")).strip()
                if oname == "token":
                    is_oauth = True
                if o.get("Hide", 0) != 0 or o.get("Advanced", False):
                    continue
                if oname in ("token", "config_is_local", "config_refresh_token", "encoding"):
                    continue
                opts.append({
                    "name": oname,
                    "help": str(o.get("Help", "")).splitlines()[0][:180] if o.get("Help") else "",
                    "required": bool(o.get("Required", False)),
                    "is_password": bool(o.get("IsPassword", False)),
                    "default": str(o.get("DefaultStr", "") or ""),
                    "examples": [
                        {"value": str(ex.get("Value", "")), "help": str(ex.get("Help", ""))[:80]}
                        for ex in (o.get("Examples") or [])[:18]
                    ],
                })
            catalog.append({
                "name": pname,
                "description": str(p.get("Description", pname)),
                "is_oauth": is_oauth,
                "options": opts[:14],
            })
        catalog.sort(key=lambda x: x["description"].lower())
        _PROVIDERS_CACHE = catalog
    return {"status": "ok", "count": len(_PROVIDERS_CACHE), "providers": _PROVIDERS_CACHE}


def _validate_remote_name(raw_name: str, label: str = "Account name") -> str:
    name = (raw_name or "").strip()
    if not VALID_REMOTE_NAME.match(name):
        raise HTTPException(status_code=400, detail=f"{label} must be 2-40 chars (letters, numbers, _, -)")
    if name.lower() == "local":
        raise HTTPException(status_code=400, detail="'local' is reserved for This Computer — choose another account name")
    return name


def _clean_rclone_err(err: str, limit: int = 300) -> str:
    cleaned = re.split(r"\r?\nUsage:\s*\r?\n", err or "", maxsplit=1)[0].strip()
    return (cleaned or (err or "").strip())[:limit]


@app.post("/api/remotes/generic", dependencies=[Depends(require_auth)])
async def create_generic_remote(req: GenericRemoteCreateRequest) -> dict[str, Any]:
    name = _validate_remote_name(req.name)
    existed_before = any(r["name"] == name for r in _list_rclone_remotes())
    prov_data = await get_rclone_providers()
    valid_providers = {p["name"] for p in prov_data["providers"]}
    if req.provider not in valid_providers:
        raise HTTPException(status_code=400, detail=f"Unknown provider: {req.provider}")
    args = ["config", "create", name, req.provider, "--non-interactive"]
    for k, v in req.options.items():
        ks = str(k).strip()
        vs = str(v).strip()
        if not vs:
            continue
        if not re.match(r"^[A-Za-z0-9_]{1,50}$", ks):
            raise HTTPException(status_code=400, detail=f"Invalid option key: {ks}")
        args.append(f"{ks}={vs}")
    rc, _, err = await _run_rclone_cmd(args, timeout=25)
    if rc != 0:
        if not existed_before:
            await _run_rclone_cmd(["config", "delete", name], timeout=10)
        raise HTTPException(status_code=400, detail=f"Failed to save {req.provider} account: {_clean_rclone_err(err)}")
    return {"status": "ok", "name": name, "type": req.provider, "remotes": _list_rclone_remotes()}


@app.get("/api/remotes", dependencies=[Depends(require_auth)])
async def get_remotes() -> dict[str, Any]:
    return {"status": "ok", "remotes": _list_rclone_remotes()}


@app.post("/api/remotes/create", dependencies=[Depends(require_auth)])
async def create_remote(req: RemoteCreateRequest) -> dict[str, Any]:
    name = _validate_remote_name(req.name)
    existed_before = any(r["name"] == name for r in _list_rclone_remotes())
    args = ["config", "create", name, req.type, "--non-interactive"]
    if req.type == "sftp":
        if not req.host or not req.user:
            raise HTTPException(status_code=400, detail="Host and username required for SFTP")
        args.extend([f"host={req.host.strip()}", f"user={req.user.strip()}", f"port={req.port.strip() or '22'}"])
        if req.key_pem and req.key_pem.strip():
            key_dir = DATA_DIR / "keys"
            key_dir.mkdir(parents=True, exist_ok=True)
            kfile = key_dir / f"{name}.pem"
            kfile.write_text(req.key_pem.strip() + "\n", encoding="utf-8")
            try:
                os.chmod(kfile, 0o600)
            except Exception:
                pass
            args.append(f"key_file={kfile}")
        elif req.password:
            args.append(f"pass={req.password}")
    elif req.type == "ftp":
        if not req.host or not req.user:
            raise HTTPException(status_code=400, detail="Host and username required for FTP")
        args.extend([f"host={req.host.strip()}", f"user={req.user.strip()}", f"port={req.port.strip() or '21'}"])
        if req.password:
            args.append(f"pass={req.password}")
    elif req.type == "smb":
        if not req.host or not req.user:
            raise HTTPException(status_code=400, detail="Host and username required for SMB")
        args.extend([f"host={req.host.strip()}", f"user={req.user.strip()}"])
        if req.password:
            args.append(f"pass={req.password}")
        if req.domain:
            args.append(f"domain={req.domain.strip()}")
    elif req.type == "webdav":
        if not req.url or not req.user:
            raise HTTPException(status_code=400, detail="URL and username required for WebDAV")
        args.extend([f"url={req.url.strip()}", f"vendor={req.vendor.strip() or 'other'}", f"user={req.user.strip()}"])
        if req.password:
            args.append(f"pass={req.password}")
    elif req.type == "s3":
        if not req.access_key_id or not req.secret_access_key:
            raise HTTPException(status_code=400, detail="Access Key and Secret Key required for S3")
        args.extend([
            f"provider={req.s3_provider.strip() or 'Other'}",
            f"access_key_id={req.access_key_id.strip()}",
            f"secret_access_key={req.secret_access_key.strip()}",
        ])
        if req.region:
            args.append(f"region={req.region.strip()}")
        if req.endpoint:
            args.append(f"endpoint={req.endpoint.strip()}")
    elif req.type == "b2":
        if not req.access_key_id or not req.secret_access_key:
            raise HTTPException(status_code=400, detail="Account ID / Key ID and Application Key required for Backblaze B2")
        args.extend([f"account={req.access_key_id.strip()}", f"key={req.secret_access_key.strip()}"])
    elif req.type == "mega":
        if not req.user or not req.password:
            raise HTTPException(status_code=400, detail="Email and password required for MEGA")
        args.extend([f"user={req.user.strip()}", f"pass={req.password}"])
    elif req.type == "protondrive":
        if not req.user or not req.password:
            raise HTTPException(status_code=400, detail="Username and password required for Proton Drive")
        args.extend([f"username={req.user.strip()}", f"password={req.password}"])
        if req.otp_2fa.strip():
            args.append(f"2fa={req.otp_2fa.strip()}")
    elif req.type == "azureblob":
        if not req.access_key_id or (not req.secret_access_key and not req.url):
            raise HTTPException(status_code=400, detail="Storage Account Name and Account Key (or SAS URL) required for Azure Blob")
        args.append(f"account={req.access_key_id.strip()}")
        if req.secret_access_key:
            args.append(f"key={req.secret_access_key.strip()}")
        if req.url.strip():
            args.append(f"sas_url={req.url.strip()}")
    elif req.type == "azurefiles":
        if not req.access_key_id or not req.share_name or not req.secret_access_key:
            raise HTTPException(status_code=400, detail="Account Name, Share Name, and Account Key required for Azure Files")
        args.extend([f"account={req.access_key_id.strip()}", f"share_name={req.share_name.strip()}", f"key={req.secret_access_key.strip()}"])
    elif req.type == "iclouddrive":
        if not req.user or not req.password:
            raise HTTPException(status_code=400, detail="Apple ID and password required for iCloud Drive")
        args.extend([f"apple_id={req.user.strip()}", f"password={req.password}"])
    elif req.type == "storj":
        if not req.access_grant.strip():
            raise HTTPException(status_code=400, detail="Access Grant required for Storj")
        args.append(f"access_grant={req.access_grant.strip()}")
    elif req.type == "koofr":
        if not req.user or not req.password:
            raise HTTPException(status_code=400, detail="Email and App Password required for Koofr")
        args.extend(["provider=koofr", f"user={req.user.strip()}", f"password={req.password}"])
    elif req.type == "seafile":
        if not req.url or not req.user or not req.password:
            raise HTTPException(status_code=400, detail="Server URL, email, and password required for Seafile")
        args.extend([f"url={req.url.strip()}", f"user={req.user.strip()}", f"pass={req.password}"])
    elif req.type == "http":
        if not req.url.strip():
            raise HTTPException(status_code=400, detail="URL required for HTTP remote")
        args.append(f"url={req.url.strip()}")

    rc, _, err = await _run_rclone_cmd(args, timeout=20)
    if rc != 0:
        if not existed_before:
            await _run_rclone_cmd(["config", "delete", name], timeout=10)
        raise HTTPException(status_code=400, detail=f"Failed to save account: {_clean_rclone_err(err)}")
    return {"status": "ok", "name": name, "type": req.type, "remotes": _list_rclone_remotes()}


@app.post("/api/oauth/start", dependencies=[Depends(require_auth)])
async def oauth_start(req: OAuthStartRequest) -> dict[str, Any]:
    name = _validate_remote_name(req.name)
    if req.provider not in OAUTH_PROVIDERS:
        raise HTTPException(status_code=400, detail=f"Unsupported OAuth provider: {req.provider}")
    # Cancel any existing pending OAuth process and wait briefly so port 53682 is free
    for old_sid, old in list(OAUTH_SESSIONS.items()):
        proc = old.get("proc")
        if proc and proc.returncode is None:
            try:
                proc.kill()
                await asyncio.wait_for(proc.wait(), timeout=2)
            except Exception:
                pass
            old["status"] = "cancelled"
    if len(OAUTH_SESSIONS) > 20:
        for old_sid in list(OAUTH_SESSIONS.keys())[:-20]:
            if OAUTH_SESSIONS[old_sid].get("status") != "waiting_login":
                OAUTH_SESSIONS.pop(old_sid, None)

    sid = f"oauth_{uuid.uuid4().hex[:10]}"
    proc = await asyncio.create_subprocess_exec(
        RCLONE_BIN,
        "authorize",
        req.provider,
        "--auth-no-open-browser",
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.STDOUT,
        env=_rclone_env(),
    )
    OAUTH_SESSIONS[sid] = {
        "session_id": sid,
        "name": name,
        "provider": req.provider,
        "status": "starting",
        "auth_url": "",
        "error": "",
        "raw_output": "",
        "proc": proc,
    }
    asyncio.create_task(_watch_oauth_session(sid))

    # Wait up to 4 seconds for rclone to print the auth_url
    for _ in range(40):
        if OAUTH_SESSIONS[sid]["auth_url"] or OAUTH_SESSIONS[sid]["status"] in ("failed", "completed"):
            break
        await asyncio.sleep(0.1)

    s = OAUTH_SESSIONS[sid]
    return {
        "status": s["status"],
        "session_id": sid,
        "name": name,
        "provider": req.provider,
        "auth_url": s["auth_url"],
        "error": s["error"],
    }


@app.get("/api/oauth/status/{sid}", dependencies=[Depends(require_auth)])
async def oauth_status(sid: str) -> dict[str, Any]:
    s = OAUTH_SESSIONS.get(sid)
    if not s:
        raise HTTPException(status_code=404, detail="OAuth session not found")
    return {
        "session_id": sid,
        "name": s["name"],
        "provider": s["provider"],
        "status": s["status"],
        "auth_url": s["auth_url"],
        "error": s["error"],
    }


@app.post("/api/oauth/manual", dependencies=[Depends(require_auth)])
async def oauth_manual(req: OAuthManualTokenRequest) -> dict[str, Any]:
    name = _validate_remote_name(req.name)
    if req.provider not in OAUTH_PROVIDERS:
        raise HTTPException(status_code=400, detail=f"Unsupported OAuth provider: {req.provider}")
    tok = _extract_oauth_token_json(req.token_json) or req.token_json.strip()
    try:
        json.loads(tok)
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid JSON token pasted")
    try:
        res = await _finalize_oauth_remote(name, req.provider, tok)
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    return {"status": "ok", "remote": res, "remotes": _list_rclone_remotes()}


@app.post("/api/remotes/{name}/test", dependencies=[Depends(require_auth)])
async def test_remote(name: str) -> dict[str, Any]:
    remotes = {r["name"] for r in _list_rclone_remotes()}
    if name not in remotes:
        raise HTTPException(status_code=404, detail="Account not found")
    rc, out, err = await _run_rclone_cmd(["lsf", f"{name}:", "--max-depth", "1"], timeout=20)
    if rc != 0:
        return {"status": "error", "detail": (err or out)[:300]}
    items = [l for l in out.splitlines() if l.strip()]
    return {"status": "ok", "top_level_items": len(items), "sample": items[:8]}


@app.post("/api/remotes/crypt", dependencies=[Depends(require_auth)])
async def create_crypt_remote(req: CryptCreateRequest) -> dict[str, Any]:
    name = _validate_remote_name(req.name, "Vault name")
    remotes = {r["name"] for r in _list_rclone_remotes()}
    if req.base_remote not in remotes:
        raise HTTPException(status_code=404, detail=f"Base cloud account '{req.base_remote}' not found")
    folder = req.base_folder.strip().strip("/") or "EncryptedVault"
    remote_target = f"{req.base_remote}:{folder}"
    args = [
        "config", "create", name, "crypt",
        f"remote={remote_target}",
        f"password={req.password}",
        "filename_encryption=standard",
        "directory_name_encryption=true",
        "--non-interactive",
    ]
    if req.password2.strip():
        args.append(f"password2={req.password2.strip()}")
    rc, _, err = await _run_rclone_cmd(args, timeout=20)
    if rc != 0:
        raise HTTPException(status_code=400, detail=f"Failed to create encrypted vault: {err[:280]}")
    return {"status": "ok", "name": name, "remote": remote_target, "remotes": _list_rclone_remotes()}


@app.get("/api/remotes/{name}/about", dependencies=[Depends(require_auth)])
async def remote_about(name: str, path: str = "") -> dict[str, Any]:
    if name == "local":
        target = _is_allowed_local(path) if path and path != "/" else ALLOWED_LOCAL_ROOTS[0]
        du = shutil.disk_usage(str(target))
        pct = round((du.used / du.total) * 100, 1) if du.total > 0 else 0.0
        return {"status": "ok", "total": du.total, "used": du.used, "free": du.free, "percent": pct}
    remotes = {r["name"] for r in _list_rclone_remotes()}
    if name not in remotes:
        raise HTTPException(status_code=404, detail="Account not found")
    rc, out, err = await _run_rclone_cmd(["about", f"{name}:", "--json"], timeout=20)
    if rc != 0:
        return {"status": "unsupported", "detail": (err or "Quota not supported by this provider")[:180]}
    try:
        d = json.loads(out or "{}")
        total = int(d.get("total") or 0)
        used = int(d.get("used") or 0)
        free = int(d.get("free") or max(0, total - used))
        pct = round((used / total) * 100, 1) if total > 0 else 0.0
        return {"status": "ok", "total": total, "used": used, "free": free, "percent": pct}
    except Exception as exc:
        return {"status": "unsupported", "detail": str(exc)}


@app.delete("/api/remotes/{name}", dependencies=[Depends(require_auth)])
async def delete_remote(name: str) -> dict[str, Any]:
    clean_name = _validate_remote_name(name)
    remotes = {r["name"] for r in _list_rclone_remotes()}
    if clean_name not in remotes:
        raise HTTPException(status_code=404, detail=f"Account '{clean_name}' not found")
    # Unmount any active FUSE mounts tied to this remote before deleting config
    for mid, m in list(ACTIVE_MOUNTS.items()):
        if m.get("remote") == clean_name:
            try:
                await api_stop_mount(mid)
            except Exception:
                pass
    rc, _, err = await _run_rclone_cmd(["config", "delete", clean_name], timeout=15)
    if rc != 0:
        raise HTTPException(status_code=400, detail=_clean_rclone_err(err, 200))
    # Clean up any stored SFTP private key file for this remote
    kfile = DATA_DIR / "keys" / f"{clean_name}.pem"
    try:
        if kfile.exists():
            kfile.unlink(missing_ok=True)
    except Exception:
        pass
    return {"status": "ok", "remotes": _list_rclone_remotes()}


# ---------- Folder Browser ----------

@app.post("/api/browse", dependencies=[Depends(require_auth)])
async def browse_folders(req: BrowseRequest) -> dict[str, Any]:
    rem = (req.remote or "local").strip()
    if rem == "local":
        raw_path = (req.path or "").strip()
        if not raw_path or raw_path == "/":
            entries = [
                {"name": str(p), "path": str(p), "is_dir": True, "size": 0}
                for p in ALLOWED_LOCAL_ROOTS
                if p.exists()
            ]
            return {"status": "ok", "remote": "local", "path": "/", "parent": "/", "entries": entries}
        target = _is_allowed_local(raw_path)
        if not target.exists():
            raise HTTPException(status_code=404, detail=f"Path not found: {target}")
        entries = []
        try:
            for item in sorted(target.iterdir(), key=lambda x: (not x.is_dir(), x.name.lower())):
                if item.name.startswith(".") and item.name not in (".obsidian",):
                    continue
                is_dir = item.is_dir()
                if not is_dir and not req.include_files:
                    continue
                size = 0
                if not is_dir:
                    try:
                        size = item.stat().st_size
                    except Exception:
                        size = 0
                entries.append({"name": item.name, "path": str(item), "is_dir": is_dir, "size": size})
        except PermissionError:
            raise HTTPException(status_code=403, detail=f"Permission denied: {target}")

        parent = "/"
        if IS_WINDOWS:
            parent = str(target.parent) if target.parent != target else "/"
        else:
            for root in ALLOWED_LOCAL_ROOTS:
                try:
                    r_root = root.resolve()
                    if r_root in target.parents:
                        parent = str(target.parent)
                        break
                except Exception:
                    continue
        return {"status": "ok", "remote": "local", "path": str(target), "parent": parent, "entries": entries[:300]}

    # Cloud / Remote browse via rclone lsjson
    remotes = {r["name"] for r in _list_rclone_remotes()}
    if rem not in remotes:
        raise HTTPException(status_code=404, detail=f"Account '{rem}' not found")
    clean_p = (req.path or "").strip().strip("/")
    spec = f"{rem}:{clean_p}"
    args = ["lsjson", spec, "--fast-list"]
    if not req.include_files:
        args.append("--dirs-only")
    rc, out, err = await _run_rclone_cmd(args, timeout=25)
    if rc != 0:
        raise HTTPException(status_code=400, detail=f"Cannot browse {spec}: {(err or out)[:280]}")
    try:
        raw_items = json.loads(out or "[]")
    except Exception:
        raw_items = []
    entries = []
    for it in sorted(raw_items, key=lambda x: (not x.get("IsDir", False), str(x.get("Name", "")).lower())):
        nm = str(it.get("Name", ""))
        full = f"{clean_p}/{nm}" if clean_p else nm
        entries.append({
            "name": nm,
            "path": full,
            "is_dir": bool(it.get("IsDir", False)),
            "size": int(it.get("Size", 0) or 0),
        })
    parent = "/".join(clean_p.split("/")[:-1]) if "/" in clean_p else ""
    return {"status": "ok", "remote": rem, "path": clean_p, "parent": parent, "entries": entries[:300]}


@app.post("/api/mkdir", dependencies=[Depends(require_auth)])
async def create_folder(req: MkdirRequest) -> dict[str, Any]:
    if req.remote == "local":
        target = _is_allowed_local(req.path)
        target.mkdir(parents=True, exist_ok=True)
        return {"status": "ok", "path": str(target)}
    spec = _build_spec(req.remote, req.path)
    rc, _, err = await _run_rclone_cmd(["mkdir", spec], timeout=20)
    if rc != 0:
        raise HTTPException(status_code=400, detail=err[:240])
    return {"status": "ok", "path": req.path}


@app.get("/api/download", dependencies=[Depends(require_auth)])
async def download_single_file(remote: str, path: str):
    """1-click single-file download / restore from Local or any connected Cloud/Remote."""
    rem = (remote or "local").strip()
    if rem == "local":
        target = _is_allowed_local(path)
        if not target.exists() or not target.is_file():
            raise HTTPException(status_code=404, detail="File not found")
        return FileResponse(path=str(target), filename=target.name)

    spec = _build_spec(rem, path)
    # Verify remote file exists and is not a directory before returning 200 StreamingResponse
    st_rc, st_out, st_err = await _run_rclone_cmd(["lsjson", "--stat", spec], timeout=20)
    if st_rc != 0:
        raise HTTPException(status_code=404, detail=f"File not found on {rem}: {_clean_rclone_err(st_err, 200)}")
    try:
        st_info = json.loads(st_out or "{}")
        if st_info.get("IsDir"):
            raise HTTPException(status_code=400, detail="Cannot download a folder — select a file")
    except HTTPException:
        raise
    except Exception:
        pass
    raw_fname = os.path.basename(path.strip().rstrip("/")) or "download.bin"
    fname = re.sub(r'[\r\n"\\]+', "_", raw_fname)

    async def _stream_rclone_cat():
        proc = await asyncio.create_subprocess_exec(
            RCLONE_BIN, "cat", spec,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
            env=_rclone_env(),
        )
        assert proc.stdout is not None
        try:
            while True:
                chunk = await proc.stdout.read(65536)
                if not chunk:
                    break
                yield chunk
        finally:
            if proc.returncode is None:
                proc.kill()
            await proc.wait()

    headers = {"Content-Disposition": f'attachment; filename="{fname}"'}
    return StreamingResponse(_stream_rclone_cat(), media_type="application/octet-stream", headers=headers)


# ---------- Dual-Pane Compare & Run ----------

async def _list_remote_dest_files(dst_spec: str) -> set[str]:
    try:
        rc, out, _ = await _run_rclone_cmd(["lsf", "-R", "--files-only", dst_spec], timeout=35)
        if rc != 0:
            return set()
        return {line.strip().lstrip("/") for line in out.splitlines() if line.strip()}
    except Exception:
        return set()


async def _compare_single_pair(
    source_remote: str,
    source_path: str,
    dest_remote: str,
    dest_path: str,
    mode: str,
    excludes: str = "",
    bwlimit: str = "",
    checksum: bool = False,
    includes: str = "",
    min_size: str = "",
    max_size: str = "",
    max_age: str = "",
    transfers: int = 4,
) -> dict[str, Any]:
    src = _build_spec(source_remote, source_path)
    dst = _build_spec(dest_remote, dest_path)
    if source_remote == "local":
        sp = Path(source_path)
        if not sp.exists():
            return {
                "status": "error",
                "error": f"Source folder not found: {source_path}",
                "source_spec": src,
                "dest_spec": dst,
                "mode": mode,
                "total_changes": 0,
                "copy_count": 0,
                "update_count": 0,
                "delete_count": 0,
                "changes": [],
                "note": "",
            }
        if not sp.is_dir():
            return {
                "status": "error",
                "error": f"Source path is not a folder: {source_path}",
                "source_spec": src,
                "dest_spec": dst,
                "mode": mode,
                "total_changes": 0,
                "copy_count": 0,
                "update_count": 0,
                "delete_count": 0,
                "changes": [],
                "note": "",
            }
    dry_mode = "copy" if mode == "twoway" else mode
    args = _build_sync_args(
        src, dst, dry_mode, excludes, bwlimit, dry_run=True, checksum=checksum,
        includes=includes, min_size=min_size, max_size=max_size, max_age=max_age, transfers=transfers,
    )
    rc, out, err = await _run_rclone_cmd(args, timeout=90)
    changes: list[dict[str, Any]] = []
    err_msgs: list[str] = []
    for line in (out + "\n" + err).splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            ev = json.loads(line)
            msg = str(ev.get("msg", ""))
            obj = str(ev.get("object", ""))
            lvl = str(ev.get("level", "")).lower()
            if obj and ("Skipped copy" in msg or "Skipped update" in msg or "Skipped delete" in msg):
                action = "DELETE" if "delete" in msg.lower() else ("UPDATE" if "update" in msg.lower() else "COPY")
                changes.append({"action": action, "file": obj, "detail": msg})
            elif lvl == "error" and msg:
                err_msgs.append(f"{obj + ': ' if obj else ''}{msg}")
        except Exception:
            if rc != 0 and ("error" in line.lower() or "failed" in line.lower() or "not found" in line.lower()):
                err_msgs.append(line[:220])
            continue

    if rc != 0:
        err_detail = err_msgs[0] if err_msgs else (err.strip().splitlines()[-1][:220] if err.strip() else f"Compare failed (exit {rc})")
        return {
            "status": "error",
            "error": err_detail,
            "source_spec": src,
            "dest_spec": dst,
            "mode": mode,
            "total_changes": 0,
            "copy_count": 0,
            "update_count": 0,
            "delete_count": 0,
            "changes": [],
            "note": "",
        }

    # rclone --dry-run logs "Skipped copy" even when overwriting an existing destination file.
    # Accurately reclassify existing destination files as UPDATE so Compare matches real sync behavior.
    copy_candidates = [c for c in changes if c["action"] == "COPY"]
    if copy_candidates:
        if dest_remote == "local" and dest_path:
            dst_base = Path(dest_path)
            for c in copy_candidates:
                rel_clean = c["file"].lstrip("/\\")
                try:
                    if (dst_base / rel_clean).exists():
                        c["action"] = "UPDATE"
                except Exception:
                    pass
        elif len(copy_candidates) <= 500:
            remote_existing = await _list_remote_dest_files(dst)
            if remote_existing:
                for c in copy_candidates:
                    if c["file"].lstrip("/") in remote_existing:
                        c["action"] = "UPDATE"

    return {
        "status": "ok",
        "error": "",
        "source_spec": src,
        "dest_spec": dst,
        "mode": mode,
        "total_changes": len(changes),
        "copy_count": sum(1 for c in changes if c["action"] == "COPY"),
        "update_count": sum(1 for c in changes if c["action"] == "UPDATE"),
        "delete_count": sum(1 for c in changes if c["action"] == "DELETE"),
        "changes": changes,
        "note": "In Two-Way mode, preview shows Left -> Right changes; real run syncs both directions." if mode == "twoway" else "",
    }


@app.post("/api/compare", dependencies=[Depends(require_auth)])
async def compare_pair(req: SyncPairRequest) -> dict[str, Any]:
    res = await _compare_single_pair(
        req.source_remote,
        req.source_path,
        req.dest_remote,
        req.dest_path,
        req.mode,
        excludes=req.excludes,
        bwlimit=req.bwlimit,
        checksum=req.checksum,
        includes=req.includes,
        min_size=req.min_size,
        max_size=req.max_size,
        max_age=req.max_age,
        transfers=req.transfers,
    )
    if res.get("status") == "error":
        raise HTTPException(status_code=400, detail=res.get("error") or "Compare failed")
    res["changes"] = res["changes"][:300]
    return res


@app.post("/api/compare/batch", dependencies=[Depends(require_auth)])
async def compare_batch(req: BatchRunRequest) -> dict[str, Any]:
    sem = asyncio.Semaphore(6)

    async def _run_one(idx: int, it: BatchPairItem) -> dict[str, Any]:
        async with sem:
            r = await _compare_single_pair(
                it.source_remote,
                it.source_path,
                it.dest_remote,
                it.dest_path,
                it.mode,
                excludes=req.excludes,
                bwlimit=req.bwlimit,
                checksum=req.checksum,
                includes=req.includes,
                min_size=req.min_size,
                max_size=req.max_size,
                max_age=req.max_age,
                transfers=req.transfers,
            )
            main_folder = (it.source_path or it.source_remote).rstrip("/\\").split("/")[-1].split("\\")[-1] or it.source_remote
            for c in r["changes"]:
                c["batch_index"] = idx
                c["main_folder"] = main_folder
                c["source_spec"] = r["source_spec"]
                c["dest_spec"] = r["dest_spec"]
                c["mode"] = it.mode
            return {
                "batch_index": idx,
                "main_folder": main_folder,
                **r,
            }

    results = await asyncio.gather(*(_run_one(i, it) for i, it in enumerate(req.items, 1)))
    all_changes: list[dict[str, Any]] = []
    pair_summaries: list[dict[str, Any]] = []
    errors: list[dict[str, Any]] = []
    for r in results:
        all_changes.extend(r["changes"])
        if r.get("status") == "error":
            errors.append({
                "batch_index": r["batch_index"],
                "main_folder": r["main_folder"],
                "source_spec": r["source_spec"],
                "error": r.get("error") or "Compare failed",
            })
        pair_summaries.append({
            "batch_index": r["batch_index"],
            "main_folder": r["main_folder"],
            "source_spec": r["source_spec"],
            "dest_spec": r["dest_spec"],
            "mode": r["mode"],
            "status": r.get("status", "ok"),
            "error": r.get("error", ""),
            "total_changes": r["total_changes"],
            "copy_count": r["copy_count"],
            "update_count": r["update_count"],
            "delete_count": r["delete_count"],
        })

    has_twoway = any(it.mode == "twoway" for it in req.items)
    total_changes = len(all_changes)
    return {
        "status": "error" if errors else "ok",
        "is_batch": True,
        "batch_name": req.batch_name.strip() or f"Batch Compare ({len(req.items)} folders)",
        "total_pairs": len(results),
        "pairs_with_changes": sum(1 for p in pair_summaries if p["total_changes"] > 0),
        "error_pairs": len(errors),
        "errors": errors,
        "total_changes": total_changes,
        "copy_count": sum(p["copy_count"] for p in pair_summaries),
        "update_count": sum(p["update_count"] for p in pair_summaries),
        "delete_count": sum(p["delete_count"] for p in pair_summaries),
        "pair_summaries": pair_summaries,
        "changes": all_changes[:500],
        "truncated": max(0, total_changes - 500),
        "note": "In Two-Way mode, preview shows Left -> Right changes; real run syncs both directions." if has_twoway else "",
    }


def _resolve_profile_id_by_name(profile_id: str | None, name: str) -> str | None:
    if profile_id:
        return profile_id
    clean = (name or "").strip()
    if not clean or clean in ("Quick Sync", "Multi-Folder Batch", "Multi-Folder Batch Backup"):
        return None
    try:
        with _db() as conn:
            row = conn.execute(
                "SELECT id FROM sync_profiles WHERE name = ? ORDER BY created_at DESC LIMIT 1",
                (clean,),
            ).fetchone()
            return row["id"] if row else None
    except Exception:
        return None


@app.post("/api/jobs/run", dependencies=[Depends(require_auth)])
async def run_sync(req: SyncPairRequest) -> dict[str, Any]:
    src = _build_spec(req.source_remote, req.source_path)
    dst = _build_spec(req.dest_remote, req.dest_path)
    resolved_pid = _resolve_profile_id_by_name(req.profile_id, req.profile_name)
    job = _start_sync_task(
        resolved_pid,
        req.profile_name,
        src,
        dst,
        req.mode,
        req.excludes,
        req.bwlimit,
        source_remote=req.source_remote,
        source_path=req.source_path,
        dest_remote=req.dest_remote,
        dest_path=req.dest_path,
        keep_versions=req.keep_versions,
        checksum=req.checksum,
        includes=req.includes,
        min_size=req.min_size,
        max_size=req.max_size,
        max_age=req.max_age,
        transfers=req.transfers,
        retention_days=req.retention_days,
        pre_cmd=req.pre_cmd,
        post_cmd=req.post_cmd,
    )
    return {"status": "started", "job": job}


@app.post("/api/jobs/batch", dependencies=[Depends(require_auth)])
async def run_batch_sync(req: BatchRunRequest) -> dict[str, Any]:
    resolved_items = []
    for it in req.items:
        src = _build_spec(it.source_remote, it.source_path)
        dst = _build_spec(it.dest_remote, it.dest_path)
        resolved_items.append({
            "source_remote": it.source_remote,
            "source_path": it.source_path,
            "dest_remote": it.dest_remote,
            "dest_path": it.dest_path,
            "source_spec": src,
            "dest_spec": dst,
            "mode": it.mode,
        })
    bname = req.batch_name.strip() or "Multi-Folder Batch"
    resolved_pid = _resolve_profile_id_by_name(req.profile_id, bname)
    job = _start_batch_sync_task(
        profile_id=resolved_pid,
        profile_name=bname,
        raw_items=resolved_items,
        excludes=req.excludes,
        bwlimit=req.bwlimit,
        keep_versions=req.keep_versions,
        checksum=req.checksum,
        includes=req.includes,
        min_size=req.min_size,
        max_size=req.max_size,
        max_age=req.max_age,
        transfers=req.transfers,
        retention_days=req.retention_days,
        pre_cmd=req.pre_cmd,
        post_cmd=req.post_cmd,
    )
    return {"status": "started", "job": job}


@app.get("/api/jobs/active", dependencies=[Depends(require_auth)])
async def get_active_jobs() -> dict[str, Any]:
    jobs = [
        {k: v for k, v in j.items() if k != "proc" and not k.startswith("_")}
        for j in sorted(ACTIVE_JOBS.values(), key=lambda x: x["started_at"], reverse=True)[:10]
    ]
    return {"status": "ok", "jobs": jobs}


@app.post("/api/jobs/{job_id}/stop", dependencies=[Depends(require_auth)])
async def stop_job(job_id: str) -> dict[str, Any]:
    job = ACTIVE_JOBS.get(job_id)
    if not job:
        raise HTTPException(status_code=404, detail="Job not found")
    job["cancelled"] = True
    proc = job.get("proc")
    if proc and proc.returncode is None:
        try:
            proc.terminate()
        except Exception:
            pass
    return {"status": "cancelling", "job_id": job_id}


@app.get("/api/history", dependencies=[Depends(require_auth)])
async def get_history() -> dict[str, Any]:
    with _db() as conn:
        rows = conn.execute("SELECT * FROM run_history ORDER BY started_at DESC LIMIT 40").fetchall()
    return {"status": "ok", "history": [dict(r) for r in rows]}


@app.get("/api/history/{job_id}", dependencies=[Depends(require_auth)])
async def get_history_item(job_id: str) -> dict[str, Any]:
    with _db() as conn:
        row = conn.execute("SELECT * FROM run_history WHERE id = ?", (job_id,)).fetchone()
    if not row:
        raise HTTPException(status_code=404, detail="Run log not found")
    return {"status": "ok", "item": dict(row)}


# ---------- Saved Sync Profiles ----------

@app.get("/api/profiles", dependencies=[Depends(require_auth)])
async def list_profiles() -> dict[str, Any]:
    with _db() as conn:
        rows = conn.execute("SELECT * FROM sync_profiles ORDER BY created_at DESC").fetchall()
    return {"status": "ok", "profiles": [dict(r) for r in rows]}


def _safe_filename_slug(name: str, fallback: str = "csi-task") -> str:
    slug = re.sub(r"[^A-Za-z0-9._-]+", "_", (name or "").strip()).strip("._-")
    return (slug[:64] or fallback)


def _profile_row_to_csisync(row: dict[str, Any]) -> dict[str, Any]:
    batch_items: list[dict[str, Any]] = []
    raw_bjson = row.get("batch_items_json") or ""
    if raw_bjson:
        try:
            parsed = json.loads(raw_bjson)
            if isinstance(parsed, list):
                batch_items = parsed
        except Exception:
            batch_items = []
    elif isinstance(row.get("batch_items"), list):
        batch_items = row["batch_items"]
    return {
        "format": "csi-cloudsync-task",
        "version": APP_VERSION,
        "exported_at": _utc_now(),
        "task": {
            "id": str(row.get("id", "")),
            "name": str(row.get("name", "Untitled Task")),
            "source_remote": str(row.get("source_remote", "local")),
            "source_path": str(row.get("source_path", "/")),
            "dest_remote": str(row.get("dest_remote", "local")),
            "dest_path": str(row.get("dest_path", "/")),
            "mode": str(row.get("mode", "copy")),
            "excludes": str(row.get("excludes", "")),
            "includes": str(row.get("includes", "")),
            "min_size": str(row.get("min_size", "")),
            "max_size": str(row.get("max_size", "")),
            "max_age": str(row.get("max_age", "")),
            "transfers": int(row.get("transfers", 4) or 4),
            "bwlimit": str(row.get("bwlimit", "")),
            "schedule": str(row.get("schedule", "manual")),
            "enabled": bool(row.get("enabled", 1)),
            "keep_versions": bool(row.get("keep_versions", 0)),
            "retention_days": int(row.get("retention_days", 0) or 0),
            "checksum": bool(row.get("checksum", 0)),
            "batch_items": batch_items,
            "pre_cmd": str(row.get("pre_cmd", "")),
            "post_cmd": str(row.get("post_cmd", "")),
        },
    }


@app.get("/api/profiles/export", dependencies=[Depends(require_auth)])
async def export_profiles() -> dict[str, Any]:
    with _db() as conn:
        rows = [dict(r) for r in conn.execute("SELECT * FROM sync_profiles ORDER BY created_at DESC").fetchall()]
    return {"exported_at": _utc_now(), "version": APP_VERSION, "profiles": rows}


@app.get("/api/profiles/{pid}/csisync", dependencies=[Depends(require_auth)])
async def export_single_csisync(pid: str) -> Response:
    with _db() as conn:
        r = conn.execute("SELECT * FROM sync_profiles WHERE id = ?", (pid,)).fetchone()
    if not r:
        raise HTTPException(status_code=404, detail="Profile not found")
    row = dict(r)
    doc = _profile_row_to_csisync(row)
    fname = f"{_safe_filename_slug(row.get('name', pid))}.csisync"
    return Response(
        content=json.dumps(doc, indent=2) + "\n",
        media_type="application/json",
        headers={"Content-Disposition": f'attachment; filename="{fname}"'},
    )


@app.get("/api/profiles/{pid}/launcher", dependencies=[Depends(require_auth)])
async def export_profile_launcher(pid: str, os_type: str = "auto") -> Response:
    if not re.match(r"^[A-Za-z0-9_-]{2,64}$", pid):
        raise HTTPException(status_code=400, detail="Invalid profile ID")
    with _db() as conn:
        r = conn.execute("SELECT * FROM sync_profiles WHERE id = ?", (pid,)).fetchone()
    if not r:
        raise HTTPException(status_code=404, detail="Profile not found")
    row = dict(r)
    safe_name = re.sub(r"[\r\n\"`$;&|<>]+", " ", str(row.get("name", pid))).strip() or pid
    slug = _safe_filename_slug(safe_name, pid)
    target = (os_type or "auto").lower().strip()
    if target not in ("linux", "windows", "macos"):
        target = "windows" if IS_WINDOWS else ("macos" if IS_MACOS else "linux")

    if target == "windows":
        script = (
            "@echo off\r\n"
            "REM CSI CloudSync 1-Click Batch Runner (Windows)\r\n"
            f"REM Task: {safe_name} ({pid})\r\n"
            "setlocal\r\n"
            "if exist \"%~dp0Run-Task.bat\" (\r\n"
            f"    call \"%~dp0Run-Task.bat\" --run-job {pid}\r\n"
            "    exit /b %ERRORLEVEL%\r\n"
            ")\r\n"
            "if exist \"C:\\CSI-CloudSync\\Run-Task.bat\" (\r\n"
            f"    call \"C:\\CSI-CloudSync\\Run-Task.bat\" --run-job {pid}\r\n"
            "    exit /b %ERRORLEVEL%\r\n"
            ")\r\n"
            "set \"PORT=8091\"\r\n"
            f"echo Triggering CSI CloudSync job {pid} via http://127.0.0.1:%PORT% ...\r\n"
            f"curl -fsS -X POST \"http://127.0.0.1:%PORT%/api/profiles/{pid}/run\"\r\n"
            "echo.\r\n"
        )
        fname = f"{slug}.bat"
    elif target == "macos":
        script = (
            "#!/usr/bin/env bash\n"
            "# CSI CloudSync 1-Click Batch Runner (macOS)\n"
            f"# Task: {safe_name} ({pid})\n"
            "set -euo pipefail\n"
            "for APP_BIN in \\\n"
            "  \"/Applications/CSI CloudSync.app/Contents/MacOS/CSI-CloudSync\" \\\n"
            "  \"$HOME/Applications/CSI CloudSync.app/Contents/MacOS/CSI-CloudSync\"; do\n"
            "  if [ -x \"$APP_BIN\" ]; then\n"
            f"    exec \"$APP_BIN\" --run-job \"{pid}\"\n"
            "  fi\n"
            "done\n"
            "PORT=\"${CLOUDSYNC_PORT:-8091}\"\n"
            f"echo \"Triggering CSI CloudSync job {pid} via http://127.0.0.1:${{PORT}} ...\"\n"
            f"curl -fsS -X POST \"http://127.0.0.1:${{PORT}}/api/profiles/{pid}/run\"\n"
            "echo \"\"\n"
        )
        fname = f"{slug}.command"
    else:
        script = (
            "#!/usr/bin/env bash\n"
            "# CSI CloudSync 1-Click Batch Runner (Linux)\n"
            f"# Task: {safe_name} ({pid})\n"
            "set -euo pipefail\n"
            "if command -v csi-cloudsync >/dev/null 2>&1; then\n"
            f"  exec csi-cloudsync --run-job \"{pid}\"\n"
            "fi\n"
            "PORT=\"${CLOUDSYNC_PORT:-8091}\"\n"
            f"echo \"Triggering CSI CloudSync job {pid} via http://127.0.0.1:${{PORT}} ...\"\n"
            f"curl -fsS -X POST \"http://127.0.0.1:${{PORT}}/api/profiles/{pid}/run\"\n"
            "echo \"\"\n"
        )
        fname = f"{slug}.sh"

    return Response(
        content=script,
        media_type="text/plain; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="{fname}"'},
    )


@app.post("/api/profiles/import", dependencies=[Depends(require_auth)])
async def import_profiles(payload: dict[str, Any]) -> dict[str, Any]:
    if isinstance(payload.get("profiles"), list):
        items = payload["profiles"]
    elif isinstance(payload.get("task"), dict):
        items = [payload["task"]]
    elif payload.get("name") and (payload.get("source_path") is not None or isinstance(payload.get("batch_items"), list)):
        items = [payload]
    else:
        raise HTTPException(status_code=400, detail="Expected .csisync task file or JSON with 'profiles' list")
    imported = 0
    last_pid: str | None = None
    now = _utc_now()
    with _db() as conn:
        for p in items:
            if not isinstance(p, dict) or not p.get("name"):
                continue
            pid = str(p.get("id") or f"prof_{uuid.uuid4().hex[:8]}")
            bjson = p.get("batch_items_json", "")
            if not bjson and isinstance(p.get("batch_items"), list):
                bjson = json.dumps(p["batch_items"])
            conn.execute(
                """
                INSERT INTO sync_profiles
                (id, name, source_remote, source_path, dest_remote, dest_path, mode, excludes, includes,
                 min_size, max_size, max_age, transfers, bwlimit, schedule, enabled, keep_versions,
                 retention_days, checksum, batch_items_json, pre_cmd, post_cmd, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(id) DO UPDATE SET
                    name=excluded.name, source_remote=excluded.source_remote, source_path=excluded.source_path,
                    dest_remote=excluded.dest_remote, dest_path=excluded.dest_path, mode=excluded.mode,
                    excludes=excluded.excludes, includes=excluded.includes, min_size=excluded.min_size,
                    max_size=excluded.max_size, max_age=excluded.max_age, transfers=excluded.transfers,
                    bwlimit=excluded.bwlimit, schedule=excluded.schedule, enabled=excluded.enabled,
                    keep_versions=excluded.keep_versions, retention_days=excluded.retention_days,
                    checksum=excluded.checksum, batch_items_json=excluded.batch_items_json,
                    pre_cmd=excluded.pre_cmd, post_cmd=excluded.post_cmd
                """,
                (
                    pid,
                    str(p.get("name", "Imported Job"))[:80],
                    str(p.get("source_remote", "local")),
                    str(p.get("source_path", "/")),
                    str(p.get("dest_remote", "local")),
                    str(p.get("dest_path", "/")),
                    str(p.get("mode", "copy")),
                    str(p.get("excludes", "")),
                    str(p.get("includes", "")),
                    str(p.get("min_size", "")),
                    str(p.get("max_size", "")),
                    str(p.get("max_age", "")),
                    int(p.get("transfers", 4) or 4),
                    str(p.get("bwlimit", "")),
                    str(p.get("schedule", "manual")),
                    1 if p.get("enabled", True) else 0,
                    1 if p.get("keep_versions", False) else 0,
                    int(p.get("retention_days", 0) or 0),
                    1 if p.get("checksum", False) else 0,
                    str(bjson or ""),
                    str(p.get("pre_cmd", "")),
                    str(p.get("post_cmd", "")),
                    now,
                ),
            )
            imported += 1
            last_pid = pid
        last_row = None
        if last_pid:
            r = conn.execute("SELECT * FROM sync_profiles WHERE id = ?", (last_pid,)).fetchone()
            if r:
                last_row = dict(r)
    return {"status": "ok", "imported": imported, "last_profile": last_row}


@app.post("/api/profiles", dependencies=[Depends(require_auth)])
async def save_profile(req: ProfileCreateRequest) -> dict[str, Any]:
    if req.batch_items:
        for it in req.batch_items:
            _build_spec(it.source_remote, it.source_path)
            _build_spec(it.dest_remote, it.dest_path)
        first = req.batch_items[0]
        src_rem, src_p, dst_rem, dst_p = first.source_remote, first.source_path, first.dest_remote, first.dest_path
        bjson = json.dumps([it.model_dump() for it in req.batch_items])
    else:
        _build_spec(req.source_remote, req.source_path)
        _build_spec(req.dest_remote, req.dest_path)
        src_rem, src_p, dst_rem, dst_p = req.source_remote, req.source_path, req.dest_remote, req.dest_path
        bjson = ""

    pid = req.id or f"prof_{uuid.uuid4().hex[:8]}"
    now = _utc_now()
    with _db() as conn:
        existing = conn.execute("SELECT id FROM sync_profiles WHERE id = ?", (pid,)).fetchone()
        if existing:
            conn.execute(
                """
                UPDATE sync_profiles
                SET name=?, source_remote=?, source_path=?, dest_remote=?, dest_path=?,
                    mode=?, excludes=?, includes=?, min_size=?, max_size=?, max_age=?, transfers=?,
                    bwlimit=?, schedule=?, enabled=?, keep_versions=?, retention_days=?, checksum=?,
                    batch_items_json=?, pre_cmd=?, post_cmd=?
                WHERE id=?
                """,
                (
                    req.name.strip(), src_rem, src_p, dst_rem, dst_p,
                    req.mode, req.excludes, req.includes, req.min_size, req.max_size, req.max_age, req.transfers,
                    req.bwlimit, req.schedule, 1 if req.enabled else 0,
                    1 if req.keep_versions else 0, req.retention_days, 1 if req.checksum else 0,
                    bjson, req.pre_cmd, req.post_cmd, pid,
                ),
            )
        else:
            conn.execute(
                """
                INSERT INTO sync_profiles
                (id, name, source_remote, source_path, dest_remote, dest_path, mode, excludes, includes,
                 min_size, max_size, max_age, transfers, bwlimit, schedule, enabled, keep_versions,
                 retention_days, checksum, batch_items_json, pre_cmd, post_cmd, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    pid, req.name.strip(), src_rem, src_p, dst_rem, dst_p,
                    req.mode, req.excludes, req.includes, req.min_size, req.max_size, req.max_age, req.transfers,
                    req.bwlimit, req.schedule, 1 if req.enabled else 0,
                    1 if req.keep_versions else 0, req.retention_days, 1 if req.checksum else 0,
                    bjson, req.pre_cmd, req.post_cmd, now,
                ),
            )
    return {"status": "ok", "id": pid}


@app.post("/api/profiles/{pid}/toggle", dependencies=[Depends(require_auth)])
async def toggle_profile(pid: str) -> dict[str, Any]:
    with _db() as conn:
        row = conn.execute("SELECT enabled FROM sync_profiles WHERE id = ?", (pid,)).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="Profile not found")
        new_val = 0 if int(row["enabled"]) else 1
        conn.execute("UPDATE sync_profiles SET enabled = ? WHERE id = ?", (new_val, pid))
    return {"status": "ok", "id": pid, "enabled": bool(new_val)}


@app.post("/api/profiles/{pid}/run", dependencies=[Depends(require_auth)])
async def run_profile(pid: str) -> dict[str, Any]:
    with _db() as conn:
        r = conn.execute("SELECT * FROM sync_profiles WHERE id = ?", (pid,)).fetchone()
    if not r:
        raise HTTPException(status_code=404, detail="Profile not found")
    job = _start_profile_row(dict(r))
    return {"status": "started", "job": job}


@app.delete("/api/profiles/{pid}", dependencies=[Depends(require_auth)])
async def delete_profile(pid: str) -> dict[str, Any]:
    with _db() as conn:
        conn.execute("DELETE FROM sync_profiles WHERE id = ?", (pid,))
    return {"status": "ok"}


# ---------- Notifications / Alerts ----------

@app.get("/api/alerts/config", dependencies=[Depends(require_auth)])
async def get_alerts_config() -> dict[str, Any]:
    return {
        "status": "ok",
        "enabled": _get_setting("alert_enabled", "0") == "1",
        "only_errors": _get_setting("alert_only_errors", "0") == "1",
        "telegram_token": _get_setting("alert_telegram_token", ""),
        "telegram_chat": _get_setting("alert_telegram_chat", ""),
        "webhook_url": _get_setting("alert_webhook_url", ""),
        "smtp_host": _get_setting("alert_smtp_host", ""),
        "smtp_port": _get_setting("alert_smtp_port", "587"),
        "smtp_user": _get_setting("alert_smtp_user", ""),
        "has_smtp_pass": bool(_get_setting("alert_smtp_pass", "")),
        "smtp_to": _get_setting("alert_smtp_to", ""),
    }


@app.post("/api/alerts/config", dependencies=[Depends(require_auth)])
async def save_alerts_config(req: AlertConfigRequest) -> dict[str, Any]:
    _set_setting("alert_enabled", "1" if req.enabled else "0")
    _set_setting("alert_only_errors", "1" if req.only_errors else "0")
    _set_setting("alert_telegram_token", req.telegram_token.strip())
    _set_setting("alert_telegram_chat", req.telegram_chat.strip())
    _set_setting("alert_webhook_url", req.webhook_url.strip())
    _set_setting("alert_smtp_host", req.smtp_host.strip())
    _set_setting("alert_smtp_port", req.smtp_port.strip() or "587")
    _set_setting("alert_smtp_user", req.smtp_user.strip())
    if req.smtp_pass != "__UNCHANGED__":
        _set_setting("alert_smtp_pass", req.smtp_pass)
    _set_setting("alert_smtp_to", req.smtp_to.strip())
    return {"status": "ok"}


@app.post("/api/alerts/test", dependencies=[Depends(require_auth)])
async def test_alerts() -> dict[str, Any]:
    res = await _send_backup_alert("Test Notification", "success", "CSI CloudSync alerts are working!", force=True)
    return {"status": "ok", **res}


# ---------- Live OS Image Backup (External UrBackup Server HTTP API Bridge) ----------

class UrBackupConfigRequest(BaseModel):
    url: str = "http://127.0.0.1:55414"
    username: str = ""
    password: str = ""
    backup_dir: str = ""


class UrBackupAddClientRequest(BaseModel):
    client_name: str = Field(..., min_length=2, max_length=64)


class UrBackupTriggerRequest(BaseModel):
    client_id: int
    backup_type: str = Field(..., pattern="^(full_image|incr_image|full_file|incr_file)$")


def _urbackup_settings() -> dict[str, str]:
    default_dir = ""
    for cand in (Path("/mnt"), Path("/media"), Path.home()):
        if cand.exists():
            try:
                for ch in cand.iterdir():
                    if (ch / "urbackup").is_dir():
                        default_dir = str(ch / "urbackup")
                        break
            except Exception:
                pass
        if default_dir:
            break
    return {
        "url": _get_setting("urbackup_url", os.getenv("URBACKUP_URL", "http://127.0.0.1:55414")).rstrip("/"),
        "username": _get_setting("urbackup_user", os.getenv("URBACKUP_USER", "")),
        "password": _get_setting("urbackup_pass", os.getenv("URBACKUP_PASS", "")),
        "backup_dir": _get_setting("urbackup_backup_dir", default_dir),
    }


async def _urbackup_login(client: httpx.AsyncClient, base_url: str, username: str, password: str) -> str:
    # 1. Try anonymous login when username is empty
    if not username:
        r = await client.post(f"{base_url}/x?a=login", data={"username": "", "password": ""})
        r.raise_for_status()
        d = r.json()
        if d.get("success") and d.get("session"):
            return str(d["session"])
        raise RuntimeError("UrBackup server requires admin username & password.")

    # 2. Salted PBKDF2/MD5 auth per UrBackup HTTP API specification
    r_salt = await client.post(f"{base_url}/x?a=salt", data={"username": username})
    r_salt.raise_for_status()
    sdata = r_salt.json()
    ses = str(sdata.get("ses", ""))
    salt = str(sdata.get("salt", ""))
    rnd = str(sdata.get("rnd", ""))
    pbkdf2_rounds = int(sdata.get("pbkdf2_rounds", 0) or 0)
    if not ses or not salt:
        raise RuntimeError("Invalid UrBackup username or server did not return salt.")

    pw_md5 = hashlib.md5((salt + password).encode("utf-8")).digest()
    if pbkdf2_rounds > 0:
        pw_hash = hashlib.pbkdf2_hmac("sha256", pw_md5, salt.encode("utf-8"), pbkdf2_rounds).hex()
    else:
        pw_hash = pw_md5.hex()
    final_pw = hashlib.md5((rnd + pw_hash).encode("utf-8")).hexdigest()

    r_login = await client.post(
        f"{base_url}/x?a=login",
        data={"username": username, "password": final_pw, "ses": ses},
    )
    r_login.raise_for_status()
    ldata = r_login.json()
    if not ldata.get("success"):
        raise RuntimeError("UrBackup login failed — check username and password.")
    return str(ldata.get("session") or ses)


@app.get("/api/urbackup/config", dependencies=[Depends(require_auth)])
async def get_urbackup_config() -> dict[str, Any]:
    cfg = _urbackup_settings()
    return {
        "status": "ok",
        "url": cfg["url"],
        "username": cfg["username"],
        "has_password": bool(cfg["password"]),
        "backup_dir": cfg["backup_dir"],
    }


@app.post("/api/urbackup/config", dependencies=[Depends(require_auth)])
async def save_urbackup_config(req: UrBackupConfigRequest) -> dict[str, Any]:
    url = req.url.strip().rstrip("/")
    if not url.startswith(("http://", "https://")):
        raise HTTPException(status_code=400, detail="UrBackup URL must start with http:// or https://")
    _set_setting("urbackup_url", url)
    _set_setting("urbackup_user", req.username.strip())
    if req.password != "__UNCHANGED__":
        _set_setting("urbackup_pass", req.password)
    _set_setting("urbackup_backup_dir", req.backup_dir.strip())
    return await get_urbackup_status()


@app.get("/api/urbackup/status", dependencies=[Depends(require_auth)])
async def get_urbackup_status() -> dict[str, Any]:
    cfg = _urbackup_settings()
    base_url = cfg["url"]
    try:
        async with httpx.AsyncClient(timeout=8.0) as client:
            ses = await _urbackup_login(client, base_url, cfg["username"], cfg["password"])
            st_r = await client.post(f"{base_url}/x?a=status", data={"ses": ses})
            st_r.raise_for_status()
            st_data = st_r.json()
            pr_r = await client.post(f"{base_url}/x?a=progress", data={"ses": ses})
            pr_data = pr_r.json() if pr_r.status_code == 200 else {}
        clients = []
        for c in st_data.get("status", []):
            clients.append({
                "id": c.get("id"),
                "name": c.get("name"),
                "ip": c.get("ip", ""),
                "online": bool(c.get("online", False)),
                "lastbackup": c.get("lastbackup", 0),
                "lastbackup_image": c.get("lastbackup_image", 0),
                "file_ok": bool(c.get("file_ok", False)),
                "image_ok": bool(c.get("image_ok", False)),
                "client_version": c.get("client_version_string", ""),
                "os_version": c.get("os_simple", c.get("os_version_string", "")),
            })
        return {
            "status": "connected",
            "url": base_url,
            "server_version": st_data.get("curr_version_str", ""),
            "backup_dir": cfg["backup_dir"],
            "clients": clients,
            "progress": pr_data.get("progress", []),
            "last_activities": pr_data.get("lastacts", [])[:10],
        }
    except Exception as exc:
        return {
            "status": "offline",
            "url": base_url,
            "backup_dir": cfg["backup_dir"],
            "error": str(exc),
            "clients": [],
            "progress": [],
        }


@app.post("/api/urbackup/clients/add", dependencies=[Depends(require_auth)])
async def urbackup_add_client(req: UrBackupAddClientRequest) -> dict[str, Any]:
    cname = req.client_name.strip()
    if not re.match(r"^[A-Za-z0-9][A-Za-z0-9._-]{1,63}$", cname):
        raise HTTPException(status_code=400, detail="Client name must use letters, numbers, dot, _, -")
    cfg = _urbackup_settings()
    base_url = cfg["url"]
    try:
        async with httpx.AsyncClient(timeout=12.0) as client:
            ses = await _urbackup_login(client, base_url, cfg["username"], cfg["password"])
            r = await client.post(f"{base_url}/x?a=add_client", data={"ses": ses, "clientname": cname})
            r.raise_for_status()
            data = r.json()
        cid = data.get("new_clientid") or data.get("clientid")
        return {
            "status": "ok",
            "client_name": cname,
            "client_id": cid,
            "windows_download_url": f"{base_url}/x?a=download_client&lang=en&clientid={cid}&os=windows" if cid else base_url,
            "linux_download_url": f"{base_url}/x?a=download_client&lang=en&clientid={cid}&os=linux" if cid else base_url,
            "raw": data,
        }
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@app.post("/api/urbackup/backup", dependencies=[Depends(require_auth)])
async def urbackup_trigger_backup(req: UrBackupTriggerRequest) -> dict[str, Any]:
    cfg = _urbackup_settings()
    base_url = cfg["url"]
    try:
        async with httpx.AsyncClient(timeout=12.0) as client:
            ses = await _urbackup_login(client, base_url, cfg["username"], cfg["password"])
            r = await client.post(
                f"{base_url}/x?a=start_backup",
                data={"ses": ses, "start_client": str(req.client_id), "start_type": req.backup_type},
            )
            r.raise_for_status()
            data = r.json()
        return {"status": "ok", "result": data}
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc))


# ---------- Native System, Disk & Partition Backup Engine (Hasleo / Rescuezilla Style) ----------

_SYS_BACKUP_JOBS: dict[str, dict[str, Any]] = {}
_SYS_BACKUP_PROCS: dict[str, list[asyncio.subprocess.Process]] = {}

EFI_GPT_GUID = "c12a7328-f81f-11d2-ba4b-00a0c93ec93b"


class SystemBackupStartRequest(BaseModel):
    mode: str = Field("system", pattern="^(system|disk|partition)$")
    disk_path: str = Field(..., min_length=1, max_length=128)
    partitions: list[str] = Field(default_factory=list)
    dest_dir: str = Field(..., min_length=1, max_length=512)
    backup_name: str = ""
    engine: str = Field("smart", pattern="^(smart|raw)$")
    compression: str = Field("zstd", pattern="^(zstd|gzip|none)$")
    backup_type: str = Field("full", pattern="^(full|incremental)$")
    encrypt_password: str = ""
    keep_last: int = Field(0, ge=0, le=100)
    chain_key: str = ""
    schedule_id: str = ""
    include_swap: bool = False
    verify_checksum: bool = True


class SystemBackupScheduleRequest(BaseModel):
    name: str = Field(..., min_length=1, max_length=100)
    mode: str = Field("system", pattern="^(system|disk|partition)$")
    disk_path: str = Field(..., min_length=1, max_length=128)
    partitions: list[str] = Field(default_factory=list)
    dest_dir: str = Field(..., min_length=1, max_length=512)
    engine: str = Field("smart", pattern="^(smart|raw)$")
    compression: str = Field("zstd", pattern="^(zstd|gzip|none)$")
    backup_type: str = Field("incremental", pattern="^(full|incremental)$")
    encrypt_password: str = ""
    schedule: str = Field("daily", pattern="^(every_6h|every_12h|daily|weekly|monthly)$")
    run_time: str = Field("02:00", pattern=r"^\d{2}:\d{2}$")
    run_dow: int = Field(6, ge=0, le=6)
    run_dom: int = Field(1, ge=1, le=28)
    keep_last: int = Field(5, ge=0, le=100)
    include_swap: bool = False
    verify_checksum: bool = True


CSIE_MAGIC = b"CSIE1"
CSIE_CHUNK_SIZE = 4 * 1024 * 1024  # 4 MiB streaming AES-256-GCM chunks

DECRYPT_PY_SCRIPT = r'''#!/usr/bin/env python3
"""
CSI CloudSync AES-256-GCM Streaming Image Decryptor (CSIE1 Format).
Usage:
  python3 decrypt.py <file.enc> [output_file]   # omit output_file to stream to stdout
  CSI_BACKUP_PASSWORD="secret" python3 decrypt.py sdc3_root.btrfs.zst.enc | zstdcat | sudo btrfs receive /mnt/restore_root/
"""
import getpass
import hashlib
import os
import struct
import sys
from cryptography.hazmat.primitives.ciphers.aead import AESGCM


def decrypt_stream(in_path: str, password: str, out_fh) -> None:
    with open(in_path, "rb") as fin:
        magic = fin.read(5)
        if magic != b"CSIE1":
            raise SystemExit(f"Invalid header in {in_path}: expected CSIE1")
        salt = fin.read(16)
        (chunk_size,) = struct.unpack(">I", fin.read(4))
        key = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, 200_000, dklen=32)
        aesgcm = AESGCM(key)
        idx = 0
        while True:
            hdr = fin.read(4)
            if len(hdr) < 4:
                raise SystemExit("Unexpected EOF: encrypted file is truncated!")
            (ct_len,) = struct.unpack(">I", hdr)
            if ct_len == 0:
                break
            nonce = fin.read(12)
            ct = fin.read(ct_len)
            if len(nonce) != 12 or len(ct) != ct_len:
                raise SystemExit("Unexpected EOF while reading encrypted chunk!")
            pt = aesgcm.decrypt(nonce, ct, idx.to_bytes(8, "big"))
            out_fh.write(pt)
            idx += 1


def main() -> None:
    if len(sys.argv) < 2:
        print("Usage: python3 decrypt.py <encrypted_file.enc> [output_file]", file=sys.stderr)
        raise SystemExit(2)
    in_path = sys.argv[1]
    out_path = sys.argv[2] if len(sys.argv) >= 3 else None
    pw = os.getenv("CSI_BACKUP_PASSWORD") or getpass.getpass("Enter CSI CloudSync backup password: ")
    if out_path:
        with open(out_path, "wb") as fout:
            decrypt_stream(in_path, pw, fout)
    else:
        decrypt_stream(in_path, pw, sys.stdout.buffer)


if __name__ == "__main__":
    main()
'''


def _seal_schedule_secret(raw: str) -> str:
    if not raw:
        return ""
    import base64
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    key = hashlib.sha256(f"csi-sysbackup:{SESSION_SECRET}".encode("utf-8")).digest()
    nonce = os.urandom(12)
    ct = AESGCM(key).encrypt(nonce, raw.encode("utf-8"), b"sysbackup-sched")
    return "enc1:" + base64.b64encode(nonce + ct).decode("ascii")


def _unseal_schedule_secret(blob: str) -> str:
    if not blob:
        return ""
    if not blob.startswith("enc1:"):
        return blob
    import base64
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    raw = base64.b64decode(blob[5:])
    key = hashlib.sha256(f"csi-sysbackup:{SESSION_SECRET}".encode("utf-8")).digest()
    return AESGCM(key).decrypt(raw[:12], raw[12:], b"sysbackup-sched").decode("utf-8")


def _compute_next_sysbackup_run(schedule: str, run_time: str = "02:00", run_dow: int = 6, run_dom: int = 1, now_dt: datetime | None = None) -> str:
    now = now_dt or datetime.now()
    try:
        hh, mm = [int(x) for x in (run_time or "02:00").split(":", 1)]
        hh = max(0, min(23, hh))
        mm = max(0, min(59, mm))
    except Exception:
        hh, mm = 2, 0

    if schedule == "every_6h":
        nxt = now + timedelta(hours=6)
    elif schedule == "every_12h":
        nxt = now + timedelta(hours=12)
    elif schedule == "weekly":
        days_ahead = (int(run_dow) - now.weekday()) % 7
        cand = now.replace(hour=hh, minute=mm, second=0, microsecond=0) + timedelta(days=days_ahead)
        if cand <= now:
            cand += timedelta(days=7)
        nxt = cand
    elif schedule == "monthly":
        dom = max(1, min(28, int(run_dom or 1)))
        cand = now.replace(day=dom, hour=hh, minute=mm, second=0, microsecond=0)
        if cand <= now:
            y, m = (now.year + 1, 1) if now.month == 12 else (now.year, now.month + 1)
            cand = cand.replace(year=y, month=m, day=dom)
        nxt = cand
    else:  # daily
        cand = now.replace(hour=hh, minute=mm, second=0, microsecond=0)
        if cand <= now:
            cand += timedelta(days=1)
        nxt = cand
    return nxt.strftime("%Y-%m-%d %H:%M:%S")


class _StreamingAesGcmWriter:
    """Streaming AES-256-GCM authenticated chunked writer (CSIE1 format)."""

    def __init__(self, out_file: Path, password: str, chunk_size: int = CSIE_CHUNK_SIZE) -> None:
        import struct
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM

        self._struct = struct
        self._chunk_size = chunk_size
        self._buf = bytearray()
        self._idx = 0
        self._salt = os.urandom(16)
        key = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), self._salt, 200_000, dklen=32)
        self._aesgcm = AESGCM(key)
        self._fh = open(out_file, "wb")
        self._fh.write(CSIE_MAGIC + self._salt + struct.pack(">I", chunk_size))
        self.bytes_written = 25

    def write(self, data: bytes) -> None:
        self._buf.extend(data)
        while len(self._buf) >= self._chunk_size:
            plain = bytes(self._buf[:self._chunk_size])
            del self._buf[:self._chunk_size]
            self._flush_chunk(plain)

    def _flush_chunk(self, plain: bytes) -> None:
        nonce = os.urandom(12)
        ct = self._aesgcm.encrypt(nonce, plain, self._idx.to_bytes(8, "big"))
        frame = self._struct.pack(">I", len(ct)) + nonce + ct
        self._fh.write(frame)
        self.bytes_written += len(frame)
        self._idx += 1

    def close(self) -> None:
        try:
            if self._buf:
                self._flush_chunk(bytes(self._buf))
                self._buf.clear()
            eof = self._struct.pack(">I", 0)
            self._fh.write(eof)
            self.bytes_written += len(eof)
        finally:
            self._fh.close()


def _detect_imaging_tools() -> dict[str, bool]:
    tools = [
        "lsblk",
        "sfdisk",
        "sgdisk",
        "btrfs",
        "dd",
        "tar",
        "zstd",
        "pigz",
        "gzip",
        "partclone.ext4",
        "partclone.btrfs",
        "partclone.vfat",
        "partclone.ntfs",
        "wbadmin",
    ]
    return {t: bool(shutil.which(t)) for t in tools}


def _classify_linux_partition(part: dict[str, Any], disk_is_os: bool) -> tuple[str, bool]:
    mounts = part.get("mountpoints") or []
    fstype = (part.get("fstype") or "").lower()
    parttype = (part.get("parttype") or "").lower()
    partlabel = (part.get("partlabel") or "").lower()
    size = int(part.get("size_bytes") or 0)

    if any(m in ("/boot/efi", "/efi", "/boot/EFI") for m in mounts) or parttype == EFI_GPT_GUID or "efi" in partlabel:
        return ("efi", True)
    if "/" in mounts:
        return ("os_root", True)
    if "/boot" in mounts:
        return ("boot", True)
    if fstype == "swap" or "[SWAP]" in mounts:
        return ("swap", False)
    if disk_is_os and fstype in ("vfat", "fat32", "fat16") and 0 < size <= 2 * 1024**3:
        return ("efi", True)
    if "/home" in mounts:
        return ("home", False)
    return ("data", False)


def _discover_linux_disks() -> dict[str, Any]:
    cols = "NAME,KNAME,PATH,TYPE,SIZE,FSSIZE,FSUSED,FSUSE%,FSTYPE,MOUNTPOINTS,LABEL,PARTLABEL,PARTTYPE,MODEL,TRAN,PTTYPE,UUID"
    cmd = ["lsblk", "-J", "-b", "-o", cols]
    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=10)
    if proc.returncode != 0:
        cols_fb = cols.replace("MOUNTPOINTS", "MOUNTPOINT")
        proc = subprocess.run(["lsblk", "-J", "-b", "-o", cols_fb], capture_output=True, text=True, timeout=10)
    if proc.returncode != 0:
        raise RuntimeError(proc.stderr.strip() or "lsblk failed")

    raw = json.loads(proc.stdout or "{}")
    disks: list[dict[str, Any]] = []
    destinations: list[dict[str, Any]] = []
    os_disk_paths: set[str] = set()

    def _norm_mounts(item: dict[str, Any]) -> list[str]:
        mps = item.get("mountpoints")
        if isinstance(mps, list):
            return [str(m) for m in mps if m]
        mp = item.get("mountpoint")
        return [str(mp)] if mp else []

    def _to_int(val: Any) -> int:
        try:
            return int(val) if val is not None else 0
        except (TypeError, ValueError):
            return 0

    for dev in raw.get("blockdevices", []):
        if dev.get("type") != "disk":
            continue
        name = str(dev.get("name") or "")
        if name.startswith(("loop", "zram", "ram", "sr", "fd")):
            continue

        disk_path = str(dev.get("path") or f"/dev/{name}")
        children = [c for c in (dev.get("children") or []) if c.get("type") in ("part", "lvm", "crypt")]

        # Determine if this disk hosts the running OS
        all_mounts = _norm_mounts(dev)
        for ch in children:
            all_mounts.extend(_norm_mounts(ch))
        is_os_disk = any(m in ("/", "/boot/efi", "/efi", "/boot") for m in all_mounts)
        if is_os_disk:
            os_disk_paths.add(disk_path)

        parts: list[dict[str, Any]] = []
        if children:
            for ch in children:
                p_mounts = _norm_mounts(ch)
                p_size = _to_int(ch.get("size"))
                p_used = _to_int(ch.get("fsused"))
                p_pct = str(ch.get("fsuse%") or "").strip()
                p_info = {
                    "name": str(ch.get("name") or ""),
                    "path": str(ch.get("path") or f"/dev/{ch.get('name')}"),
                    "size_bytes": p_size,
                    "fsused_bytes": p_used,
                    "fsuse_pct": p_pct,
                    "fstype": str(ch.get("fstype") or ""),
                    "mountpoints": p_mounts,
                    "label": str(ch.get("label") or ""),
                    "partlabel": str(ch.get("partlabel") or ""),
                    "parttype": str(ch.get("parttype") or ""),
                    "uuid": str(ch.get("uuid") or ""),
                }
                role, rec = _classify_linux_partition(p_info, is_os_disk)
                p_info["role"] = role
                p_info["recommended_system"] = rec
                parts.append(p_info)
        else:
            # Whole-disk filesystem (no partition table, e.g. /dev/sda formatted as btrfs)
            d_mounts = _norm_mounts(dev)
            d_size = _to_int(dev.get("size"))
            d_used = _to_int(dev.get("fsused"))
            p_info = {
                "name": name,
                "path": disk_path,
                "size_bytes": d_size,
                "fsused_bytes": d_used,
                "fsuse_pct": str(dev.get("fsuse%") or "").strip(),
                "fstype": str(dev.get("fstype") or ""),
                "mountpoints": d_mounts,
                "label": str(dev.get("label") or ""),
                "partlabel": "Whole Disk",
                "parttype": "",
                "uuid": str(dev.get("uuid") or ""),
            }
            role, rec = _classify_linux_partition(p_info, is_os_disk)
            p_info["role"] = role
            p_info["recommended_system"] = rec
            parts.append(p_info)

        disks.append({
            "name": name,
            "path": disk_path,
            "model": str(dev.get("model") or "Disk").strip() or "Disk",
            "transport": str(dev.get("tran") or "").upper(),
            "pttype": str(dev.get("pttype") or "none").upper(),
            "size_bytes": _to_int(dev.get("size")),
            "is_os_disk": is_os_disk,
            "partitions": parts,
        })

        # Collect candidate backup destinations (mounted non-OS data partitions/disks)
        for p in parts:
            for mp in p["mountpoints"]:
                if not mp or mp in ("/", "/boot", "/boot/efi", "/efi", "/home", "[SWAP]"):
                    continue
                if is_os_disk:
                    continue
                try:
                    du = shutil.disk_usage(mp)
                    if du.free >= 512 * 1024**2:
                        destinations.append({
                            "mountpoint": mp,
                            "suggested_dir": str(Path(mp) / "CSI-System-Backups"),
                            "device": p["path"],
                            "disk_model": str(dev.get("model") or "").strip(),
                            "fstype": p["fstype"],
                            "total_bytes": du.total,
                            "free_bytes": du.free,
                        })
                except OSError:
                    pass

    # Sort OS disk first so it's immediately visible at the top
    disks.sort(key=lambda d: (0 if d["is_os_disk"] else 1, d["name"]))
    destinations.sort(key=lambda d: -d["free_bytes"])
    return {
        "platform": "linux",
        "hostname": socket.gethostname(),
        "is_privileged": (os.geteuid() == 0) if hasattr(os, "geteuid") else False,
        "tools": _detect_imaging_tools(),
        "disks": disks,
        "destinations": destinations,
    }


def _discover_windows_disks() -> dict[str, Any]:
    ps = r"""
$disks = Get-Disk | Sort-Object Number | ForEach-Object {
  $d = $_
  $parts = Get-Partition -DiskNumber $d.Number -ErrorAction SilentlyContinue | Sort-Object PartitionNumber | ForEach-Object {
    $p = $_
    $vol = $null
    if ($p.DriveLetter) {
      $vol = Get-Volume -DriveLetter $p.DriveLetter -ErrorAction SilentlyContinue
    }
    $letter = if ($p.DriveLetter) { "$($p.DriveLetter):\" } else { "" }
    $role = "data"
    $rec = $false
    if ($p.Type -match "System|EFI" -or $p.GptType -eq "{c12a7328-f81f-11d2-ba4b-00a0c93ec93b}") { $role = "efi"; $rec = $true }
    elseif ($letter -eq "C:\") { $role = "os_root"; $rec = $true }
    elseif ($p.Type -match "Recovery") { $role = "boot"; $rec = $true }
    [PSCustomObject]@{
      name = "Disk$($d.Number)Part$($p.PartitionNumber)"
      path = if ($letter) { $letter } else { "\\.\Harddisk$($d.Number)Partition$($p.PartitionNumber)" }
      size_bytes = [int64]$p.Size
      fsused_bytes = if ($vol) { [int64]($vol.Size - $vol.SizeRemaining) } else { 0 }
      fsuse_pct = if ($vol -and $vol.Size -gt 0) { "$([int]((($vol.Size - $vol.SizeRemaining) / $vol.Size) * 100))%" } else { "" }
      fstype = if ($vol) { "$($vol.FileSystem)" } else { "$($p.Type)" }
      mountpoints = if ($letter) { @($letter) } else { @() }
      label = if ($vol) { "$($vol.FileSystemLabel)" } else { "$($p.Type)" }
      partlabel = "$($p.Type)"
      parttype = "$($p.GptType)"
      uuid = "$($p.Guid)"
      role = $role
      recommended_system = $rec
    }
  }
  [PSCustomObject]@{
    name = "Disk $($d.Number)"
    path = "\\.\PhysicalDrive$($d.Number)"
    model = "$($d.FriendlyName)"
    transport = "$($d.BusType)"
    pttype = "$($d.PartitionStyle)"
    size_bytes = [int64]$d.Size
    is_os_disk = [bool]($d.IsSystem -or $d.IsBoot)
    partitions = @($parts)
  }
}
$disks | ConvertTo-Json -Depth 6
"""
    proc = subprocess.run(["powershell", "-NoProfile", "-Command", ps], capture_output=True, text=True, timeout=15)
    raw_disks = json.loads(proc.stdout) if proc.returncode == 0 and proc.stdout.strip() else []
    if isinstance(raw_disks, dict):
        raw_disks = [raw_disks]

    destinations: list[dict[str, Any]] = []
    for d in raw_disks:
        for p in d.get("partitions", []):
            for mp in p.get("mountpoints", []):
                if mp.upper().startswith("C:"):
                    continue
                try:
                    du = shutil.disk_usage(mp)
                    if du.free >= 512 * 1024**2:
                        destinations.append({
                            "mountpoint": mp,
                            "suggested_dir": str(Path(mp) / "CSI-System-Backups"),
                            "device": p["path"],
                            "disk_model": d.get("model", ""),
                            "fstype": p.get("fstype", ""),
                            "total_bytes": du.total,
                            "free_bytes": du.free,
                        })
                except OSError:
                    pass
    raw_disks.sort(key=lambda d: (0 if d.get("is_os_disk") else 1, d.get("name", "")))
    destinations.sort(key=lambda d: -d["free_bytes"])
    is_admin = False
    try:
        import ctypes
        is_admin = bool(ctypes.windll.shell32.IsUserAnAdmin())
    except Exception:
        pass
    return {
        "platform": "windows",
        "hostname": socket.gethostname(),
        "is_privileged": is_admin,
        "tools": _detect_imaging_tools(),
        "disks": raw_disks,
        "destinations": destinations,
    }


def _discover_system_disks() -> dict[str, Any]:
    if IS_WINDOWS:
        return _discover_windows_disks()
    if IS_MACOS:
        return {
            "platform": "macos",
            "hostname": socket.gethostname(),
            "is_privileged": (os.geteuid() == 0) if hasattr(os, "geteuid") else False,
            "tools": _detect_imaging_tools(),
            "disks": [],
            "destinations": [],
            "note": "On macOS, use Time Machine or CSI CloudSync File/Snapshot Backup for user data and /Applications.",
        }
    return _discover_linux_disks()


def _compress_pipeline_cmd(compression: str) -> tuple[list[str] | None, str]:
    if compression == "zstd" and shutil.which("zstd"):
        return (["zstd", "-T0", "-3", "-q", "-c"], ".zst")
    if compression in ("gzip", "zstd"):
        if shutil.which("pigz"):
            return (["pigz", "-c"], ".gz")
        if shutil.which("gzip"):
            return (["gzip", "-c"], ".gz")
    return (None, "")


async def _stream_cmd_to_file(
    job: dict[str, Any],
    job_id: str,
    src_cmd: list[str],
    out_file: Path,
    compression: str,
    expected_bytes: int = 0,
    step_label: str = "",
    encrypt_password: str = "",
) -> int:
    comp_cmd, _ = _compress_pipeline_cmd(compression)
    out_file.parent.mkdir(parents=True, exist_ok=True)
    started = time.monotonic()

    if comp_cmd and encrypt_password:
        # Pipeline: src_cmd -> comp_cmd -> streaming AES-256-GCM writer
        p1 = await asyncio.create_subprocess_exec(*src_cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
        p2 = await asyncio.create_subprocess_exec(*comp_cmd, stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
        _SYS_BACKUP_PROCS[job_id] = [p1, p2]
        writer = _StreamingAesGcmWriter(out_file, encrypt_password)

        async def _feed_comp() -> None:
            total_in = 0
            assert p1.stdout is not None and p2.stdin is not None
            try:
                while True:
                    if job.get("cancel_requested"):
                        raise asyncio.CancelledError()
                    chunk = await p1.stdout.read(1024 * 1024)
                    if not chunk:
                        break
                    p2.stdin.write(chunk)
                    await p2.stdin.drain()
                    total_in += len(chunk)
                    elapsed = max(0.2, time.monotonic() - started)
                    job["current_bytes_in"] = total_in
                    job["current_bytes_out"] = writer.bytes_written
                    job["speed_mbps"] = round((total_in / (1024 * 1024)) / elapsed, 1)
                    if expected_bytes > 0:
                        job["step_pct"] = min(99, int((total_in / expected_bytes) * 100))
            finally:
                try:
                    p2.stdin.close()
                except Exception:
                    pass

        async def _encrypt_out() -> None:
            assert p2.stdout is not None
            while True:
                if job.get("cancel_requested"):
                    raise asyncio.CancelledError()
                chunk = await p2.stdout.read(1024 * 1024)
                if not chunk:
                    break
                writer.write(chunk)
                job["current_bytes_out"] = writer.bytes_written

        try:
            await asyncio.gather(_feed_comp(), _encrypt_out())
            rc1 = await p1.wait()
            rc2 = await p2.wait()
            err1 = (await p1.stderr.read()).decode(errors="ignore").strip() if p1.stderr else ""
            err2 = (await p2.stderr.read()).decode(errors="ignore").strip() if p2.stderr else ""
            writer.close()
        except asyncio.CancelledError:
            for p in (p1, p2):
                try:
                    p.terminate()
                except Exception:
                    pass
            try:
                writer.close()
            except Exception:
                pass
            raise
        except Exception:
            try:
                writer.close()
            except Exception:
                pass
            raise
        finally:
            _SYS_BACKUP_PROCS.pop(job_id, None)

        if rc1 != 0 and not (src_cmd[0] == "tar" and rc1 == 1):
            raise RuntimeError(f"{step_label} source command failed (rc={rc1}): {err1[:400]}")
        if rc2 != 0:
            raise RuntimeError(f"{step_label} compressor failed (rc={rc2}): {err2[:400]}")

    elif comp_cmd:
        p1 = await asyncio.create_subprocess_exec(
            *src_cmd,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        with open(out_file, "wb") as fout:
            p2 = await asyncio.create_subprocess_exec(
                *comp_cmd,
                stdin=asyncio.subprocess.PIPE,
                stdout=fout,
                stderr=asyncio.subprocess.PIPE,
            )
            _SYS_BACKUP_PROCS[job_id] = [p1, p2]

            async def _pump() -> int:
                total_in = 0
                assert p1.stdout is not None and p2.stdin is not None
                try:
                    while True:
                        if job.get("cancel_requested"):
                            raise asyncio.CancelledError()
                        chunk = await p1.stdout.read(1024 * 1024)
                        if not chunk:
                            break
                        p2.stdin.write(chunk)
                        await p2.stdin.drain()
                        total_in += len(chunk)
                        elapsed = max(0.2, time.monotonic() - started)
                        out_sz = out_file.stat().st_size if out_file.exists() else 0
                        job["current_bytes_in"] = total_in
                        job["current_bytes_out"] = out_sz
                        job["speed_mbps"] = round((total_in / (1024 * 1024)) / elapsed, 1)
                        if expected_bytes > 0:
                            job["step_pct"] = min(99, int((total_in / expected_bytes) * 100))
                finally:
                    try:
                        p2.stdin.close()
                    except Exception:
                        pass
                return total_in

            try:
                await _pump()
                rc1 = await p1.wait()
                rc2 = await p2.wait()
                err1 = (await p1.stderr.read()).decode(errors="ignore").strip() if p1.stderr else ""
                err2 = (await p2.stderr.read()).decode(errors="ignore").strip() if p2.stderr else ""
            except asyncio.CancelledError:
                for p in (p1, p2):
                    try:
                        p.terminate()
                    except Exception:
                        pass
                raise
            finally:
                _SYS_BACKUP_PROCS.pop(job_id, None)

        if rc1 != 0 and not (src_cmd[0] == "tar" and rc1 == 1):
            raise RuntimeError(f"{step_label} source command failed (rc={rc1}): {err1[:400]}")
        if rc2 != 0:
            raise RuntimeError(f"{step_label} compressor failed (rc={rc2}): {err2[:400]}")

    elif encrypt_password:
        p1 = await asyncio.create_subprocess_exec(*src_cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
        _SYS_BACKUP_PROCS[job_id] = [p1]
        writer = _StreamingAesGcmWriter(out_file, encrypt_password)
        total_in = 0
        assert p1.stdout is not None
        try:
            while True:
                if job.get("cancel_requested"):
                    p1.terminate()
                    raise asyncio.CancelledError()
                chunk = await p1.stdout.read(1024 * 1024)
                if not chunk:
                    break
                writer.write(chunk)
                total_in += len(chunk)
                elapsed = max(0.2, time.monotonic() - started)
                job["current_bytes_in"] = total_in
                job["current_bytes_out"] = writer.bytes_written
                job["speed_mbps"] = round((total_in / (1024 * 1024)) / elapsed, 1)
                if expected_bytes > 0:
                    job["step_pct"] = min(99, int((total_in / expected_bytes) * 100))
            rc1 = await p1.wait()
            err1 = (await p1.stderr.read()).decode(errors="ignore").strip() if p1.stderr else ""
            writer.close()
        except Exception:
            try:
                writer.close()
            except Exception:
                pass
            raise
        finally:
            _SYS_BACKUP_PROCS.pop(job_id, None)
        if rc1 != 0 and not (src_cmd[0] == "tar" and rc1 == 1):
            raise RuntimeError(f"{step_label} failed (rc={rc1}): {err1[:400]}")
    else:
        with open(out_file, "wb") as fout:
            p1 = await asyncio.create_subprocess_exec(
                *src_cmd,
                stdout=fout,
                stderr=asyncio.subprocess.PIPE,
            )
            _SYS_BACKUP_PROCS[job_id] = [p1]
            try:
                while p1.returncode is None:
                    if job.get("cancel_requested"):
                        p1.terminate()
                        raise asyncio.CancelledError()
                    out_sz = out_file.stat().st_size if out_file.exists() else 0
                    elapsed = max(0.2, time.monotonic() - started)
                    job["current_bytes_in"] = out_sz
                    job["current_bytes_out"] = out_sz
                    job["speed_mbps"] = round((out_sz / (1024 * 1024)) / elapsed, 1)
                    if expected_bytes > 0:
                        job["step_pct"] = min(99, int((out_sz / expected_bytes) * 100))
                    try:
                        await asyncio.wait_for(p1.wait(), timeout=0.6)
                    except asyncio.TimeoutError:
                        pass
                err1 = (await p1.stderr.read()).decode(errors="ignore").strip() if p1.stderr else ""
            finally:
                _SYS_BACKUP_PROCS.pop(job_id, None)
        if p1.returncode != 0 and not (src_cmd[0] == "tar" and p1.returncode == 1):
            raise RuntimeError(f"{step_label} failed (rc={p1.returncode}): {err1[:400]}")

    job["step_pct"] = 100
    return out_file.stat().st_size if out_file.exists() else 0


def _build_restore_guide(manifest: dict[str, Any]) -> tuple[str, str]:
    disk = manifest.get("disk_path", "/dev/sdX")
    comp = manifest.get("compression", "zstd")
    encrypted = bool(manifest.get("encrypted"))
    btype = manifest.get("actual_backup_type") or manifest.get("backup_type") or "full"
    parent_bk = manifest.get("parent_backup") or ""
    decomp = "zstdcat" if comp == "zstd" else ("gzip -dc" if comp == "gzip" else "cat")

    def _stream_expr(fname: str) -> str:
        if encrypted:
            return f'python3 decrypt.py "{fname}" | {decomp}'
        return f'{decomp} "{fname}"'

    lines = [
        "CSI CloudSync Bare-Metal System & Partition Restore Guide",
        "=========================================================",
        f"Backup Name : {manifest.get('backup_name')}",
        f"Created At  : {manifest.get('created_at')}",
        f"Source Host : {manifest.get('hostname')}",
        f"Source Disk : {disk} ({manifest.get('disk_model')})",
        f"Backup Mode : {manifest.get('mode')} ({manifest.get('engine')} / {comp})",
        f"Backup Type : {btype.upper()}" + (f" (parent: {parent_bk})" if parent_bk else ""),
        f"Encryption  : {'AES-256-GCM (Password required — use included decrypt.py)' if encrypted else 'None'}",
        "",
        "IMPORTANT: Run bare-metal OS restore from a Linux Mint / Ubuntu Live USB!",
    ]
    if encrypted:
        lines.extend([
            "NOTE (Encrypted Backup): Set password once before running restore commands:",
            '   export CSI_BACKUP_PASSWORD="your-backup-password"',
        ])
    if btype == "incremental" and parent_bk:
        lines.extend([
            "",
            f"NOTE (Incremental Backup): First restore the FULL base backup & any earlier incrementals in order,",
            f"ending with parent '{parent_bk}', THEN apply this incremental backup on top!",
        ])
    lines.extend([
        "",
        "1. Restore GPT/MBR Partition Table onto target disk (only for fresh/full restore):",
        f"   sudo sfdisk {disk} < partition-table.sfdisk",
        f"   # (For GPT disks you can also use: sudo sgdisk --load-backup=partition-table.sgdisk.bin {disk})",
        f"   sudo partprobe {disk}",
        "",
        "2. Restore Backed-Up Partitions:",
    ])
    sh_lines = [
        "#!/usr/bin/env bash",
        "set -euo pipefail",
        f'TARGET_DISK="${{1:-{disk}}}"',
        'BACKUP_DIR="$(cd "$(dirname "$0")" && pwd)"',
        'echo "Restoring partition table to ${TARGET_DISK} from ${BACKUP_DIR}..."',
        'read -r -p "WARNING: This overwrites ${TARGET_DISK}. Type YES to continue: " ANS',
        '[ "${ANS}" = "YES" ] || exit 1',
        'if [ -f "${BACKUP_DIR}/partition-table.sfdisk" ]; then',
        '  sfdisk "${TARGET_DISK}" < "${BACKUP_DIR}/partition-table.sfdisk"',
        '  partprobe "${TARGET_DISK}" || true',
        '  sleep 2',
        'fi',
    ]
    for art in manifest.get("artifacts", []):
        fname = art.get("file", "")
        kind = art.get("kind", "")
        part = art.get("partition", "")
        subvol = art.get("subvol", "")
        stream_cmd = _stream_expr(fname)
        if kind == "raw_img":
            lines.append(f"   # Restore {part} ({art.get('role')}):")
            lines.append(f"   {stream_cmd} | sudo dd of={part} bs=4M status=progress conv=fsync")
            if not encrypted:
                sh_lines.append(f'{decomp} "${{BACKUP_DIR}}/{fname}" | dd of="{part}" bs=4M status=progress conv=fsync')
        elif kind == "btrfs_send":
            inc_tag = " [INCREMENTAL]" if art.get("incremental") else " [FULL BASE]"
            lines.append(f"   # Restore Btrfs subvolume {subvol or '/'}{inc_tag} onto {part}:")
            if not art.get("incremental"):
                lines.append(f"   sudo mkfs.btrfs -f {part}   # only once before first subvolume")
            lines.append(f"   sudo mount {part} /mnt/restore_root")
            lines.append(f"   {stream_cmd} | sudo btrfs receive /mnt/restore_root/")
            lines.append(f"   # After receiving latest snapshot, make writable {subvol or '@'}: sudo btrfs subvolume snapshot /mnt/restore_root/<latest_snap> /mnt/restore_root/{subvol or '@'}")
        elif kind == "tar_archive":
            lines.append(f"   # Restore {part} ({art.get('mountpoint')}):")
            lines.append(f"   sudo mount {part} /mnt/restore_part")
            lines.append(f"   {stream_cmd} | sudo tar --listed-incremental=/dev/null --xattrs --acls --numeric-owner -xf - -C /mnt/restore_part")
    lines.extend([
        "",
        "3. Verify Checksums before restoring:",
        "   sha256sum -c SHA256SUMS.txt",
        "",
        "4. Reboot (if GRUB needs re-registering in UEFI NVRAM, boot Live USB and run grub-install).",
    ])
    sh_lines.append('echo "Restore steps finished. Check RESTORE-README.txt for Btrfs/Encrypted/GRUB finalization."')
    return ("\n".join(lines) + "\n", "\n".join(sh_lines) + "\n")


def _prune_old_system_backups(dest_root: Path, chain_key: str, keep_last: int, log_fn) -> None:
    if keep_last <= 0 or not dest_root.is_dir():
        return
    entries: list[tuple[str, Path, dict[str, Any]]] = []
    for ch in dest_root.iterdir():
        mf = ch / "backup-manifest.json"
        if not mf.is_file():
            continue
        try:
            data = json.loads(mf.read_text(encoding="utf-8"))
            if data.get("chain_key") == chain_key:
                entries.append((str(data.get("created_at") or ""), ch, data))
        except Exception:
            pass
    entries.sort(key=lambda x: x[0], reverse=True)
    if len(entries) <= keep_last:
        return
    kept = entries[:keep_last]
    # Protect any full base backup still referenced as an ancestor by a kept incremental
    needed_names = {d.get("backup_name") for _, _, d in kept}
    by_name = {d.get("backup_name"): d for _, _, d in entries}
    frontier = list(needed_names)
    while frontier:
        cur = frontier.pop()
        parent = (by_name.get(cur) or {}).get("parent_backup")
        if parent and parent not in needed_names:
            needed_names.add(parent)
            frontier.append(parent)
    for _, path, data in entries[keep_last:]:
        if data.get("backup_name") in needed_names:
            continue
        try:
            shutil.rmtree(path)
            log_fn(f"Retention pruned old backup: {path.name}")
        except OSError:
            pass


async def _run_system_backup_job(job_id: str, req: SystemBackupStartRequest, disk: dict[str, Any], selected_parts: list[dict[str, Any]]) -> None:
    job = _SYS_BACKUP_JOBS[job_id]
    log = job["logs"]

    def _log(msg: str) -> None:
        ts = datetime.now().strftime("%H:%M:%S")
        log.append(f"[{ts}] {msg}")
        if len(log) > 250:
            del log[:-250]

    backup_dir = Path(job["backup_dir"])
    dest_root = Path(job["dest_dir"])
    temp_snaps: list[Path] = []
    artifacts: list[dict[str, Any]] = []
    enc_pw = (req.encrypt_password or "").strip()
    enc_ext = ".enc" if enc_pw else ""
    chain_key = re.sub(r"[^A-Za-z0-9_-]+", "_", (req.chain_key or f"{disk['name']}_{req.mode}")).strip("_") or "sys"
    any_incremental = False
    parent_backup_name = ""

    # Locate latest previous backup in the same chain (for incremental parent tracking)
    if req.backup_type == "incremental" and dest_root.is_dir():
        prev_candidates: list[tuple[str, str]] = []
        for ch in dest_root.iterdir():
            mf = ch / "backup-manifest.json"
            if mf.is_file():
                try:
                    d = json.loads(mf.read_text(encoding="utf-8"))
                    if d.get("chain_key") == chain_key and d.get("backup_name") != job["backup_name"]:
                        prev_candidates.append((str(d.get("created_at") or ""), str(d.get("backup_name") or "")))
                except Exception:
                    pass
        if prev_candidates:
            prev_candidates.sort(key=lambda x: x[0], reverse=True)
            parent_backup_name = prev_candidates[0][1]

    try:
        backup_dir.mkdir(parents=True, exist_ok=True)
        _log(
            f"Starting {req.mode.upper()} ({req.backup_type.upper()}"
            f"{' + AES-256-GCM ENCRYPTED' if enc_pw else ''}) backup of {disk['path']} ({disk['model']}) -> {backup_dir}"
        )

        if IS_WINDOWS:
            job["current_step"] = "Running Windows System Image Backup (wbadmin)"
            dest_drive = Path(req.dest_dir).anchor.rstrip("\\")
            inc_drives = ",".join(sorted({mp.rstrip("\\") for p in selected_parts for mp in p.get("mountpoints", []) if mp})) or "C:"
            cmd = ["wbadmin", "start", "backup", f"-backupTarget:{dest_drive}", f"-include:{inc_drives}", "-allCritical", "-quiet"]
            _log(f"Executing: {' '.join(cmd)}")
            proc = await asyncio.create_subprocess_exec(*cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT)
            _SYS_BACKUP_PROCS[job_id] = [proc]
            assert proc.stdout is not None
            while True:
                line = await proc.stdout.readline()
                if not line:
                    break
                txt = line.decode(errors="ignore").strip()
                if txt:
                    _log(txt)
            rc = await proc.wait()
            _SYS_BACKUP_PROCS.pop(job_id, None)
            if rc != 0:
                raise RuntimeError(f"wbadmin exited with code {rc} (make sure CSI CloudSync is run as Administrator).")
            job["overall_pct"] = 100
            job["status"] = "completed"
            job["finished_at"] = _utc_now()
            return

        # Linux System / Disk / Partition Imaging
        _, comp_ext = _compress_pipeline_cmd(req.compression)
        total_steps = len(selected_parts) + 2
        done_steps = 0

        # Step 1: Save GPT / MBR Partition Table & Disk Layout
        job["current_step"] = "Saving GPT/MBR partition table & disk metadata"
        _log(f"Saving partition table for {disk['path']}...")
        (backup_dir / "lsblk.json").write_text(json.dumps(disk, indent=2), encoding="utf-8")
        if Path("/etc/fstab").is_file():
            shutil.copy2("/etc/fstab", backup_dir / "fstab.bak")
        if shutil.which("sfdisk"):
            p_sf = subprocess.run(["sfdisk", "-d", disk["path"]], capture_output=True, text=True, timeout=15)
            if p_sf.returncode == 0 and p_sf.stdout.strip():
                (backup_dir / "partition-table.sfdisk").write_text(p_sf.stdout, encoding="utf-8")
                _log("Saved partition-table.sfdisk")
        if shutil.which("sgdisk") and disk.get("pttype") == "GPT":
            p_sg = subprocess.run(["sgdisk", f"--backup={backup_dir / 'partition-table.sgdisk.bin'}", disk["path"]], capture_output=True, text=True, timeout=15)
            if p_sg.returncode == 0:
                _log("Saved GPT binary header (partition-table.sgdisk.bin)")
        subprocess.run(["dd", f"if={disk['path']}", f"of={backup_dir / 'mbr-gpt-header.bin'}", "bs=1M", "count=1", "status=none"], capture_output=True, timeout=20)
        if enc_pw:
            dec_path = backup_dir / "decrypt.py"
            dec_path.write_text(DECRYPT_PY_SCRIPT, encoding="utf-8")
            dec_path.chmod(0o755)
            _log("AES-256-GCM encryption enabled — wrote helper decrypt.py into backup folder")
        done_steps += 1
        job["overall_pct"] = int((done_steps / total_steps) * 100)

        # Step 2: Image each selected partition
        for idx, part in enumerate(selected_parts, start=1):
            if job.get("cancel_requested"):
                raise asyncio.CancelledError()
            p_path = part["path"]
            p_name = part["name"]
            p_role = part.get("role", "data")
            p_fs = (part.get("fstype") or "").lower()
            p_mounts = part.get("mountpoints") or []
            p_size = int(part.get("size_bytes") or 0)
            p_used = int(part.get("fsused_bytes") or 0)

            job["step_pct"] = 0
            job["current_bytes_in"] = 0
            job["current_bytes_out"] = 0

            # EFI / VFAT or explicit raw mode -> exact block-level compressed (+ optional AES-256-GCM) image
            if req.engine == "raw" or p_role == "efi" or p_fs in ("vfat", "fat32", "fat16") or not p_mounts:
                out_name = f"{p_name}_{p_role}.img{comp_ext}{enc_ext}"
                out_path = backup_dir / out_name
                job["current_step"] = f"[{idx}/{len(selected_parts)}] Imaging {p_path} ({p_role.upper()} — Raw Block{' 🔒' if enc_pw else ''})"
                _log(f"Imaging {p_path} ({p_role}, {p_fs or 'raw'}) -> {out_name}")
                written = await _stream_cmd_to_file(
                    job,
                    job_id,
                    ["dd", f"if={p_path}", "bs=4M", "status=none"],
                    out_path,
                    req.compression,
                    expected_bytes=p_size,
                    step_label=p_path,
                    encrypt_password=enc_pw,
                )
                artifacts.append({
                    "file": out_name,
                    "kind": "raw_img",
                    "partition": p_path,
                    "role": p_role,
                    "fstype": p_fs,
                    "encrypted": bool(enc_pw),
                    "incremental": False,
                    "size_bytes": written,
                })
                _log(f"Completed {out_name} ({round(written / (1024 * 1024), 1)} MB)")

            elif p_fs == "btrfs" and shutil.which("btrfs"):
                target_mounts: list[tuple[str, str]] = []
                if "/" in p_mounts:
                    target_mounts.append(("/", "root"))
                if "/home" in p_mounts:
                    target_mounts.append(("/home", "home"))
                if not target_mounts:
                    target_mounts.append((p_mounts[0], p_role))

                for mp, label in target_mounts:
                    if job.get("cancel_requested"):
                        raise asyncio.CancelledError()
                    base_root = Path(mp) / ".csi-sysbackup-base"
                    base_root.mkdir(parents=True, exist_ok=True)
                    parent_snap = base_root / f"{chain_key}_{label}"
                    new_snap = base_root / f"{chain_key}_{label}_new_{job_id}"

                    use_incr = (req.backup_type == "incremental" and parent_snap.exists())
                    job["current_step"] = (
                        f"[{idx}/{len(selected_parts)}] Live Btrfs {'Incremental' if use_incr else 'Full Base'} "
                        f"{p_path} ({mp}){' 🔒' if enc_pw else ''}"
                    )
                    _log(f"Creating atomic read-only Btrfs snapshot of {mp} -> {new_snap}")
                    p_snap = subprocess.run(["btrfs", "subvolume", "snapshot", "-r", mp, str(new_snap)], capture_output=True, text=True, timeout=30)
                    if p_snap.returncode != 0:
                        raise RuntimeError(f"btrfs snapshot failed for {mp}: {p_snap.stderr.strip()}")
                    temp_snaps.append(new_snap)
                    subprocess.run(["sync"], timeout=15)

                    if use_incr:
                        send_cmd = ["btrfs", "send", "-q", "-p", str(parent_snap), str(new_snap)]
                        out_name = f"{p_name}_{label}_incr.btrfs{comp_ext}{enc_ext}"
                        _log(f"Streaming INCREMENTAL btrfs send -p {parent_snap.name} -> {out_name}")
                        any_incremental = True
                    else:
                        if req.backup_type == "incremental":
                            _log(f"No previous Btrfs parent snapshot for {mp} — creating initial FULL base (next run will be incremental)")
                        send_cmd = ["btrfs", "send", "-q", str(new_snap)]
                        out_name = f"{p_name}_{label}_full.btrfs{comp_ext}{enc_ext}"
                        _log(f"Streaming FULL btrfs send ({mp}) -> {out_name}")

                    out_path = backup_dir / out_name
                    written = await _stream_cmd_to_file(
                        job,
                        job_id,
                        send_cmd,
                        out_path,
                        req.compression,
                        expected_bytes=0 if use_incr else (p_used or p_size),
                        step_label=f"btrfs send {mp}",
                        encrypt_password=enc_pw,
                    )
                    artifacts.append({
                        "file": out_name,
                        "kind": "btrfs_send",
                        "partition": p_path,
                        "mountpoint": mp,
                        "subvol": "@" if mp == "/" else ("@home" if mp == "/home" else label),
                        "role": p_role,
                        "fstype": p_fs,
                        "encrypted": bool(enc_pw),
                        "incremental": use_incr,
                        "size_bytes": written,
                    })
                    _log(f"Completed {out_name} ({round(written / (1024 * 1024), 1)} MB)")

                    # Rotate persistent RO parent snapshot for the next incremental backup
                    if parent_snap.exists():
                        subprocess.run(["btrfs", "subvolume", "delete", str(parent_snap)], capture_output=True, text=True, timeout=30)
                    os.rename(str(new_snap), str(parent_snap))
                    if new_snap in temp_snaps:
                        temp_snaps.remove(new_snap)
                    _log(f"Saved RO parent anchor {parent_snap.name} for fast future incrementals")
            else:
                # Mounted ext4 / xfs / other Linux filesystem -> GNU tar (supports level-0/level-1 incremental via .snar!)
                mp = "/" if "/" in p_mounts else p_mounts[0]
                snar_dir = dest_root / ".csi-snar"
                snar_dir.mkdir(parents=True, exist_ok=True)
                snar_file = snar_dir / f"{chain_key}_{p_name}.snar"
                snar_work = snar_dir / f"{chain_key}_{p_name}_{job_id}.snar"

                use_incr = (req.backup_type == "incremental" and snar_file.is_file())
                if use_incr:
                    shutil.copy2(snar_file, snar_work)
                    any_incremental = True
                elif snar_work.exists():
                    snar_work.unlink()

                tag_sfx = "incr" if use_incr else "full"
                out_name = f"{p_name}_{p_role}_{tag_sfx}.tar{comp_ext}{enc_ext}"
                out_path = backup_dir / out_name
                job["current_step"] = f"[{idx}/{len(selected_parts)}] Archiving {p_path} ({mp} — {tag_sfx.upper()}{' 🔒' if enc_pw else ''})"
                _log(f"Creating {tag_sfx.upper()} archive of {p_path} ({mp}) -> {out_name}")
                tar_cmd = [
                    "tar",
                    f"--listed-incremental={snar_work}",
                    "--one-file-system",
                    "--acls",
                    "--xattrs",
                    "--numeric-owner",
                    "--warning=no-file-changed",
                    "--exclude=./proc/*",
                    "--exclude=./sys/*",
                    "--exclude=./dev/*",
                    "--exclude=./run/*",
                    "--exclude=./tmp/*",
                    "--exclude=./mnt/*",
                    "--exclude=./media/*",
                    f"--exclude={str(backup_dir)}",
                    "-cf",
                    "-",
                    "-C",
                    mp,
                    ".",
                ]
                written = await _stream_cmd_to_file(
                    job,
                    job_id,
                    tar_cmd,
                    out_path,
                    req.compression,
                    expected_bytes=0 if use_incr else (p_used or p_size),
                    step_label=f"tar {mp}",
                    encrypt_password=enc_pw,
                )
                if snar_work.is_file():
                    shutil.move(str(snar_work), str(snar_file))
                artifacts.append({
                    "file": out_name,
                    "kind": "tar_archive",
                    "partition": p_path,
                    "mountpoint": mp,
                    "role": p_role,
                    "fstype": p_fs,
                    "encrypted": bool(enc_pw),
                    "incremental": use_incr,
                    "size_bytes": written,
                })
                _log(f"Completed {out_name} ({round(written / (1024 * 1024), 1)} MB)")

            done_steps += 1
            job["overall_pct"] = int((done_steps / total_steps) * 100)

        # Step 3: Checksums + Restore Guide + Manifest + Retention
        job["current_step"] = "Generating SHA-256 checksums & restore script"
        total_out = sum(int(a.get("size_bytes") or 0) for a in artifacts)
        actual_type = "incremental" if any_incremental else "full"
        manifest = {
            "backup_name": job["backup_name"],
            "created_at": job["started_at"],
            "completed_at": _utc_now(),
            "hostname": socket.gethostname(),
            "platform": "linux",
            "mode": req.mode,
            "engine": req.engine,
            "compression": req.compression,
            "backup_type": req.backup_type,
            "actual_backup_type": actual_type,
            "encrypted": bool(enc_pw),
            "encryption_cipher": "AES-256-GCM (PBKDF2-HMAC-SHA256)" if enc_pw else "",
            "chain_key": chain_key,
            "parent_backup": parent_backup_name if any_incremental else "",
            "schedule_id": req.schedule_id or "",
            "disk_path": disk["path"],
            "disk_model": disk["model"],
            "disk_pttype": disk.get("pttype", ""),
            "disk_size_bytes": disk.get("size_bytes", 0),
            "partitions": [p["path"] for p in selected_parts],
            "artifacts": artifacts,
            "total_size_bytes": total_out,
            "backup_dir": str(backup_dir),
        }
        readme_txt, restore_sh = _build_restore_guide(manifest)
        (backup_dir / "RESTORE-README.txt").write_text(readme_txt, encoding="utf-8")
        restore_sh_path = backup_dir / "restore.sh"
        restore_sh_path.write_text(restore_sh, encoding="utf-8")
        restore_sh_path.chmod(0o755)

        if req.verify_checksum:
            _log("Computing SHA-256 checksums for all backup images...")
            sums: list[str] = []
            for art in artifacts:
                fpath = backup_dir / art["file"]
                if fpath.is_file():
                    h = hashlib.sha256()
                    with open(fpath, "rb") as fh:
                        for blk in iter(lambda: fh.read(4 * 1024 * 1024), b""):
                            h.update(blk)
                    digest = h.hexdigest()
                    art["sha256"] = digest
                    sums.append(f"{digest}  {art['file']}")
            (backup_dir / "SHA256SUMS.txt").write_text("\n".join(sums) + "\n", encoding="utf-8")
            _log("Saved SHA256SUMS.txt")

        (backup_dir / "backup-manifest.json").write_text(json.dumps(manifest, indent=2), encoding="utf-8")

        if req.keep_last > 0:
            _prune_old_system_backups(dest_root, chain_key, req.keep_last, _log)

        job["artifacts"] = artifacts
        job["total_size_bytes"] = total_out
        job["actual_backup_type"] = actual_type
        job["encrypted"] = bool(enc_pw)
        job["overall_pct"] = 100
        job["current_step"] = f"Completed ({actual_type.upper()}{' + AES-256' if enc_pw else ''})"
        job["status"] = "completed"
        job["finished_at"] = _utc_now()
        _log(f"ALL DONE! {actual_type.upper()} backup size: {round(total_out / (1024 * 1024), 1)} MB saved in {backup_dir}")

        if req.schedule_id:
            with _db() as conn:
                conn.execute(
                    "UPDATE system_backup_schedules SET last_run_at = ?, last_status = ?, last_backup_name = ? WHERE id = ?",
                    (_utc_now(), f"success ({actual_type})", job["backup_name"], req.schedule_id),
                )
        try:
            await _send_backup_alert(
                f"System Backup ({job['backup_name']})",
                "success",
                f"{actual_type.upper()}{' Encrypted' if enc_pw else ''} backup of {disk['path']} ({round(total_out / (1024**3), 2)} GB) -> {backup_dir}",
            )
        except Exception:
            pass

    except asyncio.CancelledError:
        job["status"] = "cancelled"
        job["current_step"] = "Cancelled by user"
        job["finished_at"] = _utc_now()
        _log("Backup cancelled by user.")
    except Exception as exc:
        job["status"] = "failed"
        job["error"] = str(exc)
        job["current_step"] = f"Failed: {exc}"
        job["finished_at"] = _utc_now()
        _log(f"ERROR: {exc}")
        if req.schedule_id:
            with _db() as conn:
                conn.execute(
                    "UPDATE system_backup_schedules SET last_run_at = ?, last_status = ? WHERE id = ?",
                    (_utc_now(), f"failed: {str(exc)[:120]}", req.schedule_id),
                )
        try:
            await _send_backup_alert(f"System Backup ({job['backup_name']})", "failed", str(exc))
        except Exception:
            pass
    finally:
        for snap_dir in list(temp_snaps):
            try:
                subprocess.run(["btrfs", "subvolume", "delete", str(snap_dir)], capture_output=True, text=True, timeout=30)
                _log(f"Cleaned up temporary snapshot {snap_dir}")
            except Exception:
                pass


async def _launch_system_backup(req: SystemBackupStartRequest) -> dict[str, Any]:
    info = await asyncio.to_thread(_discover_system_disks)
    if not info.get("is_privileged"):
        raise HTTPException(
            status_code=403,
            detail="System/Disk imaging requires root/Administrator privileges. On Linux, run via the csi-cloudsync systemd service or sudo.",
        )

    disk = next((d for d in info.get("disks", []) if d["path"] == req.disk_path), None)
    if not disk:
        raise HTTPException(status_code=404, detail=f"Disk not found: {req.disk_path}")

    all_parts = disk.get("partitions", [])
    if req.mode == "system":
        if req.partitions:
            wanted = set(req.partitions)
            selected = [p for p in all_parts if p["path"] in wanted]
        else:
            selected = [p for p in all_parts if p.get("recommended_system")]
    elif req.mode == "disk":
        selected = [p for p in all_parts if req.include_swap or p.get("role") != "swap"]
    else:
        wanted = set(req.partitions)
        selected = [p for p in all_parts if p["path"] in wanted]

    if not req.include_swap:
        selected = [p for p in selected if p.get("role") != "swap"]
    if not selected:
        raise HTTPException(status_code=400, detail="Please select at least one partition to back up.")

    dest_root = Path(req.dest_dir).expanduser().resolve()
    try:
        dest_root.mkdir(parents=True, exist_ok=True)
        dest_dev = os.stat(dest_root).st_dev
        for p in selected:
            for mp in p.get("mountpoints", []):
                if mp and mp != "[SWAP]" and Path(mp).exists():
                    if os.stat(mp).st_dev == dest_dev:
                        raise HTTPException(
                            status_code=400,
                            detail=f"Destination '{dest_root}' is on the same partition ({p['path']} mounted at {mp}) being backed up. Please choose a different drive.",
                        )
    except HTTPException:
        raise
    except OSError as exc:
        raise HTTPException(status_code=400, detail=f"Cannot access destination directory '{req.dest_dir}': {exc}")

    running = [j for j in _SYS_BACKUP_JOBS.values() if j.get("status") == "running"]
    if running:
        raise HTTPException(status_code=409, detail=f"System backup '{running[0]['backup_name']}' is already running.")

    stamp = datetime.now().strftime("%Y-%m-%d_%H%M%S")
    safe_host = re.sub(r"[^A-Za-z0-9._-]+", "-", socket.gethostname()).strip("-") or "system"
    raw_name = (req.backup_name or f"{safe_host}_{req.mode}_{req.backup_type}_{stamp}").strip()
    backup_name = re.sub(r"[^A-Za-z0-9._-]+", "_", raw_name).strip("_") or f"sysbackup_{stamp}"
    backup_dir = dest_root / backup_name

    job_id = f"sys_{uuid.uuid4().hex[:8]}"
    _SYS_BACKUP_JOBS[job_id] = {
        "id": job_id,
        "backup_name": backup_name,
        "backup_dir": str(backup_dir),
        "dest_dir": str(dest_root),
        "mode": req.mode,
        "engine": req.engine,
        "compression": req.compression,
        "backup_type": req.backup_type,
        "actual_backup_type": req.backup_type,
        "encrypted": bool((req.encrypt_password or "").strip()),
        "disk_path": disk["path"],
        "disk_model": disk["model"],
        "partitions": [p["path"] for p in selected],
        "status": "running",
        "overall_pct": 0,
        "step_pct": 0,
        "current_step": "Initializing...",
        "current_bytes_in": 0,
        "current_bytes_out": 0,
        "speed_mbps": 0.0,
        "total_size_bytes": 0,
        "artifacts": [],
        "logs": [],
        "error": "",
        "cancel_requested": False,
        "started_at": _utc_now(),
        "finished_at": None,
    }
    _set_setting("sysbackup_last_dest", str(dest_root))
    asyncio.create_task(_run_system_backup_job(job_id, req, disk, selected))
    return _SYS_BACKUP_JOBS[job_id]


async def _sys_backup_scheduler_loop() -> None:
    while True:
        try:
            await asyncio.sleep(30)
            now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            with _db() as conn:
                rows = conn.execute(
                    "SELECT * FROM system_backup_schedules WHERE enabled = 1 AND next_run_at IS NOT NULL AND next_run_at <= ?",
                    (now_str,),
                ).fetchall()
            for r in rows:
                s = dict(r)
                next_run = _compute_next_sysbackup_run(s["schedule"], s["run_time"], s["run_dow"], s["run_dom"])
                with _db() as conn:
                    conn.execute("UPDATE system_backup_schedules SET next_run_at = ? WHERE id = ?", (next_run, s["id"]))
                try:
                    parts = json.loads(s.get("partitions_json") or "[]")
                except Exception:
                    parts = []
                try:
                    pw = _unseal_schedule_secret(s.get("encrypt_secret") or "")
                except Exception:
                    pw = ""
                req = SystemBackupStartRequest(
                    mode=s["mode"],
                    disk_path=s["disk_path"],
                    partitions=parts,
                    dest_dir=s["dest_dir"],
                    backup_name=f"{re.sub(r'[^A-Za-z0-9._-]+', '_', s['name'])}_{datetime.now().strftime('%Y-%m-%d_%H%M')}",
                    engine=s["engine"],
                    compression=s["compression"],
                    backup_type=s["backup_type"],
                    encrypt_password=pw,
                    keep_last=int(s.get("keep_last") or 0),
                    chain_key=s["id"],
                    schedule_id=s["id"],
                    include_swap=bool(s.get("include_swap")),
                    verify_checksum=bool(s.get("verify_checksum", 1)),
                )
                try:
                    await _launch_system_backup(req)
                except Exception as exc:
                    with _db() as conn:
                        conn.execute(
                            "UPDATE system_backup_schedules SET last_run_at = ?, last_status = ? WHERE id = ?",
                            (_utc_now(), f"skipped/error: {str(exc)[:120]}", s["id"]),
                        )
        except asyncio.CancelledError:
            break
        except Exception:
            await asyncio.sleep(15)


@app.get("/api/system-backup/disks", dependencies=[Depends(require_auth)])
async def system_backup_disks() -> dict[str, Any]:
    try:
        data = await asyncio.to_thread(_discover_system_disks)
        return {"status": "ok", **data}
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"Disk discovery failed: {exc}")


@app.post("/api/system-backup/start", dependencies=[Depends(require_auth)])
async def system_backup_start(req: SystemBackupStartRequest) -> dict[str, Any]:
    job = await _launch_system_backup(req)
    return {"status": "ok", "job": job}


@app.get("/api/system-backup/schedules", dependencies=[Depends(require_auth)])
async def system_backup_schedules_list() -> dict[str, Any]:
    with _db() as conn:
        rows = conn.execute("SELECT * FROM system_backup_schedules ORDER BY created_at DESC").fetchall()
    out = []
    for r in rows:
        d = dict(r)
        d["encrypted"] = bool(d.pop("encrypt_secret", ""))
        try:
            d["partitions"] = json.loads(d.pop("partitions_json", "[]"))
        except Exception:
            d["partitions"] = []
        out.append(d)
    return {"status": "ok", "schedules": out}


@app.post("/api/system-backup/schedules", dependencies=[Depends(require_auth)])
async def system_backup_schedules_create(req: SystemBackupScheduleRequest) -> dict[str, Any]:
    sid = f"syssched_{uuid.uuid4().hex[:8]}"
    next_run = _compute_next_sysbackup_run(req.schedule, req.run_time, req.run_dow, req.run_dom)
    sealed = _seal_schedule_secret(req.encrypt_password.strip()) if req.encrypt_password.strip() else ""
    with _db() as conn:
        conn.execute(
            """
            INSERT INTO system_backup_schedules (
                id, name, enabled, mode, disk_path, partitions_json, dest_dir, engine, compression,
                backup_type, encrypt_secret, schedule, run_time, run_dow, run_dom, keep_last,
                include_swap, verify_checksum, next_run_at, created_at
            ) VALUES (?, ?, 1, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                sid,
                req.name.strip(),
                req.mode,
                req.disk_path,
                json.dumps(req.partitions),
                req.dest_dir.strip(),
                req.engine,
                req.compression,
                req.backup_type,
                sealed,
                req.schedule,
                req.run_time,
                req.run_dow,
                req.run_dom,
                req.keep_last,
                1 if req.include_swap else 0,
                1 if req.verify_checksum else 0,
                next_run,
                _utc_now(),
            ),
        )
    _set_setting("sysbackup_last_dest", req.dest_dir.strip())
    return {"status": "ok", "id": sid, "next_run_at": next_run}


@app.post("/api/system-backup/schedules/{schedule_id}/toggle", dependencies=[Depends(require_auth)])
async def system_backup_schedule_toggle(schedule_id: str) -> dict[str, Any]:
    with _db() as conn:
        row = conn.execute("SELECT * FROM system_backup_schedules WHERE id = ?", (schedule_id,)).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="Schedule not found")
        s = dict(row)
        new_en = 0 if s["enabled"] else 1
        next_run = _compute_next_sysbackup_run(s["schedule"], s["run_time"], s["run_dow"], s["run_dom"]) if new_en else s["next_run_at"]
        conn.execute("UPDATE system_backup_schedules SET enabled = ?, next_run_at = ? WHERE id = ?", (new_en, next_run, schedule_id))
    return {"status": "ok", "id": schedule_id, "enabled": bool(new_en), "next_run_at": next_run}


@app.post("/api/system-backup/schedules/{schedule_id}/run", dependencies=[Depends(require_auth)])
async def system_backup_schedule_run_now(schedule_id: str) -> dict[str, Any]:
    with _db() as conn:
        row = conn.execute("SELECT * FROM system_backup_schedules WHERE id = ?", (schedule_id,)).fetchone()
    if not row:
        raise HTTPException(status_code=404, detail="Schedule not found")
    s = dict(row)
    parts = json.loads(s.get("partitions_json") or "[]")
    pw = _unseal_schedule_secret(s.get("encrypt_secret") or "") if s.get("encrypt_secret") else ""
    req = SystemBackupStartRequest(
        mode=s["mode"],
        disk_path=s["disk_path"],
        partitions=parts,
        dest_dir=s["dest_dir"],
        backup_name=f"{re.sub(r'[^A-Za-z0-9._-]+', '_', s['name'])}_{datetime.now().strftime('%Y-%m-%d_%H%M%S')}",
        engine=s["engine"],
        compression=s["compression"],
        backup_type=s["backup_type"],
        encrypt_password=pw,
        keep_last=int(s.get("keep_last") or 0),
        chain_key=s["id"],
        schedule_id=s["id"],
        include_swap=bool(s.get("include_swap")),
        verify_checksum=bool(s.get("verify_checksum", 1)),
    )
    job = await _launch_system_backup(req)
    return {"status": "ok", "job": job}


@app.delete("/api/system-backup/schedules/{schedule_id}", dependencies=[Depends(require_auth)])
async def system_backup_schedule_delete(schedule_id: str) -> dict[str, Any]:
    with _db() as conn:
        conn.execute("DELETE FROM system_backup_schedules WHERE id = ?", (schedule_id,))
    return {"status": "ok", "id": schedule_id}


@app.get("/api/system-backup/jobs", dependencies=[Depends(require_auth)])
async def system_backup_jobs() -> dict[str, Any]:
    jobs = sorted(_SYS_BACKUP_JOBS.values(), key=lambda j: j.get("started_at") or "", reverse=True)
    return {"status": "ok", "jobs": jobs[:20], "last_dest": _get_setting("sysbackup_last_dest", "")}


@app.post("/api/system-backup/jobs/{job_id}/cancel", dependencies=[Depends(require_auth)])
async def system_backup_cancel(job_id: str) -> dict[str, Any]:
    job = _SYS_BACKUP_JOBS.get(job_id)
    if not job:
        raise HTTPException(status_code=404, detail="Job not found")
    job["cancel_requested"] = True
    for proc in _SYS_BACKUP_PROCS.get(job_id, []):
        try:
            proc.terminate()
        except Exception:
            pass
    return {"status": "ok", "id": job_id}


@app.get("/api/system-backup/backups", dependencies=[Depends(require_auth)])
async def system_backup_list(dest_dir: str = "") -> dict[str, Any]:
    roots: list[Path] = []
    if dest_dir.strip():
        roots.append(Path(dest_dir.strip()))
    last_dest = _get_setting("sysbackup_last_dest", "")
    if last_dest:
        roots.append(Path(last_dest))
    try:
        info = await asyncio.to_thread(_discover_system_disks)
        for d in info.get("destinations", []):
            roots.append(Path(d["suggested_dir"]))
    except Exception:
        pass

    seen: set[str] = set()
    backups: list[dict[str, Any]] = []
    for r in roots:
        if not r.is_dir():
            continue
        try:
            for ch in r.iterdir():
                mf = ch / "backup-manifest.json"
                if mf.is_file():
                    key = str(ch.resolve())
                    if key in seen:
                        continue
                    seen.add(key)
                    try:
                        data = json.loads(mf.read_text(encoding="utf-8"))
                        readme = ch / "RESTORE-README.txt"
                        data["restore_guide"] = readme.read_text(encoding="utf-8") if readme.is_file() else ""
                        backups.append(data)
                    except Exception:
                        pass
        except OSError:
            pass
    backups.sort(key=lambda b: b.get("created_at") or "", reverse=True)
    return {"status": "ok", "backups": backups[:30]}


# ---------- Visual Bare-Metal System & Disk Restore + Verify Engine ----------

class SystemBackupVerifyRequest(BaseModel):
    backup_dir: str = Field(..., min_length=1, max_length=512)
    encrypt_password: str = ""


class SystemBackupRestorePreviewRequest(BaseModel):
    backup_dir: str = Field(..., min_length=1, max_length=512)
    target_disk: str = ""
    encrypt_password: str = ""


class SystemBackupRestoreStartRequest(BaseModel):
    backup_dir: str = Field(..., min_length=1, max_length=512)
    target_disk: str = Field(..., min_length=1, max_length=128)
    confirm_disk: str = Field(..., min_length=1, max_length=128)
    encrypt_password: str = ""
    verify_checksum: bool = True
    restore_partition_table: bool = True
    reinstall_grub: bool = True


def _map_partition_path(src_part: str, target_disk: str) -> str:
    m = re.search(r"(\d+)$", src_part.strip())
    if not m:
        return target_disk
    pnum = m.group(1)
    if target_disk and target_disk[-1].isdigit():
        return f"{target_disk}p{pnum}"
    return f"{target_disk}{pnum}"


def _verify_csie_password(enc_file: Path, password: str) -> tuple[bool, str]:
    import struct
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM

    if not password:
        return (False, "Backup is encrypted — please enter the AES-256-GCM decryption password.")
    try:
        with open(enc_file, "rb") as fin:
            if fin.read(5) != CSIE_MAGIC:
                return (False, f"Invalid encrypted header in {enc_file.name}")
            salt = fin.read(16)
            fin.read(4)
            hdr = fin.read(4)
            if len(hdr) < 4:
                return (False, f"Truncated encrypted file: {enc_file.name}")
            (ct_len,) = struct.unpack(">I", hdr)
            if ct_len == 0:
                return (True, "OK")
            nonce = fin.read(12)
            ct = fin.read(ct_len)
        key = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, 200_000, dklen=32)
        AESGCM(key).decrypt(nonce, ct, (0).to_bytes(8, "big"))
        return (True, "OK")
    except Exception:
        return (False, "Incorrect decryption password (AES-256-GCM authentication failed).")


def _resolve_restore_chain(backup_dir: Path) -> tuple[list[tuple[Path, dict[str, Any]]], str]:
    mf_path = backup_dir / "backup-manifest.json"
    if not mf_path.is_file():
        raise ValueError(f"backup-manifest.json not found in '{backup_dir}'")

    chain: list[tuple[Path, dict[str, Any]]] = []
    visited: set[str] = set()
    cur_dir = backup_dir.resolve()
    missing_parent = ""

    while True:
        key = str(cur_dir)
        if key in visited:
            break
        visited.add(key)
        mf = cur_dir / "backup-manifest.json"
        if not mf.is_file():
            missing_parent = cur_dir.name
            break
        data = json.loads(mf.read_text(encoding="utf-8"))
        chain.append((cur_dir, data))
        parent_name = (data.get("parent_backup") or "").strip()
        if not parent_name:
            break
        parent_dir = cur_dir.parent / parent_name
        if not (parent_dir / "backup-manifest.json").is_file():
            missing_parent = parent_name
            break
        cur_dir = parent_dir.resolve()

    chain.reverse()  # Oldest FULL base first -> newest incremental last
    return (chain, missing_parent)


def _decompress_pipeline_cmd(compression: str) -> list[str] | None:
    if compression == "zstd" and shutil.which("zstd"):
        return ["zstd", "-d", "-q", "-c"]
    if compression in ("gzip", "zstd"):
        if shutil.which("pigz"):
            return ["pigz", "-d", "-c"]
        if shutil.which("gzip"):
            return ["gzip", "-d", "-c"]
    return None


async def _stream_file_to_cmd(
    job: dict[str, Any],
    job_id: str,
    src_file: Path,
    dest_cmd: list[str],
    compression: str,
    encrypted: bool = False,
    encrypt_password: str = "",
    step_label: str = "",
) -> int:
    import struct
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM

    decomp_cmd = _decompress_pipeline_cmd(compression)
    total_src = src_file.stat().st_size if src_file.exists() else 0
    started = time.monotonic()

    if decomp_cmd:
        p_dec = await asyncio.create_subprocess_exec(*decomp_cmd, stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
        p_dst = await asyncio.create_subprocess_exec(*dest_cmd, stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
        _SYS_BACKUP_PROCS[job_id] = [p_dec, p_dst]
        first_stdin = p_dec.stdin
    else:
        p_dec = None
        p_dst = await asyncio.create_subprocess_exec(*dest_cmd, stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
        _SYS_BACKUP_PROCS[job_id] = [p_dst]
        first_stdin = p_dst.stdin

    async def _feed_source() -> int:
        read_bytes = 0
        assert first_stdin is not None
        try:
            if encrypted:
                with open(src_file, "rb") as fin:
                    if fin.read(5) != CSIE_MAGIC:
                        raise RuntimeError(f"Invalid CSIE1 header in {src_file.name}")
                    salt = fin.read(16)
                    fin.read(4)
                    read_bytes += 25
                    key = hashlib.pbkdf2_hmac("sha256", encrypt_password.encode("utf-8"), salt, 200_000, dklen=32)
                    aesgcm = AESGCM(key)
                    idx = 0
                    while True:
                        if job.get("cancel_requested"):
                            raise asyncio.CancelledError()
                        hdr = fin.read(4)
                        if len(hdr) < 4:
                            raise RuntimeError(f"Truncated encrypted stream in {src_file.name}")
                        (ct_len,) = struct.unpack(">I", hdr)
                        read_bytes += 4
                        if ct_len == 0:
                            break
                        nonce = fin.read(12)
                        ct = fin.read(ct_len)
                        read_bytes += 12 + len(ct)
                        pt = aesgcm.decrypt(nonce, ct, idx.to_bytes(8, "big"))
                        first_stdin.write(pt)
                        await first_stdin.drain()
                        idx += 1
                        elapsed = max(0.2, time.monotonic() - started)
                        job["current_bytes_in"] = read_bytes
                        job["current_bytes_out"] = read_bytes
                        job["speed_mbps"] = round((read_bytes / (1024 * 1024)) / elapsed, 1)
                        if total_src > 0:
                            job["step_pct"] = min(99, int((read_bytes / total_src) * 100))
            else:
                with open(src_file, "rb") as fin:
                    while True:
                        if job.get("cancel_requested"):
                            raise asyncio.CancelledError()
                        chunk = fin.read(1024 * 1024)
                        if not chunk:
                            break
                        first_stdin.write(chunk)
                        await first_stdin.drain()
                        read_bytes += len(chunk)
                        elapsed = max(0.2, time.monotonic() - started)
                        job["current_bytes_in"] = read_bytes
                        job["current_bytes_out"] = read_bytes
                        job["speed_mbps"] = round((read_bytes / (1024 * 1024)) / elapsed, 1)
                        if total_src > 0:
                            job["step_pct"] = min(99, int((read_bytes / total_src) * 100))
        finally:
            try:
                first_stdin.close()
            except Exception:
                pass
        return read_bytes

    async def _bridge_dec_to_dst() -> None:
        if not p_dec:
            return
        assert p_dec.stdout is not None and p_dst.stdin is not None
        try:
            while True:
                if job.get("cancel_requested"):
                    raise asyncio.CancelledError()
                chunk = await p_dec.stdout.read(1024 * 1024)
                if not chunk:
                    break
                p_dst.stdin.write(chunk)
                await p_dst.stdin.drain()
        finally:
            try:
                p_dst.stdin.close()
            except Exception:
                pass

    try:
        if p_dec:
            await asyncio.gather(_feed_source(), _bridge_dec_to_dst())
            rc_dec = await p_dec.wait()
            rc_dst = await p_dst.wait()
            err_dec = (await p_dec.stderr.read()).decode(errors="ignore").strip() if p_dec.stderr else ""
            err_dst = (await p_dst.stderr.read()).decode(errors="ignore").strip() if p_dst.stderr else ""
            if rc_dec != 0:
                raise RuntimeError(f"{step_label} decompressor failed (rc={rc_dec}): {err_dec[:400]}")
            if rc_dst != 0:
                raise RuntimeError(f"{step_label} restore command failed (rc={rc_dst}): {err_dst[:400]}")
        else:
            await _feed_source()
            rc_dst = await p_dst.wait()
            err_dst = (await p_dst.stderr.read()).decode(errors="ignore").strip() if p_dst.stderr else ""
            if rc_dst != 0:
                raise RuntimeError(f"{step_label} restore command failed (rc={rc_dst}): {err_dst[:400]}")
    except asyncio.CancelledError:
        for p in ([p_dec, p_dst] if p_dec else [p_dst]):
            try:
                p.terminate()
            except Exception:
                pass
        raise
    finally:
        _SYS_BACKUP_PROCS.pop(job_id, None)

    job["step_pct"] = 100
    return total_src


def _verify_backup_dir_sync(backup_dir: Path, password: str = "") -> dict[str, Any]:
    chain, missing_parent = _resolve_restore_chain(backup_dir)
    if missing_parent:
        return {"ok": False, "error": f"Broken incremental chain: missing parent backup '{missing_parent}'."}

    checked_files = 0
    for cdir, manifest in chain:
        encrypted = bool(manifest.get("encrypted"))
        arts = manifest.get("artifacts", [])
        if encrypted:
            first_enc = next((cdir / a["file"] for a in arts if (cdir / a["file"]).is_file()), None)
            if first_enc:
                pw_ok, pw_msg = _verify_csie_password(first_enc, password)
                if not pw_ok:
                    return {"ok": False, "error": pw_msg, "encrypted": True}
        sha_file = cdir / "SHA256SUMS.txt"
        if sha_file.is_file():
            for line in sha_file.read_text(encoding="utf-8").splitlines():
                line = line.strip()
                if not line:
                    continue
                parts = line.split(None, 1)
                if len(parts) != 2:
                    continue
                expected_hash, fname = parts[0].strip(), parts[1].strip()
                fpath = cdir / fname
                if not fpath.is_file():
                    return {"ok": False, "error": f"Missing backup image: {fpath}"}
                h = hashlib.sha256()
                with open(fpath, "rb") as fh:
                    for blk in iter(lambda: fh.read(4 * 1024 * 1024), b""):
                        h.update(blk)
                if h.hexdigest().lower() != expected_hash.lower():
                    return {"ok": False, "error": f"SHA-256 mismatch on {fname}! Backup file may be corrupted."}
                checked_files += 1
        else:
            for a in arts:
                if not (cdir / a["file"]).is_file():
                    return {"ok": False, "error": f"Missing backup image: {cdir / a['file']}"}
                checked_files += 1
    return {
        "ok": True,
        "chain_length": len(chain),
        "checked_files": checked_files,
        "encrypted": any(bool(m.get("encrypted")) for _, m in chain),
    }


async def _run_system_restore_job(
    job_id: str,
    req: SystemBackupRestoreStartRequest,
    chain: list[tuple[Path, dict[str, Any]]],
    target_disk_info: dict[str, Any],
) -> None:
    job = _SYS_BACKUP_JOBS[job_id]
    log = job["logs"]

    def _log(msg: str) -> None:
        ts = datetime.now().strftime("%H:%M:%S")
        log.append(f"[{ts}] {msg}")
        if len(log) > 250:
            del log[:-250]

    target_disk = req.target_disk.strip()
    temp_mounts: list[Path] = []
    latest_dir, latest_manifest = chain[-1]
    base_dir, base_manifest = chain[0]
    pw = (req.encrypt_password or "").strip()

    try:
        _log(f"Starting Bare-Metal Restore of '{latest_manifest.get('backup_name')}' ({len(chain)} backup step(s)) -> {target_disk}")

        # Step 1: Verify encryption password & SHA-256 checksums BEFORE touching target disk
        if req.verify_checksum or any(bool(m.get("encrypted")) for _, m in chain):
            job["current_step"] = "Verifying backup integrity & encryption key (before writing to disk)"
            _log("Verifying encryption key & SHA-256 checksums across restore chain...")
            vres = await asyncio.to_thread(_verify_backup_dir_sync, latest_dir, pw)
            if not vres.get("ok"):
                raise RuntimeError(vres.get("error") or "Backup verification failed")
            _log(f"Verification PASSED ({vres.get('checked_files', 0)} image file(s) verified).")
        job["overall_pct"] = 10

        # Step 2: Unmount any active partitions / swap on target disk
        job["current_step"] = f"Unmounting partitions on {target_disk}"
        for p in target_disk_info.get("partitions", []):
            p_path = p.get("path", "")
            for mp in p.get("mountpoints", []):
                if mp == "[SWAP]":
                    subprocess.run(["swapoff", p_path], capture_output=True, timeout=15)
                elif mp:
                    _log(f"Unmounting {mp} ({p_path})...")
                    subprocess.run(["umount", "-R", mp], capture_output=True, timeout=20)
        job["overall_pct"] = 15

        # Step 3: Restore GPT / MBR Partition Table
        sfdisk_file = latest_dir / "partition-table.sfdisk"
        if not sfdisk_file.is_file():
            sfdisk_file = base_dir / "partition-table.sfdisk"
        if req.restore_partition_table and sfdisk_file.is_file() and shutil.which("sfdisk"):
            job["current_step"] = f"Restoring GPT/MBR partition table onto {target_disk}"
            _log(f"Applying partition table from {sfdisk_file.name} to {target_disk}...")
            sf_txt = sfdisk_file.read_text(encoding="utf-8")
            src_disk = latest_manifest.get("disk_path", "")
            if src_disk and src_disk != target_disk:
                sf_txt = sf_txt.replace(src_disk, target_disk)
            p_sf = subprocess.run(["sfdisk", "--force", target_disk], input=sf_txt, text=True, capture_output=True, timeout=30)
            if p_sf.returncode != 0:
                raise RuntimeError(f"sfdisk failed on {target_disk}: {p_sf.stderr.strip()}")
            subprocess.run(["partprobe", target_disk], capture_output=True, timeout=15)
            subprocess.run(["udevadm", "settle"], capture_output=True, timeout=15)
            await asyncio.sleep(1.5)
            _log("Partition table restored cleanly.")
        job["overall_pct"] = 22

        # Read source lsblk.json for original filesystem UUIDs
        lsblk_info: dict[str, Any] = {}
        lsblk_file = latest_dir / "lsblk.json"
        if lsblk_file.is_file():
            try:
                lsblk_info = json.loads(lsblk_file.read_text(encoding="utf-8"))
            except Exception:
                pass
        uuid_by_src_part = {p.get("path"): p.get("uuid", "") for p in lsblk_info.get("partitions", []) if p.get("path")}

        # Step 4: Restore EFI / Raw images (always use latest snapshot's EFI/raw images)
        raw_arts = [a for a in latest_manifest.get("artifacts", []) if a.get("kind") == "raw_img"]
        btrfs_steps = [(cdir, m, a) for cdir, m in chain for a in m.get("artifacts", []) if a.get("kind") == "btrfs_send"]
        tar_steps = [(cdir, m, a) for cdir, m in chain for a in m.get("artifacts", []) if a.get("kind") == "tar_archive"]
        total_ops = max(1, len(raw_arts) + len(btrfs_steps) + len(tar_steps))
        done_ops = 0

        restored_efi_part = ""
        restored_root_part = ""
        restored_root_btrfs = False

        for art in raw_arts:
            if job.get("cancel_requested"):
                raise asyncio.CancelledError()
            tgt_part = _map_partition_path(art["partition"], target_disk)
            if art.get("role") == "efi":
                restored_efi_part = tgt_part
            if art.get("role") == "os_root":
                restored_root_part = tgt_part
            src_img = latest_dir / art["file"]
            job["step_pct"] = 0
            job["current_step"] = f"Restoring {art['file']} -> {tgt_part} ({art.get('role', '').upper()})"
            _log(f"Writing raw image {art['file']} -> {tgt_part}")
            await _stream_file_to_cmd(
                job,
                job_id,
                src_img,
                ["dd", f"of={tgt_part}", "bs=4M", "conv=fsync", "status=none"],
                latest_manifest.get("compression", "zstd"),
                encrypted=bool(art.get("encrypted") or latest_manifest.get("encrypted")),
                encrypt_password=pw,
                step_label=art["file"],
            )
            done_ops += 1
            job["overall_pct"] = 22 + int((done_ops / total_ops) * 68)
            _log(f"Restored {tgt_part} cleanly.")

        # Step 5: Restore Btrfs FULL -> Incremental chains per partition
        btrfs_by_part: dict[str, list[tuple[Path, dict[str, Any], dict[str, Any]]]] = {}
        for item in btrfs_steps:
            btrfs_by_part.setdefault(item[2]["partition"], []).append(item)

        for src_part, steps in btrfs_by_part.items():
            tgt_part = _map_partition_path(src_part, target_disk)
            orig_uuid = uuid_by_src_part.get(src_part, "")
            if any(a.get("role") == "os_root" for _, _, a in steps):
                restored_root_part = tgt_part
                restored_root_btrfs = True
            job["current_step"] = f"Formatting Btrfs {tgt_part}"
            mkfs_cmd = ["mkfs.btrfs", "-f"]
            if orig_uuid:
                mkfs_cmd += ["-U", orig_uuid]
            mkfs_cmd.append(tgt_part)
            _log(f"Formatting {tgt_part} as Btrfs" + (f" (UUID {orig_uuid})" if orig_uuid else ""))
            p_mk = subprocess.run(mkfs_cmd, capture_output=True, text=True, timeout=60)
            if p_mk.returncode != 0:
                raise RuntimeError(f"mkfs.btrfs failed on {tgt_part}: {p_mk.stderr.strip()}")

            mnt = Path(f"/tmp/csi_restore_{job_id}_{Path(tgt_part).name}")
            mnt.mkdir(parents=True, exist_ok=True)
            p_mnt = subprocess.run(["mount", tgt_part, str(mnt)], capture_output=True, text=True, timeout=30)
            if p_mnt.returncode != 0:
                raise RuntimeError(f"mount {tgt_part} failed: {p_mnt.stderr.strip()}")
            temp_mounts.append(mnt)

            latest_snap_by_subvol: dict[str, str] = {}
            for cdir, manifest, art in steps:
                if job.get("cancel_requested"):
                    raise asyncio.CancelledError()
                before_entries = {p.name for p in mnt.iterdir()}
                job["step_pct"] = 0
                inc_lbl = "INCREMENTAL" if art.get("incremental") else "FULL BASE"
                job["current_step"] = f"Receiving Btrfs {inc_lbl}: {art['file']} -> {tgt_part}"
                _log(f"Running btrfs receive ({inc_lbl}): {art['file']}")
                await _stream_file_to_cmd(
                    job,
                    job_id,
                    cdir / art["file"],
                    ["btrfs", "receive", "-q", str(mnt)],
                    manifest.get("compression", "zstd"),
                    encrypted=bool(art.get("encrypted") or manifest.get("encrypted")),
                    encrypt_password=pw,
                    step_label=art["file"],
                )
                after_entries = {p.name for p in mnt.iterdir()}
                new_entries = sorted(after_entries - before_entries)
                subvol_name = art.get("subvol") or "@"
                if new_entries:
                    latest_snap_by_subvol[subvol_name] = new_entries[-1]
                done_ops += 1
                job["overall_pct"] = 22 + int((done_ops / total_ops) * 68)

            # Promote latest received RO snapshots into writable @ / @home subvolumes
            for subvol_name, snap_name in latest_snap_by_subvol.items():
                snap_path = mnt / snap_name
                live_path = mnt / subvol_name
                if live_path.exists():
                    subprocess.run(["btrfs", "subvolume", "delete", str(live_path)], capture_output=True, timeout=30)
                _log(f"Creating writable Btrfs subvolume '{subvol_name}' from '{snap_name}'")
                p_prom = subprocess.run(["btrfs", "subvolume", "snapshot", str(snap_path), str(live_path)], capture_output=True, text=True, timeout=30)
                if p_prom.returncode != 0:
                    raise RuntimeError(f"Failed creating writable subvolume {subvol_name}: {p_prom.stderr.strip()}")
            subprocess.run(["sync"], timeout=20)
            subprocess.run(["umount", str(mnt)], capture_output=True, timeout=20)
            if mnt in temp_mounts:
                temp_mounts.remove(mnt)
            shutil.rmtree(mnt, ignore_errors=True)

        # Step 6: Restore ext4 / xfs / tar chains per partition
        tar_by_part: dict[str, list[tuple[Path, dict[str, Any], dict[str, Any]]]] = {}
        for item in tar_steps:
            tar_by_part.setdefault(item[2]["partition"], []).append(item)

        for src_part, steps in tar_by_part.items():
            tgt_part = _map_partition_path(src_part, target_disk)
            orig_uuid = uuid_by_src_part.get(src_part, "")
            fstype = (steps[0][2].get("fstype") or "ext4").lower()
            if any(a.get("role") == "os_root" for _, _, a in steps):
                restored_root_part = tgt_part
            if fstype == "xfs" and shutil.which("mkfs.xfs"):
                mk_cmd = ["mkfs.xfs", "-f"] + (["-m", f"uuid={orig_uuid}"] if orig_uuid else []) + [tgt_part]
            else:
                mk_cmd = ["mkfs.ext4", "-F"] + (["-U", orig_uuid] if orig_uuid else []) + [tgt_part]
            _log(f"Formatting {tgt_part} ({fstype})")
            p_mk = subprocess.run(mk_cmd, capture_output=True, text=True, timeout=60)
            if p_mk.returncode != 0:
                raise RuntimeError(f"mkfs failed on {tgt_part}: {p_mk.stderr.strip()}")

            mnt = Path(f"/tmp/csi_restore_{job_id}_{Path(tgt_part).name}")
            mnt.mkdir(parents=True, exist_ok=True)
            subprocess.run(["mount", tgt_part, str(mnt)], check=True, timeout=30)
            temp_mounts.append(mnt)
            for cdir, manifest, art in steps:
                job["step_pct"] = 0
                job["current_step"] = f"Extracting {art['file']} -> {tgt_part}"
                _log(f"Extracting {art['file']} -> {tgt_part}")
                await _stream_file_to_cmd(
                    job,
                    job_id,
                    cdir / art["file"],
                    ["tar", "--listed-incremental=/dev/null", "--xattrs", "--acls", "--numeric-owner", "-xf", "-", "-C", str(mnt)],
                    manifest.get("compression", "zstd"),
                    encrypted=bool(art.get("encrypted") or manifest.get("encrypted")),
                    encrypt_password=pw,
                    step_label=art["file"],
                )
                done_ops += 1
                job["overall_pct"] = 22 + int((done_ops / total_ops) * 68)
            subprocess.run(["sync"], timeout=20)
            subprocess.run(["umount", str(mnt)], capture_output=True, timeout=20)
            if mnt in temp_mounts:
                temp_mounts.remove(mnt)
            shutil.rmtree(mnt, ignore_errors=True)

        # Step 7: Recreate swap partition UUID if present in lsblk.json
        for p in lsblk_info.get("partitions", []):
            if p.get("role") == "swap" and p.get("path"):
                tgt_swap = _map_partition_path(p["path"], target_disk)
                if Path(tgt_swap).exists():
                    sw_cmd = ["mkswap"] + (["-U", p["uuid"]] if p.get("uuid") else []) + [tgt_swap]
                    subprocess.run(sw_cmd, capture_output=True, timeout=20)
                    _log(f"Recreated swap on {tgt_swap}" + (f" (UUID {p.get('uuid')})" if p.get("uuid") else ""))

        # Step 8: Optional GRUB UEFI bootloader repair
        if req.reinstall_grub and restored_root_part and restored_efi_part and shutil.which("chroot"):
            job["current_step"] = "Reinstalling GRUB/UEFI bootloader onto restored drive"
            _log(f"Reinstalling GRUB bootloader ({restored_root_part} + EFI {restored_efi_part})...")
            chroot_mnt = Path(f"/tmp/csi_grub_{job_id}")
            chroot_mnt.mkdir(parents=True, exist_ok=True)
            try:
                mnt_opts = ["-o", "subvol=@"] if restored_root_btrfs else []
                subprocess.run(["mount", *mnt_opts, restored_root_part, str(chroot_mnt)], check=True, timeout=20)
                temp_mounts.append(chroot_mnt)
                efi_dir = chroot_mnt / "boot" / "efi"
                efi_dir.mkdir(parents=True, exist_ok=True)
                subprocess.run(["mount", restored_efi_part, str(efi_dir)], check=True, timeout=20)
                for bdir in ("dev", "proc", "sys"):
                    subprocess.run(["mount", "--bind", f"/{bdir}", str(chroot_mnt / bdir)], check=True, timeout=15)
                p_gr = subprocess.run(["chroot", str(chroot_mnt), "grub-install", "--target=x86_64-efi", "--efi-directory=/boot/efi", "--removable", "--recheck"], capture_output=True, text=True, timeout=60)
                if p_gr.returncode == 0:
                    _log("GRUB UEFI bootloader installed cleanly (--removable fallback included).")
                else:
                    _log(f"GRUB install note (non-fatal): {p_gr.stderr.strip()[:200]}")
            except Exception as g_exc:
                _log(f"GRUB repair skipped (non-fatal, EFI image already restored): {g_exc}")
            finally:
                for sub in ("sys", "proc", "dev", "boot/efi"):
                    subprocess.run(["umount", "-l", str(chroot_mnt / sub)], capture_output=True, timeout=10)
                subprocess.run(["umount", "-l", str(chroot_mnt)], capture_output=True, timeout=10)
                if chroot_mnt in temp_mounts:
                    temp_mounts.remove(chroot_mnt)
                shutil.rmtree(chroot_mnt, ignore_errors=True)

        job["overall_pct"] = 100
        job["current_step"] = f"Restore completed cleanly onto {target_disk}! Ready to reboot."
        job["status"] = "completed"
        job["finished_at"] = _utc_now()
        _log(f"RESTORE COMPLETE! {target_disk} has been restored from '{latest_manifest.get('backup_name')}'. You can now reboot into the restored drive.")

    except asyncio.CancelledError:
        job["status"] = "cancelled"
        job["current_step"] = "Restore cancelled by user"
        job["finished_at"] = _utc_now()
        _log("Restore cancelled.")
    except Exception as exc:
        job["status"] = "failed"
        job["error"] = str(exc)
        job["current_step"] = f"Restore failed: {exc}"
        job["finished_at"] = _utc_now()
        _log(f"ERROR: {exc}")
    finally:
        for mnt in list(temp_mounts):
            try:
                subprocess.run(["umount", "-R", "-l", str(mnt)], capture_output=True, timeout=15)
                shutil.rmtree(mnt, ignore_errors=True)
            except Exception:
                pass


@app.post("/api/system-backup/restore/verify", dependencies=[Depends(require_auth)])
async def system_backup_restore_verify(req: SystemBackupVerifyRequest) -> dict[str, Any]:
    bdir = Path(req.backup_dir).expanduser().resolve()
    if not bdir.is_dir():
        raise HTTPException(status_code=404, detail=f"Backup folder not found: {bdir}")
    res = await asyncio.to_thread(_verify_backup_dir_sync, bdir, req.encrypt_password.strip())
    if not res.get("ok"):
        raise HTTPException(status_code=400, detail=res.get("error") or "Verification failed")
    return {"status": "ok", **res}


@app.post("/api/system-backup/restore/preview", dependencies=[Depends(require_auth)])
async def system_backup_restore_preview(req: SystemBackupRestorePreviewRequest) -> dict[str, Any]:
    bdir = Path(req.backup_dir).expanduser().resolve()
    try:
        chain, missing_parent = _resolve_restore_chain(bdir)
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc))

    info = await asyncio.to_thread(_discover_system_disks)
    disks = info.get("disks", [])
    latest_manifest = chain[-1][1]
    encrypted = any(bool(m.get("encrypted")) for _, m in chain)

    pw_status = "not_needed"
    if encrypted:
        if not req.encrypt_password.strip():
            pw_status = "required"
        else:
            first_enc = next((cdir / a["file"] for cdir, m in chain for a in m.get("artifacts", []) if (cdir / a["file"]).is_file()), None)
            if first_enc:
                ok, _ = _verify_csie_password(first_enc, req.encrypt_password.strip())
                pw_status = "valid" if ok else "invalid"

    warnings: list[str] = []
    if missing_parent:
        warnings.append(f"Missing parent backup '{missing_parent}' in incremental chain — restore requires the full chain.")
    if not info.get("is_privileged"):
        warnings.append("Running without root/Administrator rights — live disk restore requires root (systemd service or Live USB sudo).")

    target_blocked_reason = ""
    if req.target_disk:
        tdisk = next((d for d in disks if d["path"] == req.target_disk), None)
        if not tdisk:
            target_blocked_reason = f"Target disk {req.target_disk} not found."
        elif tdisk.get("is_os_disk"):
            target_blocked_reason = f"{req.target_disk} is your CURRENTLY BOOTED OS DRIVE. Boot from a Linux Live USB (or choose a secondary/spare SSD) to overwrite an OS drive safely."
        else:
            # Ensure backup folder is not located on the target disk
            try:
                b_dev = os.stat(bdir).st_dev
                for p in tdisk.get("partitions", []):
                    for mp in p.get("mountpoints", []):
                        if mp and mp != "[SWAP]" and Path(mp).exists() and os.stat(mp).st_dev == b_dev:
                            target_blocked_reason = f"The backup files themselves live on {req.target_disk} ({mp})! Copy the backup to another drive/USB first."
            except OSError:
                pass

    return {
        "status": "ok",
        "backup_dir": str(bdir),
        "backup_name": latest_manifest.get("backup_name"),
        "source_disk": latest_manifest.get("disk_path"),
        "source_model": latest_manifest.get("disk_model"),
        "source_size_bytes": latest_manifest.get("disk_size_bytes", 0),
        "encrypted": encrypted,
        "password_status": pw_status,
        "missing_parent": missing_parent,
        "chain": [
            {
                "backup_name": m.get("backup_name"),
                "type": m.get("actual_backup_type") or m.get("backup_type") or "full",
                "created_at": m.get("created_at"),
                "size_bytes": m.get("total_size_bytes", 0),
                "files": [a.get("file") for a in m.get("artifacts", [])],
            }
            for _, m in chain
        ],
        "disks": disks,
        "warnings": warnings,
        "target_blocked_reason": target_blocked_reason,
    }


@app.post("/api/system-backup/restore/start", dependencies=[Depends(require_auth)])
async def system_backup_restore_start(req: SystemBackupRestoreStartRequest) -> dict[str, Any]:
    if IS_WINDOWS:
        raise HTTPException(
            status_code=400,
            detail="On Windows, restore live system images via Windows Recovery (Shift + Restart -> Troubleshoot -> System Image Recovery).",
        )
    if req.confirm_disk.strip() != req.target_disk.strip():
        raise HTTPException(status_code=400, detail=f"Confirmation mismatch: type '{req.target_disk}' exactly to confirm disk overwrite.")

    info = await asyncio.to_thread(_discover_system_disks)
    if not info.get("is_privileged"):
        raise HTTPException(status_code=403, detail="Bare-metal disk restore requires root privileges.")

    tdisk = next((d for d in info.get("disks", []) if d["path"] == req.target_disk), None)
    if not tdisk:
        raise HTTPException(status_code=404, detail=f"Target disk not found: {req.target_disk}")
    if tdisk.get("is_os_disk"):
        raise HTTPException(
            status_code=400,
            detail=f"Safety lock: cannot overwrite currently booted OS disk {req.target_disk}. Boot from a Live USB or pick a spare target SSD.",
        )

    bdir = Path(req.backup_dir).expanduser().resolve()
    try:
        chain, missing_parent = _resolve_restore_chain(bdir)
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    if missing_parent:
        raise HTTPException(status_code=400, detail=f"Broken incremental chain: missing parent '{missing_parent}'.")

    # Prevent wiping the drive that stores the backup itself
    b_dev = os.stat(bdir).st_dev
    for p in tdisk.get("partitions", []):
        for mp in p.get("mountpoints", []):
            if mp and mp != "[SWAP]" and Path(mp).exists() and os.stat(mp).st_dev == b_dev:
                raise HTTPException(status_code=400, detail=f"Safety lock: backup files live on {req.target_disk} ({mp})!")

    # Verify password immediately before accepting the restore job
    if any(bool(m.get("encrypted")) for _, m in chain):
        first_enc = next((cdir / a["file"] for cdir, m in chain for a in m.get("artifacts", []) if (cdir / a["file"]).is_file()), None)
        if first_enc:
            ok, msg = _verify_csie_password(first_enc, req.encrypt_password.strip())
            if not ok:
                raise HTTPException(status_code=400, detail=msg)

    running = [j for j in _SYS_BACKUP_JOBS.values() if j.get("status") == "running"]
    if running:
        raise HTTPException(status_code=409, detail=f"Job '{running[0]['backup_name']}' is already running.")

    latest_m = chain[-1][1]
    job_id = f"res_{uuid.uuid4().hex[:8]}"
    _SYS_BACKUP_JOBS[job_id] = {
        "id": job_id,
        "backup_name": f"RESTORE: {latest_m.get('backup_name')}",
        "backup_dir": str(bdir),
        "dest_dir": req.target_disk,
        "mode": "restore",
        "engine": latest_m.get("engine", "smart"),
        "compression": latest_m.get("compression", "zstd"),
        "backup_type": "restore",
        "actual_backup_type": "restore",
        "encrypted": any(bool(m.get("encrypted")) for _, m in chain),
        "disk_path": req.target_disk,
        "disk_model": tdisk.get("model", ""),
        "partitions": latest_m.get("partitions", []),
        "status": "running",
        "overall_pct": 0,
        "step_pct": 0,
        "current_step": "Starting restore verification...",
        "current_bytes_in": 0,
        "current_bytes_out": 0,
        "speed_mbps": 0.0,
        "total_size_bytes": 0,
        "artifacts": [],
        "logs": [],
        "error": "",
        "cancel_requested": False,
        "started_at": _utc_now(),
        "finished_at": None,
    }
    asyncio.create_task(_run_system_restore_job(job_id, req, chain, tdisk))
    return {"status": "ok", "job": _SYS_BACKUP_JOBS[job_id]}


# ---------- v1.5.0 Pro Modules (100% Original MIT Clean-Room Implementations) ----------
# 1. Deduplicated Compressed Snapshot Engine (inspired by Restic / Borg / Kopia)
# 2. Backup Integrity Verification (rclone check / cryptcheck)
# 3. Cloud Duplicate Cleaner (rclone dedupe)
# 4. Cloud Drive Mount Manager (rclone mount)
# 5. Backup Analytics Dashboard

SNAP_CHUNK_SIZE = 1024 * 1024  # 1 MiB content-addressed chunks


class SnapshotCreateRequest(BaseModel):
    source_path: str
    repo_path: str
    label: str = "Snapshot"
    excludes: str = ""
    password: str = ""
    cloud_remote: str = ""
    cloud_path: str = ""


class SnapshotRepoRequest(BaseModel):
    repo_path: str
    password: str = ""


class SnapshotRestoreRequest(BaseModel):
    repo_path: str
    snapshot_id: str
    restore_path: str
    password: str = ""


class SnapshotPruneRequest(BaseModel):
    repo_path: str
    keep_last: int = Field(default=5, ge=0, le=500)
    keep_daily: int = Field(default=0, ge=0, le=365)
    keep_weekly: int = Field(default=0, ge=0, le=260)
    keep_monthly: int = Field(default=0, ge=0, le=120)


class IntegrityCheckRequest(BaseModel):
    source_remote: str
    source_path: str
    dest_remote: str
    dest_path: str
    one_way: bool = False


class BatchIntegrityCheckRequest(BaseModel):
    items: list[BatchPairItem] = Field(..., min_length=1, max_length=100)
    one_way: bool = False


class DedupeRequest(BaseModel):
    remote: str
    path: str = ""
    mode: str = Field(default="newest", pattern="^(newest|oldest|largest|smallest|rename|first|skip)$")
    dry_run: bool = True


class MountStartRequest(BaseModel):
    remote: str
    remote_path: str = ""
    mount_point: str
    read_only: bool = False


def _snap_excluded(rel_path: str, patterns: list[str]) -> bool:
    import fnmatch
    for pat in patterns:
        if fnmatch.fnmatch(rel_path, pat) or fnmatch.fnmatch(os.path.basename(rel_path), pat):
            return True
    return False


def _get_aesgcm():
    try:
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM
        return AESGCM
    except ImportError as exc:
        raise RuntimeError("Install 'cryptography' package for AES-256-GCM encrypted snapshots") from exc


def _derive_repo_key(repo_dir: Path, password: str, create_if_missing: bool = False) -> bytes:
    AESGCM = _get_aesgcm()
    meta_file = repo_dir / "repo_meta.json"
    if meta_file.exists():
        meta = json.loads(meta_file.read_text(encoding="utf-8"))
        salt = bytes.fromhex(meta["salt_hex"])
        key = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, 200_000, dklen=32)
        if meta.get("key_check_hex"):
            raw_chk = bytes.fromhex(meta["key_check_hex"])
            try:
                plain = AESGCM(key).decrypt(raw_chk[:12], raw_chk[12:], b"csi-repo-check")
                if plain != b"CSI-CLOUDSYNC-REPO-OK":
                    raise ValueError("Invalid snapshot repository password")
            except Exception as exc:
                raise ValueError("Invalid snapshot repository password") from exc
        return key
    if not create_if_missing:
        raise ValueError("Repository encryption metadata (repo_meta.json) not found")
    salt = secrets.token_bytes(16)
    key = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, 200_000, dklen=32)
    nonce = secrets.token_bytes(12)
    chk = nonce + AESGCM(key).encrypt(nonce, b"CSI-CLOUDSYNC-REPO-OK", b"csi-repo-check")
    meta_file.write_text(
        json.dumps({"encrypted": True, "cipher": "AES-256-GCM", "kdf": "PBKDF2-HMAC-SHA256-200k", "salt_hex": salt.hex(), "key_check_hex": chk.hex()}, indent=2),
        encoding="utf-8",
    )
    return key


def _create_dedup_snapshot_sync(
    src_dir: Path,
    repo_dir: Path,
    label: str,
    excludes: str,
    password: str = "",
) -> dict[str, Any]:
    t0 = time.time()
    chunks_dir = repo_dir / "chunks"
    snaps_dir = repo_dir / "snapshots"
    chunks_dir.mkdir(parents=True, exist_ok=True)
    snaps_dir.mkdir(parents=True, exist_ok=True)

    enc_key: bytes | None = None
    aesgcm = None
    if password.strip():
        enc_key = _derive_repo_key(repo_dir, password, create_if_missing=True)
        aesgcm = _get_aesgcm()(enc_key)

    ex_pats = [p.strip() for p in re.split(r"[,\n;]+", excludes or "") if p.strip()]
    snap_id = f"snap_{datetime.now().strftime('%Y%m%d_%H%M%S')}_{uuid.uuid4().hex[:6]}"
    files_manifest: list[dict[str, Any]] = []
    raw_bytes = 0
    stored_new_bytes = 0
    new_chunks = 0
    reused_chunks = 0
    ext = ".ze" if enc_key else ".z"

    for root, dirnames, filenames in os.walk(src_dir):
        dirnames[:] = sorted([d for d in dirnames if not d.startswith(".")])
        for fn in sorted(filenames):
            full = Path(root) / fn
            try:
                if full.is_symlink() or not full.is_file():
                    continue
                rel = str(full.relative_to(src_dir)).replace("\\", "/")
                if _snap_excluded(rel, ex_pats):
                    continue
                st = full.stat()
                f_chunks: list[str] = []
                f_size = 0
                with open(full, "rb") as fh:
                    while True:
                        buf = fh.read(SNAP_CHUNK_SIZE)
                        if not buf:
                            break
                        f_size += len(buf)
                        raw_bytes += len(buf)
                        h = (
                            hmac.new(enc_key, buf, hashlib.sha256).hexdigest()
                            if enc_key
                            else hashlib.sha256(buf).hexdigest()
                        )
                        f_chunks.append(h)
                        csub = chunks_dir / h[:2]
                        cpath = csub / f"{h}{ext}"
                        if cpath.exists():
                            reused_chunks += 1
                        else:
                            csub.mkdir(parents=True, exist_ok=True)
                            comp = zlib.compress(buf, level=6)
                            if aesgcm is not None:
                                nonce = secrets.token_bytes(12)
                                payload = nonce + aesgcm.encrypt(nonce, comp, h.encode("ascii"))
                            else:
                                payload = comp
                            tmp_c = csub / f".{h}.tmp"
                            tmp_c.write_bytes(payload)
                            os.replace(tmp_c, cpath)
                            new_chunks += 1
                            stored_new_bytes += len(payload)
                files_manifest.append({
                    "path": rel,
                    "size": f_size,
                    "mtime": int(st.st_mtime),
                    "chunks": f_chunks,
                })
            except (PermissionError, OSError):
                continue

    saved_pct = round((1.0 - (stored_new_bytes / raw_bytes)) * 100, 1) if raw_bytes > 0 else 0.0
    manifest = {
        "id": snap_id,
        "label": label.strip() or "Snapshot",
        "created_at": _utc_now(),
        "hostname": socket.gethostname(),
        "source_path": str(src_dir),
        "encrypted": bool(enc_key),
        "cipher": "AES-256-GCM" if enc_key else "none",
        "files_count": len(files_manifest),
        "raw_bytes": raw_bytes,
        "new_chunks": new_chunks,
        "reused_chunks": reused_chunks,
        "stored_new_bytes": stored_new_bytes,
        "saved_percent": max(0.0, saved_pct),
        "duration_sec": round(time.time() - t0, 2),
        "files": files_manifest,
    }
    (snaps_dir / f"{snap_id}.json").write_text(json.dumps(manifest, indent=2), encoding="utf-8")
    return {k: v for k, v in manifest.items() if k != "files"}


def _list_dedup_snapshots_sync(repo_dir: Path) -> dict[str, Any]:
    if not repo_dir.exists():
        raise FileNotFoundError(f"Snapshot repository folder not found: {repo_dir}")
    if not repo_dir.is_dir():
        raise ValueError(f"Snapshot repository path is not a folder: {repo_dir}")
    snaps_dir = repo_dir / "snapshots"
    chunks_dir = repo_dir / "chunks"
    snaps: list[dict[str, Any]] = []
    if snaps_dir.exists():
        for sf in sorted(snaps_dir.glob("*.json"), reverse=True):
            try:
                m = json.loads(sf.read_text(encoding="utf-8"))
                snaps.append({k: v for k, v in m.items() if k != "files"})
            except Exception:
                continue
    repo_bytes = 0
    chunk_count = 0
    if chunks_dir.exists():
        for root, _, files in os.walk(chunks_dir):
            for fn in files:
                if fn.endswith((".z", ".ze")):
                    chunk_count += 1
                    try:
                        repo_bytes += os.path.getsize(os.path.join(root, fn))
                    except OSError:
                        pass
    return {"snapshots": snaps, "chunk_count": chunk_count, "repo_bytes": repo_bytes}


def _read_chunk_verified(chunks_dir: Path, h: str, encrypted: bool, enc_key: bytes | None, aesgcm: Any) -> bytes:
    ext = ".ze" if encrypted else ".z"
    cpath = chunks_dir / h[:2] / f"{h}{ext}"
    if not cpath.exists():
        raise FileNotFoundError(f"Missing chunk {h}")
    blob = cpath.read_bytes()
    if encrypted:
        if enc_key is None or aesgcm is None:
            raise ValueError("Password required to decrypt encrypted snapshot")
        comp = aesgcm.decrypt(blob[:12], blob[12:], h.encode("ascii"))
        raw = zlib.decompress(comp)
        if hmac.new(enc_key, raw, hashlib.sha256).hexdigest() != h:
            raise ValueError(f"Corrupted encrypted chunk: {h}")
        return raw
    raw = zlib.decompress(blob)
    if hashlib.sha256(raw).hexdigest() != h:
        raise ValueError(f"Corrupted chunk detected: {h}")
    return raw


def _restore_dedup_snapshot_sync(repo_dir: Path, snap_id: str, restore_dir: Path, password: str = "") -> dict[str, Any]:
    if not re.match(r"^[A-Za-z0-9_-]{4,80}$", snap_id):
        raise ValueError("Invalid snapshot ID")
    sfile = repo_dir / "snapshots" / f"{snap_id}.json"
    if not sfile.exists():
        raise FileNotFoundError(f"Snapshot not found: {snap_id}")
    manifest = json.loads(sfile.read_text(encoding="utf-8"))
    is_enc = bool(manifest.get("encrypted", False))
    enc_key = None
    aesgcm = None
    if is_enc:
        if not password.strip():
            raise ValueError("This snapshot is AES-256-GCM encrypted — enter the snapshot password to restore")
        enc_key = _derive_repo_key(repo_dir, password, create_if_missing=False)
        aesgcm = _get_aesgcm()(enc_key)

    chunks_dir = repo_dir / "chunks"
    restore_dir.mkdir(parents=True, exist_ok=True)
    restored_files = 0
    restored_bytes = 0
    for f in manifest.get("files", []):
        rel = Path(f["path"])
        if rel.is_absolute() or ".." in rel.parts:
            continue
        out_path = restore_dir / rel
        out_path.parent.mkdir(parents=True, exist_ok=True)
        with open(out_path, "wb") as out_fh:
            for h in f.get("chunks", []):
                raw = _read_chunk_verified(chunks_dir, h, is_enc, enc_key, aesgcm)
                out_fh.write(raw)
                restored_bytes += len(raw)
        restored_files += 1
    return {"snapshot_id": snap_id, "encrypted": is_enc, "restored_files": restored_files, "restored_bytes": restored_bytes, "restore_path": str(restore_dir)}


def _verify_dedup_repo_sync(repo_dir: Path, password: str = "") -> dict[str, Any]:
    if not repo_dir.exists() or not repo_dir.is_dir():
        raise FileNotFoundError(f"Snapshot repository folder not found: {repo_dir}")
    snaps_dir = repo_dir / "snapshots"
    chunks_dir = repo_dir / "chunks"
    if not snaps_dir.exists() and not chunks_dir.exists():
        raise ValueError(f"Not an initialized snapshot repository (no snapshots/chunks found in {repo_dir})")
    ref_plain: set[str] = set()
    ref_enc: set[str] = set()
    snap_count = 0
    if snaps_dir.exists():
        for sf in snaps_dir.glob("*.json"):
            m = json.loads(sf.read_text(encoding="utf-8"))
            snap_count += 1
            target = ref_enc if m.get("encrypted") else ref_plain
            for f in m.get("files", []):
                target.update(f.get("chunks", []))
    enc_key = None
    aesgcm = None
    if ref_enc:
        if not password.strip():
            raise ValueError("Repository contains AES-256-GCM encrypted snapshots — provide password to verify encrypted chunks")
        enc_key = _derive_repo_key(repo_dir, password, create_if_missing=False)
        aesgcm = _get_aesgcm()(enc_key)

    missing = 0
    corrupt = 0
    verified = 0
    for is_enc, cset in ((False, ref_plain), (True, ref_enc)):
        for h in cset:
            try:
                _read_chunk_verified(chunks_dir, h, is_enc, enc_key, aesgcm)
                verified += 1
            except FileNotFoundError:
                missing += 1
            except Exception:
                corrupt += 1
    return {
        "status": "ok" if (missing == 0 and corrupt == 0) else "error",
        "snapshots_checked": snap_count,
        "chunks_verified": verified,
        "chunks_missing": missing,
        "chunks_corrupt": corrupt,
    }


def _prune_dedup_repo_sync(
    repo_dir: Path,
    keep_last: int = 5,
    keep_daily: int = 0,
    keep_weekly: int = 0,
    keep_monthly: int = 0,
) -> dict[str, Any]:
    if not repo_dir.exists() or not repo_dir.is_dir():
        raise FileNotFoundError(f"Snapshot repository folder not found: {repo_dir}")
    snaps_dir = repo_dir / "snapshots"
    chunks_dir = repo_dir / "chunks"
    if not snaps_dir.exists():
        raise ValueError(f"Not an initialized snapshot repository (no snapshots found in {repo_dir})")
    if keep_last <= 0 and keep_daily <= 0 and keep_weekly <= 0 and keep_monthly <= 0:
        raise ValueError("Specify at least one retention count (keep_last, keep_daily, keep_weekly, or keep_monthly)")

    entries: list[tuple[Path, dict[str, Any], datetime]] = []
    for sf in sorted(snaps_dir.glob("*.json"), reverse=True):
        try:
            m = json.loads(sf.read_text(encoding="utf-8"))
            dt = datetime.fromisoformat(m.get("created_at", "")).astimezone(timezone.utc)
        except Exception:
            m = {}
            dt = datetime.fromtimestamp(sf.stat().st_mtime, tz=timezone.utc)
        entries.append((sf, m, dt))
    entries.sort(key=lambda x: x[2], reverse=True)

    keep_set: set[Path] = set()
    # 1. Keep Last N
    for sf, _, _ in entries[:max(0, keep_last)]:
        keep_set.add(sf)
    # 2. GFS Daily (newest snapshot per distinct YYYY-MM-DD)
    if keep_daily > 0:
        seen_days: set[str] = set()
        for sf, _, dt in entries:
            dkey = dt.strftime("%Y-%m-%d")
            if dkey not in seen_days:
                seen_days.add(dkey)
                keep_set.add(sf)
                if len(seen_days) >= keep_daily:
                    break
    # 3. GFS Weekly (newest snapshot per distinct ISO YYYY-Www)
    if keep_weekly > 0:
        seen_weeks: set[str] = set()
        for sf, _, dt in entries:
            iso = dt.isocalendar()
            wkey = f"{iso.year}-W{iso.week:02d}"
            if wkey not in seen_weeks:
                seen_weeks.add(wkey)
                keep_set.add(sf)
                if len(seen_weeks) >= keep_weekly:
                    break
    # 4. GFS Monthly (newest snapshot per distinct YYYY-MM)
    if keep_monthly > 0:
        seen_months: set[str] = set()
        for sf, _, dt in entries:
            mkey = dt.strftime("%Y-%m")
            if mkey not in seen_months:
                seen_months.add(mkey)
                keep_set.add(sf)
                if len(seen_months) >= keep_monthly:
                    break

    keep_files = [sf for sf, _, _ in entries if sf in keep_set]
    remove_files = [sf for sf, _, _ in entries if sf not in keep_set]
    for sf in remove_files:
        sf.unlink(missing_ok=True)

    referenced: set[str] = set()
    for sf in keep_files:
        try:
            m = json.loads(sf.read_text(encoding="utf-8"))
            for f in m.get("files", []):
                referenced.update(f.get("chunks", []))
        except Exception:
            continue
    pruned_chunks = 0
    freed_bytes = 0
    if chunks_dir.exists():
        for root, _, files in os.walk(chunks_dir):
            for fn in files:
                if fn.endswith(".ze"):
                    h = fn[:-3]
                elif fn.endswith(".z"):
                    h = fn[:-2]
                else:
                    continue
                if h not in referenced:
                    p = Path(root) / fn
                    try:
                        freed_bytes += p.stat().st_size
                        p.unlink(missing_ok=True)
                        pruned_chunks += 1
                    except OSError:
                        pass
    return {
        "pruned_snapshots": len(remove_files),
        "pruned_chunks": pruned_chunks,
        "freed_bytes": freed_bytes,
        "kept_snapshots": len(keep_files),
    }


@app.post("/api/snapshots/create", dependencies=[Depends(require_auth)])
async def api_snapshot_create(req: SnapshotCreateRequest) -> dict[str, Any]:
    src = _is_allowed_local(req.source_path)
    repo = _is_allowed_local(req.repo_path)
    if not src.exists() or not src.is_dir():
        raise HTTPException(status_code=404, detail=f"Source folder not found: {src}")
    try:
        snap = await asyncio.to_thread(_create_dedup_snapshot_sync, src, repo, req.label, req.excludes, req.password)
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    cloud_job = None
    if req.cloud_remote.strip() and req.cloud_remote.strip() != "local":
        dst_spec = _build_spec(req.cloud_remote.strip(), req.cloud_path.strip() or f"Snapshots/{repo.name}")
        cloud_job = _start_sync_task(
            None,
            f"Snapshot Cloud Sync ({snap['id']})",
            str(repo),
            dst_spec,
            "mirror",
            "",
            "",
            source_remote="local",
            source_path=str(repo),
            dest_remote=req.cloud_remote.strip(),
            dest_path=req.cloud_path.strip() or f"Snapshots/{repo.name}",
        )
    return {"status": "ok", "snapshot": snap, "cloud_job": cloud_job}


@app.post("/api/snapshots/list", dependencies=[Depends(require_auth)])
async def api_snapshot_list(req: SnapshotRepoRequest) -> dict[str, Any]:
    repo = _is_allowed_local(req.repo_path)
    try:
        data = await asyncio.to_thread(_list_dedup_snapshots_sync, repo)
        return {"status": "ok", "repo_path": str(repo), **data}
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc))
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@app.post("/api/snapshots/restore", dependencies=[Depends(require_auth)])
async def api_snapshot_restore(req: SnapshotRestoreRequest) -> dict[str, Any]:
    repo = _is_allowed_local(req.repo_path)
    dest = _is_allowed_local(req.restore_path)
    try:
        res = await asyncio.to_thread(_restore_dedup_snapshot_sync, repo, req.snapshot_id.strip(), dest, req.password)
        return {"status": "ok", **res}
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@app.post("/api/snapshots/verify", dependencies=[Depends(require_auth)])
async def api_snapshot_verify(req: SnapshotRepoRequest) -> dict[str, Any]:
    repo = _is_allowed_local(req.repo_path)
    try:
        return await asyncio.to_thread(_verify_dedup_repo_sync, repo, req.password)
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@app.post("/api/snapshots/prune", dependencies=[Depends(require_auth)])
async def api_snapshot_prune(req: SnapshotPruneRequest) -> dict[str, Any]:
    repo = _is_allowed_local(req.repo_path)
    try:
        res = await asyncio.to_thread(
            _prune_dedup_repo_sync, repo, req.keep_last, req.keep_daily, req.keep_weekly, req.keep_monthly
        )
        return {"status": "ok", **res}
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc))


# ---------- Backup Integrity Check (rclone check / cryptcheck) ----------

def _is_rclone_check_summary_line(obj: str, msg: str) -> bool:
    ml = msg.lower().strip()
    if re.search(r"\b\d+\s+differences?\s+found\b", ml):
        return True
    if re.search(r"\b\d+\s+errors?\s+while\s+checking\b", ml):
        return True
    if ml.startswith("failed to check") or ml.startswith("failed to cryptcheck"):
        return True
    if ml.startswith("matching files") or re.search(r"^\d+\s+matching\s+files", ml):
        return True
    if not obj and ("differences found" in ml or "could not check" in ml):
        return True
    return False


async def _check_single_pair(
    source_remote: str,
    source_path: str,
    dest_remote: str,
    dest_path: str,
    one_way: bool = False,
) -> dict[str, Any]:
    src = _build_spec(source_remote, source_path)
    dst = _build_spec(dest_remote, dest_path)
    rem_types = {r["name"]: r["type"] for r in _list_rclone_remotes()}
    use_cryptcheck = rem_types.get(dest_remote) == "crypt" or rem_types.get(source_remote) == "crypt"
    subcmd = "cryptcheck" if use_cryptcheck else "check"
    args = [subcmd, src, dst, "--use-json-log"]
    if one_way:
        args.append("--one-way")
    rc, out, err = await _run_rclone_cmd(args, timeout=180)
    diffs: list[str] = []
    diff_items: list[dict[str, Any]] = []
    matching = 0
    src_norm = (source_path or src).rstrip("/\\")
    dst_norm = (dest_path or dst).rstrip("/\\")
    for line in (out + "\n" + err).splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            ev = json.loads(line)
            msg = str(ev.get("msg", ""))
            obj = str(ev.get("object", ""))
            lvl = str(ev.get("level", "")).lower()
            if "matching files" in msg:
                m = re.search(r"(\d+)\s+matching files", msg)
                if m:
                    matching = int(m.group(1))
            if _is_rclone_check_summary_line(obj, msg):
                continue
            if lvl in ("error", "warning") or "differ" in msg.lower() or "not in" in msg.lower():
                ml = msg.lower()
                if "file not in" in ml:
                    if (src_norm and src_norm in msg) or (src and src in msg):
                        kind = "extra_in_dest"
                    elif (dst_norm and dst_norm in msg) or (dst and dst in msg):
                        kind = "missing_in_dest"
                    else:
                        kind = "missing_in_dest"
                elif "differ" in ml:
                    kind = "mismatch"
                else:
                    kind = "error"
                diffs.append(f"{obj + ': ' if obj else ''}{msg}")
                diff_items.append({
                    "file": obj or "(general)",
                    "kind": kind,
                    "detail": msg,
                })
        except Exception:
            continue
    return {
        "status": "ok" if rc == 0 and len(diff_items) == 0 else "mismatch",
        "command": subcmd,
        "source_spec": src,
        "dest_spec": dst,
        "matching_files": matching,
        "differences_count": len(diff_items),
        "differences": diffs[:120],
        "diff_items": diff_items[:120],
    }


@app.post("/api/tools/check", dependencies=[Depends(require_auth)])
async def api_tools_check(req: IntegrityCheckRequest) -> dict[str, Any]:
    return await _check_single_pair(
        req.source_remote,
        req.source_path,
        req.dest_remote,
        req.dest_path,
        one_way=req.one_way,
    )


@app.post("/api/tools/check/batch", dependencies=[Depends(require_auth)])
async def api_tools_check_batch(req: BatchIntegrityCheckRequest) -> dict[str, Any]:
    sem = asyncio.Semaphore(6)

    async def _run_one(idx: int, it: BatchPairItem) -> dict[str, Any]:
        async with sem:
            r = await _check_single_pair(
                it.source_remote,
                it.source_path,
                it.dest_remote,
                it.dest_path,
                one_way=req.one_way,
            )
            main_folder = (it.source_path or it.source_remote).rstrip("/\\").split("/")[-1].split("\\")[-1] or it.source_remote
            for d in r["diff_items"]:
                d["batch_index"] = idx
                d["main_folder"] = main_folder
                d["source_spec"] = r["source_spec"]
                d["dest_spec"] = r["dest_spec"]
            return {
                "batch_index": idx,
                "main_folder": main_folder,
                **r,
            }

    results = await asyncio.gather(*(_run_one(i, it) for i, it in enumerate(req.items, 1)))
    all_items: list[dict[str, Any]] = []
    all_diffs: list[str] = []
    pair_summaries: list[dict[str, Any]] = []
    for r in results:
        all_items.extend(r["diff_items"])
        all_diffs.extend(f"[B{r['batch_index']} {r['main_folder']}] {x}" for x in r["differences"])
        pair_summaries.append({
            "batch_index": r["batch_index"],
            "main_folder": r["main_folder"],
            "source_spec": r["source_spec"],
            "dest_spec": r["dest_spec"],
            "status": r["status"],
            "matching_files": r["matching_files"],
            "differences_count": r["differences_count"],
        })

    total_diffs = len(all_items)
    verified_pairs = sum(1 for p in pair_summaries if p["status"] == "ok")
    return {
        "status": "ok" if total_diffs == 0 and verified_pairs == len(results) else "mismatch",
        "is_batch": True,
        "command": "check",
        "total_pairs": len(results),
        "verified_pairs": verified_pairs,
        "mismatch_pairs": len(results) - verified_pairs,
        "matching_files": sum(p["matching_files"] for p in pair_summaries),
        "differences_count": total_diffs,
        "pair_summaries": pair_summaries,
        "differences": all_diffs[:250],
        "diff_items": all_items[:250],
    }


# ---------- Cloud Duplicate Cleaner (rclone dedupe) ----------

@app.post("/api/tools/dedupe", dependencies=[Depends(require_auth)])
async def api_tools_dedupe(req: DedupeRequest) -> dict[str, Any]:
    if req.remote == "local" and not req.path.strip():
        raise HTTPException(
            status_code=400,
            detail="For Local Computer, enter a specific folder path to scan (e.g. /mnt/2401/1)",
        )
    spec = _build_spec(req.remote, req.path)
    args = ["dedupe", spec, "--dedupe-mode", req.mode, "-v"]
    if req.dry_run:
        args.append("--dry-run")
    rc, out, err = await _run_rclone_cmd(args, timeout=180)
    lines = [l.strip() for l in (out + "\n" + err).splitlines() if l.strip()]
    return {
        "status": "ok" if rc == 0 else "error",
        "spec": spec,
        "mode": req.mode,
        "dry_run": req.dry_run,
        "output": lines[-100:],
    }


# ---------- Cloud Drive Mount Manager (rclone mount) ----------

@app.get("/api/mounts", dependencies=[Depends(require_auth)])
async def api_list_mounts() -> dict[str, Any]:
    out = []
    for mid, m in list(ACTIVE_MOUNTS.items()):
        proc = m.get("proc")
        alive = proc is not None and proc.returncode is None
        out.append({
            "id": mid,
            "remote": m["remote"],
            "remote_path": m["remote_path"],
            "mount_point": m["mount_point"],
            "read_only": m["read_only"],
            "started_at": m["started_at"],
            "status": "mounted" if alive else "stopped",
            "error": m.get("error", ""),
        })
    return {"status": "ok", "mounts": out}


@app.post("/api/mounts/start", dependencies=[Depends(require_auth)])
async def api_start_mount(req: MountStartRequest) -> dict[str, Any]:
    if req.remote == "local":
        raise HTTPException(status_code=400, detail="Select a cloud or remote account to mount")
    spec = _build_spec(req.remote, req.remote_path)
    mp = _is_allowed_local(req.mount_point)
    mp_str = str(mp)
    for existing in ACTIVE_MOUNTS.values():
        eproc = existing.get("proc")
        if existing.get("mount_point") == mp_str and eproc is not None and eproc.returncode is None:
            raise HTTPException(status_code=400, detail=f"Mount folder is already mounted: {mp_str}")
    mp.mkdir(parents=True, exist_ok=True)
    try:
        if any(mp.iterdir()):
            raise HTTPException(status_code=400, detail=f"Mount folder must be empty before mounting: {mp_str}")
    except HTTPException:
        raise
    except Exception:
        pass
    args = ["mount", spec, mp_str, "--vfs-cache-mode", "full", "--dir-cache-time", "30s"]
    if req.read_only:
        args.append("--read-only")
    proc = await asyncio.create_subprocess_exec(
        RCLONE_BIN,
        *args,
        stdout=asyncio.subprocess.DEVNULL,
        stderr=asyncio.subprocess.PIPE,
        env=_rclone_env(),
    )
    mid = f"mnt_{uuid.uuid4().hex[:8]}"
    mount_rec: dict[str, Any] = {
        "id": mid,
        "remote": req.remote,
        "remote_path": req.remote_path,
        "mount_point": mp_str,
        "read_only": req.read_only,
        "started_at": _utc_now(),
        "proc": proc,
        "error": "",
    }
    err_tail: list[str] = []

    async def _drain_mount_stderr() -> None:
        assert proc.stderr is not None
        try:
            while True:
                line_b = await proc.stderr.readline()
                if not line_b:
                    break
                txt = line_b.decode("utf-8", "replace").strip()
                if txt:
                    err_tail.append(txt[:240])
                    if len(err_tail) > 20:
                        del err_tail[:-20]
                    mount_rec["error"] = err_tail[-1]
        except Exception:
            pass

    drain_task = asyncio.create_task(_drain_mount_stderr())
    await asyncio.sleep(1.5)
    if proc.returncode is not None:
        try:
            await asyncio.wait_for(drain_task, timeout=1.0)
        except Exception:
            pass
        err_msg = " | ".join(err_tail[-3:]) or f"exit code {proc.returncode}"
        raise HTTPException(
            status_code=400,
            detail=f"Mount failed (ensure FUSE/WinFsp/macFUSE is installed): {err_msg[:300]}",
        )
    mount_rec["_drain_task"] = drain_task
    ACTIVE_MOUNTS[mid] = mount_rec
    return {"status": "mounted", "id": mid, "mount_point": mp_str}


@app.post("/api/mounts/{mid}/stop", dependencies=[Depends(require_auth)])
async def api_stop_mount(mid: str) -> dict[str, Any]:
    m = ACTIVE_MOUNTS.get(mid)
    if not m:
        raise HTTPException(status_code=404, detail="Mount not found")
    proc = m.get("proc")
    if proc and proc.returncode is None:
        try:
            proc.terminate()
            await asyncio.wait_for(proc.wait(), timeout=5)
        except Exception:
            try:
                proc.kill()
            except Exception:
                pass
    if not IS_WINDOWS:
        for umnt in ("fusermount3", "fusermount", "umount"):
            if shutil.which(umnt):
                cmd = [umnt, "-u", m["mount_point"]] if "fusermount" in umnt else [umnt, m["mount_point"]]
                try:
                    p = await asyncio.create_subprocess_exec(*cmd, stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL)
                    await asyncio.wait_for(p.wait(), timeout=5)
                    break
                except Exception:
                    pass
    ACTIVE_MOUNTS.pop(mid, None)
    return {"status": "unmounted", "id": mid}


# ---------- Backup Analytics Dashboard ----------

@app.get("/api/analytics", dependencies=[Depends(require_auth)])
async def api_analytics() -> dict[str, Any]:
    with _db() as conn:
        totals = conn.execute(
            """
            SELECT
                COUNT(*) AS total_runs,
                SUM(CASE WHEN status = 'success' THEN 1 ELSE 0 END) AS ok_runs,
                SUM(CASE WHEN status = 'error' THEN 1 ELSE 0 END) AS err_runs,
                COALESCE(SUM(bytes_transferred), 0) AS total_bytes,
                COALESCE(SUM(files_transferred), 0) AS total_files
            FROM run_history
            """
        ).fetchone()
        prof_counts = conn.execute(
            """
            SELECT
                COUNT(*) AS total_profiles,
                SUM(CASE WHEN enabled = 1 AND schedule != 'manual' THEN 1 ELSE 0 END) AS scheduled_profiles,
                SUM(CASE WHEN enabled = 1 AND schedule = 'realtime' THEN 1 ELSE 0 END) AS realtime_profiles
            FROM sync_profiles
            """
        ).fetchone()
        recent = conn.execute(
            "SELECT substr(started_at, 1, 10) AS day, COUNT(*) AS runs, SUM(CASE WHEN status='success' THEN 1 ELSE 0 END) AS ok, COALESCE(SUM(bytes_transferred),0) AS bytes FROM run_history GROUP BY day ORDER BY day DESC LIMIT 7"
        ).fetchall()

    total_runs = int(totals["total_runs"] or 0)
    ok_runs = int(totals["ok_runs"] or 0)
    success_rate = round((ok_runs / total_runs) * 100, 1) if total_runs > 0 else 100.0
    active_mounts = sum(1 for m in ACTIVE_MOUNTS.values() if m.get("proc") and m["proc"].returncode is None)
    return {
        "status": "ok",
        "total_runs": total_runs,
        "ok_runs": ok_runs,
        "err_runs": int(totals["err_runs"] or 0),
        "success_rate": success_rate,
        "total_bytes": int(totals["total_bytes"] or 0),
        "total_files": int(totals["total_files"] or 0),
        "total_profiles": int(prof_counts["total_profiles"] or 0),
        "scheduled_profiles": int(prof_counts["scheduled_profiles"] or 0),
        "realtime_profiles": int(prof_counts["realtime_profiles"] or 0),
        "active_mounts": active_mounts,
        "connected_accounts": len(_list_rclone_remotes()),
        "daily": [dict(r) for r in reversed(recent)],
    }


# ---------- Headless CLI Runner (--run-file <.csisync>, --run-job <id|name>, --list-jobs) ----------

async def _cli_execute_profile_row(row: dict[str, Any]) -> int:
    init_db()
    job = _start_profile_row(row)
    job_id = job["job_id"]
    print(f"[CSI CloudSync] Starting task: {row.get('name', job_id)} (mode={row.get('mode', 'copy')})", flush=True)
    last_line = ""
    while True:
        cur = ACTIVE_JOBS.get(job_id)
        if not cur:
            break
        pct = float(cur.get("percent", 0.0) or 0.0)
        fd = int(cur.get("files_done", 0) or 0)
        ft = int(cur.get("files_total", 0) or 0)
        spd = float(cur.get("speed_bps", 0.0) or 0.0) / (1024 * 1024)
        cf = str(cur.get("current_file", "") or "")
        line = f"[{pct:5.1f}%] files {fd}/{ft} | {spd:.2f} MB/s" + (f" | {cf}" if cf else "")
        if line != last_line:
            print(line, flush=True)
            last_line = line
        if cur.get("status") != "running":
            status = cur.get("status", "unknown")
            summary = cur.get("summary", "")
            print(f"[CSI CloudSync] Finished: {status.upper()} — {summary}", flush=True)
            return 0 if status == "success" else 1
        await asyncio.sleep(0.4)
    return 1


def _cli_load_csisync_file(file_path: str) -> dict[str, Any]:
    p = Path(file_path).expanduser().resolve()
    if not p.exists() or not p.is_file():
        raise FileNotFoundError(f"Task file not found: {p}")
    data = json.loads(p.read_text(encoding="utf-8"))
    if isinstance(data.get("task"), dict):
        t = data["task"]
    elif isinstance(data.get("profiles"), list) and data["profiles"]:
        t = data["profiles"][0]
    elif isinstance(data, dict) and data.get("name"):
        t = data
    else:
        raise ValueError("Invalid .csisync / .json task file")
    bjson = t.get("batch_items_json", "")
    if not bjson and isinstance(t.get("batch_items"), list):
        bjson = json.dumps(t["batch_items"])
    return {
        "id": str(t.get("id") or f"file_{uuid.uuid4().hex[:8]}"),
        "name": str(t.get("name", p.stem)),
        "source_remote": str(t.get("source_remote", "local")),
        "source_path": str(t.get("source_path", "/")),
        "dest_remote": str(t.get("dest_remote", "local")),
        "dest_path": str(t.get("dest_path", "/")),
        "mode": str(t.get("mode", "copy")),
        "excludes": str(t.get("excludes", "")),
        "includes": str(t.get("includes", "")),
        "min_size": str(t.get("min_size", "")),
        "max_size": str(t.get("max_size", "")),
        "max_age": str(t.get("max_age", "")),
        "transfers": int(t.get("transfers", 4) or 4),
        "bwlimit": str(t.get("bwlimit", "")),
        "schedule": str(t.get("schedule", "manual")),
        "enabled": 1,
        "keep_versions": 1 if t.get("keep_versions") else 0,
        "retention_days": int(t.get("retention_days", 0) or 0),
        "checksum": 1 if t.get("checksum") else 0,
        "batch_items_json": str(bjson or ""),
        "pre_cmd": str(t.get("pre_cmd", "")),
        "post_cmd": str(t.get("post_cmd", "")),
    }


def _cli_main(argv: list[str]) -> int:
    import argparse

    parser = argparse.ArgumentParser(
        prog="csi-cloudsync",
        description="CSI CloudSync — Headless Batch Runner for .csisync task files and saved jobs",
    )
    parser.add_argument("task_file", nargs="?", help="Optional path to a .csisync task file to run immediately")
    parser.add_argument("--run-file", dest="run_file", help="Run a portable .csisync (or .json) task file headlessly")
    parser.add_argument("--run-job", dest="run_job", help="Run a saved job by ID or exact Name from cloudsync.db")
    parser.add_argument("--list-jobs", action="store_true", help="List all saved backup jobs")
    args = parser.parse_args(argv)

    if args.list_jobs:
        init_db()
        with _db() as conn:
            rows = conn.execute("SELECT id, name, mode, schedule, source_remote, source_path, dest_remote, dest_path FROM sync_profiles ORDER BY created_at DESC").fetchall()
        if not rows:
            print("No saved jobs found.")
            return 0
        for r in rows:
            print(f"{r['id']}  |  {r['name']}  |  {r['mode']}  |  {r['schedule']}  |  {r['source_remote']}:{r['source_path']} -> {r['dest_remote']}:{r['dest_path']}")
        return 0

    target_file = args.run_file or args.task_file
    if target_file:
        row = _cli_load_csisync_file(target_file)
        return asyncio.run(_cli_execute_profile_row(row))

    if args.run_job:
        init_db()
        key = args.run_job.strip()
        with _db() as conn:
            r = conn.execute("SELECT * FROM sync_profiles WHERE id = ? OR name = ? LIMIT 1", (key, key)).fetchone()
        if not r:
            print(f"[CSI CloudSync] Error: Saved job not found: {key}", file=sys.stderr)
            return 2
        return asyncio.run(_cli_execute_profile_row(dict(r)))

    parser.print_help()
    return 0


if __name__ == "__main__":
    raise SystemExit(_cli_main(sys.argv[1:]))

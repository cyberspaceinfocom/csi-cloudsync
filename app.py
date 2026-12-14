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
import socket
import sqlite3
import string
import subprocess
import sys
import time
import urllib.parse
import uuid
from contextlib import asynccontextmanager, contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterator

import httpx
from fastapi import Depends, FastAPI, HTTPException, Request, Response
from fastapi.responses import HTMLResponse, JSONResponse
from pydantic import BaseModel, Field

APP_TITLE = "CSI CloudSync"
IS_WINDOWS = os.name == "nt"
IS_MACOS = sys.platform == "darwin"
APP_DIR = Path(__file__).resolve().parent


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

# Active jobs & OAuth sessions in memory
ACTIVE_JOBS: dict[str, dict[str, Any]] = {}
OAUTH_SESSIONS: dict[str, dict[str, Any]] = {}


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
                sess["error"] = "OAuth did not complete. Please try again."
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

def _parse_excludes(excludes: str) -> list[str]:
    args: list[str] = []
    for item in re.split(r"[,\n;]+", excludes or ""):
        clean = item.strip()
        if clean:
            args.extend(["--exclude", clean])
    return args


def _build_sync_args(
    source_spec: str,
    dest_spec: str,
    mode: str,
    excludes: str = "",
    bwlimit: str = "",
    dry_run: bool = False,
    bisync_resync: bool = False,
) -> list[str]:
    if mode == "mirror":
        cmd = ["sync", source_spec, dest_spec]
    elif mode == "twoway":
        cmd = ["bisync", source_spec, dest_spec, "--create-empty-src-dirs", "--recover"]
        if bisync_resync:
            cmd.append("--resync")
    else:
        cmd = ["copy", source_spec, dest_spec]

    cmd.extend(["--transfers", "4", "--checkers", "8", "--stats", "1s", "--use-json-log", "-v"])
    if dry_run:
        cmd.append("--dry-run")
    cmd.extend(_parse_excludes(excludes))
    if bwlimit and re.match(r"^\d+(\.\d+)?[kKmMgG]?$", bwlimit.strip()):
        cmd.extend(["--bwlimit", bwlimit.strip()])
    return cmd


async def _execute_sync_job(
    job_id: str,
    profile_id: str | None,
    profile_name: str,
    source_spec: str,
    dest_spec: str,
    mode: str,
    excludes: str,
    bwlimit: str,
) -> None:
    started_at = _utc_now()
    # For twoway bisync, check if first run needs --resync
    bisync_resync = False
    if mode == "twoway":
        marker = DATA_DIR / f"bisync_{hashlib.sha1(f'{source_spec}|{dest_spec}'.encode()).hexdigest()[:12]}.ok"
        if not marker.exists():
            bisync_resync = True
    else:
        marker = None

    args = _build_sync_args(
        source_spec, dest_spec, mode, excludes, bwlimit, dry_run=False, bisync_resync=bisync_resync
    )
    job = ACTIVE_JOBS[job_id]
    job["command_preview"] = f"rclone {args[0]} {source_spec} -> {dest_spec}"

    with _db() as conn:
        conn.execute(
            """
            INSERT INTO run_history (id, profile_id, profile_name, source_spec, dest_spec, mode, status, started_at)
            VALUES (?, ?, ?, ?, ?, ?, 'running', ?)
            """,
            (job_id, profile_id, profile_name, source_spec, dest_spec, mode, started_at),
        )

    proc = await asyncio.create_subprocess_exec(
        RCLONE_BIN,
        *args,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        env=_rclone_env(),
    )
    job["proc"] = proc
    log_lines: list[str] = []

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
                    pct = round((done / total) * 100, 1) if total > 0 else (100.0 if done > 0 else 0.0)
                    job["bytes_done"] = done
                    job["bytes_total"] = total
                    job["files_done"] = int(stats.get("transfers") or 0)
                    job["files_total"] = int(stats.get("totalTransfers") or 0)
                    job["speed_bps"] = float(stats.get("speed") or 0.0)
                    job["eta_sec"] = stats.get("eta")
                    job["percent"] = pct
                    job["errors"] = int(stats.get("errors") or 0)
                    transferring = stats.get("transferring") or []
                    if transferring and isinstance(transferring, list):
                        job["current_file"] = str(transferring[0].get("name", ""))
                else:
                    msg = ev.get("msg", "")
                    obj = ev.get("object", "")
                    lvl = ev.get("level", "info").upper()
                    pretty = f"[{lvl}] {obj + ': ' if obj else ''}{msg}".strip()
                    if pretty:
                        log_lines.append(pretty)
                        job["logs"] = log_lines[-80:]
            except Exception:
                log_lines.append(line[:240])
                job["logs"] = log_lines[-80:]

    assert proc.stdout is not None and proc.stderr is not None
    await asyncio.gather(_read_stream(proc.stdout), _read_stream(proc.stderr))
    rc = await proc.wait()

    if job.get("cancelled"):
        final_status = "cancelled"
        summary = "Cancelled by user"
    elif rc == 0:
        final_status = "success"
        job["percent"] = 100.0
        summary = f"Synced {job['files_done']} files ({job['bytes_done'] / (1024*1024):.2f} MiB)"
        if marker is not None:
            marker.write_text(_utc_now(), encoding="utf-8")
    else:
        final_status = "error"
        last_err = next((l for l in reversed(log_lines) if "[ERROR]" in l or "Failed" in l), f"Exit code {rc}")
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
                "\n".join(log_lines[-40:]),
                job_id,
            ),
        )
        if profile_id:
            conn.execute(
                "UPDATE sync_profiles SET last_run_at = ?, last_status = ? WHERE id = ?",
                (finished_at, final_status, profile_id),
            )


def _start_sync_task(
    profile_id: str | None,
    profile_name: str,
    source_spec: str,
    dest_spec: str,
    mode: str,
    excludes: str,
    bwlimit: str,
) -> dict[str, Any]:
    job_id = f"sync_{uuid.uuid4().hex[:10]}"
    ACTIVE_JOBS[job_id] = {
        "job_id": job_id,
        "profile_id": profile_id,
        "profile_name": profile_name,
        "source_spec": source_spec,
        "dest_spec": dest_spec,
        "mode": mode,
        "status": "running",
        "started_at": _utc_now(),
        "finished_at": None,
        "percent": 0.0,
        "bytes_done": 0,
        "bytes_total": 0,
        "files_done": 0,
        "files_total": 0,
        "speed_bps": 0.0,
        "eta_sec": None,
        "errors": 0,
        "current_file": "",
        "summary": "Starting...",
        "logs": [],
        "cancelled": False,
    }
    asyncio.create_task(
        _execute_sync_job(job_id, profile_id, profile_name, source_spec, dest_spec, mode, excludes, bwlimit)
    )
    return {k: v for k, v in ACTIVE_JOBS[job_id].items() if k != "proc"}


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
                if _schedule_due(r["schedule"], r["last_run_at"]):
                    try:
                        src = _build_spec(r["source_remote"], r["source_path"])
                        dst = _build_spec(r["dest_remote"], r["dest_path"])
                        _start_sync_task(
                            pid, r["name"], src, dst, r["mode"], r["excludes"], r["bwlimit"]
                        )
                    except Exception:
                        pass
        except Exception:
            pass
        await asyncio.sleep(30)


@asynccontextmanager
async def lifespan(_app: FastAPI):
    init_db()
    task = asyncio.create_task(_scheduler_loop())
    try:
        yield
    finally:
        task.cancel()


app = FastAPI(title=APP_TITLE, version="1.0", lifespan=lifespan)


# ---------- Pydantic Models ----------

class LoginRequest(BaseModel):
    username: str
    password: str


class OAuthStartRequest(BaseModel):
    name: str = Field(..., min_length=2, max_length=40)
    provider: str = Field(..., pattern="^(onedrive|drive|dropbox)$")


class OAuthManualTokenRequest(BaseModel):
    name: str = Field(..., min_length=2, max_length=40)
    provider: str = Field(..., pattern="^(onedrive|drive|dropbox)$")
    token_json: str = Field(..., min_length=10)


class RemoteCreateRequest(BaseModel):
    name: str = Field(..., min_length=2, max_length=40)
    type: str = Field(..., pattern="^(sftp|ftp|smb|webdav|s3)$")
    host: str = ""
    port: str = ""
    user: str = ""
    password: str = ""
    url: str = ""
    vendor: str = "nextcloud"
    domain: str = ""
    s3_provider: str = "AWS"
    access_key_id: str = ""
    secret_access_key: str = ""
    region: str = ""
    endpoint: str = ""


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
    mode: str = Field(default="copy", pattern="^(copy|mirror|twoway)$")
    excludes: str = ""
    bwlimit: str = ""
    profile_id: str | None = None
    profile_name: str = "Quick Sync"


class ProfileCreateRequest(BaseModel):
    id: str | None = None
    name: str = Field(..., min_length=2, max_length=80)
    source_remote: str
    source_path: str
    dest_remote: str
    dest_path: str
    mode: str = Field(default="copy", pattern="^(copy|mirror|twoway)$")
    excludes: str = ""
    bwlimit: str = ""
    schedule: str = Field(default="manual", pattern="^(manual|hourly|every_6h|daily_02:00|weekly_sun_03:00)$")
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
        "version": "1.3.0",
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

@app.get("/api/remotes", dependencies=[Depends(require_auth)])
async def get_remotes() -> dict[str, Any]:
    return {"status": "ok", "remotes": _list_rclone_remotes()}


@app.post("/api/remotes/create", dependencies=[Depends(require_auth)])
async def create_remote(req: RemoteCreateRequest) -> dict[str, Any]:
    name = req.name.strip()
    if not VALID_REMOTE_NAME.match(name):
        raise HTTPException(status_code=400, detail="Name must be 2-40 chars (letters, numbers, _, -)")
    args = ["config", "create", name, req.type, "--non-interactive"]
    if req.type == "sftp":
        if not req.host or not req.user:
            raise HTTPException(status_code=400, detail="Host and username required for SFTP")
        args.extend([f"host={req.host.strip()}", f"user={req.user.strip()}", f"port={req.port.strip() or '22'}"])
        if req.password:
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

    rc, _, err = await _run_rclone_cmd(args, timeout=20)
    if rc != 0:
        raise HTTPException(status_code=400, detail=f"Failed to save account: {err[:300]}")
    return {"status": "ok", "name": name, "type": req.type, "remotes": _list_rclone_remotes()}


@app.post("/api/oauth/start", dependencies=[Depends(require_auth)])
async def oauth_start(req: OAuthStartRequest) -> dict[str, Any]:
    name = req.name.strip()
    if not VALID_REMOTE_NAME.match(name):
        raise HTTPException(status_code=400, detail="Account name must be 2-40 chars (letters, numbers, _, -)")
    # Cancel any existing pending OAuth process so port 53682 is free
    for old_sid, old in list(OAUTH_SESSIONS.items()):
        proc = old.get("proc")
        if proc and proc.returncode is None:
            try:
                proc.kill()
            except Exception:
                pass
            old["status"] = "cancelled"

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
    name = req.name.strip()
    if not VALID_REMOTE_NAME.match(name):
        raise HTTPException(status_code=400, detail="Invalid account name")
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


@app.delete("/api/remotes/{name}", dependencies=[Depends(require_auth)])
async def delete_remote(name: str) -> dict[str, Any]:
    rc, _, err = await _run_rclone_cmd(["config", "delete", name], timeout=15)
    if rc != 0:
        raise HTTPException(status_code=400, detail=err[:200])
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
    spec = _build_spec(req.remote, req.path)
    if req.remote == "local":
        Path(spec).mkdir(parents=True, exist_ok=True)
        return {"status": "ok", "path": spec}
    rc, _, err = await _run_rclone_cmd(["mkdir", spec], timeout=20)
    if rc != 0:
        raise HTTPException(status_code=400, detail=err[:240])
    return {"status": "ok", "path": req.path}


# ---------- Dual-Pane Compare & Run ----------

@app.post("/api/compare", dependencies=[Depends(require_auth)])
async def compare_pair(req: SyncPairRequest) -> dict[str, Any]:
    src = _build_spec(req.source_remote, req.source_path)
    dst = _build_spec(req.dest_remote, req.dest_path)
    dry_mode = "copy" if req.mode == "twoway" else req.mode
    args = _build_sync_args(src, dst, dry_mode, req.excludes, req.bwlimit, dry_run=True)
    rc, out, err = await _run_rclone_cmd(args, timeout=90)
    changes: list[dict[str, Any]] = []
    for line in (out + "\n" + err).splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            ev = json.loads(line)
            msg = str(ev.get("msg", ""))
            obj = str(ev.get("object", ""))
            if obj and ("Skipped copy" in msg or "Skipped update" in msg or "Skipped delete" in msg):
                action = "DELETE" if "delete" in msg.lower() else ("UPDATE" if "update" in msg.lower() else "COPY")
                changes.append({"action": action, "file": obj, "detail": msg})
        except Exception:
            continue
    return {
        "status": "ok" if rc == 0 else "warning",
        "source_spec": src,
        "dest_spec": dst,
        "mode": req.mode,
        "total_changes": len(changes),
        "changes": changes[:200],
        "note": "In Two-Way mode, preview shows Left -> Right changes; real run syncs both directions." if req.mode == "twoway" else "",
    }


@app.post("/api/jobs/run", dependencies=[Depends(require_auth)])
async def run_sync(req: SyncPairRequest) -> dict[str, Any]:
    src = _build_spec(req.source_remote, req.source_path)
    dst = _build_spec(req.dest_remote, req.dest_path)
    job = _start_sync_task(
        req.profile_id, req.profile_name, src, dst, req.mode, req.excludes, req.bwlimit
    )
    return {"status": "started", "job": job}


@app.get("/api/jobs/active", dependencies=[Depends(require_auth)])
async def get_active_jobs() -> dict[str, Any]:
    jobs = [
        {k: v for k, v in j.items() if k != "proc"}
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
        rows = conn.execute("SELECT * FROM run_history ORDER BY started_at DESC LIMIT 30").fetchall()
    return {"status": "ok", "history": [dict(r) for r in rows]}


# ---------- Saved Sync Profiles ----------

@app.get("/api/profiles", dependencies=[Depends(require_auth)])
async def list_profiles() -> dict[str, Any]:
    with _db() as conn:
        rows = conn.execute("SELECT * FROM sync_profiles ORDER BY created_at DESC").fetchall()
    return {"status": "ok", "profiles": [dict(r) for r in rows]}


@app.post("/api/profiles", dependencies=[Depends(require_auth)])
async def save_profile(req: ProfileCreateRequest) -> dict[str, Any]:
    # Validate specs exist
    _build_spec(req.source_remote, req.source_path)
    _build_spec(req.dest_remote, req.dest_path)
    pid = req.id or f"prof_{uuid.uuid4().hex[:8]}"
    now = _utc_now()
    with _db() as conn:
        existing = conn.execute("SELECT id FROM sync_profiles WHERE id = ?", (pid,)).fetchone()
        if existing:
            conn.execute(
                """
                UPDATE sync_profiles
                SET name=?, source_remote=?, source_path=?, dest_remote=?, dest_path=?,
                    mode=?, excludes=?, bwlimit=?, schedule=?, enabled=?
                WHERE id=?
                """,
                (
                    req.name.strip(), req.source_remote, req.source_path,
                    req.dest_remote, req.dest_path, req.mode, req.excludes,
                    req.bwlimit, req.schedule, 1 if req.enabled else 0, pid,
                ),
            )
        else:
            conn.execute(
                """
                INSERT INTO sync_profiles
                (id, name, source_remote, source_path, dest_remote, dest_path, mode, excludes, bwlimit, schedule, enabled, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    pid, req.name.strip(), req.source_remote, req.source_path,
                    req.dest_remote, req.dest_path, req.mode, req.excludes,
                    req.bwlimit, req.schedule, 1 if req.enabled else 0, now,
                ),
            )
    return {"status": "ok", "id": pid}


@app.post("/api/profiles/{pid}/run", dependencies=[Depends(require_auth)])
async def run_profile(pid: str) -> dict[str, Any]:
    with _db() as conn:
        r = conn.execute("SELECT * FROM sync_profiles WHERE id = ?", (pid,)).fetchone()
    if not r:
        raise HTTPException(status_code=404, detail="Profile not found")
    src = _build_spec(r["source_remote"], r["source_path"])
    dst = _build_spec(r["dest_remote"], r["dest_path"])
    job = _start_sync_task(pid, r["name"], src, dst, r["mode"], r["excludes"], r["bwlimit"])
    return {"status": "started", "job": job}


@app.delete("/api/profiles/{pid}", dependencies=[Depends(require_auth)])
async def delete_profile(pid: str) -> dict[str, Any]:
    with _db() as conn:
        conn.execute("DELETE FROM sync_profiles WHERE id = ?", (pid,))
    return {"status": "ok"}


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

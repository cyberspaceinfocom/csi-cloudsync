"""
CSI CloudSync — Native Desktop & CLI Launcher for Windows (.exe / .msi) builds.
- With CLI flags or a .csisync file: runs headless batch runner via app._cli_main().
- With no arguments: ensures the local CSI CloudSync server is running and opens the Web UI.
"""

from __future__ import annotations

import os
import sys
import threading
import time
import urllib.request
import webbrowser
from pathlib import Path


def _load_env_file(path: Path) -> None:
    if not path.is_file():
        return
    try:
        for raw_line in path.read_text(encoding="utf-8", errors="ignore").splitlines():
            line = raw_line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, value = line.split("=", 1)
            key = key.strip()
            value = value.strip().strip('"').strip("'")
            if key and key not in os.environ:
                os.environ[key] = value
    except OSError:
        pass


def _default_app_data_dir() -> Path:
    if os.name == "nt":
        return Path(os.getenv("LOCALAPPDATA") or str(Path.home())) / "CSI-CloudSync"
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Application Support" / "CSI-CloudSync"
    return Path.home() / ".local" / "share" / "csi-cloudsync"


def _bootstrap_env() -> None:
    _load_env_file(_default_app_data_dir() / "cloudsync.env")
    exe_dir = Path(sys.executable).resolve().parent if getattr(sys, "frozen", False) else Path(__file__).resolve().parent
    _load_env_file(exe_dir / "cloudsync.env")


def _server_healthy(url: str, timeout: float = 0.8) -> bool:
    try:
        with urllib.request.urlopen(f"{url}/health", timeout=timeout) as resp:
            return resp.status == 200
    except Exception:
        return False


def _wait_and_open_browser(url: str) -> None:
    for _ in range(40):
        if _server_healthy(url, timeout=0.5):
            break
        time.sleep(0.25)
    webbrowser.open(url)


def _ensure_stdio() -> None:
    """Prevent crashes under PyInstaller --windowed builds where stdout/stderr may be None."""
    if sys.stdout is not None and sys.stderr is not None:
        return
    try:
        base = _default_app_data_dir()
        base.mkdir(parents=True, exist_ok=True)
        log_file = open(base / "cloudsync.log", "a", encoding="utf-8", buffering=1)
    except OSError:
        log_file = open(os.devnull, "w", encoding="utf-8")
    if sys.stdout is None:
        sys.stdout = log_file
    if sys.stderr is None:
        sys.stderr = log_file


def main() -> int:
    _ensure_stdio()
    _bootstrap_env()
    args = sys.argv[1:]

    no_browser = False
    remaining: list[str] = []
    for arg in args:
        if arg in ("--no-browser", "--background"):
            no_browser = True
        else:
            remaining.append(arg)

    import app as cloudsync_app

    # Delegate CLI batch commands or .csisync task files directly to app._cli_main
    if remaining:
        return cloudsync_app._cli_main(remaining)

    host = os.getenv("CLOUDSYNC_HOST", "127.0.0.1").strip() or "127.0.0.1"
    try:
        port = int(os.getenv("CLOUDSYNC_PORT", "8091"))
    except ValueError:
        port = 8091

    browser_host = "127.0.0.1" if host in ("0.0.0.0", "::", "") else host
    url = f"http://{browser_host}:{port}"

    # If CSI CloudSync is already running on this port, just open the UI and exit cleanly
    if _server_healthy(url):
        if not no_browser:
            webbrowser.open(url)
        return 0

    if not no_browser:
        threading.Thread(target=_wait_and_open_browser, args=(url,), daemon=True).start()

    import uvicorn

    uvicorn.run(cloudsync_app.app, host=host, port=port, log_config=None)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

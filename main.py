"""
Altare entry point.

Altare's Python runtime starts apps with:
    gunicorn main:app --bind 0.0.0.0:$PORT

This module exposes:
  - `/` and `/health`  -> JSON health response (keeps Altare's health check happy)
  - `/logs`            -> live log viewer (supervisor + bot logging + raw output)

and supervises the actual mirror-leech Telegram bot (start.sh ->
update.py && python3 -m bot) as a background process, restarting it if it
crashes.  Bot output is teed into log files so it can be inspected at
/logs even when the platform hides runtime stdout.
"""

import fcntl
import html
import os
import platform
import shutil
import socket
import subprocess
import threading
import time
import urllib.request
import zipfile
from datetime import datetime, timezone

from flask import Flask, Response, jsonify

app = Flask(__name__)

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
LOG_DIR = os.path.join(BASE_DIR, "logs")
BIN_DIR = os.path.join(BASE_DIR, "bin")
SUPERVISOR_LOG = os.path.join(LOG_DIR, "supervisor.log")
BOT_LOG = os.path.join(LOG_DIR, "bot.log")
BOT_LOGGING_FILE = os.path.join(BASE_DIR, "log.txt")  # bot's own logging output
LOCK_PATH = os.path.join(BASE_DIR, ".bot-supervisor.lock")

os.makedirs(LOG_DIR, exist_ok=True)

# tool -> apt package needed for the bot to run outside the Docker image
REQUIRED_TOOLS = {
    "aria2c": "aria2",
    "qbittorrent-nox": "qbittorrent-nox",
    "7z": "p7zip-full",
    "curl": "curl",
    "ffmpeg": "ffmpeg",
    "git": "git",
    "unzip": "unzip",
}

# static, fully-static binaries for environments without root (user-space)
ARIA2_URL = {
    "x86_64": "https://github.com/abcfy2/aria2-static-build/releases/download/1.37.0/aria2-x86_64-linux-musl_static.zip",
    "aarch64": "https://github.com/abcfy2/aria2-static-build/releases/download/1.37.0/aria2-aarch64-linux-musl_static.zip",
}
QBIT_URL = {
    "x86_64": "https://github.com/userdocs/qbittorrent-nox-static/releases/download/release-5.3.1_v2.1.3/x86_64-qbittorrent-nox",
    "aarch64": "https://github.com/userdocs/qbittorrent-nox-static/releases/download/release-5.3.1_v2.1.3/aarch64-qbittorrent-nox",
}

_state = {
    "bot_pid": None,
    "bot_alive": False,
    "last_exit": None,
    "restarts": 0,
    "phase": "starting",
}


def log(message: str) -> None:
    stamp = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
    line = f"{stamp} [bot-supervisor] {message}"
    print(line, flush=True)
    try:
        with open(SUPERVISOR_LOG, "a") as fh:
            fh.write(line + "\n")
    except Exception:
        pass


def _run(cmd, timeout=600):
    return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)


def ensure_system_deps() -> None:
    """Best-effort install of the system tools the bot needs."""
    missing = [
        pkg for tool, pkg in REQUIRED_TOOLS.items() if shutil.which(tool) is None
    ]
    try:
        magic_ok = _run(["python3", "-c", "import magic"], timeout=30).returncode == 0
    except Exception:
        magic_ok = False
    if not magic_ok:
        missing.append("libmagic1")
    missing = list(dict.fromkeys(missing))  # de-duplicate, keep order

    if not missing:
        log("system dependencies: all present")
        return

    log(f"missing system packages: {', '.join(missing)} - trying apt-get")
    if not shutil.which("apt-get"):
        log("WARNING: apt-get not available - cannot install missing packages")
        return

    for prefix in ([], ["sudo", "-n"]):
        try:
            upd = _run(prefix + ["apt-get", "update", "-qq"], timeout=180)
            if upd.returncode != 0:
                continue
            res = _run(
                prefix + ["apt-get", "install", "-y", "-qq"] + missing,
                timeout=900,
            )
            if res.returncode == 0:
                log(f"installed: {', '.join(missing)}")
                return
            log(f"apt-get install failed: {res.stderr[-400:]}")
        except Exception as exc:
            log(f"apt-get attempt failed: {exc}")
    log("WARNING: could not install system packages - bot may fail to start")


def _download(url: str, dest: str, timeout: int = 240) -> bool:
    last = None
    for attempt in range(1, 4):
        try:
            with urllib.request.urlopen(url, timeout=timeout) as resp, open(
                dest, "wb"
            ) as out:
                shutil.copyfileobj(resp, out)
            return True
        except Exception as exc:
            last = exc
            log(f"download attempt {attempt}/3 failed ({url}): {exc}")
            time.sleep(3)
    log(f"download failed: {url} -> {last}")
    return False


def ensure_static_bins() -> None:
    """Download fully-static aria2c / qbittorrent-nox into ./bin (no root needed)."""
    os.makedirs(BIN_DIR, exist_ok=True)
    arch = platform.machine()
    if arch in ("arm64", "AMD64", "amd64"):
        arch = "x86_64" if arch in ("AMD64", "amd64") else "aarch64"

    aria2c_path = os.path.join(BIN_DIR, "aria2c")
    if not (shutil.which("aria2c") or os.path.isfile(aria2c_path)):
        url = ARIA2_URL.get(arch)
        if not url:
            log(f"no static aria2 build for arch={arch}")
        else:
            log(f"downloading static aria2c for {arch} ...")
            zip_path = os.path.join(BIN_DIR, "aria2.zip")
            if _download(url, zip_path):
                try:
                    with zipfile.ZipFile(zip_path) as zf:
                        member = next(
                            (n for n in zf.namelist() if os.path.basename(n) == "aria2c"),
                            None,
                        )
                        if member is None:
                            log(f"aria2c not found inside zip: {zf.namelist()}")
                        else:
                            with zf.open(member) as src, open(aria2c_path, "wb") as dst:
                                shutil.copyfileobj(src, dst)
                            os.chmod(aria2c_path, 0o755)
                            log("aria2c installed to bin/aria2c")
                except Exception as exc:
                    log(f"aria2 extract failed: {exc}")
                finally:
                    if os.path.exists(zip_path):
                        os.remove(zip_path)

    qbit_path = os.path.join(BIN_DIR, "qbittorrent-nox")
    if not (shutil.which("qbittorrent-nox") or os.path.isfile(qbit_path)):
        url = QBIT_URL.get(arch)
        if not url:
            log(f"no static qbittorrent-nox build for arch={arch}")
        else:
            log(f"downloading static qbittorrent-nox for {arch} ...")
            if _download(url, qbit_path):
                os.chmod(qbit_path, 0o755)
                log("qbittorrent-nox installed to bin/qbittorrent-nox")

    for tool in ("aria2c", "qbittorrent-nox"):
        path_tool = os.path.join(BIN_DIR, tool)
        ok = shutil.which(tool) or os.path.isfile(path_tool)
        log(f"check {tool}: {'OK' if ok else 'MISSING'}")


def _port_open(port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.settimeout(1)
        return sock.connect_ex(("127.0.0.1", port)) == 0


def _spawn_detached(cmd, env) -> None:
    try:
        subprocess.Popen(
            cmd,
            cwd=BASE_DIR,
            env=env,
            start_new_session=True,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
    except Exception as exc:
        log(f"spawn failed for {cmd[0]}: {exc}")


def start_download_daemons() -> None:
    """Make sure aria2c (6800) and qbittorrent-nox (8090) are up before the bot.

    The bot's own aria-nox.sh invocation is skipped in this environment
    (its 'cp /root/.netrc' step fails without root and breaks the && chain),
    so the supervisor owns the daemons instead.
    """
    if _port_open(6800) and _port_open(8090):
        log("download daemons already running (aria2:6800, qbittorrent:8090)")
        return

    env = os.environ.copy()
    env["PATH"] = BIN_DIR + os.pathsep + env.get("PATH", "")
    env.setdefault("HOME", BASE_DIR)

    log("starting aria2c + qbittorrent-nox (aria-nox.sh) ...")
    # DEVNULL instead of pipes: daemonized children can hold pipe FDs open
    try:
        subprocess.Popen(
            ["bash", os.path.join(BASE_DIR, "aria-nox.sh")],
            cwd=BASE_DIR,
            env=env,
            start_new_session=True,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
    except Exception as exc:
        log(f"aria-nox.sh could not be spawned: {exc} - trying direct start")

    waited = 0
    did_fallback = False
    while waited < 30:
        aria_up = _port_open(6800)
        qbit_up = _port_open(8090)
        if aria_up and qbit_up:
            log(f"daemons ready after ~{waited}s: aria2:6800 OK, qbittorrent:8090 OK")
            return
        if waited == 10 and not did_fallback:
            did_fallback = True
            if not aria_up:
                log("aria2 still down - direct start fallback")
                _spawn_detached(
                    [
                        os.path.join(BIN_DIR, "aria2c"),
                        "--enable-rpc=true",
                        "--rpc-listen-port=6800",
                        "--max-concurrent-downloads=1000",
                        "--split=10",
                        "--daemon=true",
                        "--continue=true",
                        "--check-certificate=false",
                        "--quiet=true",
                    ],
                    env,
                )
            if not qbit_up:
                log("qbittorrent still down - direct start fallback")
                _spawn_detached(
                    [
                        os.path.join(BIN_DIR, "qbittorrent-nox"),
                        "-d",
                        "--profile",
                        BASE_DIR,
                    ],
                    env,
                )
        time.sleep(1)
        waited += 1
    log(
        f"WARNING: daemons not ready after 30s "
        f"(aria2:{_port_open(6800)}, qbit:{_port_open(8090)})"
    )


def run_bot_forever() -> None:
    # only one supervisor (gunicorn worker) may run the bot
    try:
        lock_file = open(LOCK_PATH, "a+")
        fcntl.flock(lock_file, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        log("bot already supervised by another worker")
        return

    _state["phase"] = "supervisor-running"

    # clean up any stale bot process left by a previous worker/deploy
    try:
        _run(["pkill", "-f", "python3 -m bot"], timeout=15)
        time.sleep(2)
    except Exception:
        pass

    # fresh logs for this boot
    for path in (SUPERVISOR_LOG, BOT_LOG):
        try:
            open(path, "w").close()
        except Exception:
            pass

    log(f"supervisor started (pid={os.getpid()}, base={BASE_DIR})")

    ensure_system_deps()
    ensure_static_bins()

    restarts = 0
    while restarts <= 15:
        _state["phase"] = "bot-running"
        start_download_daemons()
        log("starting bot: bash start.sh")
        # tee keeps a file copy for /logs while still forwarding to platform stdout
        cmd = f"set -o pipefail; bash start.sh 2>&1 | tee -a {BOT_LOG}"
        env = os.environ.copy()
        env["PATH"] = BIN_DIR + os.pathsep + env.get("PATH", "")
        env.setdefault("HOME", BASE_DIR)
        try:
            proc = subprocess.Popen(
                ["bash", "-c", cmd], cwd=BASE_DIR, env=env
            )
        except OSError as exc:
            log(f"could not spawn start.sh: {exc}")
            restarts += 1
            time.sleep(10)
            continue

        _state["bot_pid"] = proc.pid
        _state["bot_alive"] = True
        returncode = proc.wait()
        _state["bot_alive"] = False
        _state["last_exit"] = returncode
        log(f"bot process exited with code {returncode}")

        if returncode == 0:
            log("clean exit - supervisor stopping")
            _state["phase"] = "stopped"
            return

        restarts += 1
        _state["restarts"] = restarts
        if restarts > 15:
            log("too many restarts - giving up. Fix the error in logs above and redeploy.")
            _state["phase"] = "giving-up"
            return
        delay = min(60, 5 * restarts)
        log(f"restarting bot in {delay}s (attempt {restarts + 1}/16)")
        _state["phase"] = "restarting"
        time.sleep(delay)


log("main.py imported - starting supervisor thread")
threading.Thread(
    target=run_bot_forever, daemon=True, name="bot-supervisor"
).start()


def _tail(path: str, max_bytes: int = 200_000, max_lines: int = 500) -> str:
    try:
        with open(path, "rb") as fh:
            fh.seek(0, 2)
            size = fh.tell()
            fh.seek(max(0, size - max_bytes))
            data = fh.read().decode("utf-8", "replace")
        lines = data.splitlines()[-max_lines:]
        return "\n".join(lines)
    except FileNotFoundError:
        return f"(no log yet: {os.path.basename(path)})"


@app.route("/")
@app.route("/health")
def health():
    return jsonify(
        status="ok",
        service="mirror-leech-bot",
        bot_alive=_state["bot_alive"],
        bot_pid=_state["bot_pid"],
        last_bot_exit=_state["last_exit"],
        restarts=_state["restarts"],
        phase=_state["phase"],
    )


@app.route("/logs")
def logs_page():
    supervisor = _tail(SUPERVISOR_LOG)
    bot_logging = _tail(BOT_LOGGING_FILE)
    bot_raw = _tail(BOT_LOG)
    page = f"""<!doctype html>
<html><head><meta charset="utf-8">
<meta http-equiv="refresh" content="5">
<title>mirror-bot logs</title>
<style>
body {{ background:#111; color:#ddd; font:13px/1.45 monospace; padding:16px; }}
h2 {{ color:#6cf; margin:18px 0 6px; }}
pre {{ white-space:pre-wrap; word-break:break-all; background:#000;
       padding:10px; border-radius:6px; border:1px solid #333; }}
.meta {{ color:#8c8; }}
</style></head><body>
<h2>&#128279; links</h2>
<pre>https://mirror-bot-custom-uploader.go.altare.global/
https://mirror-bot-custom-uploader.go.altare.global/health
https://mirror-bot-custom-uploader.go.altare.global/logs   (this page)</pre>
<h2>&#9881;&#65039; supervisor log</h2>
<pre>{html.escape(supervisor)}</pre>
<h2>&#128220; bot logging (log.txt)</h2>
<pre>{html.escape(bot_logging)}</pre>
<h2>&#128226; raw bot output (stdout/stderr)</h2>
<pre>{html.escape(bot_raw)}</pre>
<p class="meta">auto-refreshes every 5 seconds</p>
</body></html>"""
    return Response(page, mimetype="text/html")

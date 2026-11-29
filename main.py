"""
Altare entry point.

Altare's Python runtime starts apps with:
    gunicorn main:app --bind 0.0.0.0:$PORT

This module exposes a minimal Flask `app` for that health/port binding and
supervises the actual mirror-leech Telegram bot (start.sh ->
update.py && python3 -m bot) as a background process, restarting it if it
crashes.  All bot output goes to stdout so it shows up in Altare's logs
prefixed naturally by the processes themselves.
"""

import fcntl
import os
import shutil
import subprocess
import threading
import time

from flask import Flask, jsonify

app = Flask(__name__)

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
LOCK_PATH = os.path.join(BASE_DIR, ".bot-supervisor.lock")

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


def log(message: str) -> None:
    print(f"[bot-supervisor] {message}", flush=True)


def _run(cmd, timeout=600):
    return subprocess.run(
        cmd, capture_output=True, text=True, timeout=timeout
    )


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
    # de-duplicate while keeping order
    missing = list(dict.fromkeys(missing))

    if not missing:
        log("system dependencies: all present")
        return

    log(f"missing system packages: {', '.join(missing)} — trying apt-get")
    if not shutil.which("apt-get"):
        log("apt-get not available — cannot install missing packages")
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
    log("WARNING: could not install system packages — bot may fail to start")


def run_bot_forever() -> None:
    # only one supervisor (gunicorn worker) may run the bot
    try:
        lock_file = open(LOCK_PATH, "a+")
        fcntl.flock(lock_file, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        log("bot already supervised by another worker")
        return

    # clean up any stale bot process left by a previous worker/deploy
    try:
        _run(["pkill", "-f", "python3 -m bot"], timeout=15)
        time.sleep(2)
    except Exception:
        pass

    ensure_system_deps()

    restarts = 0
    while restarts <= 15:
        log("starting bot: bash start.sh")
        try:
            proc = subprocess.Popen(["bash", "start.sh"], cwd=BASE_DIR)
        except OSError as exc:
            log(f"could not spawn start.sh: {exc}")
            restarts += 1
            time.sleep(10)
            continue

        returncode = proc.wait()
        log(f"bot process exited with code {returncode}")

        if returncode == 0:
            log("clean exit — supervisor stopping")
            return

        restarts += 1
        if restarts > 15:
            log("too many restarts — giving up. Fix the error above and redeploy.")
            return
        delay = min(60, 5 * restarts)
        log(f"restarting bot in {delay}s (attempt {restarts + 1}/16)")
        time.sleep(delay)


threading.Thread(
    target=run_bot_forever, daemon=True, name="bot-supervisor"
).start()


@app.route("/")
@app.route("/health")
def health():
    return jsonify(status="ok", service="mirror-leech-bot")

#!/usr/bin/env bash
#
# mirror-bot-custom-uploader — one-shot deploy for Debian/Ubuntu VPS
# - installs Docker + docker compose plugin
# - clones the repo to /opt/mirrorbot
# - creates config.env and waits for you to fill the required fields
# - builds & starts the bot with restart:unless-stopped (auto-restarts on crash/reboot)
# - installs a systemd watchdog timer that re-launches the bot if it ever stops
#
# Usage:
#   sudo bash easy-deploy.sh            # fresh deploy (or update if already deployed)
#   sudo bash easy-deploy.sh --reset    # wipe /opt/mirrorbot and redeploy from scratch
#
set -euo pipefail

REPO_URL="https://github.com/netlify335-stack/mirror-bot-custom-uploader.git"
APP_DIR="/opt/mirrorbot"
CONTAINER_NAME="mirrorbot"

RED='\033[0;31m'; GREEN='\033[0;32m'; YELLOW='\033[0;33m'; NC='\033[0m'
info()  { echo -e "${GREEN}[+]${NC} $*"; }
warn()  { echo -e "${YELLOW}[!]${NC} $*"; }
err()   { echo -e "${RED}[x]${NC} $*"; }

RESET=false
[[ "${1:-}" == "--reset" ]] && RESET=true

if [[ $EUID -ne 0 ]]; then
    err "Please run this script as root:  sudo bash easy-deploy.sh"
    exit 1
fi

echo "=================================================================="
echo "  Mirror Bot — Easy Deploy (Docker + systemd watchdog)"
echo "=================================================================="

# ---------------------------------------------------------------- 1. Docker
info "Checking Docker..."
if command -v docker >/dev/null 2>&1; then
    info "Docker already installed: $(docker --version)"
else
    warn "Docker not found — installing from the official Docker apt repo..."
    apt-get update -y
    apt-get install -y ca-certificates curl gnupg lsb-release
    mkdir -p /etc/apt/keyrings
    curl -fsSL https://download.docker.com/linux/debian/gpg | gpg --dearmor -o /etc/apt/keyrings/docker.gpg
    chmod a+r /etc/apt/keyrings/docker.gpg
    CODENAME="$(lsb_release -cs)"
    echo "deb [arch=$(dpkg --print-architecture) signed-by=/etc/apt/keyrings/docker.gpg] https://download.docker.com/linux/debian ${CODENAME} stable" \
        > /etc/apt/sources.list.d/docker.list
    apt-get update -y
    if apt-get install -y docker-ce docker-ce-cli containerd.io docker-compose-plugin; then
        info "Docker installed from official repo."
    else
        warn "Official repo install failed — falling back to Debian's docker.io + compose v1..."
        apt-get install -y docker.io docker-compose
    fi
    systemctl enable --now docker
fi

# pick the right compose command
if docker compose version >/dev/null 2>&1; then
    COMPOSE="docker compose"
elif command -v docker-compose >/dev/null 2>&1; then
    COMPOSE="docker-compose"
else
    err "No docker compose available. Re-run this script after fixing Docker."
    exit 1
fi
info "Using compose command: ${COMPOSE}"

# ---------------------------------------------------------------- 2. Repo
if [[ $RESET == true && -d "$APP_DIR" ]]; then
    warn "--reset: removing existing $APP_DIR"
    (cd "$APP_DIR" && $COMPOSE down -v 2>/dev/null || true)
    rm -rf "$APP_DIR"
fi

if [[ ! -d "$APP_DIR/.git" ]]; then
    info "Cloning repo to $APP_DIR ..."
    git clone "$REPO_URL" "$APP_DIR"
else
    info "Repo already present — pulling latest updates ..."
    (cd "$APP_DIR" && git fetch --all && git reset --hard origin/HEAD)
fi

cd "$APP_DIR"

# ---------------------------------------------------------------- 3. config.env
if [[ ! -f config.env ]]; then
    info "Creating config.env from the sample..."
    sed '/^_____REMOVE_THIS_LINE_____/d' config_sample.env > config.env
fi

if ! grep -qE '^BOT_TOKEN\s*=\s*"[^"]+"' config.env; then
    echo
    echo "=================================================================="
    warn "Config is not ready yet. Open this file and fill the fields:"
    echo "    sudo nano $APP_DIR/config.env"
    echo
    echo "  REQUIRED:"
    echo "    BOT_TOKEN        - Telegram bot token from @BotFather"
    echo "    OWNER_ID         - your Telegram user ID (number)"
    echo "    TELEGRAM_API     - from https://my.telegram.org (api_id)"
    echo "    TELEGRAM_HASH    - from https://my.telegram.org (api_hash)"
    echo
    echo "  UPLOADER (so mirroring actually uploads somewhere):"
    echo "    GDRIVE_ID        - Google Drive folder/TeamDrive ID, OR"
    echo "    RCLONE_PATH      - rclone remote path (with rclone.conf in $APP_DIR/rclone/)"
    echo
    echo "  SAVE THE FILE, and this script will continue automatically."
    echo "=================================================================="
    n=0
    while true; do
        if grep -qE '^BOT_TOKEN\s*=\s*"[^"]+"' config.env; then
            break
        fi
        sleep 10
        n=$((n+1))
        if (( n % 30 == 0 )); then
            warn "Still waiting for config.env to be filled... (check $APP_DIR/config.env)"
        fi
    done
    info "config.env detected — continuing."
fi

# ---------------------------------------------------------------- 4. Run
info "Building and starting the bot (this can take a few minutes on first run)..."
$COMPOSE up -d --build
sleep 3

# ---------------------------------------------------------------- 5. Watchdog
info "Installing systemd watchdog (re-launches the bot if it ever stops)..."
mkdir -p /usr/local/bin
cat > /usr/local/bin/mirrorbot-watchdog.sh <<'WATCHDOG'
#!/usr/bin/env bash
if ! docker inspect -f '{{.State.Running}}' mirrorbot 2>/dev/null | grep -q true; then
    echo "[$(date)] mirrorbot container not running — relaunching..."
    cd /opt/mirrorbot && docker compose up -d
fi
WATCHDOG
chmod +x /usr/local/bin/mirrorbot-watchdog.sh

cat > /etc/systemd/system/mirrorbot-watchdog.service <<UNIT
[Unit]
Description=Mirror bot keep-alive watchdog

[Service]
Type=oneshot
ExecStart=/usr/local/bin/mirrorbot-watchdog.sh
UNIT

cat > /etc/systemd/system/mirrorbot-watchdog.timer <<UNIT
[Unit]
Description=Run mirror bot watchdog every 5 minutes

[Timer]
OnBootSec=2min
OnUnitActiveSec=5min
Persistent=true

[Install]
WantedBy=timers.target
UNIT

systemctl daemon-reload
systemctl enable --now mirrorbot-watchdog.timer

# ---------------------------------------------------------------- 6. Done
echo
echo "=================================================================="
info "Deploy complete! Bot is running."
echo
echo "  Status :  sudo docker ps --filter name=$CONTAINER_NAME"
echo "  Logs   :  sudo docker logs -f $CONTAINER_NAME"
echo "  Restart :  sudo docker compose restart"
echo "  Update :  sudo docker compose up -d --build   (in $APP_DIR)"
echo "  Stop   :  sudo docker compose down"
echo
echo "  Edit config anytime with:  sudo nano $APP_DIR/config.env"
echo "  Then restart:              sudo docker compose restart"
echo "=================================================================="

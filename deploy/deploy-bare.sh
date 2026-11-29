#!/usr/bin/env bash
#
# Mirror Bot — bare-metal deploy (no Docker) for Debian/Ubuntu VPS
# Runs the bot directly under systemd with Restart=always + a watchdog timer.
#
# Usage:
#   sudo bash deploy-bare.sh            # fresh deploy (or update if already deployed)
#   sudo bash deploy-bare.sh --reset    # wipe /opt/mirrorbot and redeploy
#
set -euo pipefail

REPO_URL="https://github.com/netlify335-stack/mirror-bot-custom-uploader.git"
APP_DIR="/opt/mirrorbot"

RED='\033[0;31m'; GREEN='\033[0;32m'; YELLOW='\033[0;33m'; NC='\033[0m'
info()  { echo -e "${GREEN}[+]${NC} $*"; }
warn()  { echo -e "${YELLOW}[!]${NC} $*"; }
err()   { echo -e "${RED}[x]${NC} $*"; }

RESET=false
[[ "${1:-}" == "--reset" ]] && RESET=true

if [[ $EUID -ne 0 ]]; then
    err "Please run this script as root:  sudo bash deploy-bare.sh"
    exit 1
fi

echo "=================================================================="
echo "  Mirror Bot — Bare-metal deploy (systemd, auto-restart)"
echo "=================================================================="

info "Installing system dependencies..."
apt-get update -y
apt-get install -y python3 python3-pip git aria2 qbittorrent-nox 7zip rclone curl

if [[ $RESET == true && -d "$APP_DIR" ]]; then
    warn "--reset: removing existing $APP_DIR"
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
info "Installing Python dependencies..."
pip3 install -r requirements.txt 2>/dev/null || pip3 install --break-system-packages -r requirements.txt

if [[ ! -f config.env ]]; then
    info "Creating config.env from the sample..."
    sed '/^_____REMOVE_THIS_LINE_____/d' config_sample.env > config.env
fi

if ! grep -qE '^BOT_TOKEN\s*=\s*"[^"]+"' config.env; then
    echo
    warn "Config not ready. Fill the required fields in:"
    echo "    sudo nano $APP_DIR/config.env"
    echo "  (BOT_TOKEN, OWNER_ID, TELEGRAM_API, TELEGRAM_HASH + GDRIVE_ID or RCLONE_PATH)"
    echo "  Save the file — the script continues automatically."
    while true; do
        grep -qE '^BOT_TOKEN\s*=\s*"[^"]+"' config.env && break
        sleep 10
    done
    info "config.env detected — continuing."
fi

mkdir -p downloads accounts rclone Thumbnails data
chmod -R 777 downloads accounts rclone Thumbnails data

cat > /etc/systemd/system/mirrorbot.service <<UNIT
[Unit]
Description=Mirror bot (mirror-bot-custom-uploader)
After=network-online.target
Wants=network-online.target

[Service]
WorkingDirectory=$APP_DIR
ExecStart=/bin/bash -c 'bash aria-nox.sh; qbittorrent-nox -d --profile=$APP_DIR/qBittorrent 2>/dev/null; python3 update.py && python3 -m bot'
Restart=always
RestartSec=10
StandardOutput=append:$APP_DIR/log.txt
StandardError=append:$APP_DIR/log.txt

[Install]
WantedBy=multi-user.target
UNIT

cat > /etc/systemd/system/mirrorbot-watchdog.service <<UNIT
[Unit]
Description=Mirror bot keep-alive watchdog (bare metal)

[Service]
Type=oneshot
ExecStart=/bin/bash -c 'if ! pgrep -f "python3 -m bot" >/dev/null; then echo "[$(date)] bot not running — relaunching..." >> $APP_DIR/log.txt; systemctl restart mirrorbot; fi'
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
systemctl enable --now mirrorbot.service
systemctl enable --now mirrorbot-watchdog.timer

echo
echo "=================================================================="
info "Deploy complete! Bot is running under systemd."
echo
echo "  Status :  sudo systemctl status mirrorbot"
echo "  Logs   :  sudo tail -f $APP_DIR/log.txt"
echo "  Restart :  sudo systemctl restart mirrorbot"
echo "  Stop   :  sudo systemctl stop mirrorbot"
echo "=================================================================="

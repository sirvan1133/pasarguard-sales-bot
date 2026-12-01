#!/usr/bin/env bash
set -euo pipefail

INSTALL_DIR="/opt/sales-bot"
DEMO_DIR="/opt/sales-bot-demo"
REPO_RAW="https://raw.githubusercontent.com/sirvan1133/pasarguard-sales-bot"
SERVICE_FILE="/etc/systemd/system/sales-bot.service"
MINIAPP_SERVICE_FILE="/etc/systemd/system/sales-miniapp.service"
DEMO_SERVICE_FILE="/etc/systemd/system/sales-bot-demo.service"

if [[ "${EUID:-$(id -u)}" -ne 0 ]]; then
  echo "❌ Please run as root (or with sudo)."
  exit 1
fi

echo "=========================================="
echo "   PasarGuard Telegram Sales Bot Installer"
echo "=========================================="

# Read from /dev/tty so `curl ... | bash` works interactively
read_input() {
  local prompt="$1"
  local var=""
  read -r -p "$prompt" var </dev/tty
  echo "$var"
}

BOT_TOKEN=""
while [[ -z "$BOT_TOKEN" ]]; do
  BOT_TOKEN="$(read_input '🤖 Enter Telegram Bot Token: ')"
done

ADMIN_IDS=""
while [[ -z "$ADMIN_IDS" ]]; do
  ADMIN_IDS="$(read_input '👤 Enter Admin Numeric Telegram ID (comma-separated for multiple): ')"
done

MINIAPP_URL="$(read_input '🌐 Mini App HTTPS URL (optional, e.g. https://example.com/vpnapp/ — Enter to skip): ')"
BOT_USERNAME="$(read_input '🤖 Bot username without @ (optional, e.g. myvpnbot — Enter to skip): ')"
DEMO_BOT_TOKEN="$(read_input '🎭 Demo bot token (optional — a separate showcase bot, Enter to skip the demo service): ')"

echo ""
echo "📦 Installing dependencies (python3, qrencode, curl, git, nginx, certbot, sudo)..."
export DEBIAN_FRONTEND=noninteractive
apt-get update -y -qq
apt-get install -y -qq python3 qrencode curl git nginx certbot python3-certbot-nginx sudo

# The services run as a dedicated unprivileged user, never as root.
if ! id -u salesbot >/dev/null 2>&1; then
  useradd --system --home-dir "$INSTALL_DIR" --shell /usr/sbin/nologin salesbot
fi
mkdir -p "$INSTALL_DIR"
chown salesbot:salesbot "$INSTALL_DIR"
chmod 700 "$INSTALL_DIR"

INSTALL_REF="${SALES_INSTALL_COMMIT:-}"
if [[ -z "$INSTALL_REF" ]]; then
  INSTALL_REF="$(curl -fsSL https://api.github.com/repos/sirvan1133/pasarguard-sales-bot/commits/main |
    python3 -c 'import json,sys; print(json.load(sys.stdin)["sha"])')"
fi
if [[ ! "$INSTALL_REF" =~ ^[0-9a-f]{40}$ ]]; then
  echo "Invalid sales bot commit identifier" >&2
  exit 1
fi
REPO_RAW="$REPO_RAW/$INSTALL_REF"

# Stage the privileged helper in a root-owned directory.
HELPER_STAGE="$(mktemp -d)"
trap 'rm -rf -- "$HELPER_STAGE"' EXIT
curl -fsSL "$REPO_RAW/salesbot-systemctl" -o "$HELPER_STAGE/salesbot-systemctl"
install -o root -g root -m 0755 "$HELPER_STAGE/salesbot-systemctl" /usr/local/bin/salesbot-systemctl
echo 'salesbot ALL=(root) NOPASSWD: /usr/local/bin/salesbot-systemctl' > "$HELPER_STAGE/sudoers"
chmod 0440 "$HELPER_STAGE/sudoers"
visudo -cf "$HELPER_STAGE/sudoers"
install -o root -g root -m 0440 "$HELPER_STAGE/sudoers" /etc/sudoers.d/salesbot

echo "⬇️ Downloading bot and Mini App..."
mkdir -p "$INSTALL_DIR/webapp"
curl -fsSL "$REPO_RAW/miniapp_server.py" -o "$INSTALL_DIR/miniapp_server.py"
for asset in index.html site.html v2rayng.png v2box.png streisand.svg; do
  curl -fsSL "$REPO_RAW/webapp/$asset" -o "$INSTALL_DIR/webapp/$asset"
done
curl -fsSL "$REPO_RAW/bot.py" -o "$INSTALL_DIR/bot.py"
for module in sales_common.py topup_recovery.py store.py; do
  curl -fsSL "$REPO_RAW/$module" -o "$INSTALL_DIR/$module"
done
printf '%s\n' "$INSTALL_REF" > "$INSTALL_DIR/.installed-commit"
chmod 700 "$INSTALL_DIR/bot.py"
chown -R salesbot:salesbot "$INSTALL_DIR"
python3 -m py_compile "$INSTALL_DIR"/{bot,miniapp_server,sales_common,topup_recovery,store}.py

if [[ -f "$INSTALL_DIR/.env" ]]; then
  echo "ℹ️ Existing $INSTALL_DIR/.env found — updating BOT_TOKEN and ADMIN_IDS only..."
  grep -v -E '^(BOT_TOKEN|ADMIN_IDS)=' "$INSTALL_DIR/.env" > "$INSTALL_DIR/.env.tmp" || true
  {
    echo "BOT_TOKEN=$BOT_TOKEN"
    echo "ADMIN_IDS=$ADMIN_IDS"
    cat "$INSTALL_DIR/.env.tmp"
  } > "$INSTALL_DIR/.env"
  rm -f "$INSTALL_DIR/.env.tmp"
  # Add the new optional values only when they were given and are not set yet.
  for kv in "MINIAPP_URL=$MINIAPP_URL" "BOT_USERNAME=$BOT_USERNAME"; do
    key="${kv%%=*}"; val="${kv#*=}"
    if [[ -n "$val" ]] && ! grep -q -E "^${key}=" "$INSTALL_DIR/.env"; then
      echo "$kv" >> "$INSTALL_DIR/.env"
    fi
  done
else
  cat > "$INSTALL_DIR/.env" <<EOF
BOT_TOKEN=$BOT_TOKEN
ADMIN_IDS=$ADMIN_IDS
MINIAPP_URL=$MINIAPP_URL
BOT_USERNAME=$BOT_USERNAME
UPDATE_CHANNEL=main
PANEL_URL=https://your-panel-domain.com:8443
PANEL_USER=sales_bot
PANEL_PASS=CHANGE_ME
GROUP_ID=1
CARD_NUMBER=0000000000000000
CARD_OWNER=Card Owner
USDT_BEP20=0x0000000000000000000000000000000000000000
EOF
fi
chmod 600 "$INSTALL_DIR/.env"
chown salesbot:salesbot "$INSTALL_DIR/.env"

cat > "$SERVICE_FILE" <<EOF
[Unit]
Description=PasarGuard Telegram Sales Bot
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
WorkingDirectory=$INSTALL_DIR
ExecStart=/usr/bin/python3 $INSTALL_DIR/bot.py
Restart=always
RestartSec=5
User=salesbot
Group=salesbot
EnvironmentFile=$INSTALL_DIR/.env

[Install]
WantedBy=multi-user.target
EOF

cat > "$MINIAPP_SERVICE_FILE" <<EOF
[Unit]
Description=PasarGuard Telegram Mini App
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
WorkingDirectory=$INSTALL_DIR
ExecStart=/usr/bin/python3 $INSTALL_DIR/miniapp_server.py
Restart=always
RestartSec=5
User=salesbot
Group=salesbot
EnvironmentFile=$INSTALL_DIR/.env

[Install]
WantedBy=multi-user.target
EOF

# Demo (advertising showcase) bot: runs the same bot.py code with its own
# data directory and token, so the demo never touches live customers or
# orders. Only set up when a separate demo token was given.
DEMO_SERVICES=""
if [[ -n "$DEMO_BOT_TOKEN" ]]; then
  mkdir -p "$DEMO_DIR"
  chown salesbot:salesbot "$DEMO_DIR"
  chmod 700 "$DEMO_DIR"
  if [[ -f "$DEMO_DIR/.env" ]]; then
    echo "ℹ️ Existing $DEMO_DIR/.env found — updating BOT_TOKEN and ADMIN_IDS only..."
    grep -v -E '^(BOT_TOKEN|ADMIN_IDS)=' "$DEMO_DIR/.env" > "$DEMO_DIR/.env.tmp" || true
    {
      echo "BOT_TOKEN=$DEMO_BOT_TOKEN"
      echo "ADMIN_IDS=$ADMIN_IDS"
      cat "$DEMO_DIR/.env.tmp"
    } > "$DEMO_DIR/.env"
    rm -f "$DEMO_DIR/.env.tmp"
  else
    cat > "$DEMO_DIR/.env" <<EOF
BOT_TOKEN=$DEMO_BOT_TOKEN
DEMO_MODE=1
ADMIN_IDS=$ADMIN_IDS
PANEL_URL=https://your-panel-domain.com:8443
PANEL_USER=sales_bot
PANEL_PASS=CHANGE_ME
GROUP_ID=1
CARD_NUMBER=0000000000000000
CARD_OWNER=Card Owner
MINIAPP_URL=$MINIAPP_URL
EOF
  fi
  chmod 600 "$DEMO_DIR/.env"
  chown salesbot:salesbot "$DEMO_DIR/.env"

  cat > "$DEMO_SERVICE_FILE" <<EOF
[Unit]
Description=PasarGuard Telegram Demo Bot (Advertising Showcase)
After=network.target

[Service]
Type=simple
WorkingDirectory=$DEMO_DIR
Environment=BOT_DATA_DIR=$DEMO_DIR
ExecStart=/usr/bin/python3 $INSTALL_DIR/bot.py
Restart=always
RestartSec=3
User=salesbot
Group=salesbot

[Install]
WantedBy=multi-user.target
EOF
  DEMO_SERVICES="sales-bot-demo.service"
fi

systemctl daemon-reload
systemctl enable sales-bot.service sales-miniapp.service $DEMO_SERVICES
systemctl restart sales-bot.service sales-miniapp.service $DEMO_SERVICES
sleep 2

echo ""
echo "✅ Installation complete!"
systemctl --no-pager status sales-bot.service | head -n 12
echo ""
echo "📌 Next steps:"
echo "  1. If this is a fresh server, set PANEL_URL, PANEL_USER, PANEL_PASS in $INSTALL_DIR/.env and run: systemctl restart sales-bot.service"
echo "  2. Card number, wallet address, prices, discounts, and trial settings can all be configured inside Telegram via 👑 پنل ادمین."
echo "  3. For public Mini App access, configure an HTTPS reverse proxy for /vpnapp/ to http://127.0.0.1:8765 (MINIAPP_URL is asked at install time and stored in $INSTALL_DIR/.env)."
echo "  4. Fresh installs can update to GitHub main from Telegram or the Mini App admin panel."
echo "  5. Services run as the unprivileged user 'salesbot'. The automatic Nginx/certbot setup for a trial subdomain needs root and must be run manually (see README)."
echo "  6. The demo (advertising showcase) bot is installed only when a separate demo token is given at install time; it runs the same code with its own data in $DEMO_DIR and never touches live customers."
echo "  7. The bot runs as 'salesbot' and manages its tenant/demo/miniapp services through the root-owned /usr/local/bin/salesbot-systemctl helper (passwordless sudo for that script only; the script itself validates every argument). Nginx/certbot stay root-managed."

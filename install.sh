#!/usr/bin/env bash
set -euo pipefail

INSTALL_DIR="/opt/sales-bot"
REPO_RAW="https://raw.githubusercontent.com/sirvan1133/pasarguard-sales-bot"
SERVICE_FILE="/etc/systemd/system/sales-bot.service"
MINIAPP_SERVICE_FILE="/etc/systemd/system/sales-miniapp.service"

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

echo ""
echo "📦 Installing dependencies (python3, qrencode, curl)..."
export DEBIAN_FRONTEND=noninteractive
apt-get update -y -qq
apt-get install -y -qq python3 python3-venv qrencode curl tesseract-ocr tesseract-ocr-fas tesseract-ocr-eng

mkdir -p "$INSTALL_DIR"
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

echo "⬇️ Downloading bot and Mini App..."
mkdir -p "$INSTALL_DIR/webapp"
curl -fsSL "$REPO_RAW/miniapp_server.py" -o "$INSTALL_DIR/miniapp_server.py"
for asset in index.html site.html v2rayng.png v2box.png streisand.svg; do
  curl -fsSL "$REPO_RAW/webapp/$asset" -o "$INSTALL_DIR/webapp/$asset"
done
curl -fsSL "$REPO_RAW/bot.py" -o "$INSTALL_DIR/bot.py"
curl -fsSL "$REPO_RAW/receipt_ocr.py" -o "$INSTALL_DIR/receipt_ocr.py"
python3 -m venv "$INSTALL_DIR/.receipt-ocr"
"$INSTALL_DIR/.receipt-ocr/bin/python" -m pip install --only-binary=:all: \
  rapidocr==3.10.0 onnxruntime==1.32.0 python-bidi==0.6.12
OCR_FONT="$INSTALL_DIR/.receipt-ocr/Vazirmatn-Bold.ttf"
curl -fsSL "https://raw.githubusercontent.com/rastikerdar/vazirmatn/6e553e33489a8f9dfaccc76860a2e3f3c1e66de7/fonts/ttf/Vazirmatn-Bold.ttf" -o "$OCR_FONT"
printf '%s  %s\n' f635fdbea28f265de395ba83b4b1570dcf2f58d13c65469e61903b1c2d2ae723 "$OCR_FONT" | sha256sum -c -
"$INSTALL_DIR/.receipt-ocr/bin/python" "$INSTALL_DIR/receipt_ocr.py" --warmup
chmod 700 "$INSTALL_DIR/bot.py"
python3 -m py_compile "$INSTALL_DIR/bot.py" "$INSTALL_DIR/miniapp_server.py"

if [[ -f "$INSTALL_DIR/.env" ]]; then
  echo "ℹ️ Existing $INSTALL_DIR/.env found — updating BOT_TOKEN and ADMIN_IDS only..."
  grep -v -E '^(BOT_TOKEN|ADMIN_IDS)=' "$INSTALL_DIR/.env" > "$INSTALL_DIR/.env.tmp" || true
  {
    echo "BOT_TOKEN=$BOT_TOKEN"
    echo "ADMIN_IDS=$ADMIN_IDS"
    cat "$INSTALL_DIR/.env.tmp"
  } > "$INSTALL_DIR/.env"
  rm -f "$INSTALL_DIR/.env.tmp"
else
  cat > "$INSTALL_DIR/.env" <<EOF
BOT_TOKEN=$BOT_TOKEN
ADMIN_IDS=$ADMIN_IDS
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
User=root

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
User=root

[Install]
WantedBy=multi-user.target
EOF

systemctl daemon-reload
systemctl enable sales-bot.service sales-miniapp.service
systemctl restart sales-bot.service sales-miniapp.service
sleep 2

echo ""
echo "✅ Installation complete!"
systemctl --no-pager status sales-bot.service | head -n 12
echo ""
echo "📌 Next steps:"
echo "  1. If this is a fresh server, set PANEL_URL, PANEL_USER, PANEL_PASS in $INSTALL_DIR/.env and run: systemctl restart sales-bot.service"
echo "  2. Card number, wallet address, prices, discounts, and trial settings can all be configured inside Telegram via 👑 پنل ادمین."

echo "  3. For public Mini App access, configure an HTTPS reverse proxy for /vpnapp/ to http://127.0.0.1:8765 and set MINIAPP_URL in the bot environment."

done

if [[ ! -f "$APP_DIR/web/terminal.html" ]]; then
  echo "WARNING: web/terminal.html is missing."
  echo "The web service may start, but the /terminal page will not work until that file is added."
fi

echo "==> Creating directories and Python virtual environment"
mkdir -p "$APP_DIR/keys" "$APP_DIR/data" "$LOG_DIR"
chmod 700 "$APP_DIR/keys" "$APP_DIR/data"
python3 -m venv "$VENV"
"$VENV/bin/python" -m pip install --upgrade pip wheel
"$VENV/bin/pip" install discord.py python-dotenv fastapi uvicorn asyncssh httpx

echo "==> Preparing SSH key and known-hosts file"
if [[ ! -f "$APP_DIR/keys/ag-deploy-terminal" ]]; then
  ssh-keygen -t ed25519 -f "$APP_DIR/keys/ag-deploy-terminal" -N "" \
    -C "ag-deploy-terminal@$(hostname)"
fi
chmod 600 "$APP_DIR/keys/ag-deploy-terminal"
chmod 644 "$APP_DIR/keys/ag-deploy-terminal.pub"

if [[ ! -s "$APP_DIR/data/known_hosts" ]]; then
  ssh-keyscan -T 5 -t ed25519 127.0.0.1 > "$APP_DIR/data/known_hosts" 2>/dev/null || true
fi
chmod 600 "$APP_DIR/data/known_hosts"

echo "==> Checking required .env configuration"
warn_env() {
  local key="$1"
  if ! grep -Eq "^[[:space:]]*${key}=" "$APP_DIR/.env"; then
    echo "WARNING: .env is missing ${key}=..."
  fi
}
warn_env DISCORD_TOKEN
warn_env DISCORD_CLIENT_ID
warn_env DISCORD_CLIENT_SECRET
warn_env DISCORD_REDIRECT_URI
warn_env WEB_SESSION_SECRET
warn_env WEB_BASE_URL

if ! grep -Eq '^[[:space:]]*SSH_PRIVATE_KEY=' "$APP_DIR/.env"; then
  printf '\nSSH_PRIVATE_KEY=%s\n' "$APP_DIR/keys/ag-deploy-terminal" >> "$APP_DIR/.env"
fi
if ! grep -Eq '^[[:space:]]*SSH_KNOWN_HOSTS=' "$APP_DIR/.env"; then
  printf 'SSH_KNOWN_HOSTS=%s\n' "$APP_DIR/data/known_hosts" >> "$APP_DIR/.env"
fi
chmod 600 "$APP_DIR/.env"

# Validate Python syntax before installing services.
echo "==> Validating Python files"
"$VENV/bin/python" -m py_compile "$APP_DIR/bot.py" "$APP_DIR/webapp.py"

echo "==> Installing systemd services"
cat > "/etc/systemd/system/${BOT_SERVICE}.service" <<EOF
[Unit]
Description=AG Deploy Discord Bot
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
WorkingDirectory=$APP_DIR
EnvironmentFile=$APP_DIR/.env
Environment=PYTHONUNBUFFERED=1
ExecStart=$VENV/bin/python $APP_DIR/bot.py
Restart=always
RestartSec=5
KillSignal=SIGINT
TimeoutStopSec=30

[Install]
WantedBy=multi-user.target
EOF

cat > "/etc/systemd/system/${WEB_SERVICE}.service" <<EOF
[Unit]
Description=AG Deploy Web Terminal
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
WorkingDirectory=$APP_DIR
EnvironmentFile=$APP_DIR/.env
Environment=PYTHONUNBUFFERED=1
ExecStart=$VENV/bin/uvicorn webapp:app --host 127.0.0.1 --port 8000 --proxy-headers --forwarded-allow-ips=127.0.0.1
Restart=always
RestartSec=5
KillSignal=SIGINT
TimeoutStopSec=30

[Install]
WantedBy=multi-user.target
EOF

systemctl daemon-reload
systemctl enable "$BOT_SERVICE" "$WEB_SERVICE"
systemctl restart "$BOT_SERVICE" "$WEB_SERVICE"

echo
echo "==> Installation complete"
echo "Bot service:    systemctl status $BOT_SERVICE"
echo "Web service:    systemctl status $WEB_SERVICE"
echo "Bot logs:       journalctl -u $BOT_SERVICE -f"
echo "Web logs:       journalctl -u $WEB_SERVICE -f"
echo "Local web URL:  http://127.0.0.1:8000"
echo
echo "IMPORTANT:"
echo "1. Set WEB_BASE_URL to your public HTTPS domain in .env."
echo "2. Set DISCORD_REDIRECT_URI to https://YOUR-DOMAIN/auth/callback."
echo "3. Set COOKIE_SECURE=true when HTTPS is configured."
echo "4. Configure Caddy/Nginx to proxy HTTPS to 127.0.0.1:8000 with WebSocket support."
echo "5. Restart after .env edits: systemctl restart $BOT_SERVICE $WEB_SERVICE"
echo
echo "SECURITY: The current terminal implementation uses one SSH key and SSH_USERNAME"
echo "(default root). Do not give customer accounts access to this same VPS. Isolate"
echo "customer machines in separate VMs/containers with least-privilege credentials first."

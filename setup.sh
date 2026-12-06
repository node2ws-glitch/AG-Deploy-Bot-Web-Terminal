mkdir -p "$APP_DIR/data" "$APP_DIR/keys" "$APP_DIR/web" "$APP_DIR/logs"
chmod 700 "$APP_DIR/data" "$APP_DIR/keys"
python3 -m venv "$VENV"
"$VENV/bin/pip" install --upgrade pip wheel
"$VENV/bin/pip" install discord.py python-dotenv fastapi "uvicorn[standard]" asyncssh httpx itsdangerous

say "Creating animated terminal page if it is not already present"
if [[ ! -s "$APP_DIR/web/terminal.html" ]]; then
  die "web/terminal.html is missing. Save the supplied terminal.html into $APP_DIR/web/terminal.html, then rerun setup."
fi

say "Validating Python source before installing services"
"$VENV/bin/python" -m py_compile "$APP_DIR/bot.py" "$APP_DIR/webapp.py" \
  || die "Python syntax check failed. Fix bot.py/webapp.py first; services were not changed."

say "Checking required environment values"
set -a
# shellcheck disable=SC1090
source "$ENV_FILE"
set +a
: "${WEB_BASE_URL:?WEB_BASE_URL is required}"
: "${DISCORD_REDIRECT_URI:?DISCORD_REDIRECT_URI is required}"
: "${WEB_SESSION_SECRET:?WEB_SESSION_SECRET is required}"
: "${SSH_PRIVATE_KEY:?SSH_PRIVATE_KEY is required}"
: "${SSH_KNOWN_HOSTS:?SSH_KNOWN_HOSTS is required}"
[[ -f "$SSH_PRIVATE_KEY" ]] || die "SSH_PRIVATE_KEY does not exist: $SSH_PRIVATE_KEY"
[[ -f "$SSH_KNOWN_HOSTS" ]] || die "SSH_KNOWN_HOSTS does not exist: $SSH_KNOWN_HOSTS"
chmod 600 "$ENV_FILE"
chmod 600 "$SSH_PRIVATE_KEY"
chown -R root:root "$APP_DIR"

say "Creating systemd services"
cat >/etc/systemd/system/ag-deploy-bot.service <<EOF
[Unit]
Description=AG Deploy Discord Bot
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
User=root
WorkingDirectory=$APP_DIR
EnvironmentFile=$ENV_FILE
ExecStart=$VENV/bin/python $APP_DIR/bot.py
Restart=always
RestartSec=5
NoNewPrivileges=true
PrivateTmp=true

[Install]
WantedBy=multi-user.target
EOF

cat >/etc/systemd/system/ag-deploy-web.service <<EOF
[Unit]
Description=AG Deploy Web Terminal
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
User=root
WorkingDirectory=$APP_DIR
EnvironmentFile=$ENV_FILE
ExecStart=$VENV/bin/uvicorn webapp:app --host 127.0.0.1 --port $WEB_PORT
Restart=always
RestartSec=5
NoNewPrivileges=true
PrivateTmp=true

[Install]
WantedBy=multi-user.target
EOF

systemctl daemon-reload
systemctl enable ag-deploy-bot.service ag-deploy-web.service
systemctl restart ag-deploy-bot.service ag-deploy-web.service

say "Services started. Current status:"
systemctl --no-pager --full status ag-deploy-bot.service || true
systemctl --no-pager --full status ag-deploy-web.service || true

cat <<EOF

AG Deploy setup completed.

Bot logs:     journalctl -u ag-deploy-bot -f
Web logs:     journalctl -u ag-deploy-web -f
Restart bot:  systemctl restart ag-deploy-bot
Restart web:  systemctl restart ag-deploy-web
Web bind:     http://127.0.0.1:$WEB_PORT

IMPORTANT:
- Configure DNS and an HTTPS reverse proxy (Caddy/Nginx) for public access.
- Set Discord OAuth redirect URI to the exact DISCORD_REDIRECT_URI in .env.
- This installer does not create Discord credentials, domain DNS, or TLS automatically.
- Do not expose the shared root SSH terminal to customers. Isolate each customer's
  machine/container and use a dedicated least-privilege SSH identity first.
EOF
